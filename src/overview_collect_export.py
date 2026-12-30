"""Backend logic for Overview's Collect & Export Team Relationships section."""

import re
import time
from typing import Any, Callable, Sequence

import gspread
import pandas as pd

from src.config import (
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    EVALUATION_COLUMNS,
    FINAL_MASTER_EXPORT_COLUMNS,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
    UPLOAD_BATCH_SIZE,
)
from src.core.identifiers import normalize_relationship_type, validate_employee_id
from src.export_builder import (
    assert_not_master_spreadsheet,
    build_master_export_dataframe,
    upload_master_export_a_to_n,
)
from src.formalize_dashboard import (
    collect_teams_with_progress,
    fetch_team_member_profiles_across_teams,
)
from src.sheets_client import call_with_429_retry

_SPREADSHEET_URL_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]+)")
_SPREADSHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,}$")

RELATIONSHIP_TYPES: tuple[str, ...] = ("Peer", "Supervisor", "Subordinate")


def parse_spreadsheet_id(raw_input: str) -> str:
    """Extract a Google Spreadsheet ID from either a raw ID or a full Google Sheets URL."""
    text = str(raw_input or "").strip()
    if not text:
        raise ValueError("Target Google Sheet ID or URL is required.")

    match = _SPREADSHEET_URL_RE.search(text)
    if match:
        return match.group(1)

    if "/" in text or " " in text or not _SPREADSHEET_ID_RE.fullmatch(text):
        raise ValueError(
            "Invalid Google Sheet ID or URL. Paste a valid spreadsheet ID or a "
            "'https://docs.google.com/spreadsheets/d/<ID>/...' URL."
        )
    return text


def _col_index_to_letter(col_idx: int) -> str:
    """Convert a 1-based column index to A1 column letters (1 -> A, 26 -> Z, 27 -> AA)."""
    if col_idx < 1:
        raise ValueError(f"Column index must be >= 1; got {col_idx}.")
    letters: list[str] = []
    n = int(col_idx)
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


_USER_LOOKUP_COLUMNS: tuple[str, ...] = (
    "user_id",
    "user_eng_name",
    "user_kh_name",
    "role",
    "unit",
    "club",
    "team",
    "user_supervisor_id",
    "supervisor_name",
)


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in ("nan", "none", "<na>") else text


def build_overview_master_export_dataframe(
    df_relationships: pd.DataFrame,
    *,
    df_all_cycle_relationships: pd.DataFrame | None = None,
    team_member_profiles: dict[str, dict[str, str]] | None = None,
    df_standardized_users: pd.DataFrame | None = None,
    target_headers: Sequence[str] = FINAL_MASTER_EXPORT_COLUMNS,
) -> pd.DataFrame:
    """Build the exact 14-column A:N Master export DataFrame from collected relationships."""
    headers = list(target_headers)
    if df_relationships is None or df_relationships.empty:
        return pd.DataFrame(columns=headers)

    users_by_id: dict[str, dict[str, str]] = {}

    def _merge_user_field(uid: str, key: str, val: object) -> None:
        clean_uid = _clean_text(uid)
        clean_val = _clean_text(val)
        if not clean_uid or not clean_val:
            return
        rec = users_by_id.setdefault(clean_uid, {c: "" for c in _USER_LOOKUP_COLUMNS})
        rec["user_id"] = clean_uid
        if not rec.get(key):
            rec[key] = clean_val

    # 1. Seed from standardized users (if provided)
    if isinstance(df_standardized_users, pd.DataFrame) and not df_standardized_users.empty:
        std_cols = {str(c).strip(): c for c in df_standardized_users.columns}
        uid_col = std_cols.get("user_id")
        if uid_col:
            for row in df_standardized_users.to_dict("records"):
                uid = _clean_text(row.get(uid_col, ""))
                if not uid:
                    continue
                for col in _USER_LOOKUP_COLUMNS:
                    if col == "user_id":
                        continue
                    src_col = std_cols.get(col)
                    if src_col:
                        _merge_user_field(uid, col, row.get(src_col, ""))

    # 2. Enrich / add from team_member profiles across teams
    for raw_uid, profile in (team_member_profiles or {}).items():
        if not isinstance(profile, dict):
            continue
        uid = _clean_text(raw_uid)
        if not uid:
            continue
        for key in ("role", "unit", "club", "team", "user_eng_name", "user_kh_name", "user_supervisor_id"):
            _merge_user_field(uid, key, profile.get(key, ""))

    # 3. Backfill missing names, club, team from collected relationship rows
    source_rel_df = (
        df_all_cycle_relationships
        if isinstance(df_all_cycle_relationships, pd.DataFrame) and not df_all_cycle_relationships.empty
        else df_relationships
    )
    sup_candidates: dict[str, set[str]] = {}
    sub_rev_candidates: dict[str, set[str]] = {}

    for row in source_rel_df.to_dict("records"):
        emp_id = _clean_text(row.get("employee_user_id", ""))
        eval_id = _clean_text(row.get("evaluator_user_id", ""))
        rel_raw = row.get("relationship_type", "")
        canon_rel, _, _ = normalize_relationship_type(rel_raw)

        if emp_id:
            _merge_user_field(emp_id, "user_eng_name", row.get("employee_name", ""))
            _merge_user_field(emp_id, "club", row.get("employee_club", ""))
            _merge_user_field(emp_id, "team", row.get("employee_team", ""))
        if eval_id:
            _merge_user_field(eval_id, "user_eng_name", row.get("evaluator_name", ""))
            _merge_user_field(eval_id, "club", row.get("evaluator_club", ""))
            _merge_user_field(eval_id, "team", row.get("evaluator_team", ""))

        if emp_id and eval_id and canon_rel == "Supervisor":
            sup_candidates.setdefault(emp_id, set()).add(eval_id)
        elif emp_id and eval_id and canon_rel == "Subordinate":
            sub_rev_candidates.setdefault(eval_id, set()).add(emp_id)

    # 4. Backfill missing user_supervisor_id from active-cycle Supervisor / reverse Subordinate rows
    for emp_id, sups in sup_candidates.items():
        if len(sups) == 1:
            _merge_user_field(emp_id, "user_supervisor_id", next(iter(sups)))
    for emp_id, sups in sub_rev_candidates.items():
        if len(sups) == 1:
            _merge_user_field(emp_id, "user_supervisor_id", next(iter(sups)))

    df_users = (
        pd.DataFrame(list(users_by_id.values()), columns=list(_USER_LOOKUP_COLUMNS))
        if users_by_id
        else pd.DataFrame(columns=list(_USER_LOOKUP_COLUMNS))
    )

    return build_master_export_dataframe(
        df_master_relationships=df_relationships,
        df_standardized_users=df_users,
        target_headers=headers,
        active_only=False,
        include_row_numbers=False,
    )


def collect_and_filter_team_relationships(
    gc: gspread.Client,
    registry: dict[str, dict[str, Any]],
    *,
    evaluation_year: str = DEFAULT_EVALUATION_YEAR,
    evaluation_round: int | str = DEFAULT_EVALUATION_ROUND,
    relationship_types: Sequence[str] = RELATIONSHIP_TYPES,
    active_only: bool = True,
    delay_seconds: float = 0.8,
    max_retries: int = 5,
    team_member_profiles: dict[str, dict[str, str]] | None = None,
    df_standardized_users: pd.DataFrame | None = None,
    fetch_profiles: bool = True,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Collect master_evaluations from teams, filter by cycle/status/type, revalidate, and format as 14-col Master A:N."""
    target_year = str(evaluation_year or "").strip()
    target_round = str(evaluation_round or "").strip()

    selected_rels: set[str] = set()
    for raw_rel in relationship_types:
        canon, _, _ = normalize_relationship_type(raw_rel)
        if canon is not None:
            selected_rels.add(canon)

    df_raw, collection_errors = collect_teams_with_progress(
        gc=gc,
        registry=registry,
        worksheet_name="master_evaluations",
        delay_seconds=delay_seconds,
        max_retries=max_retries,
        progress_callback=progress_callback,
    )

    teams_attempted = len(registry)
    failed_team_names = {
        str(err.get("team_name", "")).strip()
        for err in collection_errors
        if str(err.get("team_name", "")).strip()
    }
    teams_failed = len(failed_team_names)
    teams_succeeded = max(0, teams_attempted - teams_failed)

    issue_cols = [
        "Team",
        "Source Row",
        "Issue Type",
        "Year",
        "Round",
        "Employee ID",
        "Evaluator ID",
        "Relationship Type",
        "Description",
    ]
    rel_cols = list(EVALUATION_COLUMNS)
    export_cols = list(FINAL_MASTER_EXPORT_COLUMNS)

    if df_raw is None or df_raw.empty:
        return {
            "df_raw": pd.DataFrame(columns=rel_cols),
            "df_relationships": pd.DataFrame(columns=rel_cols),
            "df_export": pd.DataFrame(columns=export_cols),
            "df_issues": pd.DataFrame(columns=issue_cols),
            "collection_errors": collection_errors,
            "summary": {
                "teams_attempted": teams_attempted,
                "teams_succeeded": teams_succeeded,
                "teams_failed": teams_failed,
                "raw_rows": 0,
                "filtered_rows": 0,
                "clean_rows": 0,
                "issue_rows": 0,
                "relationship_counts": {rel: 0 for rel in RELATIONSHIP_TYPES},
            },
        }

    has_year_col = "year" in df_raw.columns
    has_eval_round_col = "evaluation_round" in df_raw.columns
    has_round_col = "round" in df_raw.columns
    has_status_col = "status" in df_raw.columns

    clean_rows: list[dict[str, str]] = []
    all_cycle_sup_rows: list[dict[str, str]] = []
    issue_rows: list[dict[str, str]] = []
    seen_5tuple: dict[tuple[str, str, str, str, str], tuple[str, str]] = {}
    filtered_count = 0
    rel_counts: dict[str, int] = {rel: 0 for rel in RELATIONSHIP_TYPES}

    for row in df_raw.to_dict("records"):
        team_name = str(row.get("_source_team", "")).strip()
        source_row = str(row.get("_source_row_number", "")).strip()

        row_year = str(row.get("year", "")).strip() if has_year_col else target_year
        if target_year and row_year and row_year != target_year:
            continue
        effective_year = row_year or target_year

        if has_eval_round_col:
            row_round = str(row.get("evaluation_round", "")).strip()
        elif has_round_col:
            row_round = str(row.get("round", "")).strip()
        else:
            row_round = target_round
        if target_round and row_round and row_round != target_round:
            continue
        effective_round = row_round or target_round

        raw_status = str(row.get("status", "")).strip() if has_status_col else ""
        if active_only and raw_status.upper() != "ACTIVE":
            continue

        canon_rel, _, orig_rel = normalize_relationship_type(row.get("relationship_type", ""))
        raw_emp = str(row.get("employee_user_id", "")).strip()
        raw_eval = str(row.get("evaluator_user_id", "")).strip()
        emp_id, emp_err = validate_employee_id(raw_emp)
        eval_id, eval_err = validate_employee_id(raw_eval)

        # Keep valid active-cycle Supervisor/Subordinate rows for supervisor lookup even when exporting Peer-only
        if (
            canon_rel in ("Supervisor", "Subordinate")
            and emp_err is None and emp_id is not None
            and eval_err is None and eval_id is not None
            and emp_id != eval_id
        ):
            sup_rec = {col: _clean_text(row.get(col, "")) for col in rel_cols}
            sup_rec["employee_user_id"] = emp_id
            sup_rec["evaluator_user_id"] = eval_id
            sup_rec["relationship_type"] = canon_rel
            all_cycle_sup_rows.append(sup_rec)

        if canon_rel is None or canon_rel not in selected_rels:
            continue

        filtered_count += 1

        if emp_err is not None or emp_id is None:
            issue_rows.append({
                "Team": team_name,
                "Source Row": source_row,
                "Issue Type": "INVALID_EMPLOYEE",
                "Year": effective_year,
                "Round": effective_round,
                "Employee ID": raw_emp,
                "Evaluator ID": raw_eval,
                "Relationship Type": canon_rel or orig_rel,
                "Description": f"Invalid or blank employee_user_id ({emp_err}).",
            })
            continue

        if eval_err is not None or eval_id is None:
            issue_rows.append({
                "Team": team_name,
                "Source Row": source_row,
                "Issue Type": "INVALID_EVALUATOR",
                "Year": effective_year,
                "Round": effective_round,
                "Employee ID": emp_id,
                "Evaluator ID": raw_eval,
                "Relationship Type": canon_rel,
                "Description": f"Invalid or blank evaluator_user_id ({eval_err}).",
            })
            continue

        if emp_id == eval_id:
            issue_rows.append({
                "Team": team_name,
                "Source Row": source_row,
                "Issue Type": "SELF_EVALUATION",
                "Year": effective_year,
                "Round": effective_round,
                "Employee ID": emp_id,
                "Evaluator ID": eval_id,
                "Relationship Type": canon_rel,
                "Description": "Self-evaluation is not permitted (excluded from export).",
            })
            continue

        dup_key = (effective_year, effective_round, emp_id, eval_id, canon_rel)
        first_seen = seen_5tuple.get(dup_key)
        if first_seen is not None:
            first_team, first_row = first_seen
            issue_rows.append({
                "Team": team_name,
                "Source Row": source_row,
                "Issue Type": "DUPLICATE_RELATIONSHIP",
                "Year": effective_year,
                "Round": effective_round,
                "Employee ID": emp_id,
                "Evaluator ID": eval_id,
                "Relationship Type": canon_rel,
                "Description": (
                    f"Duplicate ({effective_year} R{effective_round}: {emp_id}->{eval_id}, {canon_rel}); "
                    f"first seen in team '{first_team}' row {first_row}."
                ),
            })
            continue

        seen_5tuple[dup_key] = (team_name, source_row)
        clean_row: dict[str, str] = {}
        for col in rel_cols:
            if col == "employee_user_id":
                clean_row[col] = emp_id
            elif col == "evaluator_user_id":
                clean_row[col] = eval_id
            elif col == "relationship_type":
                clean_row[col] = canon_rel
            else:
                val = row.get(col, "")
                clean_row[col] = "" if val is None else str(val).strip()
        clean_rows.append(clean_row)
        rel_counts[canon_rel] = rel_counts.get(canon_rel, 0) + 1

    df_relationships = (
        pd.DataFrame(clean_rows, columns=rel_cols)
        if clean_rows
        else pd.DataFrame(columns=rel_cols)
    )
    df_all_cycle = (
        pd.DataFrame(clean_rows + all_cycle_sup_rows, columns=rel_cols)
        if (clean_rows or all_cycle_sup_rows)
        else pd.DataFrame(columns=rel_cols)
    )
    df_issues = (
        pd.DataFrame(issue_rows, columns=issue_cols)
        if issue_rows
        else pd.DataFrame(columns=issue_cols)
    )

    resolved_profiles = team_member_profiles
    if fetch_profiles and resolved_profiles is None and gc is not None and not df_relationships.empty:
        try:
            resolved_profiles, _ = fetch_team_member_profiles_across_teams(gc, registry=registry)
        except Exception:
            resolved_profiles = {}

    df_export = build_overview_master_export_dataframe(
        df_relationships=df_relationships,
        df_all_cycle_relationships=df_all_cycle,
        team_member_profiles=resolved_profiles,
        df_standardized_users=df_standardized_users,
        target_headers=export_cols,
    )

    return {
        "df_raw": df_raw,
        "df_relationships": df_relationships,
        "df_export": df_export,
        "df_issues": df_issues,
        "collection_errors": collection_errors,
        "summary": {
            "teams_attempted": teams_attempted,
            "teams_succeeded": teams_succeeded,
            "teams_failed": teams_failed,
            "raw_rows": len(df_raw),
            "filtered_rows": filtered_count,
            "clean_rows": len(df_export),
            "issue_rows": len(df_issues),
            "relationship_counts": rel_counts,
        },
    }


def write_relationships_to_google_sheet(
    gc: gspread.Client,
    df_export: pd.DataFrame,
    *,
    spreadsheet_id_or_url: str,
    worksheet_name: str,
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    batch_size: int = UPLOAD_BATCH_SIZE,
) -> dict[str, Any]:
    """Write validated relationships DataFrame to a non-Master Google Sheet worksheet."""
    spreadsheet_id = parse_spreadsheet_id(spreadsheet_id_or_url)
    assert_not_master_spreadsheet(spreadsheet_id, master_spreadsheet_id=master_spreadsheet_id)

    ws_name = str(worksheet_name or "").strip()
    if not ws_name:
        raise ValueError("Target worksheet (tab) name is required.")
    if df_export is None or df_export.empty:
        raise ValueError("No collected rows available to export.")

    col_count = len(df_export.columns)
    end_col = _col_index_to_letter(col_count)
    req_rows = max(len(df_export) + 1, 2)
    req_cols = max(col_count, 1)

    sh = gc.open_by_key(spreadsheet_id)
    try:
        ws = sh.worksheet(ws_name)
        if ws.row_count < req_rows or ws.col_count < req_cols:
            ws.resize(rows=max(ws.row_count, req_rows), cols=max(ws.col_count, req_cols))
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=ws_name, rows=req_rows, cols=req_cols)

    call_with_429_retry(ws.batch_clear, [f"A1:{end_col}{max(ws.row_count, 2)}"])
    time.sleep(0.3)
    call_with_429_retry(
        ws.update,
        values=[list(df_export.columns)],
        range_name=f"A1:{end_col}1",
        value_input_option="USER_ENTERED",
    )
    time.sleep(0.3)

    data_rows = df_export.fillna("").astype(str).values.tolist()
    total_rows = len(data_rows)
    for start_idx in range(0, total_rows, batch_size):
        end_idx = min(start_idx + batch_size, total_rows)
        chunk = data_rows[start_idx:end_idx]
        start_row = start_idx + 2
        end_row = start_row + len(chunk) - 1
        call_with_429_retry(
            ws.update,
            values=chunk,
            range_name=f"A{start_row}:{end_col}{end_row}",
            value_input_option="USER_ENTERED",
        )
        if end_idx < total_rows:
            time.sleep(0.5)

    return {
        "spreadsheet_id": spreadsheet_id,
        "spreadsheet_title": sh.title,
        "worksheet_name": ws.title,
        "rows_written": total_rows,
        "columns_written": col_count,
    }


def write_relationships_to_master_a_to_n(
    gc: gspread.Client,
    df_export: pd.DataFrame,
    *,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_name: str = "",
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    batch_size: int = UPLOAD_BATCH_SIZE,
) -> dict[str, Any]:
    """Guarded Master Sheet upload: updates ONLY A2:N after verifying exact A1:N1 headers (O:Z untouched)."""
    sid = parse_spreadsheet_id(spreadsheet_id)
    if df_export is None or df_export.empty:
        raise ValueError("No collected rows available to upload to Master Sheet.")
    if list(df_export.columns) != list(FINAL_MASTER_EXPORT_COLUMNS):
        raise ValueError(
            "Master upload requires exact 14-column FINAL_MASTER_EXPORT_COLUMNS schema "
            f"(got {len(df_export.columns)} column(s))."
        )

    sh = gc.open_by_key(sid)
    ws_title = str(worksheet_name or "").strip()
    if ws_title:
        ws = sh.worksheet(ws_title)
        resolved_gid = int(ws.id)
        resolved_title = str(ws.title)
    else:
        resolved_gid = int(worksheet_gid)
        ws = sh.get_worksheet_by_id(resolved_gid)
        if ws is None:
            raise ValueError(f"Worksheet GID {resolved_gid} not found in Master Spreadsheet '{sid}'.")
        resolved_title = str(ws.title)

    upload_master_export_a_to_n(
        gc=gc,
        df_export=df_export,
        spreadsheet_id=sid,
        worksheet_gid=resolved_gid,
        batch_size=batch_size,
    )
    return {
        "spreadsheet_id": sid,
        "spreadsheet_title": str(sh.title),
        "worksheet_name": resolved_title,
        "worksheet_gid": resolved_gid,
        "rows_written": len(df_export),
        "columns_written": 14,
        "mode": "master_a2_to_n",
    }


def find_missing_account_employees_in_export(
    df_export: pd.DataFrame | None,
    account_working_ids: set[str] | list[str] | tuple[str, ...],
    *,
    account_records_by_id: dict[str, dict[str, str]] | None = None,
    df_account_table: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Return working Account employees who do not appear as an evaluated employee in df_export."""
    working_norm = {
        (validate_employee_id(str(uid))[0] or str(uid).strip().upper())
        for uid in (account_working_ids or ())
        if str(uid).strip()
    }
    if not working_norm:
        return pd.DataFrame(columns=["Code"])

    exported_ids: set[str] = set()
    if isinstance(df_export, pd.DataFrame) and not df_export.empty:
        id_col = None
        for cand in ("ID", "employee_user_id"):
            if cand in df_export.columns:
                id_col = cand
                break
        if id_col is not None:
            for raw_val in df_export[id_col].fillna("").astype(str).tolist():
                norm_id, err = validate_employee_id(raw_val)
                if err is None and norm_id is not None:
                    exported_ids.add(norm_id)
                elif raw_val.strip():
                    exported_ids.add(raw_val.strip().upper())

    missing_set = working_norm - exported_ids
    if not missing_set:
        if isinstance(df_account_table, pd.DataFrame) and not df_account_table.empty:
            return pd.DataFrame(columns=list(df_account_table.columns))
        return pd.DataFrame(columns=["Code"])

    if isinstance(df_account_table, pd.DataFrame) and not df_account_table.empty:
        code_col = next(
            (c for c in df_account_table.columns if str(c).strip().lower() == "code"),
            None,
        )
        if code_col is not None:
            df_acc = df_account_table.copy()
            df_acc["_norm_code"] = df_acc[code_col].fillna("").astype(str).apply(
                lambda v: (validate_employee_id(v)[0] or v.strip().upper())
            )
            df_missing = (
                df_acc[df_acc["_norm_code"].isin(missing_set)]
                .drop_duplicates(subset=["_norm_code"])
                .sort_values("_norm_code")
                .drop(columns=["_norm_code"])
                .reset_index(drop=True)
            )
            return df_missing

    recs = account_records_by_id or {}
    rows: list[dict[str, str]] = []
    for uid in sorted(missing_set):
        rec = recs.get(uid) or {}
        row = {"Code": uid}
        for key, label in (
            ("name_eng", "Name (Eng)"),
            ("name_kh", "Name (Kh)"),
            ("role", "Position"),
            ("unit", "Unit"),
            ("club", "Club"),
            ("team", "Team"),
            ("supervisor_id", "Supervisor ID"),
        ):
            if key in rec or any(key in r for r in recs.values() if isinstance(r, dict)):
                row[label] = str(rec.get(key, "") or "").strip()
        rows.append(row)
    return pd.DataFrame(rows)
