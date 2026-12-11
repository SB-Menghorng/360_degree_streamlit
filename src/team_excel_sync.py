"""Reusable Excel-to-Team-Google-Sheet sync utilities for KFP 360-degree maintenance.

Designed to work cleanly across any team workbook and any KFP team Excel export:
- Pure-Python `.xlsx` reading (no `openpyxl` dependency).
- Automatic Excel header row and column layout detection with explicit override support.
- Authoritative working-status filtering via `src.account_data.load_account_employees`.
- Load-weighted fair random supervisor redistribution for multi-supervisor employees.
- Guarded, idempotent, grid-safe Google Sheets updates with formula preservation/repair.
"""

from __future__ import annotations

import io
from pathlib import Path
import random
import re
from typing import Any, BinaryIO, Callable
import xml.etree.ElementTree as ET
import zipfile

import pandas as pd

from src.account_data import (
    load_account_employees,
    load_account_employees_from_sheet,
    validate_employee_id,
)
from src.config import (
    ACCOUNT_DATA_DIR,
    ACCOUNT_SPREADSHEET_ID,
    ACCOUNT_WORKSHEET_NAME,
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    TEAM_SPREADSHEET_PREFIX,
)
from src.core.auth import assert_admin_role
from src.monitoring_dashboard import (
    SnapshotPersistenceError,
    TeamRescanError,
    get_dashboard_setting,
    rescan_single_team_into_snapshot,
)
from src.registry import load_spreadsheet_registry
from src.sheets_client import (
    _assert_not_protected_system_spreadsheet,
    _is_protected_cell_error,
    call_with_429_retry,
    delete_duplicate_team_member_rows,
    delete_not_working_rows,
    discover_team_spreadsheets,
    find_duplicate_team_member_rows,
    find_not_working_rows,
)

DEFAULT_EXCEL_LAYOUT: dict[str, int] = {
    "header_row_idx": 2,
    "data_start_row": 3,
    "emp_id_col": 1,
    "sup_id_col": 3,
    "sup_name_col": 4,
    "sub_id_col": 5,
    "peer_id_col": 7,
}

_NULL_TOKENS = {"#N/A", "N/A", "NONE", "NULL", "-"}


def col_num_to_letter(col_num: int) -> str:
    """Convert 1-based column number to Excel/Sheets A1 column letters."""
    s = ""
    while col_num > 0:
        col_num, rem = divmod(col_num - 1, 26)
        s = chr(65 + rem) + s
    return s


def _col_letters_to_idx(col_ref: str) -> int:
    idx = 0
    for ch in col_ref:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
    return idx - 1


def clean_excel_id(val: Any) -> str:
    """Clean and normalize an employee/evaluator ID from an Excel cell."""
    s = str(val or "").replace("\u200b", "").strip()
    if not s or s.upper() in _NULL_TOKENS:
        return ""
    norm_id, issue_code = validate_employee_id(s)
    return norm_id if (issue_code is None and norm_id) else s


def _clean_text(val: Any) -> str:
    s = str(val or "").replace("\u200b", "").strip()
    if not s or s.upper() in _NULL_TOKENS:
        return ""
    return s


def list_available_team_excels(search_dir: Path = ACCOUNT_DATA_DIR) -> list[Path]:
    """List candidate team Excel files under `search_dir` (newest first, excluding Account EmployeeList)."""
    if not search_dir.exists():
        return []
    files = [
        p
        for p in search_dir.glob("*.xlsx")
        if p.is_file()
        and not p.name.startswith("~$")
        and not p.name.lower().startswith("employeelist-")
    ]
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return files


def resolve_excel_path(
    *,
    excel_file_path: str | Path = "",
    excel_glob: str = "*.xlsx",
    search_dir: Path = ACCOUNT_DATA_DIR,
) -> Path:
    """Resolve an explicit Excel path or newest matching workbook under `search_dir`."""
    raw_path = str(excel_file_path or "").strip()
    if raw_path:
        p = Path(raw_path)
        if p.is_file():
            return p.resolve()
        rel = (search_dir / raw_path)
        if rel.is_file():
            return rel.resolve()
        raise FileNotFoundError(f"Excel file not found: {raw_path}")

    matches = [
        p
        for p in search_dir.glob(excel_glob)
        if p.is_file()
        and not p.name.startswith("~$")
        and not p.name.lower().startswith("employeelist-")
    ]
    matches.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    if not matches:
        raise FileNotFoundError(
            f"No team Excel file matching '{excel_glob}' found under {search_dir}."
        )
    return matches[0].resolve()


def _open_xlsx_zip(xlsx_source: Path | str | bytes | BinaryIO) -> zipfile.ZipFile:
    """Open an `.xlsx` zip from a file path, raw bytes, or binary stream."""
    if isinstance(xlsx_source, (bytes, bytearray)):
        return zipfile.ZipFile(io.BytesIO(xlsx_source), "r")
    if isinstance(xlsx_source, (Path, str)):
        return zipfile.ZipFile(xlsx_source, "r")
    xlsx_source.seek(0)
    return zipfile.ZipFile(xlsx_source, "r")


def list_xlsx_sheet_names(xlsx_source: Path | str | bytes | BinaryIO) -> list[str]:
    """Return worksheet tab names from an `.xlsx` workbook without requiring `openpyxl`."""
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with _open_xlsx_zip(xlsx_source) as zf:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        return [
            str(sh_el.attrib.get("name", ""))
            for sh_el in wb_root.findall(f".//{{{ns_main}}}sheet")
        ]


def read_xlsx_sheet_rows(
    xlsx_source: Path | str | bytes | BinaryIO,
    sheet_name: str,
    *,
    source_label: str = "",
) -> list[list[str]]:
    """Read all rows from `sheet_name` (case-insensitive, trim-tolerant) via built-in zipfile XML."""
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    label = source_label or (xlsx_source.name if isinstance(xlsx_source, Path) else str(xlsx_source if isinstance(xlsx_source, str) else "uploaded.xlsx"))
    with _open_xlsx_zip(xlsx_source) as zf:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{{{ns_main}}}si"):
                shared_strings.append("".join(t.text or "" for t in si.iter(f"{{{ns_main}}}t")))

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rid_to_target = {r.attrib["Id"]: r.attrib["Target"] for r in rels_root}

        target_file = None
        want = str(sheet_name or "").strip().lower()
        available_names: list[str] = []
        for sh_el in wb_root.findall(f".//{{{ns_main}}}sheet"):
            raw_name = str(sh_el.attrib.get("name", ""))
            available_names.append(raw_name)
            if raw_name.strip().lower() == want:
                rid = sh_el.attrib.get(f"{{{ns_rel}}}id", "")
                target = rid_to_target.get(rid, "").lstrip("/")
                target_file = target if target.startswith("xl/") else f"xl/{target}"
                break
        if not target_file:
            raise ValueError(
                f"Sheet '{sheet_name}' not found in {label}. "
                f"Available sheets: {available_names}"
            )

        ws_root = ET.fromstring(zf.read(target_file))
        rows_out: list[list[str]] = []
        for row_el in ws_root.findall(f".//{{{ns_main}}}sheetData/{{{ns_main}}}row"):
            row_vals: dict[int, str] = {}
            max_c = -1
            for c_el in row_el.findall(f"{{{ns_main}}}c"):
                ref = c_el.attrib.get("r", "")
                col_idx = _col_letters_to_idx(re.sub(r"\d+", "", ref)) if ref else (max_c + 1)
                max_c = max(max_c, col_idx)
                c_type = c_el.attrib.get("t", "")
                v_el = c_el.find(f"{{{ns_main}}}v")
                if c_type == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.iter(f"{{{ns_main}}}t"))
                elif v_el is None or v_el.text is None:
                    val = ""
                elif c_type == "s":
                    val = shared_strings[int(v_el.text)]
                else:
                    val = v_el.text
                row_vals[col_idx] = str(val).strip()
            if max_c >= 0:
                rows_out.append([row_vals.get(i, "") for i in range(max_c + 1)])
        return rows_out


def detect_excel_layout(
    raw_rows: list[list[str]],
    *,
    max_scan_rows: int = 12,
    column_overrides: dict[str, int] | None = None,
) -> dict[str, int]:
    """Auto-detect header row and key column indices for KFP team Excel exports."""
    best_score = 0
    best_layout: dict[str, int] | None = None

    for row_idx, row in enumerate(raw_rows[:max_scan_rows]):
        norm_cells = [" ".join(str(c or "").lower().split()) for c in row]
        detected: dict[str, int] = {}
        score = 0

        for idx, text in enumerate(norm_cells):
            if not text:
                continue
            is_id_hdr = bool(re.search(r"\bid\b", text)) or "អត្តលេខ" in text
            if "direct supervisor" in text or "supervisor" in text or "ប្រធាន" in text:
                if is_id_hdr and "sup_id_col" not in detected:
                    detected["sup_id_col"] = idx
                    score += 1
                elif not is_id_hdr and "sup_name_col" not in detected:
                    detected["sup_name_col"] = idx
                    if "sup_id_col" not in detected and idx > 0:
                        detected["sup_id_col"] = idx - 1
                    score += 2
            elif "team member" in text or "subordinate" in text or "ក្រុមបង្គាប់" in text:
                if is_id_hdr and "sub_id_col" not in detected:
                    detected["sub_id_col"] = idx
                    score += 2
                elif not is_id_hdr and "sub_id_col" not in detected and idx > 0:
                    detected["sub_id_col"] = idx - 1
                    score += 2
            elif "colleague" in text or "peer" in text or "មិត្តរួម" in text:
                if is_id_hdr and "peer_id_col" not in detected:
                    detected["peer_id_col"] = idx
                    score += 2
                elif not is_id_hdr and "peer_id_col" not in detected and idx > 0:
                    detected["peer_id_col"] = idx - 1
                    score += 2
            elif (
                ("name" in text or "ឈ្មោះ" in text)
                and not is_id_hdr
                and "emp_id_col" not in detected
            ):
                if idx > 0:
                    detected["emp_id_col"] = idx - 1
                score += 1
            elif ("emp id" in text or "employee id" in text) and "emp_id_col" not in detected:
                detected["emp_id_col"] = idx
                score += 1

        if score > best_score:
            best_score = score
            merged = dict(DEFAULT_EXCEL_LAYOUT)
            merged.update(detected)
            merged["header_row_idx"] = row_idx
            merged["data_start_row"] = row_idx + 1
            best_layout = merged

    layout = dict(best_layout if best_layout is not None and best_score >= 3 else DEFAULT_EXCEL_LAYOUT)
    if column_overrides:
        layout.update({k: int(v) for k, v in column_overrides.items()})
    return layout


def parse_team_excel_relationships(
    raw_rows: list[list[str]],
    working_ids: set[str],
    *,
    layout: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Parse working members, relationships, supervisor candidates, and supervisor names from Excel rows."""
    resolved_layout = layout or detect_excel_layout(raw_rows)
    start_row = resolved_layout["data_start_row"]
    emp_col = resolved_layout["emp_id_col"]
    sup_col = resolved_layout["sup_id_col"]
    sup_name_col = resolved_layout["sup_name_col"]
    sub_col = resolved_layout["sub_id_col"]
    peer_col = resolved_layout["peer_id_col"]
    min_width = max(emp_col, sup_col, sup_name_col, sub_col, peer_col) + 1

    current_emp_id = ""
    excel_member_ids: list[str] = []
    seen_members: set[str] = set()
    not_working_members: list[str] = []
    seen_nw_members: set[str] = set()
    excel_rels: list[dict[str, str]] = []
    seen_rels: set[tuple[str, str, str]] = set()
    excel_sup_name_by_id: dict[str, str] = {}
    excel_sup_candidates_by_emp: dict[str, list[str]] = {}
    col_f_subordinates_by_emp: dict[str, set[str]] = {}
    not_working_rels_count = 0

    for row in raw_rows[start_row:]:
        padded = row + [""] * max(0, min_width - len(row))
        emp_id = clean_excel_id(padded[emp_col])
        if emp_id:
            current_emp_id = emp_id
            if emp_id in working_ids:
                if emp_id not in seen_members:
                    seen_members.add(emp_id)
                    excel_member_ids.append(emp_id)
            else:
                if emp_id not in seen_nw_members:
                    seen_nw_members.add(emp_id)
                    not_working_members.append(emp_id)

        if not current_emp_id or current_emp_id not in working_ids:
            continue

        for col_idx, rel_type in [
            (sup_col, "Supervisor"),
            (sub_col, "Subordinate"),
            (peer_col, "Peer"),
        ]:
            eval_id = clean_excel_id(padded[col_idx])
            if not eval_id or eval_id == current_emp_id:
                continue
            if eval_id not in working_ids:
                not_working_rels_count += 1
                continue

            if rel_type == "Supervisor":
                cands = excel_sup_candidates_by_emp.setdefault(current_emp_id, [])
                if eval_id not in cands:
                    cands.append(eval_id)
                if eval_id not in excel_sup_name_by_id:
                    sup_name = _clean_text(padded[sup_name_col])
                    if sup_name:
                        excel_sup_name_by_id[eval_id] = sup_name
            elif rel_type == "Subordinate":
                col_f_subordinates_by_emp.setdefault(current_emp_id, set()).add(eval_id)

            key = (current_emp_id, eval_id, rel_type)
            if key not in seen_rels:
                seen_rels.add(key)
                excel_rels.append({
                    "employee_user_id": current_emp_id,
                    "evaluator_user_id": eval_id,
                    "relationship_type": rel_type,
                })

    return {
        "layout": resolved_layout,
        "excel_member_ids": excel_member_ids,
        "not_working_members": not_working_members,
        "not_working_rels_count": not_working_rels_count,
        "excel_rels": excel_rels,
        "excel_sup_candidates_by_emp": excel_sup_candidates_by_emp,
        "excel_sup_name_by_id": excel_sup_name_by_id,
        "col_f_subordinates_by_emp": col_f_subordinates_by_emp,
    }


def distribute_supervisors_fairly(
    sup_candidates_by_emp: dict[str, list[str]],
    existing_tm_sup_by_uid: dict[str, str] | None = None,
    *,
    supervisor_override_by_emp: dict[str, str] | None = None,
    rebalance_existing_multi_sup: bool = True,
    balance_weight_power: float = 2.0,
    random_seed: int | None = None,
) -> dict[str, Any]:
    """Assign exactly one eligible supervisor per employee using load-weighted fair randomization.

    Pass 1 locks single-supervisor employees, explicit overrides, and (when
    `rebalance_existing_multi_sup=False`) existing valid Google Sheet assignments.
    Pass 2 shuffles remaining multi-supervisor employees and samples among their
    eligible supervisors weighted inversely by `(current_load + 1) ** balance_weight_power`.
    """
    existing = existing_tm_sup_by_uid or {}
    overrides = supervisor_override_by_emp or {}
    rng = random.Random(random_seed)

    excel_sup_by_emp: dict[str, str] = {}
    fixed_load: dict[str, int] = {}
    sup_load: dict[str, int] = {}
    multi_uids: list[str] = []

    for uid, cands in sup_candidates_by_emp.items():
        if not cands:
            continue
        override = str(overrides.get(uid, "")).strip()
        if override and override in cands:
            chosen = override
        elif len(cands) == 1:
            chosen = cands[0]
        elif (not rebalance_existing_multi_sup) and (existing.get(uid) in cands):
            chosen = existing[uid]
        else:
            multi_uids.append(uid)
            continue
        excel_sup_by_emp[uid] = chosen
        fixed_load[chosen] = fixed_load.get(chosen, 0) + 1
        sup_load[chosen] = sup_load.get(chosen, 0) + 1

    rng.shuffle(multi_uids)
    assigned_multi_load: dict[str, int] = {}
    for uid in multi_uids:
        cands = sup_candidates_by_emp[uid]
        min_load = min(sup_load.get(s, 0) for s in cands)
        weights = [1.0 / ((sup_load.get(s, 0) - min_load + 1) ** balance_weight_power) for s in cands]
        chosen = rng.choices(cands, weights=weights, k=1)[0]
        excel_sup_by_emp[uid] = chosen
        sup_load[chosen] = sup_load.get(chosen, 0) + 1
        assigned_multi_load[chosen] = assigned_multi_load.get(chosen, 0) + 1

    multi_sup_rows = [
        {
            "employee_user_id": uid,
            "candidates": list(cands),
            "selected_supervisor": excel_sup_by_emp[uid],
            "skipped_supervisors": [c for c in cands if c != excel_sup_by_emp[uid]],
        }
        for uid, cands in sup_candidates_by_emp.items()
        if len(cands) > 1
    ]

    return {
        "excel_sup_by_emp": excel_sup_by_emp,
        "fixed_load": fixed_load,
        "assigned_multi_load": assigned_multi_load,
        "sup_load": sup_load,
        "multi_sup_rows": multi_sup_rows,
    }


def resolve_target_team_spreadsheet_id(
    gc: Any,
    *,
    target_team_name: str = "",
    target_spreadsheet_id: str = "",
    teams_cache: dict[str, dict] | None = None,
    registry: dict[str, dict] | None = None,
) -> str:
    """Resolve a team's Google Spreadsheet ID from override, cache, registry, or Drive."""
    clean_sid = str(target_spreadsheet_id or "").strip()
    if clean_sid:
        return clean_sid

    want = str(target_team_name or "").strip().lower()
    if not want:
        raise ValueError("Specify target_team_name or target_spreadsheet_id.")

    if teams_cache:
        for k, info in teams_cache.items():
            if str(k).strip().lower() == want:
                sid = str(info.get("spreadsheet_id", "")).strip()
                if sid:
                    return sid

    reg = registry if registry is not None else load_spreadsheet_registry()
    if isinstance(reg, dict):
        for k, info in reg.items():
            if str(k).strip().lower() == want and isinstance(info, dict):
                sid = str(info.get("spreadsheet_id", "")).strip()
                if sid:
                    return sid

    discovered = discover_team_spreadsheets(gc, name_prefix=TEAM_SPREADSHEET_PREFIX)
    for item in discovered:
        if str(item.get("team_name", "")).strip().lower() == want:
            sid = str(item.get("spreadsheet_id", "")).strip()
            if sid:
                return sid

    raise KeyError(
        f"Team '{target_team_name}' not found in teams_data, registry, or Drive."
    )


def read_worksheet_df(sh: Any, tab_name: str) -> pd.DataFrame:
    """Read a worksheet tab into a string DataFrame using 429 retry."""
    ws = call_with_429_retry(sh.worksheet, tab_name, context=f"open tab {tab_name}")
    vals = call_with_429_retry(ws.get_all_values, context=f"read tab {tab_name}")
    if not vals:
        return pd.DataFrame()
    return pd.DataFrame(vals[1:] if len(vals) > 1 else [], columns=vals[0])


def load_authoritative_account_info(
    gc: Any,
    *,
    search_dir: Path = ACCOUNT_DATA_DIR,
    account_spreadsheet_id: str = "",
    account_worksheet_name: str = "",
) -> dict[str, Any]:
    """Load working employee IDs from Google Sheet Account data when configured, else local Excel."""
    sheet_id = str(
        account_spreadsheet_id
        or get_dashboard_setting("ACCOUNT_SPREADSHEET_ID", ACCOUNT_SPREADSHEET_ID)
        or ""
    ).strip()
    ws_name = str(
        account_worksheet_name
        or get_dashboard_setting("ACCOUNT_WORKSHEET_NAME", ACCOUNT_WORKSHEET_NAME)
        or ""
    ).strip()
    if sheet_id:
        return load_account_employees_from_sheet(
            gc,
            sheet_id,
            target_worksheet=ws_name or None,
        )
    return load_account_employees(account_dir=search_dir)


def preview_team_excel_sync(
    gc: Any,
    *,
    excel_sheet_name: str,
    target_team_name: str = "",
    target_spreadsheet_id: str = "",
    excel_file_path: str | Path = "",
    excel_bytes: bytes | None = None,
    excel_filename: str = "",
    excel_glob: str = "*.xlsx",
    search_dir: Path = ACCOUNT_DATA_DIR,
    account_info: dict | None = None,
    account_spreadsheet_id: str = "",
    account_worksheet_name: str = "",
    teams_cache: dict[str, dict] | None = None,
    registry: dict[str, dict] | None = None,
    evaluation_year: str = DEFAULT_EVALUATION_YEAR,
    evaluation_round: str | int = DEFAULT_EVALUATION_ROUND,
    supervisor_override_by_emp: dict[str, str] | None = None,
    rebalance_existing_multi_sup: bool = True,
    balance_weight_power: float = 2.0,
    random_seed: int | None = None,
    column_overrides: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Read an Excel team tab (from path or uploaded bytes) + live Google Sheet, balance supervisors, and build a full sync preview."""
    acc = account_info or load_authoritative_account_info(
        gc,
        search_dir=search_dir,
        account_spreadsheet_id=account_spreadsheet_id,
        account_worksheet_name=account_worksheet_name,
    )
    working_ids: set[str] = set(acc["working_ids"])

    if excel_bytes is not None:
        excel_path: Path | None = Path(excel_filename or "uploaded_team.xlsx")
        available_sheets = list_xlsx_sheet_names(excel_bytes)
        raw_rows = read_xlsx_sheet_rows(
            excel_bytes,
            excel_sheet_name,
            source_label=excel_filename or "uploaded_team.xlsx",
        )
    else:
        excel_path = resolve_excel_path(
            excel_file_path=excel_file_path,
            excel_glob=excel_glob,
            search_dir=search_dir,
        )
        available_sheets = list_xlsx_sheet_names(excel_path)
        raw_rows = read_xlsx_sheet_rows(excel_path, excel_sheet_name)
    layout = detect_excel_layout(raw_rows, column_overrides=column_overrides)
    parsed = parse_team_excel_relationships(raw_rows, working_ids, layout=layout)

    effective_team = str(target_team_name or excel_sheet_name).strip()
    target_sid = resolve_target_team_spreadsheet_id(
        gc,
        target_team_name=effective_team,
        target_spreadsheet_id=target_spreadsheet_id,
        teams_cache=teams_cache,
        registry=registry,
    )

    sh_live = call_with_429_retry(gc.open_by_key, target_sid, context=f"re-read {effective_team}")
    df_tm_cur = read_worksheet_df(sh_live, "team_member")
    df_me_cur = read_worksheet_df(sh_live, "master_evaluations")

    existing_user_ids: set[str] = set()
    try:
        df_user_cur = read_worksheet_df(sh_live, "user")
        if not df_user_cur.empty and "user_id" in df_user_cur.columns:
            existing_user_ids = {
                str(v).strip() for v in df_user_cur["user_id"].tolist() if str(v).strip()
            }
    except Exception:
        df_user_cur = pd.DataFrame()

    existing_tm_sup_by_uid: dict[str, str] = {}
    if not df_tm_cur.empty and {"user_id", "user_supervisor_id"}.issubset(df_tm_cur.columns):
        for _, row in df_tm_cur.iterrows():
            uid = str(row["user_id"]).strip()
            sup = str(row["user_supervisor_id"]).strip()
            if uid and sup and uid not in existing_tm_sup_by_uid:
                existing_tm_sup_by_uid[uid] = sup

    dist = distribute_supervisors_fairly(
        parsed["excel_sup_candidates_by_emp"],
        existing_tm_sup_by_uid,
        supervisor_override_by_emp=supervisor_override_by_emp,
        rebalance_existing_multi_sup=rebalance_existing_multi_sup,
        balance_weight_power=balance_weight_power,
        random_seed=random_seed,
    )
    excel_sup_by_emp: dict[str, str] = dist["excel_sup_by_emp"]

    excel_rels = [
        r
        for r in parsed["excel_rels"]
        if r["relationship_type"] != "Supervisor"
        or excel_sup_by_emp.get(r["employee_user_id"]) == r["evaluator_user_id"]
    ]
    df_excel_rels = pd.DataFrame(excel_rels)

    tm_uid_series = df_tm_cur.get("user_id", pd.Series(dtype=str)).astype(str).str.strip()
    existing_tm_ids = set(tm_uid_series[tm_uid_series != ""].tolist())
    missing_tm_ids = [uid for uid in parsed["excel_member_ids"] if uid not in existing_tm_ids]
    missing_tm_sups = {
        uid: sup_id for uid, sup_id in excel_sup_by_emp.items() if uid not in existing_tm_sup_by_uid
    }
    missing_from_user_tab = [
        uid for uid in parsed["excel_member_ids"] if existing_user_ids and uid not in existing_user_ids
    ]

    tm_uid_counts = tm_uid_series[tm_uid_series != ""].value_counts()
    dup_tm_ids = sorted(tm_uid_counts[tm_uid_counts > 1].index.tolist())

    existing_rel_keys: set[tuple[str, str, str]] = set()
    extra_sup_me_rows: list[dict[str, Any]] = []
    if not df_me_cur.empty and {
        "employee_user_id",
        "evaluator_user_id",
        "relationship_type",
    }.issubset(df_me_cur.columns):
        for idx, row in df_me_cur.iterrows():
            emp = str(row["employee_user_id"]).strip()
            ev = str(row["evaluator_user_id"]).strip()
            rel = str(row["relationship_type"]).strip()
            existing_rel_keys.add((emp, ev, rel))
            if rel == "Supervisor" and emp in excel_sup_by_emp and ev != excel_sup_by_emp[emp]:
                extra_sup_me_rows.append({
                    "sheet_row": idx + 2,
                    "employee_user_id": emp,
                    "evaluator_user_id": ev,
                    "keep_supervisor": excel_sup_by_emp[emp],
                })

    missing_rels = [
        r
        for r in excel_rels
        if (r["employee_user_id"], r["evaluator_user_id"], r["relationship_type"])
        not in existing_rel_keys
    ]

    sheet_ids = set(existing_tm_ids)
    if not df_me_cur.empty:
        for col in ("employee_user_id", "evaluator_user_id"):
            if col in df_me_cur.columns:
                sheet_ids |= {str(v).strip() for v in df_me_cur[col].tolist() if str(v).strip()}
    live_not_working_ids = sorted(uid for uid in sheet_ids if uid not in working_ids)

    raw_col_d_counts: dict[str, int] = {}
    for cands in parsed["excel_sup_candidates_by_emp"].values():
        for sup in cands:
            raw_col_d_counts[sup] = raw_col_d_counts.get(sup, 0) + 1
    sup_names = parsed["excel_sup_name_by_id"]

    df_sup_balance = pd.DataFrame([
        {
            "supervisor_id": sup,
            "supervisor_name": sup_names.get(sup, ""),
            "fixed_subordinates": dist["fixed_load"].get(sup, 0),
            "assigned_from_multi": dist["assigned_multi_load"].get(sup, 0),
            "total_subordinates": cnt,
        }
        for sup, cnt in sorted(dist["sup_load"].items(), key=lambda kv: (-kv[1], kv[0]))
    ])

    all_sups = sorted(set(raw_col_d_counts) | set(dist["sup_load"]))
    df_all_excel_sups = (
        pd.DataFrame([
            {
                "supervisor_id": sup,
                "supervisor_name": sup_names.get(sup, ""),
                "raw_excel_col_d_subordinates": raw_col_d_counts.get(sup, 0),
                "balanced_selected_subordinates": dist["sup_load"].get(sup, 0),
                "excel_col_f_subordinates": len(parsed["col_f_subordinates_by_emp"].get(sup, set())),
            }
            for sup in all_sups
        ])
        .sort_values(
            ["balanced_selected_subordinates", "raw_excel_col_d_subordinates", "supervisor_id"],
            ascending=[False, False, True],
        )
        .reset_index(drop=True)
        if all_sups
        else pd.DataFrame()
    )

    return {
        "account_info": acc,
        "working_ids": working_ids,
        "excel_path": excel_path,
        "available_sheets": available_sheets,
        "excel_sheet_name": excel_sheet_name,
        "target_team_name": effective_team,
        "target_spreadsheet_id": target_sid,
        "evaluation_year": str(evaluation_year),
        "evaluation_round": str(evaluation_round),
        "layout": layout,
        "raw_rows": raw_rows,
        "sh_live": sh_live,
        "team_info": {
            "spreadsheet_id": target_sid,
            "team_member": df_tm_cur,
            "master_evaluations": df_me_cur,
        },
        "df_tm_cur": df_tm_cur,
        "df_me_cur": df_me_cur,
        "df_user_cur": df_user_cur,
        "excel_member_ids": parsed["excel_member_ids"],
        "not_working_members": parsed["not_working_members"],
        "not_working_rels_count": parsed["not_working_rels_count"],
        "excel_rels": excel_rels,
        "df_excel_rels": df_excel_rels,
        "excel_sup_candidates_by_emp": parsed["excel_sup_candidates_by_emp"],
        "excel_sup_by_emp": excel_sup_by_emp,
        "excel_sup_name_by_id": sup_names,
        "multi_sup_rows": dist["multi_sup_rows"],
        "df_multi_sup": pd.DataFrame(dist["multi_sup_rows"]),
        "df_sup_balance": df_sup_balance,
        "df_all_excel_sups": df_all_excel_sups,
        "missing_tm_ids": missing_tm_ids,
        "missing_tm_sups": missing_tm_sups,
        "missing_from_user_tab": missing_from_user_tab,
        "dup_tm_ids": dup_tm_ids,
        "extra_sup_me_rows": extra_sup_me_rows,
        "df_extra_sup_me": pd.DataFrame(extra_sup_me_rows),
        "missing_rels": missing_rels,
        "live_not_working_ids": live_not_working_ids,
    }


def _ensure_row_capacity(ws: Any, required_end_row: int, *, context: str) -> None:
    """Grow worksheet row count if `required_end_row` exceeds current grid size."""
    cur_rows = int(getattr(ws, "row_count", 0) or 0)
    if cur_rows > 0 and required_end_row > cur_rows:
        call_with_429_retry(
            ws.add_rows,
            required_end_row - cur_rows + 20,
            context=f"resize {context} grid",
        )


def _extract_formula_template(
    formulas: list[list[str]],
    formula_cols_1based: tuple[int, ...],
) -> tuple[int | None, dict[int, str]]:
    """Find the first row containing `=` formulas in `formula_cols_1based`."""
    if len(formulas) <= 1:
        return None, {}
    max_col = max(formula_cols_1based)
    for r_idx, f_row in enumerate(formulas[1:], start=2):
        padded = [str(c) for c in f_row] + [""] * max(0, max_col - len(f_row))
        if any(padded[c_i - 1].startswith("=") for c_i in formula_cols_1based):
            tmpl_map = {
                c_i: padded[c_i - 1]
                for c_i in formula_cols_1based
                if padded[c_i - 1].startswith("=")
            }
            return r_idx, tmpl_map
    return None, {}


def _repair_lookup_formulas(
    ws: Any,
    *,
    formula_cols_1based: tuple[int, ...],
    key_col_0based: int = 0,
    context: str,
    fallback_template: tuple[int | None, dict[int, str]] | None = None,
) -> int:
    """Copy row-adjusted lookup formulas from the first healthy formula row to rows missing formulas."""
    formulas = call_with_429_retry(
        ws.get_all_values,
        value_render_option="FORMULA",
        context=f"read {context} formulas",
    )
    if len(formulas) <= 1:
        return 0

    max_col = max(formula_cols_1based)
    tmpl_row_num, tmpl_map = _extract_formula_template(formulas, formula_cols_1based)
    if (tmpl_row_num is None or not tmpl_map) and fallback_template is not None:
        tmpl_row_num, tmpl_map = fallback_template

    if tmpl_row_num is None or not tmpl_map:
        return 0

    row_ref_re = re.compile(rf"(?<![A-Z0-9_])(\$?[A-Z]+\$?){tmpl_row_num}(?!\d)")
    repairs: list[dict[str, Any]] = []
    for r_idx, f_row in enumerate(formulas[1:], start=2):
        padded = [str(c) for c in f_row] + [""] * max(0, max_col - len(f_row))
        if not padded[key_col_0based].strip():
            continue
        for c_i, tmpl in tmpl_map.items():
            if not padded[c_i - 1].startswith("="):
                repaired = row_ref_re.sub(lambda m: f"{m.group(1)}{r_idx}", tmpl)
                repairs.append({
                    "range": f"{col_num_to_letter(c_i)}{r_idx}",
                    "values": [[repaired]],
                })

    if not repairs:
        return 0

    try:
        call_with_429_retry(
            ws.batch_update,
            repairs,
            value_input_option="USER_ENTERED",
            context=f"repair {context} formulas",
        )
        return len(repairs)
    except Exception as exc:
        if _is_protected_cell_error(exc):
            return 0
        raise


def _clear_ref_spill_blockers(
    ws: Any,
    *,
    check_cols_0based: range,
    spill_cols_0based: range,
    context: str,
) -> list[str]:
    """Clear non-formula static cells in `spill_cols_0based` when `check_cols_0based` displays `#REF!`."""
    display_vals = call_with_429_retry(ws.get_all_values, context=f"read {context} display values")
    formula_vals = call_with_429_retry(
        ws.get_all_values,
        value_render_option="FORMULA",
        context=f"read {context} formulas",
    )
    max_col = max(max(check_cols_0based), max(spill_cols_0based)) + 1
    clears: list[str] = []
    for r_idx, (d_row, f_row) in enumerate(zip(display_vals[1:], formula_vals[1:]), start=2):
        padded_d = [str(c) for c in d_row] + [""] * max(0, max_col - len(d_row))
        padded_f = [str(c) for c in f_row] + [""] * max(0, max_col - len(f_row))
        if any(padded_d[c].strip() == "#REF!" for c in check_cols_0based):
            for c in spill_cols_0based:
                val_f = padded_f[c].strip()
                if val_f and not val_f.startswith("="):
                    clears.append(f"{col_num_to_letter(c + 1)}{r_idx}")

    if not clears:
        return []
    try:
        call_with_429_retry(ws.batch_clear, clears, context=f"clear {context} spill blockers")
        return clears
    except Exception as exc:
        if _is_protected_cell_error(exc):
            return []
        raise


def apply_team_excel_sync(
    gc: Any,
    preview: dict[str, Any],
    *,
    approve_excel_sync: bool = False,
    remove_extra_supervisors: bool = True,
    remove_not_working_rows: bool = False,
) -> dict[str, Any]:
    """Apply a previewed Excel-to-Team-Sheet sync safely and idempotently."""
    if not approve_excel_sync:
        return {"status": "DRY_RUN", "message": "Set approve_excel_sync=True to write changes."}

    sid = str(preview["target_spreadsheet_id"]).strip()
    _assert_not_protected_system_spreadsheet(sid)

    team_name = str(preview.get("target_team_name", sid))
    excel_sup_by_emp: dict[str, str] = preview["excel_sup_by_emp"]
    excel_member_ids: list[str] = preview["excel_member_ids"]
    excel_rels: list[dict[str, str]] = preview["excel_rels"]
    eval_year = str(preview["evaluation_year"])
    eval_round = str(preview["evaluation_round"])

    sh = call_with_429_retry(gc.open_by_key, sid, context=f"open {team_name} for update")
    summary: dict[str, Any] = {
        "status": "APPLIED",
        "spreadsheet_id": sid,
        "team_name": team_name,
        "user_cells_updated": 0,
        "user_tab_protected": False,
        "tm_ids_added": 0,
        "tm_deduplicated_users": [],
        "tm_spill_cleared": [],
        "tm_formulas_repaired": 0,
        "tm_sup_cells_updated": 0,
        "tm_formula_mismatches": [],
        "me_extra_sup_deleted": 0,
        "me_rels_added": 0,
        "me_spill_cleared": [],
        "me_formulas_repaired": 0,
        "not_working_removed": None,
    }

    # 1. Update `user` tab supervisors (so team_member & master_evaluations lookup formulas resolve)
    if excel_sup_by_emp:
        ws_user = call_with_429_retry(sh.worksheet, "user", context="open user tab")
        user_vals = call_with_429_retry(ws_user.get_all_values, context="read user tab")
        user_formulas = call_with_429_retry(
            ws_user.get_all_values,
            value_render_option="FORMULA",
            context="read user tab formulas",
        )
        if user_vals:
            u_hdr = [str(h).strip() for h in user_vals[0]]
            if "user_id" in u_hdr and "user_supervisor_id" in u_hdr:
                u_uid_i = u_hdr.index("user_id")
                u_sup_i = u_hdr.index("user_supervisor_id")
                u_sup_name_i = u_hdr.index("supervisor_name") if "supervisor_name" in u_hdr else None
                u_eng_i = u_hdr.index("user_eng_name") if "user_eng_name" in u_hdr else None
                u_kh_i = u_hdr.index("user_kh_name") if "user_kh_name" in u_hdr else None

                name_by_uid: dict[str, str] = {}
                for row_vals in user_vals[1:]:
                    uid_k = str(row_vals[u_uid_i] if u_uid_i < len(row_vals) else "").strip()
                    if not uid_k:
                        continue
                    eng = str(row_vals[u_eng_i] if u_eng_i is not None and u_eng_i < len(row_vals) else "").strip()
                    kh = str(row_vals[u_kh_i] if u_kh_i is not None and u_kh_i < len(row_vals) else "").strip()
                    disp = f"{eng} ({kh})" if eng and kh else (eng or kh)
                    if disp:
                        name_by_uid[uid_k] = disp

                u_sup_letter = col_num_to_letter(u_sup_i + 1)
                u_sup_name_letter = col_num_to_letter(u_sup_name_i + 1) if u_sup_name_i is not None else ""
                user_updates: list[dict[str, Any]] = []
                for r_idx, row_vals in enumerate(user_vals[1:], start=2):
                    uid = str(row_vals[u_uid_i] if u_uid_i < len(row_vals) else "").strip()
                    if uid not in excel_sup_by_emp:
                        continue
                    target_sup = excel_sup_by_emp[uid]
                    cur_sup = str(row_vals[u_sup_i] if u_sup_i < len(row_vals) else "").strip()
                    if cur_sup != target_sup:
                        user_updates.append({"range": f"{u_sup_letter}{r_idx}", "values": [[target_sup]]})
                    if u_sup_name_i is not None:
                        f_row = user_formulas[r_idx - 1] if (r_idx - 1) < len(user_formulas) else []
                        cur_name_formula = str(f_row[u_sup_name_i] if u_sup_name_i < len(f_row) else "").strip()
                        if not cur_name_formula.startswith("=") and target_sup in name_by_uid:
                            cur_sup_name = str(row_vals[u_sup_name_i] if u_sup_name_i < len(row_vals) else "").strip()
                            if cur_sup_name != name_by_uid[target_sup]:
                                user_updates.append({
                                    "range": f"{u_sup_name_letter}{r_idx}",
                                    "values": [[name_by_uid[target_sup]]],
                                })
                if user_updates:
                    try:
                        call_with_429_retry(
                            ws_user.batch_update,
                            user_updates,
                            value_input_option="USER_ENTERED",
                            context="update user tab supervisor columns",
                        )
                        summary["user_cells_updated"] = len(user_updates)
                    except Exception as exc:
                        if _is_protected_cell_error(exc):
                            summary["user_tab_protected"] = True
                        else:
                            raise

    # 2. team_member: idempotent live append, deduplicate, clear #REF! spill blockers, repair B:J formulas, sync non-formula supervisors
    ws_tm = call_with_429_retry(sh.worksheet, "team_member", context="open team_member")
    col_a_live = call_with_429_retry(ws_tm.col_values, 1, context="read team_member col A")
    live_tm_ids = {str(v).strip() for v in col_a_live[1:] if str(v).strip()}
    to_append_tm = [uid for uid in excel_member_ids if uid not in live_tm_ids]
    if to_append_tm:
        start_row = max(len(col_a_live) + 1, 2)
        end_row = start_row + len(to_append_tm) - 1
        _ensure_row_capacity(ws_tm, end_row, context="team_member")
        call_with_429_retry(
            ws_tm.update,
            range_name=f"A{start_row}:A{end_row}",
            values=[[uid] for uid in to_append_tm],
            value_input_option="USER_ENTERED",
            context="append team_member user_ids",
        )
        summary["tm_ids_added"] = len(to_append_tm)
        col_a_live = call_with_429_retry(ws_tm.col_values, 1, context="re-read team_member col A")

    # 2a. Deduplicate team_member
    tm_counts: dict[str, int] = {}
    for v in col_a_live[1:]:
        uid = str(v).strip()
        if uid:
            tm_counts[uid] = tm_counts.get(uid, 0) + 1
    for dup_uid, cnt in tm_counts.items():
        if cnt <= 1:
            continue
        dup_prev = find_duplicate_team_member_rows(gc, sid, employee_id=dup_uid)
        rows_found = dup_prev.get("rows", [])
        if len(rows_found) <= 1:
            continue
        with_sup = [r for r in rows_found if str(r.get("user_supervisor_id", "")).strip()]
        keep_row = int((with_sup[0] if with_sup else rows_found[0])["sheet_row_number"])
        del_rows = sorted(
            [int(r["sheet_row_number"]) for r in rows_found if int(r["sheet_row_number"]) != keep_row],
            reverse=True,
        )
        if del_rows:
            delete_duplicate_team_member_rows(
                gc,
                sid,
                employee_id=dup_uid,
                keep_row_number=keep_row,
                delete_row_numbers=del_rows,
                expected_fingerprint=dup_prev["fingerprint"],
            )
            summary["tm_deduplicated_users"].append({"user_id": dup_uid, "kept_row": keep_row, "removed_rows": del_rows})

    # 2b. Clear #REF! spill-blockers in G:J and repair missing B:J formulas
    summary["tm_spill_cleared"] = _clear_ref_spill_blockers(
        ws_tm, check_cols_0based=range(1, 6), spill_cols_0based=range(6, 10), context="team_member"
    )
    summary["tm_formulas_repaired"] = _repair_lookup_formulas(
        ws_tm, formula_cols_1based=tuple(range(2, 11)), key_col_0based=0, context="team_member"
    )

    # 2c. Update non-formula team_member.user_supervisor_id & report any formula mismatches
    if excel_sup_by_emp:
        tm_display_now = call_with_429_retry(ws_tm.get_all_values, context="re-read team_member values")
        tm_formulas_now = call_with_429_retry(
            ws_tm.get_all_values, value_render_option="FORMULA", context="re-read team_member formulas"
        )
        if tm_display_now:
            tm_hdr = [str(h).strip() for h in tm_display_now[0]]
            if "user_id" in tm_hdr and "user_supervisor_id" in tm_hdr:
                t_uid_i = tm_hdr.index("user_id")
                t_sup_i = tm_hdr.index("user_supervisor_id")
                t_sup_letter = col_num_to_letter(t_sup_i + 1)
                tm_sup_updates: list[dict[str, Any]] = []
                for r_idx, d_row in enumerate(tm_display_now[1:], start=2):
                    uid = str(d_row[t_uid_i] if t_uid_i < len(d_row) else "").strip()
                    if uid not in excel_sup_by_emp:
                        continue
                    target_sup = excel_sup_by_emp[uid]
                    cur_sup = str(d_row[t_sup_i] if t_sup_i < len(d_row) else "").strip()
                    if cur_sup == target_sup:
                        continue
                    f_row = tm_formulas_now[r_idx - 1] if (r_idx - 1) < len(tm_formulas_now) else []
                    cur_sup_formula = str(f_row[t_sup_i] if t_sup_i < len(f_row) else "").strip()
                    if cur_sup_formula.startswith("="):
                        summary["tm_formula_mismatches"].append((r_idx, uid, cur_sup, target_sup))
                    else:
                        tm_sup_updates.append({"range": f"{t_sup_letter}{r_idx}", "values": [[target_sup]]})
                if tm_sup_updates:
                    try:
                        call_with_429_retry(
                            ws_tm.batch_update,
                            tm_sup_updates,
                            value_input_option="USER_ENTERED",
                            context="update team_member user_supervisor_id",
                        )
                        summary["tm_sup_cells_updated"] = len(tm_sup_updates)
                    except Exception as exc:
                        if not _is_protected_cell_error(exc):
                            raise

    # 3. master_evaluations: capture lookup formula template BEFORE any deletions, then remove extra/mismatched Supervisors & append missing rels
    ws_me = call_with_429_retry(sh.worksheet, "master_evaluations", context="open master_evaluations")
    me_pre_formulas = call_with_429_retry(
        ws_me.get_all_values,
        value_render_option="FORMULA",
        context="snapshot master_evaluations formula template",
    )
    me_fallback_template = _extract_formula_template(me_pre_formulas, (2, 3, 4, 6, 7, 8))
    me_vals = call_with_429_retry(ws_me.get_all_values, context="read master_evaluations live")
    if remove_extra_supervisors and me_vals:
        me_hdr = [str(h).strip() for h in me_vals[0]]
        if {"employee_user_id", "evaluator_user_id", "relationship_type"}.issubset(me_hdr):
            emp_i = me_hdr.index("employee_user_id")
            ev_i = me_hdr.index("evaluator_user_id")
            rel_i = me_hdr.index("relationship_type")
            del_me_rows = [
                r_idx
                for r_idx, row_vals in enumerate(me_vals[1:], start=2)
                if str(row_vals[rel_i] if rel_i < len(row_vals) else "").strip() == "Supervisor"
                and str(row_vals[emp_i] if emp_i < len(row_vals) else "").strip() in excel_sup_by_emp
                and str(row_vals[ev_i] if ev_i < len(row_vals) else "").strip()
                != excel_sup_by_emp[str(row_vals[emp_i]).strip()]
            ]
            if del_me_rows:
                me_gid = ws_me.id
                reqs = [
                    {
                        "deleteDimension": {
                            "range": {
                                "sheetId": me_gid,
                                "dimension": "ROWS",
                                "startIndex": r_num - 1,
                                "endIndex": r_num,
                            }
                        }
                    }
                    for r_num in sorted(del_me_rows, reverse=True)
                ]
                try:
                    call_with_429_retry(sh.batch_update, {"requests": reqs}, context="delete extra supervisor rows")
                    summary["me_extra_sup_deleted"] = len(del_me_rows)
                    me_vals = call_with_429_retry(ws_me.get_all_values, context="re-read master_evaluations live")
                except Exception as exc:
                    if not _is_protected_cell_error(exc):
                        raise

    # Live idempotent diff for master_evaluations
    live_rel_keys: set[tuple[str, str, str]] = set()
    me_headers = [str(h).strip() for h in (me_vals[0] if me_vals else [])]
    if {"employee_user_id", "evaluator_user_id", "relationship_type"}.issubset(me_headers):
        emp_i = me_headers.index("employee_user_id")
        ev_i = me_headers.index("evaluator_user_id")
        rel_i = me_headers.index("relationship_type")
        for row_vals in me_vals[1:]:
            live_rel_keys.add((
                str(row_vals[emp_i] if emp_i < len(row_vals) else "").strip(),
                str(row_vals[ev_i] if ev_i < len(row_vals) else "").strip(),
                str(row_vals[rel_i] if rel_i < len(row_vals) else "").strip(),
            ))

    to_append_rels = [
        r
        for r in excel_rels
        if (r["employee_user_id"], r["evaluator_user_id"], r["relationship_type"]) not in live_rel_keys
    ]
    if to_append_rels and me_headers:
        col_map = {h: idx + 1 for idx, h in enumerate(me_headers) if h}
        col_a_me = call_with_429_retry(ws_me.col_values, 1, context="read master_evaluations col A")
        start_row = max(len(col_a_me) + 1, 2)
        end_row = start_row + len(to_append_rels) - 1
        _ensure_row_capacity(ws_me, end_row, context="master_evaluations")

        editable_fields = {
            "employee_user_id": [r["employee_user_id"] for r in to_append_rels],
            "evaluator_user_id": [r["evaluator_user_id"] for r in to_append_rels],
            "relationship_type": [r["relationship_type"] for r in to_append_rels],
            "status": ["Active"] * len(to_append_rels),
            "year": [eval_year] * len(to_append_rels),
            "round": [eval_round] * len(to_append_rels),
        }
        batch_updates = [
            {
                "range": f"{col_num_to_letter(col_map[field])}{start_row}:{col_num_to_letter(col_map[field])}{end_row}",
                "values": [[v] for v in vals],
            }
            for field, vals in editable_fields.items()
            if field in col_map
        ]
        if batch_updates:
            call_with_429_retry(
                ws_me.batch_update,
                batch_updates,
                value_input_option="USER_ENTERED",
                context="append master_evaluations relationships",
            )
            summary["me_rels_added"] = len(to_append_rels)

    summary["me_spill_cleared"] = _clear_ref_spill_blockers(
        ws_me, check_cols_0based=range(1, 8), spill_cols_0based=range(2, 8), context="master_evaluations"
    )
    summary["me_formulas_repaired"] = _repair_lookup_formulas(
        ws_me,
        formula_cols_1based=(2, 3, 4, 6, 7, 8),
        key_col_0based=0,
        context="master_evaluations",
        fallback_template=me_fallback_template,
    )

    # 4. Optional: remove non-working IDs
    live_nw = list(preview.get("live_not_working_ids") or [])
    if remove_not_working_rows and live_nw:
        nw_prev = find_not_working_rows(gc, sid, target_user_ids=live_nw)
        summary["not_working_removed"] = delete_not_working_rows(
            gc,
            sid,
            target_user_ids=live_nw,
            expected_fingerprint=nw_prev["fingerprint"],
        )

    return summary


def verify_team_excel_sync(
    gc: Any,
    preview: dict[str, Any],
    *,
    rescanned_snapshot: dict | None = None,
) -> dict[str, Any]:
    """Re-read the live team Google Sheet after apply and report post-update verification checks."""
    sid = str(preview["target_spreadsheet_id"]).strip()
    team_name = str(preview.get("target_team_name", "")).strip()
    working_ids: set[str] = set(preview.get("working_ids") or set())
    excel_member_ids: list[str] = list(preview.get("excel_member_ids") or [])
    excel_sup_by_emp: dict[str, str] = dict(preview.get("excel_sup_by_emp") or {})
    excel_rels: list[dict[str, str]] = list(preview.get("excel_rels") or [])

    sh = call_with_429_retry(gc.open_by_key, sid, context=f"verify {team_name or sid}")
    df_tm = read_worksheet_df(sh, "team_member")
    df_me = read_worksheet_df(sh, "master_evaluations")

    tm_uids = [str(v).strip() for v in df_tm.get("user_id", pd.Series(dtype=str)).tolist() if str(v).strip()]
    tm_counts: dict[str, int] = {}
    for uid in tm_uids:
        tm_counts[uid] = tm_counts.get(uid, 0) + 1
    dup_tm_ids = sorted(uid for uid, cnt in tm_counts.items() if cnt > 1)
    missing_tm_ids = [uid for uid in excel_member_ids if uid not in tm_counts]

    tm_ref_errors = 0
    if not df_tm.empty:
        for _, row in df_tm.iterrows():
            if any(str(val).strip() == "#REF!" for val in row.tolist()):
                tm_ref_errors += 1

    existing_rel_keys: set[tuple[str, str, str]] = set()
    extra_sup_count = 0
    if not df_me.empty and {"employee_user_id", "evaluator_user_id", "relationship_type"}.issubset(df_me.columns):
        for _, row in df_me.iterrows():
            emp = str(row["employee_user_id"]).strip()
            ev = str(row["evaluator_user_id"]).strip()
            rel = str(row["relationship_type"]).strip()
            if emp and ev and rel:
                existing_rel_keys.add((emp, ev, rel))
            if rel == "Supervisor" and emp in excel_sup_by_emp and ev != excel_sup_by_emp[emp]:
                extra_sup_count += 1

    missing_rels_count = sum(
        1
        for r in excel_rels
        if (r["employee_user_id"], r["evaluator_user_id"], r["relationship_type"]) not in existing_rel_keys
    )

    sheet_ids = set(tm_uids)
    if not df_me.empty:
        for col in ("employee_user_id", "evaluator_user_id"):
            if col in df_me.columns:
                sheet_ids |= {str(v).strip() for v in df_me[col].tolist() if str(v).strip()}
    remaining_nw = sorted(uid for uid in sheet_ids if working_ids and uid not in working_ids)

    snapshot_issue_count = None
    if isinstance(rescanned_snapshot, dict):
        df_issues = (rescanned_snapshot.get("reports") or {}).get("issue_details")
        if isinstance(df_issues, pd.DataFrame) and "Team" in df_issues.columns:
            snapshot_issue_count = int(
                (df_issues["Team"].astype(str).str.strip().str.lower() == team_name.lower()).sum()
            )

    verified_clean = (
        len(dup_tm_ids) == 0
        and tm_ref_errors == 0
        and len(missing_tm_ids) == 0
        and extra_sup_count == 0
        and missing_rels_count == 0
    )

    return {
        "verified_clean": verified_clean,
        "team_name": team_name,
        "tm_row_count": len(tm_uids),
        "me_row_count": len(df_me),
        "duplicate_tm_ids": dup_tm_ids,
        "tm_ref_errors": tm_ref_errors,
        "remaining_missing_tm_ids": len(missing_tm_ids),
        "remaining_extra_supervisors": extra_sup_count,
        "remaining_missing_rels": missing_rels_count,
        "remaining_not_working_ids": remaining_nw,
        "snapshot_issue_count": snapshot_issue_count,
    }


def execute_team_excel_sync_with_rescan(
    role: str | None,
    gc: Any,
    preview: dict[str, Any],
    *,
    snapshot: dict | None = None,
    remove_extra_supervisors: bool = True,
    remove_not_working_rows: bool = False,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict[str, Any]:
    """Admin-guarded wrapper that applies an Excel team sync, rescans, and verifies the live sheet."""
    assert_admin_role(role, "Fix Team Google Sheet from Uploaded Excel")
    sync_summary = apply_team_excel_sync(
        gc,
        preview,
        approve_excel_sync=True,
        remove_extra_supervisors=remove_extra_supervisors,
        remove_not_working_rows=remove_not_working_rows,
    )
    if snapshot is None:
        verification = verify_team_excel_sync(gc, preview, rescanned_snapshot=None)
        return {
            "status": "synced",
            "sync_summary": sync_summary,
            "verification": verification,
            "snapshot": None,
        }

    do_rescan = rescan_fn or rescan_single_team_into_snapshot
    try:
        rescan_result = do_rescan(
            snapshot=snapshot,
            team_name=str(preview.get("target_team_name", "")).strip(),
            spreadsheet_id=str(preview.get("target_spreadsheet_id", "")).strip(),
            gc=gc,
        )
    except SnapshotPersistenceError as error:
        verification = verify_team_excel_sync(gc, preview, rescanned_snapshot=error.updated_snapshot)
        return {
            "status": "synced_but_persistence_failed",
            "sync_summary": sync_summary,
            "verification": verification,
            "refresh_error": str(error),
            "snapshot": error.updated_snapshot,
        }
    except (TeamRescanError, Exception) as error:
        verification = verify_team_excel_sync(gc, preview, rescanned_snapshot=None)
        return {
            "status": "synced_but_refresh_failed",
            "sync_summary": sync_summary,
            "verification": verification,
            "refresh_error": str(error),
            "snapshot": None,
        }

    verification = verify_team_excel_sync(gc, preview, rescanned_snapshot=rescan_result["snapshot"])
    return {
        "status": "synced_and_refreshed",
        "sync_summary": sync_summary,
        "verification": verification,
        "rescan": rescan_result,
        "snapshot": rescan_result["snapshot"],
    }
