"""Google Sheets & Drive client helpers (OAuth, read, write, retry, ID resolution)."""

from pathlib import Path
import json
import re
import time
from urllib.parse import quote

from google.auth.exceptions import RefreshError
import gspread
from gspread.exceptions import APIError
import pandas as pd

from src.config import (
    AUTHORIZED_USER_FILE,
    CREDENTIALS_FILE,
    REPORT_WORKSHEET_NAMES,
    SERVICE_ACCOUNT_FILE,
    TEAM_SPREADSHEET_PREFIX,
    UPLOAD_BATCH_SIZE,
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

    run_id_col = next((c for c in ("run_id", "Run ID") if c in existing_headers), None)
    if run_id and run_id_col is not None:
        run_id_idx = existing_headers.index(run_id_col)
        existing_run_ids = {
            row[run_id_idx]
            for row in existing_values[1:]
            if run_id_idx < len(row) and row[run_id_idx]
        }
        if run_id in existing_run_ids:
            return {"status": "skipped_duplicate_run_id", "rows_appended": 0}

    if not data_rows:
        return {"status": "empty_no_rows", "rows_appended": 0}

    required_rows = len(existing_values) + len(data_rows)
    required_cols = max(len(headers), 1)
    if isinstance(getattr(ws, "row_count", None), int) and ws.row_count < required_rows:
        call_with_429_retry(ws.add_rows, required_rows - ws.row_count)
    if isinstance(getattr(ws, "col_count", None), int) and ws.col_count < required_cols:
        call_with_429_retry(ws.add_cols, required_cols - ws.col_count)

    for start_idx in range(0, len(data_rows), batch_size):
        if start_idx > 0:
            time.sleep(1.0)
        call_with_429_retry(
            ws.append_rows,
            values=data_rows[start_idx : start_idx + batch_size],
            value_input_option="USER_ENTERED",
        )
    return {"status": "appended", "rows_appended": len(data_rows)}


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
