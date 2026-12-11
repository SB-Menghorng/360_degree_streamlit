"""Streamlit-independent backend adapter for Tab 2 (Formalize Outputs & Master Sheet)."""

import copy
from datetime import datetime
import difflib
import hashlib
import hmac
import io
import json
import math
from pathlib import Path
import secrets
import time
from typing import IO, Callable

import gspread
import pandas as pd

from src.config import (
    CHECKPOINT_MASTER_TAB,
    CHECKPOINT_SPREADSHEET_ID,
    CHECKPOINT_USERS_TAB,
    CHECKPOINTS_DIR,
    COLLECTED_CACHE_SPREADSHEET_ID,
    COLLECTED_CACHE_WORKSHEET_NAME,
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    DEFAULT_RELATIONSHIP_STRENGTH,
    EVALUATION_COLUMNS,
    EXPORTS_DIR,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
    REPORT_SPREADSHEET_ID,
    REPORTS_DIR,
    TARGET_SPREADSHEET_ID,
    VALID_RELATIONSHIP_TYPES,
    now_phnom_penh,
)
from src.core.auth import assert_admin_role
from src.core.identifiers import (
    NON_WORKING_STATUS_VALUES as _NON_WORKING_STATUS_VALUES,
)
from src.core.identifiers import (
    normalize_relationship_type,
)
from src.export_builder import (
    build_master_export_dataframe,
    inspect_target_worksheet_schema,
    save_local_export_backup,
    upload_master_export_a_to_n,
)
from src.master_reconciliation import (
    load_master_checkpoints,
    reconcile_master_evaluations,
)
from src.reporting import generate_run_context, save_and_publish_execution_reports
from src.sheets_client import (
    call_with_429_retry,
    get_authenticated_gspread_client,
    read_spreadsheet_tabs_with_retry,
    read_worksheet_values_with_retry,
    replace_worksheet_snapshot,
)
from src.team_collection import (
    is_template_or_empty_evaluation_row,
    validate_collected_team_data,
)

REQUIRED_STANDARDIZED_USER_COLUMNS = [
    "user_id",
    "user_eng_name",
    "user_supervisor_id",
    "role",
    "club",
    "team",
    "unit",
    "status",
]
REQUIRED_MASTER_BASELINE_COLUMNS = list(EVALUATION_COLUMNS)
_COLLECTION_METADATA_COLUMNS = ["_source_team", "_source_spreadsheet_id", "_source_row_number"]
_RETRY_SEAL_KEY = secrets.token_bytes(32)


def _normalize_dataframe_strings(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out.columns = [str(c).strip() for c in out.columns]
    for col in out.columns:
        out[col] = out[col].apply(
            lambda v: ""
            if v is None or (isinstance(v, float) and pd.isna(v))
            else str(v).strip()
        )
    return out


def validate_and_normalize_checkpoints(
    df_users: pd.DataFrame,
    df_master: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Validate checkpoint schemas and preserve all employee IDs as stripped strings."""
    users_norm = _normalize_dataframe_strings(df_users)
    master_norm = _normalize_dataframe_strings(df_master)

    missing_user_cols = [
        col for col in REQUIRED_STANDARDIZED_USER_COLUMNS if col not in users_norm.columns
    ]
    if missing_user_cols:
        raise ValueError(
            f"standardized_users checkpoint missing required columns: {missing_user_cols}"
        )
    if users_norm.empty or users_norm["user_id"].eq("").all():
        raise ValueError("standardized_users checkpoint is empty or has no valid user_id values.")

    missing_master_cols = [
        col for col in REQUIRED_MASTER_BASELINE_COLUMNS if col not in master_norm.columns
    ]
    if missing_master_cols:
        raise ValueError(
            f"master_relationships checkpoint missing required columns: {missing_master_cols}"
        )
    if master_norm.empty or master_norm["employee_user_id"].eq("").all():
        raise ValueError(
            "master_relationships checkpoint is empty or has no valid employee_user_id values."
        )

    return users_norm, master_norm


def load_checkpoints_from_local(
    checkpoint_dir: Path = CHECKPOINTS_DIR,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load and validate local checkpoint CSVs without modifying notebook outputs."""
    expected_files = ("standardized_users.csv", "master_relationships.csv")
    missing_files = [name for name in expected_files if not (checkpoint_dir / name).exists()]
    if missing_files:
        raise FileNotFoundError(
            f"Missing local checkpoint file(s) in '{checkpoint_dir}': {', '.join(missing_files)}. "
            "Run notebooks/01_process_and_distribute.ipynb first."
        )
    df_users, df_master = load_master_checkpoints(checkpoint_dir=checkpoint_dir)
    return validate_and_normalize_checkpoints(df_users, df_master)


def _read_csv_source_as_str(source: IO[bytes] | bytes | Path) -> pd.DataFrame:
    if isinstance(source, Path):
        return pd.read_csv(source, dtype=str, keep_default_na=False)
    if isinstance(source, (bytes, bytearray)):
        return pd.read_csv(io.BytesIO(source), dtype=str, keep_default_na=False)
    if hasattr(source, "seek"):
        source.seek(0)
    return pd.read_csv(source, dtype=str, keep_default_na=False)


def load_checkpoints_from_uploads(
    users_source: IO[bytes] | bytes | Path,
    master_source: IO[bytes] | bytes | Path,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Parse and validate uploaded checkpoint CSVs while preserving leading-zero IDs."""
    df_users = _read_csv_source_as_str(users_source)
    df_master = _read_csv_source_as_str(master_source)
    return validate_and_normalize_checkpoints(df_users, df_master)


def load_checkpoints_from_sheets(
    spreadsheet_id: str = "",
    users_tab: str = CHECKPOINT_USERS_TAB,
    master_tab: str = CHECKPOINT_MASTER_TAB,
    gc: gspread.Client | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load and validate baseline checkpoints from a Google Spreadsheet."""
    sid = str(spreadsheet_id or CHECKPOINT_SPREADSHEET_ID or TARGET_SPREADSHEET_ID).strip()
    if not sid:
        raise ValueError(
            "Checkpoint Spreadsheet ID is not configured (set TARGET_SPREADSHEET_ID or CHECKPOINT_SPREADSHEET_ID)."
        )
    u_tab = str(users_tab or CHECKPOINT_USERS_TAB).strip()
    m_tab = str(master_tab or CHECKPOINT_MASTER_TAB).strip()
    if not u_tab or not m_tab:
        raise ValueError("Both users_tab and master_tab must be non-empty.")

    client = gc or get_authenticated_gspread_client()
    tab_titles, tab_dfs = read_spreadsheet_tabs_with_retry(
        client,
        sid,
        (u_tab, m_tab),
        max_retries=5,
        retry_forever=False,
    )
    missing_tabs = [t for t in (u_tab, m_tab) if t not in tab_titles]
    if missing_tabs:
        raise ValueError(
            f"Checkpoint Google Sheet '{sid}' is missing worksheet(s): {missing_tabs}"
        )
    return validate_and_normalize_checkpoints(tab_dfs[u_tab], tab_dfs[m_tab])


def save_collected_teams_to_sheet(
    df_collected: pd.DataFrame,
    spreadsheet_id: str = "",
    worksheet_name: str = COLLECTED_CACHE_WORKSHEET_NAME,
    gc: gspread.Client | None = None,
) -> dict:
    """Persist collected team evaluation rows to a target Google Sheet worksheet."""
    sid = str(spreadsheet_id or COLLECTED_CACHE_SPREADSHEET_ID or TARGET_SPREADSHEET_ID).strip()
    if not sid:
        raise ValueError(
            "Target Spreadsheet ID is not configured (set TARGET_SPREADSHEET_ID or COLLECTED_CACHE_SPREADSHEET_ID)."
        )
    ws_name = str(worksheet_name or COLLECTED_CACHE_WORKSHEET_NAME).strip()
    if not ws_name:
        raise ValueError("worksheet_name must be non-empty.")
    if df_collected is None or df_collected.empty:
        raise ValueError("Cannot save empty collected evaluation DataFrame to Google Sheets.")

    df_norm = _normalize_dataframe_strings(df_collected)
    client = gc or get_authenticated_gspread_client()
    sh = call_with_429_retry(
        client.open_by_key,
        sid,
        max_retries=5,
        retry_forever=False,
        context=f"open collected cache spreadsheet ({sid})",
    )
    res = replace_worksheet_snapshot(sh, ws_name, df_norm)
    return {
        "status": "saved",
        "spreadsheet_id": sid,
        "worksheet_name": ws_name,
        "rows_written": int(res.get("rows_written", len(df_norm))),
    }


def load_collected_teams_from_sheet(
    spreadsheet_id: str = "",
    worksheet_name: str = COLLECTED_CACHE_WORKSHEET_NAME,
    gc: gspread.Client | None = None,
) -> pd.DataFrame | None:
    """Load previously collected team evaluation rows from a Google Sheet worksheet if present."""
    sid = str(spreadsheet_id or COLLECTED_CACHE_SPREADSHEET_ID or TARGET_SPREADSHEET_ID).strip()
    if not sid:
        return None
    ws_name = str(worksheet_name or COLLECTED_CACHE_WORKSHEET_NAME).strip()
    if not ws_name:
        raise ValueError("worksheet_name must be non-empty.")

    client = gc or get_authenticated_gspread_client()
    tab_titles, tab_dfs = read_spreadsheet_tabs_with_retry(
        client,
        sid,
        (ws_name,),
        max_retries=5,
        retry_forever=False,
    )
    if ws_name not in tab_titles:
        return None
    df = tab_dfs.get(ws_name)
    if df is None or df.empty:
        return None

    df_norm = _normalize_dataframe_strings(df)
    required_cols = EVALUATION_COLUMNS + _COLLECTION_METADATA_COLUMNS
    missing_cols = [col for col in required_cols if col not in df_norm.columns]
    if missing_cols:
        raise ValueError(
            f"Cached worksheet '{ws_name}' is missing required columns: {missing_cols}"
        )
    return df_norm


def collect_teams_with_progress(
    gc: gspread.Client,
    registry: dict,
    worksheet_name: str = "master_evaluations",
    delay_seconds: float = 1.2,
    max_retries: int = 5,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> tuple[pd.DataFrame, list[dict[str, str]]]:
    """Collect master_evaluations across registered teams with bounded retries & progress."""
    if max_retries < 1:
        raise ValueError("max_retries must be >= 1 for bounded retry behavior.")

    collected_frames: list[pd.DataFrame] = []
    errors: list[dict[str, str]] = []
    items = list(registry.items())
    total = len(items)

    for idx, (team_name, info) in enumerate(items):
        spreadsheet_id = str(info.get("spreadsheet_id", "")).strip()
        if not spreadsheet_id:
            errors.append({
                "team_name": team_name,
                "spreadsheet_id": "",
                "error": "Missing spreadsheet_id in registry",
            })
            if progress_callback is not None:
                progress_callback(idx + 1, total, team_name)
            continue

        try:
            df_raw = read_worksheet_values_with_retry(
                gc=gc,
                spreadsheet_id=spreadsheet_id,
                tab_name=worksheet_name,
                max_retries=max_retries,
                retry_forever=False,
            )
            if not df_raw.empty:
                missing_cols = [
                    col for col in EVALUATION_COLUMNS if col not in df_raw.columns
                ]
                if missing_cols:
                    errors.append({
                        "team_name": team_name,
                        "spreadsheet_id": spreadsheet_id,
                        "error": f"Missing required columns: {missing_cols}",
                    })
                else:
                    df_team = df_raw.copy()
                    df_team["_source_row_number"] = [
                        str(row_i + 2) for row_i in range(len(df_team))
                    ]
                    keep_mask = [
                        not is_template_or_empty_evaluation_row(row)
                        for _, row in df_team.iterrows()
                    ]
                    df_team = df_team.loc[keep_mask].copy()
                    if not df_team.empty:
                        df_team["_source_team"] = str(team_name).strip()
                        df_team["_source_spreadsheet_id"] = spreadsheet_id
                        collected_frames.append(df_team)
        except Exception as error:
            errors.append({
                "team_name": team_name,
                "spreadsheet_id": spreadsheet_id,
                "error": str(error),
            })

        if progress_callback is not None:
            progress_callback(idx + 1, total, team_name)
        if delay_seconds > 0 and idx < total - 1:
            time.sleep(delay_seconds)

    if not collected_frames:
        return pd.DataFrame(columns=EVALUATION_COLUMNS + _COLLECTION_METADATA_COLUMNS), errors

    df_all = pd.concat(collected_frames, ignore_index=True).fillna("")
    ordered_cols = (
        list(EVALUATION_COLUMNS)
        + [
            c
            for c in df_all.columns
            if c not in EVALUATION_COLUMNS and c not in _COLLECTION_METADATA_COLUMNS
        ]
        + [c for c in _COLLECTION_METADATA_COLUMNS if c in df_all.columns]
    )
    return df_all[ordered_cols], errors


def plan_team_collection(
    registry: dict,
    df_existing_collected: pd.DataFrame | None = None,
    source_mode: str = "reuse",
    scope_mode: str = "all",
    selected_teams: list[str] | None = None,
    incomplete_teams: set[str] | None = None,
) -> dict:
    """Plan which teams will be reused vs fetched from Google Sheets without API calls."""
    all_teams = list(registry.keys())
    cached_teams: set[str] = set()
    if (
        df_existing_collected is not None
        and not df_existing_collected.empty
        and "_source_team" in df_existing_collected.columns
    ):
        cached_teams = {
            str(t).strip()
            for t in df_existing_collected["_source_team"].dropna().tolist()
            if str(t).strip()
        }

    if selected_teams is not None:
        scoped = [t for t in all_teams if t in set(selected_teams)]
    else:
        scoped = list(all_teams)

    if scope_mode == "incomplete_only":
        if incomplete_teams is not None:
            inc_lower = {str(t).strip().lower() for t in incomplete_teams if str(t).strip()}
            scoped = [t for t in scoped if t.strip().lower() in inc_lower]
        else:
            scoped = [t for t in scoped if t not in cached_teams]

    if source_mode == "reuse":
        teams_to_reuse = [t for t in all_teams if t in cached_teams]
        teams_to_fetch = [t for t in scoped if t not in cached_teams]
    else:
        teams_to_fetch = list(scoped)
        fetch_set = set(teams_to_fetch)
        teams_to_reuse = [t for t in all_teams if t in cached_teams and t not in fetch_set]

    return {
        "total_available": len(all_teams),
        "selected_count": len(scoped),
        "scoped_teams": scoped,
        "teams_to_fetch": teams_to_fetch,
        "teams_to_reuse": teams_to_reuse,
        "cached_teams": sorted(cached_teams),
    }


def collect_selected_teams_and_merge(
    gc: gspread.Client,
    registry: dict,
    df_existing_collected: pd.DataFrame | None,
    teams_to_fetch: list[str],
    replace_all: bool = False,
    worksheet_name: str = "master_evaluations",
    delay_seconds: float = 1.2,
    max_retries: int = 5,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> tuple[pd.DataFrame, list[dict[str, str]]]:
    """Collect only selected teams and merge into existing cached data unless replace_all=True."""
    base_cols = EVALUATION_COLUMNS + _COLLECTION_METADATA_COLUMNS
    existing_df = (
        df_existing_collected.copy()
        if isinstance(df_existing_collected, pd.DataFrame) and not df_existing_collected.empty
        else pd.DataFrame(columns=base_cols)
    )

    if not teams_to_fetch and not replace_all:
        return existing_df, []

    sub_registry = {t: registry[t] for t in teams_to_fetch if t in registry}
    df_new, errors = collect_teams_with_progress(
        gc=gc,
        registry=sub_registry,
        worksheet_name=worksheet_name,
        delay_seconds=delay_seconds,
        max_retries=max_retries,
        progress_callback=progress_callback,
    )

    if replace_all:
        return df_new, errors

    failed_teams = {str(e.get("team_name", "")).strip() for e in errors}
    succeeded_teams = {t for t in sub_registry.keys() if t not in failed_teams}

    if not existing_df.empty and "_source_team" in existing_df.columns:
        keep_existing = existing_df[
            ~existing_df["_source_team"].astype(str).str.strip().isin(succeeded_teams)
        ].copy()
    else:
        keep_existing = existing_df

    frames = [df for df in (keep_existing, df_new) if isinstance(df, pd.DataFrame) and not df.empty]
    if not frames:
        return pd.DataFrame(columns=base_cols), errors

    df_merged_out = pd.concat(frames, ignore_index=True).fillna("")
    return df_merged_out, errors


def inspect_master_template(
    gc: gspread.Client,
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    master_worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
) -> dict:
    """Read-only inspection of the Master Spreadsheet used as structural/formatting template."""
    from src.export_builder import inspect_target_worksheet_schema

    return inspect_target_worksheet_schema(
        gc=gc,
        spreadsheet_id=master_spreadsheet_id,
        worksheet_gid=master_worksheet_gid,
    )


def fetch_team_member_profiles_across_teams(
    gc: gspread.Client,
    *,
    team_spreadsheets: list[tuple[str, str]] | None = None,
    snapshot: dict | None = None,
    registry: dict | None = None,
    name_prefix: str = "",
) -> tuple[dict[str, dict[str, str]], dict]:
    """Read `team_member` tab across team Google Sheets to fetch Position (`role`) & `unit` per `user_id`."""
    from src.config import TEAM_SPREADSHEET_PREFIX
    from src.core.identifiers import is_broken_formula_text
    from src.registry import load_spreadsheet_registry
    from src.sheets_client import discover_team_spreadsheets, read_spreadsheet_tabs_with_retry

    effective_prefix = str(name_prefix or TEAM_SPREADSHEET_PREFIX)

    targets: list[tuple[str, str]] = []
    seen_sids: set[str] = set()

    def _add_target(tname: str, sid: str) -> None:
        clean_sid = str(sid or "").strip()
        if clean_sid and clean_sid not in seen_sids:
            seen_sids.add(clean_sid)
            targets.append((str(tname or clean_sid).strip(), clean_sid))

    if team_spreadsheets:
        for tname, sid in team_spreadsheets:
            _add_target(tname, sid)
    if not targets and isinstance(snapshot, dict):
        df_tracker = (snapshot.get("reports") or {}).get("project_tracker")
        if isinstance(df_tracker, pd.DataFrame) and not df_tracker.empty and "Spreadsheet ID" in df_tracker.columns:
            for _, row in df_tracker.iterrows():
                _add_target(str(row.get("Team Name", "")), str(row.get("Spreadsheet ID", "")))
    if not targets:
        reg = registry if isinstance(registry, dict) else load_spreadsheet_registry()
        if isinstance(reg, dict):
            for tname, info in reg.items():
                if isinstance(info, dict):
                    _add_target(str(tname), str(info.get("spreadsheet_id", "")))
    if not targets:
        for item in discover_team_spreadsheets(gc, name_prefix=effective_prefix):
            _add_target(str(item.get("team_name", "")), str(item.get("spreadsheet_id", "")))

    def _clean_cell(val: object) -> str:
        s = str(val or "").replace("\u200b", "").strip()
        if not s or s.lower() in {"nan", "none", "<na>"} or is_broken_formula_text(s):
            return ""
        return s

    profiles: dict[str, dict[str, str]] = {}
    teams_failed = 0
    for _tname, sid in targets:
        try:
            _, tab_dfs = read_spreadsheet_tabs_with_retry(
                gc,
                sid,
                tab_names=("team_member",),
                retry_forever=False,
            )
            df_tm = tab_dfs.get("team_member")
            if df_tm is None or df_tm.empty:
                continue
            df_tm = df_tm.copy()
            col_lookup = {str(c).strip().lower(): c for c in df_tm.columns}
            uid_col = col_lookup.get("user_id")
            if not uid_col:
                continue
            role_col = col_lookup.get("role") or col_lookup.get("position")
            unit_col = col_lookup.get("unit")
            club_col = col_lookup.get("club")
            team_col = col_lookup.get("team")
            eng_col = col_lookup.get("user_eng_name")
            kh_col = col_lookup.get("user_kh_name")
            sup_col = col_lookup.get("user_supervisor_id")

            for _, row in df_tm.iterrows():
                uid = _clean_cell(row.get(uid_col, ""))
                if not uid:
                    continue
                rec = profiles.setdefault(uid, {})
                for key, src_col in (
                    ("role", role_col),
                    ("unit", unit_col),
                    ("club", club_col),
                    ("team", team_col),
                    ("user_eng_name", eng_col),
                    ("user_kh_name", kh_col),
                    ("user_supervisor_id", sup_col),
                ):
                    if src_col and not rec.get(key):
                        val = _clean_cell(row.get(src_col, ""))
                        if val:
                            rec[key] = val
        except Exception:
            teams_failed += 1

    stats = {
        "teams_scanned": len(targets),
        "teams_failed": teams_failed,
        "profiles_loaded": len(profiles),
        "with_role": sum(1 for r in profiles.values() if r.get("role")),
        "with_unit": sum(1 for r in profiles.values() if r.get("unit")),
    }
    return profiles, stats


def enrich_users_with_team_member_fields(
    df_users: pd.DataFrame,
    team_member_profiles: dict[str, dict[str, str]] | None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Fill blank `role` (Position), `unit`, and supporting metadata on `df_users` from `team_member` profiles."""
    if df_users is None or df_users.empty or not team_member_profiles:
        return (df_users.copy() if isinstance(df_users, pd.DataFrame) else pd.DataFrame()), {
            "role_filled": 0,
            "unit_filled": 0,
        }

    enriched = df_users.copy()
    for col in ("role", "unit", "club", "team", "user_eng_name", "user_kh_name", "user_supervisor_id"):
        if col not in enriched.columns:
            enriched[col] = ""

    upper_lookup = {str(k).strip().upper(): v for k, v in team_member_profiles.items() if str(k).strip()}
    role_filled = 0
    unit_filled = 0

    for idx in enriched.index:
        uid = str(enriched.at[idx, "user_id"] or "").strip()
        if not uid:
            continue
        prof = team_member_profiles.get(uid) or upper_lookup.get(uid.upper())
        if not prof:
            continue
        for field in ("role", "unit", "club", "team", "user_eng_name", "user_kh_name", "user_supervisor_id"):
            cur = str(enriched.at[idx, field] or "").strip()
            if (not cur or cur.lower() in {"nan", "none", "<na>"}) and prof.get(field):
                enriched.at[idx, field] = prof[field]
                if field == "role":
                    role_filled += 1
                elif field == "unit":
                    unit_filled += 1

    return enriched, {"role_filled": role_filled, "unit_filled": unit_filled}


def prepare_configurable_export_preview(
    reconciliation_result: dict,
    df_standardized_users: pd.DataFrame,
    target_spreadsheet_id: str,
    worksheet_name: str,
    grid_rows: int,
    grid_cols: int,
    column_headers: list[str],
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    team_member_profiles: dict[str, dict[str, str]] | None = None,
) -> dict:
    """Validate destination & column config (blocking Master) and build export preview DataFrame."""
    from src.export_builder import assert_not_master_spreadsheet, validate_export_column_config

    assert_not_master_spreadsheet(target_spreadsheet_id, master_spreadsheet_id=master_spreadsheet_id)
    cleaned_headers = validate_export_column_config(column_headers, required_count=14)
    ws_name = str(worksheet_name or "").strip()
    if not ws_name:
        raise ValueError("Destination worksheet name is required.")
    if int(grid_rows) < 2 or int(grid_cols) < 14:
        raise ValueError("Grid configuration requires at least 2 rows and 14 columns (A:N).")

    users_for_export = (
        enrich_users_with_team_member_fields(df_standardized_users, team_member_profiles)[0]
        if team_member_profiles
        else df_standardized_users
    )
    df_export = build_master_export_dataframe(
        reconciliation_result["df_updated_master"],
        users_for_export,
        target_headers=cleaned_headers,
    )
    return {
        "df_export": df_export,
        "target_spreadsheet_id": str(target_spreadsheet_id).strip(),
        "worksheet_name": ws_name,
        "grid_rows": int(grid_rows),
        "grid_cols": int(grid_cols),
        "column_headers": cleaned_headers,
    }


def execute_safe_target_export(
    role: str | None,
    confirmed: bool,
    gc: gspread.Client,
    df_export: pd.DataFrame,
    target_spreadsheet_id: str,
    worksheet_name: str,
    grid_rows: int,
    grid_cols: int,
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    export_dir: Path = EXPORTS_DIR,
) -> dict:
    """Execute Admin-guarded export to a non-Master target spreadsheet with local CSV backup."""
    from src.export_builder import assert_not_master_spreadsheet, write_configurable_export_sheet

    assert_admin_role(role, "Export to Target Google Sheet")
    if not confirmed:
        raise PermissionError("Explicit administrator confirmation is required before exporting.")
    assert_not_master_spreadsheet(target_spreadsheet_id, master_spreadsheet_id=master_spreadsheet_id)

    backup_path = save_local_export_backup(
        df_export, export_dir=export_dir, filename="configurable_export_a_to_n.csv"
    )
    write_res = write_configurable_export_sheet(
        gc=gc,
        df_export=df_export,
        spreadsheet_id=target_spreadsheet_id,
        worksheet_name=worksheet_name,
        grid_rows=grid_rows,
        grid_cols=grid_cols,
        master_spreadsheet_id=master_spreadsheet_id,
    )
    return {
        **write_res,
        "backup_path": str(backup_path),
    }


def run_formalize_validation_and_reconciliation(
    df_collected: pd.DataFrame,
    df_master_baseline: pd.DataFrame,
    df_standardized_users: pd.DataFrame,
    include_unreturned: bool = False,
    include_conflicted_baseline: bool = False,
    auto_backfill_subordinates: bool = False,
    accounting_working_ids: set[str] | None = None,
    extra_direct_reports: dict[str, set[str] | list[str]] | None = None,
) -> dict:
    """Orchestrate existing validation and reconciliation logic without duplication."""
    validation_report = validate_collected_team_data(
        df_collected,
        df_standardized_users,
        accounting_working_ids=accounting_working_ids,
    )
    reconciliation_result = reconcile_master_evaluations(
        df_master_baseline=df_master_baseline,
        df_collected=df_collected,
        df_standardized_users=df_standardized_users,
        include_unreturned=include_unreturned,
        include_conflicted_baseline=include_conflicted_baseline,
        auto_backfill_subordinates=auto_backfill_subordinates,
        accounting_working_ids=accounting_working_ids,
        extra_direct_reports=extra_direct_reports,
    )
    return {
        "validation": validation_report,
        "reconciliation": reconciliation_result,
    }


def _normalize_sheet_rows(rows: list[list], width: int) -> list[list[str]]:
    normalized: list[list[str]] = []
    for row in rows:
        padded = [
            "" if val is None else str(val)
            for val in (list(row) + [""] * width)[:width]
        ]
        normalized.append(padded)
    while normalized and all(cell == "" for cell in normalized[-1]):
        normalized.pop()
    return normalized


def compute_export_batch_hash(df_export: pd.DataFrame) -> str:
    """Compute a deterministic SHA-256 digest of the prepared A:N export payload."""
    headers = [str(c) for c in df_export.columns]
    body = df_export.fillna("").astype(str).values.tolist()
    payload = json.dumps({"headers": headers, "rows": body}, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_or_create_batch_run_context(
    df_export: pd.DataFrame,
    previous_batch: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Reuse run_id only when the prepared export batch hash is identical."""
    batch_hash = compute_export_batch_hash(df_export)
    if (
        isinstance(previous_batch, dict)
        and previous_batch.get("batch_hash") == batch_hash
        and isinstance(previous_batch.get("run_context"), dict)
        and previous_batch["run_context"].get("run_id")
    ):
        return {
            "batch_hash": batch_hash,
            "run_context": dict(previous_batch["run_context"]),
            "reused": True,
        }
    return {
        "batch_hash": batch_hash,
        "run_context": generate_run_context(now=now),
        "reused": False,
    }


def capture_destination_state(
    gc: gspread.Client,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    max_retries: int = 5,
) -> dict:
    """Read live A:N values and O:Z headers from the destination Master worksheet."""
    schema_info = inspect_target_worksheet_schema(
        gc,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )
    sh = call_with_429_retry(gc.open_by_key, spreadsheet_id, max_retries=max_retries)
    ws = sh.get_worksheet_by_id(worksheet_gid)
    if ws is None:
        raise ValueError(
            f"Worksheet GID {worksheet_gid} not found in spreadsheet '{spreadsheet_id}'."
        )

    raw_a_to_n = call_with_429_retry(
        ws.get,
        "A1:N",
        value_render_option="FORMATTED_VALUE",
        max_retries=max_retries,
    )
    raw_o_to_z_headers = call_with_429_retry(
        ws.get,
        "O1:Z1",
        value_render_option="FORMATTED_VALUE",
        max_retries=max_retries,
    )

    norm_a_to_n = _normalize_sheet_rows(raw_a_to_n or [], 14)
    headers_a_to_n = norm_a_to_n[0] if norm_a_to_n else list(schema_info.get("headers_a_to_n", []))
    body_rows_a_to_n = norm_a_to_n[1:] if len(norm_a_to_n) > 1 else []
    headers_o_plus = (
        [str(c) for c in raw_o_to_z_headers[0]]
        if raw_o_to_z_headers and raw_o_to_z_headers[0]
        else list(schema_info.get("extra_headers_o_plus", []))
    )

    content_hash = hashlib.sha256(
        json.dumps(
            {
                "headers_a_to_n": headers_a_to_n,
                "body_rows_a_to_n": body_rows_a_to_n,
                "headers_o_plus": headers_o_plus,
            },
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()

    return {
        "spreadsheet_title": schema_info["spreadsheet_title"],
        "worksheet_title": schema_info["worksheet_title"],
        "worksheet_gid": schema_info["worksheet_gid"],
        "row_count": schema_info["row_count"],
        "col_count": schema_info["col_count"],
        "headers_a_to_n": headers_a_to_n,
        "headers_o_plus": headers_o_plus,
        "populated_body_rows": len(body_rows_a_to_n),
        "body_rows_a_to_n": body_rows_a_to_n,
        "content_hash": content_hash,
    }


def prepare_master_export_preview(
    gc: gspread.Client,
    reconciliation_result: dict,
    df_standardized_users: pd.DataFrame,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    previous_batch: dict | None = None,
    team_member_profiles: dict[str, dict[str, str]] | None = None,
) -> dict:
    """Build the 14-column A:N export, inspect destination state, and assign batch run_id."""
    users_for_export = (
        enrich_users_with_team_member_fields(df_standardized_users, team_member_profiles)[0]
        if team_member_profiles
        else df_standardized_users
    )
    df_export = build_master_export_dataframe(
        reconciliation_result["df_updated_master"],
        users_for_export,
    )
    destination_snapshot = capture_destination_state(
        gc,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )
    schema_match = destination_snapshot["headers_a_to_n"] == list(df_export.columns)
    batch_info = get_or_create_batch_run_context(df_export, previous_batch=previous_batch)

    return {
        "df_export": df_export,
        "destination_snapshot": destination_snapshot,
        "schema_match": schema_match,
        "batch_info": batch_info,
    }


def execute_protected_master_sync(
    role: str | None,
    confirmed: bool,
    gc: gspread.Client,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
    df_export: pd.DataFrame,
    expected_destination_snapshot: dict,
    batch_info: dict,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
    enable_sheets_reporting: bool = True,
    ack_partial_collection: bool = False,
    export_dir: Path = EXPORTS_DIR,
    reports_dir: Path = REPORTS_DIR,
) -> dict:
    """Safely synchronize A:N to the Master Google Sheet with pre/post verification."""
    assert_admin_role(role, "Master Google Sheet Synchronization")
    if not confirmed:
        raise PermissionError(
            "Explicit administrator confirmation is required before writing to the Master Google Sheet."
        )
    if collection_errors and not ack_partial_collection:
        raise PermissionError(
            "Partial collection detected: explicit administrator acknowledgment is required "
            "before synchronizing with failed teams."
        )

    live_before = capture_destination_state(
        gc,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )
    if (
        live_before["content_hash"] != expected_destination_snapshot.get("content_hash")
        or live_before["headers_o_plus"] != expected_destination_snapshot.get("headers_o_plus")
    ):
        raise RuntimeError(
            "Stale destination detected: the Master Google Sheet changed after your preview. "
            "Re-run preview before synchronizing."
        )

    if live_before["headers_a_to_n"] != list(df_export.columns):
        raise ValueError(
            "Target worksheet A1:N1 headers do not match df_export columns. "
            f"Sheet={live_before['headers_a_to_n']} | Export={list(df_export.columns)}"
        )

    backup_path = save_local_export_backup(df_export, export_dir=export_dir)
    upload_master_export_a_to_n(
        gc=gc,
        df_export=df_export,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )

    live_after = capture_destination_state(
        gc,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )
    expected_body = _normalize_sheet_rows(
        df_export.fillna("").astype(str).values.tolist(),
        14,
    )
    actual_body = live_after["body_rows_a_to_n"]

    headers_match = live_after["headers_a_to_n"] == list(df_export.columns)
    o_to_z_intact = live_after["headers_o_plus"] == expected_destination_snapshot.get("headers_o_plus")
    values_match = actual_body == expected_body
    verification_passed = headers_match and o_to_z_intact and values_match

    verification = {
        "passed": verification_passed,
        "headers_match": headers_match,
        "o_to_z_intact": o_to_z_intact,
        "values_match": values_match,
        "expected_rows": len(expected_body),
        "actual_rows": len(actual_body),
    }

    report_result, report_error, reporting_ok = _publish_reports_for_sync(
        gc=gc,
        registry=registry,
        df_collected=df_collected,
        collection_errors=collection_errors,
        validation_report=validation_report,
        reconciliation_result=reconciliation_result,
        df_export=df_export,
        backup_path=backup_path,
        batch_info=batch_info,
        report_spreadsheet_id=report_spreadsheet_id,
        enable_sheets_reporting=enable_sheets_reporting,
        reports_dir=reports_dir,
    )

    if verification_passed and reporting_ok:
        overall_status = "SUCCESS"
    elif not verification_passed:
        overall_status = "VERIFICATION_FAILED"
    else:
        overall_status = "PARTIAL_FAILURE"

    retry_context = (
        _build_verified_retry_context(
            run_id=batch_info["run_context"]["run_id"],
            batch_hash=batch_info["batch_hash"],
            backup_path=backup_path,
            spreadsheet_id=spreadsheet_id,
            worksheet_gid=worksheet_gid,
            report_spreadsheet_id=report_spreadsheet_id,
            verification=verification,
            batch_info=batch_info,
            registry=registry,
            df_collected=df_collected,
            collection_errors=collection_errors,
            validation_report=validation_report,
            reconciliation_result=reconciliation_result,
        )
        if overall_status == "PARTIAL_FAILURE"
        else None
    )

    return {
        "status": overall_status,
        "run_id": batch_info["run_context"]["run_id"],
        "batch_hash": batch_info["batch_hash"],
        "backup_path": backup_path,
        "verification": verification,
        "report_result": report_result,
        "report_error": report_error,
        "retry_context": retry_context,
    }


def _canonicalize_for_hash(value: object) -> object:
    """Deterministically serialize supported Python/pandas structures or fail closed."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return {"__float__": "NaN"}
        if math.isinf(value):
            raise TypeError("Infinite float values are not supported in reporting payload fingerprint.")
        return value
    if isinstance(value, Path):
        return {"__path__": str(value)}
    if isinstance(value, pd.DataFrame):
        return {
            "__dataframe__": True,
            "columns": [str(c) for c in value.columns],
            "rows": [
                [
                    "" if (cell is None or (isinstance(cell, float) and pd.isna(cell))) else str(cell)
                    for cell in row
                ]
                for row in value.itertuples(index=False, name=None)
            ],
        }
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda item: str(item[0]))
        out: dict[str, object] = {}
        for k, v in items:
            sk = str(k)
            if sk in out:
                raise TypeError(f"Duplicate stringified dict key '{sk}' in reporting payload.")
            out[sk] = _canonicalize_for_hash(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_canonicalize_for_hash(item) for item in value]
    if isinstance(value, (set, frozenset)):
        serialized = [_canonicalize_for_hash(item) for item in value]
        return sorted(serialized, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    raise TypeError(f"Unsupported type in reporting payload fingerprint: {type(value).__name__}")


def _clone_reporting_value(value: object) -> object:
    """Deep-clone nested dicts/lists/DataFrames so caller mutations cannot affect snapshots."""
    if isinstance(value, pd.DataFrame):
        return value.copy(deep=True)
    if isinstance(value, dict):
        return {k: _clone_reporting_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_reporting_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_clone_reporting_value(item) for item in value)
    return copy.deepcopy(value)


def _compute_reporting_payload_hash(
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
    batch_info: dict,
    report_spreadsheet_id: str,
) -> str:
    canonical = _canonicalize_for_hash({
        "registry": registry,
        "df_collected": df_collected,
        "collection_errors": collection_errors,
        "validation_report": validation_report,
        "reconciliation_result": reconciliation_result,
        "batch_info": {
            "batch_hash": batch_info.get("batch_hash", ""),
            "run_context": batch_info.get("run_context", {}),
            "reused": bool(batch_info.get("reused", False)),
        },
        "report_spreadsheet_id": str(report_spreadsheet_id),
    })
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compute_retry_seal(
    run_id: str,
    batch_hash: str,
    report_payload_hash: str,
    backup_path: Path,
    spreadsheet_id: str,
    worksheet_gid: int,
    report_spreadsheet_id: str,
) -> str:
    payload = json.dumps(
        {
            "run_id": run_id,
            "batch_hash": batch_hash,
            "report_payload_hash": report_payload_hash,
            "backup_path": str(backup_path),
            "spreadsheet_id": spreadsheet_id,
            "worksheet_gid": int(worksheet_gid),
            "report_spreadsheet_id": str(report_spreadsheet_id),
            "verified": True,
        },
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hmac.new(_RETRY_SEAL_KEY, payload, hashlib.sha256).hexdigest()


def _build_verified_retry_context(
    run_id: str,
    batch_hash: str,
    backup_path: Path,
    spreadsheet_id: str,
    worksheet_gid: int,
    report_spreadsheet_id: str,
    verification: dict,
    batch_info: dict,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
) -> dict:
    batch_copy = {
        "batch_hash": batch_info["batch_hash"],
        "run_context": dict(batch_info["run_context"]),
        "reused": bool(batch_info.get("reused", False)),
    }
    report_payload_hash = _compute_reporting_payload_hash(
        registry=registry,
        df_collected=df_collected,
        collection_errors=collection_errors,
        validation_report=validation_report,
        reconciliation_result=reconciliation_result,
        batch_info=batch_copy,
        report_spreadsheet_id=report_spreadsheet_id,
    )
    snapshot = {
        "registry": _clone_reporting_value(registry),
        "df_collected": _clone_reporting_value(df_collected),
        "collection_errors": _clone_reporting_value(collection_errors),
        "validation_report": _clone_reporting_value(validation_report),
        "reconciliation_result": _clone_reporting_value(reconciliation_result),
    }
    return {
        "run_id": run_id,
        "batch_hash": batch_hash,
        "report_payload_hash": report_payload_hash,
        "backup_path": str(backup_path),
        "spreadsheet_id": spreadsheet_id,
        "worksheet_gid": int(worksheet_gid),
        "report_spreadsheet_id": str(report_spreadsheet_id),
        "verification": dict(verification),
        "batch_info": batch_copy,
        "snapshot": snapshot,
        "seal": _compute_retry_seal(
            run_id=run_id,
            batch_hash=batch_hash,
            report_payload_hash=report_payload_hash,
            backup_path=backup_path,
            spreadsheet_id=spreadsheet_id,
            worksheet_gid=worksheet_gid,
            report_spreadsheet_id=report_spreadsheet_id,
        ),
    }


def _publish_reports_for_sync(
    gc: gspread.Client,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
    df_export: pd.DataFrame,
    backup_path: Path,
    batch_info: dict,
    report_spreadsheet_id: str,
    enable_sheets_reporting: bool,
    reports_dir: Path,
) -> tuple[dict | None, str | None, bool]:
    report_error: str | None = None
    report_result: dict | None = None
    try:
        report_result = save_and_publish_execution_reports(
            registry=registry,
            df_collected=df_collected,
            collection_errors=collection_errors,
            validation_report=validation_report,
            reconciliation=reconciliation_result,
            df_final_export=df_export,
            backup_path=backup_path,
            reports_dir=reports_dir,
            gc=gc,
            report_spreadsheet_id=report_spreadsheet_id,
            enable_sheets_upload=enable_sheets_reporting,
            run_context=batch_info["run_context"],
        )
    except Exception as exc:
        report_error = f"{type(exc).__name__}: {exc}"

    summary = report_result.get("summary", {}) if isinstance(report_result, dict) else {}
    sheets_status = str(summary.get("sheets_reporting_status", "FAILED"))
    sheets_errors = str(summary.get("sheets_reporting_errors", "")).strip()
    if report_error is None and sheets_errors:
        report_error = sheets_errors

    if report_error is not None and not enable_sheets_reporting:
        reporting_ok = False
    elif not enable_sheets_reporting:
        reporting_ok = report_error is None and sheets_status == "DISABLED"
    else:
        reporting_ok = report_error is None and sheets_status == "SUCCESS"

    return report_result, report_error, reporting_ok


def retry_execution_reports(
    role: str | None,
    previous_sync_result: dict | None,
    gc: gspread.Client,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
    df_export: pd.DataFrame,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
    enable_sheets_reporting: bool = True,
    reports_dir: Path = REPORTS_DIR,
) -> dict:
    """Retry report publishing only after a verified Master write without touching Master A:N."""
    assert_admin_role(role, "Retry Execution Reports")

    if not isinstance(previous_sync_result, dict):
        raise PermissionError("Verified execution context is required to retry execution reports.")

    retry_ctx = previous_sync_result.get("retry_context")
    if not isinstance(retry_ctx, dict):
        raise PermissionError(
            "Cannot retry execution reports without a verified partial-failure retry_context."
        )

    verification = retry_ctx.get("verification")
    if not isinstance(verification, dict) or verification.get("passed") is not True:
        raise PermissionError("Cannot retry reports because the Master write was not verified.")

    run_id = str(retry_ctx.get("run_id", ""))
    batch_hash = str(retry_ctx.get("batch_hash", ""))
    report_payload_hash = str(retry_ctx.get("report_payload_hash", ""))
    backup_path_str = str(retry_ctx.get("backup_path", ""))
    sealed_report_sid = str(retry_ctx.get("report_spreadsheet_id", ""))
    if not run_id or not batch_hash or not report_payload_hash or not backup_path_str:
        raise ValueError(
            "Incomplete verified retry_context; missing run_id, batch_hash, report_payload_hash, or backup_path."
        )

    if str(report_spreadsheet_id) != sealed_report_sid:
        raise PermissionError("Report spreadsheet destination does not match verified retry_context.")

    expected_seal = _compute_retry_seal(
        run_id=run_id,
        batch_hash=batch_hash,
        report_payload_hash=report_payload_hash,
        backup_path=Path(backup_path_str),
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
        report_spreadsheet_id=sealed_report_sid,
    )
    if not hmac.compare_digest(expected_seal, str(retry_ctx.get("seal", ""))):
        raise PermissionError("Invalid or mismatched verified retry_context seal.")

    batch_info = retry_ctx.get("batch_info")
    snapshot = retry_ctx.get("snapshot")
    if not isinstance(batch_info, dict) or not isinstance(snapshot, dict):
        raise ValueError("Malformed verified retry_context; missing batch_info or snapshot.")

    snapshot_payload_hash = _compute_reporting_payload_hash(
        registry=snapshot.get("registry"),
        df_collected=snapshot.get("df_collected"),
        collection_errors=snapshot.get("collection_errors"),
        validation_report=snapshot.get("validation_report"),
        reconciliation_result=snapshot.get("reconciliation_result"),
        batch_info=batch_info,
        report_spreadsheet_id=sealed_report_sid,
    )
    if not hmac.compare_digest(snapshot_payload_hash, report_payload_hash):
        raise PermissionError("Verified retry_context snapshot failed integrity check.")

    actual_batch_hash = compute_export_batch_hash(df_export)
    if actual_batch_hash != batch_hash:
        raise ValueError(
            "Export payload changed since the verified Master write; start a new preview/sync instead."
        )

    caller_payload_hash = _compute_reporting_payload_hash(
        registry=registry,
        df_collected=df_collected,
        collection_errors=collection_errors,
        validation_report=validation_report,
        reconciliation_result=reconciliation_result,
        batch_info=batch_info,
        report_spreadsheet_id=report_spreadsheet_id,
    )
    if not hmac.compare_digest(caller_payload_hash, report_payload_hash):
        raise ValueError(
            "Reporting inputs do not match the verified execution context; retry rejected."
        )

    backup_path = Path(backup_path_str)

    report_result, report_error, reporting_ok = _publish_reports_for_sync(
        gc=gc,
        registry=_clone_reporting_value(snapshot["registry"]),
        df_collected=_clone_reporting_value(snapshot["df_collected"]),
        collection_errors=_clone_reporting_value(snapshot["collection_errors"]),
        validation_report=_clone_reporting_value(snapshot["validation_report"]),
        reconciliation_result=_clone_reporting_value(snapshot["reconciliation_result"]),
        df_export=df_export,
        backup_path=backup_path,
        batch_info=batch_info,
        report_spreadsheet_id=sealed_report_sid,
        enable_sheets_reporting=enable_sheets_reporting,
        reports_dir=reports_dir,
    )

    overall_status = "SUCCESS" if reporting_ok else "PARTIAL_FAILURE"
    return {
        "status": overall_status,
        "run_id": run_id,
        "batch_hash": batch_hash,
        "backup_path": backup_path,
        "verification": dict(verification),
        "report_result": report_result,
        "report_error": report_error,
        "retry_context": retry_ctx if overall_status == "PARTIAL_FAILURE" else None,
    }


def compute_reconcile_input_hash(
    df_users: pd.DataFrame | None,
    df_master_baseline: pd.DataFrame | None,
    df_collected: pd.DataFrame | None,
    include_unreturned: bool,
    include_conflicted_baseline: bool,
) -> str:
    """Compute a deterministic fingerprint of Step 2 inputs and options."""
    if df_users is None or df_master_baseline is None or df_collected is None:
        return ""
    canonical = _canonicalize_for_hash({
        "df_users": df_users,
        "df_master_baseline": df_master_baseline,
        "df_collected": df_collected,
        "include_unreturned": bool(include_unreturned),
        "include_conflicted_baseline": bool(include_conflicted_baseline),
    })
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_preview_source_hash(
    reconciliation: dict | None,
    df_users: pd.DataFrame | None,
) -> str:
    """Compute a deterministic fingerprint of the reconciliation + user baseline inputs to preview."""
    if not isinstance(reconciliation, dict) or df_users is None:
        return ""
    canonical = _canonicalize_for_hash({
        "reconciliation": reconciliation,
        "df_users": df_users,
    })
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _count_blocking_validation_errors(validation_report: dict | None) -> int:
    if not isinstance(validation_report, dict):
        return 0
    v_sum = validation_report.get("summary", {})
    blocking_keys = (
        "missing_columns_count",
        "missing_employee_id",
        "missing_evaluator_id",
        "unknown_user_ids",
        "self_evaluations",
        "invalid_relationships",
    )
    return sum(int(v_sum.get(k, 0) or 0) for k in blocking_keys)


def evaluate_step4_readiness(
    role: str | None,
    df_users: pd.DataFrame | None,
    df_master_baseline: pd.DataFrame | None,
    df_collected: pd.DataFrame | None,
    registry: dict | None,
    collection_errors: list[dict] | None,
    validation_reconcile: dict | None,
    include_unreturned: bool,
    include_conflicted_baseline: bool,
    reconcile_input_hash: str | None,
    export_preview: dict | None,
    preview_reconcile_hash: str | None,
    ack_partial_collection: bool = False,
    ack_conflicts: bool = False,
    ack_rejected: bool = False,
) -> dict:
    """Evaluate all Step 4 prerequisites, blocking issues, and required acknowledgments."""
    blocking_reasons: list[str] = []
    required_acks: list[str] = []

    if role != "admin":
        blocking_reasons.append("Admin authorization is required.")
    if df_users is None or df_master_baseline is None:
        blocking_reasons.append("Valid baseline checkpoints (standardized_users & master_relationships) are required.")
    if df_collected is None:
        blocking_reasons.append("Team collection results are required.")
    if not isinstance(registry, dict) or not registry:
        blocking_reasons.append("Team registry from collection is missing.")

    expected_rec_hash = compute_reconcile_input_hash(
        df_users, df_master_baseline, df_collected, include_unreturned, include_conflicted_baseline
    )
    if validation_reconcile is None:
        blocking_reasons.append("Validation and reconciliation results are required.")
    elif not expected_rec_hash or reconcile_input_hash != expected_rec_hash:
        blocking_reasons.append(
            "Validation/reconciliation results are stale for the current checkpoints, collection, or options."
        )

    validation = validation_reconcile.get("validation", {}) if isinstance(validation_reconcile, dict) else {}
    reconciliation = validation_reconcile.get("reconciliation", {}) if isinstance(validation_reconcile, dict) else {}
    r_sum = reconciliation.get("summary", {}) if isinstance(reconciliation, dict) else {}

    blocking_val_count = _count_blocking_validation_errors(validation)
    if blocking_val_count > 0:
        blocking_reasons.append(
            f"Blocking validation errors remain ({blocking_val_count} issue(s)). Fix team data and re-collect."
        )

    errs = list(collection_errors or [])
    if errs and not ack_partial_collection:
        required_acks.append(
            f"Partial collection ({len(errs)} failed team(s)) must be explicitly acknowledged."
        )

    conflict_count = int(r_sum.get("conflict_rows", 0) or 0)
    if conflict_count > 0 and not ack_conflicts:
        required_acks.append(
            f"Reconciliation conflicts ({conflict_count} row(s)) must be explicitly reviewed and acknowledged."
        )

    rejected_count = int(r_sum.get("rejected_rows", 0) or 0)
    if rejected_count > 0 and not ack_rejected:
        required_acks.append(
            f"Rejected rows ({rejected_count} row(s)) must be explicitly reviewed and acknowledged."
        )

    can_preview = len(blocking_reasons) == 0 and len(required_acks) == 0

    preview_reasons: list[str] = []
    if export_preview is None:
        preview_reasons.append("Generate the Master export preview before synchronizing.")
    else:
        expected_prev_hash = compute_preview_source_hash(reconciliation, df_users)
        if not expected_prev_hash or preview_reconcile_hash != expected_prev_hash:
            preview_reasons.append("Export preview is stale; regenerate preview before synchronizing.")
        elif not export_preview.get("schema_match", False):
            preview_reasons.append("Target Master worksheet A1:N1 schema does not match the export columns.")

    can_sync = can_preview and len(preview_reasons) == 0
    return {
        "can_preview": can_preview,
        "can_sync": can_sync,
        "blocking_reasons": blocking_reasons,
        "required_acks": required_acks,
        "preview_reasons": preview_reasons,
        "blocking_validation_count": blocking_val_count,
        "collection_error_count": len(errs),
        "conflict_count": conflict_count,
        "rejected_count": rejected_count,
    }


STAGING_EDITABLE_COLUMNS = [
    "employee_user_id",
    "evaluator_user_id",
    "relationship_type",
    "strength",
    "status",
    "year",
    "Comment",
]


def _score_canonical_duplicate_row(row: dict, idx_pos: int) -> tuple:
    """Score duplicate rows deterministically: most complete valid record wins; lowest source row breaks ties."""
    emp_id = str(row.get("employee_user_id", "")).strip()
    eval_id = str(row.get("evaluator_user_id", "")).strip()
    rel = str(row.get("relationship_type", "")).strip()
    has_both_ids = int(bool(emp_id) and bool(eval_id))
    has_valid_rel = int(rel in VALID_RELATIONSHIP_TYPES)
    filled_fields = sum(
        1
        for col in ("status", "year", "strength", "employee_name", "evaluator_name")
        if str(row.get(col, "")).strip() != ""
    )
    raw_row_num = str(row.get("_source_row_number", "")).strip()
    row_num = int(raw_row_num) if raw_row_num.isdigit() else 10**9
    return (has_both_ids, has_valid_rel, filled_fields, -row_num, -idx_pos)


def preview_staging_duplicate_resolution(
    df_collected: pd.DataFrame,
    validation_report: dict,
) -> dict:
    """Deterministically select one canonical row per duplicate group and preview rows to drop."""
    if df_collected is None or df_collected.empty:
        return {"group_count": 0, "keep_count": 0, "drop_count": 0, "drop_indices": [], "preview_df": pd.DataFrame()}

    df_dup = validation_report.get("duplicate_records") if isinstance(validation_report, dict) else None
    if not isinstance(df_dup, pd.DataFrame) or df_dup.empty:
        return {"group_count": 0, "keep_count": 0, "drop_count": 0, "drop_indices": [], "preview_df": pd.DataFrame()}

    valid_indices = [idx for idx in df_dup.index if idx in df_collected.index]
    if not valid_indices:
        return {"group_count": 0, "keep_count": 0, "drop_count": 0, "drop_indices": [], "preview_df": pd.DataFrame()}

    subset = df_collected.loc[valid_indices].copy()
    groups: dict[tuple[str, str, str], list] = {}
    for idx, row in subset.iterrows():
        key = (
            str(row.get("employee_user_id", "")).strip(),
            str(row.get("evaluator_user_id", "")).strip(),
            str(row.get("relationship_type", "")).strip(),
        )
        groups.setdefault(key, []).append(idx)

    drop_indices: list = []
    preview_rows: list[dict] = []
    group_count = 0
    keep_count = 0
    for key, idx_list in groups.items():
        if len(idx_list) < 2:
            continue
        group_count += 1
        keep_count += 1
        scored = sorted(
            idx_list,
            key=lambda idx: _score_canonical_duplicate_row(
                subset.loc[idx].to_dict(),
                int(df_collected.index.get_loc(idx)) if idx in df_collected.index else 0,
            ),
            reverse=True,
        )
        keep_idx = scored[0]
        for idx in scored:
            row_dict = subset.loc[idx].to_dict()
            action = "KEEP" if idx == keep_idx else "DELETE"
            if action == "DELETE":
                drop_indices.append(idx)
            preview_rows.append({
                "Action": action,
                "employee_user_id": row_dict.get("employee_user_id", ""),
                "evaluator_user_id": row_dict.get("evaluator_user_id", ""),
                "relationship_type": row_dict.get("relationship_type", ""),
                "status": row_dict.get("status", ""),
                "year": row_dict.get("year", ""),
                "_source_team": row_dict.get("_source_team", ""),
                "_source_row_number": row_dict.get("_source_row_number", ""),
            })

    return {
        "group_count": group_count,
        "keep_count": keep_count,
        "drop_count": len(drop_indices),
        "drop_indices": drop_indices,
        "preview_df": pd.DataFrame(preview_rows),
    }


def apply_staging_duplicate_resolution(
    df_collected: pd.DataFrame,
    drop_indices: list,
) -> pd.DataFrame:
    """Remove flagged duplicate row indices from a copy of df_collected."""
    if df_collected is None:
        raise ValueError("df_collected must not be None.")
    if not drop_indices:
        return _normalize_dataframe_strings(df_collected)
    drop_set = set(drop_indices)
    kept = df_collected.loc[~df_collected.index.isin(drop_set)].copy()
    return _normalize_dataframe_strings(kept).reset_index(drop=True)


def preview_staging_category_deletion(
    df_collected: pd.DataFrame,
    validation_report: dict,
    issue_key: str,
) -> dict:
    """Return target indices and preview DataFrame for a validation issue category."""
    if df_collected is None or df_collected.empty:
        return {"issue_key": issue_key, "delete_count": 0, "target_indices": [], "preview_df": pd.DataFrame()}

    df_issue = validation_report.get(issue_key) if isinstance(validation_report, dict) else None
    if not isinstance(df_issue, pd.DataFrame) or df_issue.empty:
        return {"issue_key": issue_key, "delete_count": 0, "target_indices": [], "preview_df": pd.DataFrame()}

    target_indices = [idx for idx in df_issue.index if idx in df_collected.index]
    preview_df = df_collected.loc[target_indices].copy() if target_indices else pd.DataFrame()
    return {
        "issue_key": issue_key,
        "delete_count": len(target_indices),
        "target_indices": target_indices,
        "preview_df": preview_df,
    }


def apply_staging_category_deletion(
    df_collected: pd.DataFrame,
    target_indices: list,
) -> pd.DataFrame:
    """Delete target_indices from a copy of df_collected without mutating the input."""
    if df_collected is None:
        raise ValueError("df_collected must not be None.")
    if not target_indices:
        return _normalize_dataframe_strings(df_collected)
    drop_set = set(target_indices)
    kept = df_collected.loc[~df_collected.index.isin(drop_set)].copy()
    return _normalize_dataframe_strings(kept).reset_index(drop=True)


def apply_staging_manual_edits(
    df_collected: pd.DataFrame,
    edited_df: pd.DataFrame,
) -> tuple[pd.DataFrame, dict]:
    """Apply inline cell edits and Delete-marked row removals on a copy of df_collected."""
    if df_collected is None:
        raise ValueError("df_collected must not be None.")
    if edited_df is None or edited_df.empty:
        return _normalize_dataframe_strings(df_collected), {"modified_count": 0, "deleted_count": 0}

    updated = _normalize_dataframe_strings(df_collected).copy()
    delete_indices: list = []
    modified_count = 0

    for _, erow in edited_df.iterrows():
        raw_idx = erow.get("_staging_idx", None)
        if raw_idx is None or raw_idx == "" or pd.isna(raw_idx):
            continue
        idx = int(raw_idx) if str(raw_idx).strip().lstrip("-").isdigit() else raw_idx
        if idx not in updated.index:
            continue

        del_flag = erow.get("Delete", False)
        if isinstance(del_flag, str):
            del_flag = del_flag.strip().lower() in ("true", "1", "yes")
        if bool(del_flag):
            delete_indices.append(idx)
            continue

        row_changed = False
        for col in STAGING_EDITABLE_COLUMNS:
            if col in edited_df.columns and col in updated.columns:
                raw_val = erow.get(col, "")
                new_val = "" if raw_val is None or (isinstance(raw_val, float) and pd.isna(raw_val)) else str(raw_val).strip()
                old_val = str(updated.at[idx, col]).strip()
                if new_val != old_val:
                    updated.at[idx, col] = new_val
                    row_changed = True
        if row_changed:
            modified_count += 1

    if delete_indices:
        updated = updated.loc[~updated.index.isin(set(delete_indices))].copy()

    return _normalize_dataframe_strings(updated).reset_index(drop=True), {
        "modified_count": modified_count,
        "deleted_count": len(delete_indices),
    }


def commit_staging_changes_and_revalidate(
    role: str | None,
    df_original_collected: pd.DataFrame,
    df_candidate_collected: pd.DataFrame,
    df_users: pd.DataFrame,
    df_master_baseline: pd.DataFrame | None,
    action_label: str,
    action_details: str,
    include_unreturned: bool = False,
    include_conflicted_baseline: bool = False,
    save_to_cache: bool = False,
    cache_spreadsheet_id: str = "",
    cache_worksheet_name: str = COLLECTED_CACHE_WORKSHEET_NAME,
    gc: gspread.Client | None = None,
) -> dict:
    """Atomically validate, optionally persist to Google Sheet cache, and re-run Step 2 reconciliation."""
    assert_admin_role(role, "modify staging evaluation records")
    if df_original_collected is None or df_candidate_collected is None:
        raise ValueError("Both original and candidate collected DataFrames are required.")
    if df_users is None:
        raise ValueError("Standardized users baseline is required.")

    candidate_norm = _normalize_dataframe_strings(df_candidate_collected)
    expected_cols = EVALUATION_COLUMNS + _COLLECTION_METADATA_COLUMNS
    missing_cols = [c for c in expected_cols if c not in candidate_norm.columns]
    if missing_cols:
        raise ValueError(f"Staging update aborted: missing required columns {missing_cols}.")

    master_base = df_master_baseline if df_master_baseline is not None else candidate_norm

    val_rec = run_formalize_validation_and_reconciliation(
        df_collected=candidate_norm,
        df_master_baseline=master_base,
        df_standardized_users=df_users,
        include_unreturned=include_unreturned,
        include_conflicted_baseline=include_conflicted_baseline,
    )
    new_rec_hash = compute_reconcile_input_hash(
        df_users=df_users,
        df_master_baseline=master_base,
        df_collected=candidate_norm,
        include_unreturned=include_unreturned,
        include_conflicted_baseline=include_conflicted_baseline,
    )

    cache_result = None
    if save_to_cache and str(cache_spreadsheet_id or COLLECTED_CACHE_SPREADSHEET_ID).strip():
        if candidate_norm.empty:
            raise ValueError(
                "Staging update aborted: cannot save empty dataset to Google Sheet cache."
            )
        try:
            cache_result = save_collected_teams_to_sheet(
                df_collected=candidate_norm,
                spreadsheet_id=cache_spreadsheet_id,
                worksheet_name=cache_worksheet_name,
                gc=gc,
            )
        except Exception as error:
            raise RuntimeError(
                f"Google Sheet cache save failed ({type(error).__name__}): {error}. "
                "Staging changes were rolled back."
            ) from error

    blocking_after = _count_blocking_validation_errors(val_rec.get("validation", {}))
    v_sum = val_rec.get("validation", {}).get("summary", {})
    audit_entry = {
        "timestamp": now_phnom_penh().strftime("%Y-%m-%d %H:%M:%S"),
        "action": str(action_label).strip(),
        "details": str(action_details).strip(),
        "before_rows": len(df_original_collected),
        "after_rows": len(candidate_norm),
        "blocking_errors_after": blocking_after,
        "duplicate_warnings_after": int(v_sum.get("duplicate_records", 0) or 0),
        "cache_saved": bool(cache_result),
    }

    return {
        "df_collected": candidate_norm,
        "df_users": _normalize_dataframe_strings(df_users),
        "validation_reconcile": val_rec,
        "reconcile_input_hash": new_rec_hash,
        "cache_result": cache_result,
        "audit_entry": audit_entry,
    }


_CANONICAL_REL_LOWER_MAP = {
    "peer": "Peer",
    "supervisor": "Supervisor",
    "subordinate": "Subordinate",
}


def suggest_relationship_type_fix(raw_value: object) -> str:
    """Suggest a canonical relationship_type ('Peer', 'Supervisor', 'Subordinate') for a typo."""
    cleaned = "" if raw_value is None or (isinstance(raw_value, float) and pd.isna(raw_value)) else str(raw_value).strip()
    if not cleaned:
        return ""
    canonical, _, _ = normalize_relationship_type(cleaned)
    if canonical in VALID_RELATIONSHIP_TYPES:
        return canonical
    matches = difflib.get_close_matches(
        cleaned.lower(),
        list(_CANONICAL_REL_LOWER_MAP.keys()),
        n=1,
        cutoff=0.6,
    )
    if matches:
        return _CANONICAL_REL_LOWER_MAP[matches[0]]
    return ""


def preview_relationship_typo_fixes(
    df_collected: pd.DataFrame,
    validation_report: dict,
) -> dict:
    """Build suggested canonical relationship_type fixes for invalid_relationships rows."""
    if df_collected is None or df_collected.empty:
        return {"fixable_count": 0, "unmatched_count": 0, "updates": {}, "preview_df": pd.DataFrame()}

    df_inv = validation_report.get("invalid_relationships") if isinstance(validation_report, dict) else None
    if not isinstance(df_inv, pd.DataFrame) or df_inv.empty:
        return {"fixable_count": 0, "unmatched_count": 0, "updates": {}, "preview_df": pd.DataFrame()}

    updates: dict = {}
    preview_rows: list[dict] = []
    unmatched = 0
    for idx in df_inv.index:
        if idx not in df_collected.index:
            continue
        row = df_collected.loc[idx].to_dict()
        current_rel = str(row.get("relationship_type", "")).strip()
        suggested = suggest_relationship_type_fix(current_rel)
        if suggested and suggested != current_rel:
            updates[idx] = suggested
            preview_rows.append({
                "employee_user_id": row.get("employee_user_id", ""),
                "evaluator_user_id": row.get("evaluator_user_id", ""),
                "Current": current_rel,
                "Suggested": suggested,
                "_source_team": row.get("_source_team", ""),
                "_source_row_number": row.get("_source_row_number", ""),
            })
        else:
            unmatched += 1

    return {
        "fixable_count": len(updates),
        "unmatched_count": unmatched,
        "updates": updates,
        "preview_df": pd.DataFrame(preview_rows),
    }


def apply_relationship_typo_fixes(
    df_collected: pd.DataFrame,
    updates: dict,
) -> pd.DataFrame:
    """Apply suggested relationship_type fixes to a copy of df_collected."""
    if df_collected is None:
        raise ValueError("df_collected must not be None.")
    if not updates:
        return _normalize_dataframe_strings(df_collected)
    updated = _normalize_dataframe_strings(df_collected).copy()
    for idx, canonical_rel in updates.items():
        if idx in updated.index and canonical_rel in VALID_RELATIONSHIP_TYPES:
            updated.at[idx, "relationship_type"] = canonical_rel
    return _normalize_dataframe_strings(updated)


def preview_wrong_team_groups(
    df_collected: pd.DataFrame,
    df_users: pd.DataFrame,
    validation_report: dict,
) -> list[dict]:
    """Group wrong_team_records by (employee_user_id, expected_team, _source_team)."""
    if df_collected is None or df_collected.empty or df_users is None or df_users.empty:
        return []
    df_wrong = validation_report.get("wrong_team_records") if isinstance(validation_report, dict) else None
    if not isinstance(df_wrong, pd.DataFrame) or df_wrong.empty:
        return []

    team_map = (
        df_users.assign(
            _uid=df_users["user_id"].astype(str).str.strip(),
            _team=df_users["team"].astype(str).str.strip(),
        )
        .drop_duplicates(subset=["_uid"])
        .set_index("_uid")["_team"]
        .to_dict()
    )
    groups: dict[tuple[str, str, str], list] = {}
    for idx in df_wrong.index:
        if idx not in df_collected.index:
            continue
        row = df_collected.loc[idx]
        emp_id = str(row.get("employee_user_id", "")).strip()
        src_team = str(row.get("_source_team", "")).strip()
        exp_team = team_map.get(emp_id, "")
        groups.setdefault((emp_id, exp_team, src_team), []).append(idx)

    return [
        {
            "employee_user_id": emp_id,
            "expected_team": exp_team,
            "source_team": src_team,
            "row_count": len(indices),
            "indices": indices,
        }
        for (emp_id, exp_team, src_team), indices in sorted(groups.items())
    ]


def apply_wrong_team_resolution(
    df_collected: pd.DataFrame,
    df_users: pd.DataFrame,
    target_indices: list,
    strategy: str,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Resolve wrong_team_records by keeping expected_team, accepting source_team, or deleting rows."""
    if df_collected is None or df_users is None:
        raise ValueError("df_collected and df_users are required.")
    valid_strategies = {"use_expected_team", "use_source_team", "delete_rows"}
    if strategy not in valid_strategies:
        raise ValueError(f"Unsupported wrong-team strategy: {strategy}")

    cand_coll = _normalize_dataframe_strings(df_collected).copy()
    cand_users = _normalize_dataframe_strings(df_users).copy()
    idx_set = {idx for idx in target_indices if idx in cand_coll.index}
    if not idx_set:
        return cand_coll, cand_users

    if strategy == "delete_rows":
        kept = cand_coll.loc[~cand_coll.index.isin(idx_set)].copy()
        return _normalize_dataframe_strings(kept).reset_index(drop=True), cand_users

    if strategy == "use_expected_team":
        team_map = (
            cand_users.assign(
                _uid=cand_users["user_id"].astype(str).str.strip(),
                _team=cand_users["team"].astype(str).str.strip(),
            )
            .drop_duplicates(subset=["_uid"])
            .set_index("_uid")["_team"]
            .to_dict()
        )
        affected_emps = {
            str(cand_coll.at[idx, "employee_user_id"]).strip()
            for idx in idx_set
            if str(cand_coll.at[idx, "employee_user_id"]).strip()
        }
        drop_mask = pd.Series(False, index=cand_coll.index)
        for emp_id in affected_emps:
            exp_team = team_map.get(emp_id, "")
            if not exp_team:
                continue
            emp_mask = cand_coll["employee_user_id"].astype(str).str.strip() == emp_id
            has_expected_rows = bool((emp_mask & (cand_coll["_source_team"].astype(str).str.strip() == exp_team)).any())
            if has_expected_rows:
                # Expected team already has rows: delete rows from any other _source_team
                drop_mask = drop_mask | (emp_mask & (cand_coll["_source_team"].astype(str).str.strip() != exp_team))
            else:
                # Expected team has no rows yet: reassign target rows to expected_team
                for idx in idx_set:
                    if str(cand_coll.at[idx, "employee_user_id"]).strip() == emp_id:
                        cand_coll.at[idx, "_source_team"] = exp_team
                        if "employee_team" in cand_coll.columns:
                            cand_coll.at[idx, "employee_team"] = exp_team
        if drop_mask.any():
            cand_coll = cand_coll.loc[~drop_mask].copy().reset_index(drop=True)
        return _normalize_dataframe_strings(cand_coll), cand_users

    # strategy == "use_source_team": assign user's team to _source_team & remove other teams' rows
    emp_to_source: dict[str, str] = {}
    for idx in idx_set:
        emp_id = str(cand_coll.at[idx, "employee_user_id"]).strip()
        src_team = str(cand_coll.at[idx, "_source_team"]).strip()
        if emp_id and src_team:
            emp_to_source[emp_id] = src_team

    drop_mask = pd.Series(False, index=cand_coll.index)
    for emp_id, winning_team in emp_to_source.items():
        emp_mask = cand_coll["employee_user_id"].astype(str).str.strip() == emp_id
        other_team_mask = emp_mask & (cand_coll["_source_team"].astype(str).str.strip() != winning_team)
        drop_mask = drop_mask | other_team_mask
        if "employee_team" in cand_coll.columns:
            keep_mask = emp_mask & (cand_coll["_source_team"].astype(str).str.strip() == winning_team)
            cand_coll.loc[keep_mask, "employee_team"] = winning_team

    if drop_mask.any():
        cand_coll = cand_coll.loc[~drop_mask].copy().reset_index(drop=True)

    for uidx, urow in cand_users.iterrows():
        uid = str(urow.get("user_id", "")).strip()
        if uid in emp_to_source:
            cand_users.at[uidx, "team"] = emp_to_source[uid]

    return _normalize_dataframe_strings(cand_coll), _normalize_dataframe_strings(cand_users)


def preview_incomplete_evaluation_autofill(
    df_collected: pd.DataFrame,
    df_users: pd.DataFrame,
    validation_report: dict,
    default_year: str = DEFAULT_EVALUATION_YEAR,
    default_status: str = "ACTIVE",
    default_strength: str = DEFAULT_RELATIONSHIP_STRENGTH,
) -> dict:
    """Suggest relationship_type (via standardized_users hierarchy), year, and status for incomplete rows."""
    if df_collected is None or df_collected.empty:
        return {"fixable_count": 0, "updates": {}, "preview_df": pd.DataFrame()}

    df_inc = validation_report.get("incomplete_evaluations") if isinstance(validation_report, dict) else None
    if not isinstance(df_inc, pd.DataFrame) or df_inc.empty:
        return {"fixable_count": 0, "updates": {}, "preview_df": pd.DataFrame()}

    sup_map: dict[str, str] = {}
    if isinstance(df_users, pd.DataFrame) and not df_users.empty and "user_id" in df_users.columns:
        sup_col = "user_supervisor_id" if "user_supervisor_id" in df_users.columns else None
        if sup_col:
            sup_map = (
                df_users.assign(
                    _uid=df_users["user_id"].astype(str).str.strip(),
                    _sup=df_users[sup_col].astype(str).str.strip(),
                )
                .drop_duplicates(subset=["_uid"])
                .set_index("_uid")["_sup"]
                .to_dict()
            )

    clean_year = str(default_year).strip()
    clean_status = str(default_status).strip()
    clean_strength = str(default_strength).strip()

    updates: dict = {}
    preview_rows: list[dict] = []
    for idx in df_inc.index:
        if idx not in df_collected.index:
            continue
        row = df_collected.loc[idx].to_dict()
        emp_id = str(row.get("employee_user_id", "")).strip()
        eval_id = str(row.get("evaluator_user_id", "")).strip()
        cur_rel = str(row.get("relationship_type", "")).strip()
        cur_status = str(row.get("status", "")).strip()
        cur_year = str(row.get("year", "")).strip()
        cur_strength = str(row.get("strength", "")).strip()

        row_patch: dict[str, str] = {}
        if not cur_rel and emp_id and eval_id:
            if eval_id == sup_map.get(emp_id, ""):
                row_patch["relationship_type"] = "Supervisor"
            elif emp_id == sup_map.get(eval_id, ""):
                row_patch["relationship_type"] = "Subordinate"
            else:
                row_patch["relationship_type"] = "Peer"

        if not cur_year and clean_year:
            row_patch["year"] = clean_year
        if not cur_status and clean_status:
            row_patch["status"] = clean_status
        if not cur_strength and clean_strength and "strength" in df_collected.columns:
            row_patch["strength"] = clean_strength

        if row_patch:
            updates[idx] = row_patch
            preview_rows.append({
                "employee_user_id": emp_id,
                "evaluator_user_id": eval_id,
                "relationship_type": row_patch.get("relationship_type", cur_rel),
                "status": row_patch.get("status", cur_status),
                "year": row_patch.get("year", cur_year),
                "strength": row_patch.get("strength", cur_strength),
                "_source_team": row.get("_source_team", ""),
            })

    return {
        "fixable_count": len(updates),
        "updates": updates,
        "preview_df": pd.DataFrame(preview_rows),
    }


def apply_incomplete_evaluation_autofill(
    df_collected: pd.DataFrame,
    updates: dict,
) -> pd.DataFrame:
    """Apply suggested relationship_type, year, status, and strength values only to blank cells."""
    if df_collected is None:
        raise ValueError("df_collected must not be None.")
    if not updates:
        return _normalize_dataframe_strings(df_collected)

    updated = _normalize_dataframe_strings(df_collected).copy()
    for idx, patch in updates.items():
        if idx not in updated.index:
            continue
        for col, val in patch.items():
            if col in updated.columns and not str(updated.at[idx, col]).strip():
                updated.at[idx, col] = str(val).strip()
    return _normalize_dataframe_strings(updated)


def preview_conflict_resolution(
    df_collected: pd.DataFrame,
    df_users: pd.DataFrame,
    reconciliation_result: dict,
) -> dict:
    """Resolve conflicting (employee, evaluator) pairs using hierarchy truth: true Subordinate > Supervisor > Peer."""
    if df_collected is None or df_collected.empty:
        return {"group_count": 0, "keep_count": 0, "drop_count": 0, "drop_indices": [], "preview_df": pd.DataFrame()}

    df_conf = reconciliation_result.get("df_conflicts") if isinstance(reconciliation_result, dict) else None
    if not isinstance(df_conf, pd.DataFrame) or df_conf.empty:
        return {"group_count": 0, "keep_count": 0, "drop_count": 0, "drop_indices": [], "preview_df": pd.DataFrame()}

    sup_map: dict[str, str] = {}
    if isinstance(df_users, pd.DataFrame) and not df_users.empty and "user_id" in df_users.columns and "user_supervisor_id" in df_users.columns:
        sup_map = (
            df_users.assign(
                _uid=df_users["user_id"].astype(str).str.strip(),
                _sup=df_users["user_supervisor_id"].astype(str).str.strip(),
            )
            .drop_duplicates(subset=["_uid"])
            .set_index("_uid")["_sup"]
            .to_dict()
        )

    conflict_pairs = {
        (
            str(r.get("employee_user_id", "")).strip(),
            str(r.get("evaluator_user_id", "")).strip(),
        )
        for _, r in df_conf.iterrows()
    }

    groups: dict[tuple[str, str], list] = {}
    for idx, row in df_collected.iterrows():
        pair = (
            str(row.get("employee_user_id", "")).strip(),
            str(row.get("evaluator_user_id", "")).strip(),
        )
        if pair in conflict_pairs:
            groups.setdefault(pair, []).append(idx)

    drop_indices: list = []
    preview_rows: list[dict] = []
    group_count = 0
    keep_count = 0

    for (emp_id, eval_id), idx_list in sorted(groups.items()):
        if len(idx_list) < 2:
            continue
        group_count += 1
        keep_count += 1

        rels_present = {str(df_collected.at[i, "relationship_type"]).strip() for i in idx_list}
        is_true_sub = bool(emp_id and eval_id and sup_map.get(eval_id, "") == emp_id)
        is_true_sup = bool(emp_id and eval_id and sup_map.get(emp_id, "") == eval_id)

        if is_true_sub and "Subordinate" in rels_present:
            winning_rel = "Subordinate"
            reason = "True Subordinate in standardized_users"
        elif is_true_sup and "Supervisor" in rels_present:
            winning_rel = "Supervisor"
            reason = "True Supervisor in standardized_users"
        elif "Peer" in rels_present:
            winning_rel = "Peer"
            reason = "Not Subordinate/Supervisor -> Peer takes precedence"
        else:
            winning_rel = ""
            reason = "Most complete record"

        candidates = [
            i for i in idx_list
            if not winning_rel or str(df_collected.at[i, "relationship_type"]).strip() == winning_rel
        ] or idx_list
        scored_keep = sorted(
            candidates,
            key=lambda i: _score_canonical_duplicate_row(
                df_collected.loc[i].to_dict(),
                int(df_collected.index.get_loc(i)),
            ),
            reverse=True,
        )[0]

        for i in idx_list:
            row_dict = df_collected.loc[i].to_dict()
            action = "KEEP" if i == scored_keep else "DELETE"
            if action == "DELETE":
                drop_indices.append(i)
            preview_rows.append({
                "Action": action,
                "employee_user_id": emp_id,
                "evaluator_user_id": eval_id,
                "relationship_type": row_dict.get("relationship_type", ""),
                "Hierarchy Check": reason,
                "_source_team": row_dict.get("_source_team", ""),
                "_source_row_number": row_dict.get("_source_row_number", ""),
            })

    return {
        "group_count": group_count,
        "keep_count": keep_count,
        "drop_count": len(drop_indices),
        "drop_indices": drop_indices,
        "preview_df": pd.DataFrame(preview_rows),
    }


def apply_conflict_resolution(
    df_collected: pd.DataFrame,
    drop_indices: list,
) -> pd.DataFrame:
    """Remove losing conflict rows from a copy of df_collected."""
    return apply_staging_duplicate_resolution(df_collected, drop_indices)


def _resolve_maintain_teams(
    df_collected: pd.DataFrame | None,
    df_baseline_users: pd.DataFrame | None,
) -> tuple[dict[str, str], dict[str, str], pd.DataFrame]:
    """Compare Baseline Team vs collected Maintain Team per employee, choosing the Maintain Team."""
    baseline_team_by_uid: dict[str, str] = {}
    baseline_name_by_uid: dict[str, str] = {}
    if df_baseline_users is not None and not df_baseline_users.empty:
        for _, row in df_baseline_users.iterrows():
            uid = str(row.get("user_id", "")).strip().upper()
            if not uid:
                continue
            baseline_team_by_uid[uid] = str(row.get("team", "")).strip()
            baseline_name_by_uid[uid] = str(row.get("user_eng_name", "")).strip()

    maintain_team_by_uid: dict[str, str] = {}
    if df_collected is not None and not df_collected.empty:
        team_counts_by_uid: dict[str, dict[str, int]] = {}
        name_by_uid: dict[str, str] = {}
        for _, row in df_collected.iterrows():
            uid = str(row.get("employee_user_id", "")).strip().upper()
            if not uid:
                continue
            src_team = str(row.get("_source_team", "")).strip()
            emp_team = str(row.get("employee_team", "")).strip()
            cand_team = src_team or emp_team
            if not cand_team:
                continue
            team_counts_by_uid.setdefault(uid, {})
            team_counts_by_uid[uid][cand_team] = team_counts_by_uid[uid].get(cand_team, 0) + 1
            ename = str(row.get("employee_name", "")).strip()
            if ename and uid not in name_by_uid:
                name_by_uid[uid] = ename

        for uid, counts in team_counts_by_uid.items():
            # Deterministic selection: highest collected row count, then alphabetical team name.
            # Never exclude base_team, otherwise applying an update ping-pongs on rerun.
            chosen = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            maintain_team_by_uid[uid] = chosen
            if uid not in baseline_name_by_uid and uid in name_by_uid:
                baseline_name_by_uid[uid] = name_by_uid[uid]

    comp_rows: list[dict[str, str]] = []
    for uid in sorted(maintain_team_by_uid.keys()):
        base_team = baseline_team_by_uid.get(uid, "")
        maint_team = maintain_team_by_uid[uid]
        if base_team and maint_team and base_team.lower() != maint_team.lower():
            comp_rows.append({
                "user_id": uid,
                "user_eng_name": baseline_name_by_uid.get(uid, ""),
                "Baseline Team": base_team,
                "Maintain Team": maint_team,
                "Chosen Team": maint_team,
            })

    return baseline_team_by_uid, maintain_team_by_uid, pd.DataFrame(comp_rows)


def filter_collected_active_cycle(
    df_collected: pd.DataFrame | None,
    target_year: str = DEFAULT_EVALUATION_YEAR,
    target_round: int | str = DEFAULT_EVALUATION_ROUND,
    exclude_inactive: bool = True,
) -> dict[str, object]:
    """Filter collected master_evaluations to the active evaluation year/round and non-INACTIVE rows.

    Keeps rows whose `year` matches `target_year` (or is blank so incomplete rows still reach validation),
    excludes `INACTIVE` status rows when `exclude_inactive=True`, and excludes rows explicitly tagged
    for a different `evaluation_round` / `round`. Returns filtered DataFrame plus a breakdown by year/status.
    """
    if df_collected is None or df_collected.empty:
        return {
            "df_filtered": pd.DataFrame(
                columns=list(df_collected.columns) if df_collected is not None else list(EVALUATION_COLUMNS)
            ),
            "input_rows": 0,
            "kept_rows": 0,
            "excluded_rows": 0,
            "excluded_other_year": 0,
            "excluded_other_round": 0,
            "excluded_inactive": 0,
            "breakdown_df": pd.DataFrame(columns=["Year", "Status", "Rows", "Action"]),
        }

    df = _normalize_dataframe_strings(df_collected)
    yr_target = str(target_year or "").strip()
    rnd_target = str(target_round or "").strip()
    has_round_col = "evaluation_round" in df.columns or "round" in df.columns

    keep_mask: list[bool] = []
    excluded_other_year = 0
    excluded_other_round = 0
    excluded_inactive = 0
    breakdown_counts: dict[tuple[str, str, str], int] = {}

    for _, row in df.iterrows():
        yr_val = str(row.get("year", "")).strip() if "year" in df.columns else ""
        st_val = str(row.get("status", "")).strip() if "status" in df.columns else ""
        st_upper = st_val.upper()
        rnd_val = ""
        if has_round_col:
            rnd_val = str(row.get("evaluation_round", row.get("round", ""))).strip()

        keep = True
        if yr_target and yr_val and yr_val != yr_target:
            keep = False
            excluded_other_year += 1
        elif exclude_inactive and st_upper == "INACTIVE":
            keep = False
            excluded_inactive += 1
        elif rnd_target and rnd_val and rnd_val != rnd_target:
            keep = False
            excluded_other_round += 1

        keep_mask.append(keep)
        b_key = (yr_val or "(blank)", st_val or "(blank)", "KEEP" if keep else "EXCLUDE")
        breakdown_counts[b_key] = breakdown_counts.get(b_key, 0) + 1

    df_filtered = df.loc[keep_mask].reset_index(drop=True)
    breakdown_rows = [
        {"Year": y, "Status": s, "Rows": cnt, "Action": act}
        for (y, s, act), cnt in sorted(breakdown_counts.items(), key=lambda item: (-item[1], item[0][0]))
    ]
    return {
        "df_filtered": df_filtered,
        "input_rows": len(df),
        "kept_rows": len(df_filtered),
        "excluded_rows": len(df) - len(df_filtered),
        "excluded_other_year": excluded_other_year,
        "excluded_other_round": excluded_other_round,
        "excluded_inactive": excluded_inactive,
        "breakdown_df": pd.DataFrame(breakdown_rows),
    }


def consolidate_unique_master_evaluations(
    df_collected: pd.DataFrame,
    default_year: str = DEFAULT_EVALUATION_YEAR,
    df_baseline_users: pd.DataFrame | None = None,
    active_year_only: bool = False,
    target_round: int | str = DEFAULT_EVALUATION_ROUND,
) -> dict:
    """Deduplicate and consolidate collected team master_evaluations into a single unique dataset.

    Groups by canonical key (employee_user_id, evaluator_user_id, relationship_type, year),
    preferring the employee's Maintain Team over Baseline Team on cross-team duplicates, then
    highest-scoring completeness. Never mutates the input DataFrame.
    """
    if df_collected is None or df_collected.empty:
        empty = pd.DataFrame(columns=list(EVALUATION_COLUMNS))
        return {
            "df_consolidated": empty,
            "input_rows": 0,
            "unique_rows": 0,
            "duplicates_removed": 0,
            "cross_team_duplicates": 0,
            "teams_covered": 0,
            "excluded_non_cycle_rows": 0,
            "cycle_breakdown_df": pd.DataFrame(),
            "duplicate_preview_df": pd.DataFrame(),
        }

    excluded_non_cycle_rows = 0
    cycle_breakdown_df = pd.DataFrame()
    if active_year_only:
        cycle_res = filter_collected_active_cycle(
            df_collected,
            target_year=default_year,
            target_round=target_round,
            exclude_inactive=True,
        )
        df = _normalize_dataframe_strings(cycle_res["df_filtered"])
        excluded_non_cycle_rows = int(cycle_res["excluded_rows"])
        cycle_breakdown_df = cycle_res["breakdown_df"]
    else:
        df = _normalize_dataframe_strings(df_collected)

    for col in EVALUATION_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    baseline_team_by_uid, maintain_team_by_uid, _ = _resolve_maintain_teams(df, df_baseline_users)

    groups: dict[tuple[str, str, str, str], list[int]] = {}
    for pos, idx in enumerate(df.index):
        emp_id = str(df.at[idx, "employee_user_id"]).strip().upper()
        eval_id = str(df.at[idx, "evaluator_user_id"]).strip().upper()
        raw_rel = str(df.at[idx, "relationship_type"]).strip()
        canon_rel, _, _ = normalize_relationship_type(raw_rel)
        rel_key = canon_rel or raw_rel
        yr = str(df.at[idx, "year"]).strip() or str(default_year or "").strip()
        if not emp_id or not eval_id:
            groups[(f"__UNKEYED_{pos}", "", "", "")] = [idx]
            continue
        groups.setdefault((emp_id, eval_id, rel_key, yr), []).append(idx)

    keep_indices: list[int] = []
    dup_preview_rows: list[dict[str, str]] = []
    duplicates_removed = 0
    cross_team_duplicates = 0

    for key, idx_list in groups.items():
        if len(idx_list) == 1:
            keep_indices.append(idx_list[0])
            continue

        emp_key = key[0]
        maint_team = maintain_team_by_uid.get(emp_key, "")
        base_team = baseline_team_by_uid.get(emp_key, "")

        scored = sorted(
            idx_list,
            key=lambda i: (
                1 if (maint_team and str(df.at[i, "_source_team"]).strip().lower() == maint_team.lower()) else 0,
                _score_canonical_duplicate_row(
                    df.loc[i].to_dict(),
                    int(df.index.get_loc(i)),
                ),
            ),
            reverse=True,
        )
        winner = scored[0]
        keep_indices.append(winner)
        teams_in_group = {
            str(df.at[i, "_source_team"]).strip()
            for i in idx_list
            if "_source_team" in df.columns and str(df.at[i, "_source_team"]).strip()
        }
        if len(teams_in_group) > 1:
            cross_team_duplicates += len(idx_list) - 1
        duplicates_removed += len(idx_list) - 1

        for i in idx_list:
            dup_preview_rows.append({
                "Action": "KEEP" if i == winner else "REMOVE_DUPLICATE",
                "employee_user_id": str(df.at[i, "employee_user_id"]).strip(),
                "evaluator_user_id": str(df.at[i, "evaluator_user_id"]).strip(),
                "relationship_type": str(df.at[i, "relationship_type"]).strip(),
                "year": str(df.at[i, "year"]).strip(),
                "Maintain Team": maint_team,
                "Baseline Team": base_team,
                "_source_team": str(df.at[i, "_source_team"]).strip() if "_source_team" in df.columns else "",
                "_source_row_number": str(df.at[i, "_source_row_number"]).strip() if "_source_row_number" in df.columns else "",
            })

    keep_set = set(keep_indices)
    df_out = df.loc[[i for i in df.index if i in keep_set]].reset_index(drop=True)
    teams_covered = (
        len({str(v).strip() for v in df_out["_source_team"].tolist() if str(v).strip()})
        if "_source_team" in df_out.columns
        else 0
    )

    return {
        "df_consolidated": df_out,
        "input_rows": len(df_collected) if df_collected is not None else len(df),
        "unique_rows": len(df_out),
        "duplicates_removed": duplicates_removed,
        "cross_team_duplicates": cross_team_duplicates,
        "teams_covered": teams_covered,
        "excluded_non_cycle_rows": excluded_non_cycle_rows,
        "cycle_breakdown_df": cycle_breakdown_df,
        "duplicate_preview_df": pd.DataFrame(dup_preview_rows),
    }


def extract_working_users_from_collected_relationships(
    df_collected: pd.DataFrame | None,
    accounting_working_ids: set[str] | None = None,
) -> dict[str, object]:
    """Derive working and non-working user IDs from unique employee_user_id in combined relationships vs Accounting."""
    from src.account_data import validate_employee_id

    if df_collected is None or df_collected.empty or "employee_user_id" not in df_collected.columns:
        return {
            "unique_employee_ids": set(),
            "working_ids": set(),
            "not_working_ids": set(),
            "accounting_checked": bool(accounting_working_ids),
        }

    unique_emp_ids: set[str] = set()
    for raw_val in df_collected["employee_user_id"].tolist():
        raw_text = str(raw_val or "").strip()
        if not raw_text:
            continue
        norm_id, id_issue = validate_employee_id(raw_text)
        if id_issue is None and norm_id:
            unique_emp_ids.add(norm_id.upper())

    norm_acc = {str(x).strip().upper() for x in (accounting_working_ids or set()) if str(x).strip()}
    if norm_acc:
        working_ids = unique_emp_ids & norm_acc
        not_working_ids = unique_emp_ids - norm_acc
        accounting_checked = True
    else:
        working_ids = set(unique_emp_ids)
        not_working_ids = set()
        accounting_checked = False

    return {
        "unique_employee_ids": unique_emp_ids,
        "working_ids": working_ids,
        "not_working_ids": not_working_ids,
        "accounting_checked": accounting_checked,
    }


def update_baseline_users_from_collected(
    df_baseline_users: pd.DataFrame | None,
    df_collected: pd.DataFrame,
    working_only: bool = False,
    working_ids: set[str] | None = None,
    not_working_ids: set[str] | None = None,
    accounting_records: dict[str, dict[str, str]] | None = None,
    team_member_records: dict[str, dict[str, str]] | None = None,
    global_direct_reports: dict[str, set[str] | list[str]] | None = None,
) -> dict:
    """Update baseline standardized users from collected team master_evaluations without losing existing fields.

    Field resolution priority:
    - `user_eng_name` (and `supervisor_name`): exact Accounting user name when available; otherwise
      existing baseline -> `team_member` -> collected `employee_name`/`evaluator_name`.
    - `user_supervisor_id`: (1) collected `relationship_type == "Supervisor"` (or reverse `"Subordinate"`),
      (2) `team_member` roster / Overview `global_direct_reports`, (3) Accounting `supervisor_id` fallback,
      (4) existing baseline value.
    - `user_kh_name`, `role`, `unit`, `club`: existing baseline -> `team_member` / collected -> Accounting fallback.
    - `team`: Maintain Team when present -> existing baseline -> `team_member` -> collected -> Accounting fallback.
    - When `working_only=True`, filters out resigned/non-working users (and restricts to `working_ids` when provided).
    """
    from src.account_data import validate_employee_id
    from src.config import STANDARDIZED_USER_COLUMNS
    from src.core.identifiers import is_broken_formula_text

    def _clean_text(val: object) -> str:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return ""
        text = str(val).strip()
        if not text or text.lower() in ("nan", "none", "<na>") or text == "Invalid ID":
            return ""
        if is_broken_formula_text(text):
            return ""
        return text

    def _valid_uid(val: object) -> str:
        raw = _clean_text(val)
        if not raw:
            return ""
        norm_id, id_issue = validate_employee_id(raw)
        if id_issue is not None or not norm_id:
            return ""
        return norm_id.upper()

    base_cols = list(STANDARDIZED_USER_COLUMNS)
    if df_baseline_users is not None and not df_baseline_users.empty:
        df_base = _normalize_dataframe_strings(df_baseline_users)
        for col in base_cols:
            if col not in df_base.columns:
                df_base[col] = ""
        ordered_cols = base_cols + [c for c in df_base.columns if c not in base_cols]
        df_base = df_base[ordered_cols].copy()
    else:
        ordered_cols = base_cols
        df_base = pd.DataFrame(columns=ordered_cols)

    norm_working_ids = {str(x).strip().upper() for x in (working_ids or set()) if str(x).strip()}
    norm_not_working_ids = {str(x).strip().upper() for x in (not_working_ids or set()) if str(x).strip()}

    acc_by_uid: dict[str, dict[str, str]] = {}
    for raw_uid, rec in (accounting_records or {}).items():
        if not isinstance(rec, dict):
            continue
        uid_key = _valid_uid(raw_uid) or str(raw_uid).strip().upper()
        if uid_key:
            acc_by_uid[uid_key] = rec

    tm_by_uid: dict[str, dict[str, str]] = {}
    tm_sup_by_uid: dict[str, str] = {}
    for raw_uid, rec in (team_member_records or {}).items():
        if not isinstance(rec, dict):
            continue
        uid_key = _valid_uid(raw_uid) or str(raw_uid).strip().upper()
        if not uid_key:
            continue
        tm_by_uid[uid_key] = rec
        sup_from_tm = _valid_uid(rec.get("user_supervisor_id") or rec.get("supervisor_id"))
        if sup_from_tm and sup_from_tm != uid_key:
            tm_sup_by_uid[uid_key] = sup_from_tm

    if isinstance(global_direct_reports, dict):
        sub_to_mgrs: dict[str, set[str]] = {}
        for raw_mgr, raw_subs in global_direct_reports.items():
            mgr_uid = _valid_uid(raw_mgr)
            if not mgr_uid or not raw_subs:
                continue
            for raw_sub in raw_subs:
                sub_uid = _valid_uid(raw_sub)
                if sub_uid and sub_uid != mgr_uid:
                    sub_to_mgrs.setdefault(sub_uid, set()).add(mgr_uid)
        for sub_uid, mgrs in sub_to_mgrs.items():
            if sub_uid not in tm_sup_by_uid and mgrs:
                tm_sup_by_uid[sub_uid] = sorted(mgrs)[0]

    def _is_working_user(uid: str, status_val: str = "working") -> bool:
        if not working_only:
            return True
        st_low = str(status_val or "").strip().lower()
        if st_low in _NON_WORKING_STATUS_VALUES:
            return False
        if uid in norm_not_working_ids:
            return False
        if norm_working_ids and uid not in norm_working_ids:
            return False
        return True

    non_working_removed_count = 0
    if working_only and not df_base.empty:
        keep_mask = [
            _is_working_user(
                str(row.get("user_id", "")).strip().upper(),
                str(row.get("status", "")).strip(),
            )
            for _, row in df_base.iterrows()
        ]
        non_working_removed_count = sum(1 for k in keep_mask if not k)
        df_base = df_base.loc[keep_mask].reset_index(drop=True)

    enrichment_summary = {
        "supervisor_from_relationship": 0,
        "supervisor_from_team_member": 0,
        "supervisor_from_accounting": 0,
        "supervisor_still_missing": 0,
        "names_from_accounting": 0,
        "fields_filled_from_accounting": 0,
    }

    if df_collected is None or df_collected.empty:
        return {
            "df_updated_users": df_base,
            "baseline_user_count": len(df_base),
            "updated_user_count": len(df_base),
            "added_users_count": 0,
            "filled_fields_count": 0,
            "team_updates_count": 0,
            "non_working_removed_count": non_working_removed_count,
            "added_users_df": pd.DataFrame(columns=ordered_cols),
            "team_comparison_df": pd.DataFrame(),
            "enrichment_summary": enrichment_summary,
        }

    df_coll = _normalize_dataframe_strings(df_collected)
    _, maintain_team_by_uid, team_comparison_df = _resolve_maintain_teams(df_coll, df_base)

    # Extract unique profiles and Supervisor relationships from collected master_evaluations
    collected_profiles: dict[str, dict[str, str]] = {}
    active_sup_candidates: dict[str, set[str]] = {}
    any_sup_candidates: dict[str, set[str]] = {}
    active_sub_rev_candidates: dict[str, set[str]] = {}
    any_sub_rev_candidates: dict[str, set[str]] = {}

    for _, row in df_coll.iterrows():
        emp_uid = _valid_uid(row.get("employee_user_id", ""))
        eval_uid = _valid_uid(row.get("evaluator_user_id", ""))
        rel_low = str(row.get("relationship_type", "")).strip().lower()
        is_active_row = str(row.get("status", "")).strip().upper() != "INACTIVE"

        if emp_uid and eval_uid and emp_uid != eval_uid:
            if rel_low == "supervisor":
                any_sup_candidates.setdefault(emp_uid, set()).add(eval_uid)
                if is_active_row:
                    active_sup_candidates.setdefault(emp_uid, set()).add(eval_uid)
            elif rel_low == "subordinate":
                any_sub_rev_candidates.setdefault(eval_uid, set()).add(emp_uid)
                if is_active_row:
                    active_sub_rev_candidates.setdefault(eval_uid, set()).add(emp_uid)

        for prefix, uid in (("employee", emp_uid), ("evaluator", eval_uid)):
            if not uid or not _is_working_user(uid, "working"):
                continue
            prof = collected_profiles.setdefault(
                uid,
                {"user_id": uid, "user_eng_name": "", "club": "", "team": ""},
            )
            name_val = _clean_text(row.get(f"{prefix}_name", ""))
            club_val = _clean_text(row.get(f"{prefix}_club", ""))
            team_val = _clean_text(row.get(f"{prefix}_team", ""))
            if name_val and not prof["user_eng_name"]:
                prof["user_eng_name"] = name_val
            if club_val and not prof["club"]:
                prof["club"] = club_val
            if team_val and not prof["team"]:
                prof["team"] = team_val

    def _pick_rel_supervisor(uid: str) -> str:
        for bucket in (
            active_sup_candidates,
            any_sup_candidates,
            active_sub_rev_candidates,
            any_sub_rev_candidates,
        ):
            cands = bucket.get(uid)
            if cands:
                return sorted(cands)[0]
        return ""

    def _resolve_supervisor_id(uid: str, existing_sup: str = "") -> tuple[str, str]:
        """Resolve supervisor_id in strict priority: Relationship -> team_member -> Accounting -> existing."""
        rel_sup = _pick_rel_supervisor(uid)
        if rel_sup:
            return rel_sup, "relationship"
        tm_sup = tm_sup_by_uid.get(uid, "")
        if tm_sup:
            return tm_sup, "team_member"
        acc_sup = _valid_uid(acc_by_uid.get(uid, {}).get("supervisor_id", ""))
        if acc_sup and acc_sup != uid:
            return acc_sup, "accounting"
        clean_existing = _valid_uid(existing_sup)
        if clean_existing and clean_existing != uid:
            return clean_existing, "existing"
        return "", "missing"

    existing_idx_by_uid: dict[str, int] = {}
    for idx, row in df_base.iterrows():
        uid = str(row.get("user_id", "")).strip().upper()
        if uid and uid not in existing_idx_by_uid:
            existing_idx_by_uid[uid] = idx

    filled_fields_count = 0
    team_updates_count = 0
    added_rows: list[dict[str, str]] = []

    all_uids_ordered = sorted(set(collected_profiles.keys()) | set(existing_idx_by_uid.keys()))

    for uid in all_uids_ordered:
        prof = collected_profiles.get(
            uid, {"user_id": uid, "user_eng_name": "", "club": "", "team": ""}
        )
        tm_rec = tm_by_uid.get(uid, {})
        acc_rec = acc_by_uid.get(uid, {})

        acc_eng_name = _clean_text(acc_rec.get("name", ""))
        acc_kh_name = _clean_text(acc_rec.get("name_kh", ""))
        acc_role = _clean_text(acc_rec.get("role", ""))
        acc_club = _clean_text(acc_rec.get("club", ""))
        acc_team = _clean_text(acc_rec.get("team", ""))
        acc_unit = _clean_text(acc_rec.get("unit", ""))

        tm_eng_name = _clean_text(tm_rec.get("user_eng_name", "") or tm_rec.get("name", ""))
        tm_kh_name = _clean_text(tm_rec.get("user_kh_name", ""))
        tm_role = _clean_text(tm_rec.get("role", "") or tm_rec.get("position", ""))
        tm_club = _clean_text(tm_rec.get("club", ""))
        tm_team = _clean_text(tm_rec.get("team", ""))
        tm_unit = _clean_text(tm_rec.get("unit", ""))

        chosen_team = maintain_team_by_uid.get(uid) or prof["team"] or tm_team or acc_team

        if uid in existing_idx_by_uid:
            idx = existing_idx_by_uid[uid]
            cur_name = _clean_text(df_base.at[idx, "user_eng_name"])
            if acc_eng_name:
                enrichment_summary["names_from_accounting"] += 1
                if cur_name != acc_eng_name:
                    df_base.at[idx, "user_eng_name"] = acc_eng_name
                    filled_fields_count += 1
            elif not cur_name:
                fallback_name = tm_eng_name or prof["user_eng_name"]
                if fallback_name:
                    df_base.at[idx, "user_eng_name"] = fallback_name
                    filled_fields_count += 1

            cur_sup = _clean_text(df_base.at[idx, "user_supervisor_id"])
            resolved_sup, sup_src = _resolve_supervisor_id(uid, existing_sup=cur_sup)
            if sup_src == "relationship":
                enrichment_summary["supervisor_from_relationship"] += 1
            elif sup_src == "team_member":
                enrichment_summary["supervisor_from_team_member"] += 1
            elif sup_src == "accounting":
                enrichment_summary["supervisor_from_accounting"] += 1
            elif sup_src == "missing":
                enrichment_summary["supervisor_still_missing"] += 1

            if resolved_sup and (not cur_sup or (sup_src == "relationship" and cur_sup.upper() != resolved_sup)):
                df_base.at[idx, "user_supervisor_id"] = resolved_sup
                filled_fields_count += 1

            # Fill missing metadata fields without overwriting existing baseline values
            field_candidates = (
                ("user_kh_name", tm_kh_name, acc_kh_name),
                ("role", tm_role, acc_role),
                ("club", prof["club"] or tm_club, acc_club),
                ("unit", tm_unit, acc_unit),
            )
            for field, primary_val, acc_val in field_candidates:
                if not _clean_text(df_base.at[idx, field]):
                    chosen_val = primary_val or acc_val
                    if chosen_val:
                        df_base.at[idx, field] = chosen_val
                        filled_fields_count += 1
                        if not primary_val and acc_val:
                            enrichment_summary["fields_filled_from_accounting"] += 1

            cur_team = _clean_text(df_base.at[idx, "team"])
            if chosen_team and cur_team.lower() != chosen_team.lower():
                df_base.at[idx, "team"] = chosen_team
                team_updates_count += 1
        elif uid in collected_profiles:
            resolved_name = acc_eng_name or tm_eng_name or prof["user_eng_name"]
            if acc_eng_name:
                enrichment_summary["names_from_accounting"] += 1

            resolved_sup, sup_src = _resolve_supervisor_id(uid)
            if sup_src == "relationship":
                enrichment_summary["supervisor_from_relationship"] += 1
            elif sup_src == "team_member":
                enrichment_summary["supervisor_from_team_member"] += 1
            elif sup_src == "accounting":
                enrichment_summary["supervisor_from_accounting"] += 1
            else:
                enrichment_summary["supervisor_still_missing"] += 1

            resolved_kh = tm_kh_name or acc_kh_name
            resolved_role = tm_role or acc_role
            resolved_club = prof["club"] or tm_club or acc_club
            resolved_unit = tm_unit or acc_unit
            for primary_val, acc_val in (
                (tm_kh_name, acc_kh_name),
                (tm_role, acc_role),
                (prof["club"] or tm_club, acc_club),
                (tm_unit, acc_unit),
            ):
                if not primary_val and acc_val:
                    enrichment_summary["fields_filled_from_accounting"] += 1

            new_row = {col: "" for col in ordered_cols}
            new_row.update({
                "user_id": uid,
                "user_kh_name": resolved_kh,
                "user_eng_name": resolved_name,
                "user_supervisor_id": resolved_sup,
                "supervisor_name": "",
                "role": resolved_role,
                "club": resolved_club,
                "team": chosen_team,
                "unit": resolved_unit,
                "status": "working",
            })
            added_rows.append(new_row)

    # Build final name lookup so supervisor_name always uses exact Accounting name when available
    final_name_by_uid: dict[str, str] = {}
    for _, row in df_base.iterrows():
        u_key = str(row.get("user_id", "")).strip().upper()
        u_name = _clean_text(row.get("user_eng_name", ""))
        if u_key and u_name:
            final_name_by_uid[u_key] = u_name
    for row in added_rows:
        u_key = str(row.get("user_id", "")).strip().upper()
        u_name = _clean_text(row.get("user_eng_name", ""))
        if u_key and u_name:
            final_name_by_uid[u_key] = u_name

    def _resolve_supervisor_name(uid: str, sup_id: str) -> str:
        if not sup_id:
            return ""
        return (
            _clean_text(acc_by_uid.get(sup_id, {}).get("name", ""))
            or final_name_by_uid.get(sup_id, "")
            or _clean_text(tm_by_uid.get(sup_id, {}).get("user_eng_name", ""))
            or _clean_text(collected_profiles.get(sup_id, {}).get("user_eng_name", ""))
            or _clean_text(tm_by_uid.get(uid, {}).get("supervisor_name", ""))
            or _clean_text(acc_by_uid.get(uid, {}).get("supervisor_name", ""))
        )

    # Populate/sync supervisor_name on existing baseline rows
    for idx in range(len(df_base)):
        uid = str(df_base.at[idx, "user_id"]).strip().upper()
        sup_id = _valid_uid(df_base.at[idx, "user_supervisor_id"])
        if not sup_id:
            continue
        resolved_sup_name = _resolve_supervisor_name(uid, sup_id)
        cur_sup_name = _clean_text(df_base.at[idx, "supervisor_name"])
        has_acc_sup_name = bool(_clean_text(acc_by_uid.get(sup_id, {}).get("name", "")))
        if resolved_sup_name and (not cur_sup_name or (has_acc_sup_name and cur_sup_name != resolved_sup_name)):
            df_base.at[idx, "supervisor_name"] = resolved_sup_name
            filled_fields_count += 1

    # Populate supervisor_name on newly added rows
    for row in added_rows:
        uid = str(row.get("user_id", "")).strip().upper()
        sup_id = _valid_uid(row.get("user_supervisor_id", ""))
        if sup_id:
            row["supervisor_name"] = _resolve_supervisor_name(uid, sup_id)

    added_df = pd.DataFrame(added_rows, columns=ordered_cols) if added_rows else pd.DataFrame(columns=ordered_cols)
    df_out = (
        pd.concat([df_base, added_df], ignore_index=True)
        if not added_df.empty
        else df_base.reset_index(drop=True)
    )

    return {
        "df_updated_users": df_out,
        "baseline_user_count": len(df_base),
        "updated_user_count": len(df_out),
        "added_users_count": len(added_rows),
        "filled_fields_count": filled_fields_count,
        "team_updates_count": team_updates_count,
        "non_working_removed_count": non_working_removed_count,
        "added_users_df": added_df,
        "team_comparison_df": team_comparison_df,
        "enrichment_summary": enrichment_summary,
    }


def list_target_spreadsheet_worksheets(
    gc: gspread.Client,
    target_spreadsheet_id: str,
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
) -> list[str]:
    """Read-only lookup of worksheet titles in a validated non-Master destination spreadsheet."""
    from src.export_builder import assert_not_master_spreadsheet

    assert_not_master_spreadsheet(target_spreadsheet_id, master_spreadsheet_id)
    sh = call_with_429_retry(
        gc.open_by_key,
        str(target_spreadsheet_id).strip(),
        context=f"inspect worksheets in target spreadsheet {target_spreadsheet_id}",
    )
    return [ws.title for ws in sh.worksheets()]


def sync_updated_users_to_baseline_sheet(
    role: str | None,
    gc: gspread.Client,
    df_updated_users: pd.DataFrame,
    spreadsheet_id: str = "",
    users_tab: str = CHECKPOINT_USERS_TAB,
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
) -> dict:
    """Persist updated standardized baseline users to the Baseline Checkpoint Google Sheet."""
    from src.export_builder import assert_not_master_spreadsheet

    assert_admin_role(role, "sync updated baseline users to Google Sheet")
    sid = str(spreadsheet_id or CHECKPOINT_SPREADSHEET_ID or TARGET_SPREADSHEET_ID).strip()
    if not sid:
        raise ValueError("Baseline Checkpoint Spreadsheet ID must be configured before syncing.")
    assert_not_master_spreadsheet(sid, master_spreadsheet_id=master_spreadsheet_id)

    u_tab = str(users_tab or CHECKPOINT_USERS_TAB).strip()
    if not u_tab:
        raise ValueError("Baseline Users worksheet name cannot be blank.")
    if df_updated_users is None or df_updated_users.empty:
        raise ValueError("df_updated_users must be non-empty before syncing to Baseline Google Sheet.")

    df_out = _normalize_dataframe_strings(df_updated_users)
    if "user_id" not in df_out.columns or df_out["user_id"].eq("").all():
        raise ValueError("df_updated_users must contain valid user_id rows.")

    sh = call_with_429_retry(
        gc.open_by_key,
        sid,
        context=f"open baseline spreadsheet {sid} for user sync",
    )
    rep = replace_worksheet_snapshot(sh, u_tab, df_out)
    return {
        "status": "synced",
        "spreadsheet_id": sid,
        "worksheet_name": u_tab,
        "rows_written": int(rep.get("rows_written", len(df_out))),
    }


def sync_updated_baseline_to_sheet(
    role: str | None,
    gc: gspread.Client,
    df_updated_users: pd.DataFrame,
    df_updated_master: pd.DataFrame | None = None,
    spreadsheet_id: str = "",
    users_tab: str = CHECKPOINT_USERS_TAB,
    master_tab: str = CHECKPOINT_MASTER_TAB,
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
) -> dict:
    """Persist updated baseline `user` and `master_evaluations`/`evaluation_master` worksheets to Baseline Google Sheet."""
    from src.export_builder import assert_not_master_spreadsheet

    assert_admin_role(role, "sync updated baseline to Google Sheet")
    sid = str(spreadsheet_id or CHECKPOINT_SPREADSHEET_ID or TARGET_SPREADSHEET_ID).strip()
    if not sid:
        raise ValueError("Baseline Checkpoint Spreadsheet ID must be configured before syncing.")
    assert_not_master_spreadsheet(sid, master_spreadsheet_id=master_spreadsheet_id)

    u_tab = str(users_tab or CHECKPOINT_USERS_TAB).strip()
    if not u_tab:
        raise ValueError("Baseline Users worksheet name cannot be blank.")
    if df_updated_users is None or df_updated_users.empty:
        raise ValueError("df_updated_users must be non-empty before syncing to Baseline Google Sheet.")

    df_users_out = _normalize_dataframe_strings(df_updated_users)
    if "user_id" not in df_users_out.columns or df_users_out["user_id"].eq("").all():
        raise ValueError("df_updated_users must contain valid user_id rows.")

    m_tab = str(master_tab or CHECKPOINT_MASTER_TAB).strip()
    df_master_out: pd.DataFrame | None = None
    if df_updated_master is not None and not df_updated_master.empty:
        if not m_tab:
            raise ValueError("Baseline Master Evaluations worksheet name cannot be blank.")
        df_m_norm = _normalize_dataframe_strings(df_updated_master)
        if "employee_user_id" not in df_m_norm.columns or df_m_norm["employee_user_id"].eq("").all():
            raise ValueError("df_updated_master must contain valid employee_user_id rows.")
        meta_cols = set(_COLLECTION_METADATA_COLUMNS)
        ordered_m_cols = [c for c in EVALUATION_COLUMNS if c in df_m_norm.columns] + [
            c for c in df_m_norm.columns if c not in EVALUATION_COLUMNS and c not in meta_cols
        ]
        df_master_out = df_m_norm[ordered_m_cols].copy()

    sh = call_with_429_retry(
        gc.open_by_key,
        sid,
        context=f"open baseline spreadsheet {sid} for baseline sync",
    )
    rep_u = replace_worksheet_snapshot(sh, u_tab, df_users_out)
    users_rows_written = int(rep_u.get("rows_written", len(df_users_out)))

    master_rows_written = 0
    synced_master_tab = ""
    if df_master_out is not None:
        rep_m = replace_worksheet_snapshot(sh, m_tab, df_master_out)
        master_rows_written = int(rep_m.get("rows_written", len(df_master_out)))
        synced_master_tab = m_tab

    return {
        "status": "synced",
        "spreadsheet_id": sid,
        "users_worksheet": u_tab,
        "users_rows_written": users_rows_written,
        "master_worksheet": synced_master_tab,
        "master_rows_written": master_rows_written,
        "df_master_synced": df_master_out,
    }


PEER_RANKING_COLUMNS = [
    "rank",
    "evaluator_user_id",
    "evaluator_name",
    "team",
    "club",
    "selection_count",
    "share_pct",
    "rank_label",
    "highlight_tier",
]


def compute_most_selected_peers(
    df_evaluations: pd.DataFrame | None,
    df_users: pd.DataFrame | None = None,
    evaluation_year: str | None = DEFAULT_EVALUATION_YEAR,
    evaluation_round: int | str | None = None,
    team_filter: str | None = None,
    top_n: int | None = 15,
    require_known_users: bool = True,
) -> dict:
    """Rank users by how many unique employees selected them as an active Peer evaluator."""
    from src.account_data import validate_employee_id

    target_year = str(evaluation_year or "").strip()
    target_round = str(evaluation_round).strip() if evaluation_round not in (None, "") else ""
    empty_ranked = pd.DataFrame(columns=PEER_RANKING_COLUMNS)

    def _empty_result(excluded_invalid: int = 0, excluded_duplicates: int = 0, years: list[str] | None = None) -> dict:
        return {
            "has_data": False,
            "df_ranked": empty_ranked.copy(),
            "df_all_ranked": empty_ranked.copy(),
            "available_teams": [],
            "available_years": years or [],
            "summary": {
                "evaluation_year": target_year,
                "total_unique_peer_selections": 0,
                "unique_peers_selected": 0,
                "max_selections": 0,
                "avg_selections": 0.0,
                "top_peer_id": "",
                "top_peer_name": "",
                "excluded_invalid_count": excluded_invalid,
                "excluded_duplicate_count": excluded_duplicates,
            },
        }

    if df_evaluations is None or df_evaluations.empty:
        return _empty_result()

    required_eval_cols = {"employee_user_id", "evaluator_user_id", "relationship_type"}
    if not required_eval_cols.issubset(set(df_evaluations.columns)):
        return _empty_result()

    user_lookup: dict[str, dict[str, str]] = {}
    known_working_ids: set[str] = set()
    non_working_ids: set[str] = set()
    has_user_roster = False

    if df_users is not None and not df_users.empty and "user_id" in df_users.columns:
        has_user_roster = True
        for _, urow in df_users.iterrows():
            raw_uid = str(urow.get("user_id", "")).strip()
            if not raw_uid:
                continue
            norm_uid, uid_err = validate_employee_id(raw_uid)
            uid = (norm_uid if (uid_err is None and norm_uid) else raw_uid).upper()
            st_val = str(urow.get("status", "working") or "working").strip().lower()
            if st_val in _NON_WORKING_STATUS_VALUES:
                non_working_ids.add(uid)
                continue
            known_working_ids.add(uid)
            if uid not in user_lookup:
                eng_name = str(urow.get("user_eng_name", "") or "").strip()
                kh_name = str(urow.get("user_kh_name", "") or "").strip()
                user_lookup[uid] = {
                    "name": eng_name or kh_name,
                    "team": str(urow.get("team", "") or "").strip(),
                    "club": str(urow.get("club", "") or "").strip(),
                }

    has_status_col = "status" in df_evaluations.columns
    has_year_col = "year" in df_evaluations.columns
    round_col = (
        "evaluation_round"
        if "evaluation_round" in df_evaluations.columns
        else ("round" if "round" in df_evaluations.columns else "")
    )

    seen_pairs: set[tuple[str, str, str]] = set()
    selection_counts: dict[str, int] = {}
    fallback_meta: dict[str, dict[str, str]] = {}
    discovered_years: set[str] = set()
    excluded_invalid_count = 0
    excluded_duplicate_count = 0

    for _, row in df_evaluations.iterrows():
        if is_template_or_empty_evaluation_row(row):
            continue

        rel_type = str(row.get("relationship_type", "") or "").strip().lower()
        if rel_type != "peer":
            continue

        if has_status_col:
            row_status = str(row.get("status", "") or "").strip().upper()
            if row_status == "INACTIVE":
                continue
            if row_status != "ACTIVE":
                excluded_invalid_count += 1
                continue

        row_year = str(row.get("year", "") or "").strip() if has_year_col else target_year
        if has_year_col and not row_year:
            excluded_invalid_count += 1
            continue
        if row_year:
            discovered_years.add(row_year)
        if target_year and has_year_col and row_year != target_year:
            continue

        if target_round and round_col:
            raw_round = str(row.get(round_col, "") or "").strip()
            if raw_round and raw_round != target_round:
                continue

        raw_emp = str(row.get("employee_user_id", "") or "").strip()
        raw_eval = str(row.get("evaluator_user_id", "") or "").strip()
        emp_norm, emp_issue = validate_employee_id(raw_emp)
        eval_norm, eval_issue = validate_employee_id(raw_eval)
        if emp_issue is not None or eval_issue is not None or not emp_norm or not eval_norm:
            excluded_invalid_count += 1
            continue

        emp_uid = emp_norm.upper()
        eval_uid = eval_norm.upper()
        if emp_uid == eval_uid:
            excluded_invalid_count += 1
            continue

        if eval_uid in non_working_ids or emp_uid in non_working_ids:
            excluded_invalid_count += 1
            continue
        if has_user_roster and require_known_users:
            if eval_uid not in known_working_ids or emp_uid not in known_working_ids:
                excluded_invalid_count += 1
                continue

        pair_key = (emp_uid, eval_uid, row_year)
        if pair_key in seen_pairs:
            excluded_duplicate_count += 1
            continue
        seen_pairs.add(pair_key)

        selection_counts[eval_uid] = selection_counts.get(eval_uid, 0) + 1
        meta = fallback_meta.setdefault(eval_uid, {"name": "", "team": "", "club": ""})
        ev_name = str(row.get("evaluator_name", "") or "").strip()
        ev_team = str(row.get("evaluator_team", "") or "").strip()
        ev_club = str(row.get("evaluator_club", "") or "").strip()
        if ev_name and not meta["name"]:
            meta["name"] = ev_name
        if ev_team and not meta["team"]:
            meta["team"] = ev_team
        if ev_club and not meta["club"]:
            meta["club"] = ev_club

    sorted_years = sorted(discovered_years)
    if not selection_counts:
        return _empty_result(
            excluded_invalid=excluded_invalid_count,
            excluded_duplicates=excluded_duplicate_count,
            years=sorted_years,
        )

    all_records: list[dict] = []
    for eval_uid, cnt in selection_counts.items():
        u_meta = user_lookup.get(eval_uid, {})
        f_meta = fallback_meta.get(eval_uid, {})
        resolved_name = u_meta.get("name") or f_meta.get("name") or eval_uid
        resolved_team = u_meta.get("team") or f_meta.get("team") or "Unassigned"
        resolved_club = u_meta.get("club") or f_meta.get("club") or ""
        all_records.append({
            "evaluator_user_id": eval_uid,
            "evaluator_name": resolved_name,
            "team": resolved_team,
            "club": resolved_club,
            "selection_count": int(cnt),
        })

    available_teams = sorted({
        r["team"] for r in all_records if r["team"] and r["team"] != "Unassigned"
    })

    norm_team_filter = str(team_filter or "").strip()
    if norm_team_filter and norm_team_filter.lower() != "all teams":
        filtered_records = [
            r for r in all_records if r["team"].strip().lower() == norm_team_filter.lower()
        ]
    else:
        filtered_records = all_records

    if not filtered_records:
        res = _empty_result(
            excluded_invalid=excluded_invalid_count,
            excluded_duplicates=excluded_duplicate_count,
            years=sorted_years,
        )
        res["available_teams"] = available_teams
        return res

    filtered_records.sort(
        key=lambda r: (
            -r["selection_count"],
            r["evaluator_name"].lower(),
            r["evaluator_user_id"],
        )
    )

    total_selections = sum(r["selection_count"] for r in filtered_records)
    ranked_rows: list[dict] = []
    for idx, rec in enumerate(filtered_records, start=1):
        share = (rec["selection_count"] / total_selections * 100.0) if total_selections else 0.0
        if idx <= 3:
            tier = "Top 3"
        elif idx <= 10:
            tier = "Top 4–10"
        else:
            tier = "Rank 11+"
        label_name = (
            rec["evaluator_name"]
            if rec["evaluator_name"].upper() == rec["evaluator_user_id"]
            else f"{rec['evaluator_name']} ({rec['evaluator_user_id']})"
        )
        ranked_rows.append({
            "rank": idx,
            "evaluator_user_id": rec["evaluator_user_id"],
            "evaluator_name": rec["evaluator_name"],
            "team": rec["team"],
            "club": rec["club"],
            "selection_count": rec["selection_count"],
            "share_pct": round(share, 2),
            "rank_label": f"#{idx}  {label_name}",
            "highlight_tier": tier,
        })

    df_all_ranked = pd.DataFrame(ranked_rows, columns=PEER_RANKING_COLUMNS)
    df_ranked = (
        df_all_ranked.head(int(top_n)).copy()
        if top_n is not None and int(top_n) > 0
        else df_all_ranked.copy()
    )
    top_row = ranked_rows[0]

    return {
        "has_data": True,
        "df_ranked": df_ranked,
        "df_all_ranked": df_all_ranked,
        "available_teams": available_teams,
        "available_years": sorted_years,
        "summary": {
            "evaluation_year": target_year,
            "total_unique_peer_selections": int(total_selections),
            "unique_peers_selected": len(ranked_rows),
            "max_selections": int(top_row["selection_count"]),
            "avg_selections": round(total_selections / len(ranked_rows), 1),
            "top_peer_id": top_row["evaluator_user_id"],
            "top_peer_name": top_row["evaluator_name"],
            "excluded_invalid_count": excluded_invalid_count,
            "excluded_duplicate_count": excluded_duplicate_count,
        },
    }


TEAM_PEER_RANKING_COLUMNS = [
    "rank",
    "team",
    "total_selections",
    "peers_selected_count",
    "avg_selections_per_peer",
    "top_peer_name",
    "top_peer_id",
    "top_peer_count",
    "share_pct",
    "rank_label",
    "highlight_tier",
]


def compute_peer_selections_by_team(
    df_all_ranked: pd.DataFrame | None,
    top_n: int | None = 15,
    search_query: str = "",
) -> pd.DataFrame:
    """Aggregate ranked peer evaluators by team to visualize peer-selection volume across teams."""
    if df_all_ranked is None or df_all_ranked.empty:
        return pd.DataFrame(columns=TEAM_PEER_RANKING_COLUMNS)

    grand_total = int(df_all_ranked["selection_count"].sum())
    grouped_rows: list[dict] = []
    for team_name, grp in df_all_ranked.groupby("team", sort=False):
        grp_sorted = grp.sort_values(
            by=["selection_count", "evaluator_name", "evaluator_user_id"],
            ascending=[False, True, True],
        )
        top_peer = grp_sorted.iloc[0]
        team_total = int(grp_sorted["selection_count"].sum())
        peer_cnt = int(len(grp_sorted))
        grouped_rows.append({
            "team": str(team_name),
            "total_selections": team_total,
            "peers_selected_count": peer_cnt,
            "avg_selections_per_peer": round(team_total / peer_cnt, 1) if peer_cnt else 0.0,
            "top_peer_name": str(top_peer["evaluator_name"]),
            "top_peer_id": str(top_peer["evaluator_user_id"]),
            "top_peer_count": int(top_peer["selection_count"]),
        })

    grouped_rows.sort(key=lambda r: (-r["total_selections"], r["team"].lower()))

    ranked_teams: list[dict] = []
    for idx, rec in enumerate(grouped_rows, start=1):
        share = (rec["total_selections"] / grand_total * 100.0) if grand_total else 0.0
        tier = "Top 3" if idx <= 3 else ("Top 4–10" if idx <= 10 else "Rank 11+")
        ranked_teams.append({
            "rank": idx,
            **rec,
            "share_pct": round(share, 2),
            "rank_label": f"#{idx}  {rec['team']}",
            "highlight_tier": tier,
        })

    df_teams = pd.DataFrame(ranked_teams, columns=TEAM_PEER_RANKING_COLUMNS)
    q = str(search_query or "").strip().lower()
    if q:
        mask = (
            df_teams["team"].astype(str).str.lower().str.contains(q, regex=False)
            | df_teams["top_peer_name"].astype(str).str.lower().str.contains(q, regex=False)
            | df_teams["top_peer_id"].astype(str).str.lower().str.contains(q, regex=False)
        )
        df_teams = df_teams[mask].copy()

    if top_n is not None and int(top_n) > 0:
        return df_teams.head(int(top_n)).copy()
    return df_teams
