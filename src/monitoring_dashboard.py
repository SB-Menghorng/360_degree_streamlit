"""Backend helpers for the Streamlit Collection Monitoring Dashboard."""

import hmac
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable

import pandas as pd

from src.account_data import load_account_employees, load_account_employees_from_sheet
from src.collection_monitoring import (
    ISSUE_DETAILS_COLUMNS,
    MEMBER_PROGRESS_COLUMNS,
    MONITORING_METADATA_VERSION,
    MONITORING_RUN_HISTORY_COLUMNS,
    PROJECT_TRACKER_COLUMNS,
    SYNC_REPORT_COLUMNS,
    _excel_col_letter,
    build_progress_bar_formula,
    load_spreadsheet_cycles,
    reconcile_discovered_with_registry,
    run_collection_monitoring,
    save_monitoring_reports_locally,
    validate_global_direct_reports,
    validate_scan_params,
)
from src.config import (
    ACCOUNT_DATA_DIR,
    ACCOUNT_SPREADSHEET_ID,
    ACCOUNT_WORKSHEET_NAME,
    BASE_DIR,
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    EXACT_SUPERVISOR_COUNT,
    MIN_PEER_COUNT,
    MIN_PEER_COUNT_MULTI_SUBORDINATE,
    MIN_PEER_COUNT_ONE_SUBORDINATE,
    MIN_SUBORDINATE_COUNT_IF_MANAGER,
    MONITORING_REPORTS_DIR,
    MONITORING_WORKSHEET_NAMES,
    REPORT_SPREADSHEET_ID,
    SPREADSHEET_CYCLES_FILE,
    TEAM_SPREADSHEET_PREFIX,
    now_phnom_penh,
)
from src.core.identifiers import (
    is_broken_formula_text,
    normalize_person_name,
    validate_employee_id,
)
from src.registry import load_spreadsheet_registry
from src.sheets_client import (
    discover_team_spreadsheets,
    get_authenticated_gspread_client,
    read_spreadsheet_tabs_with_retry,
)

_EXPECTED_COLUMNS_BY_KEY = {
    "project_tracker": PROJECT_TRACKER_COLUMNS,
    "member_progress": MEMBER_PROGRESS_COLUMNS,
    "issue_details": ISSUE_DETAILS_COLUMNS,
    "team_member_sync": SYNC_REPORT_COLUMNS,
    "run_history": MONITORING_RUN_HISTORY_COLUMNS,
}


def _parse_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _get_streamlit_secret_str(key: str) -> str:
    try:
        import streamlit as st

        if key in st.secrets and not isinstance(st.secrets[key], dict):
            return str(st.secrets[key]).strip()
    except Exception:
        return ""
    return ""


def get_dashboard_setting(
    key: str,
    default: str = "",
    env_path: Path = BASE_DIR / ".env",
) -> str:
    """Resolve a dashboard setting from st.secrets, .env file, or os.environ."""
    use_env_fallback = env_path == (BASE_DIR / ".env")
    if use_env_fallback:
        secret_val = _get_streamlit_secret_str(key)
        if secret_val:
            return secret_val

    file_vals = _parse_env_file(env_path)
    if key in file_vals and file_vals[key]:
        return file_vals[key]

    if use_env_fallback:
        env_val = os.environ.get(key, "").strip().strip('"').strip("'")
        if env_val:
            return env_val

    return default


def read_dashboard_passwords(env_path: Path = BASE_DIR / ".env") -> tuple[str, str]:
    """Return (viewer_password, admin_password) from st.secrets, env_path, or environment."""
    viewer_pw = get_dashboard_setting("STREAMLIT_VIEWER_PASSWORD", "", env_path=env_path)
    admin_pw = get_dashboard_setting("STREAMLIT_ADMIN_PASSWORD", "", env_path=env_path)
    return viewer_pw, admin_pw


def verify_access_password(
    entered_password: str,
    viewer_password: str,
    admin_password: str,
) -> str | None:
    """Fail-closed constant-time password check returning 'admin', 'viewer', or None."""
    if not entered_password:
        return None
    if admin_password and hmac.compare_digest(entered_password, admin_password):
        return "admin"
    if viewer_password and hmac.compare_digest(entered_password, viewer_password):
        return "viewer"
    return None


def parse_progress_percentage(raw_val: object) -> float | None:
    """Convert '75.0%' or numeric values to float 75.0; return None for 'N/A' or invalid."""
    if raw_val is None:
        return None
    if isinstance(raw_val, (int, float)):
        if isinstance(raw_val, float) and math.isnan(raw_val):
            return None
        return float(raw_val)
    text = str(raw_val).strip()
    if not text or text.upper() == "N/A":
        return None
    if text.endswith("%"):
        text = text[:-1].strip()
    try:
        parsed = float(text)
    except ValueError:
        return None
    return None if math.isnan(parsed) else parsed


def list_monitoring_runs(reports_dir: Path = MONITORING_REPORTS_DIR) -> list[dict]:
    """Return saved monitoring run metadata sorted newest-first."""
    if not reports_dir.exists():
        return []

    runs: list[dict] = []
    for summary_path in reports_dir.glob("run_summary_*.json"):
        try:
            payload = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        run_id = str(payload.get("Run ID", summary_path.stem))
        exec_ts = str(payload.get("Execution Timestamp", ""))
        eval_year = str(payload.get("Evaluation Year", ""))
        eval_round = str(payload.get("Evaluation Round", ""))
        runs.append({
            "run_id": run_id,
            "execution_timestamp": exec_ts,
            "evaluation_year": eval_year,
            "evaluation_round": eval_round,
            "summary_path": summary_path,
            "label": f"{exec_ts or summary_path.stem} | Year {eval_year} R{eval_round} | {run_id}",
        })

    runs.sort(
        key=lambda item: (item["execution_timestamp"], item["summary_path"].name),
        reverse=True,
    )
    return runs


def _resolve_report_csv_path(raw_path: str, reports_dir: Path) -> Path | None:
    candidate = Path(raw_path)
    if candidate.exists():
        return candidate
    in_reports = reports_dir / candidate.name
    if in_reports.exists():
        return in_reports
    in_base = BASE_DIR / candidate
    if in_base.exists():
        return in_base
    return None


def _read_report_csv(csv_path: Path | None, expected_cols: list[str]) -> pd.DataFrame:
    if csv_path is None or not csv_path.exists() or csv_path.stat().st_size == 0:
        return pd.DataFrame(columns=expected_cols)
    df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
    for col in expected_cols:
        if col not in df.columns:
            df[col] = ""
    return df


def _load_aggregated_run_history(reports_dir: Path, fallback_df: pd.DataFrame) -> pd.DataFrame:
    if not reports_dir.exists():
        return fallback_df

    frames: list[pd.DataFrame] = []
    for hist_path in sorted(reports_dir.glob("monitoring_run_history_*.csv"), reverse=True):
        if hist_path.stat().st_size == 0:
            continue
        try:
            df_part = pd.read_csv(hist_path, dtype=str, keep_default_na=False)
            if not df_part.empty:
                frames.append(df_part)
        except (OSError, pd.errors.EmptyDataError):
            continue

    if not frames:
        return fallback_df

    combined = pd.concat(frames, ignore_index=True)
    if "Run ID" in combined.columns:
        combined = combined.drop_duplicates(subset=["Run ID"], keep="first")
    if "Execution Timestamp" in combined.columns:
        combined = combined.sort_values("Execution Timestamp", ascending=False).reset_index(drop=True)
    for col in MONITORING_RUN_HISTORY_COLUMNS:
        if col not in combined.columns:
            combined[col] = ""
    return combined[MONITORING_RUN_HISTORY_COLUMNS]


def _build_project_tracker_display(df_tracker_raw: pd.DataFrame) -> pd.DataFrame:
    df_display = df_tracker_raw.copy()
    if not df_display.empty and "Progress Percentage" in df_display.columns:
        df_display["Progress (%)"] = df_display["Progress Percentage"].map(parse_progress_percentage)
    else:
        df_display["Progress (%)"] = pd.Series(dtype="float64")
    if "Progress Bar" in df_display.columns:
        df_display = df_display.drop(columns=["Progress Bar"])
    return df_display


def parse_monitoring_metadata(summary_payload: dict | None) -> dict[str, Any]:
    """Parse and validate persisted BUG-06 monitoring metadata from a run_summary payload."""
    if not isinstance(summary_payload, dict):
        return {
            "global_direct_reports": None,
            "scan_params": None,
            "metadata_status": "malformed",
            "metadata_warnings": ["run_summary payload must be a JSON object."],
        }

    warnings: list[str] = []
    malformed = False

    has_meta_key = "monitoring_metadata" in summary_payload
    raw_meta = summary_payload.get("monitoring_metadata")
    if has_meta_key and not isinstance(raw_meta, dict):
        return {
            "global_direct_reports": None,
            "scan_params": None,
            "metadata_status": "malformed",
            "metadata_warnings": ["monitoring_metadata must be a JSON object."],
        }

    meta_block = raw_meta if isinstance(raw_meta, dict) else {}
    if meta_block and "version" in meta_block:
        ver = meta_block.get("version")
        if isinstance(ver, bool) or not isinstance(ver, int) or ver != MONITORING_METADATA_VERSION:
            malformed = True
            warnings.append(f"Unsupported monitoring_metadata version: {ver!r}.")

    sp_present = "scan_params" in meta_block or "scan_params" in summary_payload
    raw_sp = meta_block["scan_params"] if "scan_params" in meta_block else summary_payload.get("scan_params")
    gdr_present = "global_direct_reports" in meta_block or "global_direct_reports" in summary_payload
    raw_gdr = (
        meta_block["global_direct_reports"]
        if "global_direct_reports" in meta_block
        else summary_payload.get("global_direct_reports")
    )

    valid_sp: dict[str, Any] | None = None
    if sp_present:
        valid_sp, sp_errs = validate_scan_params(raw_sp)
        if sp_errs:
            malformed = True
            warnings.extend(sp_errs)

    valid_gdr: dict[str, list[str]] | None = None
    if gdr_present:
        valid_gdr, gdr_errs = validate_global_direct_reports(raw_gdr)
        if gdr_errs:
            malformed = True
            warnings.extend(gdr_errs)

    if malformed:
        status = "malformed"
    elif valid_sp is not None and valid_gdr is not None:
        status = "complete"
    elif valid_sp is not None or valid_gdr is not None:
        status = "partial"
        if valid_sp is None:
            warnings.append("Snapshot metadata is missing scan_params.")
        if valid_gdr is None:
            warnings.append("Snapshot metadata is missing global_direct_reports.")
    else:
        status = "legacy_missing"

    return {
        "global_direct_reports": valid_gdr,
        "scan_params": valid_sp,
        "metadata_status": status,
        "metadata_warnings": warnings,
    }


def load_monitoring_snapshot(
    summary_path: Path | None = None,
    reports_dir: Path = MONITORING_REPORTS_DIR,
) -> dict | None:
    """Load a monitoring snapshot from local CSV/JSON outputs preserving leading zeros."""
    if summary_path is None:
        runs = list_monitoring_runs(reports_dir)
        if not runs:
            return None
        summary_path = runs[0]["summary_path"]

    if not summary_path.exists():
        return None

    summary_payload = json.loads(summary_path.read_text(encoding="utf-8"))
    local_files = summary_payload.get("local_files", {})

    reports: dict[str, pd.DataFrame] = {}
    for key, expected_cols in _EXPECTED_COLUMNS_BY_KEY.items():
        raw_path = str(local_files.get(key, ""))
        resolved = _resolve_report_csv_path(raw_path, reports_dir) if raw_path else None
        reports[key] = _read_report_csv(resolved, expected_cols)

    df_tracker_display = _build_project_tracker_display(reports["project_tracker"])
    run_history_all = _load_aggregated_run_history(reports_dir, reports["run_history"])
    meta_info = parse_monitoring_metadata(summary_payload)

    return {
        "run_id": str(summary_payload.get("Run ID", "")),
        "execution_timestamp": str(summary_payload.get("Execution Timestamp", "")),
        "evaluation_year": str(summary_payload.get("Evaluation Year", "")),
        "evaluation_round": str(summary_payload.get("Evaluation Round", "")),
        "summary": summary_payload,
        "summary_path": summary_path,
        "source": "local",
        "reports": reports,
        "project_tracker_display": df_tracker_display,
        "run_history_all": run_history_all,
        "global_direct_reports": meta_info["global_direct_reports"],
        "scan_params": meta_info["scan_params"],
        "metadata_status": meta_info["metadata_status"],
        "metadata_warnings": meta_info["metadata_warnings"],
    }


def load_monitoring_snapshot_from_sheets(
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
    gc=None,
) -> dict | None:
    """Load the latest published monitoring snapshot directly from Google Sheets (for Cloud hosting)."""
    sheet_id = (report_spreadsheet_id or "").strip()
    if not sheet_id:
        return None

    client = gc or get_authenticated_gspread_client()
    tab_names = list(MONITORING_WORKSHEET_NAMES.values())
    _, tab_dfs = read_spreadsheet_tabs_with_retry(
        client,
        sheet_id,
        tab_names,
        retry_forever=True,
    )

    reports: dict[str, pd.DataFrame] = {}
    for key, ws_name in MONITORING_WORKSHEET_NAMES.items():
        expected_cols = _EXPECTED_COLUMNS_BY_KEY[key]
        df = tab_dfs.get(ws_name, pd.DataFrame(columns=expected_cols)).copy()
        for col in expected_cols:
            if col not in df.columns:
                df[col] = ""
            else:
                df[col] = df[col].fillna("").astype(str)
        reports[key] = df

    df_tracker = reports["project_tracker"]
    if df_tracker.empty and reports["run_history"].empty:
        return None

    df_history = reports["run_history"]
    if not df_history.empty and "Execution Timestamp" in df_history.columns:
        df_history_sorted = df_history.sort_values(
            "Execution Timestamp", ascending=False
        ).reset_index(drop=True)
        summary_payload = dict(df_history_sorted.iloc[0].to_dict())
    else:
        df_history_sorted = df_history
        df_members = reports["member_progress"]
        summary_payload = {
            "Run ID": "SHEETS_SNAPSHOT",
            "Execution Timestamp": (
                str(df_tracker["Last Checked"].iloc[0])
                if not df_tracker.empty and "Last Checked" in df_tracker.columns
                else ""
            ),
            "Evaluation Year": (
                str(df_tracker["Evaluation Year"].iloc[0])
                if not df_tracker.empty and "Evaluation Year" in df_tracker.columns
                else DEFAULT_EVALUATION_YEAR
            ),
            "Evaluation Round": (
                str(df_tracker["Evaluation Round"].iloc[0])
                if not df_tracker.empty and "Evaluation Round" in df_tracker.columns
                else str(DEFAULT_EVALUATION_ROUND)
            ),
            "Total Discovered Teams": str(len(df_tracker)),
            "Teams Completed": str(
                int((df_tracker["Team Progress Status"] == "COMPLETED").sum())
                if not df_tracker.empty
                else 0
            ),
            "Total Expected Working Members": str(
                int((df_members["Employment Status"] == "WORKING").sum())
                if not df_members.empty
                else 0
            ),
            "Completed Members": str(
                int((df_members["Overall Member Status"] == "COMPLETED").sum())
                if not df_members.empty
                else 0
            ),
            "In Progress Members": str(
                int((df_members["Overall Member Status"] == "IN_PROGRESS").sum())
                if not df_members.empty
                else 0
            ),
            "Not Started Members": str(
                int((df_members["Overall Member Status"] == "NOT_STARTED").sum())
                if not df_members.empty
                else 0
            ),
            "Total Issues": str(len(reports["issue_details"])),
        }

    return {
        "run_id": str(summary_payload.get("Run ID", "SHEETS_SNAPSHOT")),
        "execution_timestamp": str(summary_payload.get("Execution Timestamp", "")),
        "evaluation_year": str(summary_payload.get("Evaluation Year", "")),
        "evaluation_round": str(summary_payload.get("Evaluation Round", "")),
        "summary": summary_payload,
        "summary_path": None,
        "source": "google_sheets",
        "reports": reports,
        "project_tracker_display": _build_project_tracker_display(df_tracker),
        "run_history_all": df_history_sorted,
    }


def filter_project_tracker(
    df: pd.DataFrame,
    statuses: list[str] | None = None,
    search_query: str = "",
) -> pd.DataFrame:
    """Filter Project_Tracker rows by Team Progress Status and Team Name / Issue Summary."""
    if df.empty:
        return df.copy()
    filtered = df.copy()
    if statuses:
        filtered = filtered[filtered["Team Progress Status"].isin(statuses)]
    query = search_query.strip().lower()
    if query:
        team_match = filtered["Team Name"].astype(str).str.lower().str.contains(query, regex=False)
        issue_match = filtered["Issue Summary"].astype(str).str.lower().str.contains(query, regex=False)
        filtered = filtered[team_match | issue_match]
    return filtered.reset_index(drop=True)


def filter_member_progress(
    df: pd.DataFrame,
    teams: list[str] | None = None,
    overall_statuses: list[str] | None = None,
    employment_statuses: list[str] | None = None,
    search_query: str = "",
) -> pd.DataFrame:
    """Filter Member_Progress rows by team, status, and Employee ID/Name search."""
    if df.empty:
        return df.copy()
    filtered = df.copy()
    if teams:
        filtered = filtered[filtered["Team"].isin(teams)]
    if overall_statuses:
        filtered = filtered[filtered["Overall Member Status"].isin(overall_statuses)]
    if employment_statuses:
        filtered = filtered[filtered["Employment Status"].isin(employment_statuses)]
    query = search_query.strip().lower()
    if query:
        id_match = filtered["Employee ID"].astype(str).str.lower().str.contains(query, regex=False)
        name_match = filtered["Employee Name"].astype(str).str.lower().str.contains(query, regex=False)
        filtered = filtered[id_match | name_match]
    return filtered.reset_index(drop=True)


def filter_issue_details(
    df: pd.DataFrame,
    teams: list[str] | None = None,
    issue_types: list[str] | None = None,
    search_query: str = "",
) -> pd.DataFrame:
    """Filter Issue_Details rows by team, Issue Type, and Employee ID / Description search."""
    if df.empty:
        return df.copy()
    filtered = df.copy()
    if teams:
        filtered = filtered[filtered["Team"].isin(teams)]
    if issue_types:
        filtered = filtered[filtered["Issue Type"].isin(issue_types)]
    query = search_query.strip().lower()
    if query:
        id_match = filtered["Employee ID"].astype(str).str.lower().str.contains(query, regex=False)
        desc_match = filtered["Description"].astype(str).str.lower().str.contains(query, regex=False)
        exp_match = (
            filtered["Expected Value"].astype(str).str.lower().str.contains(query, regex=False)
            if "Expected Value" in filtered.columns
            else pd.Series(False, index=filtered.index)
        )
        act_match = (
            filtered["Actual Value"].astype(str).str.lower().str.contains(query, regex=False)
            if "Actual Value" in filtered.columns
            else pd.Series(False, index=filtered.index)
        )
        filtered = filtered[id_match | desc_match | exp_match | act_match]
    return filtered.reset_index(drop=True)


def _merge_direct_reports(*sources: dict | None) -> dict[str, set[str]]:
    merged: dict[str, set[str]] = {}
    for src in sources:
        if not isinstance(src, dict):
            continue
        for sup_id, subs in src.items():
            clean_sup = str(sup_id or "").strip()
            if not clean_sup or not subs:
                continue
            bucket = merged.setdefault(clean_sup, set())
            for sub_id in subs:
                clean_sub = str(sub_id or "").strip()
                if clean_sub and clean_sub != clean_sup:
                    bucket.add(clean_sub)
    return merged


def _build_fallback_names(
    account_info: dict | None,
    snapshot: dict | None = None,
) -> dict[str, str]:
    """Collect non-broken official fallback names from Accounting data and snapshot member_progress."""
    names: dict[str, str] = {}
    records_by_id = (account_info or {}).get("records_by_id") or {}
    if isinstance(records_by_id, dict):
        for raw_id, rec in records_by_id.items():
            if not isinstance(rec, dict):
                continue
            uid, uid_err = validate_employee_id(str(raw_id or "").strip())
            key = uid if uid is not None and uid_err is None else str(raw_id or "").strip().upper()
            raw_name = rec.get("name") or rec.get("name_eng") or ""
            if key and not is_broken_formula_text(raw_name):
                clean = normalize_person_name(raw_name)
                if clean:
                    names[key] = clean

    prev_members = ((snapshot or {}).get("reports") or {}).get("member_progress")
    if isinstance(prev_members, pd.DataFrame) and not prev_members.empty:
        if {"Employee ID", "Employee Name"}.issubset(prev_members.columns):
            for row in prev_members[["Employee ID", "Employee Name"]].to_dict("records"):
                uid, uid_err = validate_employee_id(str(row.get("Employee ID", "")).strip())
                key = uid if uid is not None and uid_err is None else str(row.get("Employee ID", "")).strip().upper()
                raw_name = row.get("Employee Name", "")
                if key and not is_broken_formula_text(raw_name):
                    clean = normalize_person_name(raw_name)
                    if clean:
                        names[key] = clean
    return names


def run_live_monitoring_scan(
    progress_callback: Callable[[int, int, str], None] | None = None,
    delay_seconds: float = 1.5,
    evaluation_year: str = DEFAULT_EVALUATION_YEAR,
    evaluation_round: int = DEFAULT_EVALUATION_ROUND,
    min_peer_count: int = MIN_PEER_COUNT,
    min_peer_count_one_subordinate: int = MIN_PEER_COUNT_ONE_SUBORDINATE,
    min_peer_count_multi_subordinate: int = MIN_PEER_COUNT_MULTI_SUBORDINATE,
    exact_supervisor_count: int = EXACT_SUPERVISOR_COUNT,
    min_subordinate_count_if_manager: int = MIN_SUBORDINATE_COUNT_IF_MANAGER,
    auto_derive_subordinates: bool = True,
    no_supervisor_teams: list[str] | set[str] | tuple[str, ...] | None = None,
    skip_completed: bool = False,
    target_teams: list[str] | None = None,
    existing_snapshot: dict | None = None,
    extra_direct_reports: dict[str, set[str]] | None = None,
) -> dict:
    """Run an end-to-end live Google Drive monitoring scan and save local reports."""
    gc = get_authenticated_gspread_client()
    account_sheet_id = get_dashboard_setting("ACCOUNT_SPREADSHEET_ID", ACCOUNT_SPREADSHEET_ID)
    account_ws = get_dashboard_setting("ACCOUNT_WORKSHEET_NAME", ACCOUNT_WORKSHEET_NAME)
    if account_sheet_id:
        account_info = load_account_employees_from_sheet(
            gc,
            account_sheet_id,
            target_worksheet=account_ws or None,
        )
    else:
        account_info = load_account_employees(account_dir=ACCOUNT_DATA_DIR)

    working_ids = account_info["working_ids"]
    registry = load_spreadsheet_registry()
    spreadsheet_cycles = load_spreadsheet_cycles(SPREADSHEET_CYCLES_FILE)

    discovered = discover_team_spreadsheets(
        gc,
        name_prefix=TEAM_SPREADSHEET_PREFIX,
        retry_forever=True,
    )
    recon = reconcile_discovered_with_registry(discovered, registry)
    reg_by_id = recon["reg_by_id"]

    skip_completed_names: set[str] = set()
    if skip_completed and isinstance(existing_snapshot, dict):
        prev_tracker = (existing_snapshot.get("reports") or {}).get("project_tracker")
        if isinstance(prev_tracker, pd.DataFrame) and not prev_tracker.empty:
            if {"Team Name", "Team Progress Status"}.issubset(prev_tracker.columns):
                comp_mask = (
                    prev_tracker["Team Progress Status"].astype(str).str.strip().str.upper()
                    == "COMPLETED"
                )
                skip_completed_names = {
                    str(v).strip()
                    for v in prev_tracker.loc[comp_mask, "Team Name"].tolist()
                    if str(v).strip()
                }

    target_team_set = (
        {str(t).strip() for t in target_teams if str(t).strip()}
        if target_teams
        else None
    )

    items_to_scan: list[dict] = []
    for item in discovered:
        tname = str(item.get("team_name", "")).strip()
        if target_team_set is not None and tname not in target_team_set:
            continue
        if skip_completed and tname in skip_completed_names:
            continue
        items_to_scan.append(item)

    teams_data: list[dict] = []
    total_to_scan = len(items_to_scan)
    for idx, item in enumerate(items_to_scan):
        sid = item["spreadsheet_id"]
        discovery_status = "REGISTERED" if sid in reg_by_id else "UNREGISTERED"
        record = {
            "team_name": item["team_name"],
            "spreadsheet_id": sid,
            "spreadsheet_url": item["spreadsheet_url"],
            "discovery_status": discovery_status,
            "access_status": "OK",
            "worksheet_status": "OK",
            "team_member_status": "OK",
            "master_evaluations_status": "OK",
            "df_team_member": pd.DataFrame(),
            "df_master_evaluations": pd.DataFrame(),
            "error_message": "",
        }
        try:
            tab_titles, tab_dfs = read_spreadsheet_tabs_with_retry(
                gc,
                sid,
                ("team_member", "master_evaluations"),
                retry_forever=True,
            )
            missing_tabs = [
                t for t in ("team_member", "master_evaluations") if t not in tab_titles
            ]
            if missing_tabs:
                record["worksheet_status"] = "FAILED"
                if "team_member" not in tab_titles:
                    record["team_member_status"] = "MISSING"
                if "master_evaluations" not in tab_titles:
                    record["master_evaluations_status"] = "MISSING"
                record["error_message"] = f"Missing worksheets: {missing_tabs}"

            if "team_member" in tab_dfs:
                record["df_team_member"] = tab_dfs["team_member"]
            if "master_evaluations" in tab_dfs:
                record["df_master_evaluations"] = tab_dfs["master_evaluations"]
        except Exception as error:
            record["access_status"] = "FAILED"
            record["worksheet_status"] = "FAILED"
            record["team_member_status"] = "FAILED"
            record["master_evaluations_status"] = "FAILED"
            record["error_message"] = str(error)

        teams_data.append(record)
        if progress_callback is not None:
            progress_callback(idx + 1, total_to_scan, item["team_name"])
        if delay_seconds > 0 and idx < total_to_scan - 1:
            time.sleep(delay_seconds)

    for missing in recon["missing_from_drive"]:
        m_name = str(missing.get("team_name", "")).strip()
        if target_team_set is not None and m_name not in target_team_set:
            continue
        if skip_completed and m_name in skip_completed_names:
            continue
        sid = missing["spreadsheet_id"]
        teams_data.append({
            "team_name": missing["team_name"],
            "spreadsheet_id": sid,
            "spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{sid}" if sid else "",
            "discovery_status": "MISSING_IN_DRIVE",
            "access_status": "FAILED",
            "worksheet_status": "FAILED",
            "team_member_status": "FAILED",
            "master_evaluations_status": "FAILED",
            "df_team_member": pd.DataFrame(),
            "df_master_evaluations": pd.DataFrame(),
            "error_message": "Registered spreadsheet missing from Google Drive",
        })

    merged_extra_dr = _merge_direct_reports(
        (existing_snapshot or {}).get("global_direct_reports"),
        extra_direct_reports,
    )
    monitoring_result = run_collection_monitoring(
        teams_data=teams_data,
        working_ids=working_ids,
        spreadsheet_cycles=spreadsheet_cycles,
        evaluation_year=evaluation_year,
        evaluation_round=evaluation_round,
        min_peer_count=min_peer_count,
        min_peer_count_one_subordinate=min_peer_count_one_subordinate,
        min_peer_count_multi_subordinate=min_peer_count_multi_subordinate,
        exact_supervisor_count=exact_supervisor_count,
        min_subordinate_count_if_manager=min_subordinate_count_if_manager,
        auto_derive_subordinates=auto_derive_subordinates,
        no_supervisor_teams=no_supervisor_teams,
        extra_direct_reports=merged_extra_dr or None,
        fallback_names=_build_fallback_names(account_info, existing_snapshot) or None,
    )

    is_partial_scan = (
        (skip_completed or target_team_set is not None)
        and isinstance(existing_snapshot, dict)
        and "reports" in existing_snapshot
    )
    if is_partial_scan:
        orig_reports = existing_snapshot["reports"]
        kept_tracker = orig_reports.get("project_tracker", pd.DataFrame(columns=PROJECT_TRACKER_COLUMNS)).copy()
        kept_members = orig_reports.get("member_progress", pd.DataFrame(columns=MEMBER_PROGRESS_COLUMNS)).copy()
        kept_issues = orig_reports.get("issue_details", pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS)).copy()
        kept_sync = orig_reports.get("team_member_sync", pd.DataFrame(columns=SYNC_REPORT_COLUMNS)).copy()

        for rec in teams_data:
            t_name = str(rec.get("team_name", "")).strip()
            t_sid = str(rec.get("spreadsheet_id", "")).strip()
            kept_tracker = _filter_out_target_team_rows(kept_tracker, t_sid, t_name, team_col="Team Name")
            kept_members = _filter_out_target_team_rows(kept_members, t_sid, t_name, team_col="Team")
            kept_issues = _filter_out_target_team_rows(kept_issues, t_sid, t_name, team_col="Team")
            kept_sync = _filter_out_target_team_rows(kept_sync, t_sid, t_name, team_col="Team")

        new_reports = monitoring_result["reports"]
        merged_tracker = _concat_preserving_schema(
            [kept_tracker, new_reports.get("project_tracker", pd.DataFrame())],
            PROJECT_TRACKER_COLUMNS,
        )
        merged_members = _concat_preserving_schema(
            [kept_members, new_reports.get("member_progress", pd.DataFrame())],
            MEMBER_PROGRESS_COLUMNS,
        )
        new_issues = _assign_collision_free_issue_ids(
            kept_issues,
            new_reports.get("issue_details", pd.DataFrame()),
        )
        merged_issues = _concat_preserving_schema(
            [kept_issues, new_issues],
            ISSUE_DETAILS_COLUMNS,
        )
        merged_sync = _concat_preserving_schema(
            [kept_sync, new_reports.get("team_member_sync", pd.DataFrame())],
            SYNC_REPORT_COLUMNS,
        )
        merged_summary = _recompute_monitoring_summary(
            run_id=monitoring_result["run_id"],
            execution_timestamp=monitoring_result["execution_timestamp"],
            evaluation_year=str(evaluation_year),
            evaluation_round=int(evaluation_round),
            df_tracker=merged_tracker,
            df_sync=merged_sync,
            df_issues=merged_issues,
        )
        merged_history = pd.DataFrame([merged_summary], columns=MONITORING_RUN_HISTORY_COLUMNS)
        monitoring_result["reports"] = {
            "project_tracker": merged_tracker,
            "member_progress": merged_members,
            "issue_details": merged_issues,
            "team_member_sync": merged_sync,
            "run_history": merged_history,
        }
        monitoring_result["summary"] = merged_summary
        monitoring_result["global_direct_reports"] = {
            k: sorted(v)
            for k, v in _merge_direct_reports(
                (existing_snapshot or {}).get("global_direct_reports"),
                monitoring_result.get("global_direct_reports"),
            ).items()
        }

    monitoring_result["scan_params"] = {
        "min_peer_count": int(min_peer_count),
        "min_peer_count_one_subordinate": int(min_peer_count_one_subordinate),
        "min_peer_count_multi_subordinate": int(min_peer_count_multi_subordinate),
        "exact_supervisor_count": int(exact_supervisor_count),
        "min_subordinate_count_if_manager": int(min_subordinate_count_if_manager),
        "auto_derive_subordinates": bool(auto_derive_subordinates),
        "no_supervisor_teams": list(no_supervisor_teams) if no_supervisor_teams is not None else None,
    }

    local_paths = save_monitoring_reports_locally(
        monitoring_result=monitoring_result,
        reports_dir=MONITORING_REPORTS_DIR,
    )

    return {
        "monitoring_result": monitoring_result,
        "local_paths": local_paths,
        "account_source_file": account_info["source_file"],
        "scanned_teams_count": total_to_scan,
        "skipped_completed_count": len(skip_completed_names) if skip_completed else 0,
    }


class TeamRescanError(RuntimeError):
    """Raised when re-scanning a single team fails before snapshot persistence."""


class SnapshotPersistenceError(RuntimeError):
    """Raised when a single-team re-scan succeeds in memory but saving locally fails."""

    def __init__(self, message: str, updated_snapshot: dict, original_error: Exception) -> None:
        super().__init__(message)
        self.updated_snapshot = updated_snapshot
        self.original_error = original_error


def _safe_int(val: object) -> int:
    try:
        text = str(val).strip()
        return int(float(text)) if text else 0
    except (ValueError, TypeError):
        return 0


def _recompute_monitoring_summary(
    run_id: str,
    execution_timestamp: str,
    evaluation_year: str,
    evaluation_round: str | int,
    df_tracker: pd.DataFrame,
    df_sync: pd.DataFrame,
    df_issues: pd.DataFrame,
) -> dict[str, str]:
    """Recompute Run_History / summary KPIs from merged report DataFrames."""
    total_teams = len(df_tracker)
    if df_tracker.empty:
        failed_teams = 0
        teams_completed = 0
        teams_in_progress = 0
        teams_not_started = 0
        total_working = 0
        total_completed = 0
        total_in_progress = 0
        total_not_started = 0
        total_not_working = 0
    else:
        statuses = df_tracker["Team Progress Status"].astype(str).str.strip()
        failed_teams = int((statuses == "INSPECTION_FAILED").sum())
        teams_completed = int((statuses == "COMPLETED").sum())
        teams_in_progress = int((statuses == "IN_PROGRESS").sum())
        teams_not_started = int((statuses == "NOT_STARTED").sum())
        total_working = int(df_tracker["Working Members"].map(_safe_int).sum())
        total_completed = int(df_tracker["Completed Members"].map(_safe_int).sum())
        total_in_progress = int(df_tracker["Members In Progress"].map(_safe_int).sum())
        total_not_started = int(df_tracker["Members Not Started"].map(_safe_int).sum())
        total_not_working = int(df_tracker["Not Working Members"].map(_safe_int).sum())

    successfully_inspected = max(0, total_teams - failed_teams)
    return {
        "Run ID": str(run_id),
        "Execution Timestamp": str(execution_timestamp),
        "Evaluation Year": str(evaluation_year),
        "Evaluation Round": str(evaluation_round),
        "Total Discovered Teams": str(total_teams),
        "Successfully Inspected Teams": str(successfully_inspected),
        "Failed Teams": str(failed_teams),
        "Total Expected Working Members": str(total_working),
        "Completed Members": str(total_completed),
        "In Progress Members": str(total_in_progress),
        "Not Started Members": str(total_not_started),
        "Not Working Members": str(total_not_working),
        "Teams Completed": str(teams_completed),
        "Teams In Progress": str(teams_in_progress),
        "Teams Not Started": str(teams_not_started),
        "Teams With Inspection Errors": str(failed_teams),
        "Synchronization Candidates": str(len(df_sync)),
        "Total Issues": str(len(df_issues)),
    }


def _resolve_target_team_from_snapshot(
    snapshot: dict,
    team_name: str,
    spreadsheet_id: str = "",
) -> tuple[str, str, str, str]:
    """Resolve (team_name, spreadsheet_id, spreadsheet_url, discovery_status) for target team."""
    clean_team = str(team_name).strip()
    clean_sid = str(spreadsheet_id).strip()
    df_tracker = snapshot.get("reports", {}).get("project_tracker", pd.DataFrame())

    if not df_tracker.empty:
        matched = pd.DataFrame()
        if clean_sid and "Spreadsheet ID" in df_tracker.columns:
            matched = df_tracker[
                df_tracker["Spreadsheet ID"].astype(str).str.strip() == clean_sid
            ]
        if matched.empty and clean_team and "Team Name" in df_tracker.columns:
            matched = df_tracker[
                df_tracker["Team Name"].astype(str).str.strip() == clean_team
            ]
            if not clean_sid and len(matched) > 1:
                raise TeamRescanError(
                    f"Ambiguous team name '{clean_team}' matches {len(matched)} rows in Project_Tracker "
                    "without a Spreadsheet ID."
                )
        if not matched.empty:
            row = matched.iloc[0]
            resolved_team = str(row.get("Team Name", "")).strip() or clean_team
            resolved_sid = str(row.get("Spreadsheet ID", "")).strip() or clean_sid
            resolved_url = str(row.get("Spreadsheet URL", "")).strip()
            resolved_disc = str(row.get("Discovery Status", "")).strip()
            return resolved_team, resolved_sid, resolved_url, resolved_disc

    return (
        clean_team,
        clean_sid,
        f"https://docs.google.com/spreadsheets/d/{clean_sid}" if clean_sid else "",
        "REGISTERED",
    )


def _concat_preserving_schema(
    frames: list[pd.DataFrame],
    columns: list[str],
) -> pd.DataFrame:
    """Concatenate non-empty DataFrames while preserving exact column schema and avoiding empty-concat warnings."""
    non_empty = [df for df in frames if df is not None and not df.empty]
    if not non_empty:
        return pd.DataFrame(columns=columns)
    return pd.concat(non_empty, ignore_index=True).reindex(columns=columns, fill_value="")


def _filter_out_target_team_rows(
    df: pd.DataFrame,
    target_sid: str,
    target_team: str,
    team_col: str,
) -> pd.DataFrame:
    """Remove only the target team's rows, preferring Spreadsheet ID exclusively when present."""
    if df is None or df.empty:
        return df.copy() if df is not None else pd.DataFrame()

    if target_sid and "Spreadsheet ID" in df.columns:
        sid_series = df["Spreadsheet ID"].astype(str).str.strip()
        sid_mask = sid_series == target_sid
        if sid_mask.any():
            return df.loc[~sid_mask].copy()

    if team_col in df.columns:
        team_mask = df[team_col].astype(str).str.strip() == target_team
        if not target_sid and "Spreadsheet ID" in df.columns and team_mask.any():
            distinct_sids = {
                s for s in df.loc[team_mask, "Spreadsheet ID"].astype(str).str.strip() if s
            }
            if len(distinct_sids) > 1:
                raise TeamRescanError(
                    f"Ambiguous team '{target_team}' spans multiple Spreadsheet IDs; "
                    "Spreadsheet ID is required to avoid dropping unrelated rows."
                )
        return df.loc[~team_mask].copy()

    return df.copy()


def _assign_collision_free_issue_ids(
    kept_issues: pd.DataFrame,
    new_issues: pd.DataFrame,
) -> pd.DataFrame:
    """Preserve existing Issue IDs on unrelated rows and assign 5-digit ISS-xxxxx IDs to new rows."""
    if new_issues is None or new_issues.empty:
        return new_issues.copy() if new_issues is not None else pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS)

    existing_ids: set[str] = set()
    max_num = 0
    if kept_issues is not None and not kept_issues.empty and "Issue ID" in kept_issues.columns:
        for raw_id in kept_issues["Issue ID"].astype(str):
            clean_id = raw_id.strip()
            if clean_id:
                existing_ids.add(clean_id)
                match = re.fullmatch(r"ISS-(\d+)", clean_id)
                if match:
                    max_num = max(max_num, int(match.group(1)))

    assigned: list[str] = []
    next_num = max_num + 1
    for _ in range(len(new_issues)):
        candidate = f"ISS-{next_num:05d}"
        while candidate in existing_ids:
            next_num += 1
            candidate = f"ISS-{next_num:05d}"
        existing_ids.add(candidate)
        assigned.append(candidate)
        next_num += 1

    updated_new = new_issues.copy()
    updated_new["Issue ID"] = assigned
    return updated_new


def rescan_single_team_into_snapshot(
    snapshot: dict,
    team_name: str,
    spreadsheet_id: str = "",
    gc=None,
    reports_dir: Path | None = MONITORING_REPORTS_DIR,
    evaluation_year: str | None = None,
    evaluation_round: int | None = None,
    min_peer_count: int | None = None,
    min_peer_count_one_subordinate: int | None = None,
    min_peer_count_multi_subordinate: int | None = None,
    exact_supervisor_count: int | None = None,
    min_subordinate_count_if_manager: int | None = None,
    auto_derive_subordinates: bool | None = None,
    no_supervisor_teams: list[str] | set[str] | tuple[str, ...] | None = None,
    extra_direct_reports: dict[str, set[str]] | None = None,
    require_metadata: bool = False,
) -> dict:
    """Re-scan only the specified team from Google Sheets and merge into a new snapshot."""
    if snapshot is None or "reports" not in snapshot:
        raise TeamRescanError("Cannot re-scan team: no monitoring snapshot is loaded.")

    target_team, target_sid, target_url, target_discovery = _resolve_target_team_from_snapshot(
        snapshot=snapshot,
        team_name=team_name,
        spreadsheet_id=spreadsheet_id,
    )
    if not target_team:
        raise TeamRescanError("Cannot re-scan team: team_name is required.")

    orig_tracker_check = snapshot["reports"].get("project_tracker", pd.DataFrame())
    if not orig_tracker_check.empty and "Team Name" in orig_tracker_check.columns:
        same_name_rows = orig_tracker_check[
            orig_tracker_check["Team Name"].astype(str).str.strip() == target_team
        ]
        if len(same_name_rows) > 1:
            raise TeamRescanError(
                f"Ambiguous team name '{target_team}' appears {len(same_name_rows)} times in Project_Tracker; "
                "cannot safely merge Team-only reports without risking unrelated records."
            )

    all_explicit_thresholds = all(
        x is not None
        for x in (
            min_peer_count,
            min_peer_count_one_subordinate,
            min_peer_count_multi_subordinate,
            exact_supervisor_count,
            min_subordinate_count_if_manager,
            auto_derive_subordinates,
        )
    )
    snap_meta_status = str(snapshot.get("metadata_status") or "").strip()
    raw_snap_sp = snapshot.get("scan_params")
    raw_snap_gdr = snapshot.get("global_direct_reports")
    sp_valid, sp_errs = (
        validate_scan_params(raw_snap_sp) if raw_snap_sp is not None else (None, [])
    )
    gdr_valid, gdr_errs = (
        validate_global_direct_reports(raw_snap_gdr) if raw_snap_gdr is not None else (None, [])
    )

    if (sp_errs or snap_meta_status == "malformed") and not all_explicit_thresholds:
        raise TeamRescanError(
            "Snapshot monitoring scan_params metadata is malformed; run a full monitoring scan "
            "or provide explicit scan thresholds before rescanning."
        )
    if (gdr_errs or snap_meta_status == "malformed") and extra_direct_reports is None:
        raise TeamRescanError(
            "Snapshot monitoring global_direct_reports metadata is malformed; run a full "
            "monitoring scan or provide explicit extra_direct_reports before rescanning."
        )

    rescan_warnings: list[str] = []
    if require_metadata:
        if sp_valid is None and not all_explicit_thresholds:
            raise TeamRescanError(
                "Snapshot is missing persisted scan_params metadata; cannot rescan with require_metadata=True."
            )
        if gdr_valid is None and extra_direct_reports is None:
            raise TeamRescanError(
                "Snapshot is missing persisted global_direct_reports metadata; cannot rescan with require_metadata=True."
            )

    if sp_valid is None and not all_explicit_thresholds:
        rescan_warnings.append(
            "Snapshot is missing persisted scan_params metadata; using config defaults for this rescan only."
        )
    if gdr_valid is None and extra_direct_reports is None:
        rescan_warnings.append(
            "Snapshot is missing persisted global_direct_reports metadata; cross-team direct reports may be incomplete."
        )

    has_verified_scan_params = (sp_valid is not None) or all_explicit_thresholds
    has_verified_gdr = (gdr_valid is not None) or (extra_direct_reports is not None)
    used_default_thresholds = not has_verified_scan_params

    eval_year = str(evaluation_year or snapshot.get("evaluation_year") or DEFAULT_EVALUATION_YEAR)
    eval_round = int(evaluation_round or snapshot.get("evaluation_round") or DEFAULT_EVALUATION_ROUND)

    try:
        client = gc or get_authenticated_gspread_client()
        if not target_sid:
            discovered = discover_team_spreadsheets(
                client,
                name_prefix=TEAM_SPREADSHEET_PREFIX,
                retry_forever=True,
            )
            for item in discovered:
                if str(item.get("team_name", "")).strip() == target_team:
                    target_sid = str(item.get("spreadsheet_id", "")).strip()
                    target_url = str(item.get("spreadsheet_url", "")).strip() or target_url
                    break
        if not target_sid:
            raise TeamRescanError(
                f"Could not resolve Spreadsheet ID for team '{target_team}'."
            )
        if not target_url:
            target_url = f"https://docs.google.com/spreadsheets/d/{target_sid}"

        account_sheet_id = get_dashboard_setting("ACCOUNT_SPREADSHEET_ID", ACCOUNT_SPREADSHEET_ID)
        account_ws = get_dashboard_setting("ACCOUNT_WORKSHEET_NAME", ACCOUNT_WORKSHEET_NAME)
        if account_sheet_id:
            account_info = load_account_employees_from_sheet(
                client,
                account_sheet_id,
                target_worksheet=account_ws or None,
            )
        else:
            account_info = load_account_employees(account_dir=ACCOUNT_DATA_DIR)

        working_ids = account_info["working_ids"]
        registry = load_spreadsheet_registry()
        spreadsheet_cycles = load_spreadsheet_cycles(SPREADSHEET_CYCLES_FILE)
        reg_entries = registry.get("teams") if isinstance(registry.get("teams"), dict) else registry
        reg_ids = {
            str(entry.get("spreadsheet_id", "")).strip()
            for entry in (reg_entries or {}).values()
            if isinstance(entry, dict) and str(entry.get("spreadsheet_id", "")).strip()
        }
        if not target_discovery:
            target_discovery = "REGISTERED" if target_sid in reg_ids else "UNREGISTERED"

        tab_titles, tab_dfs = read_spreadsheet_tabs_with_retry(
            client,
            target_sid,
            ("team_member", "master_evaluations"),
            retry_forever=True,
        )
        missing_tabs = [
            t for t in ("team_member", "master_evaluations") if t not in tab_titles
        ]
        team_record = {
            "team_name": target_team,
            "spreadsheet_id": target_sid,
            "spreadsheet_url": target_url,
            "discovery_status": target_discovery,
            "access_status": "OK",
            "worksheet_status": "FAILED" if missing_tabs else "OK",
            "team_member_status": "MISSING" if "team_member" in missing_tabs else "OK",
            "master_evaluations_status": "MISSING" if "master_evaluations" in missing_tabs else "OK",
            "df_team_member": tab_dfs.get("team_member", pd.DataFrame()),
            "df_master_evaluations": tab_dfs.get("master_evaluations", pd.DataFrame()),
            "error_message": f"Missing worksheets: {missing_tabs}" if missing_tabs else "",
        }
        if missing_tabs:
            raise TeamRescanError(team_record["error_message"])

        snap_params = sp_valid if sp_valid is not None else {}
        eff_min_peer = int(
            snap_params.get("min_peer_count", MIN_PEER_COUNT)
            if min_peer_count is None
            else min_peer_count
        )
        eff_min_peer_1 = int(
            snap_params.get("min_peer_count_one_subordinate", MIN_PEER_COUNT_ONE_SUBORDINATE)
            if min_peer_count_one_subordinate is None
            else min_peer_count_one_subordinate
        )
        eff_min_peer_2 = int(
            snap_params.get("min_peer_count_multi_subordinate", MIN_PEER_COUNT_MULTI_SUBORDINATE)
            if min_peer_count_multi_subordinate is None
            else min_peer_count_multi_subordinate
        )
        eff_exact_sup = int(
            snap_params.get("exact_supervisor_count", EXACT_SUPERVISOR_COUNT)
            if exact_supervisor_count is None
            else exact_supervisor_count
        )
        eff_min_sub_mgr = int(
            snap_params.get("min_subordinate_count_if_manager", MIN_SUBORDINATE_COUNT_IF_MANAGER)
            if min_subordinate_count_if_manager is None
            else min_subordinate_count_if_manager
        )
        eff_auto_derive = bool(
            snap_params.get("auto_derive_subordinates", True)
            if auto_derive_subordinates is None
            else auto_derive_subordinates
        )
        eff_no_sup_teams = (
            snap_params.get("no_supervisor_teams")
            if no_supervisor_teams is None
            else no_supervisor_teams
        )
        merged_extra_dr = _merge_direct_reports(
            gdr_valid,
            extra_direct_reports,
        )
        team_monitoring = run_collection_monitoring(
            teams_data=[team_record],
            working_ids=working_ids,
            spreadsheet_cycles=spreadsheet_cycles,
            evaluation_year=eval_year,
            evaluation_round=eval_round,
            min_peer_count=eff_min_peer,
            min_peer_count_one_subordinate=eff_min_peer_1,
            min_peer_count_multi_subordinate=eff_min_peer_2,
            exact_supervisor_count=eff_exact_sup,
            min_subordinate_count_if_manager=eff_min_sub_mgr,
            auto_derive_subordinates=eff_auto_derive,
            no_supervisor_teams=eff_no_sup_teams,
            extra_direct_reports=merged_extra_dr or None,
            fallback_names=_build_fallback_names(account_info, snapshot) or None,
        )
    except TeamRescanError:
        raise
    except Exception as error:
        raise TeamRescanError(
            f"Single-team re-scan failed for '{target_team}' ({type(error).__name__}): {error}"
        ) from error

    # Merge refreshed team into copies of existing snapshot reports (never mutate original snapshot)
    orig_reports = snapshot["reports"]
    team_reports = team_monitoring["reports"]

    orig_tracker = orig_reports.get("project_tracker", pd.DataFrame(columns=PROJECT_TRACKER_COLUMNS)).copy()
    kept_tracker = _filter_out_target_team_rows(
        orig_tracker,
        target_sid=target_sid,
        target_team=target_team,
        team_col="Team Name",
    )
    merged_tracker = _concat_preserving_schema(
        [kept_tracker, team_reports["project_tracker"]],
        PROJECT_TRACKER_COLUMNS,
    )
    pct_col_letter = _excel_col_letter(PROJECT_TRACKER_COLUMNS.index("Progress Percentage"))
    if not merged_tracker.empty:
        merged_tracker["Progress Bar"] = [
            build_progress_bar_formula(row_num, pct_col_letter)
            for row_num in range(2, len(merged_tracker) + 2)
        ]

    orig_members = orig_reports.get("member_progress", pd.DataFrame(columns=MEMBER_PROGRESS_COLUMNS)).copy()
    kept_members = _filter_out_target_team_rows(
        orig_members,
        target_sid="",
        target_team=target_team,
        team_col="Team",
    )
    merged_members = _concat_preserving_schema(
        [kept_members, team_reports["member_progress"]],
        MEMBER_PROGRESS_COLUMNS,
    )

    orig_issues = orig_reports.get("issue_details", pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS)).copy()
    kept_issues = _filter_out_target_team_rows(
        orig_issues,
        target_sid="",
        target_team=target_team,
        team_col="Team",
    )
    new_team_issues = _assign_collision_free_issue_ids(
        kept_issues,
        team_reports["issue_details"],
    )
    merged_issues = _concat_preserving_schema(
        [kept_issues, new_team_issues],
        ISSUE_DETAILS_COLUMNS,
    )

    orig_sync = orig_reports.get("team_member_sync", pd.DataFrame(columns=SYNC_REPORT_COLUMNS)).copy()
    kept_sync = _filter_out_target_team_rows(
        orig_sync,
        target_sid=target_sid,
        target_team=target_team,
        team_col="Team",
    )
    merged_sync = _concat_preserving_schema(
        [kept_sync, team_reports["team_member_sync"]],
        SYNC_REPORT_COLUMNS,
    )

    new_run_id = team_monitoring["run_id"]
    new_exec_ts = team_monitoring["execution_timestamp"]
    merged_summary = _recompute_monitoring_summary(
        run_id=new_run_id,
        execution_timestamp=new_exec_ts,
        evaluation_year=eval_year,
        evaluation_round=eval_round,
        df_tracker=merged_tracker,
        df_sync=merged_sync,
        df_issues=merged_issues,
    )
    merged_history = pd.DataFrame([merged_summary], columns=MONITORING_RUN_HISTORY_COLUMNS)

    merged_reports = {
        "project_tracker": merged_tracker,
        "member_progress": merged_members,
        "issue_details": merged_issues,
        "team_member_sync": merged_sync,
        "run_history": merged_history,
    }
    merged_gdr_out: dict[str, list[str]] | None = None
    if has_verified_gdr:
        merged_gdr_out = {
            k: sorted(v)
            for k, v in _merge_direct_reports(
                gdr_valid,
                extra_direct_reports,
                team_monitoring.get("global_direct_reports"),
            ).items()
        }

    verified_scan_params_out: dict[str, Any] | None = None
    if has_verified_scan_params:
        verified_scan_params_out = {
            "min_peer_count": eff_min_peer,
            "min_peer_count_one_subordinate": eff_min_peer_1,
            "min_peer_count_multi_subordinate": eff_min_peer_2,
            "exact_supervisor_count": eff_exact_sup,
            "min_subordinate_count_if_manager": eff_min_sub_mgr,
            "auto_derive_subordinates": eff_auto_derive,
            "no_supervisor_teams": (
                sorted({str(x).strip() for x in eff_no_sup_teams if str(x).strip()})
                if eff_no_sup_teams is not None
                else None
            ),
        }

    if has_verified_scan_params and has_verified_gdr:
        updated_meta_status = "complete"
    elif has_verified_scan_params or has_verified_gdr:
        updated_meta_status = "partial"
    else:
        updated_meta_status = "legacy_missing"

    merged_monitoring_result = {
        "run_id": new_run_id,
        "execution_timestamp": new_exec_ts,
        "timestamp_slug": team_monitoring["timestamp_slug"],
        "evaluation_year": eval_year,
        "evaluation_round": eval_round,
        "reports": merged_reports,
        "summary": merged_summary,
        **({"global_direct_reports": merged_gdr_out} if merged_gdr_out is not None else {}),
        **({"scan_params": verified_scan_params_out} if verified_scan_params_out is not None else {}),
    }

    updated_snapshot = {
        "run_id": new_run_id,
        "execution_timestamp": new_exec_ts,
        "evaluation_year": eval_year,
        "evaluation_round": str(eval_round),
        "summary": merged_summary,
        "summary_path": snapshot.get("summary_path"),
        "source": snapshot.get("source", "local"),
        "reports": merged_reports,
        "project_tracker_display": _build_project_tracker_display(merged_tracker),
        "run_history_all": (
            _load_aggregated_run_history(reports_dir, merged_history)
            if reports_dir is not None
            else merged_history
        ),
        "global_direct_reports": merged_gdr_out,
        "scan_params": verified_scan_params_out,
        "metadata_status": updated_meta_status,
        "metadata_warnings": rescan_warnings,
    }

    local_paths = None
    if reports_dir is not None:
        try:
            local_paths = save_monitoring_reports_locally(
                monitoring_result=merged_monitoring_result,
                reports_dir=reports_dir,
            )
            if "summary" in local_paths:
                updated_snapshot["summary_path"] = local_paths["summary"]
                updated_snapshot["run_history_all"] = _load_aggregated_run_history(
                    reports_dir, merged_history
                )
        except Exception as error:
            raise SnapshotPersistenceError(
                f"Team '{target_team}' was re-scanned, but saving the updated snapshot failed "
                f"({type(error).__name__}): {error}",
                updated_snapshot=updated_snapshot,
                original_error=error,
            ) from error

    return {
        "snapshot": updated_snapshot,
        "team_name": target_team,
        "spreadsheet_id": target_sid,
        "local_paths": local_paths,
        "team_issues_count": len(team_reports["issue_details"]),
        "metadata_status": updated_meta_status,
        "metadata_warnings": rescan_warnings,
        "used_default_thresholds": used_default_thresholds,
    }


def remove_team_from_registry_and_snapshot(
    snapshot: dict,
    team_name: str,
    spreadsheet_id: str = "",
    registry_path: Path | None = None,
    reports_dir: Path | None = MONITORING_REPORTS_DIR,
) -> dict:
    """Unregister an empty/deleted team from team_spreadsheets.json and remove it from the monitoring snapshot."""
    import secrets

    from src.config import REGISTRY_JSON_FILE
    from src.registry import save_spreadsheet_registry

    if snapshot is None or "reports" not in snapshot:
        raise TeamRescanError("Cannot remove team: no monitoring snapshot is loaded.")

    target_team, target_sid, _, _ = _resolve_target_team_from_snapshot(
        snapshot=snapshot,
        team_name=team_name,
        spreadsheet_id=spreadsheet_id,
    )
    if not target_team:
        raise TeamRescanError("Cannot remove team: team_name is required.")

    reg_file = registry_path if registry_path is not None else REGISTRY_JSON_FILE
    removed_registry_keys: list[str] = []
    if reg_file.exists():
        reg = load_spreadsheet_registry(reg_file)
        if isinstance(reg, dict) and reg:
            new_reg: dict = {}
            for k, val in reg.items():
                entry_sid = str(val.get("spreadsheet_id", "")).strip() if isinstance(val, dict) else ""
                if str(k).strip() == target_team or (target_sid and entry_sid == target_sid):
                    removed_registry_keys.append(str(k))
                else:
                    new_reg[k] = val
            if removed_registry_keys:
                save_spreadsheet_registry(new_reg, reg_file)

    cycles_file = (
        SPREADSHEET_CYCLES_FILE
        if reg_file == REGISTRY_JSON_FILE
        else reg_file.parent / "spreadsheet_cycles.json"
    )
    if cycles_file.exists():
        try:
            cycles_data = json.loads(cycles_file.read_text(encoding="utf-8"))
            if isinstance(cycles_data, dict):
                filtered_cycles = {
                    sid_key: cval
                    for sid_key, cval in cycles_data.items()
                    if sid_key != target_sid
                    and not (
                        isinstance(cval, dict)
                        and str(cval.get("team_name", "")).strip() == target_team
                    )
                }
                if len(filtered_cycles) != len(cycles_data):
                    cycles_file.write_text(
                        json.dumps(filtered_cycles, indent=4, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
        except Exception:
            pass

    orig_reports = snapshot["reports"]
    orig_tracker = orig_reports.get("project_tracker", pd.DataFrame(columns=PROJECT_TRACKER_COLUMNS)).copy()
    kept_tracker = _filter_out_target_team_rows(
        orig_tracker,
        target_sid=target_sid,
        target_team=target_team,
        team_col="Team Name",
    ).reset_index(drop=True)
    pct_col_letter = _excel_col_letter(PROJECT_TRACKER_COLUMNS.index("Progress Percentage"))
    if not kept_tracker.empty:
        kept_tracker["Progress Bar"] = [
            build_progress_bar_formula(row_num, pct_col_letter)
            for row_num in range(2, len(kept_tracker) + 2)
        ]

    orig_members = orig_reports.get("member_progress", pd.DataFrame(columns=MEMBER_PROGRESS_COLUMNS)).copy()
    kept_members = _filter_out_target_team_rows(
        orig_members,
        target_sid="",
        target_team=target_team,
        team_col="Team",
    ).reset_index(drop=True)

    orig_issues = orig_reports.get("issue_details", pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS)).copy()
    kept_issues = _filter_out_target_team_rows(
        orig_issues,
        target_sid="",
        target_team=target_team,
        team_col="Team",
    ).reset_index(drop=True)

    orig_sync = orig_reports.get("team_member_sync", pd.DataFrame(columns=SYNC_REPORT_COLUMNS)).copy()
    kept_sync = _filter_out_target_team_rows(
        orig_sync,
        target_sid=target_sid,
        target_team=target_team,
        team_col="Team",
    ).reset_index(drop=True)

    now_pp = now_phnom_penh()
    ts_slug = now_pp.strftime("%Y%m%d_%H%M%S")
    new_exec_ts = now_pp.strftime("%Y-%m-%dT%H:%M:%S")
    new_run_id = f"MON_{ts_slug}_{secrets.token_hex(3).upper()}"
    eval_year = str(snapshot.get("evaluation_year") or DEFAULT_EVALUATION_YEAR)
    eval_round = int(snapshot.get("evaluation_round") or DEFAULT_EVALUATION_ROUND)

    merged_summary = _recompute_monitoring_summary(
        run_id=new_run_id,
        execution_timestamp=new_exec_ts,
        evaluation_year=eval_year,
        evaluation_round=eval_round,
        df_tracker=kept_tracker,
        df_sync=kept_sync,
        df_issues=kept_issues,
    )
    merged_history = pd.DataFrame([merged_summary], columns=MONITORING_RUN_HISTORY_COLUMNS)
    merged_reports = {
        "project_tracker": kept_tracker,
        "member_progress": kept_members,
        "issue_details": kept_issues,
        "team_member_sync": kept_sync,
        "run_history": merged_history,
    }
    rem_sp, _ = (
        validate_scan_params(snapshot.get("scan_params"))
        if snapshot.get("scan_params") is not None
        else (None, [])
    )
    rem_gdr, _ = (
        validate_global_direct_reports(snapshot.get("global_direct_reports"))
        if snapshot.get("global_direct_reports") is not None
        else (None, [])
    )
    merged_monitoring_result = {
        "run_id": new_run_id,
        "execution_timestamp": new_exec_ts,
        "timestamp_slug": ts_slug,
        "evaluation_year": eval_year,
        "evaluation_round": eval_round,
        "reports": merged_reports,
        "summary": merged_summary,
        **({"global_direct_reports": rem_gdr} if rem_gdr is not None else {}),
        **({"scan_params": rem_sp} if rem_sp is not None else {}),
    }

    updated_snapshot = {
        "run_id": new_run_id,
        "execution_timestamp": new_exec_ts,
        "evaluation_year": eval_year,
        "evaluation_round": str(eval_round),
        "summary": merged_summary,
        "summary_path": snapshot.get("summary_path"),
        "source": snapshot.get("source", "local"),
        "reports": merged_reports,
        "project_tracker_display": _build_project_tracker_display(kept_tracker),
        "run_history_all": (
            _load_aggregated_run_history(reports_dir, merged_history)
            if reports_dir is not None
            else merged_history
        ),
        "global_direct_reports": rem_gdr,
        "scan_params": rem_sp,
        **(
            {"metadata_status": snapshot["metadata_status"]}
            if "metadata_status" in snapshot
            else {}
        ),
        **(
            {"metadata_warnings": snapshot["metadata_warnings"]}
            if "metadata_warnings" in snapshot
            else {}
        ),
    }

    local_paths = None
    if reports_dir is not None:
        try:
            local_paths = save_monitoring_reports_locally(
                monitoring_result=merged_monitoring_result,
                reports_dir=reports_dir,
            )
            if "summary" in local_paths:
                updated_snapshot["summary_path"] = local_paths["summary"]
                updated_snapshot["run_history_all"] = _load_aggregated_run_history(
                    reports_dir, merged_history
                )
        except Exception as error:
            raise SnapshotPersistenceError(
                f"Team '{target_team}' was removed, but saving the updated snapshot failed "
                f"({type(error).__name__}): {error}",
                updated_snapshot=updated_snapshot,
                original_error=error,
            ) from error

    return {
        "snapshot": updated_snapshot,
        "team_name": target_team,
        "spreadsheet_id": target_sid,
        "removed_from_registry": bool(removed_registry_keys),
        "removed_registry_keys": removed_registry_keys,
        "local_paths": local_paths,
    }
