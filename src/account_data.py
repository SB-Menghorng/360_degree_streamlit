"""Authoritative Account Excel loader, ID integrity validator, and employment classifier."""

import io
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

import pandas as pd

from src.config import (
    ACCOUNT_DATA_DIR,
    ACCOUNT_SPREADSHEET_ID,
    FINAL_MASTER_SPREADSHEET_ID,
    REPORT_SPREADSHEET_ID,
)
from src.core.identifiers import (
    _EXCEL_ERROR_TOKENS as _EXCEL_ERROR_TOKENS,
)
from src.core.identifiers import (
    _VALID_ID_PATTERN as _VALID_ID_PATTERN,
)
from src.core.identifiers import (
    _ParsedCell,
    validate_employee_id,
)
from src.core.identifiers import (
    classify_employment_status as classify_employment_status,
)

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS = {"main": _MAIN_NS}


def _col_letters_to_index(col_letters: str) -> int:
    idx = 0
    for ch in col_letters:
        idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
    return idx - 1


def _parse_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    strings: list[str] = []
    for si in root.findall("main:si", _NS):
        strings.append("".join(t.text or "" for t in si.findall(".//main:t", _NS)))
    return strings


def _parse_zero_pad_styles(zf: zipfile.ZipFile) -> dict[int, int]:
    """Map cellXfs style indices to zero-padding widths for pure '000...' formats."""
    if "xl/styles.xml" not in zf.namelist():
        return {}
    root = ET.fromstring(zf.read("xl/styles.xml"))
    custom_formats: dict[str, int] = {}

    num_fmts = root.find("main:numFmts", _NS)
    if num_fmts is not None:
        for fmt in num_fmts.findall("main:numFmt", _NS):
            fmt_id = fmt.attrib.get("numFmtId", "")
            code = fmt.attrib.get("formatCode", "").strip().strip('"')
            if len(code) >= 2 and set(code) == {"0"}:
                custom_formats[fmt_id] = len(code)

    style_to_width: dict[int, int] = {}
    cell_xfs = root.find("main:cellXfs", _NS)
    if cell_xfs is not None:
        for idx, xf in enumerate(cell_xfs.findall("main:xf", _NS)):
            fmt_id = xf.attrib.get("numFmtId", "")
            if fmt_id in custom_formats:
                style_to_width[idx] = custom_formats[fmt_id]
    return style_to_width


def _resolve_workbook_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    """Return ordered (sheet_name, zip_xml_path) pairs from workbook.xml and its rels."""
    names = set(zf.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        raise ValueError("Invalid XLSX archive: missing workbook.xml or relationships.")

    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))

    rel_map: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id", "")
        target = rel.attrib.get("Target", "").lstrip("/")
        if target and not target.startswith("xl/"):
            target = f"xl/{target}"
        if rid and target:
            rel_map[rid] = target

    sheets: list[tuple[str, str]] = []
    for sheet_el in wb_root.findall(".//main:sheets/main:sheet", _NS):
        title = sheet_el.attrib.get("name", "")
        rid = sheet_el.attrib.get(f"{{{_REL_NS}}}id", "")
        xml_path = rel_map.get(rid, "")
        if not xml_path or xml_path not in names:
            raise ValueError(
                f"Worksheet '{title or rid}' references missing XML '{xml_path}'."
            )
        sheets.append((title, xml_path))

    if not sheets:
        raise ValueError("Workbook contains no worksheets.")
    return sheets


def _parse_numeric_value(raw_num: str, style_idx: int | None, zero_pad_styles: dict[int, int]) -> tuple[str, bool]:
    """Return (formatted_str, is_ambiguous) for numeric Excel cell values."""
    text = raw_num.strip()
    if not text:
        return "", False

    # Scientific notation or non-integer decimal cannot safely represent an exact ID
    if "e" in text.lower():
        return text, True
    if "." in text:
        whole, frac = text.split(".", 1)
        if not frac or set(frac) != {"0"} or not whole.lstrip("-").isdigit():
            return text, True
        text = whole

    if not text.isdigit():
        return text, True

    pad_width = zero_pad_styles.get(style_idx, 0) if style_idx is not None else 0
    if pad_width > len(text):
        return text.zfill(pad_width), False
    return text, False


def _read_sheet_cells(
    zf: zipfile.ZipFile,
    xml_path: str,
    shared_strings: list[str],
    zero_pad_styles: dict[int, int],
) -> list[list[_ParsedCell]]:
    """Parse worksheet rows without evaluating formulas (cached values only)."""
    sheet_root = ET.fromstring(zf.read(xml_path))
    parsed_rows: list[list[_ParsedCell]] = []

    for row_idx, row_el in enumerate(
        sheet_root.findall(".//main:sheetData/main:row", _NS)
    ):
        row_cells: dict[int, _ParsedCell] = {}
        max_col = -1
        sequential_col = 0

        for cell_el in row_el.findall("main:c", _NS):
            ref = cell_el.attrib.get("r", "")
            col_letters = "".join(ch for ch in ref if ch.isalpha())
            if col_letters:
                col_idx = _col_letters_to_index(col_letters)
            else:
                col_idx = sequential_col
            sequential_col = col_idx + 1
            max_col = max(max_col, col_idx)

            cell_type = cell_el.attrib.get("t", "")
            style_attr = cell_el.attrib.get("s", "")
            style_idx = int(style_attr) if style_attr.isdigit() else None

            has_formula = cell_el.find("main:f", _NS) is not None
            v_el = cell_el.find("main:v", _NS)
            is_el = cell_el.find("main:is", _NS)

            if cell_type == "s":
                if v_el is not None and v_el.text is not None and v_el.text.strip().isdigit():
                    ss_idx = int(v_el.text.strip())
                    val = shared_strings[ss_idx] if 0 <= ss_idx < len(shared_strings) else ""
                    row_cells[col_idx] = _ParsedCell(value=val)
                elif has_formula:
                    row_cells[col_idx] = _ParsedCell(value="", is_formula_no_cache=True)
                else:
                    row_cells[col_idx] = _ParsedCell(value="")
            elif cell_type == "inlineStr":
                if is_el is not None:
                    val = "".join(t.text or "" for t in is_el.findall(".//main:t", _NS))
                    row_cells[col_idx] = _ParsedCell(value=val)
                elif has_formula:
                    row_cells[col_idx] = _ParsedCell(value="", is_formula_no_cache=True)
                else:
                    row_cells[col_idx] = _ParsedCell(value="")
            elif cell_type == "str":
                if v_el is not None and v_el.text is not None:
                    row_cells[col_idx] = _ParsedCell(value=v_el.text)
                elif has_formula:
                    row_cells[col_idx] = _ParsedCell(value="", is_formula_no_cache=True)
                else:
                    row_cells[col_idx] = _ParsedCell(value="")
            elif cell_type == "e":
                err_val = v_el.text.strip() if (v_el is not None and v_el.text) else "#ERROR"
                row_cells[col_idx] = _ParsedCell(value=err_val, is_error_cell=True)
            elif cell_type == "b":
                b_val = v_el.text.strip() if (v_el is not None and v_el.text) else ""
                row_cells[col_idx] = _ParsedCell(value=b_val, is_error_cell=True)
            else:
                if has_formula and (v_el is None or v_el.text is None or not v_el.text.strip()):
                    row_cells[col_idx] = _ParsedCell(value="", is_formula_no_cache=True)
                elif v_el is not None and v_el.text is not None:
                    formatted, is_ambig = _parse_numeric_value(
                        v_el.text, style_idx, zero_pad_styles
                    )
                    row_cells[col_idx] = _ParsedCell(
                        value=formatted, is_ambiguous_numeric=is_ambig
                    )
                else:
                    row_cells[col_idx] = _ParsedCell(value="")

        if max_col >= 0:
            row_r_attr = row_el.attrib.get("r", "")
            excel_row_idx = int(row_r_attr) - 1 if row_r_attr.isdigit() else row_idx
            while len(parsed_rows) < excel_row_idx:
                parsed_rows.append([])
            parsed_rows.append([
                row_cells.get(i, _ParsedCell(value="")) for i in range(max_col + 1)
            ])

    return parsed_rows


def _find_code_worksheet_and_header(
    zf: zipfile.ZipFile,
    target_worksheet: str | None = None,
    header_label: str = "Code",
    max_header_scan_rows: int = 25,
) -> tuple[str, int, int, list[list[_ParsedCell]]]:
    """Locate the worksheet, row index, and column index containing the 'Code' header."""
    sheets = _resolve_workbook_sheets(zf)
    shared_strings = _parse_shared_strings(zf)
    zero_pad_styles = _parse_zero_pad_styles(zf)
    target_lower = header_label.strip().lower()

    if target_worksheet is not None:
        sheets = [(name, path) for name, path in sheets if name == target_worksheet]
        if not sheets:
            raise ValueError(f"Requested worksheet '{target_worksheet}' not found in workbook.")

    for sheet_name, xml_path in sheets:
        rows = _read_sheet_cells(zf, xml_path, shared_strings, zero_pad_styles)
        for row_idx, row in enumerate(rows[:max_header_scan_rows]):
            for col_idx, cell in enumerate(row):
                if cell.value.strip().lower() == target_lower:
                    return sheet_name, row_idx, col_idx, rows

    raise ValueError(f"Could not find required '{header_label}' header in any worksheet.")


def is_valid_account_excel(path: Path) -> bool:
    """Return True if path is a non-lock XLSX file containing a worksheet with a 'Code' header."""
    if not path.is_file() or path.name.startswith("~$"):
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            _find_code_worksheet_and_header(zf)
        return True
    except Exception:
        return False


def select_latest_account_excel(account_dir: Path = ACCOUNT_DATA_DIR) -> Path:
    """Select the latest valid EmployeeList-*.xlsx file, ignoring ~$*.xlsx lock files."""
    if not account_dir.exists():
        raise FileNotFoundError(f"Account data directory not found: {account_dir}")

    candidates = [
        p
        for p in account_dir.glob("EmployeeList-*.xlsx")
        if p.is_file() and not p.name.startswith("~$")
    ]
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)

    for candidate in candidates:
        if is_valid_account_excel(candidate):
            return candidate

    raise FileNotFoundError(
        f"No valid 'EmployeeList-*.xlsx' file with a 'Code' header found in {account_dir}."
    )


def _detect_supporting_columns(headers: list[str]) -> dict[str, int]:
    """Detect optional supporting Accounting columns without failing if absent."""
    detected: dict[str, int] = {}
    for idx, raw_hdr in enumerate(headers):
        norm = " ".join(
            str(raw_hdr or "").strip().lower().replace("_", " ").replace("-", " ").split()
        )
        if not norm:
            continue
        if "name_kh" not in detected and norm in {
            "name kh",
            "khmer name",
            "user kh name",
            "name (kh)",
            "kh name",
            "full name kh",
            "fullname kh",
        }:
            detected["name_kh"] = idx
        elif "name" not in detected and norm in {
            "name",
            "name eng",
            "english name",
            "full name",
            "employee name",
            "name (eng)",
            "user eng name",
            "eng name",
        }:
            detected["name"] = idx
        elif "role" not in detected and norm in {
            "position",
            "role",
            "job title",
            "job position",
            "title",
        }:
            detected["role"] = idx
        elif "club" not in detected and norm in {
            "club",
            "group",
            "division",
            "department group",
        }:
            detected["club"] = idx
        elif "team" not in detected and norm in {"team", "department", "dept"}:
            detected["team"] = idx
        elif "unit" not in detected and norm in {
            "unit",
            "section",
            "sub unit",
            "building",
        }:
            detected["unit"] = idx
        elif "supervisor_id" not in detected and norm in {
            "user supervisor id",
            "supervisor id",
            "id supervisor",
            "manager id",
            "report to",
            "reports to",
            "direct supervisor id",
            "line manager id",
        }:
            detected["supervisor_id"] = idx
        elif "supervisor_name" not in detected and norm in {
            "supervisor name",
            "supervisor's name",
            "supervisors name",
            "manager name",
            "direct supervisor name",
            "line manager name",
        }:
            detected["supervisor_name"] = idx
        elif "resign_date" not in detected and norm in {
            "resign date",
            "resigned date",
            "resignation date",
            "stop date",
        }:
            detected["resign_date"] = idx
    return detected


def _parse_account_xlsx_zip(
    zf: zipfile.ZipFile,
    source_name: str,
    target_worksheet: str | None = None,
) -> tuple[dict, list[str], list[list[_ParsedCell]], int, int]:
    """Parse an opened Accounting XLSX archive and return (account_info, headers, rows, header_row_idx, code_col_idx)."""
    sheet_name, header_row_idx, code_col_idx, rows = _find_code_worksheet_and_header(
        zf, target_worksheet=target_worksheet
    )
    raw_headers = [c.value for c in rows[header_row_idx]] if header_row_idx < len(rows) else []
    supporting_cols = _detect_supporting_columns(raw_headers)
    working_ids: set[str] = set()
    records_by_id: dict[str, dict[str, str]] = {}
    issues: list[dict[str, str | int]] = []
    counts = {
        "total_data_rows": 0,
        "valid_id_count": 0,
        "duplicate_count": 0,
        "malformed_count": 0,
        "ambiguous_numeric_count": 0,
        "formula_no_cache_count": 0,
        "blank_row_count": 0,
    }

    for row_idx in range(header_row_idx + 1, len(rows)):
        row = rows[row_idx]
        counts["total_data_rows"] += 1
        cell = row[code_col_idx] if code_col_idx < len(row) else _ParsedCell(value="")
        normalized_id, issue_code = validate_employee_id(cell)
        excel_row_num = row_idx + 1

        if issue_code == "BLANK":
            counts["blank_row_count"] += 1
            continue

        if issue_code is not None or normalized_id is None:
            if issue_code == "FORMULA_NO_CACHE":
                counts["formula_no_cache_count"] += 1
            elif issue_code == "AMBIGUOUS_NUMERIC_ID":
                counts["ambiguous_numeric_count"] += 1
            else:
                counts["malformed_count"] += 1
            issues.append({
                "excel_row": excel_row_num,
                "issue_type": issue_code or "MALFORMED_EMPLOYEE_ID",
                "employment_status": "UNKNOWN",
            })
            continue

        if normalized_id in working_ids:
            counts["duplicate_count"] += 1
            issues.append({
                "excel_row": excel_row_num,
                "issue_type": "DUPLICATE_ACCOUNT_ID",
                "employment_status": "WORKING",
            })
            continue

        working_ids.add(normalized_id)
        counts["valid_id_count"] += 1
        records_by_id[normalized_id] = {
            field: (
                row[col_i].value.strip()
                if col_i < len(row) and row[col_i].value is not None
                else ""
            )
            for field, col_i in supporting_cols.items()
        }

    info = {
        "working_ids": working_ids,
        "records_by_id": records_by_id,
        "detected_columns": list(supporting_cols.keys()),
        "source_file": source_name,
        "worksheet_name": sheet_name,
        "header_row_index": header_row_idx,
        "code_column_index": code_col_idx,
        "counts": counts,
        "issues": issues,
    }
    return info, raw_headers, rows, header_row_idx, code_col_idx


def _build_account_sync_dataframe(
    raw_headers: list[str],
    rows: list[list[_ParsedCell]],
    header_row_idx: int,
    code_col_idx: int,
) -> pd.DataFrame:
    """Build a clean string DataFrame from parsed Account Excel rows preserving leading zeros in Code."""
    max_width = max(
        len(raw_headers),
        max((len(r) for r in rows[header_row_idx + 1 :]), default=0),
    )
    if max_width == 0:
        return pd.DataFrame()

    # Keep only columns that have a non-blank header or non-blank data
    col_indices: list[int] = []
    headers: list[str] = []
    seen_hdrs: dict[str, int] = {}
    for col_i in range(max_width):
        hdr_text = str(raw_headers[col_i] if col_i < len(raw_headers) else "").strip()
        has_data = any(
            col_i < len(r) and str(r[col_i].value or "").strip() != ""
            for r in rows[header_row_idx + 1 :]
        )
        if not hdr_text and not has_data and col_i != code_col_idx:
            continue
        base_hdr = hdr_text or (f"Column_{col_i + 1}" if col_i != code_col_idx else "Code")
        count = seen_hdrs.get(base_hdr.lower(), 0) + 1
        seen_hdrs[base_hdr.lower()] = count
        final_hdr = base_hdr if count == 1 else f"{base_hdr}_{count}"
        col_indices.append(col_i)
        headers.append(final_hdr)

    table_rows: list[list[str]] = []
    for row in rows[header_row_idx + 1 :]:
        out_row: list[str] = []
        non_empty = False
        for col_i in col_indices:
            cell = row[col_i] if col_i < len(row) else _ParsedCell(value="")
            val = str(cell.value or "").strip()
            if col_i == code_col_idx and val:
                norm_id, issue_code = validate_employee_id(cell)
                if issue_code is None and norm_id:
                    val = norm_id
            if val:
                non_empty = True
            out_row.append(val)
        if non_empty:
            table_rows.append(out_row)

    return pd.DataFrame(table_rows, columns=headers)


def load_account_employees(
    account_path: Path | None = None,
    account_dir: Path = ACCOUNT_DATA_DIR,
    target_worksheet: str | None = None,
) -> dict:
    """Load and validate authoritative working employee IDs from Account Excel (no PII logged)."""
    source_path = account_path or select_latest_account_excel(account_dir)
    if source_path.name.startswith("~$"):
        raise ValueError(f"Refusing to load temporary Excel lock file: {source_path.name}")

    try:
        zf_ctx = zipfile.ZipFile(source_path, "r")
    except (zipfile.BadZipFile, OSError) as error:
        raise ValueError(f"Invalid XLSX file '{source_path.name}': {error}") from error

    with zf_ctx as zf:
        info, _, _, _, _ = _parse_account_xlsx_zip(
            zf, source_name=source_path.name, target_worksheet=target_worksheet
        )
    return info


def load_account_employees_from_bytes(
    xlsx_bytes: bytes,
    filename: str = "uploaded_account.xlsx",
    target_worksheet: str | None = None,
) -> dict:
    """Load and validate authoritative Accounting employees from in-memory XLSX bytes."""
    if not xlsx_bytes:
        raise ValueError("Uploaded Accounting Excel file is empty.")
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r")
    except (zipfile.BadZipFile, OSError) as error:
        raise ValueError(f"Invalid XLSX file '{filename}': {error}") from error

    with zf_ctx as zf:
        info, raw_headers, rows, header_row_idx, code_col_idx = _parse_account_xlsx_zip(
            zf, source_name=str(filename or "uploaded_account.xlsx"), target_worksheet=target_worksheet
        )
    info["df_table"] = _build_account_sync_dataframe(
        raw_headers, rows, header_row_idx, code_col_idx
    )
    return info


def sync_account_excel_to_google_sheet(
    gc,
    xlsx_bytes_or_path: bytes | Path | str,
    spreadsheet_id: str = ACCOUNT_SPREADSHEET_ID,
    target_worksheet: str | None = None,
    role: str | None = "admin",
    filename: str = "uploaded_account.xlsx",
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
) -> dict:
    """Admin-only sync of a local/uploaded Accounting Excel workbook to the Accounting Google Sheet."""
    from src.export_builder import assert_not_master_spreadsheet
    from src.formalize_dashboard import assert_admin_role, replace_worksheet_snapshot
    from src.sheets_client import call_with_429_retry

    assert_admin_role(role, "sync Accounting Excel to Accounting Google Sheet")

    sid = str(spreadsheet_id or ACCOUNT_SPREADSHEET_ID or "").strip()
    if not sid:
        raise ValueError("Accounting Google Sheet ID must be configured before syncing.")
    assert_not_master_spreadsheet(sid, master_spreadsheet_id=master_spreadsheet_id)
    if report_spreadsheet_id and sid == str(report_spreadsheet_id).strip():
        raise PermissionError(
            "Refusing to overwrite REPORT_SPREADSHEET_ID during Accounting Google Sheet sync."
        )

    if isinstance(xlsx_bytes_or_path, (bytes, bytearray)):
        account_info = load_account_employees_from_bytes(
            bytes(xlsx_bytes_or_path),
            filename=filename,
            target_worksheet=target_worksheet,
        )
        df_sync = account_info["df_table"]
    else:
        source_path = Path(xlsx_bytes_or_path)
        if source_path.name.startswith("~$"):
            raise ValueError(f"Refusing to load temporary Excel lock file: {source_path.name}")
        try:
            zf_ctx = zipfile.ZipFile(source_path, "r")
        except (zipfile.BadZipFile, OSError) as error:
            raise ValueError(f"Invalid XLSX file '{source_path.name}': {error}") from error
        with zf_ctx as zf:
            account_info, raw_headers, rows, header_row_idx, code_col_idx = _parse_account_xlsx_zip(
                zf, source_name=source_path.name, target_worksheet=target_worksheet
            )
        df_sync = _build_account_sync_dataframe(
            raw_headers, rows, header_row_idx, code_col_idx
        )
        account_info["df_table"] = df_sync

    if df_sync.empty or not account_info.get("working_ids"):
        raise ValueError("Accounting Excel contains no valid employee rows with a 'Code' ID.")

    sh = call_with_429_retry(
        gc.open_by_key,
        sid,
        context=f"open Accounting spreadsheet {sid} for sync",
    )
    ws_title = str(target_worksheet or "").strip()
    if not ws_title:
        try:
            existing_ws = call_with_429_retry(
                sh.worksheets,
                context=f"list worksheets in Accounting spreadsheet {sid}",
            )
            if existing_ws:
                ws_title = str(existing_ws[0].title).strip()
        except Exception:
            ws_title = ""
    if not ws_title:
        ws_title = str(account_info.get("worksheet_name") or "Sheet1").strip() or "Sheet1"

    rep = replace_worksheet_snapshot(sh, ws_title, df_sync)
    return {
        "status": "synced",
        "spreadsheet_id": sid,
        "worksheet_name": ws_title,
        "rows_written": int(rep.get("rows_written", len(df_sync))),
        "valid_employee_count": len(account_info.get("working_ids") or set()),
        "columns": list(df_sync.columns),
        "detected_columns": list(account_info.get("detected_columns") or []),
        "account_info": account_info,
    }


def load_account_employees_from_sheet(
    gc,
    spreadsheet_id: str,
    target_worksheet: str | None = None,
) -> dict:
    """Load and validate authoritative working employee IDs from a Google Sheet (no PII logged)."""
    from src.sheets_client import call_with_429_retry, read_spreadsheet_tabs_with_retry

    meta_resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}?fields=properties.title,sheets.properties.title",
        retry_forever=True,
        context=f"account metadata ({spreadsheet_id})",
    )
    meta_resp.raise_for_status()
    meta_json = meta_resp.json()
    sheet_title = str(meta_json.get("properties", {}).get("title", spreadsheet_id))
    candidate_tabs = [
        str(s["properties"]["title"])
        for s in meta_json.get("sheets", [])
        if isinstance(s, dict) and "properties" in s and "title" in s["properties"]
    ]
    if target_worksheet:
        if target_worksheet not in candidate_tabs:
            raise ValueError(
                f"Worksheet '{target_worksheet}' not found in Account Google Sheet '{sheet_title}'."
            )
        candidate_tabs = [target_worksheet]

    _, tab_dfs = read_spreadsheet_tabs_with_retry(
        gc,
        spreadsheet_id,
        candidate_tabs,
        retry_forever=True,
    )

    selected_tab = None
    selected_df = None
    for tab in candidate_tabs:
        df = tab_dfs.get(tab)
        if df is None or df.empty:
            continue
        col_names = [str(c).strip().lower() for c in df.columns]
        if "code" in col_names:
            selected_tab = tab
            selected_df = df
            break

    if selected_tab is None or selected_df is None:
        raise ValueError(
            f"No worksheet with a 'Code' column found in Account Google Sheet '{sheet_title}'."
        )

    code_col = next(c for c in selected_df.columns if str(c).strip().lower() == "code")
    supporting_cols = _detect_supporting_columns([str(c) for c in selected_df.columns])
    col_names_list = list(selected_df.columns)
    working_ids: set[str] = set()
    records_by_id: dict[str, dict[str, str]] = {}
    issues: list[dict[str, str | int]] = []
    counts = {
        "total_data_rows": 0,
        "valid_id_count": 0,
        "duplicate_count": 0,
        "malformed_count": 0,
        "ambiguous_numeric_count": 0,
        "formula_no_cache_count": 0,
        "blank_row_count": 0,
    }

    for row_idx, (_, df_row) in enumerate(selected_df.iterrows(), start=2):
        raw_val = df_row[code_col]
        counts["total_data_rows"] += 1
        normalized_id, issue_code = validate_employee_id(str(raw_val))

        if issue_code == "BLANK":
            counts["blank_row_count"] += 1
            continue

        if issue_code is not None or normalized_id is None:
            counts["malformed_count"] += 1
            issues.append({
                "excel_row": row_idx,
                "issue_type": issue_code or "MALFORMED_EMPLOYEE_ID",
                "employment_status": "UNKNOWN",
            })
            continue

        if normalized_id in working_ids:
            counts["duplicate_count"] += 1
            issues.append({
                "excel_row": row_idx,
                "issue_type": "DUPLICATE_ACCOUNT_ID",
                "employment_status": "WORKING",
            })
            continue

        working_ids.add(normalized_id)
        counts["valid_id_count"] += 1
        records_by_id[normalized_id] = {
            field: str(df_row[col_names_list[col_i]] or "").strip()
            for field, col_i in supporting_cols.items()
        }

    return {
        "working_ids": working_ids,
        "records_by_id": records_by_id,
        "detected_columns": list(supporting_cols.keys()),
        "df_table": selected_df.copy(),
        "source_file": f"Google Sheet: {sheet_title} ({spreadsheet_id})",
        "worksheet_name": selected_tab,
        "header_row_index": 0,
        "code_column_index": list(selected_df.columns).index(code_col),
        "counts": counts,
        "issues": issues,
    }


def find_code_column(columns) -> str:
    """Return the exact 'Code' column name (case-insensitive) or raise ValueError."""
    for col in columns:
        if str(col).strip().lower() == "code":
            return str(col)
    raise ValueError("Accounting table must contain a 'Code' column.")


def compute_account_diff_summary(
    current_ids: set[str] | list[str] | tuple[str, ...],
    incoming_ids: set[str] | list[str] | tuple[str, ...],
) -> dict:
    """Compute added, removed, and unchanged employee ID sets between current and incoming rosters."""
    cur = {str(x).strip().upper() for x in (current_ids or ()) if str(x).strip()}
    inc = {str(x).strip().upper() for x in (incoming_ids or ()) if str(x).strip()}
    return {
        "added_ids": sorted(inc - cur),
        "removed_ids": sorted(cur - inc),
        "unchanged_count": len(cur & inc),
    }


def upsert_account_employee_row(
    df_table: pd.DataFrame,
    employee_row: dict[str, object],
) -> tuple[pd.DataFrame, str]:
    """Create or update a single employee row in the Accounting DataFrame by normalized Code."""
    if df_table is None:
        raise ValueError("df_table must be a DataFrame.")
    df = df_table.copy()
    code_col = find_code_column(df.columns)

    raw_code = employee_row.get(code_col)
    if raw_code is None:
        for k, v in employee_row.items():
            if str(k).strip().lower() == "code":
                raw_code = v
                break
    norm_code, issue_code = validate_employee_id(str(raw_code or ""))
    if issue_code is not None or norm_code is None:
        raise ValueError(f"Invalid employee Code {raw_code!r} ({issue_code}).")

    clean_row: dict[str, str] = {}
    for col in df.columns:
        if col == code_col:
            clean_row[col] = norm_code
        else:
            val = employee_row.get(col, "")
            clean_row[col] = "" if val is None else str(val).strip()

    existing_norm = df[code_col].fillna("").astype(str).apply(
        lambda v: (validate_employee_id(v)[0] or "").upper()
    )
    match_indices = df.index[existing_norm == norm_code].tolist()
    if match_indices:
        target_idx = match_indices[0]
        for col, val in clean_row.items():
            df.at[target_idx, col] = val
        return df.reset_index(drop=True), "updated"

    new_df = pd.DataFrame([clean_row], columns=list(df.columns))
    return pd.concat([df, new_df], ignore_index=True), "created"


def parse_pasted_employee_codes(raw_text: str) -> list[str]:
    """Parse pasted employee codes (space, newline, tab, comma, or semicolon separated) into unique uppercase IDs."""
    import re

    text = str(raw_text or "").strip()
    if not text:
        return []
    # Normalize accidental spaces around hyphens/underscores (e.g. "G4B- 1920" -> "G4B-1920")
    normalized = re.sub(r"\s*-\s*", "-", text)
    tokens = re.split(r"[\s,;]+", normalized)
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        cleaned = tok.strip().upper()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    return result


def delete_account_employee_rows(
    df_table: pd.DataFrame,
    employee_codes: list[str] | tuple[str, ...] | set[str],
) -> tuple[pd.DataFrame, int]:
    """Delete employee rows whose normalized Code is in employee_codes."""
    if df_table is None:
        raise ValueError("df_table must be a DataFrame.")
    df = df_table.copy()
    code_col = find_code_column(df.columns)

    targets = {
        (validate_employee_id(str(c))[0] or str(c).strip().upper())
        for c in (employee_codes or ())
        if str(c).strip()
    }
    if not targets:
        return df.reset_index(drop=True), 0

    existing_norm = df[code_col].fillna("").astype(str).apply(
        lambda v: (validate_employee_id(v)[0] or "").upper()
    )
    keep_mask = ~existing_norm.isin(targets)
    deleted_count = int((~keep_mask).sum())
    return df.loc[keep_mask].reset_index(drop=True), deleted_count


def sync_account_dataframe_to_google_sheet(
    gc,
    df_table: pd.DataFrame,
    *,
    spreadsheet_id: str = ACCOUNT_SPREADSHEET_ID,
    target_worksheet: str | None = None,
    role: str | None = "admin",
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
) -> dict:
    """Admin-only sync of a validated Accounting DataFrame to the Accounting Google Sheet."""
    from src.export_builder import assert_not_master_spreadsheet
    from src.formalize_dashboard import assert_admin_role, replace_worksheet_snapshot
    from src.sheets_client import call_with_429_retry

    assert_admin_role(role, "sync Accounting employees to Google Sheet")

    sid = str(spreadsheet_id or ACCOUNT_SPREADSHEET_ID or "").strip()
    if not sid:
        raise ValueError("Accounting Google Sheet ID must be configured before syncing.")
    assert_not_master_spreadsheet(sid, master_spreadsheet_id=master_spreadsheet_id)
    if report_spreadsheet_id and sid == str(report_spreadsheet_id).strip():
        raise PermissionError(
            "Refusing to overwrite REPORT_SPREADSHEET_ID during Accounting Google Sheet sync."
        )

    if df_table is None or df_table.empty:
        raise ValueError("Accounting DataFrame is empty; refusing to overwrite Accounting Google Sheet.")

    df_sync = df_table.copy().fillna("").astype(str)
    code_col = find_code_column(df_sync.columns)
    valid_ids: set[str] = set()
    for raw_val in df_sync[code_col].tolist():
        norm_id, err = validate_employee_id(raw_val)
        if err is None and norm_id is not None:
            valid_ids.add(norm_id)
    if not valid_ids:
        raise ValueError("Accounting DataFrame contains no valid employee rows with a 'Code' ID.")

    sh = call_with_429_retry(
        gc.open_by_key,
        sid,
        context=f"open Accounting spreadsheet {sid} for sync",
    )
    ws_title = str(target_worksheet or "").strip()
    if not ws_title:
        try:
            existing_ws = call_with_429_retry(
                sh.worksheets,
                context=f"list worksheets in Accounting spreadsheet {sid}",
            )
            if existing_ws:
                ws_title = str(existing_ws[0].title).strip()
        except Exception:
            ws_title = ""
    if not ws_title:
        ws_title = "Sheet1"

    rep = replace_worksheet_snapshot(sh, ws_title, df_sync)
    return {
        "status": "synced",
        "spreadsheet_id": sid,
        "worksheet_name": ws_title,
        "rows_written": int(rep.get("rows_written", len(df_sync))),
        "valid_employee_count": len(valid_ids),
        "columns": list(df_sync.columns),
    }


def sync_account_from_source_google_sheet(
    gc,
    source_spreadsheet_id_or_url: str,
    *,
    source_worksheet: str | None = None,
    target_spreadsheet_id: str = ACCOUNT_SPREADSHEET_ID,
    target_worksheet: str | None = None,
    role: str | None = "admin",
    master_spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
) -> dict:
    """Admin-only sync from another Google Sheet into the authoritative Accounting Google Sheet."""
    from src.formalize_dashboard import assert_admin_role
    from src.overview_collect_export import parse_spreadsheet_id

    assert_admin_role(role, "sync Accounting employees from source Google Sheet")
    source_sid = parse_spreadsheet_id(source_spreadsheet_id_or_url)
    loaded = load_account_employees_from_sheet(
        gc=gc,
        spreadsheet_id=source_sid,
        target_worksheet=source_worksheet or None,
    )
    sync_res = sync_account_dataframe_to_google_sheet(
        gc=gc,
        df_table=loaded["df_table"],
        spreadsheet_id=target_spreadsheet_id,
        target_worksheet=target_worksheet,
        role=role,
        master_spreadsheet_id=master_spreadsheet_id,
        report_spreadsheet_id=report_spreadsheet_id,
    )
    sync_res["source_spreadsheet_id"] = source_sid
    sync_res["source_worksheet"] = loaded["worksheet_name"]
    sync_res["account_info"] = loaded
    return sync_res


def list_source_spreadsheet_worksheets(gc, spreadsheet_id: str) -> list[str]:
    """Read-only list of worksheet tab titles for a source Google Sheet (safe for any readable sheet)."""
    from src.sheets_client import call_with_429_retry

    sid = str(spreadsheet_id or "").strip()
    if not sid:
        raise ValueError("Source spreadsheet ID is required.")
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{sid}?fields=sheets.properties.title",
        context=f"list source worksheets ({sid})",
    )
    resp.raise_for_status()
    return [
        str(s["properties"]["title"])
        for s in (resp.json().get("sheets") or [])
        if isinstance(s, dict) and isinstance(s.get("properties"), dict) and s["properties"].get("title")
    ]


def _col_idx_to_a1(idx_0based: int) -> str:
    letters: list[str] = []
    n = int(idx_0based) + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def read_raw_source_worksheet_values(
    gc,
    spreadsheet_id: str,
    worksheet_name: str,
) -> list[list[str]]:
    """Read raw 2D grid values from a source Google Sheet tab (read-only)."""
    from urllib.parse import quote

    from src.sheets_client import call_with_429_retry

    sid = str(spreadsheet_id or "").strip()
    ws_name = str(worksheet_name or "").strip()
    if not sid or not ws_name:
        raise ValueError("Both source spreadsheet_id and worksheet_name are required.")
    range_encoded = quote(f"'{ws_name}'!A:ZZ", safe="")
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/{range_encoded}",
        context=f"read raw source values ({sid} / {ws_name})",
    )
    resp.raise_for_status()
    return [
        ["" if cell is None else str(cell) for cell in row]
        for row in (resp.json().get("values") or [])
    ]


def detect_header_row_index(raw_values: list[list[str]], max_scan_rows: int = 10) -> int:
    """Return 1-based header row index where 'Code' appears (defaults to 1 if not found)."""
    limit = min(len(raw_values), max_scan_rows)
    for idx in range(limit):
        row = raw_values[idx]
        if any(str(cell or "").strip().lower() == "code" for cell in row):
            return idx + 1
    return 1


def build_source_preview_dataframe(
    raw_values: list[list[str]],
    header_row_1based: int = 1,
) -> pd.DataFrame:
    """Build a DataFrame from raw 2D sheet values with column-letter prefixed unique headers (e.g. 'C: Code', 'F: (Col F)')."""
    if not raw_values:
        return pd.DataFrame()
    hdr_idx = max(0, min(int(header_row_1based) - 1, len(raw_values) - 1))
    data_rows = raw_values[hdr_idx + 1 :]
    max_cols = max([len(raw_values[hdr_idx])] + [len(r) for r in data_rows]) if (data_rows or raw_values[hdr_idx]) else 0
    if max_cols == 0:
        return pd.DataFrame()

    hdr_row = raw_values[hdr_idx]
    col_labels: list[str] = []
    for c_idx in range(max_cols):
        col_letter = _col_idx_to_a1(c_idx)
        raw_hdr = str(hdr_row[c_idx]).strip() if c_idx < len(hdr_row) else ""
        label = f"{col_letter}: {raw_hdr}" if raw_hdr else f"{col_letter}: (Col {col_letter})"
        col_labels.append(label)

    padded_rows = [
        (list(r) + [""] * (max_cols - len(r)))[:max_cols]
        for r in data_rows
    ]
    return pd.DataFrame(padded_rows, columns=col_labels)


def map_and_merge_account_dataframe(
    df_source: pd.DataFrame,
    column_mapping: dict[str, str],
    *,
    df_existing: pd.DataFrame | None = None,
    target_columns: list[str] | None = None,
    merge_mode: str = "upsert",
) -> tuple[pd.DataFrame, dict[str, object]]:
    """Map source columns to target Accounting columns and either upsert into df_existing or replace."""
    if df_source is None or df_source.empty:
        raise ValueError("Source DataFrame is empty.")

    if target_columns:
        out_cols = list(target_columns)
    elif isinstance(df_existing, pd.DataFrame) and not df_existing.empty:
        out_cols = list(df_existing.columns)
    else:
        out_cols = list(column_mapping.keys())

    code_col = find_code_column(out_cols)
    src_code_col = str(column_mapping.get(code_col, "") or "").strip()
    if not src_code_col or src_code_col not in df_source.columns:
        raise ValueError(f"You must map a source column to '{code_col}'.")

    active_map = {
        t_col: str(s_col).strip()
        for t_col, s_col in column_mapping.items()
        if t_col in out_cols and str(s_col or "").strip() in df_source.columns
    }

    incoming_by_code: dict[str, dict[str, str]] = {}
    skipped_invalid = 0
    for row in df_source.to_dict("records"):
        raw_code = str(row.get(src_code_col, "") or "").strip()
        norm_code, err = validate_employee_id(raw_code)
        if err is not None or norm_code is None:
            if raw_code:
                skipped_invalid += 1
            continue
        rec: dict[str, str] = {code_col: norm_code}
        for t_col, s_col in active_map.items():
            if t_col == code_col:
                continue
            val = row.get(s_col, "")
            rec[t_col] = "" if val is None else str(val).strip()
        incoming_by_code[norm_code] = rec

    if not incoming_by_code:
        raise ValueError("No valid employee Code rows found in the mapped source column.")

    existing_ids: set[str] = set()
    if isinstance(df_existing, pd.DataFrame) and not df_existing.empty:
        ex_code_col = find_code_column(df_existing.columns)
        for v in df_existing[ex_code_col].fillna("").astype(str).tolist():
            nid, err = validate_employee_id(v)
            if err is None and nid is not None:
                existing_ids.add(nid)

    if merge_mode == "upsert" and isinstance(df_existing, pd.DataFrame) and not df_existing.empty:
        df_out = df_existing.copy()
        for col in out_cols:
            if col not in df_out.columns:
                df_out[col] = ""
        df_out = df_out[out_cols].fillna("").astype(str)

        existing_norm = df_out[code_col].apply(lambda v: (validate_employee_id(v)[0] or "").upper())
        idx_by_code: dict[str, int] = {}
        for i, code_val in enumerate(existing_norm.tolist()):
            if code_val and code_val not in idx_by_code:
                idx_by_code[code_val] = i

        updated_count = 0
        added_rows: list[dict[str, str]] = []
        for norm_code, inc_rec in incoming_by_code.items():
            if norm_code in idx_by_code:
                row_i = idx_by_code[norm_code]
                changed = False
                for t_col, new_val in inc_rec.items():
                    if t_col == code_col:
                        continue
                    if new_val and str(df_out.at[row_i, t_col]).strip() != new_val:
                        df_out.at[row_i, t_col] = new_val
                        changed = True
                if changed:
                    updated_count += 1
            else:
                new_row = {col: inc_rec.get(col, "") for col in out_cols}
                new_row[code_col] = norm_code
                added_rows.append(new_row)

        if added_rows:
            df_out = pd.concat(
                [df_out, pd.DataFrame(added_rows, columns=out_cols)],
                ignore_index=True,
            )

        summary = {
            "mode": "upsert",
            "incoming_valid": len(incoming_by_code),
            "skipped_invalid": skipped_invalid,
            "updated_existing": updated_count,
            "added_new": len(added_rows),
            "removed": 0,
            "total_output_rows": len(df_out),
        }
        return df_out.reset_index(drop=True), summary

    # Replace mode
    out_rows = [
        {col: inc_rec.get(col, "") for col in out_cols}
        for inc_rec in incoming_by_code.values()
    ]
    df_out = pd.DataFrame(out_rows, columns=out_cols)
    incoming_ids = set(incoming_by_code.keys())
    summary = {
        "mode": "replace",
        "incoming_valid": len(incoming_ids),
        "skipped_invalid": skipped_invalid,
        "updated_existing": len(incoming_ids & existing_ids),
        "added_new": len(incoming_ids - existing_ids),
        "removed": len(existing_ids - incoming_ids),
        "total_output_rows": len(df_out),
    }
    return df_out.reset_index(drop=True), summary
