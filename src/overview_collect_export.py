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
    FINAL_MASTER_SPREADSHEET_ID,
    UPLOAD_BATCH_SIZE,
)
from src.core.identifiers import normalize_relationship_type, validate_employee_id
from src.export_builder import assert_not_master_spreadsheet
from src.formalize_dashboard import collect_teams_with_progress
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
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Collect master_evaluations from teams, filter by cycle/status/type, and revalidate."""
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
    export_cols = list(EVALUATION_COLUMNS)

    if df_raw is None or df_raw.empty:
        return {
            "df_raw": pd.DataFrame(columns=export_cols),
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
        if canon_rel is None or canon_rel not in selected_rels:
            continue

        filtered_count += 1

        raw_emp = str(row.get("employee_user_id", "")).strip()
        raw_eval = str(row.get("evaluator_user_id", "")).strip()
        emp_id, emp_err = validate_employee_id(raw_emp)
        eval_id, eval_err = validate_employee_id(raw_eval)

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
        for col in export_cols:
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

    df_export = pd.DataFrame(clean_rows, columns=export_cols) if clean_rows else pd.DataFrame(columns=export_cols)
    df_issues = pd.DataFrame(issue_rows, columns=issue_cols) if issue_rows else pd.DataFrame(columns=issue_cols)

    return {
        "df_raw": df_raw,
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
