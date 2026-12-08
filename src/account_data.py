"""Authoritative Account Excel loader, ID integrity validator, and employment classifier."""

from dataclasses import dataclass
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

from src.config import ACCOUNT_DATA_DIR

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS = {"main": _MAIN_NS}

_VALID_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_EXCEL_ERROR_TOKENS = {
    "#N/A",
    "#VALUE!",
    "#REF!",
    "#DIV/0!",
    "#NAME?",
    "#NUM!",
    "#NULL!",
    "#GETTING_DATA",
}


@dataclass(frozen=True)
class _ParsedCell:
    value: str
    is_formula_no_cache: bool = False
    is_ambiguous_numeric: bool = False
    is_error_cell: bool = False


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


def validate_employee_id(
    raw_value: str | _ParsedCell | None,
) -> tuple[str | None, str | None]:
    """Validate and normalize an employee ID without guessing malformed/ambiguous values."""
    if isinstance(raw_value, _ParsedCell):
        if raw_value.is_formula_no_cache:
            return None, "FORMULA_NO_CACHE"
        if raw_value.is_error_cell:
            return None, "MALFORMED_EMPLOYEE_ID"
        if raw_value.is_ambiguous_numeric:
            return None, "AMBIGUOUS_NUMERIC_ID"
        text = raw_value.value
    else:
        text = "" if raw_value is None else str(raw_value)

    cleaned = text.strip()
    if not cleaned:
        return None, "BLANK"

    upper = cleaned.upper()
    if upper in _EXCEL_ERROR_TOKENS or upper in {"NAN", "NONE", "NULL", "INVALID ID"}:
        return None, "MALFORMED_EMPLOYEE_ID"

    if "e" in cleaned.lower() and re.fullmatch(r"[+-]?\d+(?:\.\d+)?[eE][+-]?\d+", cleaned):
        return None, "AMBIGUOUS_NUMERIC_ID"

    if "." in cleaned:
        return None, "AMBIGUOUS_NUMERIC_ID"

    if not _VALID_ID_PATTERN.fullmatch(upper):
        return None, "MALFORMED_EMPLOYEE_ID"

    return upper, None


def classify_employment_status(
    employee_id: str | _ParsedCell | None,
    working_ids: set[str],
) -> str:
    """Classify an employee ID as WORKING, NOT_WORKING, or UNKNOWN."""
    normalized_id, issue_code = validate_employee_id(employee_id)
    if issue_code is not None or normalized_id is None:
        return "UNKNOWN"
    return "WORKING" if normalized_id in working_ids else "NOT_WORKING"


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
    """Detect optional supporting Accounting columns (name, team, resign_date) without failing if absent."""
    detected: dict[str, int] = {}
    for idx, raw_hdr in enumerate(headers):
        norm = str(raw_hdr or "").strip().lower().replace("_", " ")
        if not norm:
            continue
        if "name" not in detected and norm in {
            "name",
            "name eng",
            "english name",
            "full name",
            "employee name",
            "name (eng)",
        }:
            detected["name"] = idx
        elif "team" not in detected and norm in {"team", "department", "dept"}:
            detected["team"] = idx
        elif "resign_date" not in detected and norm in {
            "resign date",
            "resigned date",
            "resignation date",
            "stop date",
        }:
            detected["resign_date"] = idx
    return detected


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
        sheet_name, header_row_idx, code_col_idx, rows = _find_code_worksheet_and_header(
            zf, target_worksheet=target_worksheet
        )

    supporting_cols = _detect_supporting_columns(
        [c.value for c in rows[header_row_idx]] if header_row_idx < len(rows) else []
    )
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

    return {
        "working_ids": working_ids,
        "records_by_id": records_by_id,
        "detected_columns": list(supporting_cols.keys()),
        "source_file": source_path.name,
        "worksheet_name": sheet_name,
        "header_row_index": header_row_idx,
        "code_column_index": code_col_idx,
        "counts": counts,
        "issues": issues,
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
        "source_file": f"Google Sheet: {sheet_title} ({spreadsheet_id})",
        "worksheet_name": selected_tab,
        "header_row_index": 0,
        "code_column_index": list(selected_df.columns).index(code_col),
        "counts": counts,
        "issues": issues,
    }
