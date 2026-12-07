"""Backend helpers for the Streamlit Collection Monitoring Dashboard."""

import hmac
import json
import math
import os
from pathlib import Path
import time
from typing import Callable

import pandas as pd

from src.account_data import load_account_employees, load_account_employees_from_sheet
from src.collection_monitoring import (
    ISSUE_DETAILS_COLUMNS,
    MEMBER_PROGRESS_COLUMNS,
    MONITORING_RUN_HISTORY_COLUMNS,
    PROJECT_TRACKER_COLUMNS,
    SYNC_REPORT_COLUMNS,
    load_spreadsheet_cycles,
    reconcile_discovered_with_registry,
    run_collection_monitoring,
    save_monitoring_reports_locally,
)
from src.config import (
    ACCOUNT_DATA_DIR,
    ACCOUNT_SPREADSHEET_ID,
    ACCOUNT_WORKSHEET_NAME,
    BASE_DIR,
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    MIN_PEER_COUNT,
    MONITORING_REPORTS_DIR,
    MONITORING_WORKSHEET_NAMES,
    REPORT_SPREADSHEET_ID,
    SPREADSHEET_CYCLES_FILE,
    TEAM_SPREADSHEET_PREFIX,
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
        filtered = filtered[id_match | desc_match]
    return filtered.reset_index(drop=True)


def run_live_monitoring_scan(
    progress_callback: Callable[[int, int, str], None] | None = None,
    delay_seconds: float = 1.5,
    evaluation_year: str = DEFAULT_EVALUATION_YEAR,
    evaluation_round: int = DEFAULT_EVALUATION_ROUND,
    min_peer_count: int = MIN_PEER_COUNT,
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

    teams_data: list[dict] = []
    total_discovered = len(discovered)
    for idx, item in enumerate(discovered):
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
            progress_callback(idx + 1, total_discovered, item["team_name"])
        if delay_seconds > 0 and idx < total_discovered - 1:
            time.sleep(delay_seconds)

    for missing in recon["missing_from_drive"]:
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

    monitoring_result = run_collection_monitoring(
        teams_data=teams_data,
        working_ids=working_ids,
        spreadsheet_cycles=spreadsheet_cycles,
        evaluation_year=evaluation_year,
        evaluation_round=evaluation_round,
        min_peer_count=min_peer_count,
    )
    local_paths = save_monitoring_reports_locally(
        monitoring_result=monitoring_result,
        reports_dir=MONITORING_REPORTS_DIR,
    )

    return {
        "monitoring_result": monitoring_result,
        "local_paths": local_paths,
        "account_source_file": account_info["source_file"],
    }
