"""Target worksheet schema inspection, 14-column A:N export builder, and guarded upload."""

from pathlib import Path
import time

import gspread
import pandas as pd

from src.config import (
    EXPORTS_DIR,
    FINAL_MASTER_EXPORT_COLUMNS,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
    UPLOAD_BATCH_SIZE,
)
from src.sheets_client import call_with_429_retry


def inspect_target_worksheet_schema(
    gc: gspread.Client,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
) -> dict:
    """Read-only inspection of the target master worksheet headers and dimensions."""
    sh = gc.open_by_key(spreadsheet_id)
    ws = sh.get_worksheet_by_id(worksheet_gid)
    if ws is None:
        raise ValueError(
            f"Worksheet GID {worksheet_gid} not found in spreadsheet '{spreadsheet_id}'."
        )

    sample = ws.get("A1:Z5", value_render_option="FORMATTED_VALUE")
    header_row = sample[0] if sample else []

    return {
        "spreadsheet_title": sh.title,
        "worksheet_title": ws.title,
        "worksheet_gid": ws.id,
        "row_count": ws.row_count,
        "col_count": ws.col_count,
        "headers_a_to_n": header_row[:14],
        "extra_headers_o_plus": header_row[14:],
        "populated_preview_rows": max(len(sample) - 1, 0),
    }


def _clean_str(val: object) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    text = str(val).strip()
    return "" if text.lower() in ("nan", "none", "<na>") else text


def build_master_export_dataframe(
    df_master_relationships: pd.DataFrame,
    df_standardized_users: pd.DataFrame,
    target_headers: list[str] = FINAL_MASTER_EXPORT_COLUMNS,
    active_only: bool = True,
    include_row_numbers: bool = False,
) -> pd.DataFrame:
    """Build the exact 14-column A:N DataFrame matching 'list Name 360-Degree'."""
    if len(target_headers) != 14:
        raise ValueError(
            f"target_headers must contain exactly 14 columns (A:N); got {len(target_headers)}."
        )

    df_std = df_standardized_users.copy()
    df_std.columns = df_std.columns.str.strip()
    df_std["user_id"] = df_std["user_id"].map(_clean_str)
    user_lookup = df_std.drop_duplicates(subset=["user_id"]).set_index("user_id").to_dict("index")

    df_rel = df_master_relationships.copy()
    if active_only and "status" in df_rel.columns:
        df_rel = df_rel[
            df_rel["status"].map(_clean_str).str.upper() != "INACTIVE"
        ].reset_index(drop=True)

    # Derive unique reconciled supervisor mappings so newly added/updated Supervisor
    # (or reverse Subordinate) relationships backfill blank user_supervisor_id values.
    sup_candidates: dict[str, set[str]] = {}
    sub_rev_candidates: dict[str, set[str]] = {}
    if "relationship_type" in df_rel.columns:
        for row in df_rel.to_dict("records"):
            rel_type = _clean_str(row.get("relationship_type"))
            emp_id = _clean_str(row.get("employee_user_id"))
            eval_id = _clean_str(row.get("evaluator_user_id"))
            if not emp_id or not eval_id:
                continue
            if rel_type == "Supervisor":
                sup_candidates.setdefault(emp_id, set()).add(eval_id)
            elif rel_type == "Subordinate":
                sub_rev_candidates.setdefault(eval_id, set()).add(emp_id)

    rel_supervisor_lookup = {
        emp_id: next(iter(sups))
        for emp_id, sups in sup_candidates.items()
        if len(sups) == 1
    }
    sub_rev_supervisor_lookup = {
        emp_id: next(iter(sups))
        for emp_id, sups in sub_rev_candidates.items()
        if len(sups) == 1
    }

    export_rows: list[list[str]] = []
    for idx, row in enumerate(df_rel.to_dict("records"), start=1):
        emp_id = _clean_str(row.get("employee_user_id"))
        eval_id = _clean_str(row.get("evaluator_user_id"))

        emp_info = user_lookup.get(emp_id, {})
        eval_info = user_lookup.get(eval_id, {})

        sup_id = (
            rel_supervisor_lookup.get(emp_id, "")
            or _clean_str(emp_info.get("user_supervisor_id"))
            or sub_rev_supervisor_lookup.get(emp_id, "")
        )
        sup_info = user_lookup.get(sup_id, {})

        emp_name = (
            _clean_str(emp_info.get("user_eng_name"))
            or _clean_str(row.get("employee_name"))
            or _clean_str(emp_info.get("user_kh_name"))
        )
        sup_name = (
            _clean_str(sup_info.get("user_eng_name"))
            or _clean_str(sup_info.get("user_kh_name"))
            or _clean_str(emp_info.get("supervisor_name"))
        )
        eval_name = (
            _clean_str(eval_info.get("user_eng_name"))
            or _clean_str(row.get("evaluator_name"))
            or _clean_str(eval_info.get("user_kh_name"))
        )

        export_rows.append([
            str(idx) if include_row_numbers else "",
            emp_id,
            emp_name,
            _clean_str(emp_info.get("role")),
            _clean_str(emp_info.get("unit")),
            _clean_str(emp_info.get("club")) or _clean_str(row.get("employee_club")),
            _clean_str(emp_info.get("team")) or _clean_str(row.get("employee_team")),
            sup_id,
            sup_name,
            "",
            eval_id,
            eval_name,
            _clean_str(eval_info.get("club")) or _clean_str(row.get("evaluator_club")),
            _clean_str(eval_info.get("team")) or _clean_str(row.get("evaluator_team")),
        ])

    df_out = pd.DataFrame(export_rows, columns=list(target_headers))
    if df_out.shape[1] != 14:
        raise AssertionError(f"Expected 14 columns in export DataFrame, got {df_out.shape[1]}")
    return df_out


def save_local_export_backup(
    df_export: pd.DataFrame,
    export_dir: Path = EXPORTS_DIR,
    filename: str = "final_master_a_to_n.csv",
) -> Path:
    """Save a local UTF-8 CSV backup of the 14-column A:N export DataFrame."""
    export_dir.mkdir(parents=True, exist_ok=True)
    out_path = export_dir / filename
    df_export.to_csv(out_path, index=False, encoding="utf-8-sig")
    return out_path


def upload_master_export_a_to_n(
    gc: gspread.Client,
    df_export: pd.DataFrame,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    batch_size: int = UPLOAD_BATCH_SIZE,
) -> None:
    """Update ONLY columns A:N (preserving O:Z formulas) on the target worksheet."""
    if df_export.shape[1] != 14:
        raise ValueError(f"df_export must have exactly 14 columns (A:N); got {df_export.shape[1]}")

    sh = gc.open_by_key(spreadsheet_id)
    ws = sh.get_worksheet_by_id(worksheet_gid)
    if ws is None:
        raise ValueError(f"Worksheet GID {worksheet_gid} not found in '{spreadsheet_id}'.")

    existing_headers = ws.get("A1:N1", value_render_option="FORMATTED_VALUE")
    sheet_headers = existing_headers[0] if existing_headers else []
    if sheet_headers != list(df_export.columns):
        raise ValueError(
            "Target worksheet A1:N1 headers do not match df_export columns. "
            f"Sheet={sheet_headers} | Export={list(df_export.columns)}"
        )

    required_rows = max(len(df_export) + 1, 2)
    if ws.row_count < required_rows:
        ws.add_rows(required_rows - ws.row_count)

    # Clear ONLY body cells in A2:N so headers and formula columns O:Z stay intact
    clear_end_row = max(ws.row_count, 2)
    call_with_429_retry(ws.batch_clear, [f"A2:N{clear_end_row}"])
    time.sleep(1.0)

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
            range_name=f"A{start_row}:N{end_row}",
            value_input_option="USER_ENTERED",
        )
        time.sleep(1.2)


def assert_not_master_spreadsheet(
    spreadsheet_id: str,
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
) -> None:
    """Strictly block export writes targeting the protected Master Spreadsheet."""
    target = str(spreadsheet_id or "").strip()
    master = str(master_spreadsheet_id or "").strip()
    if not target:
        raise ValueError("Target export spreadsheet ID is required.")
    if master and target == master:
        raise PermissionError(
            "Blocked: Export destination cannot be the protected Master Spreadsheet (FINAL_MASTER_SPREADSHEET_ID)."
        )


def validate_export_column_config(
    column_headers: list[str],
    required_count: int = 14,
) -> list[str]:
    """Validate editable export column names while preserving 14-column A:N structure."""
    if not isinstance(column_headers, (list, tuple)) or len(column_headers) != required_count:
        raise ValueError(
            f"Export column configuration must contain exactly {required_count} columns (A:N)."
        )
    cleaned = [str(c or "").strip() for c in column_headers]
    if any(not c for c in cleaned):
        raise ValueError("All 14 export column names must be non-empty.")
    return cleaned


def write_configurable_export_sheet(
    gc: gspread.Client,
    df_export: pd.DataFrame,
    spreadsheet_id: str,
    worksheet_name: str,
    grid_rows: int = 1000,
    grid_cols: int = 26,
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    batch_size: int = UPLOAD_BATCH_SIZE,
) -> dict:
    """Write validated 14-column export data to a non-Master destination worksheet."""
    assert_not_master_spreadsheet(spreadsheet_id, master_spreadsheet_id=master_spreadsheet_id)
    if df_export.shape[1] != 14:
        raise ValueError(f"df_export must have exactly 14 columns (A:N); got {df_export.shape[1]}.")
    ws_name = str(worksheet_name or "").strip()
    if not ws_name:
        raise ValueError("Target worksheet name is required.")

    sh = gc.open_by_key(spreadsheet_id)
    req_rows = max(int(grid_rows), len(df_export) + 1, 2)
    req_cols = max(int(grid_cols), 14)

    try:
        ws = sh.worksheet(ws_name)
        if ws.row_count < req_rows or ws.col_count < req_cols:
            ws.resize(rows=max(ws.row_count, req_rows), cols=max(ws.col_count, req_cols))
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=ws_name, rows=req_rows, cols=req_cols)

    call_with_429_retry(ws.batch_clear, [f"A1:N{max(ws.row_count, 2)}"])
    time.sleep(0.5)
    call_with_429_retry(
        ws.update,
        values=[list(df_export.columns)],
        range_name="A1:N1",
        value_input_option="USER_ENTERED",
    )
    time.sleep(0.5)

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
            range_name=f"A{start_row}:N{end_row}",
            value_input_option="USER_ENTERED",
        )
        time.sleep(1.0)

    return {
        "spreadsheet_id": spreadsheet_id,
        "spreadsheet_title": sh.title,
        "worksheet_name": ws.title,
        "rows_written": total_rows,
    }
