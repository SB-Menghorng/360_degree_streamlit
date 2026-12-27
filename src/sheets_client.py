"""Google Sheets & Drive client helpers (OAuth, read, write, retry, ID resolution)."""

import hashlib
import json
from pathlib import Path
import re
import time
from typing import Callable
from urllib.parse import quote

from google.auth.exceptions import RefreshError
import gspread
import pandas as pd

from src.config import (
    AUTHORIZED_USER_FILE,
    CREDENTIALS_FILE,
    REPORT_WORKSHEET_NAMES,
    SERVICE_ACCOUNT_FILE,
    TEAM_SPREADSHEET_PREFIX,
    UPLOAD_BATCH_SIZE,
)
from src.core.identifiers import (
    NON_WORKING_STATUS_VALUES as _NON_WORKING_ROSTER_STATUSES,
)
from src.core.identifiers import (
    is_broken_formula_text,
    is_template_or_empty_evaluation_row,
    normalize_person_name,
    normalize_relationship_type,
    validate_employee_id,
    validate_name_against_roster,
)
from src.core.sheets_utils import (
    assert_not_protected_system_spreadsheet as _assert_not_protected_system_spreadsheet,
)
from src.core.sheets_utils import (
    col_index_to_letter as _col_index_to_letter,
)


def _normalize_service_account_info(sa_info: dict) -> dict:
    """Normalize private_key PEM formatting in case Secrets UI mangled newlines or spaces."""
    normalized = dict(sa_info)
    pk = normalized.get("private_key")
    if isinstance(pk, str):
        cleaned = pk.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\r\n", "\n").strip()
        begin_marker = "-----BEGIN PRIVATE KEY-----"
        end_marker = "-----END PRIVATE KEY-----"
        if begin_marker in cleaned and end_marker in cleaned:
            inner = cleaned.split(begin_marker, 1)[1].split(end_marker, 1)[0]
            b64_body = re.sub(r"\s+", "", inner)
            wrapped = "\n".join(b64_body[i : i + 64] for i in range(0, len(b64_body), 64))
            cleaned = f"{begin_marker}\n{wrapped}\n{end_marker}\n"
        normalized["private_key"] = cleaned
    return normalized


def _get_streamlit_service_account_info() -> dict | None:
    """Return service account dict from st.secrets (GCP_SERVICE_ACCOUNT_HEX or gcp_service_account)."""
    try:
        import streamlit as st

        if "GCP_SERVICE_ACCOUNT_HEX" in st.secrets:
            raw_hex = re.sub(r"\s+", "", str(st.secrets["GCP_SERVICE_ACCOUNT_HEX"]))
            if raw_hex:
                decoded = json.loads(bytes.fromhex(raw_hex).decode("utf-8"))
                return _normalize_service_account_info(dict(decoded))

        if "gcp_service_account" in st.secrets:
            return _normalize_service_account_info(dict(st.secrets["gcp_service_account"]))
    except Exception:
        return None
    return None


def get_authenticated_gspread_client(
    credentials_file: Path = CREDENTIALS_FILE,
    authorized_user_file: Path = AUTHORIZED_USER_FILE,
    service_account_file: Path = SERVICE_ACCOUNT_FILE,
) -> gspread.Client:
    """Initialize gspread client via Streamlit Secrets Service Account, local SA JSON, or OAuth2."""
    sa_info = _get_streamlit_service_account_info()
    if sa_info:
        try:
            return gspread.service_account_from_dict(sa_info)
        except Exception as error:
            pk = str(sa_info.get("private_key", ""))
            key_id_prefix = str(sa_info.get("private_key_id", ""))[:8]
            has_begin = "-----BEGIN PRIVATE KEY-----" in pk
            has_end = "-----END PRIVATE KEY-----" in pk
            b64_len = 0
            non_b64 = 0
            if has_begin and has_end:
                inner = pk.split("-----BEGIN PRIVATE KEY-----", 1)[1].split("-----END PRIVATE KEY-----", 1)[0]
                b64 = re.sub(r"\s+", "", inner)
                b64_len = len(b64)
                non_b64 = len(re.sub(r"[A-Za-z0-9+/=]", "", b64))
            raise RuntimeError(
                f"Service Account authentication failed ({type(error).__name__}). "
                f"Diagnostics: key_id={key_id_prefix}, pk_len={len(pk)}, has_begin={has_begin}, "
                f"has_end={has_end}, b64_len={b64_len}, b64_mod4={b64_len % 4}, non_b64={non_b64}."
            ) from error

    if service_account_file and service_account_file.exists():
        return gspread.service_account(filename=str(service_account_file))

    try:
        gc = gspread.oauth(
            credentials_filename=str(credentials_file),
            authorized_user_filename=str(authorized_user_file),
        )
        gc.list_spreadsheet_files()
        print("Successfully authenticated with existing token!")
        return gc
    except RefreshError as error:
        print(f"Token expired or revoked: {error}")
        if authorized_user_file.exists():
            authorized_user_file.unlink()
            print(f"Deleted old token file: {authorized_user_file.resolve()}")
        print("Triggering new OAuth authentication flow...")
        gc = gspread.oauth(
            credentials_filename=str(credentials_file),
            authorized_user_filename=str(authorized_user_file),
        )
        print("Successfully re-authenticated and saved new token!")
        return gc


def get_worksheet_details(spreadsheet: gspread.Spreadsheet) -> pd.DataFrame:
    """Collect worksheet names and IDs from a Google Spreadsheet."""
    worksheet_data = [
        {"Worksheet Name": ws.title, "Worksheet ID": ws.id}
        for ws in spreadsheet.worksheets()
    ]
    return pd.DataFrame(worksheet_data, columns=["Worksheet Name", "Worksheet ID"])


def read_source(
    work_sheet_id: int | str,
    spreadsheet_obj: gspread.Spreadsheet,
) -> pd.DataFrame:
    """Retrieve a worksheet by ID and return its contents as a DataFrame."""
    worksheet = spreadsheet_obj.get_worksheet_by_id(work_sheet_id)
    if worksheet is None:
        raise ValueError(
            f"Worksheet ID {work_sheet_id} not found in the target spreadsheet."
        )

    data = worksheet.get_all_values()
    if not data:
        return pd.DataFrame()

    header_row = data[0]
    row_values = data[1:]
    return pd.DataFrame(row_values, columns=header_row)


_TRANSIENT_5XX_CODES = (500, 502, 503, 504)


def _is_429_error(error: Exception) -> bool:
    """Return True if an exception represents an HTTP 429 rate-limit / quota error."""
    response = getattr(error, "response", None)
    if getattr(response, "status_code", None) == 429:
        return True
    err_str = str(error)
    return "429" in err_str or "quota exceeded" in err_str.lower()


def _is_transient_5xx_error(error: Exception) -> bool:
    """Return True if an exception represents a transient Google 5xx server error."""
    response = getattr(error, "response", None)
    if getattr(response, "status_code", None) in _TRANSIENT_5XX_CODES:
        return True
    err_str = str(error)
    return any(f"[{code}]" in err_str for code in _TRANSIENT_5XX_CODES)


def call_with_429_retry(
    fn,
    *args,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
    context: str = "",
    **kwargs,
):
    """Execute a Google Sheets/Drive API call with exponential backoff on HTTP 429 and transient 5xx errors."""
    attempt = 0
    transient_5xx_attempts = 0
    max_5xx_retries = 5
    ctx_label = f" ({context})" if context else ""
    while True:
        can_retry_429 = retry_forever or max_retries is None or attempt < max_retries - 1
        try:
            result = fn(*args, **kwargs)
        except Exception as error:
            if _is_429_error(error) and can_retry_429:
                wait_s = min(max_wait, initial_wait * (2 ** min(attempt, 4)))
                print(
                    f"429 rate limit{ctx_label} (attempt {attempt + 1}). Sleeping {wait_s:.1f}s..."
                )
                time.sleep(wait_s)
                attempt += 1
                continue
            if _is_transient_5xx_error(error) and transient_5xx_attempts < max_5xx_retries:
                wait_s = min(max_wait, initial_wait * (2 ** min(transient_5xx_attempts, 4)))
                print(
                    f"Transient 5xx error{ctx_label} (retry {transient_5xx_attempts + 1}/{max_5xx_retries}). Sleeping {wait_s:.1f}s..."
                )
                time.sleep(wait_s)
                transient_5xx_attempts += 1
                continue
            raise

        status_code = getattr(result, "status_code", None)
        if status_code == 429:
            if can_retry_429:
                wait_s = min(max_wait, initial_wait * (2 ** min(attempt, 4)))
                print(
                    f"429 rate limit{ctx_label} (attempt {attempt + 1}). Sleeping {wait_s:.1f}s..."
                )
                time.sleep(wait_s)
                attempt += 1
                continue
            raise RuntimeError(
                f"Exceeded max retries (429) for Google Sheets API call{ctx_label}."
            )
        if status_code in _TRANSIENT_5XX_CODES and transient_5xx_attempts < max_5xx_retries:
            wait_s = min(max_wait, initial_wait * (2 ** min(transient_5xx_attempts, 4)))
            print(
                f"Transient {status_code} response{ctx_label} (retry {transient_5xx_attempts + 1}/{max_5xx_retries}). Sleeping {wait_s:.1f}s..."
            )
            time.sleep(wait_s)
            transient_5xx_attempts += 1
            continue
        return result


def _dataframe_to_sheet_rows(df: pd.DataFrame) -> list[list[str]]:
    """Convert DataFrame rows to string lists, replacing NaN/None with empty strings."""
    rows = []
    for row in df.itertuples(index=False, name=None):
        rows.append([
            str(val)
            if val is not None and not (isinstance(val, float) and pd.isna(val))
            else ""
            for val in row
        ])
    return [df.columns.values.tolist()] + rows


def upload_dataframe_to_sheet(
    gc: gspread.Client,
    spreadsheet_id: str,
    worksheet_name: str,
    df: pd.DataFrame,
) -> None:
    """Connect to a Google Spreadsheet and write a DataFrame to the named worksheet."""
    print(f"Connecting to spreadsheet ID: {spreadsheet_id}...")
    sh = None
    for attempt in range(3):
        try:
            sh = gc.open_by_key(spreadsheet_id)
            print("Connected successfully!")
            break
        except Exception as error:
            print(f"Connection attempt {attempt + 1} failed: {error}")
            time.sleep(3)

    if sh is None:
        raise ConnectionError("Failed to connect to Google Sheets after 3 attempts.")

    try:
        worksheet = sh.worksheet(worksheet_name)
        print(f"Found existing worksheet: '{worksheet_name}'")
    except gspread.exceptions.WorksheetNotFound:
        worksheet = sh.add_worksheet(
            title=worksheet_name,
            rows=len(df) + 10,
            cols=len(df.columns),
        )
        print(f"Created new worksheet: '{worksheet_name}'")

    worksheet.clear()
    data_to_write = _dataframe_to_sheet_rows(df)
    worksheet.update(data_to_write)
    print(f"Successfully uploaded {len(df)} rows to the '{worksheet_name}' worksheet!")


def update_worksheet_data(worksheet: gspread.Worksheet, df: pd.DataFrame) -> None:
    """Replace worksheet content with the supplied DataFrame, resizing if needed."""
    required_rows = max(len(df) + 1, 1)
    required_cols = max(len(df.columns), 1)

    if worksheet.row_count < required_rows:
        worksheet.add_rows(required_rows - worksheet.row_count)
    if worksheet.col_count < required_cols:
        worksheet.add_cols(required_cols - worksheet.col_count)

    worksheet.clear()
    data_values = [
        ["" if pd.isna(value) else str(value) for value in row]
        for row in df.itertuples(index=False, name=None)
    ]
    data_to_write = [df.columns.tolist()] + data_values
    worksheet.update(values=data_to_write, range_name="A1")


def push_summary_to_target(
    target_sheet_obj: gspread.Spreadsheet,
    worksheet_name: str,
    df: pd.DataFrame,
) -> None:
    """Write a summary DataFrame to a worksheet in an open Spreadsheet."""
    try:
        ws = target_sheet_obj.worksheet(worksheet_name)
        print(f"Found existing worksheet: '{worksheet_name}'")
    except gspread.exceptions.WorksheetNotFound:
        ws = target_sheet_obj.add_worksheet(
            title=worksheet_name,
            rows=max(len(df) + 1, 10),
            cols=max(len(df.columns), 1),
        )
        print(f"Created new worksheet: '{worksheet_name}'")

    data_to_write = [df.columns.tolist()] + df.astype(str).values.tolist()
    ws.clear()
    ws.update(values=data_to_write, range_name="A1")
    print(f"Successfully uploaded {len(df)} rows to the '{worksheet_name}' worksheet!")


def extract_sheet_id(link_or_title: str | None) -> str | None:
    """Extract a Google Spreadsheet ID from a URL."""
    if not link_or_title:
        return None
    match = re.search(r"/d/([a-zA-Z0-9-_]+)", str(link_or_title))
    return match.group(1) if match else None


def resolve_spreadsheet_id(
    row: dict | pd.Series,
    gc: gspread.Client,
    registry: dict,
) -> str | None:
    """Resolve spreadsheet ID from row link, local registry, or Drive title lookup."""
    team_name = str(row.get("team_name", "")).strip()
    link_val = str(row.get("google_sheet_link", "")).strip()
    title_val = str(row.get("spreadsheet_title", "")).strip()

    sheet_id = extract_sheet_id(link_val)
    if sheet_id:
        return sheet_id

    if team_name in registry and registry[team_name].get("spreadsheet_id"):
        return registry[team_name]["spreadsheet_id"]

    query_title = title_val or link_val
    if query_title:
        sh = gc.open(query_title)
        return sh.id
    return None


def _values_to_dataframe(values: list[list]) -> pd.DataFrame:
    """Convert raw Sheets API 2D values array into a normalized DataFrame."""
    if not values:
        return pd.DataFrame()
    headers = [str(c).strip() for c in values[0]]
    max_len = len(headers)
    normalized_rows = [
        (r + [""] * (max_len - len(r)))[:max_len] for r in values[1:]
    ]
    return pd.DataFrame(normalized_rows, columns=headers)


def read_worksheet_values_with_retry(
    gc: gspread.Client,
    spreadsheet_id: str,
    tab_name: str,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> pd.DataFrame:
    """Read A:ZZ values using 1 Sheets API read call with exponential backoff on 429."""
    range_name = f"'{tab_name}'!A:ZZ"
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_name}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read '{tab_name}' ({spreadsheet_id})",
    )
    resp.raise_for_status()
    return _values_to_dataframe(resp.json().get("values", []))


def read_spreadsheet_tabs_with_retry(
    gc: gspread.Client,
    spreadsheet_id: str,
    tab_names: tuple[str, ...] | list[str],
    max_retries: int | None = None,
    retry_forever: bool = True,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> tuple[set[str], dict[str, pd.DataFrame]]:
    """Fetch worksheet titles and requested tab DataFrames in at most 2 API calls with 429 retry."""
    meta_resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}?fields=sheets.properties.title",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"metadata ({spreadsheet_id})",
    )
    meta_resp.raise_for_status()
    sheets_meta = meta_resp.json().get("sheets", [])
    tab_titles = {
        str(s["properties"]["title"])
        for s in sheets_meta
        if isinstance(s, dict) and "properties" in s and "title" in s["properties"]
    }

    present_tabs = [t for t in tab_names if t in tab_titles]
    if not present_tabs:
        return tab_titles, {}

    ranges_params = []
    for tab in present_tabs:
        range_str = f"'{tab}'!A:ZZ"
        ranges_params.append(f"ranges={quote(range_str, safe='')}")
    batch_url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchGet?"
        + "&".join(ranges_params)
    )
    batch_resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        batch_url,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"batchGet ({spreadsheet_id})",
    )
    batch_resp.raise_for_status()
    value_ranges = batch_resp.json().get("valueRanges", [])

    tab_dfs: dict[str, pd.DataFrame] = {}
    for idx, tab in enumerate(present_tabs):
        values = value_ranges[idx].get("values", []) if idx < len(value_ranges) else []
        tab_dfs[tab] = _values_to_dataframe(values)
    return tab_titles, tab_dfs


def upload_dataframe_batched(
    sh: gspread.Spreadsheet,
    worksheet_name: str,
    df: pd.DataFrame,
    batch_size: int = UPLOAD_BATCH_SIZE,
) -> None:
    """Upload a large DataFrame in batches with 429 retry protection."""
    try:
        ws = sh.worksheet(worksheet_name)
    except gspread.exceptions.WorksheetNotFound:
        rows_needed = max(len(df) + 20, 100)
        cols_needed = max(len(df.columns) + 5, 20)
        ws = sh.add_worksheet(title=worksheet_name, rows=rows_needed, cols=cols_needed)

    df_to_upload = df.copy()
    df_to_upload.columns = [str(c) for c in df_to_upload.columns]
    df_to_upload = df_to_upload.fillna("")
    for col in df_to_upload.columns:
        df_to_upload[col] = df_to_upload[col].apply(
            lambda v: ""
            if str(v).strip().lower() in ("nan", "none", "<na>")
            else str(v)
        )

    required_rows = max(len(df_to_upload) + 1, 2)
    required_cols = max(len(df_to_upload.columns), 1)
    if ws.row_count < required_rows:
        ws.add_rows(required_rows - ws.row_count)
    if ws.col_count < required_cols:
        ws.add_cols(required_cols - ws.col_count)

    call_with_429_retry(ws.clear)
    time.sleep(1.0)

    headers = [df_to_upload.columns.tolist()]
    call_with_429_retry(
        ws.update,
        values=headers,
        range_name="A1",
        value_input_option="USER_ENTERED",
    )

    data_rows = df_to_upload.values.tolist()
    total_rows = len(data_rows)
    for start_idx in range(0, total_rows, batch_size):
        end_idx = min(start_idx + batch_size, total_rows)
        chunk = data_rows[start_idx:end_idx]
        start_row = start_idx + 2
        call_with_429_retry(
            ws.update,
            values=chunk,
            range_name=f"A{start_row}",
            value_input_option="USER_ENTERED",
        )
        time.sleep(1.2)


def _normalize_row_width(row: list, width: int) -> list[str]:
    vals = ["" if v is None else str(v) for v in row]
    if len(vals) < width:
        vals.extend([""] * (width - len(vals)))
    return vals[:width]


def append_dataframe_to_worksheet(
    sh: gspread.Spreadsheet,
    worksheet_name: str,
    df: pd.DataFrame,
    run_id: str | None = None,
    batch_size: int = UPLOAD_BATCH_SIZE,
) -> dict:
    """Append DataFrame rows to a worksheet without overwriting history, guarding against duplicate run_ids."""
    try:
        ws = call_with_429_retry(sh.worksheet, worksheet_name)
    except gspread.exceptions.WorksheetNotFound:
        ws = call_with_429_retry(
            sh.add_worksheet,
            title=worksheet_name,
            rows=max(len(df) + 20, 100),
            cols=max(len(df.columns) + 2, 15),
        )

    existing_values = call_with_429_retry(ws.get_all_values)
    data_rows = _dataframe_to_sheet_rows(df)[1:]
    headers = [str(c) for c in df.columns.tolist()]

    is_empty_sheet = (
        not existing_values
        or not any(str(cell).strip() for cell in existing_values[0])
    )
    if is_empty_sheet:
        required_rows = max(len(data_rows) + 1, 2)
        required_cols = max(len(headers), 1)
        if isinstance(getattr(ws, "row_count", None), int) and ws.row_count < required_rows:
            call_with_429_retry(ws.add_rows, required_rows - ws.row_count)
        if isinstance(getattr(ws, "col_count", None), int) and ws.col_count < required_cols:
            call_with_429_retry(ws.add_cols, required_cols - ws.col_count)

        first_chunk = data_rows[:batch_size]
        call_with_429_retry(
            ws.update,
            values=[headers] + first_chunk,
            range_name="A1",
            value_input_option="USER_ENTERED",
        )
        for start_idx in range(batch_size, len(data_rows), batch_size):
            time.sleep(1.0)
            call_with_429_retry(
                ws.append_rows,
                values=data_rows[start_idx : start_idx + batch_size],
                value_input_option="USER_ENTERED",
            )
        return {"status": "initialized", "rows_appended": len(data_rows)}

    existing_headers = [str(c) for c in existing_values[0]]
    while existing_headers and existing_headers[-1].strip() == "":
        existing_headers.pop()
    if existing_headers != headers:
        raise ValueError(
            f"Schema mismatch on worksheet '{worksheet_name}': "
            f"existing={existing_headers} vs new={headers}"
        )

    rows_to_append = data_rows
    return_status = "appended"

    run_id_col = next((c for c in ("run_id", "Run ID") if c in existing_headers), None)
    if run_id and run_id_col is not None:
        run_id_idx = existing_headers.index(run_id_col)
        body_rows = existing_values[1:]
        matching_positions = [
            idx
            for idx, row in enumerate(body_rows)
            if run_id_idx < len(row) and row[run_id_idx] == run_id
        ]
        if matching_positions:
            expected_contiguous = list(
                range(matching_positions[0], matching_positions[0] + len(matching_positions))
            )
            if matching_positions != expected_contiguous:
                raise ValueError(
                    f"Inconsistent interleaved rows detected for run_id '{run_id}' "
                    f"on worksheet '{worksheet_name}'."
                )
            if len(matching_positions) > len(data_rows):
                raise ValueError(
                    f"Duplicate rows detected for run_id '{run_id}' on worksheet '{worksheet_name}': "
                    f"found {len(matching_positions)}, expected at most {len(data_rows)}."
                )

            width = len(headers)
            existing_prefix = [
                _normalize_row_width(body_rows[pos], width) for pos in matching_positions
            ]
            expected_prefix = [
                _normalize_row_width(row, width) for row in data_rows[: len(matching_positions)]
            ]
            if existing_prefix != expected_prefix:
                raise ValueError(
                    f"Existing rows for run_id '{run_id}' on worksheet '{worksheet_name}' "
                    "do not match expected report payload."
                )

            if len(matching_positions) == len(data_rows):
                return {"status": "skipped_duplicate_run_id", "rows_appended": 0}

            if matching_positions[-1] != len(body_rows) - 1:
                raise ValueError(
                    f"Cannot safely resume partial run_id '{run_id}' on worksheet '{worksheet_name}': "
                    "subsequent rows from another run already exist."
                )

            rows_to_append = data_rows[len(matching_positions) :]
            return_status = "resumed_partial_run_id"

    if not rows_to_append:
        return {"status": "empty_no_rows", "rows_appended": 0}

    required_rows = len(existing_values) + len(rows_to_append)
    required_cols = max(len(headers), 1)
    if isinstance(getattr(ws, "row_count", None), int) and ws.row_count < required_rows:
        call_with_429_retry(ws.add_rows, required_rows - ws.row_count)
    if isinstance(getattr(ws, "col_count", None), int) and ws.col_count < required_cols:
        call_with_429_retry(ws.add_cols, required_cols - ws.col_count)

    for start_idx in range(0, len(rows_to_append), batch_size):
        if start_idx > 0:
            time.sleep(1.0)
        call_with_429_retry(
            ws.append_rows,
            values=rows_to_append[start_idx : start_idx + batch_size],
            value_input_option="USER_ENTERED",
        )
    return {"status": return_status, "rows_appended": len(rows_to_append)}


def create_reporting_spreadsheet(
    gc: gspread.Client,
    title: str = "KFP_360_Evaluation_Audit_Reports",
) -> gspread.Spreadsheet:
    """Create a dedicated audit-reporting spreadsheet with standard worksheets (manual approval required)."""
    sh = gc.create(title)
    required_tabs = list(REPORT_WORKSHEET_NAMES.values())
    first_ws = sh.get_worksheet(0)
    first_ws.update_title(required_tabs[0])
    for tab_name in required_tabs[1:]:
        sh.add_worksheet(title=tab_name, rows=1000, cols=20)
    return sh


def discover_team_spreadsheets(
    gc: gspread.Client,
    name_prefix: str = TEAM_SPREADSHEET_PREFIX,
    retry_forever: bool = False,
) -> list[dict[str, str]]:
    """Read-only paginated Google Drive search for non-trashed team spreadsheets."""
    discovered: list[dict[str, str]] = []
    page_token: str | None = None
    query = (
        f"name contains '{name_prefix}' "
        "and mimeType = 'application/vnd.google-apps.spreadsheet' "
        "and trashed = false"
    )

    while True:
        url = (
            f"https://www.googleapis.com/drive/v3/files?q={quote(query)}"
            "&fields=nextPageToken,files(id,name)&pageSize=1000"
        )
        if page_token:
            url += f"&pageToken={quote(page_token)}"
        resp = call_with_429_retry(
            gc.http_client.request,
            "get",
            url,
            retry_forever=retry_forever,
            context="discover team spreadsheets",
        )
        resp.raise_for_status()
        payload = resp.json()
        for file_item in payload.get("files", []):
            title = str(file_item.get("name", ""))
            if not title.startswith(name_prefix):
                continue
            sid = str(file_item.get("id", ""))
            discovered.append({
                "team_name": title.removeprefix(name_prefix).strip(),
                "spreadsheet_id": sid,
                "spreadsheet_title": title,
                "spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{sid}",
            })
        page_token = payload.get("nextPageToken")
        if not page_token:
            break

    return discovered


def replace_worksheet_snapshot(
    sh: gspread.Spreadsheet,
    worksheet_name: str,
    df: pd.DataFrame,
    batch_size: int = UPLOAD_BATCH_SIZE,
) -> dict:
    """Safely replace a current-state monitoring snapshot worksheet (blocks protected audit tabs)."""
    if worksheet_name in set(REPORT_WORKSHEET_NAMES.values()):
        raise ValueError(
            f"Refusing to overwrite protected audit worksheet '{worksheet_name}'."
        )

    try:
        ws = call_with_429_retry(sh.worksheet, worksheet_name)
    except gspread.exceptions.WorksheetNotFound:
        ws = call_with_429_retry(
            sh.add_worksheet,
            title=worksheet_name,
            rows=max(len(df) + 20, 100),
            cols=max(len(df.columns) + 2, 15),
        )

    sheet_rows = _dataframe_to_sheet_rows(df)
    headers = sheet_rows[0]
    data_rows = sheet_rows[1:]

    required_rows = max(len(data_rows) + 1, 2)
    required_cols = max(len(headers), 1)
    if isinstance(getattr(ws, "row_count", None), int) and ws.row_count < required_rows:
        call_with_429_retry(ws.add_rows, required_rows - ws.row_count)
    if isinstance(getattr(ws, "col_count", None), int) and ws.col_count < required_cols:
        call_with_429_retry(ws.add_cols, required_cols - ws.col_count)

    call_with_429_retry(ws.clear)
    time.sleep(0.5)

    first_chunk = data_rows[:batch_size]
    call_with_429_retry(
        ws.update,
        values=[headers] + first_chunk,
        range_name="A1",
        value_input_option="USER_ENTERED",
    )
    for start_idx in range(batch_size, len(data_rows), batch_size):
        time.sleep(1.0)
        call_with_429_retry(
            ws.append_rows,
            values=data_rows[start_idx : start_idx + batch_size],
            value_input_option="USER_ENTERED",
        )

    return {"status": "replaced", "rows_written": len(data_rows)}


_ROSTER_PREVIEW_FIELDS = (
    "user_id",
    "user_kh_name",
    "user_eng_name",
    "user_supervisor_id",
    "role",
    "club",
    "team",
    "unit",
    "status",
)


def _normalize_roster_user_id(raw_value: object) -> str:
    """Normalize a roster user_id using the project's validate_employee_id rules."""
    cleaned = "" if raw_value is None else str(raw_value).strip()
    if not cleaned:
        return ""
    norm_uid, _ = validate_employee_id(cleaned)
    return norm_uid if norm_uid is not None else cleaned


def _detect_worksheet_header(
    values: list[list],
    required_headers: tuple[str, ...],
    max_header_scan_rows: int = 25,
    tab_label: str = "worksheet",
) -> tuple[int, list[str]]:
    """Locate the header row containing all required_headers within the top scan window."""
    if not values:
        raise ValueError(f"{tab_label} worksheet is empty.")

    scan_limit = min(len(values), max(1, int(max_header_scan_rows)))
    required_set = set(required_headers)
    for row_idx in range(scan_limit):
        headers = [str(cell).strip() for cell in values[row_idx]]
        if required_set.issubset(set(headers)):
            return row_idx, headers

    raise ValueError(
        f"Could not find required header(s) {list(required_headers)} in the first "
        f"{scan_limit} row(s) of {tab_label}."
    )


def _detect_team_member_header(
    values: list[list],
    max_header_scan_rows: int = 25,
) -> tuple[int, list[str]]:
    """Locate the header row containing 'user_id' within the top scan window."""
    if not values:
        raise ValueError("team_member worksheet is empty.")

    scan_limit = min(len(values), max(1, int(max_header_scan_rows)))
    for row_idx in range(scan_limit):
        headers = [str(cell).strip() for cell in values[row_idx]]
        if "user_id" in headers:
            return row_idx, headers

    raise ValueError(
        f"Could not find required 'user_id' header in the first {scan_limit} row(s) of team_member."
    )


def compute_roster_preview_fingerprint(rows: list[dict]) -> str:
    """Compute a deterministic SHA-256 fingerprint over previewed roster records."""
    canonical_payload = json.dumps(
        rows,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()


def find_duplicate_team_member_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str,
    tab_name: str = "team_member",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Retrieve matching non-blank team_member rows and preview fingerprint for an employee_id."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")

    target_id = _normalize_roster_user_id(employee_id)
    if not target_id:
        raise ValueError("employee_id must be non-empty.")

    range_name = f"'{tab_name}'!A:ZZ"
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_name}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read '{tab_name}' for duplicate preview ({spreadsheet_id})",
    )
    resp.raise_for_status()
    values = resp.json().get("values", [])

    header_idx, headers = _detect_team_member_header(
        values,
        max_header_scan_rows=max_header_scan_rows,
    )
    user_id_col = headers.index("user_id")
    max_len = len(headers)

    matching_rows: list[dict] = []
    for offset, raw_row in enumerate(values[header_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        raw_uid = str(padded[user_id_col]).strip()
        if not raw_uid:
            continue

        norm_uid = _normalize_roster_user_id(raw_uid)
        if norm_uid != target_id:
            continue

        row_map = {
            headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if headers[idx]
        }
        record: dict[str, object] = {
            "sheet_row_number": header_idx + 2 + offset,
        }
        for field in _ROSTER_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["raw_values"] = [
            "" if cell is None else str(cell).strip() for cell in padded
        ]
        matching_rows.append(record)

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": target_id,
        "header_row_number": header_idx + 1,
        "headers": headers,
        "rows": matching_rows,
        "match_count": len(matching_rows),
        "is_duplicate": len(matching_rows) > 1,
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def _get_worksheet_sheet_id(
    gc: gspread.Client,
    spreadsheet_id: str,
    tab_name: str,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> int:
    """Resolve the numeric Google Sheets sheetId for a worksheet title."""
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}?fields=sheets.properties(sheetId,title)",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"get sheetId for '{tab_name}' ({spreadsheet_id})",
    )
    resp.raise_for_status()
    sheets = resp.json().get("sheets", [])
    for sheet in sheets:
        props = sheet.get("properties", {})
        if props.get("title") == tab_name and "sheetId" in props:
            return int(props["sheetId"])
    raise ValueError(f"Worksheet '{tab_name}' not found in spreadsheet '{spreadsheet_id}'.")


def _is_protected_cell_error(error: Exception) -> bool:
    """Return True when Google Sheets rejected an edit due to sheet/range protection."""
    msg = str(error).lower()
    return "protected cell or object" in msg or "trying to edit a protected" in msg


def delete_duplicate_team_member_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str,
    keep_row_number: int,
    delete_row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    tab_name: str = "team_member",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely delete selected duplicate team_member rows after stale-preview validation."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    keep_row = int(keep_row_number)
    delete_rows = [int(r) for r in delete_row_numbers]
    if not delete_rows:
        raise ValueError("delete_row_numbers must be non-empty.")
    if len(set(delete_rows)) != len(delete_rows):
        raise ValueError("delete_row_numbers must not contain duplicate row numbers.")
    if keep_row in delete_rows:
        raise ValueError("keep_row_number must not be included in delete_row_numbers.")

    # 1. Re-read worksheet before deletion and validate preview fingerprint
    current_preview = find_duplicate_team_member_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_id=employee_id,
        tab_name=tab_name,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: team_member rows changed since preview. "
            "Reload duplicate rows before deleting."
        )

    # 2. Validate canonical keep row and all deletion rows against current worksheet
    if current_preview["match_count"] < 2:
        raise ValueError(
            f"Expected at least 2 matching rows for '{current_preview['employee_id']}', "
            f"found {current_preview['match_count']}."
        )

    current_row_numbers = {r["sheet_row_number"] for r in current_preview["rows"]}
    if keep_row not in current_row_numbers:
        raise ValueError(
            f"keep_row_number {keep_row} does not match any current row for '{current_preview['employee_id']}'."
        )

    expected_delete_set = current_row_numbers - {keep_row}
    if set(delete_rows) != expected_delete_set:
        raise ValueError(
            f"delete_row_numbers {sorted(delete_rows)} must account for all other duplicate rows "
            f"{sorted(expected_delete_set)}."
        )

    # 3. Resolve sheetId and delete rows in descending sheet row-number order
    sheet_id = _get_worksheet_sheet_id(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        tab_name=tab_name,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    sorted_delete_rows = sorted(delete_rows, reverse=True)
    batch_requests = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": sheet_id,
                    "dimension": "ROWS",
                    "startIndex": row_num - 1,
                    "endIndex": row_num,
                }
            }
        }
        for row_num in sorted_delete_rows
    ]
    del_resp = None
    resolution_method = "delete_dimension"
    try:
        del_resp = call_with_429_retry(
            gc.http_client.request,
            "post",
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
            json={"requests": batch_requests},
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"delete duplicate rows {sorted_delete_rows} in '{tab_name}' ({spreadsheet_id})",
        )
        del_resp.raise_for_status()
    except Exception as del_error:
        if not _is_protected_cell_error(del_error):
            raise
        # Protected formula columns (B:J) block deleteDimension; clear only the editable user_id cell(s)
        user_id_col_idx = current_preview["headers"].index("user_id")
        user_id_col_letter = _col_index_to_letter(user_id_col_idx)
        clear_ranges = [
            f"'{tab_name}'!{user_id_col_letter}{row_num}"
            for row_num in sorted_delete_rows
        ]
        try:
            clear_resp = call_with_429_retry(
                gc.http_client.request,
                "post",
                f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchClear",
                json={"ranges": clear_ranges},
                max_retries=max_retries,
                retry_forever=retry_forever,
                initial_wait=initial_wait,
                max_wait=max_wait,
                context=f"clear duplicate user_id cells {clear_ranges} in '{tab_name}' ({spreadsheet_id})",
            )
            clear_resp.raise_for_status()
            resolution_method = "clear_user_id"
        except Exception as clear_error:
            if _is_protected_cell_error(clear_error):
                raise RuntimeError(
                    f"Cannot remove duplicate '{current_preview['employee_id']}' in '{tab_name}': "
                    f"both row deletion and clearing cell(s) {clear_ranges} are blocked by Google Sheets "
                    "protection. Ask the spreadsheet owner to unprotect column A or grant edit permission."
                ) from clear_error
            raise

    # 4. Re-read worksheet and verify exactly one matching employee remains
    post_preview = find_duplicate_team_member_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_id=employee_id,
        tab_name=tab_name,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if post_preview["match_count"] != 1:
        raise RuntimeError(
            f"Post-deletion verification failed for '{post_preview['employee_id']}': "
            f"expected 1 remaining row, found {post_preview['match_count']}."
        )

    return {
        "status": "deleted",
        "method": resolution_method,
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": post_preview["employee_id"],
        "kept_row_number": keep_row,
        "deleted_row_numbers": sorted_delete_rows,
        "remaining_count": post_preview["match_count"],
        "remaining_row": post_preview["rows"][0],
        "post_fingerprint": post_preview["fingerprint"],
    }


_EVALUATION_YEAR_PREVIEW_FIELDS = (
    "employee_user_id",
    "employee_name",
    "evaluator_user_id",
    "relationship_type",
    "status",
    "year",
)


def find_missing_evaluation_year_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str | None = None,
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Retrieve non-template master_evaluations rows with a blank 'year' cell and preview fingerprint."""

    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")

    target_emp = ""
    if employee_id is not None and str(employee_id).strip():
        target_emp = _normalize_roster_user_id(employee_id)

    range_name = f"'{tab_name}'!A:ZZ"
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_name}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read '{tab_name}' for missing year preview ({spreadsheet_id})",
    )
    resp.raise_for_status()
    values = resp.json().get("values", [])

    header_idx, headers = _detect_worksheet_header(
        values,
        required_headers=("employee_user_id", "year"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=tab_name,
    )
    year_col_idx = headers.index("year")
    year_col_letter = _col_index_to_letter(year_col_idx)
    max_len = len(headers)

    matching_rows: list[dict] = []
    for offset, raw_row in enumerate(values[header_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        row_map = {
            headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if headers[idx]
        }
        if is_template_or_empty_evaluation_row(row_map):
            continue

        if str(row_map.get("year", "")).strip():
            continue

        norm_emp = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
        if target_emp and norm_emp != target_emp:
            continue

        record: dict[str, object] = {
            "sheet_row_number": header_idx + 2 + offset,
        }
        for field in _EVALUATION_YEAR_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["employee_user_id"] = norm_emp or record["employee_user_id"]
        record["raw_values"] = [
            "" if cell is None else str(cell).strip() for cell in padded
        ]
        matching_rows.append(record)

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": target_emp,
        "header_row_number": header_idx + 1,
        "headers": headers,
        "year_col_index": year_col_idx,
        "year_col_letter": year_col_letter,
        "rows": matching_rows,
        "match_count": len(matching_rows),
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def fill_missing_evaluation_year_cells(
    gc: gspread.Client,
    spreadsheet_id: str,
    target_year: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely populate blank 'year' cells in master_evaluations using values:batchUpdate."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    clean_year = str(target_year).strip()
    if not clean_year:
        raise ValueError("target_year must be non-empty.")
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    target_rows = [int(r) for r in row_numbers]
    if not target_rows:
        raise ValueError("row_numbers must be non-empty.")
    if len(set(target_rows)) != len(target_rows):
        raise ValueError("row_numbers must not contain duplicate row numbers.")

    # 1. Re-read worksheet before writing and validate stale-preview fingerprint
    current_preview = find_missing_evaluation_year_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_id=employee_id,
        tab_name=tab_name,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations rows changed since preview. "
            "Reload missing-year rows before updating."
        )

    current_row_numbers = {int(r["sheet_row_number"]) for r in current_preview["rows"]}
    if not current_row_numbers:
        raise ValueError("No missing-year rows remain to update.")
    if set(target_rows) != current_row_numbers:
        raise ValueError(
            f"row_numbers {sorted(target_rows)} must match previewed blank-year rows "
            f"{sorted(current_row_numbers)}."
        )

    # 2. Update only the targeted 'year' cells via values:batchUpdate
    sorted_rows = sorted(target_rows)
    year_col_letter = current_preview["year_col_letter"]
    year_col_idx = int(current_preview["year_col_index"])
    batch_data = [
        {
            "range": f"'{tab_name}'!{year_col_letter}{rn}",
            "values": [[clean_year]],
        }
        for rn in sorted_rows
    ]
    upd_resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchUpdate",
        json={"valueInputOption": "USER_ENTERED", "data": batch_data},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"fill missing year '{clean_year}' for {len(sorted_rows)} row(s) in '{tab_name}' ({spreadsheet_id})",
    )
    upd_resp.raise_for_status()

    # 3. Re-read worksheet and verify all targeted rows now have target_year
    range_name = f"'{tab_name}'!A:ZZ"
    verify_resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_name}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"verify '{tab_name}' missing year update ({spreadsheet_id})",
    )
    verify_resp.raise_for_status()
    verify_values = verify_resp.json().get("values", [])
    for rn in sorted_rows:
        row_idx = rn - 1
        actual_val = ""
        if 0 <= row_idx < len(verify_values) and year_col_idx < len(verify_values[row_idx]):
            actual_val = str(verify_values[row_idx][year_col_idx]).strip()
        if actual_val != clean_year:
            raise RuntimeError(
                f"Post-update verification failed at row {rn}: expected year '{clean_year}', "
                f"found '{actual_val or '(blank)'}'."
            )

    return {
        "status": "updated",
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": current_preview["employee_id"],
        "target_year": clean_year,
        "updated_row_numbers": sorted_rows,
        "updated_count": len(sorted_rows),
    }


def find_supervisor_conflict_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_ids: list[str] | set[str] | None = None,
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Inspect team_member & master_evaluations for live SUPERVISOR_CONFLICT rows and fingerprint."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")

    emp_filter = (
        {_normalize_roster_user_id(e) for e in employee_ids if str(e).strip()}
        if employee_ids
        else None
    )

    def _read_tab(tab_name: str) -> list[list]:
        rng = f"'{tab_name}'!A:ZZ"
        resp = call_with_429_retry(
            gc.http_client.request,
            "get",
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{rng}",
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"read '{tab_name}' for supervisor conflict preview ({spreadsheet_id})",
        )
        resp.raise_for_status()
        return resp.json().get("values", [])

    tm_values = _read_tab("team_member")
    me_values = _read_tab("master_evaluations")

    def _find_cols(values: list[list], required: tuple[str, ...]) -> tuple[int, dict[str, int]]:
        for r_idx in range(min(len(values), max_header_scan_rows)):
            norm_map = {str(c).strip().lower(): c_i for c_i, c in enumerate(values[r_idx]) if str(c).strip()}
            if all(req in norm_map for req in required):
                return r_idx, {req: norm_map[req] for req in required}
        raise ValueError(f"Could not find required header columns {required} in spreadsheet '{spreadsheet_id}'.")

    tm_hdr_idx, tm_cols = _find_cols(tm_values, ("user_id", "user_supervisor_id"))
    me_hdr_idx, me_cols = _find_cols(me_values, ("employee_user_id", "evaluator_user_id", "relationship_type"))

    tm_by_emp: dict[str, tuple[int, str]] = {}
    for idx in range(tm_hdr_idx + 1, len(tm_values)):
        row = tm_values[idx]
        raw_uid = str(row[tm_cols["user_id"]]).strip() if tm_cols["user_id"] < len(row) else ""
        if not raw_uid:
            continue
        norm_uid = _normalize_roster_user_id(raw_uid)
        raw_sup = str(row[tm_cols["user_supervisor_id"]]).strip() if tm_cols["user_supervisor_id"] < len(row) else ""
        norm_sup = _normalize_roster_user_id(raw_sup) if raw_sup else ""
        tm_by_emp[norm_uid] = (idx + 1, norm_sup)

    me_sup_by_emp: dict[str, list[tuple[int, str]]] = {}
    for idx in range(me_hdr_idx + 1, len(me_values)):
        row = me_values[idx]
        rel = str(row[me_cols["relationship_type"]]).strip().lower() if me_cols["relationship_type"] < len(row) else ""
        if rel != "supervisor":
            continue
        raw_emp = str(row[me_cols["employee_user_id"]]).strip() if me_cols["employee_user_id"] < len(row) else ""
        raw_eval = str(row[me_cols["evaluator_user_id"]]).strip() if me_cols["evaluator_user_id"] < len(row) else ""
        if not raw_emp or not raw_eval:
            continue
        norm_emp = _normalize_roster_user_id(raw_emp)
        norm_eval = _normalize_roster_user_id(raw_eval)
        me_sup_by_emp.setdefault(norm_emp, []).append((idx + 1, norm_eval))

    conflicts: list[dict] = []
    for emp_id, (tm_row, tm_sup) in sorted(tm_by_emp.items()):
        if emp_filter is not None and emp_id not in emp_filter:
            continue
        sup_entries = me_sup_by_emp.get(emp_id, [])
        if not tm_sup or len(sup_entries) != 1:
            continue
        me_row, me_sup = sup_entries[0]
        if me_sup and tm_sup != me_sup:
            conflicts.append({
                "employee_user_id": emp_id,
                "tm_sheet_row": tm_row,
                "expected_value": tm_sup,
                "me_sheet_row": me_row,
                "actual_value": me_sup,
            })

    fp_payload = json.dumps(
        {
            "tm_sup_col": tm_cols["user_supervisor_id"],
            "me_eval_col": me_cols["evaluator_user_id"],
            "conflicts": conflicts,
        },
        sort_keys=True,
    )
    fingerprint = hashlib.sha256(fp_payload.encode("utf-8")).hexdigest()

    return {
        "spreadsheet_id": spreadsheet_id,
        "rows": conflicts,
        "tm_sup_col_letter": _col_index_to_letter(tm_cols["user_supervisor_id"]),
        "me_eval_col_letter": _col_index_to_letter(me_cols["evaluator_user_id"]),
        "fingerprint": fingerprint,
    }


def resolve_supervisor_conflict_cells(
    gc: gspread.Client,
    spreadsheet_id: str,
    source_choice: str,
    employee_ids: list[str] | tuple[str, ...],
    expected_fingerprint: str,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Resolve SUPERVISOR_CONFLICT by updating either master_evaluations (expected) or team_member (actual)."""
    choice = str(source_choice or "").strip().lower()
    if choice not in ("expected", "actual"):
        raise ValueError("source_choice must be 'expected' or 'actual'.")
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")
    target_emps = [_normalize_roster_user_id(e) for e in employee_ids if str(e).strip()]
    if not target_emps:
        raise ValueError("employee_ids must be non-empty.")

    current = find_supervisor_conflict_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_ids=target_emps,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current["fingerprint"] != expected_fingerprint:
        raise RuntimeError(
            "Stale preview detected: Google Sheet supervisor rows changed after preview was loaded. "
            "Please reload preview before updating."
        )

    batch_data: list[dict] = []
    updated_items: list[dict] = []
    for row in current["rows"]:
        if choice == "expected":
            target_tab = "master_evaluations"
            target_range = f"'{target_tab}'!{current['me_eval_col_letter']}{row['me_sheet_row']}"
            new_val = row["expected_value"]
        else:
            target_tab = "team_member"
            target_range = f"'{target_tab}'!{current['tm_sup_col_letter']}{row['tm_sheet_row']}"
            new_val = row["actual_value"]
        batch_data.append({"range": target_range, "values": [[new_val]]})
        updated_items.append({
            "employee_user_id": row["employee_user_id"],
            "target_tab": target_tab,
            "target_range": target_range,
            "new_value": new_val,
        })

    if not batch_data:
        raise ValueError("No matching live SUPERVISOR_CONFLICT rows found to update.")

    upd_resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchUpdate",
        json={"valueInputOption": "USER_ENTERED", "data": batch_data},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"resolve {len(batch_data)} supervisor conflict(s) using '{choice}' ({spreadsheet_id})",
    )
    upd_resp.raise_for_status()

    return {
        "spreadsheet_id": spreadsheet_id,
        "source_choice": choice,
        "updated_count": len(updated_items),
        "updated_items": updated_items,
    }


def find_not_working_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    target_user_ids: list[str] | set[str],
    include_team_member: bool = True,
    team_member_tab: str = "team_member",
    master_evaluations_tab: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Inspect master_evaluations and (optionally) team_member for rows referencing NOT_WORKING IDs."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")

    target_ids = sorted(
        {_normalize_roster_user_id(u) for u in target_user_ids if str(u).strip()}
    )
    if not target_ids:
        raise ValueError("target_user_ids must be non-empty.")
    target_set = set(target_ids)

    def _read_tab(tab_name: str) -> list[list]:
        rng = f"'{tab_name}'!A:ZZ"
        resp = call_with_429_retry(
            gc.http_client.request,
            "get",
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{rng}",
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"read '{tab_name}' for not-working row preview ({spreadsheet_id})",
        )
        resp.raise_for_status()
        return resp.json().get("values", [])

    def _find_cols(values: list[list], required: tuple[str, ...]) -> tuple[int, dict[str, int]]:
        for r_idx in range(min(len(values), max_header_scan_rows)):
            norm_map = {str(c).strip().lower(): c_i for c_i, c in enumerate(values[r_idx]) if str(c).strip()}
            if all(req in norm_map for req in required):
                return r_idx, norm_map
        raise ValueError(f"Could not find required header columns {required} in spreadsheet '{spreadsheet_id}'.")

    me_values = _read_tab(master_evaluations_tab)
    me_hdr_idx, me_cols = _find_cols(me_values, ("employee_user_id", "evaluator_user_id"))

    me_rows: list[dict] = []
    for idx in range(me_hdr_idx + 1, len(me_values)):
        row = me_values[idx]
        emp_idx = me_cols["employee_user_id"]
        eval_idx = me_cols["evaluator_user_id"]
        emp_id = _normalize_roster_user_id(row[emp_idx]) if emp_idx < len(row) else ""
        eval_id = _normalize_roster_user_id(row[eval_idx]) if eval_idx < len(row) else ""
        matched_roles: list[str] = []
        if emp_id in target_set:
            matched_roles.append("employee")
        if eval_id in target_set:
            matched_roles.append("evaluator")
        if not matched_roles:
            continue
        rel_idx = me_cols.get("relationship_type")
        rel_val = str(row[rel_idx]).strip() if rel_idx is not None and rel_idx < len(row) else ""
        emp_name_idx = me_cols.get("employee_name")
        emp_name_val = str(row[emp_name_idx]).strip() if emp_name_idx is not None and emp_name_idx < len(row) else ""
        eval_name_idx = me_cols.get("evaluator_name")
        eval_name_val = str(row[eval_name_idx]).strip() if eval_name_idx is not None and eval_name_idx < len(row) else ""
        me_rows.append(
            {
                "sheet_row_number": idx + 1,
                "employee_user_id": emp_id,
                "employee_name": emp_name_val,
                "evaluator_user_id": eval_id,
                "evaluator_name": eval_name_val,
                "relationship_type": rel_val,
                "matched_roles": matched_roles,
            }
        )

    tm_rows: list[dict] = []
    tm_user_id_col_idx: int | None = None
    if include_team_member:
        tm_values = _read_tab(team_member_tab)
        tm_hdr_idx, tm_cols = _find_cols(tm_values, ("user_id",))
        tm_user_id_col_idx = tm_cols["user_id"]
        name_idx = tm_cols.get("user_name")
        status_idx = tm_cols.get("user_status")
        for idx in range(tm_hdr_idx + 1, len(tm_values)):
            row = tm_values[idx]
            uid = _normalize_roster_user_id(row[tm_user_id_col_idx]) if tm_user_id_col_idx < len(row) else ""
            if uid not in target_set:
                continue
            tm_rows.append(
                {
                    "sheet_row_number": idx + 1,
                    "user_id": uid,
                    "user_name": str(row[name_idx]).strip() if name_idx is not None and name_idx < len(row) else "",
                    "user_status": str(row[status_idx]).strip() if status_idx is not None and status_idx < len(row) else "",
                }
            )

    fp_payload = json.dumps(
        {
            "spreadsheet_id": spreadsheet_id,
            "target_user_ids": target_ids,
            "include_team_member": bool(include_team_member),
            "master_evaluations_rows": [
                (r["sheet_row_number"], r["employee_user_id"], r["evaluator_user_id"])
                for r in me_rows
            ],
            "team_member_rows": [
                (r["sheet_row_number"], r["user_id"])
                for r in tm_rows
            ],
        },
        sort_keys=True,
    )
    fingerprint = hashlib.sha256(fp_payload.encode("utf-8")).hexdigest()

    return {
        "spreadsheet_id": spreadsheet_id,
        "target_user_ids": target_ids,
        "include_team_member": bool(include_team_member),
        "master_evaluations_tab": master_evaluations_tab,
        "team_member_tab": team_member_tab,
        "team_member_user_id_col_idx": tm_user_id_col_idx,
        "master_evaluations_rows": me_rows,
        "team_member_rows": tm_rows,
        "master_evaluations_count": len(me_rows),
        "team_member_count": len(tm_rows),
        "total_count": len(me_rows) + len(tm_rows),
        "fingerprint": fingerprint,
    }


def delete_not_working_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    target_user_ids: list[str] | set[str],
    expected_fingerprint: str,
    include_team_member: bool = True,
    team_member_tab: str = "team_member",
    master_evaluations_tab: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely delete rows referencing NOT_WORKING IDs from master_evaluations and optionally team_member."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    current_preview = find_not_working_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        target_user_ids=target_user_ids,
        include_team_member=include_team_member,
        team_member_tab=team_member_tab,
        master_evaluations_tab=master_evaluations_tab,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: sheet rows changed since preview. "
            "Reload the preview before deleting."
        )
    if current_preview["total_count"] == 0:
        raise ValueError("No matching NOT_WORKING rows found to delete.")

    me_delete_rows = sorted(
        [int(r["sheet_row_number"]) for r in current_preview["master_evaluations_rows"]],
        reverse=True,
    )
    if me_delete_rows:
        me_sheet_id = _get_worksheet_sheet_id(
            gc=gc,
            spreadsheet_id=spreadsheet_id,
            tab_name=master_evaluations_tab,
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
        )
        me_requests = [
            {
                "deleteDimension": {
                    "range": {
                        "sheetId": me_sheet_id,
                        "dimension": "ROWS",
                        "startIndex": row_num - 1,
                        "endIndex": row_num,
                    }
                }
            }
            for row_num in me_delete_rows
        ]
        me_resp = call_with_429_retry(
            gc.http_client.request,
            "post",
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
            json={"requests": me_requests},
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"delete {len(me_delete_rows)} not-working rows in '{master_evaluations_tab}' ({spreadsheet_id})",
        )
        me_resp.raise_for_status()

    tm_delete_rows = sorted(
        [int(r["sheet_row_number"]) for r in current_preview["team_member_rows"]],
        reverse=True,
    )
    tm_resolution_method = "none"
    if include_team_member and tm_delete_rows:
        tm_sheet_id = _get_worksheet_sheet_id(
            gc=gc,
            spreadsheet_id=spreadsheet_id,
            tab_name=team_member_tab,
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
        )
        tm_requests = [
            {
                "deleteDimension": {
                    "range": {
                        "sheetId": tm_sheet_id,
                        "dimension": "ROWS",
                        "startIndex": row_num - 1,
                        "endIndex": row_num,
                    }
                }
            }
            for row_num in tm_delete_rows
        ]
        try:
            tm_resp = call_with_429_retry(
                gc.http_client.request,
                "post",
                f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
                json={"requests": tm_requests},
                max_retries=max_retries,
                retry_forever=retry_forever,
                initial_wait=initial_wait,
                max_wait=max_wait,
                context=f"delete {len(tm_delete_rows)} not-working rows in '{team_member_tab}' ({spreadsheet_id})",
            )
            tm_resp.raise_for_status()
            tm_resolution_method = "delete_dimension"
        except Exception as del_error:
            if not _is_protected_cell_error(del_error):
                raise
            uid_col_idx = current_preview["team_member_user_id_col_idx"]
            uid_col_letter = _col_index_to_letter(int(uid_col_idx))
            clear_ranges = [f"'{team_member_tab}'!{uid_col_letter}{row_num}" for row_num in tm_delete_rows]
            try:
                clear_resp = call_with_429_retry(
                    gc.http_client.request,
                    "post",
                    f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchClear",
                    json={"ranges": clear_ranges},
                    max_retries=max_retries,
                    retry_forever=retry_forever,
                    initial_wait=initial_wait,
                    max_wait=max_wait,
                    context=f"clear not-working user_id cells {clear_ranges} in '{team_member_tab}' ({spreadsheet_id})",
                )
                clear_resp.raise_for_status()
                tm_resolution_method = "clear_user_id"
            except Exception as clear_error:
                if _is_protected_cell_error(clear_error):
                    raise RuntimeError(
                        f"Cannot remove not-working member row(s) in '{team_member_tab}': "
                        f"both row deletion and clearing cell(s) {clear_ranges} are blocked by Google Sheets "
                        "protection. Ask the spreadsheet owner to unprotect column A or grant edit permission."
                    ) from clear_error
                raise

    return {
        "spreadsheet_id": spreadsheet_id,
        "target_user_ids": current_preview["target_user_ids"],
        "deleted_master_evaluations_rows": me_delete_rows,
        "deleted_master_evaluations_count": len(me_delete_rows),
        "deleted_team_member_rows": tm_delete_rows,
        "deleted_team_member_count": len(tm_delete_rows),
        "team_member_resolution_method": tm_resolution_method,
        "total_deleted_count": len(me_delete_rows) + len(tm_delete_rows),
    }


def find_missing_relationship_status_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str | None = None,
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Retrieve non-template master_evaluations rows with blank/non-ACTIVE 'status' cell and fingerprint."""

    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")

    target_emp = ""
    if employee_id is not None and str(employee_id).strip():
        target_emp = _normalize_roster_user_id(employee_id)

    range_name = f"'{tab_name}'!A:ZZ"
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_name}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read '{tab_name}' for missing relationship status preview ({spreadsheet_id})",
    )
    resp.raise_for_status()
    values = resp.json().get("values", [])

    header_idx, headers = _detect_worksheet_header(
        values,
        required_headers=("employee_user_id", "status"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=tab_name,
    )
    status_col_idx = headers.index("status")
    status_col_letter = _col_index_to_letter(status_col_idx)
    max_len = len(headers)

    matching_rows: list[dict] = []
    for offset, raw_row in enumerate(values[header_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        row_map = {
            headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if headers[idx]
        }
        if is_template_or_empty_evaluation_row(row_map):
            continue

        if str(row_map.get("status", "")).strip().upper() == "ACTIVE":
            continue

        norm_emp = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
        if target_emp and norm_emp != target_emp:
            continue

        record: dict[str, object] = {
            "sheet_row_number": header_idx + 2 + offset,
        }
        for field in _EVALUATION_YEAR_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["employee_user_id"] = norm_emp or record.get("employee_user_id", "")
        record["status"] = row_map.get("status", "")
        record["raw_values"] = [
            "" if cell is None else str(cell).strip() for cell in padded
        ]
        matching_rows.append(record)

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": target_emp,
        "header_row_number": header_idx + 1,
        "headers": headers,
        "status_col_index": status_col_idx,
        "status_col_letter": status_col_letter,
        "rows": matching_rows,
        "match_count": len(matching_rows),
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def fill_missing_relationship_status_cells(
    gc: gspread.Client,
    spreadsheet_id: str,
    target_status: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely populate blank/non-ACTIVE 'status' cells in master_evaluations using values:batchUpdate."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    clean_status = str(target_status).strip().upper()
    if not clean_status:
        raise ValueError("target_status must be non-empty.")
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    target_rows = [int(r) for r in row_numbers]
    if not target_rows:
        raise ValueError("row_numbers must be non-empty.")
    if len(set(target_rows)) != len(target_rows):
        raise ValueError("row_numbers must not contain duplicate row numbers.")

    current_preview = find_missing_relationship_status_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_id=employee_id,
        tab_name=tab_name,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations rows changed since preview. "
            "Reload missing-status rows before updating."
        )

    current_row_numbers = {int(r["sheet_row_number"]) for r in current_preview["rows"]}
    if not current_row_numbers:
        raise ValueError("No missing-status rows remain to update.")
    if set(target_rows) != current_row_numbers:
        raise ValueError(
            f"row_numbers {sorted(target_rows)} must match previewed missing-status rows "
            f"{sorted(current_row_numbers)}."
        )

    sorted_rows = sorted(target_rows)
    status_col_letter = current_preview["status_col_letter"]
    batch_data = [
        {
            "range": f"'{tab_name}'!{status_col_letter}{rn}",
            "values": [[clean_status]],
        }
        for rn in sorted_rows
    ]
    upd_resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchUpdate",
        json={"valueInputOption": "USER_ENTERED", "data": batch_data},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"fill {len(sorted_rows)} missing relationship status cell(s) in '{tab_name}' ({spreadsheet_id})",
    )
    upd_resp.raise_for_status()

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": current_preview["employee_id"],
        "target_status": clean_status,
        "updated_row_numbers": sorted_rows,
        "updated_count": len(sorted_rows),
    }


_VALID_RELATIONSHIP_TYPES = ("Peer", "Supervisor", "Subordinate")


def find_unknown_relationship_type_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str | None = None,
    master_evaluations_tab: str = "master_evaluations",
    team_member_tab: str = "team_member",
    mode: str = "unknown",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Inspect master_evaluations for unrecognized ('unknown') or typo ('normalized') relationship_type rows."""

    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    clean_mode = str(mode or "unknown").strip().lower()
    if clean_mode not in ("unknown", "normalized"):
        raise ValueError("mode must be 'unknown' or 'normalized'.")

    target_emp = ""
    if employee_id is not None and str(employee_id).strip():
        target_emp = _normalize_roster_user_id(employee_id)

    def _read_tab(tab: str) -> list[list]:
        rng = f"'{tab}'!A:ZZ"
        resp = call_with_429_retry(
            gc.http_client.request,
            "get",
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{rng}",
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"read '{tab}' for unknown relationship_type preview ({spreadsheet_id})",
        )
        resp.raise_for_status()
        return resp.json().get("values", [])

    sup_by_emp: dict[str, str] = {}
    if clean_mode == "unknown":
        tm_values = _read_tab(team_member_tab)
        tm_hdr_idx, tm_headers = _detect_worksheet_header(
            tm_values,
            required_headers=("user_id", "user_supervisor_id"),
            max_header_scan_rows=max_header_scan_rows,
            tab_label=team_member_tab,
        )
        uid_idx = tm_headers.index("user_id")
        sup_idx = tm_headers.index("user_supervisor_id")
        for raw_row in tm_values[tm_hdr_idx + 1 :]:
            uid = _normalize_roster_user_id(raw_row[uid_idx]) if uid_idx < len(raw_row) else ""
            sup = _normalize_roster_user_id(raw_row[sup_idx]) if sup_idx < len(raw_row) else ""
            if uid and sup:
                sup_by_emp[uid] = sup

    me_values = _read_tab(master_evaluations_tab)
    me_hdr_idx, me_headers = _detect_worksheet_header(
        me_values,
        required_headers=("employee_user_id", "evaluator_user_id", "relationship_type"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=master_evaluations_tab,
    )
    rel_col_idx = me_headers.index("relationship_type")
    rel_col_letter = _col_index_to_letter(rel_col_idx)
    max_len = len(me_headers)

    me_sup_pairs: set[tuple[str, str]] = set()
    me_sub_pairs: set[tuple[str, str]] = set()
    parsed_rows: list[tuple[int, dict[str, str], list[str]]] = []
    for offset, raw_row in enumerate(me_values[me_hdr_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        row_map = {
            me_headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if me_headers[idx]
        }
        if is_template_or_empty_evaluation_row(row_map):
            continue
        emp_id = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
        eval_id = _normalize_roster_user_id(row_map.get("evaluator_user_id", ""))
        canon_rel, _, _ = normalize_relationship_type(row_map.get("relationship_type", ""))
        if emp_id and eval_id:
            if canon_rel == "Supervisor":
                me_sup_pairs.add((emp_id, eval_id))
            elif canon_rel == "Subordinate":
                me_sub_pairs.add((emp_id, eval_id))
        parsed_rows.append((
            me_hdr_idx + 2 + offset,
            row_map,
            ["" if cell is None else str(cell).strip() for cell in padded],
        ))

    matching_rows: list[dict] = []
    for sheet_row_number, row_map, raw_cells in parsed_rows:
        canon_rel, was_normalized, original_rel = normalize_relationship_type(row_map.get("relationship_type", ""))
        if clean_mode == "unknown":
            if canon_rel is not None:
                continue
        else:
            if not was_normalized or canon_rel is None:
                continue
        emp_id = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
        eval_id = _normalize_roster_user_id(row_map.get("evaluator_user_id", ""))
        if target_emp and emp_id != target_emp:
            continue

        if clean_mode == "normalized":
            inferred_rel = canon_rel
            reason = f"Standardize spelling '{original_rel}' -> '{canon_rel}'"
        # 1. Is this evaluation subordinate? (evaluator reports to employee)
        elif emp_id and eval_id and (sup_by_emp.get(eval_id) == emp_id or (eval_id, emp_id) in me_sup_pairs):
            inferred_rel = "Subordinate"
            reason = "Evaluator reports to employee"
        # 2. Is this evaluator a supervisor? (employee reports to evaluator)
        elif emp_id and eval_id and (sup_by_emp.get(emp_id) == eval_id or (eval_id, emp_id) in me_sub_pairs):
            inferred_rel = "Supervisor"
            reason = "Evaluator is employee's supervisor"
        # 3. Otherwise Peer
        else:
            inferred_rel = "Peer"
            reason = "Default fallback (not subordinate or supervisor)"

        record: dict[str, object] = {
            "sheet_row_number": sheet_row_number,
        }
        for field in _EVALUATION_YEAR_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["employee_user_id"] = emp_id or record.get("employee_user_id", "")
        record["evaluator_user_id"] = eval_id or record.get("evaluator_user_id", "")
        record["inferred_relationship_type"] = inferred_rel
        record["inference_reason"] = reason
        record["raw_values"] = raw_cells
        matching_rows.append(record)

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": master_evaluations_tab,
        "employee_id": target_emp,
        "header_row_number": me_hdr_idx + 1,
        "headers": me_headers,
        "rel_col_index": rel_col_idx,
        "rel_col_letter": rel_col_letter,
        "rows": matching_rows,
        "match_count": len(matching_rows),
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def fill_unknown_relationship_type_cells(
    gc: gspread.Client,
    spreadsheet_id: str,
    row_updates: list[dict] | list[tuple[int, str]],
    expected_fingerprint: str,
    employee_id: str | None = None,
    master_evaluations_tab: str = "master_evaluations",
    team_member_tab: str = "team_member",
    mode: str = "unknown",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely populate unrecognized/blank 'relationship_type' cells in master_evaluations."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")
    if not row_updates:
        raise ValueError("row_updates must be non-empty.")

    normalized_updates: list[tuple[int, str]] = []
    for item in row_updates:
        if isinstance(item, dict):
            rn = int(item["sheet_row_number"])
            val = str(item["relationship_type"]).strip()
        else:
            rn = int(item[0])
            val = str(item[1]).strip()
        if val not in _VALID_RELATIONSHIP_TYPES:
            raise ValueError(
                f"Invalid relationship_type '{val}'; expected one of {_VALID_RELATIONSHIP_TYPES}."
            )
        normalized_updates.append((rn, val))

    target_rows = [rn for rn, _ in normalized_updates]
    if len(set(target_rows)) != len(target_rows):
        raise ValueError("row_updates must not contain duplicate row numbers.")

    current_preview = find_unknown_relationship_type_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_id=employee_id,
        master_evaluations_tab=master_evaluations_tab,
        team_member_tab=team_member_tab,
        mode=mode,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations rows changed since preview. "
            "Reload unknown relationship_type rows before updating."
        )

    current_row_numbers = {int(r["sheet_row_number"]) for r in current_preview["rows"]}
    if not current_row_numbers:
        raise ValueError("No unknown relationship_type rows remain to update.")
    if set(target_rows) != current_row_numbers:
        raise ValueError(
            f"row_updates {sorted(target_rows)} must match previewed rows "
            f"{sorted(current_row_numbers)}."
        )

    rel_col_letter = current_preview["rel_col_letter"]
    sorted_updates = sorted(normalized_updates, key=lambda pair: pair[0])
    batch_data = [
        {
            "range": f"'{master_evaluations_tab}'!{rel_col_letter}{rn}",
            "values": [[rel_val]],
        }
        for rn, rel_val in sorted_updates
    ]
    upd_resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchUpdate",
        json={"valueInputOption": "USER_ENTERED", "data": batch_data},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"fill {len(sorted_updates)} unknown relationship_type cell(s) in '{master_evaluations_tab}' ({spreadsheet_id})",
    )
    upd_resp.raise_for_status()

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": master_evaluations_tab,
        "employee_id": current_preview["employee_id"],
        "updated_rows": [{"sheet_row_number": rn, "relationship_type": val} for rn, val in sorted_updates],
        "updated_count": len(sorted_updates),
    }


def find_invalid_evaluator_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str | None = None,
    tab_name: str = "master_evaluations",
    mode: str = "invalid_evaluator",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Inspect master_evaluations for blank/malformed evaluator_user_id ('invalid_evaluator') or self-evaluations ('self_evaluation')."""

    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    clean_mode = str(mode or "invalid_evaluator").strip().lower()
    if clean_mode not in ("invalid_evaluator", "self_evaluation"):
        raise ValueError("mode must be 'invalid_evaluator' or 'self_evaluation'.")

    target_emp = ""
    if employee_id is not None and str(employee_id).strip():
        target_emp = _normalize_roster_user_id(employee_id)

    range_name = f"'{tab_name}'!A:ZZ"
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_name}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read '{tab_name}' for invalid evaluator preview ({spreadsheet_id})",
    )
    resp.raise_for_status()
    values = resp.json().get("values", [])

    header_idx, headers = _detect_worksheet_header(
        values,
        required_headers=("employee_user_id", "evaluator_user_id"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=tab_name,
    )
    max_len = len(headers)

    matching_rows: list[dict] = []
    for offset, raw_row in enumerate(values[header_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        row_map = {
            headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if headers[idx]
        }
        if is_template_or_empty_evaluation_row(row_map):
            continue

        raw_eval = str(row_map.get("evaluator_user_id", "")).strip()
        eval_id, eval_issue = validate_employee_id(raw_eval)
        norm_emp = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
        if clean_mode == "invalid_evaluator":
            if eval_issue is None and eval_id is not None:
                continue
            reason_str = str(eval_issue or "INVALID")
        else:
            if not (norm_emp and eval_id and norm_emp == eval_id):
                continue
            reason_str = "SELF_EVALUATION (evaluator == employee)"

        if target_emp and norm_emp != target_emp:
            continue

        record: dict[str, object] = {
            "sheet_row_number": header_idx + 2 + offset,
        }
        for field in _EVALUATION_YEAR_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["employee_user_id"] = norm_emp or record.get("employee_user_id", "")
        record["evaluator_user_id"] = raw_eval
        record["invalid_reason"] = reason_str
        record["raw_values"] = ["" if cell is None else str(cell).strip() for cell in padded]
        matching_rows.append(record)

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": target_emp,
        "header_row_number": header_idx + 1,
        "headers": headers,
        "rows": matching_rows,
        "match_count": len(matching_rows),
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def delete_invalid_evaluator_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    tab_name: str = "master_evaluations",
    mode: str = "invalid_evaluator",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely delete master_evaluations rows with blank/malformed evaluator_user_id."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    target_rows = [int(r) for r in row_numbers]
    if not target_rows:
        raise ValueError("row_numbers must be non-empty.")
    if len(set(target_rows)) != len(target_rows):
        raise ValueError("row_numbers must not contain duplicate row numbers.")

    current_preview = find_invalid_evaluator_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_id=employee_id,
        tab_name=tab_name,
        mode=mode,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations rows changed since preview. "
            "Reload invalid-evaluator rows before deleting."
        )

    current_row_numbers = {int(r["sheet_row_number"]) for r in current_preview["rows"]}
    if not current_row_numbers:
        raise ValueError("No invalid-evaluator rows remain to delete.")
    if set(target_rows) != current_row_numbers:
        raise ValueError(
            f"row_numbers {sorted(target_rows)} must match previewed invalid-evaluator rows "
            f"{sorted(current_row_numbers)}."
        )

    sheet_id = _get_worksheet_sheet_id(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        tab_name=tab_name,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    sorted_delete_rows = sorted(target_rows, reverse=True)
    batch_requests = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": sheet_id,
                    "dimension": "ROWS",
                    "startIndex": row_num - 1,
                    "endIndex": row_num,
                }
            }
        }
        for row_num in sorted_delete_rows
    ]
    del_resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
        json={"requests": batch_requests},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"delete {len(sorted_delete_rows)} invalid evaluator rows in '{tab_name}' ({spreadsheet_id})",
    )
    del_resp.raise_for_status()

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": current_preview["employee_id"],
        "deleted_row_numbers": sorted_delete_rows,
        "deleted_count": len(sorted_delete_rows),
    }


def find_missing_supervisor_candidates(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_ids: list[str] | set[str] | None = None,
    default_year: str = "",
    default_round: str = "",
    tab_name: str = "master_evaluations",
    team_member_tab: str = "team_member",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
    global_direct_reports: dict[str, list[str] | set[str]] | None = None,
    global_users_df: pd.DataFrame | None = None,
    collected_evals_df: pd.DataFrame | None = None,
    not_working_ids: set[str] | None = None,
) -> dict:
    """Find missing Supervisor evaluators via direct sources and analytical org/peer consensus."""
    from collections import Counter

    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")

    def _read_tab(tab: str) -> list[list]:
        rng = f"'{tab}'!A:ZZ"
        resp = call_with_429_retry(
            gc.http_client.request,
            "get",
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{rng}",
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"read '{tab}' for missing supervisor lookup ({spreadsheet_id})",
        )
        resp.raise_for_status()
        return resp.json().get("values", [])

    blocked_ids = {
        _normalize_roster_user_id(x)
        for x in (not_working_ids or set())
        if str(x).strip()
    }
    blocked_ids.discard("")

    # Build global_direct_reports inverted index (sub_id -> sup_id) and direct-reports map
    gdr_sup_by_uid: dict[str, str] = {}
    gdr_subs_by_sup: dict[str, set[str]] = {}
    if isinstance(global_direct_reports, dict):
        for raw_sup, raw_subs in global_direct_reports.items():
            sup_norm = _normalize_roster_user_id(str(raw_sup or ""))
            if not sup_norm:
                continue
            for raw_sub in (raw_subs or []):
                sub_norm = _normalize_roster_user_id(str(raw_sub or ""))
                if sub_norm and sub_norm != sup_norm:
                    gdr_subs_by_sup.setdefault(sup_norm, set()).add(sub_norm)
                    gdr_sup_by_uid.setdefault(sub_norm, sup_norm)

    # Build global_users_df lookup
    global_info_by_uid: dict[str, dict[str, str]] = {}
    global_sup_by_uid: dict[str, str] = {}
    if global_users_df is not None and not global_users_df.empty and "user_id" in global_users_df.columns:
        for _, urow in global_users_df.iterrows():
            uid = _normalize_roster_user_id(str(urow.get("user_id", "")))
            if not uid:
                continue
            st_low = str(urow.get("status", "working") or "working").strip().lower()
            if st_low in _NON_WORKING_ROSTER_STATUSES:
                blocked_ids.add(uid)
                continue
            global_info_by_uid[uid] = {
                "name": str(urow.get("user_eng_name") or urow.get("user_name") or urow.get("user_kh_name") or "").strip(),
                "club": str(urow.get("club") or urow.get("user_club") or "").strip(),
                "team": str(urow.get("team") or urow.get("user_team") or "").strip(),
            }
            g_sup = _normalize_roster_user_id(str(urow.get("user_supervisor_id", "")))
            if g_sup and g_sup != uid:
                global_sup_by_uid[uid] = g_sup

    # Build cross-team collected evaluations lookup (if Step 3 data is available)
    collected_reverse_sup_by_emp: dict[str, str] = {}
    collected_sup_by_emp: dict[str, str] = {}
    collected_peers_by_emp: dict[str, set[str]] = {}
    collected_info_by_uid: dict[str, dict[str, str]] = {}
    if (
        collected_evals_df is not None
        and not collected_evals_df.empty
        and {"employee_user_id", "evaluator_user_id", "relationship_type"}.issubset(collected_evals_df.columns)
    ):
        has_col_status = "status" in collected_evals_df.columns
        for _, crow in collected_evals_df.iterrows():
            if has_col_status and str(crow.get("status", "")).strip().upper() != "ACTIVE":
                continue
            c_emp = _normalize_roster_user_id(str(crow.get("employee_user_id", "")))
            c_eval = _normalize_roster_user_id(str(crow.get("evaluator_user_id", "")))
            if not (c_emp and c_eval and c_emp != c_eval):
                continue
            if c_emp not in collected_info_by_uid:
                collected_info_by_uid[c_emp] = {
                    "name": str(crow.get("employee_name", "") or "").strip(),
                    "club": str(crow.get("employee_club", "") or "").strip(),
                    "team": str(crow.get("employee_team", "") or "").strip(),
                }
            if c_eval not in collected_info_by_uid:
                collected_info_by_uid[c_eval] = {
                    "name": str(crow.get("evaluator_name", "") or "").strip(),
                    "club": str(crow.get("evaluator_club", "") or "").strip(),
                    "team": str(crow.get("evaluator_team", "") or "").strip(),
                }
            c_rel, _, _ = normalize_relationship_type(str(crow.get("relationship_type", "")))
            if c_rel == "Supervisor":
                collected_sup_by_emp.setdefault(c_emp, c_eval)
            elif c_rel == "Subordinate":
                collected_reverse_sup_by_emp.setdefault(c_eval, c_emp)
            elif c_rel == "Peer":
                collected_peers_by_emp.setdefault(c_emp, set()).add(c_eval)
                collected_peers_by_emp.setdefault(c_eval, set()).add(c_emp)

    tm_values = _read_tab(team_member_tab)
    tm_hdr_idx, tm_headers = _detect_worksheet_header(
        tm_values,
        required_headers=("user_id", "user_supervisor_id"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=team_member_tab,
    )
    tm_max_len = len(tm_headers)
    tm_info_by_uid: dict[str, dict[str, str]] = {}
    tm_sup_by_uid: dict[str, str] = {}
    for raw_row in tm_values[tm_hdr_idx + 1 :]:
        padded = (list(raw_row) + [""] * (tm_max_len - len(raw_row)))[:tm_max_len]
        rmap = {
            tm_headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(tm_max_len)
            if tm_headers[idx]
        }
        uid = _normalize_roster_user_id(rmap.get("user_id", ""))
        if not uid:
            continue
        st_low = str(rmap.get("status", "") or "").strip().lower()
        if st_low in _NON_WORKING_ROSTER_STATUSES:
            blocked_ids.add(uid)
        tm_info_by_uid[uid] = {
            "name": (
                rmap.get("user_eng_name")
                or rmap.get("user_name")
                or rmap.get("user_kh_name")
                or global_info_by_uid.get(uid, {}).get("name", "")
            ),
            "club": (
                rmap.get("club")
                or rmap.get("user_club")
                or global_info_by_uid.get(uid, {}).get("club", "")
            ),
            "team": (
                rmap.get("team")
                or rmap.get("user_team")
                or global_info_by_uid.get(uid, {}).get("team", "")
            ),
        }
        sup = _normalize_roster_user_id(rmap.get("user_supervisor_id", ""))
        if sup and sup != uid:
            tm_sup_by_uid[uid] = sup

    me_values = _read_tab(tab_name)
    me_hdr_idx, me_headers = _detect_worksheet_header(
        me_values,
        required_headers=("employee_user_id", "evaluator_user_id", "relationship_type"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=tab_name,
    )
    me_max_len = len(me_headers)
    has_status = "status" in me_headers
    existing_active_sups: set[str] = set()
    me_active_sup_by_emp: dict[str, str] = {}
    reverse_sup_by_emp: dict[str, str] = {}
    me_subs_by_emp: dict[str, set[str]] = {}
    me_peers_by_emp: dict[str, set[str]] = {}
    me_info_by_uid: dict[str, dict[str, str]] = {}

    for raw_row in me_values[me_hdr_idx + 1 :]:
        padded = (list(raw_row) + [""] * (me_max_len - len(raw_row)))[:me_max_len]
        rmap = {
            me_headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(me_max_len)
            if me_headers[idx]
        }
        if is_template_or_empty_evaluation_row(rmap):
            continue
        emp_id = _normalize_roster_user_id(rmap.get("employee_user_id", ""))
        eval_id = _normalize_roster_user_id(rmap.get("evaluator_user_id", ""))
        if emp_id and emp_id not in me_info_by_uid:
            me_info_by_uid[emp_id] = {
                "name": rmap.get("employee_name", ""),
                "club": rmap.get("employee_club", ""),
                "team": rmap.get("employee_team", ""),
            }
        if eval_id and eval_id not in me_info_by_uid:
            me_info_by_uid[eval_id] = {
                "name": rmap.get("evaluator_name", ""),
                "club": rmap.get("evaluator_club", ""),
                "team": rmap.get("evaluator_team", ""),
            }
        if has_status and str(rmap.get("status", "")).strip().upper() != "ACTIVE":
            continue
        canon_rel, _, _ = normalize_relationship_type(rmap.get("relationship_type", ""))
        if canon_rel == "Supervisor" and emp_id and eval_id and emp_id != eval_id:
            existing_active_sups.add(emp_id)
            me_active_sup_by_emp.setdefault(emp_id, eval_id)
            me_subs_by_emp.setdefault(eval_id, set()).add(emp_id)
        elif canon_rel == "Subordinate" and emp_id and eval_id and eval_id != emp_id:
            reverse_sup_by_emp.setdefault(eval_id, emp_id)
            me_subs_by_emp.setdefault(emp_id, set()).add(eval_id)
        elif canon_rel == "Peer" and emp_id and eval_id and emp_id != eval_id:
            me_peers_by_emp.setdefault(emp_id, set()).add(eval_id)
            me_peers_by_emp.setdefault(eval_id, set()).add(emp_id)

    def _known_sup_for(uid: str) -> str:
        return (
            me_active_sup_by_emp.get(uid)
            or tm_sup_by_uid.get(uid)
            or gdr_sup_by_uid.get(uid)
            or global_sup_by_uid.get(uid)
            or collected_sup_by_emp.get(uid)
            or collected_reverse_sup_by_emp.get(uid)
            or ""
        )

    def _subordinates_of(uid: str) -> set[str]:
        subs: set[str] = set(me_subs_by_emp.get(uid, set()))
        subs.update(gdr_subs_by_sup.get(uid, set()))
        for sub_u, sup_u in tm_sup_by_uid.items():
            if sup_u == uid:
                subs.add(sub_u)
        for sub_u, sup_u in global_sup_by_uid.items():
            if sup_u == uid:
                subs.add(sub_u)
        return subs

    def _meta_for(uid: str) -> dict[str, str]:
        return (
            tm_info_by_uid.get(uid)
            or global_info_by_uid.get(uid)
            or me_info_by_uid.get(uid)
            or collected_info_by_uid.get(uid)
            or {}
        )

    if employee_ids:
        target_emps = sorted(
            {_normalize_roster_user_id(e) for e in employee_ids if str(e).strip()}
        )
    else:
        target_emps = sorted(uid for uid in tm_info_by_uid if uid not in existing_active_sups)

    candidates: list[dict] = []
    for emp_id in target_emps:
        if emp_id in existing_active_sups:
            continue

        emp_subs = _subordinates_of(emp_id)

        def _is_valid_sup(cand: str) -> bool:
            return bool(cand) and cand != emp_id and cand not in blocked_ids and cand not in emp_subs

        sup_id = ""
        source = ""
        confidence = "None"

        # 1. Direct: team_member.user_supervisor_id
        cand = tm_sup_by_uid.get(emp_id, "")
        if _is_valid_sup(cand):
            sup_id, source, confidence = cand, "team_member.user_supervisor_id", "High"

        # 2. Direct: master_evaluations (reverse Subordinate)
        if not sup_id:
            cand = reverse_sup_by_emp.get(emp_id, "")
            if _is_valid_sup(cand):
                sup_id, source, confidence = cand, "master_evaluations (reverse Subordinate)", "High"

        # 3. Direct: snapshot global_direct_reports (cross-team)
        if not sup_id:
            cand = gdr_sup_by_uid.get(emp_id, "")
            if _is_valid_sup(cand):
                sup_id, source, confidence = cand, "Snapshot global_direct_reports (cross-team)", "High"

        # 4. Direct: baseline_users.user_supervisor_id
        if not sup_id:
            cand = global_sup_by_uid.get(emp_id, "")
            if _is_valid_sup(cand):
                sup_id, source, confidence = cand, "baseline_users.user_supervisor_id", "High"

        # 5. Direct: cross-team collected evaluations (reverse Subordinate)
        if not sup_id:
            cand = collected_reverse_sup_by_emp.get(emp_id, "")
            if _is_valid_sup(cand):
                sup_id, source, confidence = (
                    cand,
                    "Collected evaluations (cross-team reverse Subordinate)",
                    "High",
                )

        # 6. Analytical: Peer consensus (majority supervisor of employee's peers)
        if not sup_id:
            peer_ids = (
                (me_peers_by_emp.get(emp_id, set()) | collected_peers_by_emp.get(emp_id, set()))
                - {emp_id}
                - blocked_ids
            )
            peer_sup_votes: Counter[str] = Counter()
            for p_uid in peer_ids:
                p_sup = _known_sup_for(p_uid)
                if _is_valid_sup(p_sup):
                    peer_sup_votes[p_sup] += 1
            if peer_sup_votes:
                top_items = peer_sup_votes.most_common(2)
                top_sup, top_cnt = top_items[0]
                is_unique_winner = len(top_items) == 1 or top_cnt > top_items[1][1]
                total_votes = sum(peer_sup_votes.values())
                if is_unique_winner and top_cnt >= 1:
                    sup_id = top_sup
                    source = f"Inferred (Peer consensus: {top_cnt}/{total_votes} peers)"
                    confidence = "Medium"

        # 7. Analytical: Team majority supervisor (for non-manager staff without direct reports)
        if not sup_id and not emp_subs:
            team_sup_votes: Counter[str] = Counter()
            for tm_uid in tm_info_by_uid:
                if tm_uid == emp_id or tm_uid in blocked_ids:
                    continue
                t_sup = me_active_sup_by_emp.get(tm_uid) or tm_sup_by_uid.get(tm_uid) or ""
                if _is_valid_sup(t_sup):
                    team_sup_votes[t_sup] += 1
            if team_sup_votes:
                top_items = team_sup_votes.most_common(2)
                top_sup, top_cnt = top_items[0]
                total_votes = sum(team_sup_votes.values())
                is_unique_majority = (
                    (len(top_items) == 1 or top_cnt > top_items[1][1])
                    and top_cnt * 2 > total_votes
                )
                if is_unique_majority:
                    sup_id = top_sup
                    source = f"Inferred (Team majority supervisor: {top_cnt}/{total_votes} members)"
                    confidence = "Medium"

        if not source:
            source = "Not found (enter manually)"

        emp_meta = _meta_for(emp_id)
        sup_meta = _meta_for(sup_id) if sup_id else {}
        candidates.append(
            {
                "employee_user_id": emp_id,
                "employee_name": emp_meta.get("name", ""),
                "employee_club": emp_meta.get("club", ""),
                "employee_team": emp_meta.get("team", ""),
                "supervisor_user_id": sup_id,
                "supervisor_name": sup_meta.get("name", ""),
                "supervisor_club": sup_meta.get("club", ""),
                "supervisor_team": sup_meta.get("team", ""),
                "source": source,
                "confidence": confidence,
                "year": str(default_year).strip(),
                "round": str(default_round).strip(),
            }
        )

    matched_count = sum(1 for c in candidates if c["supervisor_user_id"])
    combined_user_info = {**collected_info_by_uid, **me_info_by_uid, **global_info_by_uid, **tm_info_by_uid}
    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "headers": me_headers,
        "rows": candidates,
        "matched_count": matched_count,
        "total_count": len(candidates),
        "tm_info_by_uid": tm_info_by_uid,
        "me_info_by_uid": me_info_by_uid,
        "user_info_by_uid": combined_user_info,
        "fingerprint": compute_roster_preview_fingerprint(candidates),
    }


def add_missing_supervisor_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    rows_to_add: list[dict],
    expected_fingerprint: str,
    employee_ids: list[str] | set[str] | None = None,
    default_year: str = "",
    default_round: str = "",
    tab_name: str = "master_evaluations",
    team_member_tab: str = "team_member",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
    global_direct_reports: dict[str, list[str] | set[str]] | None = None,
    global_users_df: pd.DataFrame | None = None,
    collected_evals_df: pd.DataFrame | None = None,
    not_working_ids: set[str] | None = None,
) -> dict:
    """Append missing Supervisor evaluation rows to master_evaluations after stale-preview validation."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    clean_items: list[dict[str, str]] = []
    for item in rows_to_add:
        emp_id = _normalize_roster_user_id(item.get("employee_user_id", ""))
        sup_id = _normalize_roster_user_id(item.get("supervisor_user_id", ""))
        if not emp_id or not sup_id:
            continue
        if emp_id == sup_id:
            raise ValueError(f"Employee '{emp_id}' cannot be their own supervisor.")
        clean_items.append(
            {
                "employee_user_id": emp_id,
                "supervisor_user_id": sup_id,
                "year": str(item.get("year") or default_year).strip(),
                "round": str(item.get("round") or default_round).strip(),
            }
        )
    if not clean_items:
        raise ValueError("No valid employee/supervisor pairs provided to add.")

    current_preview = find_missing_supervisor_candidates(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_ids=employee_ids,
        default_year=default_year,
        default_round=default_round,
        tab_name=tab_name,
        team_member_tab=team_member_tab,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        global_direct_reports=global_direct_reports,
        global_users_df=global_users_df,
        collected_evals_df=collected_evals_df,
        not_working_ids=not_working_ids,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations or team_member changed since preview. "
            "Reload missing-supervisor preview before adding rows."
        )

    headers = current_preview["headers"]
    user_info = current_preview.get("user_info_by_uid") or {}
    tm_info = current_preview["tm_info_by_uid"]
    me_info = current_preview["me_info_by_uid"]

    append_values: list[list[str]] = []
    for item in clean_items:
        emp_id = item["employee_user_id"]
        sup_id = item["supervisor_user_id"]
        emp_meta = user_info.get(emp_id) or tm_info.get(emp_id) or me_info.get(emp_id) or {}
        sup_meta = user_info.get(sup_id) or tm_info.get(sup_id) or me_info.get(sup_id) or {}
        row_dict = {
            "employee_user_id": emp_id,
            "employee_name": emp_meta.get("name", ""),
            "employee_club": emp_meta.get("club", ""),
            "employee_team": emp_meta.get("team", ""),
            "evaluator_user_id": sup_id,
            "evaluator_name": sup_meta.get("name", ""),
            "evaluator_club": sup_meta.get("club", ""),
            "evaluator_team": sup_meta.get("team", ""),
            "relationship_type": "Supervisor",
            "strength": "1",
            "status": "ACTIVE",
            "year": item["year"],
            "evaluation_year": item["year"],
            "round": item["round"],
            "evaluation_round": item["round"],
        }
        append_values.append([row_dict.get(h, "") for h in headers])

    app_resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/'{tab_name}'!A1:append",
        params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
        json={"values": append_values},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"append {len(append_values)} missing supervisor row(s) in '{tab_name}' ({spreadsheet_id})",
    )
    app_resp.raise_for_status()

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "added_count": len(append_values),
        "added_rows": clean_items,
    }


def find_extra_supervisor_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str,
    tab_name: str = "master_evaluations",
    team_member_tab: str = "team_member",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Inspect master_evaluations for active Supervisor rows for an employee (INVALID_SUPERVISOR_COUNT)."""

    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    target_emp = _normalize_roster_user_id(employee_id)
    if not target_emp:
        raise ValueError("employee_id must be non-empty.")

    def _read_tab(tab: str) -> list[list]:
        rng = f"'{tab}'!A:ZZ"
        resp = call_with_429_retry(
            gc.http_client.request,
            "get",
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{rng}",
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"read '{tab}' for extra supervisor preview ({spreadsheet_id})",
        )
        resp.raise_for_status()
        return resp.json().get("values", [])

    roster_sup_id = ""
    tm_names: dict[str, str] = {}
    try:
        tm_values = _read_tab(team_member_tab)
        tm_hdr_idx, tm_headers = _detect_worksheet_header(
            tm_values,
            required_headers=("user_id", "user_supervisor_id"),
            max_header_scan_rows=max_header_scan_rows,
            tab_label=team_member_tab,
        )
        uid_idx = tm_headers.index("user_id")
        sup_idx = tm_headers.index("user_supervisor_id")
        name_idx = tm_headers.index("user_name") if "user_name" in tm_headers else None
        for raw_row in tm_values[tm_hdr_idx + 1 :]:
            uid = _normalize_roster_user_id(raw_row[uid_idx]) if uid_idx < len(raw_row) else ""
            if not uid:
                continue
            if name_idx is not None and name_idx < len(raw_row):
                uname = str(raw_row[name_idx]).strip()
                if uname:
                    tm_names[uid] = uname
            if uid == target_emp:
                roster_sup_id = _normalize_roster_user_id(raw_row[sup_idx]) if sup_idx < len(raw_row) else ""
    except Exception:
        roster_sup_id = ""

    me_values = _read_tab(tab_name)
    header_idx, headers = _detect_worksheet_header(
        me_values,
        required_headers=("employee_user_id", "evaluator_user_id", "relationship_type"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=tab_name,
    )
    max_len = len(headers)
    has_status = "status" in headers

    matching_rows: list[dict] = []
    employee_name = tm_names.get(target_emp, "")
    roster_sup_name = tm_names.get(roster_sup_id, "") if roster_sup_id else ""
    for offset, raw_row in enumerate(me_values[header_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        row_map = {
            headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if headers[idx]
        }
        if is_template_or_empty_evaluation_row(row_map):
            continue

        norm_emp = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
        if norm_emp != target_emp:
            continue
        if not employee_name and row_map.get("employee_name"):
            employee_name = str(row_map["employee_name"]).strip()

        canon_rel, _, _ = normalize_relationship_type(row_map.get("relationship_type", ""))
        if canon_rel != "Supervisor":
            continue

        if has_status and str(row_map.get("status", "")).strip().upper() != "ACTIVE":
            continue

        norm_eval = _normalize_roster_user_id(row_map.get("evaluator_user_id", ""))
        eval_name = str(row_map.get("evaluator_name", "")).strip() or tm_names.get(norm_eval, "")
        if roster_sup_id and norm_eval == roster_sup_id and eval_name and not roster_sup_name:
            roster_sup_name = eval_name

        record: dict[str, object] = {
            "sheet_row_number": header_idx + 2 + offset,
        }
        for field in _EVALUATION_YEAR_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["employee_user_id"] = norm_emp
        record["employee_name"] = employee_name
        record["evaluator_user_id"] = norm_eval
        record["evaluator_name"] = eval_name
        record["matches_team_member_supervisor"] = bool(roster_sup_id and norm_eval == roster_sup_id)
        record["raw_values"] = ["" if cell is None else str(cell).strip() for cell in padded]
        matching_rows.append(record)

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": target_emp,
        "employee_name": employee_name,
        "roster_supervisor_id": roster_sup_id,
        "roster_supervisor_name": roster_sup_name,
        "header_row_number": header_idx + 1,
        "headers": headers,
        "rows": matching_rows,
        "match_count": len(matching_rows),
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def delete_extra_supervisor_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str,
    keep_row_number: int,
    delete_row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    tab_name: str = "master_evaluations",
    team_member_tab: str = "team_member",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely delete extra active Supervisor rows in master_evaluations, keeping exactly one."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    keep_row = int(keep_row_number)
    delete_rows = [int(r) for r in delete_row_numbers]
    if not delete_rows:
        raise ValueError("delete_row_numbers must be non-empty.")
    if len(set(delete_rows)) != len(delete_rows):
        raise ValueError("delete_row_numbers must not contain duplicate row numbers.")
    if keep_row in delete_rows:
        raise ValueError("keep_row_number must not be included in delete_row_numbers.")

    current_preview = find_extra_supervisor_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_id=employee_id,
        tab_name=tab_name,
        team_member_tab=team_member_tab,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations Supervisor rows changed since preview. "
            "Reload Supervisor rows before deleting."
        )
    if current_preview["match_count"] < 2:
        raise ValueError(
            f"Expected at least 2 active Supervisor rows for '{current_preview['employee_id']}', "
            f"found {current_preview['match_count']}."
        )

    current_row_numbers = {int(r["sheet_row_number"]) for r in current_preview["rows"]}
    if keep_row not in current_row_numbers:
        raise ValueError(
            f"keep_row_number {keep_row} does not match any active Supervisor row for '{current_preview['employee_id']}'."
        )
    expected_delete_set = current_row_numbers - {keep_row}
    if set(delete_rows) != expected_delete_set:
        raise ValueError(
            f"delete_row_numbers {sorted(delete_rows)} must equal {sorted(expected_delete_set)}."
        )

    sheet_id = _get_worksheet_sheet_id(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        tab_name=tab_name,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    sorted_delete_rows = sorted(delete_rows, reverse=True)
    batch_requests = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": sheet_id,
                    "dimension": "ROWS",
                    "startIndex": row_num - 1,
                    "endIndex": row_num,
                }
            }
        }
        for row_num in sorted_delete_rows
    ]
    del_resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
        json={"requests": batch_requests},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"delete {len(sorted_delete_rows)} extra supervisor row(s) in '{tab_name}' ({spreadsheet_id})",
    )
    del_resp.raise_for_status()

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": current_preview["employee_id"],
        "kept_row_number": keep_row,
        "deleted_row_numbers": sorted_delete_rows,
        "deleted_count": len(sorted_delete_rows),
    }


def find_duplicate_relationship_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str | None = None,
    default_year: str = "",
    default_round: str = "",
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Inspect master_evaluations for duplicate active 5-tuple (year, round, emp, eval, rel) rows."""

    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")

    target_emp = ""
    if employee_id is not None and str(employee_id).strip():
        target_emp = _normalize_roster_user_id(employee_id)

    range_name = f"'{tab_name}'!A:ZZ"
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_name}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read '{tab_name}' for duplicate relationship preview ({spreadsheet_id})",
    )
    resp.raise_for_status()
    values = resp.json().get("values", [])

    header_idx, headers = _detect_worksheet_header(
        values,
        required_headers=("employee_user_id", "evaluator_user_id", "relationship_type"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=tab_name,
    )
    max_len = len(headers)
    has_status = "status" in headers

    seen_5tuple: dict[tuple[str, str, str, str, str], int] = {}
    matching_rows: list[dict] = []
    dup_groups: set[tuple[str, str, str, str, str]] = set()

    for offset, raw_row in enumerate(values[header_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        row_map = {
            headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if headers[idx]
        }
        if is_template_or_empty_evaluation_row(row_map):
            continue
        if has_status and str(row_map.get("status", "")).strip().upper() != "ACTIVE":
            continue

        norm_emp = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
        norm_eval = _normalize_roster_user_id(row_map.get("evaluator_user_id", ""))
        canon_rel, _, _ = normalize_relationship_type(row_map.get("relationship_type", ""))
        if not norm_emp or not norm_eval or canon_rel is None:
            continue
        if target_emp and norm_emp != target_emp:
            continue

        row_year = str(row_map.get("year") or row_map.get("evaluation_year") or default_year).strip()
        row_round = str(row_map.get("round") or row_map.get("evaluation_round") or default_round).strip()
        dup_key = (row_year, row_round, norm_emp, norm_eval, canon_rel)
        sheet_row_num = header_idx + 2 + offset

        if dup_key not in seen_5tuple:
            seen_5tuple[dup_key] = sheet_row_num
            continue

        dup_groups.add(dup_key)
        record: dict[str, object] = {
            "sheet_row_number": sheet_row_num,
            "kept_row_number": seen_5tuple[dup_key],
        }
        for field in _EVALUATION_YEAR_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["employee_user_id"] = norm_emp
        record["evaluator_user_id"] = norm_eval
        record["relationship_type"] = canon_rel
        record["year"] = row_year
        record["round"] = row_round
        record["raw_values"] = ["" if cell is None else str(cell).strip() for cell in padded]
        matching_rows.append(record)

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": target_emp,
        "header_row_number": header_idx + 1,
        "headers": headers,
        "rows": matching_rows,
        "duplicate_group_count": len(dup_groups),
        "match_count": len(matching_rows),
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def delete_duplicate_relationship_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    default_year: str = "",
    default_round: str = "",
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely delete duplicate 5-tuple relationship rows in master_evaluations (keeping the earliest row)."""
    if not str(spreadsheet_id).strip():
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(spreadsheet_id)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    target_rows = [int(r) for r in row_numbers]
    if not target_rows:
        raise ValueError("row_numbers must be non-empty.")
    if len(set(target_rows)) != len(target_rows):
        raise ValueError("row_numbers must not contain duplicate row numbers.")

    current_preview = find_duplicate_relationship_rows(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        employee_id=employee_id,
        default_year=default_year,
        default_round=default_round,
        tab_name=tab_name,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations rows changed since preview. "
            "Reload duplicate relationship rows before deleting."
        )

    current_row_numbers = {int(r["sheet_row_number"]) for r in current_preview["rows"]}
    if not current_row_numbers:
        raise ValueError("No duplicate relationship rows remain to delete.")
    if set(target_rows) != current_row_numbers:
        raise ValueError(
            f"row_numbers {sorted(target_rows)} must match previewed duplicate rows "
            f"{sorted(current_row_numbers)}."
        )

    sheet_id = _get_worksheet_sheet_id(
        gc=gc,
        spreadsheet_id=spreadsheet_id,
        tab_name=tab_name,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    sorted_delete_rows = sorted(target_rows, reverse=True)
    batch_requests = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": sheet_id,
                    "dimension": "ROWS",
                    "startIndex": row_num - 1,
                    "endIndex": row_num,
                }
            }
        }
        for row_num in sorted_delete_rows
    ]
    del_resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
        json={"requests": batch_requests},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"delete {len(sorted_delete_rows)} duplicate relationship row(s) in '{tab_name}' ({spreadsheet_id})",
    )
    del_resp.raise_for_status()

    return {
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "employee_id": current_preview["employee_id"],
        "deleted_row_numbers": sorted_delete_rows,
        "deleted_count": len(sorted_delete_rows),
    }


_VALID_RELATIONSHIP_TYPES = ("Peer", "Supervisor", "Subordinate")


def _count_non_empty_evaluation_records(values: list[list[str]]) -> tuple[int, list[str], bool]:
    """Return (record_count, missing_eval_headers, row1_is_data) for raw master_evaluations values."""
    from src.config import EVALUATION_COLUMNS

    if not values:
        return 0, list(EVALUATION_COLUMNS), False

    row1 = [str(c).strip() for c in values[0]]
    eval_set = set(EVALUATION_COLUMNS)
    overlap = [c for c in row1 if c in eval_set]
    missing_headers = [c for c in EVALUATION_COLUMNS if c not in set(row1)]

    row1_is_data = False
    if not overlap and any(row1):
        first_cell = row1[0] if len(row1) > 0 else ""
        fifth_cell = row1[4] if len(row1) > 4 else ""
        _, err1 = validate_employee_id(first_cell) if first_cell else (None, "empty")
        _, err5 = validate_employee_id(fifth_cell) if fifth_cell else (None, "empty")
        if err1 is None or err5 is None:
            row1_is_data = True

    data_rows = values if row1_is_data else values[1:]
    col_idx_emp = row1.index("employee_user_id") if "employee_user_id" in row1 else 0
    col_idx_eval = row1.index("evaluator_user_id") if "evaluator_user_id" in row1 else (4 if len(EVALUATION_COLUMNS) > 4 else 1)

    record_count = 0
    for raw_row in data_rows:
        if not any(str(cell).strip() for cell in raw_row):
            continue
        emp_val = str(raw_row[col_idx_emp]).strip() if col_idx_emp < len(raw_row) else ""
        eval_val = str(raw_row[col_idx_eval]).strip() if col_idx_eval < len(raw_row) else ""
        probe = {"employee_user_id": emp_val, "evaluator_user_id": eval_val}
        if is_template_or_empty_evaluation_row(probe):
            continue
        record_count += 1

    return record_count, missing_headers, row1_is_data


def _count_non_empty_team_member_records(values: list[list[str]]) -> tuple[int, list[str], bool]:
    """Return (record_count, missing_required_tm_headers, row1_is_data) for raw team_member values."""
    from src.config import STANDARDIZED_USER_COLUMNS

    req_tm = ("user_id", "user_eng_name", "club", "team")
    if not values:
        return 0, list(req_tm), False

    row1 = [str(c).strip() for c in values[0]]
    overlap = [c for c in row1 if c in set(STANDARDIZED_USER_COLUMNS)]
    missing_req = [c for c in req_tm if c not in set(row1)]

    row1_is_data = False
    if not overlap and any(row1):
        first_cell = row1[0]
        _, err1 = validate_employee_id(first_cell) if first_cell else (None, "empty")
        if err1 is None:
            row1_is_data = True

    data_rows = values if row1_is_data else values[1:]
    uid_idx = row1.index("user_id") if "user_id" in row1 else 0
    cnt = 0
    for raw_row in data_rows:
        uid_val = str(raw_row[uid_idx]).strip() if uid_idx < len(raw_row) else ""
        if uid_val and uid_val.lower() not in {"user_id", "example", "sample", "template"}:
            cnt += 1
    return cnt, missing_req, row1_is_data


def inspect_team_sheet_header_and_records(
    gc: gspread.Client,
    spreadsheet_id: str,
    max_retries: int = 3,
) -> dict:
    """Inspect a team spreadsheet's accessibility, required headers, and relationship record count."""
    from src.config import EVALUATION_COLUMNS

    sid = str(spreadsheet_id or "").strip()
    if not sid:
        fp_empty = hashlib.sha256(b"missing_sid").hexdigest()
        return {
            "spreadsheet_id": "",
            "accessible": False,
            "spreadsheet_title": "",
            "access_error": "Spreadsheet ID is blank.",
            "tab_titles": [],
            "me_exists": False,
            "tm_exists": False,
            "me_missing_headers": list(EVALUATION_COLUMNS),
            "tm_missing_headers": ["user_id", "user_eng_name", "club", "team"],
            "me_row1_is_data": False,
            "tm_row1_is_data": False,
            "relation_record_count": 0,
            "team_member_record_count": 0,
            "can_add_headers": False,
            "can_delete_team": True,
            "recommended_action": "delete_team",
            "fingerprint": fp_empty,
        }

    try:
        sh = call_with_429_retry(
            gc.open_by_key,
            sid,
            max_retries=max_retries,
            retry_forever=False,
            context=f"inspect team spreadsheet ({sid})",
        )
        worksheets = call_with_429_retry(
            sh.worksheets,
            max_retries=max_retries,
            retry_forever=False,
            context=f"list worksheets ({sid})",
        )
    except Exception as exc:
        fp_payload = json.dumps({"sid": sid, "accessible": False}, sort_keys=True)
        return {
            "spreadsheet_id": sid,
            "accessible": False,
            "spreadsheet_title": "",
            "access_error": f"{type(exc).__name__}: {exc}",
            "tab_titles": [],
            "me_exists": False,
            "tm_exists": False,
            "me_missing_headers": list(EVALUATION_COLUMNS),
            "tm_missing_headers": ["user_id", "user_eng_name", "club", "team"],
            "me_row1_is_data": False,
            "tm_row1_is_data": False,
            "relation_record_count": 0,
            "team_member_record_count": 0,
            "can_add_headers": False,
            "can_delete_team": True,
            "recommended_action": "delete_team",
            "fingerprint": hashlib.sha256(fp_payload.encode("utf-8")).hexdigest(),
        }

    ws_by_title = {ws.title: ws for ws in worksheets}
    tab_titles = list(ws_by_title.keys())
    me_exists = "master_evaluations" in ws_by_title
    tm_exists = "team_member" in ws_by_title

    me_values: list[list[str]] = []
    if me_exists:
        me_values = call_with_429_retry(
            ws_by_title["master_evaluations"].get_all_values,
            max_retries=max_retries,
            retry_forever=False,
            context=f"read master_evaluations ({sid})",
        ) or []
    tm_values: list[list[str]] = []
    if tm_exists:
        tm_values = call_with_429_retry(
            ws_by_title["team_member"].get_all_values,
            max_retries=max_retries,
            retry_forever=False,
            context=f"read team_member ({sid})",
        ) or []

    rel_count, me_missing, me_row1_is_data = _count_non_empty_evaluation_records(me_values)
    tm_count, tm_missing, tm_row1_is_data = _count_non_empty_team_member_records(tm_values)

    fp_payload = json.dumps(
        {
            "sid": sid,
            "accessible": True,
            "tabs": sorted(tab_titles),
            "me_r1": me_values[0] if me_values else [],
            "tm_r1": tm_values[0] if tm_values else [],
            "rel_count": rel_count,
            "tm_count": tm_count,
        },
        sort_keys=True,
    )
    can_delete = rel_count == 0
    recommended = "delete_team" if rel_count == 0 else "add_headers"

    return {
        "spreadsheet_id": sid,
        "accessible": True,
        "spreadsheet_title": str(getattr(sh, "title", "") or ""),
        "access_error": "",
        "tab_titles": tab_titles,
        "me_exists": me_exists,
        "tm_exists": tm_exists,
        "me_missing_headers": me_missing,
        "tm_missing_headers": tm_missing,
        "me_row1_is_data": me_row1_is_data,
        "tm_row1_is_data": tm_row1_is_data,
        "relation_record_count": rel_count,
        "team_member_record_count": tm_count,
        "can_add_headers": True,
        "can_delete_team": can_delete,
        "recommended_action": recommended,
        "fingerprint": hashlib.sha256(fp_payload.encode("utf-8")).hexdigest(),
    }


def repair_team_sheet_headers(
    gc: gspread.Client,
    spreadsheet_id: str,
    expected_fingerprint: str,
    max_retries: int = 3,
) -> dict:
    """Non-destructively create or restore canonical headers on team_member and master_evaluations."""
    from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS

    sid = str(spreadsheet_id or "").strip()
    if not sid:
        raise ValueError("Spreadsheet ID is required to add or restore headers.")
    _assert_not_protected_system_spreadsheet(sid)

    current = inspect_team_sheet_header_and_records(gc, sid, max_retries=max_retries)
    if not current["accessible"]:
        raise RuntimeError(
            f"Cannot add headers because spreadsheet '{sid}' is inaccessible: {current['access_error']}"
        )
    if current["fingerprint"] != expected_fingerprint:
        raise RuntimeError(
            "Team spreadsheet changed since preview (stale preview). Please re-inspect before applying headers."
        )

    sh = call_with_429_retry(
        gc.open_by_key,
        sid,
        max_retries=max_retries,
        retry_forever=False,
        context=f"open team spreadsheet for header repair ({sid})",
    )
    ws_by_title = {
        ws.title: ws
        for ws in call_with_429_retry(
            sh.worksheets,
            max_retries=max_retries,
            retry_forever=False,
            context=f"list worksheets for header repair ({sid})",
        )
    }

    repaired_actions: list[str] = []

    def _repair_single_tab(tab_name: str, canonical_cols: list[str], missing_cols: list[str], row1_is_data: bool) -> None:
        if tab_name not in ws_by_title:
            ws_new = call_with_429_retry(
                sh.add_worksheet,
                title=tab_name,
                rows=60,
                cols=max(len(canonical_cols), 12),
                max_retries=max_retries,
                retry_forever=False,
                context=f"create missing worksheet '{tab_name}' ({sid})",
            )
            call_with_429_retry(
                ws_new.update,
                values=[list(canonical_cols)],
                range_name="A1",
                value_input_option="RAW",
                max_retries=max_retries,
                retry_forever=False,
                context=f"write headers to new '{tab_name}' ({sid})",
            )
            repaired_actions.append(f"Created '{tab_name}' with standard headers")
            return

        if not missing_cols:
            return

        ws = ws_by_title[tab_name]
        vals = call_with_429_retry(
            ws.get_all_values,
            max_retries=max_retries,
            retry_forever=False,
            context=f"read '{tab_name}' before header repair ({sid})",
        ) or []
        row1 = [str(c).strip() for c in vals[0]] if vals else []

        if not vals or not any(row1):
            if getattr(ws, "col_count", len(canonical_cols)) < len(canonical_cols):
                call_with_429_retry(
                    ws.resize,
                    rows=max(getattr(ws, "row_count", 60), 60),
                    cols=len(canonical_cols),
                    max_retries=max_retries,
                    retry_forever=False,
                    context=f"resize '{tab_name}' columns ({sid})",
                )
            call_with_429_retry(
                ws.update,
                values=[list(canonical_cols)],
                range_name="A1",
                value_input_option="RAW",
                max_retries=max_retries,
                retry_forever=False,
                context=f"populate Row 1 headers in '{tab_name}' ({sid})",
            )
            repaired_actions.append(f"Added standard Row 1 headers to '{tab_name}'")
        elif row1_is_data:
            if getattr(ws, "col_count", len(canonical_cols)) < len(canonical_cols):
                call_with_429_retry(
                    ws.resize,
                    rows=max(getattr(ws, "row_count", len(vals) + 10), len(vals) + 10),
                    cols=len(canonical_cols),
                    max_retries=max_retries,
                    retry_forever=False,
                    context=f"resize '{tab_name}' before inserting header row ({sid})",
                )
            call_with_429_retry(
                ws.insert_row,
                list(canonical_cols),
                index=1,
                value_input_option="RAW",
                max_retries=max_retries,
                retry_forever=False,
                context=f"insert Row 1 headers above data in '{tab_name}' ({sid})",
            )
            repaired_actions.append(f"Inserted standard header row at Row 1 in '{tab_name}' (preserved existing data)")
        else:
            merged_headers = list(row1)
            for col in canonical_cols:
                if col not in set(merged_headers):
                    merged_headers.append(col)
            if getattr(ws, "col_count", len(merged_headers)) < len(merged_headers):
                call_with_429_retry(
                    ws.resize,
                    rows=max(getattr(ws, "row_count", len(vals) + 10), len(vals) + 10),
                    cols=len(merged_headers),
                    max_retries=max_retries,
                    retry_forever=False,
                    context=f"expand '{tab_name}' columns for missing headers ({sid})",
                )
            call_with_429_retry(
                ws.update,
                values=[merged_headers],
                range_name="A1",
                value_input_option="RAW",
                max_retries=max_retries,
                retry_forever=False,
                context=f"append missing headers in '{tab_name}' ({sid})",
            )
            repaired_actions.append(f"Restored missing header column(s) in '{tab_name}'")

    _repair_single_tab(
        "team_member",
        list(STANDARDIZED_USER_COLUMNS),
        current["tm_missing_headers"],
        bool(current["tm_row1_is_data"]),
    )
    _repair_single_tab(
        "master_evaluations",
        list(EVALUATION_COLUMNS),
        current["me_missing_headers"],
        bool(current["me_row1_is_data"]),
    )

    return {
        "spreadsheet_id": sid,
        "repaired_actions": repaired_actions,
        "relation_record_count": current["relation_record_count"],
    }


def trash_empty_team_spreadsheet(
    gc: gspread.Client,
    spreadsheet_id: str,
    expected_fingerprint: str,
    trash_in_drive: bool = True,
    max_retries: int = 3,
) -> dict:
    """Verify master_evaluations has 0 relationship records and optionally move the spreadsheet to Drive Trash."""
    sid = str(spreadsheet_id or "").strip()
    if sid:
        _assert_not_protected_system_spreadsheet(sid)

    current = inspect_team_sheet_header_and_records(gc, sid, max_retries=max_retries)
    if current["fingerprint"] != expected_fingerprint:
        raise RuntimeError(
            "Team spreadsheet changed since preview (stale preview). Please re-inspect before deleting."
        )
    if current["accessible"] and current["relation_record_count"] > 0:
        raise ValueError(
            f"Refusing to delete team spreadsheet '{sid}': master_evaluations contains "
            f"{current['relation_record_count']} relationship record(s)."
        )

    trashed_in_drive = False
    drive_trash_error: str | None = None
    archived_in_drive = False
    archived_title = ""
    drive_archive_error: str | None = None
    if trash_in_drive and sid and current["accessible"]:
        try:
            resp = call_with_429_retry(
                gc.http_client.request,
                "patch",
                f"https://www.googleapis.com/drive/v3/files/{sid}",
                params={"supportsAllDrives": True},
                json={"trashed": True},
                max_retries=max_retries,
                retry_forever=False,
                context=f"move empty team spreadsheet to Drive trash ({sid})",
            )
            if hasattr(resp, "raise_for_status"):
                resp.raise_for_status()
            trashed_in_drive = True
        except Exception as error:
            drive_trash_error = f"{type(error).__name__}: {error}"
            orig_title = str(current.get("spreadsheet_title") or "").strip()
            candidate_title = (
                orig_title
                if orig_title.startswith("[ARCHIVED]_")
                else f"[ARCHIVED]_{orig_title or sid}"
            )
            try:
                arch_resp = call_with_429_retry(
                    gc.http_client.request,
                    "post",
                    f"https://sheets.googleapis.com/v4/spreadsheets/{sid}:batchUpdate",
                    json={
                        "requests": [
                            {
                                "updateSpreadsheetProperties": {
                                    "properties": {"title": candidate_title},
                                    "fields": "title",
                                }
                            }
                        ]
                    },
                    max_retries=max_retries,
                    retry_forever=False,
                    context=f"rename empty team spreadsheet to '{candidate_title}' ({sid})",
                )
                if hasattr(arch_resp, "raise_for_status"):
                    arch_resp.raise_for_status()
                archived_in_drive = True
                archived_title = candidate_title
            except Exception as arch_error:
                drive_archive_error = f"{type(arch_error).__name__}: {arch_error}"

    return {
        "spreadsheet_id": sid,
        "was_accessible": current["accessible"],
        "trashed_in_drive": trashed_in_drive,
        "drive_trash_error": drive_trash_error,
        "archived_in_drive": archived_in_drive,
        "archived_title": archived_title,
        "drive_archive_error": drive_archive_error,
        "relation_record_count": 0,
    }


def find_no_relationships_candidates(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_ids: list[str] | set[str] | None = None,
    include_teammate_peers: bool = False,
    max_peers_per_employee: int = 5,
    default_year: str = "",
    default_round: str = "",
    global_users_df: pd.DataFrame | None = None,
    not_working_ids: set[str] | None = None,
    tab_name: str = "master_evaluations",
    team_member_tab: str = "team_member",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Discover Supervisor, Subordinate, and optional Teammate Peer candidates for NO_RELATIONSHIPS / INSUFFICIENT_PEERS employees."""
    import hashlib
    import json

    sid = str(spreadsheet_id or "").strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")

    def _read_tab(tab: str) -> list[list]:
        rng = f"'{tab}'!A:ZZ"
        resp = call_with_429_retry(
            gc.http_client.request,
            "get",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/{rng}",
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"read '{tab}' for NO_RELATIONSHIPS lookup ({sid})",
        )
        resp.raise_for_status()
        return resp.json().get("values", [])

    blocked_ids = {
        _normalize_roster_user_id(x)
        for x in (not_working_ids or set())
        if str(x).strip()
    }
    blocked_ids.discard("")

    global_info_by_uid: dict[str, dict[str, str]] = {}
    global_sup_by_uid: dict[str, str] = {}
    if global_users_df is not None and not global_users_df.empty and "user_id" in global_users_df.columns:
        for _, urow in global_users_df.iterrows():
            uid = _normalize_roster_user_id(str(urow.get("user_id", "")))
            if not uid:
                continue
            st_low = str(urow.get("status", "working") or "working").strip().lower()
            if st_low in _NON_WORKING_ROSTER_STATUSES:
                blocked_ids.add(uid)
                continue
            global_info_by_uid[uid] = {
                "name": str(urow.get("user_eng_name") or urow.get("user_kh_name") or "").strip(),
                "club": str(urow.get("club", "") or "").strip(),
                "team": str(urow.get("team", "") or "").strip(),
            }
            g_sup = _normalize_roster_user_id(str(urow.get("user_supervisor_id", "")))
            if g_sup and g_sup != uid:
                global_sup_by_uid[uid] = g_sup

    tm_values = _read_tab(team_member_tab)
    tm_hdr_idx, tm_headers = _detect_worksheet_header(
        tm_values,
        required_headers=("user_id",),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=team_member_tab,
    )
    tm_max_len = len(tm_headers)
    tm_info_by_uid: dict[str, dict[str, str]] = {}
    tm_sup_by_uid: dict[str, str] = {}
    tm_working_order: list[str] = []

    for raw_row in tm_values[tm_hdr_idx + 1 :]:
        padded = (list(raw_row) + [""] * (tm_max_len - len(raw_row)))[:tm_max_len]
        rmap = {
            tm_headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(tm_max_len)
            if tm_headers[idx]
        }
        uid = _normalize_roster_user_id(rmap.get("user_id", ""))
        if not uid:
            continue
        st_low = str(rmap.get("status", "") or "").strip().lower()
        if st_low in _NON_WORKING_ROSTER_STATUSES:
            blocked_ids.add(uid)
        tm_info_by_uid[uid] = {
            "name": (
                rmap.get("user_eng_name")
                or rmap.get("user_name")
                or rmap.get("user_kh_name")
                or global_info_by_uid.get(uid, {}).get("name", "")
            ),
            "club": (
                rmap.get("club")
                or rmap.get("user_club")
                or global_info_by_uid.get(uid, {}).get("club", "")
            ),
            "team": (
                rmap.get("team")
                or rmap.get("user_team")
                or global_info_by_uid.get(uid, {}).get("team", "")
            ),
        }
        sup = _normalize_roster_user_id(rmap.get("user_supervisor_id", ""))
        if sup and sup != uid:
            tm_sup_by_uid[uid] = sup
        if uid not in blocked_ids and uid not in tm_working_order:
            tm_working_order.append(uid)

    me_values = _read_tab(tab_name)
    me_hdr_idx, me_headers = _detect_worksheet_header(
        me_values,
        required_headers=("employee_user_id", "evaluator_user_id", "relationship_type"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=tab_name,
    )
    me_max_len = len(me_headers)
    has_status = "status" in me_headers
    has_year = "year" in me_headers
    yr_str = str(default_year or "").strip()
    rnd_str = str(default_round or "").strip()

    existing_active_tuples: set[tuple[str, str, str, str]] = set()
    existing_active_sup_emps: set[str] = set()
    reverse_sup_by_emp: dict[str, str] = {}
    reverse_subs_by_emp: dict[str, list[str]] = {}
    reciprocal_peers_by_emp: dict[str, list[str]] = {}
    me_active_eval_order: list[str] = []
    me_active_eval_seen: set[str] = set()
    me_info_by_uid: dict[str, dict[str, str]] = {}

    for raw_row in me_values[me_hdr_idx + 1 :]:
        padded = (list(raw_row) + [""] * (me_max_len - len(raw_row)))[:me_max_len]
        rmap = {
            me_headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(me_max_len)
            if me_headers[idx]
        }
        if is_template_or_empty_evaluation_row(rmap):
            continue
        emp_id = _normalize_roster_user_id(rmap.get("employee_user_id", ""))
        eval_id = _normalize_roster_user_id(rmap.get("evaluator_user_id", ""))
        if emp_id and emp_id not in me_info_by_uid:
            me_info_by_uid[emp_id] = {
                "name": rmap.get("employee_name", ""),
                "club": rmap.get("employee_club", ""),
                "team": rmap.get("employee_team", ""),
            }
        if eval_id and eval_id not in me_info_by_uid:
            me_info_by_uid[eval_id] = {
                "name": rmap.get("evaluator_name", ""),
                "club": rmap.get("evaluator_club", ""),
                "team": rmap.get("evaluator_team", ""),
            }
        if has_status and str(rmap.get("status", "")).strip().upper() != "ACTIVE":
            continue
        row_yr = str(rmap.get("year", "")).strip() if has_year else yr_str
        if yr_str and has_year and row_yr and row_yr != yr_str:
            continue
        canon_rel, _, _ = normalize_relationship_type(rmap.get("relationship_type", ""))
        if not (canon_rel and emp_id and eval_id and emp_id != eval_id):
            continue

        existing_active_tuples.add((emp_id, eval_id, canon_rel, row_yr or yr_str))
        for participant_uid in (eval_id, emp_id):
            if participant_uid not in blocked_ids and participant_uid not in me_active_eval_seen:
                me_active_eval_seen.add(participant_uid)
                me_active_eval_order.append(participant_uid)
        if canon_rel == "Supervisor":
            existing_active_sup_emps.add(emp_id)
            if emp_id not in blocked_ids:
                reverse_subs_by_emp.setdefault(eval_id, []).append(emp_id)
        elif canon_rel == "Subordinate":
            if emp_id not in blocked_ids:
                reverse_sup_by_emp.setdefault(eval_id, emp_id)
        elif canon_rel == "Peer":
            if emp_id not in blocked_ids:
                reciprocal_peers_by_emp.setdefault(eval_id, []).append(emp_id)

    # Combine direct reports from team_member + global_users_df
    direct_reports_by_sup: dict[str, list[str]] = {}
    for sub_uid, sup_uid in {**global_sup_by_uid, **tm_sup_by_uid}.items():
        if sub_uid not in blocked_ids and sup_uid and sub_uid != sup_uid:
            lst = direct_reports_by_sup.setdefault(sup_uid, [])
            if sub_uid not in lst:
                lst.append(sub_uid)

    if employee_ids:
        target_emps = sorted(
            {_normalize_roster_user_id(e) for e in employee_ids if str(e).strip()}
        )
    else:
        emps_with_any_row = {t[0] for t in existing_active_tuples}
        target_emps = [u for u in tm_working_order if u not in emps_with_any_row]

    def _meta_for(uid: str) -> dict[str, str]:
        return (
            tm_info_by_uid.get(uid)
            or global_info_by_uid.get(uid)
            or me_info_by_uid.get(uid)
            or {}
        )

    candidates: list[dict] = []
    max_peers = max(0, int(max_peers_per_employee or 0))

    for emp_id in target_emps:
        if not emp_id or emp_id in blocked_ids:
            continue
        emp_meta = _meta_for(emp_id)
        existing_evals_for_emp = {
            t[1] for t in existing_active_tuples if t[0] == emp_id
        }
        used_eval_ids: set[str] = {emp_id} | existing_evals_for_emp

        # 1. Supervisor discovery
        sup_id = ""
        sup_source = ""
        if emp_id not in existing_active_sup_emps:
            cand_sup = tm_sup_by_uid.get(emp_id, "")
            if cand_sup and cand_sup != emp_id and cand_sup not in blocked_ids:
                sup_id = cand_sup
                sup_source = "team_member.user_supervisor_id"
            if not sup_id:
                cand_sup = global_sup_by_uid.get(emp_id, "")
                if cand_sup and cand_sup != emp_id and cand_sup not in blocked_ids:
                    sup_id = cand_sup
                    sup_source = "baseline_users.user_supervisor_id"
            if not sup_id:
                cand_sup = reverse_sup_by_emp.get(emp_id, "")
                if cand_sup and cand_sup != emp_id and cand_sup not in blocked_ids:
                    sup_id = cand_sup
                    sup_source = "master_evaluations (reverse Subordinate)"

            if sup_id and (emp_id, sup_id, "Supervisor", yr_str) not in existing_active_tuples:
                sup_meta = _meta_for(sup_id)
                used_eval_ids.add(sup_id)
                candidates.append({
                    "employee_user_id": emp_id,
                    "employee_name": emp_meta.get("name", ""),
                    "employee_club": emp_meta.get("club", ""),
                    "employee_team": emp_meta.get("team", ""),
                    "evaluator_user_id": sup_id,
                    "evaluator_name": sup_meta.get("name", ""),
                    "evaluator_club": sup_meta.get("club", ""),
                    "evaluator_team": sup_meta.get("team", ""),
                    "relationship_type": "Supervisor",
                    "source": sup_source,
                    "year": yr_str,
                    "round": rnd_str,
                })

        # 2. Subordinate discovery (direct reports + reverse Supervisor rows)
        sub_candidates: list[tuple[str, str]] = []
        for s_uid in sorted(direct_reports_by_sup.get(emp_id, [])):
            sub_candidates.append((s_uid, "Direct report (user_supervisor_id)"))
        for s_uid in sorted(reverse_subs_by_emp.get(emp_id, [])):
            if all(existing != s_uid for existing, _ in sub_candidates):
                sub_candidates.append((s_uid, "master_evaluations (reverse Supervisor)"))

        for sub_id, sub_source in sub_candidates:
            if (
                sub_id in used_eval_ids
                or sub_id in blocked_ids
                or (emp_id, sub_id, "Subordinate", yr_str) in existing_active_tuples
            ):
                continue
            sub_meta = _meta_for(sub_id)
            used_eval_ids.add(sub_id)
            candidates.append({
                "employee_user_id": emp_id,
                "employee_name": emp_meta.get("name", ""),
                "employee_club": emp_meta.get("club", ""),
                "employee_team": emp_meta.get("team", ""),
                "evaluator_user_id": sub_id,
                "evaluator_name": sub_meta.get("name", ""),
                "evaluator_club": sub_meta.get("club", ""),
                "evaluator_team": sub_meta.get("team", ""),
                "relationship_type": "Subordinate",
                "source": sub_source,
                "year": yr_str,
                "round": rnd_str,
            })

        # 3. Optional Teammate Peers discovery
        if include_teammate_peers and max_peers > 0:
            emp_sup_ref = sup_id or tm_sup_by_uid.get(emp_id) or global_sup_by_uid.get(emp_id) or ""
            recip_set = set(reciprocal_peers_by_emp.get(emp_id, []))
            ordered_teammates: list[tuple[str, str]] = []

            for tm_uid in tm_working_order:
                if tm_uid in used_eval_ids or tm_uid in blocked_ids:
                    continue
                if tm_uid in recip_set:
                    ordered_teammates.append((tm_uid, "Teammate (reciprocal Peer)"))
            for tm_uid in tm_working_order:
                if tm_uid in used_eval_ids or tm_uid in blocked_ids or tm_uid in recip_set:
                    continue
                tm_sup_ref = tm_sup_by_uid.get(tm_uid) or global_sup_by_uid.get(tm_uid) or ""
                if emp_sup_ref and tm_sup_ref == emp_sup_ref:
                    ordered_teammates.append((tm_uid, "Teammate (same supervisor)"))
            seen_tm = {u for u, _ in ordered_teammates}
            for tm_uid in tm_working_order:
                if tm_uid in used_eval_ids or tm_uid in blocked_ids or tm_uid in seen_tm:
                    continue
                ordered_teammates.append((tm_uid, "Teammate (team_member)"))
                seen_tm.add(tm_uid)

            # Cross-team fallbacks when team_member has fewer than max_peers unused teammates
            emp_club_low = str(emp_meta.get("club", "") or "").strip().lower()
            for r_uid in reciprocal_peers_by_emp.get(emp_id, []):
                if r_uid in used_eval_ids or r_uid in blocked_ids or r_uid in seen_tm:
                    continue
                ordered_teammates.append((r_uid, "Cross-team (reciprocal Peer)"))
                seen_tm.add(r_uid)
            if emp_club_low:
                for me_uid in me_active_eval_order:
                    if me_uid in used_eval_ids or me_uid in blocked_ids or me_uid in seen_tm:
                        continue
                    me_club_low = str((_meta_for(me_uid).get("club", "") or "")).strip().lower()
                    if me_club_low and me_club_low == emp_club_low:
                        ordered_teammates.append((me_uid, "Cross-team (same club in sheet)"))
                        seen_tm.add(me_uid)
            for me_uid in me_active_eval_order:
                if me_uid in used_eval_ids or me_uid in blocked_ids or me_uid in seen_tm:
                    continue
                ordered_teammates.append((me_uid, "Cross-team (sheet evaluator)"))
                seen_tm.add(me_uid)
            if global_info_by_uid:
                if emp_sup_ref:
                    for g_uid in sorted(global_info_by_uid.keys()):
                        if g_uid in used_eval_ids or g_uid in blocked_ids or g_uid in seen_tm:
                            continue
                        if global_sup_by_uid.get(g_uid, "") == emp_sup_ref:
                            ordered_teammates.append((g_uid, "Cross-team (same supervisor)"))
                            seen_tm.add(g_uid)
                if emp_club_low:
                    for g_uid in sorted(global_info_by_uid.keys()):
                        if g_uid in used_eval_ids or g_uid in blocked_ids or g_uid in seen_tm:
                            continue
                        g_club_low = str(global_info_by_uid[g_uid].get("club", "") or "").strip().lower()
                        if g_club_low and g_club_low == emp_club_low:
                            ordered_teammates.append((g_uid, "Cross-team (same club)"))
                            seen_tm.add(g_uid)

            peers_added_for_emp = 0
            for peer_id, peer_source in ordered_teammates:
                if peers_added_for_emp >= max_peers:
                    break
                if (emp_id, peer_id, "Peer", yr_str) in existing_active_tuples:
                    continue
                peer_meta = _meta_for(peer_id)
                used_eval_ids.add(peer_id)
                peers_added_for_emp += 1
                candidates.append({
                    "employee_user_id": emp_id,
                    "employee_name": emp_meta.get("name", ""),
                    "employee_club": emp_meta.get("club", ""),
                    "employee_team": emp_meta.get("team", ""),
                    "evaluator_user_id": peer_id,
                    "evaluator_name": peer_meta.get("name", ""),
                    "evaluator_club": peer_meta.get("club", ""),
                    "evaluator_team": peer_meta.get("team", ""),
                    "relationship_type": "Peer",
                    "source": peer_source,
                    "year": yr_str,
                    "round": rnd_str,
                })

    fp_payload = json.dumps(
        {
            "sid": sid,
            "tm_uids": sorted(tm_info_by_uid.keys()),
            "tm_sups": sorted(tm_sup_by_uid.items()),
            "active_tuples": sorted(list(t) for t in existing_active_tuples),
        },
        sort_keys=True,
    )
    fingerprint = hashlib.sha256(fp_payload.encode("utf-8")).hexdigest()

    combined_info = {**me_info_by_uid, **global_info_by_uid, **tm_info_by_uid}
    matched_emps = len({c["employee_user_id"] for c in candidates})
    sup_cnt = sum(1 for c in candidates if c["relationship_type"] == "Supervisor")
    sub_cnt = sum(1 for c in candidates if c["relationship_type"] == "Subordinate")
    peer_cnt = sum(1 for c in candidates if c["relationship_type"] == "Peer")

    return {
        "spreadsheet_id": sid,
        "tab_name": tab_name,
        "headers": me_headers,
        "rows": candidates,
        "target_employee_count": len([e for e in target_emps if e and e not in blocked_ids]),
        "matched_employee_count": matched_emps,
        "supervisor_count": sup_cnt,
        "subordinate_count": sub_cnt,
        "peer_count": peer_cnt,
        "user_info_by_uid": combined_info,
        "existing_active_tuples": existing_active_tuples,
        "fingerprint": fingerprint,
    }


def add_no_relationships_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    rows_to_add: list[dict],
    expected_fingerprint: str,
    default_year: str = "",
    default_round: str = "",
    global_users_df: pd.DataFrame | None = None,
    not_working_ids: set[str] | None = None,
    tab_name: str = "master_evaluations",
    team_member_tab: str = "team_member",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Append discovered Supervisor, Subordinate, and/or Teammate Peer rows after stale-preview validation."""

    sid = str(spreadsheet_id or "").strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")
    if not str(expected_fingerprint or "").strip():
        raise ValueError("expected_fingerprint must be non-empty.")
    _assert_not_protected_system_spreadsheet(sid)

    clean_items: list[dict[str, str]] = []
    seen_batch: set[tuple[str, str, str, str]] = set()
    for item in rows_to_add:
        emp_id = _normalize_roster_user_id(item.get("employee_user_id", ""))
        eval_id = _normalize_roster_user_id(item.get("evaluator_user_id", ""))
        if not emp_id or not eval_id:
            continue
        if emp_id == eval_id:
            raise ValueError(f"Self-evaluation is not allowed ('{emp_id}' -> '{eval_id}').")
        canon_rel, _, _ = normalize_relationship_type(item.get("relationship_type", ""))
        if canon_rel not in _VALID_RELATIONSHIP_TYPES:
            raise ValueError(
                f"Invalid relationship_type {item.get('relationship_type')!r}; expected Peer, Supervisor, or Subordinate."
            )
        yr_val = str(item.get("year") or default_year).strip()
        rnd_val = str(item.get("round") or default_round).strip()
        bkey = (emp_id, eval_id, canon_rel, yr_val)
        if bkey in seen_batch:
            continue
        seen_batch.add(bkey)
        clean_items.append({
            "employee_user_id": emp_id,
            "evaluator_user_id": eval_id,
            "relationship_type": canon_rel,
            "year": yr_val,
            "round": rnd_val,
        })

    if not clean_items:
        raise ValueError("No valid relationship rows selected to add.")

    current_preview = find_no_relationships_candidates(
        gc=gc,
        spreadsheet_id=sid,
        employee_ids=[c["employee_user_id"] for c in clean_items],
        include_teammate_peers=False,
        default_year=default_year,
        default_round=default_round,
        global_users_df=global_users_df,
        not_working_ids=not_working_ids,
        tab_name=tab_name,
        team_member_tab=team_member_tab,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations or team_member changed since preview. "
            "Reload the NO_RELATIONSHIPS preview before adding rows."
        )

    headers = current_preview["headers"]
    user_info = current_preview["user_info_by_uid"]
    existing_tuples = current_preview["existing_active_tuples"]

    append_values: list[list[str]] = []
    added_items: list[dict[str, str]] = []
    for item in clean_items:
        emp_id = item["employee_user_id"]
        eval_id = item["evaluator_user_id"]
        rel_type = item["relationship_type"]
        yr_val = item["year"]
        if (emp_id, eval_id, rel_type, yr_val) in existing_tuples:
            continue
        emp_meta = user_info.get(emp_id) or {}
        eval_meta = user_info.get(eval_id) or {}
        row_dict = {
            "employee_user_id": emp_id,
            "employee_name": emp_meta.get("name", ""),
            "employee_club": emp_meta.get("club", ""),
            "employee_team": emp_meta.get("team", ""),
            "evaluator_user_id": eval_id,
            "evaluator_name": eval_meta.get("name", ""),
            "evaluator_club": eval_meta.get("club", ""),
            "evaluator_team": eval_meta.get("team", ""),
            "relationship_type": rel_type,
            "strength": "1",
            "status": "ACTIVE",
            "year": yr_val,
            "evaluation_year": yr_val,
            "round": item["round"],
            "evaluation_round": item["round"],
        }
        append_values.append([row_dict.get(h, "") for h in headers])
        added_items.append(item)

    if append_values:
        app_resp = call_with_429_retry(
            gc.http_client.request,
            "post",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/'{tab_name}'!A1:append",
            params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
            json={"values": append_values},
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"append {len(append_values)} NO_RELATIONSHIPS row(s) in '{tab_name}' ({sid})",
        )
        app_resp.raise_for_status()

    return {
        "spreadsheet_id": sid,
        "tab_name": tab_name,
        "added_count": len(append_values),
        "added_rows": added_items,
    }


def find_name_issue_cells(
    gc: gspread.Client,
    spreadsheet_id: str,
    expected_names_by_id: dict[str, str] | None = None,
    employee_id: str | None = None,
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Inspect live team_member and master_evaluations tabs for broken, blank, or mismatched names."""
    sid = str(spreadsheet_id).strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")

    target_emp = ""
    if employee_id is not None and str(employee_id).strip():
        target_emp = _normalize_roster_user_id(employee_id)

    official_names: dict[str, str] = {}
    if isinstance(expected_names_by_id, dict):
        for raw_id, raw_name in expected_names_by_id.items():
            norm_id = _normalize_roster_user_id(raw_id)
            if norm_id and not is_broken_formula_text(raw_name):
                clean_name = normalize_person_name(raw_name)
                if clean_name:
                    official_names[norm_id] = clean_name

    # Read team_member and master_evaluations in one batchGet request
    ranges_query = "&".join(
        f"ranges={quote(r, safe='')}"
        for r in ("'team_member'!A:ZZ", "'master_evaluations'!A:ZZ")
    )
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchGet?{ranges_query}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read team_member & master_evaluations for name issues ({sid})",
    )
    resp.raise_for_status()
    value_ranges = resp.json().get("valueRanges", [])
    tm_values = value_ranges[0].get("values", []) if len(value_ranges) > 0 else []
    me_values = value_ranges[1].get("values", []) if len(value_ranges) > 1 else []

    issue_rows: list[dict] = []

    # 1. Parse team_member first so valid local roster names take precedence as official_names
    tm_parsed_rows: list[tuple[int, str, str]] = []
    tm_name_col_letter = ""
    if tm_values:
        tm_hdr_idx, tm_headers = _detect_worksheet_header(
            tm_values,
            required_headers=("user_id", "user_eng_name"),
            max_header_scan_rows=max_header_scan_rows,
            tab_label="team_member",
        )
        tm_uid_idx = tm_headers.index("user_id")
        tm_name_idx = tm_headers.index("user_eng_name")
        tm_name_col_letter = _col_index_to_letter(tm_name_idx)
        for offset, raw_row in enumerate(tm_values[tm_hdr_idx + 1 :]):
            raw_uid = str(raw_row[tm_uid_idx] if tm_uid_idx < len(raw_row) else "").strip()
            if not raw_uid:
                continue
            norm_uid = _normalize_roster_user_id(raw_uid)
            raw_name = str(raw_row[tm_name_idx] if tm_name_idx < len(raw_row) else "").strip()
            row_num = tm_hdr_idx + 2 + offset
            if not is_broken_formula_text(raw_name):
                clean_name = normalize_person_name(raw_name)
                if clean_name:
                    official_names[norm_uid] = clean_name
            tm_parsed_rows.append((row_num, norm_uid, raw_name))

        for row_num, norm_uid, raw_name in tm_parsed_rows:
            if target_emp and norm_uid != target_emp:
                continue
            issue_code, norm_actual, norm_expected = validate_name_against_roster(
                raw_name,
                official_names.get(norm_uid, ""),
            )
            if issue_code in ("BROKEN_NAME", "BLANK_NAME"):
                issue_type = "BROKEN_ROSTER_NAME" if issue_code == "BROKEN_NAME" else "BLANK_ROSTER_NAME"
                issue_rows.append({
                    "tab_name": "team_member",
                    "sheet_row_number": row_num,
                    "col_letter": tm_name_col_letter,
                    "cell_a1": f"'team_member'!{tm_name_col_letter}{row_num}",
                    "field": "user_eng_name",
                    "issue_type": issue_type,
                    "employee_id": norm_uid,
                    "target_id": norm_uid,
                    "relationship_type": "",
                    "actual_value": norm_actual or "(blank)",
                    "expected_value": norm_expected,
                    "raw_values": [raw_name],
                })

    # 2. Parse master_evaluations for employee_name and evaluator_name issues
    if me_values:
        me_hdr_idx, me_headers = _detect_worksheet_header(
            me_values,
            required_headers=("employee_user_id", "evaluator_user_id"),
            max_header_scan_rows=max_header_scan_rows,
            tab_label="master_evaluations",
        )
        emp_name_idx = me_headers.index("employee_name") if "employee_name" in me_headers else -1
        eval_name_idx = me_headers.index("evaluator_name") if "evaluator_name" in me_headers else -1
        emp_name_col = _col_index_to_letter(emp_name_idx) if emp_name_idx >= 0 else ""
        eval_name_col = _col_index_to_letter(eval_name_idx) if eval_name_idx >= 0 else ""
        max_len = len(me_headers)

        for offset, raw_row in enumerate(me_values[me_hdr_idx + 1 :]):
            padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
            row_map = {
                me_headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
                for idx in range(max_len)
                if me_headers[idx]
            }
            if is_template_or_empty_evaluation_row(row_map):
                continue
            status_val = str(row_map.get("status", "")).strip().upper()
            if status_val == "INACTIVE":
                continue

            norm_emp = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
            if target_emp and norm_emp != target_emp:
                continue

            norm_eval = _normalize_roster_user_id(row_map.get("evaluator_user_id", ""))
            rel_type = str(row_map.get("relationship_type", "")).strip()
            row_num = me_hdr_idx + 2 + offset

            if emp_name_idx >= 0 and norm_emp:
                raw_emp_name = row_map.get("employee_name", "")
                emp_iss, norm_emp_act, norm_emp_exp = validate_name_against_roster(
                    raw_emp_name,
                    official_names.get(norm_emp, ""),
                )
                if emp_iss is not None:
                    iss_map = {
                        "BROKEN_NAME": "BROKEN_EMPLOYEE_NAME",
                        "BLANK_NAME": "BLANK_EMPLOYEE_NAME",
                        "NAME_MISMATCH": "EMPLOYEE_NAME_MISMATCH",
                    }
                    issue_rows.append({
                        "tab_name": "master_evaluations",
                        "sheet_row_number": row_num,
                        "col_letter": emp_name_col,
                        "cell_a1": f"'master_evaluations'!{emp_name_col}{row_num}",
                        "field": "employee_name",
                        "issue_type": iss_map[emp_iss],
                        "employee_id": norm_emp,
                        "target_id": norm_emp,
                        "relationship_type": rel_type,
                        "actual_value": norm_emp_act or "(blank)",
                        "expected_value": norm_emp_exp,
                        "raw_values": [raw_emp_name],
                    })

            if eval_name_idx >= 0 and norm_eval:
                raw_eval_name = row_map.get("evaluator_name", "")
                eval_iss, norm_eval_act, norm_eval_exp = validate_name_against_roster(
                    raw_eval_name,
                    official_names.get(norm_eval, ""),
                )
                if eval_iss is not None:
                    iss_map = {
                        "BROKEN_NAME": "BROKEN_EVALUATOR_NAME",
                        "BLANK_NAME": "BLANK_EVALUATOR_NAME",
                        "NAME_MISMATCH": "EVALUATOR_NAME_MISMATCH",
                    }
                    issue_rows.append({
                        "tab_name": "master_evaluations",
                        "sheet_row_number": row_num,
                        "col_letter": eval_name_col,
                        "cell_a1": f"'master_evaluations'!{eval_name_col}{row_num}",
                        "field": "evaluator_name",
                        "issue_type": iss_map[eval_iss],
                        "employee_id": norm_emp,
                        "target_id": norm_eval,
                        "relationship_type": rel_type,
                        "actual_value": norm_eval_act or "(blank)",
                        "expected_value": norm_eval_exp,
                        "raw_values": [raw_eval_name],
                    })

    fixable_count = sum(1 for r in issue_rows if str(r.get("expected_value", "")).strip())
    return {
        "spreadsheet_id": sid,
        "employee_id": target_emp,
        "rows": issue_rows,
        "match_count": len(issue_rows),
        "fixable_count": fixable_count,
        "fingerprint": compute_roster_preview_fingerprint(issue_rows),
    }


def repair_name_issue_cells(
    gc: gspread.Client,
    spreadsheet_id: str,
    updates: list[dict[str, str]] | tuple[dict[str, str], ...],
    expected_fingerprint: str,
    expected_names_by_id: dict[str, str] | None = None,
    employee_id: str | None = None,
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
    progress_callback=None,
) -> dict:
    """Safely update broken, blank, or mismatched name cells via values:batchUpdate with fingerprint check."""
    sid = str(spreadsheet_id).strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(sid)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    clean_updates: list[dict[str, str]] = []
    seen_cells: set[str] = set()
    for item in updates:
        if not isinstance(item, dict):
            continue
        cell_a1 = str(item.get("cell_a1", "")).strip()
        new_val = normalize_person_name(item.get("new_value", ""))
        if not cell_a1 or not new_val or is_broken_formula_text(new_val):
            continue
        if cell_a1 not in seen_cells:
            seen_cells.add(cell_a1)
            clean_updates.append({"cell_a1": cell_a1, "new_value": new_val})

    if not clean_updates:
        raise ValueError("At least one valid non-blank, non-broken name update is required.")

    def _emit(msg: str) -> None:
        if callable(progress_callback):
            progress_callback(msg)

    _emit(f"Verifying live sheet state for {len(clean_updates)} selected cell(s)...")
    current = find_name_issue_cells(
        gc=gc,
        spreadsheet_id=sid,
        expected_names_by_id=expected_names_by_id,
        employee_id=employee_id,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: team sheet changed since preview was loaded. Reload preview and try again."
        )

    valid_cells = {str(r["cell_a1"]) for r in current["rows"]}
    unknown_cells = [u["cell_a1"] for u in clean_updates if u["cell_a1"] not in valid_cells]
    if unknown_cells:
        raise ValueError(
            f"Requested cell(s) are not in the current preview: {unknown_cells[:5]}"
        )

    batch_data = [{"range": u["cell_a1"], "values": [[u["new_value"]]]} for u in clean_updates]
    updated_cells: list[str] = []
    protected_blocked_cells: list[str] = []
    eff_initial_wait = max(float(initial_wait), 15.0)

    def _cell_group_key(cell_ref: str) -> str:
        tab_part, coord = cell_ref.split("!", 1) if "!" in cell_ref else ("", cell_ref)
        col_letters = "".join(ch for ch in coord if ch.isalpha())
        return f"{tab_part}!{col_letters}"

    def _parse_cell_coords(cell_ref: str) -> tuple[str, int, int] | None:
        if "!" not in cell_ref:
            return None
        tab_part, coord = cell_ref.split("!", 1)
        tab_name = tab_part.strip("'")
        col_letters = "".join(ch for ch in coord if ch.isalpha()).upper()
        row_digits = "".join(ch for ch in coord if ch.isdigit())
        if not col_letters or not row_digits:
            return None
        col_idx = 0
        for ch in col_letters:
            col_idx = col_idx * 26 + (ord(ch) - ord("A") + 1)
        return tab_name, int(row_digits) - 1, col_idx - 1

    def _load_protected_ranges_by_tab() -> dict[str, list[dict]] | None:
        try:
            meta_resp = call_with_429_retry(
                gc.http_client.request,
                "get",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sid}"
                "?fields=sheets(properties(sheetId,title),protectedRanges(range,warningOnly))",
                max_retries=max_retries,
                retry_forever=retry_forever,
                initial_wait=initial_wait,
                max_wait=max_wait,
                context=f"read protectedRanges ({sid})",
            )
            meta_resp.raise_for_status()
            by_tab: dict[str, list[dict]] = {}
            for sh in meta_resp.json().get("sheets", []):
                title = str((sh.get("properties") or {}).get("title", ""))
                if not title:
                    continue
                ranges = [
                    pr.get("range") or {}
                    for pr in (sh.get("protectedRanges") or [])
                    if not bool(pr.get("warningOnly", False))
                ]
                if ranges:
                    by_tab[title] = ranges
            return by_tab
        except Exception:
            return None

    def _is_cell_in_protected_ranges(cell_ref: str, by_tab: dict[str, list[dict]]) -> bool:
        parsed = _parse_cell_coords(cell_ref)
        if parsed is None:
            return False
        tab_name, r_idx, c_idx = parsed
        for rng in by_tab.get(tab_name, []):
            sr = rng.get("startRowIndex")
            er = rng.get("endRowIndex")
            sc = rng.get("startColumnIndex")
            ec = rng.get("endColumnIndex")
            row_ok = (sr is None or r_idx >= int(sr)) and (er is None or r_idx < int(er))
            col_ok = (sc is None or c_idx >= int(sc)) and (ec is None or c_idx < int(ec))
            if row_ok and col_ok:
                return True
        return False

    protected_cache: list[dict[str, list[dict]] | None] = []

    def _apply_entries(entries: list[dict], allow_col_split: bool = True) -> None:
        if not entries:
            return
        _emit(f"Writing batch of {len(entries)} cell(s) to Google Sheets...")
        try:
            resp = call_with_429_retry(
                gc.http_client.request,
                "post",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchUpdate",
                json={"valueInputOption": "RAW", "data": entries},
                max_retries=max_retries,
                retry_forever=retry_forever,
                initial_wait=eff_initial_wait,
                max_wait=max_wait,
                context=f"repair {len(entries)} name cell(s) ({sid})",
            )
            resp.raise_for_status()
            updated_cells.extend(e["range"] for e in entries)
            _emit(f"Updated {len(entries)} cell(s) successfully.")
        except gspread.exceptions.APIError as err:
            if not _is_protected_cell_error(err):
                raise
            if len(entries) == 1:
                protected_blocked_cells.append(entries[0]["range"])
                _emit(f"Skipped protected cell {entries[0]['range']}.")
                return
            # Check protectedRanges metadata once (1 read) to skip entire protected columns/ranges instantly
            if not protected_cache:
                _emit("Protected cell detected; reading sheet protectedRanges metadata...")
                protected_cache.append(_load_protected_ranges_by_tab())
            pr_map = protected_cache[0]
            if pr_map:
                editable = [e for e in entries if not _is_cell_in_protected_ranges(e["range"], pr_map)]
                blocked = [e["range"] for e in entries if _is_cell_in_protected_ranges(e["range"], pr_map)]
                if blocked:
                    protected_blocked_cells.extend(blocked)
                    _emit(
                        f"Identified {len(blocked)} protected cell(s) via protectedRanges; "
                        f"{len(editable)} editable cell(s) remaining."
                    )
                    if editable:
                        _apply_entries(editable, allow_col_split=True)
                    return
            if allow_col_split:
                grouped: dict[str, list[dict]] = {}
                for e in entries:
                    grouped.setdefault(_cell_group_key(e["range"]), []).append(e)
                if len(grouped) > 1:
                    _emit(f"Splitting {len(entries)} cell(s) across {len(grouped)} column group(s)...")
                    for grp_entries in grouped.values():
                        _apply_entries(grp_entries, allow_col_split=False)
                    return
            mid = len(entries) // 2
            _emit(f"Bisecting {len(entries)} cell(s) to isolate protected cells...")
            _apply_entries(entries[:mid], allow_col_split=False)
            _apply_entries(entries[mid:], allow_col_split=False)

    _apply_entries(batch_data, allow_col_split=True)

    return {
        "spreadsheet_id": sid,
        "updated_count": len(updated_cells),
        "updated_cells": updated_cells,
        "protected_blocked_count": len(protected_blocked_cells),
        "protected_blocked_cells": protected_blocked_cells,
    }


def find_cross_team_name_cells_for_targets(
    gc: gspread.Client,
    team_spreadsheets: dict[str, str],
    target_name_by_id: dict[str, str],
    *,
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
    progress_callback: Callable[[str], None] | None = None,
) -> dict:
    """Scan all team spreadsheets (team_member & master_evaluations) for cells differing from target_name_by_id."""
    clean_targets: dict[str, str] = {}
    for raw_id, raw_name in (target_name_by_id or {}).items():
        norm_id = _normalize_roster_user_id(raw_id)
        if not norm_id:
            continue
        if is_broken_formula_text(raw_name):
            continue
        norm_name = normalize_person_name(raw_name)
        if not norm_name or norm_name.lower() == "(blank)":
            continue
        clean_targets[norm_id] = norm_name

    if not clean_targets:
        raise ValueError("At least one valid (ID -> non-blank name) target mapping is required.")

    def _emit(msg: str) -> None:
        if callable(progress_callback):
            progress_callback(msg)

    rows: list[dict] = []
    affected_teams: set[str] = set()
    scanned_teams: list[str] = []
    scan_errors: list[dict[str, str]] = []

    items = sorted(
        (str(t).strip(), str(s).strip())
        for t, s in (team_spreadsheets or {}).items()
        if str(t).strip()
    )
    total = len(items)

    for idx, (team_name, sid) in enumerate(items, start=1):
        if not sid:
            continue
        try:
            _assert_not_protected_system_spreadsheet(sid)
        except PermissionError as exc:
            scan_errors.append({
                "team_name": team_name,
                "spreadsheet_id": sid,
                "error": str(exc),
            })
            continue

        _emit(f"Scanning team {idx}/{total}: {team_name}...")
        try:
            resp = call_with_429_retry(
                gc.http_client.request,
                "get",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchGet"
                "?ranges='team_member'!A:ZZ&ranges='master_evaluations'!A:ZZ",
                max_retries=max_retries,
                retry_forever=retry_forever,
                initial_wait=initial_wait,
                max_wait=max_wait,
                context=f"read team_member & master_evaluations for cross-team name scan ({sid})",
            )
            resp.raise_for_status()
            value_ranges = resp.json().get("valueRanges", [])
            tm_values = value_ranges[0].get("values", []) if len(value_ranges) > 0 else []
            me_values = value_ranges[1].get("values", []) if len(value_ranges) > 1 else []
            scanned_teams.append(team_name)
        except Exception as exc:
            scan_errors.append({
                "team_name": team_name,
                "spreadsheet_id": sid,
                "error": str(exc),
            })
            continue

        # 1. team_member
        if tm_values:
            try:
                tm_hdr_idx, tm_headers = _detect_worksheet_header(
                    tm_values,
                    required_headers=("user_id", "user_eng_name"),
                    max_header_scan_rows=max_header_scan_rows,
                    tab_label="team_member",
                )
                tm_uid_idx = tm_headers.index("user_id")
                tm_name_idx = tm_headers.index("user_eng_name")
                tm_name_col_letter = _col_index_to_letter(tm_name_idx)
                for offset, raw_row in enumerate(tm_values[tm_hdr_idx + 1 :]):
                    raw_uid = str(raw_row[tm_uid_idx] if tm_uid_idx < len(raw_row) else "").strip()
                    if not raw_uid:
                        continue
                    norm_uid = _normalize_roster_user_id(raw_uid)
                    desired = clean_targets.get(norm_uid)
                    if desired is None:
                        continue
                    raw_name = str(raw_row[tm_name_idx] if tm_name_idx < len(raw_row) else "").strip()
                    norm_cur = normalize_person_name(raw_name)
                    if norm_cur.casefold() == desired.casefold():
                        continue
                    row_num = tm_hdr_idx + 2 + offset
                    rows.append({
                        "team_name": team_name,
                        "spreadsheet_id": sid,
                        "tab_name": "team_member",
                        "sheet_row_number": row_num,
                        "col_letter": tm_name_col_letter,
                        "cell_a1": f"'team_member'!{tm_name_col_letter}{row_num}",
                        "field": "user_eng_name",
                        "target_id": norm_uid,
                        "current_value": norm_cur or raw_name or "(blank)",
                        "new_value": desired,
                    })
                    affected_teams.add(team_name)
            except Exception as exc:
                scan_errors.append({
                    "team_name": team_name,
                    "spreadsheet_id": sid,
                    "error": f"team_member: {exc}",
                })

        # 2. master_evaluations
        if me_values:
            try:
                me_hdr_idx, me_headers = _detect_worksheet_header(
                    me_values,
                    required_headers=("employee_user_id", "evaluator_user_id"),
                    max_header_scan_rows=max_header_scan_rows,
                    tab_label="master_evaluations",
                )
                emp_id_idx = me_headers.index("employee_user_id")
                eval_id_idx = me_headers.index("evaluator_user_id")
                emp_name_idx = me_headers.index("employee_name") if "employee_name" in me_headers else -1
                eval_name_idx = me_headers.index("evaluator_name") if "evaluator_name" in me_headers else -1
                emp_name_col = _col_index_to_letter(emp_name_idx) if emp_name_idx >= 0 else ""
                eval_name_col = _col_index_to_letter(eval_name_idx) if eval_name_idx >= 0 else ""

                for offset, raw_row in enumerate(me_values[me_hdr_idx + 1 :]):
                    row_num = me_hdr_idx + 2 + offset
                    if emp_name_idx >= 0:
                        raw_emp_id = str(raw_row[emp_id_idx] if emp_id_idx < len(raw_row) else "").strip()
                        norm_emp_id = _normalize_roster_user_id(raw_emp_id) if raw_emp_id else ""
                        desired_emp = clean_targets.get(norm_emp_id)
                        if desired_emp is not None:
                            raw_emp_name = str(raw_row[emp_name_idx] if emp_name_idx < len(raw_row) else "").strip()
                            norm_cur_emp = normalize_person_name(raw_emp_name)
                            if norm_cur_emp.casefold() != desired_emp.casefold():
                                rows.append({
                                    "team_name": team_name,
                                    "spreadsheet_id": sid,
                                    "tab_name": "master_evaluations",
                                    "sheet_row_number": row_num,
                                    "col_letter": emp_name_col,
                                    "cell_a1": f"'master_evaluations'!{emp_name_col}{row_num}",
                                    "field": "employee_name",
                                    "target_id": norm_emp_id,
                                    "current_value": norm_cur_emp or raw_emp_name or "(blank)",
                                    "new_value": desired_emp,
                                })
                                affected_teams.add(team_name)
                    if eval_name_idx >= 0:
                        raw_eval_id = str(raw_row[eval_id_idx] if eval_id_idx < len(raw_row) else "").strip()
                        norm_eval_id = _normalize_roster_user_id(raw_eval_id) if raw_eval_id else ""
                        desired_eval = clean_targets.get(norm_eval_id)
                        if desired_eval is not None:
                            raw_eval_name = str(raw_row[eval_name_idx] if eval_name_idx < len(raw_row) else "").strip()
                            norm_cur_eval = normalize_person_name(raw_eval_name)
                            if norm_cur_eval.casefold() != desired_eval.casefold():
                                rows.append({
                                    "team_name": team_name,
                                    "spreadsheet_id": sid,
                                    "tab_name": "master_evaluations",
                                    "sheet_row_number": row_num,
                                    "col_letter": eval_name_col,
                                    "cell_a1": f"'master_evaluations'!{eval_name_col}{row_num}",
                                    "field": "evaluator_name",
                                    "target_id": norm_eval_id,
                                    "current_value": norm_cur_eval or raw_eval_name or "(blank)",
                                    "new_value": desired_eval,
                                })
                                affected_teams.add(team_name)
            except Exception as exc:
                scan_errors.append({
                    "team_name": team_name,
                    "spreadsheet_id": sid,
                    "error": f"master_evaluations: {exc}",
                })

    fp_items = sorted(
        (
            str(r["spreadsheet_id"]),
            str(r["cell_a1"]),
            str(r["target_id"]),
            str(r["current_value"]),
            str(r["new_value"]),
        )
        for r in rows
    )
    fingerprint = hashlib.sha256(
        json.dumps(fp_items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return {
        "rows": rows,
        "affected_teams": sorted(affected_teams),
        "scanned_teams": scanned_teams,
        "scan_errors": scan_errors,
        "fingerprint": fingerprint,
    }


def propagate_name_updates_across_teams(
    gc: gspread.Client,
    team_spreadsheets: dict[str, str],
    target_name_by_id: dict[str, str],
    selected_cells_by_sid: dict[str, list[str] | tuple[str, ...] | set[str]],
    expected_fingerprint: str,
    *,
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
    progress_callback: Callable[[str], None] | None = None,
) -> dict:
    """Propagate verified cross-team name updates with fingerprint validation and protected-cell fallback."""
    if not str(expected_fingerprint or "").strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    clean_selected: dict[str, list[str]] = {}
    for raw_sid, cells in (selected_cells_by_sid or {}).items():
        sid = str(raw_sid or "").strip()
        if not sid:
            continue
        unique_cells = list(dict.fromkeys(str(c).strip() for c in (cells or []) if str(c).strip()))
        if unique_cells:
            clean_selected[sid] = unique_cells

    if not clean_selected:
        raise ValueError("At least one target cell must be selected for cross-team propagation.")

    def _emit(msg: str) -> None:
        if callable(progress_callback):
            progress_callback(msg)

    _emit("Re-verifying live state across team spreadsheets...")
    current = find_cross_team_name_cells_for_targets(
        gc=gc,
        team_spreadsheets=team_spreadsheets,
        target_name_by_id=target_name_by_id,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        progress_callback=progress_callback,
    )
    if current["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: one or more team sheets changed since preview was loaded. "
            "Reload preview and try again."
        )

    valid_lookup: dict[tuple[str, str], dict] = {
        (str(r["spreadsheet_id"]), str(r["cell_a1"])): r
        for r in current["rows"]
    }
    for sid, cells in clean_selected.items():
        for cell_a1 in cells:
            if (sid, cell_a1) not in valid_lookup:
                raise ValueError(
                    f"Requested cell '{cell_a1}' in spreadsheet '{sid}' is not in the current preview."
                )

    updated_count = 0
    updated_teams: list[str] = []
    updated_sids: list[str] = []
    protected_blocked_cells: list[str] = []
    team_results: list[dict] = []

    for sid, cells in clean_selected.items():
        _assert_not_protected_system_spreadsheet(sid)
        matched_rows = [valid_lookup[(sid, c)] for c in cells]
        team_name = str(matched_rows[0]["team_name"])
        batch_data = [{"range": r["cell_a1"], "values": [[r["new_value"]]]} for r in matched_rows]
        team_updated: list[str] = []
        team_blocked: list[str] = []

        _emit(f"Updating {len(batch_data)} cell(s) in '{team_name}'...")
        try:
            resp = call_with_429_retry(
                gc.http_client.request,
                "post",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchUpdate",
                json={"valueInputOption": "USER_ENTERED", "data": batch_data},
                max_retries=max_retries,
                retry_forever=retry_forever,
                initial_wait=initial_wait,
                max_wait=max_wait,
                context=f"propagate name updates ({sid})",
            )
            resp.raise_for_status()
            team_updated.extend(e["range"] for e in batch_data)
        except Exception as err:
            if not _is_protected_cell_error(err):
                raise
            _emit(f"Protected cell detected in '{team_name}'; falling back to per-cell updates...")
            for entry in batch_data:
                try:
                    c_resp = call_with_429_retry(
                        gc.http_client.request,
                        "post",
                        f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchUpdate",
                        json={"valueInputOption": "USER_ENTERED", "data": [entry]},
                        max_retries=max_retries,
                        retry_forever=retry_forever,
                        initial_wait=initial_wait,
                        max_wait=max_wait,
                        context=f"propagate single name cell ({sid} {entry['range']})",
                    )
                    c_resp.raise_for_status()
                    team_updated.append(entry["range"])
                except Exception as cell_err:
                    if not _is_protected_cell_error(cell_err):
                        raise
                    team_blocked.append(entry["range"])
                    protected_blocked_cells.append(f"{team_name}:{entry['range']}")

        if team_updated:
            updated_count += len(team_updated)
            updated_teams.append(team_name)
            updated_sids.append(sid)
        team_results.append({
            "team_name": team_name,
            "spreadsheet_id": sid,
            "updated_count": len(team_updated),
            "updated_cells": team_updated,
            "protected_blocked_count": len(team_blocked),
            "protected_blocked_cells": team_blocked,
        })

    return {
        "updated_count": updated_count,
        "updated_teams": updated_teams,
        "updated_spreadsheet_ids": updated_sids,
        "protected_blocked_count": len(protected_blocked_cells),
        "protected_blocked_cells": protected_blocked_cells,
        "team_results": team_results,
    }


def find_duplicate_evaluator_pair_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    employee_id: str | None = None,
    default_year: str = "",
    default_round: str = "",
    expected_names_by_id: dict[str, str] | None = None,
    expected_teams_by_id: dict[str, str] | None = None,
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Inspect master_evaluations for (year, round, employee, evaluator) pairs under multiple roles, with team_member supervisor proof."""
    sid = str(spreadsheet_id).strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")

    target_emp = ""
    if employee_id is not None and str(employee_id).strip():
        target_emp = _normalize_roster_user_id(employee_id)

    roster_names: dict[str, str] = {
        _normalize_roster_user_id(k): normalize_person_name(v)
        for k, v in (expected_names_by_id or {}).items()
        if _normalize_roster_user_id(k) and normalize_person_name(v) and not is_broken_formula_text(v)
    }
    roster_teams: dict[str, str] = {
        _normalize_roster_user_id(k): str(v or "").strip()
        for k, v in (expected_teams_by_id or {}).items()
        if _normalize_roster_user_id(k) and str(v or "").strip()
    }
    roster_supervisors: dict[str, str] = {}

    ranges_query = "&".join(
        f"ranges={quote(r, safe='')}"
        for r in ("'team_member'!A:ZZ", f"'{tab_name}'!A:ZZ")
    )
    resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchGet?{ranges_query}",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read team_member & '{tab_name}' for duplicate evaluator pair preview ({sid})",
    )
    resp.raise_for_status()
    value_ranges = resp.json().get("valueRanges", [])
    tm_values = value_ranges[0].get("values", []) if len(value_ranges) > 0 else []
    values = value_ranges[1].get("values", []) if len(value_ranges) > 1 else []

    if tm_values:
        try:
            tm_hdr_idx, tm_headers = _detect_worksheet_header(
                tm_values,
                required_headers=("user_id",),
                max_header_scan_rows=max_header_scan_rows,
                tab_label="team_member",
            )
            tm_col_map = {str(h).strip().lower(): idx for idx, h in enumerate(tm_headers) if h}
            uid_i = tm_col_map.get("user_id")
            name_i = tm_col_map.get("user_eng_name")
            team_i = tm_col_map.get("team")
            sup_i = tm_col_map.get("user_supervisor_id")
            if uid_i is not None:
                for raw_row in tm_values[tm_hdr_idx + 1 :]:
                    raw_uid = str(raw_row[uid_i] if uid_i < len(raw_row) else "").strip()
                    if not raw_uid:
                        continue
                    norm_uid = _normalize_roster_user_id(raw_uid)
                    if not norm_uid:
                        continue
                    if name_i is not None and name_i < len(raw_row):
                        nm = normalize_person_name(raw_row[name_i])
                        if nm and not is_broken_formula_text(nm):
                            roster_names[norm_uid] = nm
                    if team_i is not None and team_i < len(raw_row):
                        tm = str(raw_row[team_i] or "").strip()
                        if tm:
                            roster_teams[norm_uid] = tm
                    if sup_i is not None and sup_i < len(raw_row):
                        sup = _normalize_roster_user_id(raw_row[sup_i])
                        if sup:
                            roster_supervisors[norm_uid] = sup
        except ValueError:
            pass

    header_idx, headers = _detect_worksheet_header(
        values,
        required_headers=("employee_user_id", "evaluator_user_id", "relationship_type"),
        max_header_scan_rows=max_header_scan_rows,
        tab_label=tab_name,
    )
    max_len = len(headers)
    has_status = "status" in headers

    grouped: dict[tuple[str, str, str, str], list[dict]] = {}
    for offset, raw_row in enumerate(values[header_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        row_map = {
            headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if headers[idx]
        }
        if is_template_or_empty_evaluation_row(row_map):
            continue
        if has_status and str(row_map.get("status", "")).strip().upper() != "ACTIVE":
            continue

        norm_emp = _normalize_roster_user_id(row_map.get("employee_user_id", ""))
        norm_eval = _normalize_roster_user_id(row_map.get("evaluator_user_id", ""))
        canon_rel, _, _ = normalize_relationship_type(row_map.get("relationship_type", ""))
        if not norm_emp or not norm_eval or canon_rel is None:
            continue
        if target_emp and norm_emp != target_emp:
            continue

        row_year = str(row_map.get("year") or row_map.get("evaluation_year") or default_year).strip()
        row_round = str(row_map.get("round") or row_map.get("evaluation_round") or default_round).strip()
        pair_key = (row_year, row_round, norm_emp, norm_eval)
        sheet_row_num = header_idx + 2 + offset

        tm_sup_id = roster_supervisors.get(norm_emp, "")
        is_sup_proof = bool(tm_sup_id and tm_sup_id == norm_eval)
        if is_sup_proof:
            proof_label = f"Supervisor match ({tm_sup_id})"
            rec_delete = canon_rel != "Supervisor"
        else:
            proof_label = f"Not supervisor (roster sup: {tm_sup_id})" if tm_sup_id else "No supervisor_id in team_member"
            rec_delete = canon_rel == "Supervisor"

        record: dict[str, object] = {"sheet_row_number": sheet_row_num}
        for field in _EVALUATION_YEAR_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["employee_user_id"] = norm_emp
        record["employee_name"] = (
            row_map.get("employee_name") or roster_names.get(norm_emp, "")
        )
        record["employee_team"] = (
            row_map.get("employee_team") or roster_teams.get(norm_emp, "")
        )
        record["evaluator_user_id"] = norm_eval
        record["evaluator_name"] = (
            row_map.get("evaluator_name") or roster_names.get(norm_eval, "")
        )
        record["evaluator_team"] = (
            row_map.get("evaluator_team") or roster_teams.get(norm_eval, "")
        )
        record["team_member_supervisor_id"] = tm_sup_id
        record["supervisor_proof"] = proof_label
        record["recommended_delete"] = rec_delete
        record["relationship_type"] = canon_rel
        record["year"] = row_year
        record["round"] = row_round
        record["raw_values"] = ["" if cell is None else str(cell).strip() for cell in padded]
        grouped.setdefault(pair_key, []).append(record)

    matching_rows: list[dict] = []
    conflict_groups = 0
    for (_yr, _rd, g_emp, g_eval), recs in grouped.items():
        distinct_rels = {str(r["relationship_type"]) for r in recs}
        if len(distinct_rels) > 1:
            if "Supervisor" not in distinct_rels and "Subordinate" in distinct_rels:
                eval_sup = roster_supervisors.get(g_eval, "")
                is_sub_proof = bool(eval_sup and eval_sup == g_emp)
                for r in recs:
                    rel_t = str(r["relationship_type"])
                    if is_sub_proof:
                        r["supervisor_proof"] = f"Subordinate match (eval sup: {eval_sup})"
                        r["recommended_delete"] = rel_t != "Subordinate"
                    else:
                        r["supervisor_proof"] = (
                            f"Not subordinate (eval sup: {eval_sup})"
                            if eval_sup
                            else f"No supervisor_id for {g_eval} in team_member"
                        )
                        r["recommended_delete"] = rel_t == "Subordinate"
            conflict_groups += 1
            matching_rows.extend(recs)

    return {
        "spreadsheet_id": sid,
        "tab_name": tab_name,
        "employee_id": target_emp,
        "header_row_number": header_idx + 1,
        "headers": headers,
        "rows": matching_rows,
        "conflict_group_count": conflict_groups,
        "match_count": len(matching_rows),
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def delete_duplicate_evaluator_pair_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    default_year: str = "",
    default_round: str = "",
    expected_names_by_id: dict[str, str] | None = None,
    expected_teams_by_id: dict[str, str] | None = None,
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely delete selected conflicting (employee, evaluator) rows in master_evaluations."""
    sid = str(spreadsheet_id).strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(sid)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    target_rows = [int(r) for r in row_numbers]
    if not target_rows:
        raise ValueError("row_numbers must be non-empty.")
    if len(set(target_rows)) != len(target_rows):
        raise ValueError("row_numbers must not contain duplicate row numbers.")

    current_preview = find_duplicate_evaluator_pair_rows(
        gc=gc,
        spreadsheet_id=sid,
        employee_id=employee_id,
        default_year=default_year,
        default_round=default_round,
        expected_names_by_id=expected_names_by_id,
        expected_teams_by_id=expected_teams_by_id,
        tab_name=tab_name,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations rows changed since preview. "
            "Reload duplicate evaluator pair rows before deleting."
        )

    current_row_numbers = {int(r["sheet_row_number"]) for r in current_preview["rows"]}
    if not current_row_numbers:
        raise ValueError("No duplicate evaluator pair rows remain to delete.")
    if not set(target_rows).issubset(current_row_numbers):
        raise ValueError(
            f"row_numbers {sorted(target_rows)} must be a subset of previewed rows {sorted(current_row_numbers)}."
        )

    sheet_id = _get_worksheet_sheet_id(
        gc=gc,
        spreadsheet_id=sid,
        tab_name=tab_name,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    sorted_delete_rows = sorted(target_rows, reverse=True)
    batch_requests = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": sheet_id,
                    "dimension": "ROWS",
                    "startIndex": row_num - 1,
                    "endIndex": row_num,
                }
            }
        }
        for row_num in sorted_delete_rows
    ]
    deletion_mode = "deleteDimension"
    try:
        del_resp = call_with_429_retry(
            gc.http_client.request,
            "post",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sid}:batchUpdate",
            json={"requests": batch_requests},
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"delete {len(sorted_delete_rows)} duplicate evaluator pair row(s) in '{tab_name}' ({sid})",
        )
        del_resp.raise_for_status()
    except gspread.exceptions.APIError as del_error:
        if not _is_protected_cell_error(del_error):
            raise
        headers = current_preview.get("headers") or []
        clear_cols = [
            _col_index_to_letter(headers.index(col))
            for col in ("employee_user_id", "evaluator_user_id", "relationship_type", "status", "year")
            if col in headers
        ]
        if not clear_cols:
            raise
        clear_ranges = [f"'{tab_name}'!{col}{rn}" for rn in sorted_delete_rows for col in clear_cols]
        clr_resp = call_with_429_retry(
            gc.http_client.request,
            "post",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchClear",
            json={"ranges": clear_ranges},
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"clear {len(sorted_delete_rows)} duplicate evaluator pair row(s) in '{tab_name}' ({sid})",
        )
        clr_resp.raise_for_status()
        deletion_mode = "batchClear_fallback"

    return {
        "spreadsheet_id": sid,
        "tab_name": tab_name,
        "deleted_count": len(sorted_delete_rows),
        "deleted_row_numbers": sorted_delete_rows,
        "deletion_mode": deletion_mode,
    }


def change_duplicate_evaluator_pair_to_peer(
    gc: gspread.Client,
    spreadsheet_id: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    default_year: str = "",
    default_round: str = "",
    expected_names_by_id: dict[str, str] | None = None,
    expected_teams_by_id: dict[str, str] | None = None,
    tab_name: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Safely change selected conflicting rows' relationship_type to 'Peer' in master_evaluations."""
    sid = str(spreadsheet_id).strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(sid)
    if not str(expected_fingerprint).strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    target_rows = sorted({int(r) for r in row_numbers})
    if not target_rows:
        raise ValueError("row_numbers must be non-empty.")

    current_preview = find_duplicate_evaluator_pair_rows(
        gc=gc,
        spreadsheet_id=sid,
        employee_id=employee_id,
        default_year=default_year,
        default_round=default_round,
        expected_names_by_id=expected_names_by_id,
        expected_teams_by_id=expected_teams_by_id,
        tab_name=tab_name,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: master_evaluations rows changed since preview. "
            "Reload duplicate evaluator pair rows before updating."
        )

    current_row_numbers = {int(r["sheet_row_number"]) for r in current_preview["rows"]}
    if not set(target_rows).issubset(current_row_numbers):
        raise ValueError(
            f"row_numbers {target_rows} must be a subset of previewed rows {sorted(current_row_numbers)}."
        )

    headers = current_preview.get("headers") or []
    rel_col_letter = _col_index_to_letter(headers.index("relationship_type"))
    batch_data = [
        {"range": f"'{tab_name}'!{rel_col_letter}{rn}", "values": [["Peer"]]}
        for rn in target_rows
    ]
    resp = call_with_429_retry(
        gc.http_client.request,
        "post",
        f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchUpdate",
        json={"valueInputOption": "RAW", "data": batch_data},
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"change {len(target_rows)} relationship_type cell(s) to Peer in '{tab_name}' ({sid})",
    )
    resp.raise_for_status()
    return {
        "spreadsheet_id": sid,
        "tab_name": tab_name,
        "updated_count": len(target_rows),
        "updated_row_numbers": target_rows,
    }


def _parse_duplicate_name_and_ids(
    target_name: str = "",
    employee_ids: list[str] | tuple[str, ...] | set[str] | None = None,
) -> tuple[str, list[str]]:
    norm_name = normalize_person_name(target_name)
    norm_ids: list[str] = []
    seen: set[str] = set()
    for raw in employee_ids or []:
        nid = _normalize_roster_user_id(raw)
        if nid and nid not in seen:
            seen.add(nid)
            norm_ids.append(nid)
    return norm_name, norm_ids


def find_duplicate_roster_name_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    target_name: str = "",
    employee_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    tab_name: str = "team_member",
    master_evaluations_tab: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Retrieve team_member rows sharing a roster display name (and/or IDs) with preview fingerprint."""
    sid = str(spreadsheet_id or "").strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")

    norm_target_name, target_ids = _parse_duplicate_name_and_ids(target_name, employee_ids)
    target_id_set = set(target_ids)
    if not norm_target_name and not target_id_set:
        raise ValueError("Provide target_name or employee_ids to inspect DUPLICATE_ROSTER_NAME.")

    tm_resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/'{tab_name}'!A:ZZ",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"read '{tab_name}' for duplicate roster name preview ({sid})",
    )
    tm_resp.raise_for_status()
    tm_values = tm_resp.json().get("values", [])

    header_idx, headers = _detect_team_member_header(
        tm_values,
        max_header_scan_rows=max_header_scan_rows,
    )
    user_id_col = headers.index("user_id")
    max_len = len(headers)

    # Read master_evaluations counts per user_id (best-effort) so Admin sees which ID is active
    me_counts: dict[str, int] = {}
    try:
        me_resp = call_with_429_retry(
            gc.http_client.request,
            "get",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/'{master_evaluations_tab}'!A:ZZ",
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"read '{master_evaluations_tab}' counts for duplicate roster name ({sid})",
        )
        me_resp.raise_for_status()
        me_values = me_resp.json().get("values", [])
        if me_values:
            me_hdr_idx, me_headers = _detect_worksheet_header(
                me_values,
                required_headers=("employee_user_id", "evaluator_user_id"),
                max_header_scan_rows=max_header_scan_rows,
                tab_label=master_evaluations_tab,
            )
            emp_col = me_headers.index("employee_user_id")
            ev_col = me_headers.index("evaluator_user_id")
            for raw_me in me_values[me_hdr_idx + 1 :]:
                e1 = _normalize_roster_user_id(raw_me[emp_col] if emp_col < len(raw_me) else "")
                e2 = _normalize_roster_user_id(raw_me[ev_col] if ev_col < len(raw_me) else "")
                if e1:
                    me_counts[e1] = me_counts.get(e1, 0) + 1
                if e2 and e2 != e1:
                    me_counts[e2] = me_counts.get(e2, 0) + 1
    except Exception:
        me_counts = {}

    matching_rows: list[dict] = []
    for offset, raw_row in enumerate(tm_values[header_idx + 1 :]):
        padded = (list(raw_row) + [""] * (max_len - len(raw_row)))[:max_len]
        raw_uid = str(padded[user_id_col]).strip()
        if not raw_uid:
            continue
        norm_uid = _normalize_roster_user_id(raw_uid)
        row_map = {
            headers[idx]: ("" if padded[idx] is None else str(padded[idx]).strip())
            for idx in range(max_len)
            if headers[idx]
        }
        eng_name = normalize_person_name(row_map.get("user_eng_name", ""))
        kh_name = normalize_person_name(row_map.get("user_kh_name", ""))
        matched_by_id = norm_uid in target_id_set
        matched_by_name = bool(norm_target_name) and (
            eng_name == norm_target_name or kh_name == norm_target_name
        )
        if not (matched_by_id or matched_by_name):
            continue

        record: dict[str, object] = {
            "sheet_row_number": header_idx + 2 + offset,
            "me_row_count": me_counts.get(norm_uid, 0),
        }
        for field in _ROSTER_PREVIEW_FIELDS:
            record[field] = row_map.get(field, "")
        record["raw_values"] = [
            "" if cell is None else str(cell).strip() for cell in padded
        ]
        matching_rows.append(record)

    return {
        "spreadsheet_id": sid,
        "tab_name": tab_name,
        "target_name": norm_target_name,
        "employee_ids": target_ids,
        "header_row_number": header_idx + 1,
        "headers": headers,
        "rows": matching_rows,
        "match_count": len(matching_rows),
        "fingerprint": compute_roster_preview_fingerprint(matching_rows),
    }


def delete_duplicate_roster_name_rows(
    gc: gspread.Client,
    spreadsheet_id: str,
    delete_row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    also_delete_me_rows: bool = False,
    target_name: str = "",
    employee_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    tab_name: str = "team_member",
    master_evaluations_tab: str = "master_evaluations",
    max_header_scan_rows: int = 25,
    max_retries: int | None = 5,
    retry_forever: bool = False,
    initial_wait: float = 5.0,
    max_wait: float = 65.0,
) -> dict:
    """Delete selected DUPLICATE_ROSTER_NAME rows from team_member (and optionally master_evaluations)."""
    sid = str(spreadsheet_id or "").strip()
    if not sid:
        raise ValueError("spreadsheet_id must be non-empty.")
    _assert_not_protected_system_spreadsheet(sid)

    if not str(expected_fingerprint or "").strip():
        raise ValueError("expected_fingerprint must be non-empty.")

    sorted_delete_rows = sorted({int(rn) for rn in delete_row_numbers}, reverse=True)
    if not sorted_delete_rows:
        raise ValueError("delete_row_numbers must contain at least one row number.")

    current_preview = find_duplicate_roster_name_rows(
        gc=gc,
        spreadsheet_id=sid,
        target_name=target_name,
        employee_ids=employee_ids,
        tab_name=tab_name,
        master_evaluations_tab=master_evaluations_tab,
        max_header_scan_rows=max_header_scan_rows,
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
    )
    if current_preview["fingerprint"] != expected_fingerprint:
        raise ValueError(
            "Stale preview detected: team_member changed since preview was loaded. "
            "Reload the preview before deleting."
        )

    rows_by_num = {int(r["sheet_row_number"]): r for r in current_preview["rows"]}
    missing = [rn for rn in sorted_delete_rows if rn not in rows_by_num]
    if missing:
        raise ValueError(f"Row(s) {missing} are not part of the current duplicate-name preview.")
    if len(sorted_delete_rows) >= len(rows_by_num):
        raise ValueError("At least one row must be kept; cannot delete all matching rows.")

    deleted_user_ids = [
        _normalize_roster_user_id(rows_by_num[rn].get("user_id", ""))
        for rn in sorted_delete_rows
        if _normalize_roster_user_id(rows_by_num[rn].get("user_id", ""))
    ]

    meta_resp = call_with_429_retry(
        gc.http_client.request,
        "get",
        f"https://sheets.googleapis.com/v4/spreadsheets/{sid}?fields=sheets.properties",
        max_retries=max_retries,
        retry_forever=retry_forever,
        initial_wait=initial_wait,
        max_wait=max_wait,
        context=f"get sheet metadata for '{tab_name}' ({sid})",
    )
    meta_resp.raise_for_status()
    sheet_id_by_title = {
        str(s.get("properties", {}).get("title", "")).strip(): s.get("properties", {}).get("sheetId")
        for s in meta_resp.json().get("sheets", [])
    }
    if tab_name not in sheet_id_by_title or sheet_id_by_title[tab_name] is None:
        raise RuntimeError(f"Worksheet '{tab_name}' not found in spreadsheet '{sid}'.")

    tm_sheet_id = int(sheet_id_by_title[tab_name])
    tm_reqs = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": tm_sheet_id,
                    "dimension": "ROWS",
                    "startIndex": rn - 1,
                    "endIndex": rn,
                }
            }
        }
        for rn in sorted_delete_rows
    ]
    resolution_method = "delete_dimension"
    try:
        del_resp = call_with_429_retry(
            gc.http_client.request,
            "post",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sid}:batchUpdate",
            json={"requests": tm_reqs},
            max_retries=max_retries,
            retry_forever=retry_forever,
            initial_wait=initial_wait,
            max_wait=max_wait,
            context=f"delete duplicate-name rows {sorted_delete_rows} in '{tab_name}' ({sid})",
        )
        del_resp.raise_for_status()
    except Exception as del_error:
        if not _is_protected_cell_error(del_error):
            raise
        user_id_col_letter = _col_index_to_letter(current_preview["headers"].index("user_id"))
        clear_ranges = [f"'{tab_name}'!{user_id_col_letter}{rn}" for rn in sorted_delete_rows]
        try:
            clear_resp = call_with_429_retry(
                gc.http_client.request,
                "post",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchClear",
                json={"ranges": clear_ranges},
                max_retries=max_retries,
                retry_forever=retry_forever,
                initial_wait=initial_wait,
                max_wait=max_wait,
                context=f"clear duplicate-name user_id cells {clear_ranges} ({sid})",
            )
            clear_resp.raise_for_status()
            resolution_method = "clear_user_id"
        except Exception as clear_error:
            if _is_protected_cell_error(clear_error):
                raise RuntimeError(
                    f"Cannot remove duplicate-name row(s) {sorted_delete_rows} in '{tab_name}': "
                    f"both row deletion and clearing {clear_ranges} are blocked by Google Sheets protection."
                ) from clear_error
            raise

    me_deleted_rows: list[int] = []
    if also_delete_me_rows and deleted_user_ids:
        kept_ids = {
            _normalize_roster_user_id(r.get("user_id", ""))
            for rn, r in rows_by_num.items()
            if rn not in sorted_delete_rows
        }
        ids_to_purge = set(deleted_user_ids) - kept_ids
        if ids_to_purge:
            me_resp = call_with_429_retry(
                gc.http_client.request,
                "get",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/'{master_evaluations_tab}'!A:ZZ",
                max_retries=max_retries,
                retry_forever=retry_forever,
                initial_wait=initial_wait,
                max_wait=max_wait,
                context=f"read '{master_evaluations_tab}' for duplicate-name cleanup ({sid})",
            )
            me_resp.raise_for_status()
            me_values = me_resp.json().get("values", [])
            if me_values:
                me_hdr_idx, me_headers = _detect_worksheet_header(
                    me_values,
                    required_headers=("employee_user_id", "evaluator_user_id"),
                    max_header_scan_rows=max_header_scan_rows,
                    tab_label=master_evaluations_tab,
                )
                emp_col = me_headers.index("employee_user_id")
                ev_col = me_headers.index("evaluator_user_id")
                me_del_nums = sorted(
                    [
                        me_hdr_idx + 2 + off
                        for off, raw_me in enumerate(me_values[me_hdr_idx + 1 :])
                        if _normalize_roster_user_id(raw_me[emp_col] if emp_col < len(raw_me) else "") in ids_to_purge
                        or _normalize_roster_user_id(raw_me[ev_col] if ev_col < len(raw_me) else "") in ids_to_purge
                    ],
                    reverse=True,
                )
                if me_del_nums and master_evaluations_tab in sheet_id_by_title and sheet_id_by_title[master_evaluations_tab] is not None:
                    me_sid_int = int(sheet_id_by_title[master_evaluations_tab])
                    me_reqs = [
                        {
                            "deleteDimension": {
                                "range": {
                                    "sheetId": me_sid_int,
                                    "dimension": "ROWS",
                                    "startIndex": rn - 1,
                                    "endIndex": rn,
                                }
                            }
                        }
                        for rn in me_del_nums
                    ]
                    try:
                        me_del_resp = call_with_429_retry(
                            gc.http_client.request,
                            "post",
                            f"https://sheets.googleapis.com/v4/spreadsheets/{sid}:batchUpdate",
                            json={"requests": me_reqs},
                            max_retries=max_retries,
                            retry_forever=retry_forever,
                            initial_wait=initial_wait,
                            max_wait=max_wait,
                            context=f"delete {len(me_del_nums)} master_evaluations rows for duplicate-name ({sid})",
                        )
                        me_del_resp.raise_for_status()
                    except Exception as me_err:
                        if not _is_protected_cell_error(me_err):
                            raise
                        emp_l = _col_index_to_letter(emp_col)
                        ev_l = _col_index_to_letter(ev_col)
                        me_clears = []
                        for rn in me_del_nums:
                            me_clears.append(f"'{master_evaluations_tab}'!{emp_l}{rn}")
                            me_clears.append(f"'{master_evaluations_tab}'!{ev_l}{rn}")
                        me_clr_resp = call_with_429_retry(
                            gc.http_client.request,
                            "post",
                            f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchClear",
                            json={"ranges": me_clears},
                            max_retries=max_retries,
                            retry_forever=retry_forever,
                            initial_wait=initial_wait,
                            max_wait=max_wait,
                            context=f"clear master_evaluations key cells for duplicate-name ({sid})",
                        )
                        me_clr_resp.raise_for_status()
                    me_deleted_rows = me_del_nums

    return {
        "spreadsheet_id": sid,
        "tab_name": tab_name,
        "deleted_row_numbers": sorted_delete_rows,
        "deleted_user_ids": deleted_user_ids,
        "resolution_method": resolution_method,
        "me_deleted_row_numbers": me_deleted_rows,
    }


