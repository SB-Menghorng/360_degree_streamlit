"""Tab 3: Refresh & Validate Team Progress presentation module."""

from typing import Callable

import pandas as pd
import streamlit as st

from src import quick_actions_service as _qa_svc
from src.collection_monitoring import (
    extract_direct_reports_from_users_df,
    publish_monitoring_reports_to_sheets,
)
from src.config import (
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    EXACT_SUPERVISOR_COUNT,
    MIN_PEER_COUNT,
    MIN_PEER_COUNT_MULTI_SUBORDINATE,
    MIN_PEER_COUNT_ONE_SUBORDINATE,
    MIN_SUBORDINATE_COUNT_IF_MANAGER,
    MONITORING_WORKSHEET_NAMES,
    NO_SUPERVISOR_TEAMS,
    now_phnom_penh,
)
from src.core.identifiers import is_broken_formula_text
from src.monitoring_dashboard import (
    filter_issue_details,
    filter_member_progress,
    filter_project_tracker,
    rescan_single_team_into_snapshot,
    run_live_monitoring_scan,
)
from src.sheets_client import (
    find_duplicate_roster_name_rows,
    find_duplicate_team_member_rows,
    find_missing_evaluation_year_rows,
    get_authenticated_gspread_client,
)
from src.ui.components import (
    render_csv_download,
    render_kpi_strip,
    render_section_header,
    require_admin,
)

TRACKER_PRESET_OPTIONS = [
    "All",
    "Needs Attention",
    "In Progress",
    "Not Started",
    "Completed",
    "Has Sync Candidates",
]

TRACKER_CURATED_COLUMNS = [
    "Team Name",
    "Team Progress Status",
    "Progress (%)",
    "Completed Members",
    "Working Members",
    "Members With Issues",
    "Ready To Add",
    "Spreadsheet URL",
]

_STATUS_SORT_PRIORITY = {
    "INSPECTION_FAILED": 0,
    "NOT_STARTED": 1,
    "IN_PROGRESS": 2,
    "NO_ACTIVE_MEMBERS": 3,
    "COMPLETED": 4,
}


def sort_project_tracker_exception_first(df: pd.DataFrame) -> pd.DataFrame:
    """Sort teams deterministically worst-first: Failed -> Not Started -> Lowest % -> Completed."""
    if df.empty:
        return df.copy()
    work = df.copy()
    status_series = (
        work["Team Progress Status"].astype(str)
        if "Team Progress Status" in work.columns
        else pd.Series("", index=work.index)
    )
    pct_series = (
        pd.to_numeric(work["Progress (%)"], errors="coerce")
        if "Progress (%)" in work.columns
        else pd.Series(float("nan"), index=work.index)
    )
    name_series = (
        work["Team Name"].astype(str).str.lower()
        if "Team Name" in work.columns
        else pd.Series("", index=work.index)
    )

    work["_sort_status"] = status_series.map(lambda s: _STATUS_SORT_PRIORITY.get(s, 5))
    work["_sort_pct"] = pct_series.fillna(-1.0)
    work["_sort_name"] = name_series

    sorted_df = work.sort_values(
        by=["_sort_status", "_sort_pct", "_sort_name"],
        ascending=[True, True, True],
        kind="mergesort",
    ).drop(columns=["_sort_status", "_sort_pct", "_sort_name"])
    return sorted_df.reset_index(drop=True)


def apply_tracker_preset_filter(df: pd.DataFrame, preset: str | None) -> pd.DataFrame:
    """Apply a quick triage preset filter to Project_Tracker without mutating the source."""
    if df.empty or not preset or preset == "All":
        return df.copy()

    status_col = (
        df["Team Progress Status"].astype(str)
        if "Team Progress Status" in df.columns
        else pd.Series("", index=df.index)
    )
    issues_num = (
        pd.to_numeric(df["Members With Issues"], errors="coerce").fillna(0)
        if "Members With Issues" in df.columns
        else pd.Series(0, index=df.index)
    )
    ready_num = (
        pd.to_numeric(df["Ready To Add"], errors="coerce").fillna(0)
        if "Ready To Add" in df.columns
        else pd.Series(0, index=df.index)
    )
    missing_num = (
        pd.to_numeric(df["Missing From Team Member"], errors="coerce").fillna(0)
        if "Missing From Team Member" in df.columns
        else pd.Series(0, index=df.index)
    )

    if preset == "Needs Attention":
        mask = (
            status_col.isin(["INSPECTION_FAILED", "NOT_STARTED"])
            | (issues_num > 0)
            | (ready_num > 0)
        )
    elif preset == "In Progress":
        mask = status_col == "IN_PROGRESS"
    elif preset == "Not Started":
        mask = status_col == "NOT_STARTED"
    elif preset == "Completed":
        mask = status_col == "COMPLETED"
    elif preset == "Has Sync Candidates":
        mask = (ready_num > 0) | (missing_num > 0)
    else:
        return df.copy()

    return df.loc[mask].reset_index(drop=True)


def select_tracker_display_columns(
    df: pd.DataFrame,
    show_all_columns: bool = False,
) -> pd.DataFrame:
    """Return all columns when toggled on, or curated high-signal columns for display."""
    if show_all_columns:
        return df.copy()
    cols = [col for col in TRACKER_CURATED_COLUMNS if col in df.columns]
    if not cols:
        return df.copy()
    return df[cols].copy()


def resolve_selected_team_state(
    sorted_tracker: pd.DataFrame,
    selected_row_indices: list[int] | None,
) -> tuple[str, str]:
    """Resolve stable (spreadsheet_id, team_name) from a selected row index in sorted_tracker."""
    if sorted_tracker.empty or not selected_row_indices:
        return "", ""
    idx = selected_row_indices[0]
    if not isinstance(idx, int) or idx < 0 or idx >= len(sorted_tracker):
        return "", ""
    row = sorted_tracker.iloc[idx]
    sid = str(row.get("Spreadsheet ID", "")).strip()
    tname = str(row.get("Team Name", "")).strip()
    return sid, tname


def is_team_visible_in_tracker(
    sorted_tracker: pd.DataFrame,
    spreadsheet_id: str,
    team_name: str,
) -> bool:
    """Return True if the selected team still exists in the filtered/sorted tracker view."""
    if sorted_tracker.empty or (not spreadsheet_id and not team_name):
        return False
    if spreadsheet_id and "Spreadsheet ID" in sorted_tracker.columns:
        return bool((sorted_tracker["Spreadsheet ID"].astype(str).str.strip() == spreadsheet_id).any())
    if team_name and "Team Name" in sorted_tracker.columns:
        return bool((sorted_tracker["Team Name"].astype(str).str.strip() == team_name).any())
    return False


def filter_detail_frames_for_team(
    df_members: pd.DataFrame,
    df_issues: pd.DataFrame,
    df_sync: pd.DataFrame,
    team_name: str = "",
    spreadsheet_id: str = "",
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Scope Member_Progress, Issue_Details, and Team_Member_Sync to a selected team."""
    if not team_name and not spreadsheet_id:
        return df_members, df_issues, df_sync

    m_out = (
        df_members[df_members["Team"].astype(str).str.strip() == team_name].reset_index(drop=True)
        if not df_members.empty and team_name and "Team" in df_members.columns
        else df_members.iloc[0:0].copy()
    )
    i_out = (
        df_issues[df_issues["Team"].astype(str).str.strip() == team_name].reset_index(drop=True)
        if not df_issues.empty and team_name and "Team" in df_issues.columns
        else df_issues.iloc[0:0].copy()
    )
    if df_sync.empty:
        s_out = df_sync.copy()
    elif spreadsheet_id and "Spreadsheet ID" in df_sync.columns:
        s_out = df_sync[
            df_sync["Spreadsheet ID"].astype(str).str.strip() == spreadsheet_id
        ].reset_index(drop=True)
    elif team_name and "Team" in df_sync.columns:
        s_out = df_sync[df_sync["Team"].astype(str).str.strip() == team_name].reset_index(drop=True)
    else:
        s_out = df_sync.iloc[0:0].copy()

    return m_out, i_out, s_out


def build_publish_impact_plan(snapshot: dict, report_spreadsheet_id: str) -> list[dict]:
    """Build a structured preview of worksheets, operations, and row counts before publishing."""
    reports = snapshot.get("reports", {})
    plan: list[dict] = []
    snapshot_keys = ("project_tracker", "member_progress", "issue_details", "team_member_sync")
    for key in snapshot_keys:
        df = reports.get(key, pd.DataFrame())
        plan.append({
            "Target Spreadsheet": report_spreadsheet_id,
            "Worksheet": MONITORING_WORKSHEET_NAMES[key],
            "Operation": "Replace Snapshot",
            "Rows": len(df),
            "Notes": "Overwrites current snapshot tab cleanly",
        })
    hist_df = reports.get("run_history", pd.DataFrame())
    plan.append({
        "Target Spreadsheet": report_spreadsheet_id,
        "Worksheet": MONITORING_WORKSHEET_NAMES["run_history"],
        "Operation": "Append (Run ID Dedup)",
        "Rows": len(hist_df),
        "Notes": f"Skips automatically if Run ID '{snapshot.get('run_id', '')}' already exists",
    })
    return plan


def summarize_publish_result(pub_result: dict, expected_run_id: str) -> dict:
    """Classify publish_monitoring_reports_to_sheets output into replaced/appended/skipped/failed."""
    worksheets = pub_result.get("worksheets", {}) if isinstance(pub_result, dict) else {}
    replaced: list[str] = []
    appended: list[str] = []
    skipped_duplicate: list[str] = []
    failed: list[str] = []
    rows: list[dict] = []

    for key, ws_name in MONITORING_WORKSHEET_NAMES.items():
        info = worksheets.get(key)
        if not isinstance(info, dict):
            failed.append(ws_name)
            rows.append({
                "Worksheet": ws_name,
                "Outcome": "FAILED",
                "Details": "Missing publish result",
            })
            continue

        status = str(info.get("status", "unknown"))
        if status == "replaced":
            replaced.append(ws_name)
            outcome = "REPLACED"
            detail = f"{info.get('rows_written', 0)} row(s) written"
        elif status in ("initialized", "appended"):
            appended.append(ws_name)
            outcome = "APPENDED"
            detail = f"{info.get('rows_appended', 0)} row(s) ({status})"
        elif status == "skipped_duplicate_run_id":
            skipped_duplicate.append(ws_name)
            outcome = "SKIPPED_DUPLICATE"
            detail = f"Run ID '{expected_run_id}' already recorded"
        else:
            failed.append(ws_name)
            outcome = "FAILED"
            detail = status

        rows.append({
            "Worksheet": ws_name,
            "Outcome": outcome,
            "Details": detail,
        })

    verified = pub_result.get("status") == "PUBLISHED" and len(failed) == 0 and len(rows) == 5
    return {
        "run_id": expected_run_id,
        "overall_status": pub_result.get("status", "UNKNOWN"),
        "verified": verified,
        "replaced": replaced,
        "appended": appended,
        "skipped_duplicate": skipped_duplicate,
        "failed": failed,
        "rows": rows,
    }


def execute_verified_publish(
    role: str | None,
    snapshot: dict,
    report_id: str,
    gc=None,
) -> dict:
    """Execute Admin-authorized Google Sheets publish and verify worksheet outcomes."""
    require_admin(role, "Publish to Google Sheets")
    if not report_id:
        raise ValueError("REPORT_SPREADSHEET_ID is not configured in .env or Secrets.")
    if snapshot is None:
        raise ValueError("No monitoring snapshot selected to publish.")

    client = gc or get_authenticated_gspread_client()
    pub_result = publish_monitoring_reports_to_sheets(
        monitoring_result={
            "run_id": snapshot["run_id"],
            "reports": snapshot["reports"],
        },
        gc=client,
        report_spreadsheet_id=report_id,
        enable_sheets_upload=True,
    )
    return summarize_publish_result(pub_result, snapshot["run_id"])


def _resolve_team_spreadsheet_id(snapshot: dict, team_name: str, spreadsheet_id: str = "") -> str:
    return _qa_svc.resolve_team_spreadsheet_id(snapshot, team_name, spreadsheet_id)


def _resolve_team_spreadsheet_id_lenient(snapshot: dict, team_name: str, spreadsheet_id: str = "") -> str:
    return _qa_svc.resolve_team_spreadsheet_id_lenient(snapshot, team_name, spreadsheet_id)


def _extract_snapshot_not_working_ids(snapshot: dict | None) -> set[str]:
    return _qa_svc.extract_snapshot_not_working_ids(snapshot)


def _resolve_session_global_users_df(global_users_df: pd.DataFrame | None = None) -> pd.DataFrame | None:
    if isinstance(global_users_df, pd.DataFrame):
        return global_users_df
    try:
        cand = st.session_state.get("tab2_df_users")
        if isinstance(cand, pd.DataFrame) and not cand.empty:
            return cand
    except Exception:
        pass
    return None


def _resolve_session_collected_evals_df(collected_evals_df: pd.DataFrame | None = None) -> pd.DataFrame | None:
    if isinstance(collected_evals_df, pd.DataFrame):
        return collected_evals_df
    try:
        cand = st.session_state.get("tab2_df_collected")
        if isinstance(cand, pd.DataFrame) and not cand.empty:
            return cand
    except Exception:
        pass
    return None


def load_duplicate_roster_preview(role, snapshot, team_name, employee_id, spreadsheet_id="", gc=None) -> dict:
    return _qa_svc.load_duplicate_roster_preview(
        role, snapshot, team_name, employee_id, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        finder_fn=find_duplicate_team_member_rows,
    )


def execute_duplicate_roster_resolution(
    role, snapshot, team_name, employee_id, keep_row_number, delete_row_numbers, expected_fingerprint,
    spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.execute_duplicate_roster_resolution(
        role, snapshot, team_name, employee_id, keep_row_number, delete_row_numbers, expected_fingerprint,
        spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_duplicate_roster_name_preview(
    role, snapshot, team_name, target_name="", employee_ids=None, spreadsheet_id="", gc=None
) -> dict:
    return _qa_svc.load_duplicate_roster_name_preview(
        role, snapshot, team_name, target_name=target_name, employee_ids=employee_ids,
        spreadsheet_id=spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        finder_fn=find_duplicate_roster_name_rows,
    )


def execute_duplicate_roster_name_resolution(
    role, snapshot, team_name, delete_row_numbers, expected_fingerprint,
    also_delete_me_rows=False, target_name="", employee_ids=None, spreadsheet_id="", gc=None,
    rescan_fn=None,
) -> dict:
    return _qa_svc.execute_duplicate_roster_name_resolution(
        role, snapshot, team_name, delete_row_numbers, expected_fingerprint,
        also_delete_me_rows=also_delete_me_rows,
        target_name=target_name,
        employee_ids=employee_ids,
        spreadsheet_id=spreadsheet_id,
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_fn or rescan_single_team_into_snapshot,
    )


def load_missing_year_preview(role, snapshot, team_name, employee_id=None, spreadsheet_id="", gc=None) -> dict:
    return _qa_svc.load_missing_year_preview(
        role, snapshot, team_name, employee_id, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        finder_fn=find_missing_evaluation_year_rows,
    )


def execute_missing_year_resolution(
    role, snapshot, team_name, target_year, row_numbers, expected_fingerprint,
    employee_id=None, spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.execute_missing_year_resolution(
        role, snapshot, team_name, target_year, row_numbers, expected_fingerprint,
        employee_id, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_supervisor_conflict_preview(role, snapshot, team_name, employee_ids=None, spreadsheet_id="", gc=None) -> dict:
    return _qa_svc.load_supervisor_conflict_preview(
        role, snapshot, team_name, employee_ids, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_supervisor_conflict_resolution(
    role, snapshot, team_name, source_choice, employee_ids, expected_fingerprint,
    spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.execute_supervisor_conflict_resolution(
        role, snapshot, team_name, source_choice, employee_ids, expected_fingerprint,
        spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_not_working_preview(
    role, snapshot, team_name, target_user_ids, include_team_member=True, spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.load_not_working_preview(
        role, snapshot, team_name, target_user_ids, include_team_member, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_not_working_resolution(
    role, snapshot, team_name, target_user_ids, expected_fingerprint,
    include_team_member=True, spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.execute_not_working_resolution(
        role, snapshot, team_name, target_user_ids, expected_fingerprint,
        include_team_member, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_missing_status_preview(role, snapshot, team_name, employee_id=None, spreadsheet_id="", gc=None) -> dict:
    return _qa_svc.load_missing_status_preview(
        role, snapshot, team_name, employee_id, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_missing_status_resolution(
    role, snapshot, team_name, target_status, row_numbers, expected_fingerprint,
    employee_id=None, spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.execute_missing_status_resolution(
        role, snapshot, team_name, target_status, row_numbers, expected_fingerprint,
        employee_id, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_unknown_rel_preview(
    role, snapshot, team_name, employee_id=None, spreadsheet_id="", mode="unknown", gc=None,
) -> dict:
    return _qa_svc.load_unknown_rel_preview(
        role, snapshot, team_name, employee_id, spreadsheet_id, mode, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_unknown_rel_resolution(
    role, snapshot, team_name, row_updates, expected_fingerprint,
    employee_id=None, spreadsheet_id="", mode="unknown", gc=None,
) -> dict:
    return _qa_svc.execute_unknown_rel_resolution(
        role, snapshot, team_name, row_updates, expected_fingerprint,
        employee_id, spreadsheet_id, mode, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_invalid_evaluator_preview(
    role, snapshot, team_name, employee_id=None, spreadsheet_id="", mode="invalid_evaluator", gc=None,
) -> dict:
    return _qa_svc.load_invalid_evaluator_preview(
        role, snapshot, team_name, employee_id, spreadsheet_id, mode, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_invalid_evaluator_resolution(
    role, snapshot, team_name, row_numbers, expected_fingerprint,
    employee_id=None, spreadsheet_id="", mode="invalid_evaluator", gc=None,
) -> dict:
    return _qa_svc.execute_invalid_evaluator_resolution(
        role, snapshot, team_name, row_numbers, expected_fingerprint,
        employee_id, spreadsheet_id, mode, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_extra_supervisor_preview(role, snapshot, team_name, employee_id, spreadsheet_id="", gc=None) -> dict:
    return _qa_svc.load_extra_supervisor_preview(
        role, snapshot, team_name, employee_id, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_extra_supervisor_resolution(
    role, snapshot, team_name, employee_id, keep_row_number, delete_row_numbers, expected_fingerprint,
    spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.execute_extra_supervisor_resolution(
        role, snapshot, team_name, employee_id, keep_row_number, delete_row_numbers, expected_fingerprint,
        spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_duplicate_relationship_preview(
    role, snapshot, team_name, employee_id=None, spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.load_duplicate_relationship_preview(
        role, snapshot, team_name, employee_id, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_duplicate_relationship_resolution(
    role, snapshot, team_name, row_numbers, expected_fingerprint,
    employee_id=None, spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.execute_duplicate_relationship_resolution(
        role, snapshot, team_name, row_numbers, expected_fingerprint,
        employee_id, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_missing_supervisor_preview(
    role, snapshot, team_name, employee_ids=None, spreadsheet_id="", gc=None,
    global_users_df=None, collected_evals_df=None,
) -> dict:
    return _qa_svc.load_missing_supervisor_preview(
        role, snapshot, team_name, employee_ids, spreadsheet_id, gc=gc,
        global_users_df=_resolve_session_global_users_df(global_users_df),
        collected_evals_df=_resolve_session_collected_evals_df(collected_evals_df),
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_missing_supervisor_resolution(
    role, snapshot, team_name, rows_to_add, expected_fingerprint,
    employee_ids=None, spreadsheet_id="", gc=None,
    global_users_df=None, collected_evals_df=None,
) -> dict:
    return _qa_svc.execute_missing_supervisor_resolution(
        role, snapshot, team_name, rows_to_add, expected_fingerprint,
        employee_ids, spreadsheet_id, gc=gc,
        global_users_df=_resolve_session_global_users_df(global_users_df),
        collected_evals_df=_resolve_session_collected_evals_df(collected_evals_df),
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_no_relationships_preview(
    role, snapshot, team_name, employee_ids=None, include_teammate_peers=False,
    max_peers_per_employee=5, spreadsheet_id="", global_users_df=None, gc=None,
) -> dict:
    return _qa_svc.load_no_relationships_preview(
        role, snapshot, team_name, employee_ids, include_teammate_peers,
        max_peers_per_employee, spreadsheet_id,
        global_users_df=_resolve_session_global_users_df(global_users_df),
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_no_relationships_resolution(
    role, snapshot, team_name, rows_to_add, expected_fingerprint,
    spreadsheet_id="", global_users_df=None, gc=None,
) -> dict:
    return _qa_svc.execute_no_relationships_resolution(
        role, snapshot, team_name, rows_to_add, expected_fingerprint,
        spreadsheet_id,
        global_users_df=_resolve_session_global_users_df(global_users_df),
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_team_header_or_delete_preview(role, snapshot, team_name, spreadsheet_id="", gc=None) -> dict:
    return _qa_svc.load_team_header_or_delete_preview(
        role, snapshot, team_name, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_team_header_repair_resolution(
    role, snapshot, team_name, expected_fingerprint, spreadsheet_id="", gc=None,
) -> dict:
    return _qa_svc.execute_team_header_repair_resolution(
        role, snapshot, team_name, expected_fingerprint, spreadsheet_id, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def execute_delete_empty_team_resolution(
    role, snapshot, team_name, expected_fingerprint,
    spreadsheet_id="", trash_in_drive=True, registry_path=None, reports_dir=None, gc=None,
) -> dict:
    return _qa_svc.execute_delete_empty_team_resolution(
        role, snapshot, team_name, expected_fingerprint,
        spreadsheet_id, trash_in_drive, registry_path, reports_dir, gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def load_name_issues_preview(
    role,
    snapshot,
    team_name,
    employee_id=None,
    spreadsheet_id="",
    expected_names_by_id=None,
    gc=None,
) -> dict:
    return _qa_svc.load_name_issues_preview(
        role,
        snapshot,
        team_name,
        employee_id=employee_id,
        spreadsheet_id=spreadsheet_id,
        expected_names_by_id=expected_names_by_id,
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_name_issues_resolution(
    role,
    snapshot,
    team_name,
    updates,
    expected_fingerprint,
    employee_id=None,
    expected_names_by_id=None,
    spreadsheet_id="",
    gc=None,
    progress_callback=None,
) -> dict:
    return _qa_svc.execute_name_issues_resolution(
        role,
        snapshot,
        team_name,
        updates=updates,
        expected_fingerprint=expected_fingerprint,
        employee_id=employee_id,
        expected_names_by_id=expected_names_by_id,
        spreadsheet_id=spreadsheet_id,
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
        progress_callback=progress_callback,
    )


def load_cross_team_name_propagation_preview(
    role,
    snapshot,
    target_name_by_id,
    gc=None,
    progress_callback=None,
) -> dict:
    """Admin-gated cross-team preview of cells differing from target_name_by_id."""
    return _qa_svc.load_cross_team_name_propagation_preview(
        role=role,
        snapshot=snapshot,
        target_name_by_id=target_name_by_id,
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        progress_callback=progress_callback,
    )


def execute_cross_team_name_propagation(
    role,
    snapshot,
    target_name_by_id,
    selected_cells_by_sid,
    expected_fingerprint,
    gc=None,
    progress_callback=None,
) -> dict:
    """Execute Admin-gated cross-team name propagation and refresh updated teams."""
    return _qa_svc.execute_cross_team_name_propagation(
        role=role,
        snapshot=snapshot,
        target_name_by_id=target_name_by_id,
        selected_cells_by_sid=selected_cells_by_sid,
        expected_fingerprint=expected_fingerprint,
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
        progress_callback=progress_callback,
    )


def execute_register_unregistered_team(
    role,
    snapshot,
    team_name,
    spreadsheet_id="",
    *,
    evaluation_year=None,
    evaluation_round=None,
    verify_cycle=True,
    gc=None,
) -> dict:
    """Register a discovered team in team_spreadsheets.json & spreadsheet_cycles.json and re-scan."""
    return _qa_svc.execute_register_unregistered_team(
        role=role,
        snapshot=snapshot,
        team_name=team_name,
        spreadsheet_id=spreadsheet_id,
        evaluation_year=evaluation_year,
        evaluation_round=evaluation_round,
        verify_cycle=verify_cycle,
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


def load_duplicate_evaluator_pair_preview(
    role,
    snapshot,
    team_name,
    employee_id=None,
    spreadsheet_id="",
    gc=None,
) -> dict:
    return _qa_svc.load_duplicate_evaluator_pair_preview(
        role,
        snapshot,
        team_name,
        employee_id=employee_id,
        spreadsheet_id=spreadsheet_id,
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
    )


def execute_duplicate_evaluator_pair_resolution(
    role,
    snapshot,
    team_name,
    row_numbers,
    expected_fingerprint,
    action="delete",
    employee_id=None,
    spreadsheet_id="",
    gc=None,
) -> dict:
    return _qa_svc.execute_duplicate_evaluator_pair_resolution(
        role,
        snapshot,
        team_name,
        row_numbers=row_numbers,
        expected_fingerprint=expected_fingerprint,
        action=action,
        employee_id=employee_id,
        spreadsheet_id=spreadsheet_id,
        gc=gc,
        client_fn=lambda: get_authenticated_gspread_client(),
        rescan_fn=rescan_single_team_into_snapshot,
    )


@st.dialog("Publish Monitoring Snapshot to Google Sheets", width="large")
def _open_publish_dialog(
    role: str,
    snapshot: dict,
    report_id: str,
    on_cache_clear: Callable[[], None],
) -> None:
    require_admin(role, "Publish to Google Sheets")
    plan = build_publish_impact_plan(snapshot, report_id)

    st.markdown(
        f"**Target Spreadsheet ID:** `{report_id}`  \n"
        f"**Snapshot Run ID:** `{snapshot.get('run_id', '')}`"
    )
    st.dataframe(pd.DataFrame(plan), width="stretch", hide_index=True)

    confirm_publish = st.checkbox(
        "I confirm updating these 5 worksheets in Google Sheets",
        value=False,
        key="confirm_sheets_publish_dialog",
    )

    c_cancel, c_confirm = st.columns(2)
    with c_cancel:
        if st.button("Cancel", width="stretch", key="cancel_publish_dialog_btn"):
            st.rerun()
    with c_confirm:
        if st.button(
            "Confirm & Publish",
            type="primary",
            disabled=not confirm_publish,
            width="stretch",
            key="confirm_publish_dialog_btn",
        ):
            with st.status("Publishing monitoring tabs to Google Sheets...", expanded=True) as pub_status:
                try:
                    st.write("Authenticating with Google Sheets...")
                    verification = execute_verified_publish(role, snapshot, report_id)
                    st.session_state["last_publish_report"] = verification
                    st.session_state.pop("last_publish_error", None)
                    on_cache_clear()
                    if verification["verified"]:
                        pub_status.update(
                            label=f"Verified publish complete (Run ID: {verification['run_id']})",
                            state="complete",
                            expanded=False,
                        )
                    else:
                        pub_status.update(
                            label="Publish completed with warnings/failures",
                            state="error",
                            expanded=True,
                        )
                    st.rerun()
                except Exception as error:
                    st.session_state["last_publish_error"] = f"{type(error).__name__}: {error}"
                    pub_status.update(label="Google Sheets publish failed", state="error", expanded=True)
                    st.error(st.session_state["last_publish_error"])


def _finalize_live_scan_job(job: dict, on_cache_clear: Callable[[], None]) -> None:
    """Transfer finished background scan state to session feedback/error and clear job."""
    st.session_state["last_scan_logs"] = list(job.get("logs") or [])
    if job.get("cancelled"):
        st.session_state["last_scan_error"] = "Live scan stopped by user."
        st.session_state.pop("last_scan_feedback", None)
    elif job.get("error"):
        st.session_state["last_scan_error"] = job["error"]
        st.session_state.pop("last_scan_feedback", None)
    elif isinstance(job.get("result"), dict):
        res = job["result"]["monitoring_result"]
        summary = res.get("summary", {})
        total_teams = summary.get("Total Discovered Teams", "0")
        ok_teams = summary.get("Successfully Inspected Teams", "0")
        failed_teams = summary.get("Failed Teams", "0")
        st.session_state["last_scan_feedback"] = (
            f"Live scan `{res['run_id']}` saved: {ok_teams}/{total_teams} teams inspected, "
            f"{failed_teams} failed, {summary.get('Total Issues', 0)} issues."
        )
        st.session_state.pop("last_scan_error", None)
        st.session_state["_select_latest_snapshot"] = True
        on_cache_clear()
    st.session_state.pop("live_scan_job", None)


@st.fragment(run_every=1)
def _render_live_scan_progress_fragment(on_cache_clear: Callable[[], None]) -> None:
    job = st.session_state.get("live_scan_job")
    if not isinstance(job, dict):
        return
    with job["lock"]:
        done = bool(job["done"])
        step_idx = int(job["step"])
        current = int(job["current"])
        total = int(job["total"])
        team_name = str(job["team"])
        logs_snapshot = list(job["logs"])
        cancelling = bool(job["cancel_event"].is_set())

    if done:
        _finalize_live_scan_job(job, on_cache_clear)
        st.rerun(scope="app")
        return

    s1 = "[x]" if step_idx > 1 else "[>]"
    s2 = "[x]" if step_idx > 2 else ("[>]" if step_idx == 2 else "[ ]")
    s3 = "[x]" if step_idx > 3 else ("[>]" if step_idx == 3 else "[ ]")
    suffix = f" ({current}/{total})" if step_idx >= 2 and total else ""
    label = "Stopping live Google Drive scan after current team..." if cancelling else "Running live Google Drive scan..."

    with st.status(label, expanded=True):
        st.markdown(
            f"**Processing Steps:**  \n"
            f"- `{s1}` Step 1: Authenticate & discover team spreadsheets  \n"
            f"- `{s2}` Step 2: Scan team worksheets{suffix}  \n"
            f"- `{s3}` Step 3: Validate, build reports & save snapshot"
        )
        frac = current / max(total, 1) if total else 0.0
        prog_text = (
            f"Completed {current}/{total} team(s) • Current: {team_name}"
            if total
            else "Authenticating and discovering team spreadsheets..."
        )
        st.progress(frac, text=prog_text)
        if logs_snapshot:
            st.code("\n".join(logs_snapshot[-12:]), language="text")


def _run_inline_live_scan(
    role: str,
    min_peer: int,
    on_cache_clear: Callable[[], None],
    evaluation_year: str = DEFAULT_EVALUATION_YEAR,
    evaluation_round: int = DEFAULT_EVALUATION_ROUND,
    min_peer_one_sub: int = MIN_PEER_COUNT_ONE_SUBORDINATE,
    min_peer_multi_sub: int = MIN_PEER_COUNT_MULTI_SUBORDINATE,
    exact_supervisor: int = EXACT_SUPERVISOR_COUNT,
    min_sub_if_manager: int = MIN_SUBORDINATE_COUNT_IF_MANAGER,
    auto_derive_subordinates: bool = True,
    no_supervisor_teams: list[str] | None = None,
    delay_seconds: float = 1.5,
    skip_completed: bool = False,
    target_teams: list[str] | None = None,
    existing_snapshot: dict | None = None,
) -> None:
    import threading

    require_admin(role, "Run Live Google Drive Scan")

    df_users_ctx = st.session_state.get("df_users")
    if df_users_ctx is None or not isinstance(df_users_ctx, pd.DataFrame) or df_users_ctx.empty:
        df_users_ctx = st.session_state.get("tab2_df_users")
    extra_direct_reports = extract_direct_reports_from_users_df(df_users_ctx)

    class _ScanCancelled(Exception):
        pass

    cancel_event = threading.Event()
    lock = threading.Lock()
    job: dict = {
        "cancel_event": cancel_event,
        "lock": lock,
        "done": False,
        "cancelled": False,
        "step": 1,
        "current": 0,
        "total": 0,
        "team": "",
        "logs": [],
        "result": None,
        "error": None,
    }
    st.session_state["live_scan_job"] = job

    def _append_log(text: str) -> None:
        ts = now_phnom_penh().strftime("%H:%M:%S")
        with lock:
            job["logs"].append(f"[{ts}] {text}")

    def _on_progress(current: int, total: int, team_name: str) -> None:
        if cancel_event.is_set():
            raise _ScanCancelled("Scan stopped by user.")
        with lock:
            job["step"] = 2
            job["current"] = current
            job["total"] = total
            job["team"] = team_name
        _append_log(f"[{current}/{total}] Inspected team: {team_name}")
        if cancel_event.is_set():
            raise _ScanCancelled("Scan stopped by user.")

    def _worker() -> None:
        _append_log("Authenticating Google Drive / Sheets client and loading registry...")
        try:
            scan_out = run_live_monitoring_scan(
                progress_callback=_on_progress,
                delay_seconds=float(delay_seconds),
                evaluation_year=str(evaluation_year).strip() or DEFAULT_EVALUATION_YEAR,
                evaluation_round=int(evaluation_round),
                min_peer_count=int(min_peer),
                min_peer_count_one_subordinate=int(min_peer_one_sub),
                min_peer_count_multi_subordinate=int(min_peer_multi_sub),
                exact_supervisor_count=int(exact_supervisor),
                min_subordinate_count_if_manager=int(min_sub_if_manager),
                auto_derive_subordinates=bool(auto_derive_subordinates),
                no_supervisor_teams=no_supervisor_teams,
                skip_completed=bool(skip_completed),
                target_teams=target_teams,
                existing_snapshot=existing_snapshot,
                **({"extra_direct_reports": extra_direct_reports} if extra_direct_reports else {}),
            )
            with lock:
                job["step"] = 3
            _append_log("Building monitoring reports and saving local snapshot...")
            res = scan_out["monitoring_result"]
            summary = res.get("summary", {})
            _append_log(
                f"Done: run_id={res['run_id']} | inspected={summary.get('Successfully Inspected Teams', 0)}/"
                f"{summary.get('Total Discovered Teams', 0)} | failed={summary.get('Failed Teams', 0)}"
            )
            with lock:
                job["step"] = 4
                job["result"] = scan_out
                job["done"] = True
        except _ScanCancelled:
            _append_log("STOPPED: Live scan cancelled by user.")
            with lock:
                job["cancelled"] = True
                job["done"] = True
        except Exception as error:
            err_msg = f"Live scan failed ({type(error).__name__}): {error}"
            _append_log(f"ERROR: {err_msg}")
            with lock:
                job["error"] = err_msg
                job["done"] = True

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    worker.join(timeout=0.1)

    if job["done"]:
        _finalize_live_scan_job(job, on_cache_clear)
        if not job.get("error") and not job.get("cancelled"):
            st.rerun()
    else:
        st.rerun()


@st.fragment
def _render_detail_panel_fragment(
    run_id: str,
    df_members: pd.DataFrame,
    df_issues: pd.DataFrame,
    df_sync: pd.DataFrame,
    df_history: pd.DataFrame,
    selected_sid: str,
    selected_team: str,
    role: str = "viewer",
    snapshot: dict | None = None,
    on_cache_clear: Callable[[], None] | None = None,
) -> None:
    """Isolated detail panel for Member Progress, Issue Details, Sync, and Run History."""
    scoped_members, scoped_issues, scoped_sync = filter_detail_frames_for_team(
        df_members,
        df_issues,
        df_sync,
        team_name=selected_team,
        spreadsheet_id=selected_sid,
    )

    with st.container(border=True):
        if selected_team:
            d_hdr, d_btn = st.columns([4.0, 1.2])
            with d_hdr:
                st.subheader(f"Team Details: {selected_team}")
                st.caption(
                    f"Scoped to `{selected_team}`"
                    + (f" (`{selected_sid}`)" if selected_sid else "")
                    + f" • Members: {len(scoped_members)} • Issues: {len(scoped_issues)} • Sync: {len(scoped_sync)}"
                )
            with d_btn:
                if st.button("Clear Selection (All Teams)", width="stretch", key="clear_team_selection_btn"):
                    st.session_state["selected_team_id"] = ""
                    st.session_state["selected_team_name"] = ""
                    st.session_state.pop("tracker_table", None)
                    st.rerun()
        else:
            st.subheader("All Teams Details")
            st.caption(
                "Tip: Click any row in the Team Progress table above to inspect that specific team."
            )

        tab_m, tab_i, tab_s, tab_h = st.tabs([
            f"Member Progress ({len(scoped_members)})",
            f"Issue Details ({len(scoped_issues)})",
            f"Team Member Sync ({len(scoped_sync)})",
            "Run History",
        ])

        with tab_m:
            if scoped_members.empty:
                st.info(
                    f"No member progress rows for '{selected_team}'."
                    if selected_team
                    else "No member progress rows in this snapshot."
                )
            else:
                m1, m2, m3, m4 = st.columns(4)
                team_opts = sorted([t for t in scoped_members["Team"].unique() if t])
                overall_opts = sorted([s for s in scoped_members["Overall Member Status"].unique() if s])
                emp_opts = sorted([s for s in scoped_members["Employment Status"].unique() if s])
                sel_m_teams = (
                    []
                    if selected_team
                    else m1.multiselect("Team", options=team_opts, default=[], key="member_team_filter")
                )
                if selected_team:
                    m1.text_input("Selected Team", value=selected_team, disabled=True, key="member_locked_team")
                sel_m_status = m2.multiselect(
                    "Overall Member Status", options=overall_opts, default=[], key="member_status_filter"
                )
                sel_m_emp = m3.multiselect(
                    "Employment Status", options=emp_opts, default=[], key="member_emp_filter"
                )
                member_search = m4.text_input(
                    "Search Employee ID / Name", value="", key="member_search"
                )
                filtered_members = filter_member_progress(
                    scoped_members,
                    teams=sel_m_teams,
                    overall_statuses=sel_m_status,
                    employment_statuses=sel_m_emp,
                    search_query=member_search,
                )
                st.dataframe(filtered_members, width="stretch", hide_index=True)
                render_csv_download(
                    "Download Filtered Member_Progress CSV",
                    filtered_members,
                    f"member_progress_{run_id}.csv",
                    key="dl_members",
                )

        with tab_i:
            if scoped_issues.empty:
                st.success(
                    f"No open issues for '{selected_team}'."
                    if selected_team
                    else "No open issues recorded in this snapshot."
                )
            else:
                if "Issue Type" in scoped_issues.columns:
                    counts_df = (
                        scoped_issues["Issue Type"]
                        .value_counts()
                        .rename_axis("Issue Type")
                        .reset_index(name="Count")
                    )
                    ch_col, tbl_col = st.columns([1.4, 1.0])
                    with ch_col:
                        st.caption("Issue Type Distribution")
                        st.bar_chart(
                            counts_df.set_index("Issue Type")["Count"],
                            x_label="Count",
                            y_label="Issue Type",
                            horizontal=True,
                        )
                    with tbl_col:
                        st.caption("Issue Type Breakdown")
                        st.dataframe(counts_df, width="stretch", hide_index=True)

                i1, i2, i3 = st.columns(3)
                iss_team_opts = sorted([t for t in scoped_issues["Team"].unique() if t])
                iss_type_opts = sorted([t for t in scoped_issues["Issue Type"].unique() if t])
                sel_i_teams = (
                    []
                    if selected_team
                    else i1.multiselect("Team", options=iss_team_opts, default=[], key="issue_team_filter")
                )
                if selected_team:
                    i1.text_input("Selected Team", value=selected_team, disabled=True, key="issue_locked_team")
                sel_i_types = i2.multiselect(
                    "Issue Type", options=iss_type_opts, default=[], key="issue_type_filter"
                )
                issue_search = i3.text_input(
                    "Search Employee ID / Description", value="", key="issue_search"
                )
                filtered_issues = filter_issue_details(
                    scoped_issues,
                    teams=sel_i_teams,
                    issue_types=sel_i_types,
                    search_query=issue_search,
                )

                checked_ids: set[str] = set(st.session_state.get("checked_issue_ids") or set())
                has_issue_id_col = "Issue ID" in filtered_issues.columns
                chk_c1, chk_c2, chk_c3 = st.columns([1.4, 2.0, 0.8], vertical_alignment="center")
                hide_checked = chk_c1.toggle(
                    "Hide Checked Issues",
                    value=False,
                    key="issue_hide_checked",
                    help="Temporarily hide issues you already checked off before re-scanning Google Drive.",
                )
                checked_visible_count = (
                    int(filtered_issues["Issue ID"].astype(str).str.strip().isin(checked_ids).sum())
                    if has_issue_id_col and not filtered_issues.empty and checked_ids
                    else 0
                )
                chk_c2.caption(
                    f"Checked off: `{len(checked_ids)}` total (`{checked_visible_count}` in current filter)"
                )
                if chk_c3.button(
                    "Clear Checked",
                    key="issue_clear_checked_btn",
                    disabled=not checked_ids,
                    width="stretch",
                ):
                    st.session_state["checked_issue_ids"] = set()
                    st.rerun()

                team_url_map: dict[str, str] = {}
                if isinstance(snapshot, dict):
                    pt_df = (snapshot.get("reports") or {}).get("project_tracker")
                    if isinstance(pt_df, pd.DataFrame) and not pt_df.empty and "Team Name" in pt_df.columns:
                        for _, prow in pt_df.iterrows():
                            tname = str(prow.get("Team Name", "")).strip()
                            turl = str(prow.get("Spreadsheet URL", "")).strip()
                            tsid = str(prow.get("Spreadsheet ID", "")).strip()
                            if tname and (turl or tsid):
                                team_url_map[tname] = turl or f"https://docs.google.com/spreadsheets/d/{tsid}"

                issues_display = filtered_issues.copy()
                if hide_checked and checked_ids and has_issue_id_col and not issues_display.empty:
                    issues_display = issues_display[
                        ~issues_display["Issue ID"].astype(str).str.strip().isin(checked_ids)
                    ].reset_index(drop=True)
                if "Team" in issues_display.columns and team_url_map:
                    issues_display["Spreadsheet URL"] = (
                        issues_display["Team"].astype(str).str.strip().map(lambda t: team_url_map.get(t, ""))
                    )

                if role == "admin" and has_issue_id_col and not issues_display.empty:
                    issues_display.insert(
                        0,
                        "Checked",
                        issues_display["Issue ID"].astype(str).str.strip().isin(checked_ids),
                    )
                    edited_issues = st.data_editor(
                        issues_display,
                        width="stretch",
                        hide_index=True,
                        disabled=[c for c in issues_display.columns if c != "Checked"],
                        key="issue_details_editor",
                        column_config={
                            "Checked": st.column_config.CheckboxColumn(
                                "Checked",
                                default=False,
                                help="Mark as resolved locally until the next Drive scan.",
                            ),
                            "Spreadsheet URL": st.column_config.LinkColumn(
                                "Open Sheet", display_text="Open Sheet"
                            ),
                        },
                    )
                    if isinstance(edited_issues, pd.DataFrame) and "Checked" in edited_issues.columns:
                        new_checked = set(checked_ids)
                        for _, erow in edited_issues.iterrows():
                            iid = str(erow.get("Issue ID", "")).strip()
                            if not iid:
                                continue
                            if bool(erow.get("Checked")):
                                new_checked.add(iid)
                            else:
                                new_checked.discard(iid)
                        if new_checked != checked_ids:
                            st.session_state["checked_issue_ids"] = new_checked
                            if hide_checked:
                                st.rerun()
                else:
                    st.dataframe(
                        issues_display,
                        width="stretch",
                        hide_index=True,
                        column_config={
                            "Spreadsheet URL": st.column_config.LinkColumn(
                                "Open Sheet", display_text="Open Sheet"
                            )
                        },
                    )
                render_csv_download(
                    "Download Filtered Issue_Details CSV",
                    filtered_issues,
                    f"issue_details_{run_id}.csv",
                    key="dl_issues",
                )

                if role == "admin" and snapshot is not None and not filtered_issues.empty:
                    dup_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "DUPLICATE_ROSTER_ID"
                    ]
                    if not dup_issues.empty:
                        _render_duplicate_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            dup_issues=dup_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    dup_name_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "DUPLICATE_ROSTER_NAME"
                    ]
                    if not dup_name_issues.empty:
                        _render_duplicate_roster_name_panel(
                            role=role,
                            snapshot=snapshot,
                            dup_name_issues=dup_name_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    missing_year_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "MISSING_EVALUATION_YEAR"
                    ]
                    if not missing_year_issues.empty:
                        _render_missing_year_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            missing_year_issues=missing_year_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    sup_conflict_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "SUPERVISOR_CONFLICT"
                    ]
                    if not sup_conflict_issues.empty:
                        _render_supervisor_conflict_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            sup_conflict_issues=sup_conflict_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    not_working_issues = filtered_issues[
                        filtered_issues["Issue Type"]
                        .astype(str)
                        .str.strip()
                        .isin({"NOT_WORKING_EVALUATOR", "NOT_WORKING_EMPLOYEE"})
                    ]
                    if not not_working_issues.empty:
                        _render_not_working_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            not_working_issues=not_working_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    missing_status_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip()
                        == "MISSING_RELATIONSHIP_STATUS"
                    ]
                    if not missing_status_issues.empty:
                        _render_missing_status_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            missing_status_issues=missing_status_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    unknown_rel_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip()
                        == "UNKNOWN_RELATIONSHIP_TYPE"
                    ]
                    if not unknown_rel_issues.empty:
                        _render_unknown_rel_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            unknown_rel_issues=unknown_rel_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                            mode="unknown",
                        )
                    normalized_rel_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip()
                        == "NORMALIZED_RELATIONSHIP_TYPE"
                    ]
                    if not normalized_rel_issues.empty:
                        _render_unknown_rel_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            unknown_rel_issues=normalized_rel_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                            mode="normalized",
                        )
                    invalid_eval_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "INVALID_EVALUATOR"
                    ]
                    if not invalid_eval_issues.empty:
                        _render_invalid_evaluator_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            invalid_eval_issues=invalid_eval_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                            mode="invalid_evaluator",
                        )
                    self_eval_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "SELF_EVALUATION"
                    ]
                    if not self_eval_issues.empty:
                        _render_invalid_evaluator_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            invalid_eval_issues=self_eval_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                            mode="self_evaluation",
                        )
                    invalid_sup_count_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip()
                        == "INVALID_SUPERVISOR_COUNT"
                    ]
                    if not invalid_sup_count_issues.empty:
                        _render_extra_supervisor_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            invalid_sup_count_issues=invalid_sup_count_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    dup_rel_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip()
                        == "DUPLICATE_RELATIONSHIP"
                    ]
                    if not dup_rel_issues.empty:
                        _render_duplicate_relationship_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            dup_rel_issues=dup_rel_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    missing_sup_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "MISSING_SUPERVISOR"
                    ]
                    if not missing_sup_issues.empty:
                        _render_missing_supervisor_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            missing_sup_issues=missing_sup_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    no_rel_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "NO_RELATIONSHIPS"
                    ]
                    if not no_rel_issues.empty:
                        _render_no_relationships_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            no_rel_issues=no_rel_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                            mode="no_relationships",
                        )
                    insufficient_peers_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip() == "INSUFFICIENT_PEERS"
                    ]
                    if not insufficient_peers_issues.empty:
                        _render_no_relationships_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            no_rel_issues=insufficient_peers_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                            mode="insufficient_peers",
                        )
                    sheet_hdr_issues = filtered_issues[
                        filtered_issues["Issue Type"]
                        .astype(str)
                        .str.strip()
                        .isin({"INACCESSIBLE_SPREADSHEET", "INVALID_HEADER", "NO_RELATIONSHIPS"})
                    ]
                    if not sheet_hdr_issues.empty:
                        _render_team_header_or_delete_panel(
                            role=role,
                            snapshot=snapshot,
                            sheet_hdr_issues=sheet_hdr_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    name_issue_types = {
                        "BROKEN_ROSTER_NAME",
                        "BLANK_ROSTER_NAME",
                        "BROKEN_EMPLOYEE_NAME",
                        "BLANK_EMPLOYEE_NAME",
                        "EMPLOYEE_NAME_MISMATCH",
                        "BROKEN_EVALUATOR_NAME",
                        "BLANK_EVALUATOR_NAME",
                        "EVALUATOR_NAME_MISMATCH",
                    }
                    name_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip().isin(name_issue_types)
                    ]
                    if not name_issues.empty:
                        _render_name_issues_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            name_issues=name_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    dup_pair_issues = filtered_issues[
                        filtered_issues["Issue Type"].astype(str).str.strip()
                        == "DUPLICATE_EVALUATOR_PAIR"
                    ]
                    if not dup_pair_issues.empty:
                        _render_duplicate_evaluator_pair_resolution_panel(
                            role=role,
                            snapshot=snapshot,
                            dup_pair_issues=dup_pair_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )
                    unreg_issues = filtered_issues[
                        filtered_issues["Issue Type"]
                        .astype(str)
                        .str.strip()
                        .isin({"UNREGISTERED_TEAM_SPREADSHEET", "UNVERIFIED_EVALUATION_ROUND"})
                    ]
                    if not unreg_issues.empty:
                        _render_register_team_spreadsheet_panel(
                            role=role,
                            snapshot=snapshot,
                            unreg_issues=unreg_issues,
                            selected_sid=selected_sid,
                            cache_clear_cb=on_cache_clear or (lambda: None),
                        )

        with tab_s:
            if scoped_sync.empty:
                st.info(
                    f"No pending team_member sync items for '{selected_team}'."
                    if selected_team
                    else "No pending team_member sync items in this snapshot."
                )
            else:
                st.dataframe(scoped_sync, width="stretch", hide_index=True)
                render_csv_download(
                    "Download Team_Member_Sync CSV",
                    scoped_sync,
                    f"team_member_sync_{run_id}.csv",
                    key="dl_sync",
                )

        with tab_h:
            st.dataframe(df_history, width="stretch", hide_index=True)
            render_csv_download(
                "Download Monitoring_Run_History CSV",
                df_history,
                f"monitoring_run_history_{run_id}.csv",
                key="dl_history",
            )


_COLLECTION_STATUS_RANK = {
    "COMPLETED": 3,
    "IN_PROGRESS": 2,
    "NOT_STARTED": 1,
}


def _compute_overview_member_counts(
    df_members: pd.DataFrame | None,
    summary: dict | None = None,
) -> dict[str, int]:
    """Compute unique WORKING member counts across teams (matching unique baseline users)."""
    if df_members is None or df_members.empty or "Employee ID" not in df_members.columns:
        s = summary or {}
        return {
            "working_members": int(s.get("Total Expected Working Members", 0) or 0),
            "completed_members": int(s.get("Completed Members", 0) or 0),
            "in_progress_members": int(s.get("In Progress Members", 0) or 0),
            "not_started_members": int(s.get("Not Started Members", 0) or 0),
        }

    df_m = df_members.copy()
    if "Employment Status" in df_m.columns:
        df_m = df_m[df_m["Employment Status"].astype(str).str.strip().str.upper() == "WORKING"]
    df_m["_emp_key"] = df_m["Employee ID"].astype(str).str.strip().str.upper()
    df_m = df_m[df_m["_emp_key"] != ""]
    if df_m.empty:
        return {
            "working_members": 0,
            "completed_members": 0,
            "in_progress_members": 0,
            "not_started_members": 0,
        }

    if "Collection Status" in df_m.columns:
        df_m["_st_norm"] = df_m["Collection Status"].astype(str).str.strip().str.upper()
    else:
        df_m["_st_norm"] = "NOT_STARTED"
    df_m["_st_rank"] = df_m["_st_norm"].map(_COLLECTION_STATUS_RANK).fillna(0).astype(int)
    df_unique = (
        df_m.sort_values("_st_rank", ascending=False)
        .drop_duplicates(subset=["_emp_key"], keep="first")
    )
    return {
        "working_members": int(len(df_unique)),
        "completed_members": int((df_unique["_st_norm"] == "COMPLETED").sum()),
        "in_progress_members": int((df_unique["_st_norm"] == "IN_PROGRESS").sum()),
        "not_started_members": int((df_unique["_st_norm"] == "NOT_STARTED").sum()),
    }


def _compute_overview_relationship_counts(
    df_members: pd.DataFrame | None,
    df_collected: pd.DataFrame | None = None,
) -> dict[str, int]:
    """Compute unique relationship row totals split by Peer, Subordinate, and Supervisor."""
    if df_collected is not None and not df_collected.empty and "relationship_type" in df_collected.columns:
        df_rel = df_collected.copy()
        key_cols = [c for c in ("employee_user_id", "evaluator_user_id", "relationship_type", "year") if c in df_rel.columns]
        if {"employee_user_id", "evaluator_user_id"}.issubset(df_rel.columns):
            for c in key_cols:
                df_rel[c] = df_rel[c].astype(str).str.strip().str.upper()
            df_rel = df_rel.drop_duplicates(subset=key_cols, keep="first")
        rel_series = df_rel["relationship_type"].astype(str).str.strip().str.lower()
        peer = int((rel_series == "peer").sum())
        sub = int((rel_series == "subordinate").sum())
        sup = int((rel_series == "supervisor").sum())
        return {"total": len(df_rel), "peer": peer, "subordinate": sub, "supervisor": sup}

    if df_members is None or df_members.empty:
        return {"total": 0, "peer": 0, "subordinate": 0, "supervisor": 0}

    df_m = df_members.copy()
    for col in ("Peer Count", "Subordinate Count", "Supervisor Count"):
        if col in df_m.columns:
            df_m[col] = pd.to_numeric(df_m[col], errors="coerce").fillna(0).astype(int)
        else:
            df_m[col] = 0
    if "Employee ID" in df_m.columns:
        df_m["_emp_key"] = df_m["Employee ID"].astype(str).str.strip().str.upper()
        df_non_empty = df_m[df_m["_emp_key"] != ""]
        if not df_non_empty.empty:
            df_m = df_non_empty.groupby("_emp_key", as_index=False)[
                ["Peer Count", "Subordinate Count", "Supervisor Count"]
            ].max()
    peer = int(df_m["Peer Count"].sum())
    sub = int(df_m["Subordinate Count"].sum())
    sup = int(df_m["Supervisor Count"].sum())
    return {"total": peer + sub + sup, "peer": peer, "subordinate": sub, "supervisor": sup}


def render_monitor_tab(
    snapshot: dict | None,
    role: str = "viewer",
    report_id: str = "",
    on_cache_clear: Callable[[], None] | None = None,
) -> None:
    """Render Tab 3 (Refresh & Validate Team Progress) with inline Admin toolbar."""
    cache_clear_cb = on_cache_clear or (lambda: None)

    if snapshot is not None:
        summary = snapshot["summary"]
        source_label = (
            "Google Sheets" if snapshot.get("source") == "google_sheets" else "Local Snapshot"
        )
        subtitle = (
            f"Run ID: `{snapshot['run_id']}` | Timestamp: `{snapshot['execution_timestamp']}` | "
            f"Year: `{snapshot['evaluation_year']}` | Round: `{snapshot['evaluation_round']}` | "
            f"Source: `{source_label}`"
        )
    else:
        summary = {}
        subtitle = "No monitoring snapshot loaded yet."

    if role == "admin":
        live_job = st.session_state.get("live_scan_job")
        is_scan_running = isinstance(live_job, dict) and not live_job.get("done", False)
        cancelling = bool(live_job["cancel_event"].is_set()) if is_scan_running else False
        apply_and_scan_clicked = False

        col_hdr, col_cfg, col_scan, col_pub = st.columns(
            [2.8, 0.9, 1.3, 1.2], vertical_alignment="center"
        )
        with col_hdr:
            render_section_header("Team Progress Overview", subtitle=subtitle)
        with col_cfg:
            with st.popover("Scan Settings", width="stretch"):
                snapshot_teams: list[str] = []
                completed_count = 0
                if isinstance(snapshot, dict):
                    pt = (snapshot.get("reports") or {}).get("project_tracker")
                    if isinstance(pt, pd.DataFrame) and not pt.empty and "Team Name" in pt.columns:
                        snapshot_teams = sorted(
                            {str(t).strip() for t in pt["Team Name"].tolist() if str(t).strip()}
                        )
                        if "Team Progress Status" in pt.columns:
                            completed_count = int(
                                (pt["Team Progress Status"].astype(str).str.strip().str.upper() == "COMPLETED").sum()
                            )

                st.markdown("**Scan Scope**")
                scope_options = [
                    "Incomplete teams only (skip COMPLETED)",
                    "All teams",
                    "Selected teams",
                ]
                scan_scope = st.selectbox(
                    "Teams to Scan",
                    options=scope_options,
                    index=0 if snapshot is not None else 1,
                    key="admin_scan_scope_mode",
                    help="Skip teams already marked COMPLETED in the current snapshot and merge updated results cleanly.",
                )
                # Resolve live table selection immediately on the same rerun (tracker_table renders lower down)
                table_selected_team = ""
                tracker_widget_state = st.session_state.get("tracker_table")
                tracker_row_keys = st.session_state.get("_tracker_row_keys") or []
                if isinstance(tracker_widget_state, dict):
                    sel_rows = (tracker_widget_state.get("selection") or {}).get("rows") or []
                    if sel_rows and isinstance(sel_rows[0], int) and 0 <= sel_rows[0] < len(tracker_row_keys):
                        table_selected_team = str(tracker_row_keys[sel_rows[0]][1] or "").strip()
                if not table_selected_team:
                    table_selected_team = str(st.session_state.get("selected_team_name") or "").strip()

                last_synced_team = str(st.session_state.get("_last_synced_table_team_to_scan") or "").strip()
                if table_selected_team and table_selected_team in snapshot_teams:
                    if table_selected_team != last_synced_team:
                        current_sel = list(st.session_state.get("admin_scan_selected_teams") or [])
                        if not current_sel or current_sel == [last_synced_team]:
                            st.session_state["admin_scan_selected_teams"] = [table_selected_team]
                        elif table_selected_team not in current_sel:
                            st.session_state["admin_scan_selected_teams"] = current_sel + [table_selected_team]
                        st.session_state["_last_synced_table_team_to_scan"] = table_selected_team

                skip_completed_flag = scan_scope == "Incomplete teams only (skip COMPLETED)"
                selected_scan_teams: list[str] | None = None
                if scan_scope == "Selected teams":
                    if "admin_scan_selected_teams" not in st.session_state and table_selected_team and table_selected_team in snapshot_teams:
                        st.session_state["admin_scan_selected_teams"] = [table_selected_team]
                    selected_scan_teams = st.multiselect(
                        "Select Teams",
                        options=snapshot_teams,
                        key="admin_scan_selected_teams",
                    )
                    if table_selected_team:
                        st.caption(f"Synced from Team Progress selection: `{table_selected_team}`")
                elif skip_completed_flag and snapshot_teams:
                    st.caption(
                        f"Will skip `{completed_count}` COMPLETED team(s) and scan `{max(len(snapshot_teams) - completed_count, 0)}` remaining team(s)."
                    )

                st.divider()
                st.markdown("**Evaluation Cycle**")
                cyc_c1, cyc_c2 = st.columns(2)
                scan_year = str(
                    cyc_c1.text_input(
                        "Year",
                        value=str(DEFAULT_EVALUATION_YEAR),
                        key="admin_scan_year_input",
                        help="Only rows matching this evaluation year are counted.",
                    )
                    or DEFAULT_EVALUATION_YEAR
                ).strip()
                scan_round = int(
                    cyc_c2.selectbox(
                        "Round",
                        options=[1, 2],
                        index=0 if int(DEFAULT_EVALUATION_ROUND) == 1 else 1,
                        key="admin_scan_round_input",
                        help="Evaluation round (1 or 2) verified against spreadsheet_cycles.json.",
                    )
                )

                st.divider()
                st.markdown("**Completion Rules (by Subordinates)**")
                auto_derive_subs = st.toggle(
                    "Auto-fetch Subordinates from Org Chart",
                    value=True,
                    key="admin_auto_derive_subs_toggle",
                    help="Subordinates are automatically derived from team_member.user_supervisor_id without requiring manual Subordinate rows.",
                )
                p_c1, p_c2 = st.columns(2)
                min_peer = int(
                    p_c1.number_input(
                        "0 Subordinates: Min Peers",
                        min_value=0,
                        max_value=15,
                        value=int(MIN_PEER_COUNT),
                        step=1,
                        key="admin_min_peer_input",
                        help="Minimum Peer evaluators for staff with 0 subordinates.",
                    )
                )
                min_peer_one_sub = int(
                    p_c2.number_input(
                        "1 Subordinate: Min Peers",
                        min_value=0,
                        max_value=15,
                        value=int(MIN_PEER_COUNT_ONE_SUBORDINATE),
                        step=1,
                        key="admin_min_peer_one_sub_input",
                        help="Minimum Peer evaluators for members with 1 subordinate.",
                    )
                )
                m_c1, m_c2 = st.columns(2)
                min_peer_multi_sub = int(
                    m_c1.number_input(
                        "2+ Subordinates: Min Peers",
                        min_value=0,
                        max_value=15,
                        value=int(MIN_PEER_COUNT_MULTI_SUBORDINATE),
                        step=1,
                        key="admin_min_peer_multi_sub_input",
                        help="Minimum Peer evaluators for managers with 2+ subordinates.",
                    )
                )
                min_sub_manager = int(
                    m_c2.number_input(
                        "2+ Subordinates: Min Subordinate Rows",
                        min_value=0,
                        max_value=15,
                        value=int(MIN_SUBORDINATE_COUNT_IF_MANAGER),
                        step=1,
                        disabled=auto_derive_subs,
                        key="admin_min_sub_manager_input",
                        help="Only enforced when Auto-fetch Subordinates is turned off.",
                    )
                )

                s_c1, s_c2 = st.columns(2)
                exact_sup = int(
                    s_c1.number_input(
                        "Exact Supervisors",
                        min_value=0,
                        max_value=5,
                        value=int(EXACT_SUPERVISOR_COUNT),
                        step=1,
                        key="admin_exact_sup_input",
                        help="Required number of Supervisor evaluators per working member.",
                    )
                )
                scan_delay = float(
                    s_c2.number_input(
                        "API Delay (sec)",
                        min_value=0.0,
                        max_value=10.0,
                        value=1.5,
                        step=0.5,
                        key="admin_scan_delay_input",
                        help="Pause between team sheet reads to avoid Google Sheets 429 rate limits.",
                    )
                )

                st.divider()
                no_sup_options = sorted(set(snapshot_teams) | set(NO_SUPERVISOR_TEAMS))
                no_supervisor_teams = st.multiselect(
                    "Teams Exempt from Supervisor Requirement",
                    options=no_sup_options,
                    default=[t for t in NO_SUPERVISOR_TEAMS if t in no_sup_options],
                    key="admin_no_supervisor_teams",
                    help="Top-level teams (e.g., CEO) that have no Supervisor and should not fail MISSING_SUPERVISOR.",
                )

                sub_rule_caption = "Auto-fetched" if auto_derive_subs else f"Mgr Sub `≥{min_sub_manager}`"
                st.caption(
                    f"Active Rule: `{scan_year} R{scan_round}` • "
                    f"Peers `{min_peer} / {min_peer_one_sub} / {min_peer_multi_sub}` • "
                    f"Supervisor `{exact_sup}` • `{sub_rule_caption}`"
                )
                default_scan_scope = scope_options[0] if snapshot is not None else scope_options[1]
                default_scan_round = 1 if int(DEFAULT_EVALUATION_ROUND) == 1 else 2
                default_no_sup_teams = [t for t in NO_SUPERVISOR_TEAMS if t in no_sup_options]

                def _reset_scan_settings() -> None:
                    st.session_state["admin_scan_scope_mode"] = default_scan_scope
                    st.session_state["admin_scan_selected_teams"] = []
                    st.session_state["admin_scan_year_input"] = str(DEFAULT_EVALUATION_YEAR)
                    st.session_state["admin_scan_round_input"] = default_scan_round
                    st.session_state["admin_auto_derive_subs_toggle"] = True
                    st.session_state["admin_min_peer_input"] = int(MIN_PEER_COUNT)
                    st.session_state["admin_min_peer_one_sub_input"] = int(
                        MIN_PEER_COUNT_ONE_SUBORDINATE
                    )
                    st.session_state["admin_min_peer_multi_sub_input"] = int(
                        MIN_PEER_COUNT_MULTI_SUBORDINATE
                    )
                    st.session_state["admin_min_sub_manager_input"] = int(
                        MIN_SUBORDINATE_COUNT_IF_MANAGER
                    )
                    st.session_state["admin_exact_sup_input"] = int(EXACT_SUPERVISOR_COUNT)
                    st.session_state["admin_scan_delay_input"] = 1.5
                    st.session_state["admin_no_supervisor_teams"] = list(default_no_sup_teams)

                act_c1, act_c2 = st.columns(2)
                apply_and_scan_clicked = act_c1.button(
                    "Apply & Run Scan",
                    type="primary",
                    key="admin_apply_and_scan_btn",
                    disabled=is_scan_running or (scan_scope == "Selected teams" and not selected_scan_teams),
                    width="stretch",
                )
                act_c2.button(
                    "Reset Defaults",
                    type="secondary",
                    key="admin_reset_scan_settings_btn",
                    width="stretch",
                    on_click=_reset_scan_settings,
                )
                st.caption("Settings are saved in your session automatically.")

        with col_scan:
            if is_scan_running:
                stop_clicked = st.button(
                    "Stopping..." if cancelling else "Stop Live Scan",
                    type="secondary",
                    disabled=cancelling,
                    width="stretch",
                    key="live_scan_btn",
                )
                scan_clicked = False
            else:
                scan_clicked = st.button(
                    "Run Live Google Drive Scan",
                    type="primary",
                    width="stretch",
                    key="live_scan_btn",
                )
                stop_clicked = False
        with col_pub:
            publish_clicked = st.button(
                "Publish to Google Sheets",
                disabled=(snapshot is None or not report_id or is_scan_running),
                width="stretch",
                key="publish_sheets_btn",
            )

        if stop_clicked and is_scan_running:
            live_job["cancel_event"].set()
            st.rerun()
        if scan_clicked or apply_and_scan_clicked:
            _run_inline_live_scan(
                role,
                int(min_peer),
                cache_clear_cb,
                evaluation_year=scan_year,
                evaluation_round=scan_round,
                min_peer_one_sub=min_peer_one_sub,
                min_peer_multi_sub=min_peer_multi_sub,
                exact_supervisor=exact_sup,
                min_sub_if_manager=min_sub_manager,
                auto_derive_subordinates=auto_derive_subs,
                no_supervisor_teams=no_supervisor_teams,
                delay_seconds=scan_delay,
                skip_completed=skip_completed_flag,
                target_teams=selected_scan_teams,
                existing_snapshot=snapshot,
            )
        if publish_clicked and snapshot is not None:
            _open_publish_dialog(role, snapshot, report_id, cache_clear_cb)
        if is_scan_running:
            _render_live_scan_progress_fragment(cache_clear_cb)
    else:
        render_section_header("Team Progress Overview", subtitle=subtitle)

    if st.session_state.get("last_scan_feedback"):
        st.success(st.session_state["last_scan_feedback"])
    if st.session_state.get("last_scan_logs"):
        with st.expander(f"Last Live Scan Log ({len(st.session_state['last_scan_logs'])} entries)", expanded=False):
            st.code("\n".join(st.session_state["last_scan_logs"]), language="text")
    if st.session_state.get("last_scan_error"):
        st.error(st.session_state["last_scan_error"])
    if st.session_state.get("last_publish_error"):
        st.error(st.session_state["last_publish_error"])
    if st.session_state.get("last_dup_resolution_feedback"):
        st.success(st.session_state["last_dup_resolution_feedback"])
    if st.session_state.get("last_dup_resolution_warning"):
        st.warning(st.session_state["last_dup_resolution_warning"])
    if st.session_state.get("last_dup_resolution_error"):
        st.error(st.session_state["last_dup_resolution_error"])
    if st.session_state.get("last_year_resolution_feedback"):
        st.success(st.session_state["last_year_resolution_feedback"])
    if st.session_state.get("last_year_resolution_warning"):
        st.warning(st.session_state["last_year_resolution_warning"])
    if st.session_state.get("last_year_resolution_error"):
        st.error(st.session_state["last_year_resolution_error"])
    if st.session_state.get("last_sup_conflict_feedback"):
        st.success(st.session_state["last_sup_conflict_feedback"])
    if st.session_state.get("last_sup_conflict_warning"):
        st.warning(st.session_state["last_sup_conflict_warning"])
    if st.session_state.get("last_sup_conflict_error"):
        st.error(st.session_state["last_sup_conflict_error"])
    if st.session_state.get("last_not_working_feedback"):
        st.success(st.session_state["last_not_working_feedback"])
    if st.session_state.get("last_not_working_warning"):
        st.warning(st.session_state["last_not_working_warning"])
    if st.session_state.get("last_not_working_error"):
        st.error(st.session_state["last_not_working_error"])
    if st.session_state.get("last_status_resolution_feedback"):
        st.success(st.session_state["last_status_resolution_feedback"])
    if st.session_state.get("last_status_resolution_warning"):
        st.warning(st.session_state["last_status_resolution_warning"])
    if st.session_state.get("last_status_resolution_error"):
        st.error(st.session_state["last_status_resolution_error"])
    if st.session_state.get("last_unknown_rel_feedback"):
        st.success(st.session_state["last_unknown_rel_feedback"])
    if st.session_state.get("last_unknown_rel_warning"):
        st.warning(st.session_state["last_unknown_rel_warning"])
    if st.session_state.get("last_unknown_rel_error"):
        st.error(st.session_state["last_unknown_rel_error"])
    if st.session_state.get("last_invalid_eval_feedback"):
        st.success(st.session_state["last_invalid_eval_feedback"])
    if st.session_state.get("last_invalid_eval_warning"):
        st.warning(st.session_state["last_invalid_eval_warning"])
    if st.session_state.get("last_invalid_eval_error"):
        st.error(st.session_state["last_invalid_eval_error"])
    if st.session_state.get("last_extra_sup_feedback"):
        st.success(st.session_state["last_extra_sup_feedback"])
    if st.session_state.get("last_extra_sup_warning"):
        st.warning(st.session_state["last_extra_sup_warning"])
    if st.session_state.get("last_extra_sup_error"):
        st.error(st.session_state["last_extra_sup_error"])
    if st.session_state.get("last_dup_rel_feedback"):
        st.success(st.session_state["last_dup_rel_feedback"])
    if st.session_state.get("last_dup_rel_warning"):
        st.warning(st.session_state["last_dup_rel_warning"])
    if st.session_state.get("last_dup_rel_error"):
        st.error(st.session_state["last_dup_rel_error"])
    if st.session_state.get("last_missing_sup_feedback"):
        st.success(st.session_state["last_missing_sup_feedback"])
    if st.session_state.get("last_missing_sup_warning"):
        st.warning(st.session_state["last_missing_sup_warning"])
    if st.session_state.get("last_missing_sup_error"):
        st.error(st.session_state["last_missing_sup_error"])
    if st.session_state.get("last_team_hdr_del_feedback"):
        st.success(st.session_state["last_team_hdr_del_feedback"])
    if st.session_state.get("last_team_hdr_del_warning"):
        st.warning(st.session_state["last_team_hdr_del_warning"])
    if st.session_state.get("last_team_hdr_del_error"):
        st.error(st.session_state["last_team_hdr_del_error"])
    if st.session_state.get("last_no_rel_feedback"):
        st.success(st.session_state["last_no_rel_feedback"])
    if st.session_state.get("last_no_rel_warning"):
        st.warning(st.session_state["last_no_rel_warning"])
    if st.session_state.get("last_no_rel_error"):
        st.error(st.session_state["last_no_rel_error"])
    if st.session_state.get("last_insuff_peers_feedback"):
        st.success(st.session_state["last_insuff_peers_feedback"])
    if st.session_state.get("last_insuff_peers_warning"):
        st.warning(st.session_state["last_insuff_peers_warning"])
    if st.session_state.get("last_insuff_peers_error"):
        st.error(st.session_state["last_insuff_peers_error"])

    pub_report = st.session_state.get("last_publish_report")
    if pub_report:
        with st.container(border=True):
            st.markdown(
                f"**Last Google Sheets Publish (`{pub_report['run_id']}`)** — "
                f"Replaced: `{len(pub_report['replaced'])}` • "
                f"Appended: `{len(pub_report['appended'])}` • "
                f"Skipped Duplicate: `{len(pub_report['skipped_duplicate'])}` • "
                f"Failed: `{len(pub_report['failed'])}`"
            )
            st.dataframe(pd.DataFrame(pub_report["rows"]), width="stretch", hide_index=True)

    if snapshot is None:
        st.info(
            "No monitoring snapshot found yet. Run Notebook 03 or sign in as Admin "
            "and click 'Run Live Google Drive Scan' above."
        )
        return

    reports = snapshot["reports"]
    df_tracker_raw = reports["project_tracker"]
    df_tracker_display = snapshot["project_tracker_display"]
    df_members = reports["member_progress"]
    df_issues = reports["issue_details"]
    df_sync = reports["team_member_sync"]
    df_history = snapshot["run_history_all"]

    total_teams = int(summary.get("Total Discovered Teams", 0) or 0)
    teams_completed = int(summary.get("Teams Completed", 0) or 0)
    member_counts = _compute_overview_member_counts(df_members, summary)
    working_members = member_counts["working_members"]
    completed_members = member_counts["completed_members"]
    in_progress_members = member_counts["in_progress_members"]
    not_started_members = member_counts["not_started_members"]
    total_issues = int(summary.get("Total Issues", 0) or 0)
    completed_pct = (completed_members / working_members * 100.0) if working_members else 0.0
    rel_counts = _compute_overview_relationship_counts(
        df_members,
        st.session_state.get("tab2_df_collected"),
    )

    render_kpi_strip([
        {"label": "Teams Completed", "value": f"{teams_completed} / {total_teams}"},
        {"label": "Working Members", "value": f"{working_members:,}"},
        {
            "label": "Completed Members",
            "value": f"{completed_members:,}",
            "delta": f"{completed_pct:.1f}%",
        },
        {"label": "In Progress", "value": f"{in_progress_members:,}"},
        {"label": "Not Started", "value": f"{not_started_members:,}"},
        {"label": "Open Issues", "value": f"{total_issues:,}"},
    ])

    rel_total = rel_counts["total"]
    peer_pct = (rel_counts["peer"] / rel_total * 100.0) if rel_total else 0.0
    sub_pct = (rel_counts["subordinate"] / rel_total * 100.0) if rel_total else 0.0
    sup_pct = (rel_counts["supervisor"] / rel_total * 100.0) if rel_total else 0.0
    with st.container(border=True):
        r_cols = st.columns([1.35, 1, 1, 1])
        r_cols[0].metric("Relationship Unique Rows", f"{rel_total:,}")
        r_cols[1].metric("Peer", f"{rel_counts['peer']:,}", delta=f"{peer_pct:.1f}%", delta_color="off")
        r_cols[2].metric("Subordinate", f"{rel_counts['subordinate']:,}", delta=f"{sub_pct:.1f}%", delta_color="off")
        r_cols[3].metric("Supervisor", f"{rel_counts['supervisor']:,}", delta=f"{sup_pct:.1f}%", delta_color="off")

    with st.container(border=True):
        st.subheader("Team Progress")
        preset_choice = st.pills(
            "Quick Filter",
            options=TRACKER_PRESET_OPTIONS,
            default="All",
            selection_mode="single",
            key="tracker_preset_pill",
        )
        f1, f2, f3 = st.columns([1.2, 1.5, 0.7], vertical_alignment="bottom")
        status_opts = (
            sorted([s for s in df_tracker_display["Team Progress Status"].unique() if s])
            if not df_tracker_display.empty
            else []
        )
        sel_team_statuses = f1.multiselect(
            "Team Progress Status", options=status_opts, default=[], key="tracker_status_filter"
        )
        team_search = f2.text_input(
            "Search Team Name / Issue Summary", value="", key="tracker_search"
        )
        show_all_cols = f3.toggle(
            "All Columns", value=False, key="tracker_show_all_cols"
        )
        preset_filtered = apply_tracker_preset_filter(df_tracker_display, preset_choice)
        filtered_tracker = filter_project_tracker(
            preset_filtered, statuses=sel_team_statuses, search_query=team_search
        )
        sorted_tracker = sort_project_tracker_exception_first(filtered_tracker)
        display_tracker = select_tracker_display_columns(
            sorted_tracker, show_all_columns=show_all_cols
        )
        st.caption(
            f"Showing {len(display_tracker)} of {len(df_tracker_display)} team(s) • "
            f"{'All columns' if show_all_cols else f'{len(display_tracker.columns)} curated columns'} • "
            "Select a row to drill into team details below"
        )
        selection_event = st.dataframe(
            display_tracker,
            width="stretch",
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key="tracker_table",
            column_config={
                "Progress (%)": st.column_config.ProgressColumn(
                    "Progress (%)", min_value=0, max_value=100, format="%.1f%%"
                ),
                "Spreadsheet URL": st.column_config.LinkColumn(
                    "Spreadsheet URL", display_text="Open Sheet"
                ),
            },
        )
        render_csv_download(
            "Download Project_Tracker CSV",
            df_tracker_raw,
            f"project_tracker_{snapshot['run_id']}.csv",
            key="dl_tracker",
        )

    current_row_keys = [
        (str(r.get("Spreadsheet ID", "")).strip(), str(r.get("Team Name", "")).strip())
        for r in sorted_tracker.to_dict("records")
    ]
    prev_row_keys = st.session_state.get("_tracker_row_keys")
    prev_sid = st.session_state.get("selected_team_id", "")
    prev_name = st.session_state.get("selected_team_name", "")
    selected_indices = selection_event.selection.get("rows", []) if selection_event else []

    if prev_row_keys is not None and current_row_keys != prev_row_keys:
        # Table order/filter changed: keep previous team by stable ID if still visible, never by stale index
        if (prev_sid or prev_name) and is_team_visible_in_tracker(sorted_tracker, prev_sid, prev_name):
            sel_sid, sel_name = prev_sid, prev_name
        else:
            sel_sid, sel_name = "", ""
    else:
        sel_sid, sel_name = resolve_selected_team_state(sorted_tracker, selected_indices)

    st.session_state["_tracker_row_keys"] = current_row_keys
    st.session_state["selected_team_id"] = sel_sid
    st.session_state["selected_team_name"] = sel_name

    _render_detail_panel_fragment(
        run_id=snapshot["run_id"],
        df_members=df_members,
        df_issues=df_issues,
        df_sync=df_sync,
        df_history=df_history,
        selected_sid=sel_sid,
        selected_team=sel_name,
        role=role,
        snapshot=snapshot,
        on_cache_clear=cache_clear_cb,
    )


def _render_quick_action_error(
    error_msg: str,
    snapshot: dict | None = None,
    team_name: str = "",
    spreadsheet_id: str = "",
) -> None:
    """Display a Quick Action error alongside a direct 'Open Google Sheet' link button."""
    st.error(error_msg)
    sid = str(spreadsheet_id or "").strip()
    if not sid and snapshot is not None and str(team_name or "").strip():
        try:
            sid = _resolve_team_spreadsheet_id(snapshot, team_name, "")
        except Exception:
            sid = ""
    if sid:
        label = f"Open '{team_name}' Google Sheet" if str(team_name or "").strip() else "Open Google Sheet"
        st.link_button(
            label,
            f"https://docs.google.com/spreadsheets/d/{sid}/edit",
            type="secondary",
        )


def _build_employee_name_map(snapshot: dict | None, team_name: str = "") -> dict[str, str]:
    """Return {employee_id: employee_english_name} from snapshot member_progress."""
    if not isinstance(snapshot, dict):
        return {}
    df_mp = (snapshot.get("reports") or {}).get("member_progress")
    if not isinstance(df_mp, pd.DataFrame) or df_mp.empty:
        return {}
    if "Employee ID" not in df_mp.columns or "Employee Name" not in df_mp.columns:
        return {}
    scoped = df_mp
    if team_name and "Team" in df_mp.columns:
        t_clean = str(team_name).strip()
        sub = df_mp[df_mp["Team"].astype(str).str.strip() == t_clean]
        if not sub.empty:
            scoped = sub
    names: dict[str, str] = {}
    for _, row in scoped.iterrows():
        eid = str(row.get("Employee ID", "")).strip()
        ename = str(row.get("Employee Name", "")).strip()
        if eid and ename and eid not in names:
            names[eid] = ename
    return names


def _render_duplicate_resolution_panel(
    role: str,
    snapshot: dict,
    dup_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick resolution panel for DUPLICATE_ROSTER_ID issues."""
    options = [
        (str(r.get("Team", "")).strip(), str(r.get("Employee ID", "")).strip())
        for r in dup_issues.to_dict("records")
        if str(r.get("Team", "")).strip() and str(r.get("Employee ID", "")).strip()
    ]
    if not options:
        return

    with st.expander("Quick Action: Resolve Duplicate Roster ID", expanded=(len(options) == 1)):
        labels = [f"{team} — {emp_id}" for team, emp_id in options]
        selected_label = st.selectbox(
            "Duplicate Roster Issue to Resolve",
            options=labels,
            index=0,
            key="dup_roster_issue_select",
        )
        sel_idx = labels.index(selected_label)
        target_team, target_emp = options[sel_idx]
        target_key = (
            target_team,
            target_emp,
            str(selected_sid or "").strip(),
            str(snapshot.get("run_id", "")),
        )

        prev_state = st.session_state.get("dup_roster_preview_state")
        if prev_state and prev_state.get("target_key") != target_key:
            st.session_state.pop("dup_roster_preview_state", None)
            prev_state = None

        if st.button("Load Duplicate Rows", key="dup_roster_load_btn"):
            try:
                with st.spinner(f"Loading duplicate rows for '{target_emp}' from '{target_team}' Google Sheet..."):
                    loaded = load_duplicate_roster_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=target_emp,
                        spreadsheet_id=selected_sid,
                    )
                st.session_state["dup_roster_preview_state"] = {
                    "target_key": target_key,
                    "spreadsheet_id": loaded["spreadsheet_id"],
                    "preview": loaded["preview"],
                }
                st.session_state.pop("last_dup_resolution_error", None)
                prev_state = st.session_state["dup_roster_preview_state"]
            except Exception as error:
                st.session_state.pop("dup_roster_preview_state", None)
                st.error(f"Preview failed ({type(error).__name__}): {error}")
                return

        if prev_state is None:
            st.caption("Click 'Load Duplicate Rows' to inspect the live `team_member` rows before deleting.")
            return

        preview = prev_state["preview"]
        rows = preview.get("rows", [])
        if len(rows) < 2:
            st.info(
                f"'{target_emp}' currently has {len(rows)} row(s) in `team_member`; no duplicate deletion needed."
            )
            return

        preview_df = pd.DataFrame([
            {
                "Sheet Row": r["sheet_row_number"],
                "user_id": r.get("user_id", ""),
                "user_kh_name": r.get("user_kh_name", ""),
                "user_eng_name": r.get("user_eng_name", ""),
                "user_supervisor_id": r.get("user_supervisor_id", ""),
                "role": r.get("role", ""),
                "status": r.get("status", ""),
            }
            for r in rows
        ])
        st.dataframe(preview_df, width="stretch", hide_index=True)

        row_choices = [int(r["sheet_row_number"]) for r in rows]
        keep_row = st.radio(
            "Select Canonical Row to Keep",
            options=row_choices,
            format_func=lambda rn: (
                f"Row {rn} — "
                + next(
                    (
                        f"{r.get('user_eng_name', '') or r.get('user_kh_name', '')} ({r.get('status', '')})"
                        for r in rows
                        if int(r["sheet_row_number"]) == rn
                    ),
                    "",
                )
            ),
            key="dup_roster_keep_row_radio",
        )
        delete_rows = [rn for rn in row_choices if rn != keep_row]
        confirmed = st.checkbox(
            f"I confirm permanently deleting row(s) {delete_rows} for '{target_emp}' in '{target_team}' (`team_member`).",
            key=f"dup_roster_confirm_delete_{preview['fingerprint'][:8]}",
        )

        if st.button(
            "Delete Duplicate Row(s) & Refresh Team",
            type="primary",
            disabled=not confirmed,
            key="dup_roster_delete_btn",
        ):
            try:
                with st.spinner(f"Deleting duplicate row(s) in '{target_team}' and refreshing team snapshot..."):
                    outcome = execute_duplicate_roster_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=target_emp,
                        keep_row_number=int(keep_row),
                        delete_row_numbers=delete_rows,
                        expected_fingerprint=preview["fingerprint"],
                        spreadsheet_id=prev_state["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["last_dup_resolution_error"] = (
                    f"Duplicate deletion failed ({type(error).__name__}): {error}"
                )
                st.session_state.pop("last_dup_resolution_feedback", None)
                st.session_state.pop("last_dup_resolution_warning", None)
                _render_quick_action_error(
                    st.session_state["last_dup_resolution_error"],
                    snapshot,
                    target_team,
                    prev_state["spreadsheet_id"],
                )
                return

            st.session_state.pop("dup_roster_preview_state", None)
            st.session_state.pop("last_dup_resolution_error", None)
            del_info = outcome["deletion"]
            if outcome["status"] == "resolved":
                st.session_state["last_dup_resolution_feedback"] = (
                    f"Resolved `{del_info['employee_id']}` in `{target_team}`: kept row {del_info['kept_row_number']}, "
                    f"deleted row(s) {del_info['deleted_row_numbers']}, and refreshed team snapshot."
                )
                st.session_state.pop("last_dup_resolution_warning", None)
                cache_clear_cb()
                st.rerun()
            elif outcome["status"] == "deleted_but_persistence_failed":
                st.session_state["last_dup_resolution_warning"] = (
                    f"Deleted row(s) {del_info['deleted_row_numbers']} for `{del_info['employee_id']}` in Google Sheets "
                    f"and re-scanned `{target_team}`, but saving the local snapshot failed: {outcome['refresh_error']}"
                )
                st.session_state.pop("last_dup_resolution_feedback", None)
                st.rerun()
            else:
                st.session_state["last_dup_resolution_warning"] = (
                    f"Deleted row(s) {del_info['deleted_row_numbers']} for `{del_info['employee_id']}` in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}. "
                    "Run a live scan or Refresh Data to update the dashboard."
                )
                st.session_state.pop("last_dup_resolution_feedback", None)
                st.rerun()


def _parse_dup_name_actual_value(actual_val: str, fallback_emp: str) -> tuple[str, list[str]]:
    """Parse 'HEM KANHA (G4B-1069, G4A-179)' into ('HEM KANHA', ['G4B-1069', 'G4A-179'])."""
    raw = str(actual_val or "").strip()
    if "(" in raw and raw.endswith(")"):
        name_part, ids_part = raw.rsplit("(", 1)
        ids = [s.strip() for s in ids_part[:-1].split(",") if s.strip()]
        return name_part.strip(), ids or ([fallback_emp] if fallback_emp else [])
    return raw, ([fallback_emp] if fallback_emp else [])


def _render_duplicate_roster_name_panel(
    role: str,
    snapshot: dict,
    dup_name_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick resolution panel for DUPLICATE_ROSTER_NAME issues."""
    options: list[tuple[str, str, list[str]]] = []
    for r in dup_name_issues.to_dict("records"):
        team = str(r.get("Team", "")).strip()
        emp = str(r.get("Employee ID", "")).strip()
        if not team:
            continue
        disp_name, emp_ids = _parse_dup_name_actual_value(str(r.get("Actual Value", "")), emp)
        if disp_name or emp_ids:
            options.append((team, disp_name, emp_ids))
    if not options:
        return

    with st.expander(f"Quick Action: Resolve Duplicate Roster Name ({len(options)})", expanded=(len(options) == 1)):
        labels = [f"{team} — {name or emp_ids[0]} ({', '.join(emp_ids)})" for team, name, emp_ids in options]
        selected_label = st.selectbox(
            "Duplicate Roster Name Issue to Resolve",
            options=labels,
            index=0,
            key="dup_roster_name_issue_select",
        )
        sel_idx = labels.index(selected_label)
        target_team, target_name, target_ids = options[sel_idx]
        target_key = (
            target_team,
            target_name,
            tuple(target_ids),
            str(selected_sid or "").strip(),
            str(snapshot.get("run_id", "")),
        )

        prev_state = st.session_state.get("dup_roster_name_preview_state")
        if prev_state and prev_state.get("target_key") != target_key:
            st.session_state.pop("dup_roster_name_preview_state", None)
            prev_state = None

        if st.button("Load Matching Name Rows", key="dup_roster_name_load_btn"):
            try:
                with st.spinner(f"Loading matching rows for '{target_name}' in '{target_team}'..."):
                    loaded = load_duplicate_roster_name_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        target_name=target_name,
                        employee_ids=target_ids,
                        spreadsheet_id=selected_sid,
                    )
                st.session_state["dup_roster_name_preview_state"] = {
                    "target_key": target_key,
                    "spreadsheet_id": loaded["spreadsheet_id"],
                    "preview": loaded["preview"],
                }
                prev_state = st.session_state["dup_roster_name_preview_state"]
            except Exception as error:
                st.session_state.pop("dup_roster_name_preview_state", None)
                _render_quick_action_error(
                    f"Preview failed ({type(error).__name__}): {error}",
                    snapshot,
                    target_team,
                    selected_sid,
                )
                return

        if prev_state is None:
            st.caption("Click 'Load Matching Name Rows' to inspect the live `team_member` rows sharing this name.")
            return

        preview = prev_state["preview"]
        rows = preview.get("rows", [])
        if len(rows) < 2:
            st.info(f"'{target_name}' currently has {len(rows)} matching row(s) in `team_member`; no duplicate deletion needed.")
            return

        preview_df = pd.DataFrame([
            {
                "Sheet Row": r["sheet_row_number"],
                "user_id": r.get("user_id", ""),
                "user_kh_name": r.get("user_kh_name", ""),
                "user_eng_name": r.get("user_eng_name", ""),
                "user_supervisor_id": r.get("user_supervisor_id", ""),
                "role": r.get("role", ""),
                "status": r.get("status", ""),
                "Eval Rows": r.get("me_row_count", 0),
            }
            for r in rows
        ])
        st.dataframe(preview_df, width="stretch", hide_index=True)

        row_choices = [int(r["sheet_row_number"]) for r in rows]
        keep_row = st.radio(
            "Select Canonical Row to Keep",
            options=row_choices,
            format_func=lambda rn: (
                f"Row {rn} — "
                + next(
                    (
                        f"{r.get('user_id', '')} | {r.get('user_eng_name', '') or r.get('user_kh_name', '')} "
                        f"({r.get('status', '')}, Eval Rows={r.get('me_row_count', 0)})"
                        for r in rows
                        if int(r["sheet_row_number"]) == rn
                    ),
                    "",
                )
            ),
            key="dup_roster_name_keep_radio",
        )
        delete_rows = [rn for rn in row_choices if rn != keep_row]
        also_delete_me = st.checkbox(
            "Also remove deleted ID(s) from `master_evaluations`",
            value=True,
            key=f"dup_roster_name_also_me_{preview['fingerprint'][:8]}",
        )
        confirmed = st.checkbox(
            f"I confirm deleting `team_member` row(s) {delete_rows} for '{target_name}' in '{target_team}'.",
            key=f"dup_roster_name_confirm_{preview['fingerprint'][:8]}",
        )

        if st.button(
            "Delete Duplicate Name Row(s) & Refresh Team",
            type="primary",
            disabled=not confirmed,
            key="dup_roster_name_delete_btn",
        ):
            try:
                with st.spinner(f"Deleting duplicate-name row(s) in '{target_team}' and refreshing team snapshot..."):
                    outcome = execute_duplicate_roster_name_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        delete_row_numbers=delete_rows,
                        expected_fingerprint=preview["fingerprint"],
                        also_delete_me_rows=bool(also_delete_me),
                        target_name=target_name,
                        employee_ids=target_ids,
                        spreadsheet_id=prev_state["spreadsheet_id"],
                    )
            except Exception as error:
                _render_quick_action_error(
                    f"Duplicate name deletion failed ({type(error).__name__}): {error}",
                    snapshot,
                    target_team,
                    prev_state["spreadsheet_id"],
                )
                return

            st.session_state.pop("dup_roster_name_preview_state", None)
            del_info = outcome["deletion"]
            if outcome["status"] == "resolved":
                st.session_state["last_dup_resolution_feedback"] = (
                    f"Resolved duplicate name `{target_name}` in `{target_team}`: kept row {keep_row}, "
                    f"deleted `team_member` row(s) {del_info['deleted_row_numbers']} "
                    f"(IDs: {del_info['deleted_user_ids']}, `master_evaluations` rows deleted: {len(del_info.get('me_deleted_row_numbers') or [])}), "
                    "and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_dup_resolution_warning"] = (
                    f"Deleted row(s) {del_info['deleted_row_numbers']} for `{target_name}` in Google Sheets, "
                    f"but snapshot refresh had an issue: {outcome['refresh_error']}"
                )
                st.rerun()


def _render_missing_year_resolution_panel(
    role: str,
    snapshot: dict,
    missing_year_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick resolution panel for MISSING_EVALUATION_YEAR issues."""
    teams = sorted({
        str(t).strip()
        for t in missing_year_issues["Team"].tolist()
        if str(t).strip()
    })
    if not teams:
        return

    default_year = str(snapshot.get("evaluation_year") or DEFAULT_EVALUATION_YEAR).strip()

    with st.expander("Quick Action: Fill Missing Evaluation Year", expanded=(len(teams) == 1)):
        c1, c2, c3 = st.columns([1.4, 1.4, 0.8])
        target_team = c1.selectbox(
            "Team",
            options=teams,
            index=0,
            key="missing_year_team_select",
        )
        team_emps = sorted({
            str(r.get("Employee ID", "")).strip()
            for r in missing_year_issues.to_dict("records")
            if str(r.get("Team", "")).strip() == target_team and str(r.get("Employee ID", "")).strip()
        })
        emp_options = ["All Employees (Team Batch)"] + team_emps
        emp_choice = c2.selectbox(
            "Employee ID Filter (Optional)",
            options=emp_options,
            index=0,
            key="missing_year_emp_select",
        )
        filter_emp = None if emp_choice == "All Employees (Team Batch)" else emp_choice
        target_year = c3.text_input(
            "Target Year",
            value=default_year,
            key="missing_year_target_input",
        ).strip()

        target_key = (
            target_team,
            filter_emp or "",
            str(selected_sid or "").strip(),
            str(snapshot.get("run_id", "")),
        )
        prev_state = st.session_state.get("missing_year_preview_state")
        if prev_state and prev_state.get("target_key") != target_key:
            st.session_state.pop("missing_year_preview_state", None)
            prev_state = None

        if st.button("Load Missing Year Rows", key="missing_year_load_btn"):
            try:
                with st.spinner(f"Loading missing-year rows from '{target_team}' Google Sheet..."):
                    loaded = load_missing_year_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=filter_emp,
                        spreadsheet_id=selected_sid,
                    )
                st.session_state["missing_year_preview_state"] = {
                    "target_key": target_key,
                    "spreadsheet_id": loaded["spreadsheet_id"],
                    "preview": loaded["preview"],
                }
                st.session_state.pop("last_year_resolution_error", None)
                prev_state = st.session_state["missing_year_preview_state"]
            except Exception as error:
                st.session_state.pop("missing_year_preview_state", None)
                st.error(f"Preview failed ({type(error).__name__}): {error}")
                return

        if prev_state is None:
            st.caption("Click 'Load Missing Year Rows' to inspect blank-year rows in `master_evaluations`.")
            return

        preview = prev_state["preview"]
        rows = preview.get("rows", [])
        if not rows:
            st.info("No blank-year rows found in `master_evaluations` for this selection.")
            return

        st.caption(f"**{len(rows)} row(s)** will have `year` set to `{target_year or '(empty)'}`.")
        preview_df = pd.DataFrame([
            {
                "Sheet Row": r["sheet_row_number"],
                "employee_user_id": r.get("employee_user_id", ""),
                "employee_name": r.get("employee_name", ""),
                "evaluator_user_id": r.get("evaluator_user_id", ""),
                "relationship_type": r.get("relationship_type", ""),
                "status": r.get("status", ""),
                "year": r.get("year", "") or "(blank)",
            }
            for r in rows
        ])
        st.dataframe(preview_df, width="stretch", hide_index=True)

        row_numbers = [int(r["sheet_row_number"]) for r in rows]
        if st.session_state.pop("missing_year_reset_confirm", False):
            st.session_state["missing_year_confirm_update"] = False
        confirmed = st.checkbox(
            f"I confirm setting year='{target_year}' on {len(row_numbers)} row(s) in '{target_team}' (`master_evaluations`).",
            disabled=not bool(target_year),
            key="missing_year_confirm_update",
        )

        if st.button(
            "Fill Missing Year & Refresh Team",
            type="primary",
            disabled=(not confirmed or not target_year),
            key="missing_year_apply_btn",
        ):
            try:
                with st.spinner(f"Updating {len(row_numbers)} row(s) in '{target_team}' to year '{target_year}' and refreshing team snapshot..."):
                    outcome = execute_missing_year_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        target_year=target_year,
                        row_numbers=row_numbers,
                        expected_fingerprint=preview["fingerprint"],
                        employee_id=filter_emp,
                        spreadsheet_id=prev_state["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["last_year_resolution_error"] = (
                    f"Missing year update failed ({type(error).__name__}): {error}"
                )
                st.session_state.pop("last_year_resolution_feedback", None)
                st.session_state.pop("last_year_resolution_warning", None)
                _render_quick_action_error(
                    st.session_state["last_year_resolution_error"],
                    snapshot,
                    target_team,
                    prev_state["spreadsheet_id"],
                )
                return

            st.session_state.pop("missing_year_preview_state", None)
            st.session_state["missing_year_reset_confirm"] = True
            st.session_state.pop("last_year_resolution_error", None)
            upd_info = outcome["update"]
            if outcome["status"] == "updated":
                st.session_state["last_year_resolution_feedback"] = (
                    f"Updated {upd_info['updated_count']} row(s) in `{target_team}` to year `{upd_info['target_year']}` "
                    "and refreshed team snapshot."
                )
                st.session_state.pop("last_year_resolution_warning", None)
                cache_clear_cb()
                st.rerun()
            elif outcome["status"] == "updated_but_persistence_failed":
                st.session_state["last_year_resolution_warning"] = (
                    f"Updated {upd_info['updated_count']} row(s) in Google Sheets to `{upd_info['target_year']}` "
                    f"and re-scanned `{target_team}`, but saving the local snapshot failed: {outcome['refresh_error']}"
                )
                st.session_state.pop("last_year_resolution_feedback", None)
                st.rerun()
            else:
                st.session_state["last_year_resolution_warning"] = (
                    f"Updated {upd_info['updated_count']} row(s) in Google Sheets to `{upd_info['target_year']}`, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}. "
                    "Run a live scan or Refresh Data to update the dashboard."
                )
                st.session_state.pop("last_year_resolution_feedback", None)
                st.rerun()


def _render_supervisor_conflict_resolution_panel(
    role: str,
    snapshot: dict,
    sup_conflict_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick action to resolve SUPERVISOR_CONFLICT by choosing Expected vs Actual value."""
    require_admin(role, "Resolve Supervisor Conflict")
    with st.expander(f"Quick Action: Resolve SUPERVISOR_CONFLICT ({len(sup_conflict_issues)})", expanded=True):
        st.caption(
            "Choose whether to keep **Expected Value** (`team_member.user_supervisor_id`, updating `master_evaluations`) "
            "or **Actual Value** (`master_evaluations` Supervisor ID, updating `team_member.user_supervisor_id`)."
        )
        teams = sorted({str(t).strip() for t in sup_conflict_issues["Team"].tolist() if str(t).strip()})
        if not teams:
            return
        sel_team = st.selectbox("Team", options=teams, key="sup_conflict_team_sel")
        team_rows = sup_conflict_issues[sup_conflict_issues["Team"].astype(str).str.strip() == sel_team]
        emp_opts = sorted({str(e).strip() for e in team_rows["Employee ID"].tolist() if str(e).strip()})
        sel_emps = st.multiselect(
            "Employee IDs (leave empty for all listed in team)",
            options=emp_opts,
            default=emp_opts,
            key="sup_conflict_emp_ms",
        )
        target_emps = sel_emps or emp_opts
        source_label = st.radio(
            "Value to Keep (Source of Truth)",
            options=[
                "Expected Value (keep team_member.user_supervisor_id -> update master_evaluations)",
                "Actual Value (keep master_evaluations Supervisor -> update team_member.user_supervisor_id)",
            ],
            index=0,
            key="sup_conflict_source_radio",
        )
        source_choice = "expected" if source_label.startswith("Expected Value") else "actual"

        if st.button("Load Live Preview from Google Sheet", key="sup_conflict_preview_btn"):
            try:
                sid_override = selected_sid if len(teams) == 1 else ""
                with st.spinner(f"Loading SUPERVISOR_CONFLICT preview from '{sel_team}' Google Sheet..."):
                    prev = load_supervisor_conflict_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=sel_team,
                        employee_ids=target_emps,
                        spreadsheet_id=sid_override,
                    )
                st.session_state["sup_conflict_preview_state"] = {
                    "team_name": sel_team,
                    "source_choice": source_choice,
                    "preview": prev,
                }
                st.session_state.pop("last_sup_conflict_error", None)
            except Exception as error:
                st.session_state["last_sup_conflict_error"] = (
                    f"Preview failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_sup_conflict_error"],
                    snapshot,
                    sel_team,
                    sid_override,
                )

        prev_state = st.session_state.get("sup_conflict_preview_state")
        if not isinstance(prev_state, dict) or prev_state.get("team_name") != sel_team:
            return

        preview = prev_state["preview"]
        rows = preview.get("rows") or []
        if not rows:
            st.success(f"No live SUPERVISOR_CONFLICT rows remaining in `{sel_team}`.")
            return

        preview_table = pd.DataFrame([
            {
                "Employee ID": r["employee_user_id"],
                "Target Tab": "master_evaluations" if source_choice == "expected" else "team_member",
                "Sheet Row": r["me_sheet_row"] if source_choice == "expected" else r["tm_sheet_row"],
                "Current Value": r["actual_value"] if source_choice == "expected" else r["expected_value"],
                "New Value": r["expected_value"] if source_choice == "expected" else r["actual_value"],
            }
            for r in rows
        ])
        st.dataframe(preview_table, width="stretch", hide_index=True)

        confirm_apply = st.checkbox(
            f"I confirm updating {len(rows)} row(s) in `{sel_team}` using **{source_choice.upper()} Value**.",
            key=f"sup_conflict_confirm_chk_{preview['fingerprint'][:8]}",
        )
        if st.button(
            "Update Google Sheet & Refresh Team",
            type="primary",
            disabled=not confirm_apply,
            key="sup_conflict_apply_btn",
        ):
            try:
                with st.spinner(f"Updating {len(rows)} supervisor row(s) in '{sel_team}' and refreshing team snapshot..."):
                    outcome = execute_supervisor_conflict_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=sel_team,
                        source_choice=source_choice,
                        employee_ids=[r["employee_user_id"] for r in rows],
                        expected_fingerprint=preview["fingerprint"],
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["last_sup_conflict_error"] = (
                    f"Update failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_sup_conflict_error"],
                    snapshot,
                    sel_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop("sup_conflict_preview_state", None)
            st.session_state.pop("last_sup_conflict_error", None)
            upd = outcome["update"]
            if outcome["status"] == "updated":
                st.session_state["last_sup_conflict_feedback"] = (
                    f"Resolved {upd['updated_count']} SUPERVISOR_CONFLICT row(s) in `{sel_team}` "
                    f"using `{source_choice}` value and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_sup_conflict_warning"] = (
                    f"Updated {upd['updated_count']} row(s) in Google Sheets, "
                    f"but refreshing `{sel_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _extract_not_working_ids(team_rows: pd.DataFrame) -> list[str]:
    """Extract non-working user IDs from NOT_WORKING_EVALUATOR (Actual Value) and NOT_WORKING_EMPLOYEE (Employee ID)."""
    ids: set[str] = set()
    for _, row in team_rows.iterrows():
        itype = str(row.get("Issue Type", "")).strip()
        if itype == "NOT_WORKING_EVALUATOR":
            val = str(row.get("Actual Value", "")).strip()
        elif itype == "NOT_WORKING_EMPLOYEE":
            val = str(row.get("Employee ID", "")).strip()
        else:
            val = ""
        if val and val != "(blank)":
            ids.add(val)
    return sorted(ids)


def _render_not_working_resolution_panel(
    role: str,
    snapshot: dict,
    not_working_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick action to delete all rows related to NOT_WORKING employees/evaluators from target team sheet."""
    require_admin(role, "Remove Not Working Employee/Evaluator Rows")
    with st.expander(
        f"Quick Action: Remove NOT_WORKING Employee/Evaluator Rows ({len(not_working_issues)})",
        expanded=True,
    ):
        st.caption(
            "Delete rows referencing non-working employee/evaluator IDs from `master_evaluations` "
            "(and optionally `team_member`) in the target team Google Sheet."
        )
        teams = sorted({str(t).strip() for t in not_working_issues["Team"].tolist() if str(t).strip()})
        if not teams:
            return
        sel_team = st.selectbox("Team", options=teams, key="not_working_team_sel")
        team_rows = not_working_issues[not_working_issues["Team"].astype(str).str.strip() == sel_team]
        nw_id_opts = _extract_not_working_ids(team_rows)
        if not nw_id_opts:
            st.info(f"No valid NOT_WORKING user IDs found in `{sel_team}`.")
            return

        sel_nw_ids = st.multiselect(
            "NOT_WORKING User IDs to Remove (leave empty for all listed in team)",
            options=nw_id_opts,
            default=nw_id_opts,
            key="not_working_ids_ms",
        )
        target_ids = sel_nw_ids or nw_id_opts
        include_tm = st.checkbox(
            "Also delete matching NOT_WORKING rows from `team_member` tab",
            value=True,
            key="not_working_include_tm_chk",
        )

        if st.button("Load Live Preview from Google Sheet", key="not_working_preview_btn"):
            try:
                sid_override = selected_sid if len(teams) == 1 else ""
                with st.spinner(f"Loading NOT_WORKING rows from '{sel_team}' Google Sheet..."):
                    prev = load_not_working_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=sel_team,
                        target_user_ids=target_ids,
                        include_team_member=include_tm,
                        spreadsheet_id=sid_override,
                    )
                st.session_state["not_working_preview_state"] = {
                    "team_name": sel_team,
                    "include_team_member": include_tm,
                    "preview": prev,
                }
                st.session_state.pop("last_not_working_error", None)
            except Exception as error:
                st.session_state["last_not_working_error"] = (
                    f"Preview failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_not_working_error"],
                    snapshot,
                    sel_team,
                    sid_override,
                )

        prev_state = st.session_state.get("not_working_preview_state")
        if not isinstance(prev_state, dict) or prev_state.get("team_name") != sel_team:
            return

        preview = prev_state["preview"]
        me_rows = preview.get("master_evaluations_rows") or []
        tm_rows = preview.get("team_member_rows") or []
        total_count = int(preview.get("total_count", len(me_rows) + len(tm_rows)))
        if total_count == 0:
            st.success(f"No live NOT_WORKING rows remaining in `{sel_team}`.")
            return

        st.markdown(
            f"Found **{len(me_rows)}** row(s) in `master_evaluations` and "
            f"**{len(tm_rows)}** row(s) in `team_member` for {', '.join(f'`{i}`' for i in preview['target_user_ids'])}."
        )
        if me_rows:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Tab": "master_evaluations",
                            "Sheet Row": r["sheet_row_number"],
                            "Employee ID": r["employee_user_id"],
                            "Employee Name": r.get("employee_name", ""),
                            "Evaluator ID": r["evaluator_user_id"],
                            "Evaluator Name": r.get("evaluator_name", ""),
                            "Relationship": r.get("relationship_type", ""),
                            "Matched As": ", ".join(r.get("matched_roles", [])),
                        }
                        for r in me_rows
                    ]
                ),
                width="stretch",
                hide_index=True,
            )
        if tm_rows:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Tab": "team_member",
                            "Sheet Row": r["sheet_row_number"],
                            "User ID": r["user_id"],
                            "Name": r.get("user_name", ""),
                            "Status": r.get("user_status", ""),
                        }
                        for r in tm_rows
                    ]
                ),
                width="stretch",
                hide_index=True,
            )

        confirm_delete = st.checkbox(
            f"I confirm permanently deleting {total_count} row(s) in `{sel_team}` Google Sheet.",
            key=f"not_working_confirm_chk_{preview['fingerprint'][:8]}",
        )
        if st.button(
            "Delete Rows from Google Sheet & Refresh Team",
            type="primary",
            disabled=not confirm_delete,
            key="not_working_apply_btn",
        ):
            try:
                with st.spinner(f"Deleting {total_count} NOT_WORKING row(s) in '{sel_team}' and refreshing team snapshot..."):
                    outcome = execute_not_working_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=sel_team,
                        target_user_ids=preview["target_user_ids"],
                        expected_fingerprint=preview["fingerprint"],
                        include_team_member=bool(prev_state.get("include_team_member", True)),
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["last_not_working_error"] = (
                    f"Delete failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_not_working_error"],
                    snapshot,
                    sel_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop("not_working_preview_state", None)
            st.session_state.pop("last_not_working_error", None)
            dres = outcome["delete"]
            if outcome["status"] == "deleted":
                st.session_state["last_not_working_feedback"] = (
                    f"Deleted {dres['deleted_master_evaluations_count']} `master_evaluations` row(s) "
                    f"and {dres['deleted_team_member_count']} `team_member` row(s) in `{sel_team}`, "
                    "and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_not_working_warning"] = (
                    f"Deleted {dres['total_deleted_count']} row(s) in Google Sheets, "
                    f"but refreshing `{sel_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _render_missing_status_resolution_panel(
    role: str,
    snapshot: dict,
    missing_status_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick action to fill blank/non-ACTIVE relationship status cells in master_evaluations."""
    require_admin(role, "Fill Missing Relationship Status")
    teams = sorted({str(t).strip() for t in missing_status_issues["Team"].tolist() if str(t).strip()})
    if not teams:
        return

    with st.expander(
        f"Quick Action: Fill Missing Relationship Status ({len(missing_status_issues)})",
        expanded=(len(teams) == 1),
    ):
        st.caption(
            "Populate blank or non-ACTIVE `status` cells in `master_evaluations` "
            "(typically `ACTIVE`) for the selected team."
        )
        c1, c2, c3 = st.columns([1.4, 1.4, 0.8])
        target_team = c1.selectbox("Team", options=teams, key="missing_status_team_sel")
        team_emps = sorted({
            str(e).strip()
            for e in missing_status_issues[
                missing_status_issues["Team"].astype(str).str.strip() == target_team
            ]["Employee ID"].tolist()
            if str(e).strip()
        })
        emp_scope = c2.selectbox(
            "Employee Scope",
            options=["All listed employees in team", *team_emps],
            key="missing_status_emp_sel",
        )
        target_emp = "" if emp_scope == "All listed employees in team" else emp_scope
        target_status = c3.text_input(
            "Status Value",
            value="ACTIVE",
            key="missing_status_value_input",
        ).strip().upper() or "ACTIVE"

        if st.button("Load Live Preview from Google Sheet", key="missing_status_preview_btn"):
            try:
                sid_override = selected_sid if len(teams) == 1 else ""
                with st.spinner(f"Loading missing-status rows from '{target_team}' Google Sheet..."):
                    prev = load_missing_status_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=target_emp or None,
                        spreadsheet_id=sid_override,
                    )
                st.session_state["missing_status_preview_state"] = {
                    "team_name": target_team,
                    "employee_id": target_emp,
                    "preview": prev,
                }
                st.session_state.pop("last_status_resolution_error", None)
            except Exception as error:
                st.session_state["last_status_resolution_error"] = (
                    f"Preview failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_status_resolution_error"],
                    snapshot,
                    target_team,
                    sid_override,
                )

        prev_state = st.session_state.get("missing_status_preview_state")
        if (
            not isinstance(prev_state, dict)
            or prev_state.get("team_name") != target_team
            or prev_state.get("employee_id", "") != target_emp
        ):
            return

        preview = prev_state["preview"]
        rows = preview.get("rows") or []
        if not rows:
            st.success(f"No live MISSING_RELATIONSHIP_STATUS rows remaining in `{target_team}`.")
            return

        preview_table = pd.DataFrame([
            {
                "Sheet Row": r["sheet_row_number"],
                "Employee ID": r.get("employee_user_id", ""),
                "Evaluator ID": r.get("evaluator_user_id", ""),
                "Relationship": r.get("relationship_type", ""),
                "Current Status": r.get("status", "") or "(blank)",
                "New Status": target_status,
            }
            for r in rows
        ])
        st.dataframe(preview_table, width="stretch", hide_index=True)

        row_numbers = [int(r["sheet_row_number"]) for r in rows]
        confirm_fill = st.checkbox(
            f"I confirm setting `status` = `{target_status}` on {len(rows)} row(s) in `{target_team}`.",
            key=f"missing_status_confirm_chk_{preview['fingerprint'][:8]}",
        )
        if st.button(
            "Fill Relationship Status & Refresh Team",
            type="primary",
            disabled=not confirm_fill,
            key="missing_status_apply_btn",
        ):
            try:
                with st.spinner(f"Setting status='{target_status}' on {len(rows)} row(s) in '{target_team}' and refreshing team snapshot..."):
                    outcome = execute_missing_status_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        target_status=target_status,
                        row_numbers=row_numbers,
                        expected_fingerprint=preview["fingerprint"],
                        employee_id=target_emp or None,
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["last_status_resolution_error"] = (
                    f"Update failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_status_resolution_error"],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop("missing_status_preview_state", None)
            st.session_state.pop("last_status_resolution_error", None)
            upd = outcome["update"]
            if outcome["status"] == "updated":
                st.session_state["last_status_resolution_feedback"] = (
                    f"Set `status` = `{upd['target_status']}` on {upd['updated_count']} row(s) "
                    f"in `{target_team}` and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_status_resolution_warning"] = (
                    f"Updated {upd['updated_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _render_unknown_rel_resolution_panel(
    role: str,
    snapshot: dict,
    unknown_rel_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
    mode: str = "unknown",
) -> None:
    """Admin-only quick action to fix UNKNOWN_RELATIONSHIP_TYPE or standardize NORMALIZED_RELATIONSHIP_TYPE typos."""
    require_admin(role, "Fix Unknown Relationship Type")
    teams = sorted({str(t).strip() for t in unknown_rel_issues["Team"].tolist() if str(t).strip()})
    if not teams:
        return

    is_norm = mode == "normalized"
    key_prefix = "norm_rel" if is_norm else "unknown_rel"
    expander_title = (
        f"Quick Action: Standardize Typo (NORMALIZED_RELATIONSHIP_TYPE) ({len(unknown_rel_issues)})"
        if is_norm
        else f"Quick Action: Fix UNKNOWN_RELATIONSHIP_TYPE ({len(unknown_rel_issues)})"
    )
    caption_text = (
        "Standardize spelling variants (e.g. `Sabodinate` → `Subordinate`, `Perr` → `Peer`) directly in `master_evaluations`."
        if is_norm
        else (
            "Automatically infers `relationship_type` in `master_evaluations` using: "
            "**(1)** Subordinate (evaluator reports to employee) → "
            "**(2)** Supervisor (evaluator is employee's supervisor) → "
            "**(3)** Peer (otherwise)."
        )
    )

    with st.expander(expander_title, expanded=(len(teams) == 1)):
        st.caption(caption_text)
        c1, c2 = st.columns([1.4, 1.4])
        target_team = c1.selectbox("Team", options=teams, key=f"{key_prefix}_team_sel")
        team_emps = sorted({
            str(e).strip()
            for e in unknown_rel_issues[
                unknown_rel_issues["Team"].astype(str).str.strip() == target_team
            ]["Employee ID"].tolist()
            if str(e).strip()
        })
        emp_scope = c2.selectbox(
            "Employee Scope",
            options=["All listed employees in team", *team_emps],
            key=f"{key_prefix}_emp_sel",
        )
        target_emp = "" if emp_scope == "All listed employees in team" else emp_scope

        if st.button("Load Live Preview from Google Sheet", key=f"{key_prefix}_preview_btn"):
            try:
                sid_override = selected_sid if len(teams) == 1 else ""
                with st.spinner(f"Inspecting `{target_team}` Google Sheet..."):
                    prev = load_unknown_rel_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=target_emp or None,
                        spreadsheet_id=sid_override,
                        mode=mode,
                    )
                st.session_state[f"{key_prefix}_preview_state"] = {
                    "team_name": target_team,
                    "employee_id": target_emp,
                    "preview": prev,
                }
                st.session_state.pop("last_unknown_rel_error", None)
            except Exception as error:
                st.session_state["last_unknown_rel_error"] = (
                    f"Preview failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_unknown_rel_error"],
                    snapshot,
                    target_team,
                    sid_override,
                )

        prev_state = st.session_state.get(f"{key_prefix}_preview_state")
        if (
            not isinstance(prev_state, dict)
            or prev_state.get("team_name") != target_team
            or prev_state.get("employee_id", "") != target_emp
        ):
            return

        preview = prev_state["preview"]
        rows = preview.get("rows") or []
        if not rows:
            st.success(f"No matching rows remaining in `{target_team}`.")
            return

        preview_table = pd.DataFrame([
            {
                "Sheet Row": r["sheet_row_number"],
                "Employee ID": r.get("employee_user_id", ""),
                "Evaluator ID": r.get("evaluator_user_id", ""),
                "Current Value": r.get("relationship_type", "") or "(blank)",
                "New Relationship Type": r.get("inferred_relationship_type", "Peer"),
                "Detection Reason": r.get("inference_reason", ""),
            }
            for r in rows
        ])
        edited_df = st.data_editor(
            preview_table,
            width="stretch",
            hide_index=True,
            disabled=[c for c in preview_table.columns if c != "New Relationship Type"],
            column_config={
                "New Relationship Type": st.column_config.SelectboxColumn(
                    "New Relationship Type",
                    options=["Subordinate", "Supervisor", "Peer"],
                    required=True,
                ),
            },
            key=f"{key_prefix}_editor_{preview['fingerprint'][:8]}",
        )

        row_updates = [
            {
                "sheet_row_number": int(erow["Sheet Row"]),
                "relationship_type": str(erow["New Relationship Type"]).strip(),
            }
            for _, erow in edited_df.iterrows()
        ]
        confirm_apply = st.checkbox(
            f"I confirm updating `relationship_type` on {len(row_updates)} row(s) in `{target_team}`.",
            key=f"{key_prefix}_confirm_chk_{preview['fingerprint'][:8]}",
        )
        btn_label = (
            "Standardize Spelling & Refresh Team"
            if is_norm
            else "Apply Relationship Types & Refresh Team"
        )
        if st.button(
            btn_label,
            type="primary",
            disabled=not confirm_apply,
            key=f"{key_prefix}_apply_btn",
        ):
            try:
                with st.spinner(f"Updating {len(row_updates)} relationship_type cell(s) in '{target_team}' and refreshing team snapshot..."):
                    outcome = execute_unknown_rel_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        row_updates=row_updates,
                        expected_fingerprint=preview["fingerprint"],
                        employee_id=target_emp or None,
                        spreadsheet_id=preview["spreadsheet_id"],
                        mode=mode,
                    )
            except Exception as error:
                st.session_state["last_unknown_rel_error"] = (
                    f"Update failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_unknown_rel_error"],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop(f"{key_prefix}_preview_state", None)
            st.session_state.pop("last_unknown_rel_error", None)
            upd = outcome["update"]
            if outcome["status"] == "updated":
                st.session_state["last_unknown_rel_feedback"] = (
                    f"Updated `relationship_type` on {upd['updated_count']} row(s) "
                    f"in `{target_team}` and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_unknown_rel_warning"] = (
                    f"Updated {upd['updated_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _render_invalid_evaluator_resolution_panel(
    role: str,
    snapshot: dict,
    invalid_eval_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
    mode: str = "invalid_evaluator",
) -> None:
    """Admin-only quick action to delete INVALID_EVALUATOR or SELF_EVALUATION rows from master_evaluations."""
    require_admin(role, "Delete Invalid Evaluator Rows")
    teams = sorted({str(t).strip() for t in invalid_eval_issues["Team"].tolist() if str(t).strip()})
    if not teams:
        return

    is_self = mode == "self_evaluation"
    key_prefix = "self_eval" if is_self else "invalid_eval"
    issue_label = "SELF_EVALUATION" if is_self else "INVALID_EVALUATOR"
    expander_title = f"Quick Action: Delete {issue_label} Rows ({len(invalid_eval_issues)})"
    caption_text = (
        "Delete `master_evaluations` rows where `evaluator_user_id` equals `employee_user_id`."
        if is_self
        else "Delete `master_evaluations` rows with blank or malformed `evaluator_user_id` from the target team Google Sheet."
    )

    with st.expander(expander_title, expanded=(len(teams) == 1)):
        st.caption(caption_text)
        c1, c2 = st.columns([1.4, 1.4])
        target_team = c1.selectbox("Team", options=teams, key=f"{key_prefix}_team_sel")
        team_emps = sorted({
            str(e).strip()
            for e in invalid_eval_issues[
                invalid_eval_issues["Team"].astype(str).str.strip() == target_team
            ]["Employee ID"].tolist()
            if str(e).strip()
        })
        emp_scope = c2.selectbox(
            "Employee Scope",
            options=["All listed employees in team", *team_emps],
            key=f"{key_prefix}_emp_sel",
        )
        target_emp = "" if emp_scope == "All listed employees in team" else emp_scope

        if st.button("Load Live Preview from Google Sheet", key=f"{key_prefix}_preview_btn"):
            try:
                sid_override = selected_sid if len(teams) == 1 else ""
                with st.spinner(f"Inspecting `{target_team}` Google Sheet for {issue_label} rows..."):
                    prev = load_invalid_evaluator_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=target_emp or None,
                        spreadsheet_id=sid_override,
                        mode=mode,
                    )
                st.session_state[f"{key_prefix}_preview_state"] = {
                    "team_name": target_team,
                    "employee_id": target_emp,
                    "preview": prev,
                }
                st.session_state.pop("last_invalid_eval_error", None)
            except Exception as error:
                st.session_state["last_invalid_eval_error"] = (
                    f"Preview failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_invalid_eval_error"],
                    snapshot,
                    target_team,
                    sid_override,
                )

        prev_state = st.session_state.get(f"{key_prefix}_preview_state")
        if (
            not isinstance(prev_state, dict)
            or prev_state.get("team_name") != target_team
            or prev_state.get("employee_id", "") != target_emp
        ):
            return

        preview = prev_state["preview"]
        rows = preview.get("rows") or []
        if not rows:
            st.success(f"No live {issue_label} rows remaining in `{target_team}`.")
            return

        preview_table = pd.DataFrame([
            {
                "Sheet Row": r["sheet_row_number"],
                "Employee ID": r.get("employee_user_id", ""),
                "Evaluator ID": r.get("evaluator_user_id", "") or "(blank)",
                "Relationship": r.get("relationship_type", ""),
                "Reason": r.get("invalid_reason", ""),
            }
            for r in rows
        ])
        st.dataframe(preview_table, width="stretch", hide_index=True)

        row_numbers = [int(r["sheet_row_number"]) for r in rows]
        confirm_delete = st.checkbox(
            f"I confirm permanently deleting {len(row_numbers)} {issue_label} row(s) in `{target_team}`.",
            key=f"{key_prefix}_confirm_chk_{preview['fingerprint'][:8]}",
        )
        btn_label = (
            "Delete Self-Evaluation Row(s) & Refresh Team"
            if is_self
            else "Delete Invalid Evaluator Row(s) & Refresh Team"
        )
        if st.button(
            btn_label,
            type="primary",
            disabled=not confirm_delete,
            key=f"{key_prefix}_apply_btn",
        ):
            try:
                with st.spinner(f"Deleting {len(row_numbers)} {issue_label} row(s) in '{target_team}' and refreshing team snapshot..."):
                    outcome = execute_invalid_evaluator_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        row_numbers=row_numbers,
                        expected_fingerprint=preview["fingerprint"],
                        employee_id=target_emp or None,
                        spreadsheet_id=preview["spreadsheet_id"],
                        mode=mode,
                    )
            except Exception as error:
                st.session_state["last_invalid_eval_error"] = (
                    f"Delete failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_invalid_eval_error"],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop(f"{key_prefix}_preview_state", None)
            st.session_state.pop("last_invalid_eval_error", None)
            dres = outcome["delete"]
            if outcome["status"] == "deleted":
                st.session_state["last_invalid_eval_feedback"] = (
                    f"Deleted {dres['deleted_count']} {issue_label} row(s) "
                    f"in `{target_team}` and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_invalid_eval_warning"] = (
                    f"Deleted {dres['deleted_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _render_extra_supervisor_resolution_panel(
    role: str,
    snapshot: dict,
    invalid_sup_count_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick action to resolve INVALID_SUPERVISOR_COUNT by keeping 1 Supervisor row and deleting the rest."""
    require_admin(role, "Delete Extra Supervisor Row")
    teams = sorted({str(t).strip() for t in invalid_sup_count_issues["Team"].tolist() if str(t).strip()})
    if not teams:
        return

    with st.expander(
        f"Quick Action: Resolve INVALID_SUPERVISOR_COUNT ({len(invalid_sup_count_issues)})",
        expanded=(len(teams) == 1),
    ):
        st.caption(
            "Select an employee with multiple active `Supervisor` rows in `master_evaluations`, "
            "choose which ONE Supervisor row to keep, and delete the extra Supervisor row(s)."
        )
        c1, c2 = st.columns([1.4, 1.4])
        target_team = c1.selectbox("Team", options=teams, key="extra_sup_team_sel")
        team_emps = sorted({
            str(e).strip()
            for e in invalid_sup_count_issues[
                invalid_sup_count_issues["Team"].astype(str).str.strip() == target_team
            ]["Employee ID"].tolist()
            if str(e).strip()
        })
        if not team_emps:
            st.info(f"No Employee IDs listed for `{target_team}`.")
            return
        emp_names = _build_employee_name_map(snapshot, target_team)
        target_emp = c2.selectbox(
            "Employee",
            options=team_emps,
            format_func=lambda eid: f"{eid} — {emp_names[eid]}" if emp_names.get(eid) else eid,
            key="extra_sup_emp_sel",
        )

        if st.button("Load Live Preview from Google Sheet", key="extra_sup_preview_btn"):
            try:
                sid_override = selected_sid if len(teams) == 1 else ""
                with st.spinner(f"Loading active Supervisor rows for `{target_emp}` in `{target_team}`..."):
                    prev = load_extra_supervisor_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=target_emp,
                        spreadsheet_id=sid_override,
                    )
                st.session_state["extra_sup_preview_state"] = {
                    "team_name": target_team,
                    "employee_id": target_emp,
                    "preview": prev,
                }
                st.session_state.pop("last_extra_sup_error", None)
            except Exception as error:
                st.session_state["last_extra_sup_error"] = (
                    f"Preview failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_extra_sup_error"],
                    snapshot,
                    target_team,
                    sid_override,
                )

        prev_state = st.session_state.get("extra_sup_preview_state")
        if (
            not isinstance(prev_state, dict)
            or prev_state.get("team_name") != target_team
            or prev_state.get("employee_id") != target_emp
        ):
            return

        preview = prev_state["preview"]
        rows = preview.get("rows") or []
        if len(rows) < 2:
            st.success(f"`{target_emp}` in `{target_team}` currently has {len(rows)} active Supervisor row(s).")
            return

        roster_sup = preview.get("roster_supervisor_id", "")
        roster_sup_name = preview.get("roster_supervisor_name", "")
        emp_name = preview.get("employee_name", "") or emp_names.get(target_emp, "")
        emp_display = f"{target_emp} ({emp_name})" if emp_name else target_emp
        if roster_sup:
            sup_display = f"{roster_sup} ({roster_sup_name})" if roster_sup_name else roster_sup
            st.info(f"Employee: **`{emp_display}`** — `team_member.user_supervisor_id` is **`{sup_display}`**.")
        elif emp_name:
            st.info(f"Employee: **`{emp_display}`**")

        preview_table = pd.DataFrame([
            {
                "Sheet Row": r["sheet_row_number"],
                "Employee ID": r.get("employee_user_id", target_emp),
                "Employee Name": r.get("employee_name", "") or emp_name,
                "Evaluator ID": r.get("evaluator_user_id", ""),
                "Evaluator Name": r.get("evaluator_name", ""),
                "Matches team_member": "Yes" if r.get("matches_team_member_supervisor") else "No",
                "Year": r.get("year", ""),
                "Round": r.get("round", ""),
            }
            for r in rows
        ])
        st.dataframe(preview_table, width="stretch", hide_index=True)

        row_choices = [int(r["sheet_row_number"]) for r in rows]
        default_idx = next(
            (i for i, r in enumerate(rows) if r.get("matches_team_member_supervisor")),
            0,
        )
        row_label_map = {
            int(r["sheet_row_number"]): (
                f"Row {r['sheet_row_number']}: {r.get('evaluator_user_id', '')}"
                + (f" ({r.get('evaluator_name', '')})" if r.get("evaluator_name") else "")
                + (" [matches team_member]" if r.get("matches_team_member_supervisor") else "")
            )
            for r in rows
        }
        keep_row = st.radio(
            "Select the ONE Supervisor Row to Keep (all other listed Supervisor rows will be deleted)",
            options=row_choices,
            index=default_idx,
            format_func=lambda rn: row_label_map[rn],
            key=f"extra_sup_keep_radio_{preview['fingerprint'][:8]}",
        )
        delete_rows = [rn for rn in row_choices if rn != keep_row]
        confirm_delete = st.checkbox(
            f"I confirm keeping row {keep_row} and permanently deleting Supervisor row(s) {delete_rows} for `{target_emp}` in `{target_team}`.",
            key=f"extra_sup_confirm_chk_{preview['fingerprint'][:8]}",
        )
        if st.button(
            "Delete Extra Supervisor Row(s) & Refresh Team",
            type="primary",
            disabled=not confirm_delete,
            key="extra_sup_apply_btn",
        ):
            try:
                with st.spinner(f"Deleting extra Supervisor row(s) {delete_rows} in `{target_team}` and refreshing team snapshot..."):
                    outcome = execute_extra_supervisor_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=target_emp,
                        keep_row_number=int(keep_row),
                        delete_row_numbers=delete_rows,
                        expected_fingerprint=preview["fingerprint"],
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["last_extra_sup_error"] = (
                    f"Delete failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_extra_sup_error"],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop("extra_sup_preview_state", None)
            st.session_state.pop("last_extra_sup_error", None)
            dres = outcome["delete"]
            if outcome["status"] == "deleted":
                st.session_state["last_extra_sup_feedback"] = (
                    f"Kept Supervisor row {dres['kept_row_number']} and deleted row(s) "
                    f"{dres['deleted_row_numbers']} for `{target_emp}` in `{target_team}`, "
                    "and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_extra_sup_warning"] = (
                    f"Deleted {dres['deleted_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _render_duplicate_relationship_resolution_panel(
    role: str,
    snapshot: dict,
    dup_rel_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick action to remove duplicate 5-tuple relationship rows from master_evaluations."""
    require_admin(role, "Delete Duplicate Relationship Rows")
    teams = sorted({str(t).strip() for t in dup_rel_issues["Team"].tolist() if str(t).strip()})
    if not teams:
        return

    with st.expander(
        f"Quick Action: Remove DUPLICATE_RELATIONSHIP Rows ({len(dup_rel_issues)})",
        expanded=(len(teams) == 1),
    ):
        st.caption(
            "Keeps the first occurrence of each `(year, round, employee, evaluator, relationship_type)` "
            "and deletes duplicate rows from `master_evaluations`."
        )
        c1, c2 = st.columns([1.4, 1.4])
        target_team = c1.selectbox("Team", options=teams, key="dup_rel_team_sel")
        team_emps = sorted({
            str(e).strip()
            for e in dup_rel_issues[
                dup_rel_issues["Team"].astype(str).str.strip() == target_team
            ]["Employee ID"].tolist()
            if str(e).strip()
        })
        emp_scope = c2.selectbox(
            "Employee Scope",
            options=["All listed employees in team", *team_emps],
            key="dup_rel_emp_sel",
        )
        target_emp = "" if emp_scope == "All listed employees in team" else emp_scope

        if st.button("Load Live Preview from Google Sheet", key="dup_rel_preview_btn"):
            try:
                sid_override = selected_sid if len(teams) == 1 else ""
                with st.spinner(f"Inspecting `{target_team}` Google Sheet for DUPLICATE_RELATIONSHIP rows..."):
                    prev = load_duplicate_relationship_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=target_emp or None,
                        spreadsheet_id=sid_override,
                    )
                st.session_state["dup_rel_preview_state"] = {
                    "team_name": target_team,
                    "employee_id": target_emp,
                    "preview": prev,
                }
                st.session_state.pop("last_dup_rel_error", None)
            except Exception as error:
                st.session_state["last_dup_rel_error"] = (
                    f"Preview failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_dup_rel_error"],
                    snapshot,
                    target_team,
                    sid_override,
                )

        prev_state = st.session_state.get("dup_rel_preview_state")
        if (
            not isinstance(prev_state, dict)
            or prev_state.get("team_name") != target_team
            or prev_state.get("employee_id", "") != target_emp
        ):
            return

        preview = prev_state["preview"]
        rows = preview.get("rows") or []
        if not rows:
            st.success(f"No live DUPLICATE_RELATIONSHIP rows remaining in `{target_team}`.")
            return

        preview_table = pd.DataFrame([
            {
                "Delete Row": r["sheet_row_number"],
                "Keeping Row": r["kept_row_number"],
                "Employee ID": r.get("employee_user_id", ""),
                "Evaluator ID": r.get("evaluator_user_id", ""),
                "Relationship": r.get("relationship_type", ""),
                "Year": r.get("year", ""),
                "Round": r.get("round", ""),
            }
            for r in rows
        ])
        st.dataframe(preview_table, width="stretch", hide_index=True)

        row_numbers = [int(r["sheet_row_number"]) for r in rows]
        confirm_delete = st.checkbox(
            f"I confirm keeping the earliest row(s) and permanently deleting {len(row_numbers)} duplicate row(s) in `{target_team}`.",
            key=f"dup_rel_confirm_chk_{preview['fingerprint'][:8]}",
        )
        if st.button(
            "Delete Duplicate Relationship Row(s) & Refresh Team",
            type="primary",
            disabled=not confirm_delete,
            key="dup_rel_apply_btn",
        ):
            try:
                with st.spinner(f"Deleting {len(row_numbers)} duplicate relationship row(s) in '{target_team}' and refreshing team snapshot..."):
                    outcome = execute_duplicate_relationship_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        row_numbers=row_numbers,
                        expected_fingerprint=preview["fingerprint"],
                        employee_id=target_emp or None,
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["last_dup_rel_error"] = (
                    f"Delete failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_dup_rel_error"],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop("dup_rel_preview_state", None)
            st.session_state.pop("last_dup_rel_error", None)
            dres = outcome["delete"]
            if outcome["status"] == "deleted":
                st.session_state["last_dup_rel_feedback"] = (
                    f"Deleted {dres['deleted_count']} DUPLICATE_RELATIONSHIP row(s) "
                    f"in `{target_team}` and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_dup_rel_warning"] = (
                    f"Deleted {dres['deleted_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _render_missing_supervisor_resolution_panel(
    role: str,
    snapshot: dict,
    missing_sup_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick action to find & add missing Supervisor evaluation rows."""
    require_admin(role, "Add Missing Supervisor")
    teams = sorted({str(t).strip() for t in missing_sup_issues["Team"].tolist() if str(t).strip()})
    if not teams:
        return

    with st.expander(
        f"Quick Action: Find & Add MISSING_SUPERVISOR ({len(missing_sup_issues)})",
        expanded=(len(teams) == 1),
    ):
        st.caption(
            "Looks up each employee's supervisor via direct sources (`team_member.user_supervisor_id`, "
            "reverse `Subordinate` rows, snapshot `global_direct_reports`, and baseline/collected data) "
            "and analytical fallback (peer-supervisor consensus & team majority supervisor). "
            "Review or edit `Supervisor ID` below before appending to `master_evaluations`."
        )
        c1, c2 = st.columns([1.4, 1.4])
        target_team = c1.selectbox("Team", options=teams, key="missing_sup_team_sel")
        team_emps = sorted({
            str(e).strip()
            for e in missing_sup_issues[
                missing_sup_issues["Team"].astype(str).str.strip() == target_team
            ]["Employee ID"].tolist()
            if str(e).strip()
        })
        emp_names = _build_employee_name_map(snapshot, target_team)
        sel_emps = c2.multiselect(
            "Employees (leave empty for all listed in team)",
            options=team_emps,
            default=team_emps,
            format_func=lambda eid: f"{eid} — {emp_names[eid]}" if emp_names.get(eid) else eid,
            key="missing_sup_emp_ms",
        )
        target_emps = sel_emps or team_emps

        if st.button("Find Supervisor Relationships", key="missing_sup_preview_btn"):
            try:
                sid_override = selected_sid if len(teams) == 1 else ""
                with st.spinner(f"Searching `{target_team}` Google Sheet for Supervisor relationships..."):
                    prev = load_missing_supervisor_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_ids=target_emps,
                        spreadsheet_id=sid_override,
                    )
                st.session_state["missing_sup_preview_state"] = {
                    "team_name": target_team,
                    "preview": prev,
                }
                st.session_state.pop("last_missing_sup_error", None)
            except Exception as error:
                st.session_state["last_missing_sup_error"] = (
                    f"Lookup failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_missing_sup_error"],
                    snapshot,
                    target_team,
                    sid_override,
                )

        prev_state = st.session_state.get("missing_sup_preview_state")
        if not isinstance(prev_state, dict) or prev_state.get("team_name") != target_team:
            return

        preview = prev_state["preview"]
        rows = preview.get("rows") or []
        if not rows:
            st.success(f"No MISSING_SUPERVISOR rows remaining for the selected employees in `{target_team}`.")
            return

        st.markdown(
            f"Found supervisor IDs for **{preview['matched_count']} / {preview['total_count']}** employee(s). "
            "You can edit `Supervisor ID` below before adding."
        )
        preview_table = pd.DataFrame([
            {
                "Employee ID": r["employee_user_id"],
                "Employee Name": r.get("employee_name", ""),
                "Supervisor ID": r.get("supervisor_user_id", ""),
                "Supervisor Name": r.get("supervisor_name", ""),
                "Confidence": r.get("confidence", ""),
                "Source": r.get("source", ""),
                "Year": r.get("year", ""),
                "Round": r.get("round", ""),
            }
            for r in rows
        ])
        edited_df = st.data_editor(
            preview_table,
            width="stretch",
            hide_index=True,
            disabled=[c for c in preview_table.columns if c != "Supervisor ID"],
            key=f"missing_sup_editor_{preview['fingerprint'][:8]}",
        )

        rows_to_add = [
            {
                "employee_user_id": str(erow["Employee ID"]).strip(),
                "supervisor_user_id": str(erow["Supervisor ID"]).strip(),
                "year": str(erow["Year"]).strip(),
                "round": str(erow["Round"]).strip(),
            }
            for _, erow in edited_df.iterrows()
            if str(erow["Supervisor ID"]).strip()
        ]
        confirm_add = st.checkbox(
            f"I confirm adding {len(rows_to_add)} Supervisor row(s) to `{target_team}` (`master_evaluations`).",
            disabled=(len(rows_to_add) == 0),
            key=f"missing_sup_confirm_chk_{preview['fingerprint'][:8]}",
        )
        if st.button(
            "Add Supervisor Row(s) & Refresh Team",
            type="primary",
            disabled=(not confirm_add or len(rows_to_add) == 0),
            key="missing_sup_apply_btn",
        ):
            try:
                with st.spinner(f"Adding {len(rows_to_add)} Supervisor row(s) to '{target_team}' and refreshing team snapshot..."):
                    outcome = execute_missing_supervisor_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        rows_to_add=rows_to_add,
                        expected_fingerprint=preview["fingerprint"],
                        employee_ids=[r["employee_user_id"] for r in rows],
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["last_missing_sup_error"] = (
                    f"Add failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state["last_missing_sup_error"],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop("missing_sup_preview_state", None)
            st.session_state.pop("last_missing_sup_error", None)
            ares = outcome["add"]
            if outcome["status"] == "added":
                st.session_state["last_missing_sup_feedback"] = (
                    f"Added {ares['added_count']} Supervisor row(s) "
                    f"in `{target_team}` and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["last_missing_sup_warning"] = (
                    f"Added {ares['added_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _render_team_header_or_delete_panel(
    role: str,
    snapshot: dict,
    sheet_hdr_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
) -> None:
    """Admin-only quick action for INACCESSIBLE_SPREADSHEET / INVALID_HEADER / empty NO_RELATIONSHIPS teams."""
    if role != "admin":
        return

    issue_types_present = {
        str(v).strip() for v in sheet_hdr_issues["Issue Type"].tolist() if str(v).strip()
    }
    auto_expand = bool(issue_types_present & {"INACCESSIBLE_SPREADSHEET", "INVALID_HEADER"})

    with st.expander(
        f"Quick Action: Add Missing Headers or Delete Empty Team ({len(sheet_hdr_issues)})",
        expanded=auto_expand,
    ):
        st.caption(
            "Inspects the team's Google Sheet directly: **Add / Restore Standard Headers** on `team_member` & "
            "`master_evaluations`, or **Delete / Remove Team** if `master_evaluations` has **0 relationship records** "
            "(or the spreadsheet was removed from Google Drive)."
        )
        teams = sorted(
            {
                str(t).strip()
                for t in sheet_hdr_issues["Team"].tolist()
                if str(t).strip()
            }
        )
        if not teams:
            st.caption("No target teams found in current issue filter.")
            return

        if len(teams) == 1:
            target_team = teams[0]
            st.markdown(f"**Target Team:** `{target_team}`")
        else:
            target_team = st.selectbox(
                "Target Team",
                options=teams,
                key="hdr_del_team_select",
            )

        sid_for_team = selected_sid if len(teams) == 1 and selected_sid else ""
        resolved_sid_hint = _resolve_team_spreadsheet_id_lenient(snapshot, target_team, sid_for_team)

        btn_c1, btn_c2 = st.columns([2, 1])
        if btn_c1.button(
            "Inspect Team Sheet & Preview Action",
            key="hdr_del_preview_btn",
            type="primary",
            width="stretch",
        ):
            try:
                with st.spinner(f"Inspecting `{target_team}` Google Sheet..."):
                    prev = load_team_header_or_delete_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        spreadsheet_id=sid_for_team,
                    )
                st.session_state["team_hdr_del_preview_state"] = {
                    "team_name": target_team,
                    "preview": prev,
                }
                st.session_state.pop("last_team_hdr_del_error", None)
            except Exception as error:
                st.session_state.pop("team_hdr_del_preview_state", None)
                _render_quick_action_error(
                    f"Inspection failed ({type(error).__name__}): {error}",
                    snapshot,
                    target_team,
                    resolved_sid_hint,
                )
                return

        if resolved_sid_hint:
            btn_c2.link_button(
                "Open Google Sheet",
                url=f"https://docs.google.com/spreadsheets/d/{resolved_sid_hint}",
                width="stretch",
            )

        prev_state = st.session_state.get("team_hdr_del_preview_state")
        if not isinstance(prev_state, dict) or prev_state.get("team_name") != target_team:
            return

        preview = prev_state["preview"]
        eff_sid = str(preview.get("spreadsheet_id") or resolved_sid_hint or "").strip()
        accessible = bool(preview.get("accessible"))
        rel_cnt = int(preview.get("relation_record_count", 0) or 0)
        tm_cnt = int(preview.get("team_member_record_count", 0) or 0)
        me_missing = preview.get("me_missing_headers") or []
        tm_missing = preview.get("tm_missing_headers") or []

        render_kpi_strip([
            {"label": "Drive Sheet Status", "value": "Accessible" if accessible else "Missing / Inaccessible"},
            {"label": "Relation Records", "value": rel_cnt},
            {"label": "Team Member Rows", "value": tm_cnt},
            {
                "label": "Recommended Action",
                "value": "Delete Empty Team" if rel_cnt == 0 else "Add / Restore Headers",
            },
        ])

        if not accessible:
            st.warning(
                f"Spreadsheet `{eff_sid or 'N/A'}` could not be opened in Google Drive "
                f"(`{preview.get('access_error', 'missing')}`). "
                "Because there are **0 accessible relationship records**, you can safely remove this stale team "
                "from the registry and monitoring snapshot below."
            )
        else:
            st.caption(
                f"Spreadsheet: `{preview.get('spreadsheet_title') or eff_sid}` • "
                f"Tabs found: `{preview.get('tab_titles')}` • "
                f"`master_evaluations` missing headers: `{me_missing or 'None'}` • "
                f"`team_member` missing headers: `{tm_missing or 'None'}`"
            )

        action_options: list[str] = []
        if accessible:
            action_options.append("Add / Restore Standard Headers")
        if rel_cnt == 0:
            action_options.append("Delete Team (0 Relationship Records)")

        if not action_options:
            st.info("No repair or deletion action is applicable for this team.")
            return

        default_idx = (
            action_options.index("Delete Team (0 Relationship Records)")
            if (rel_cnt == 0 and "Delete Team (0 Relationship Records)" in action_options)
            else 0
        )
        chosen_action = st.radio(
            "Select Resolution Action",
            options=action_options,
            index=default_idx,
            horizontal=True,
            key=f"hdr_del_action_radio_{preview['fingerprint'][:8]}",
        )
        if rel_cnt > 0:
            st.info(
                f"Team deletion is disabled because `master_evaluations` contains **{rel_cnt}** relationship record(s). "
                "Use **Add / Restore Standard Headers** to repair the worksheet without losing data."
            )

        if chosen_action == "Add / Restore Standard Headers":
            confirm_hdr = st.checkbox(
                f"I confirm adding/restoring standard `team_member` and `master_evaluations` headers on `{target_team}`.",
                key=f"hdr_del_confirm_add_{preview['fingerprint'][:8]}",
            )
            if st.button(
                "Add Headers & Refresh Team",
                type="primary",
                disabled=not confirm_hdr,
                key="hdr_del_apply_headers_btn",
            ):
                try:
                    with st.spinner(f"Restoring headers on `{target_team}` and refreshing snapshot..."):
                        outcome = execute_team_header_repair_resolution(
                            role=role,
                            snapshot=snapshot,
                            team_name=target_team,
                            expected_fingerprint=preview["fingerprint"],
                            spreadsheet_id=eff_sid,
                        )
                except Exception as error:
                    st.session_state["last_team_hdr_del_error"] = f"Header repair failed ({type(error).__name__}): {error}"
                    _render_quick_action_error(
                        st.session_state["last_team_hdr_del_error"],
                        snapshot,
                        target_team,
                        eff_sid,
                    )
                    return

                st.session_state.pop("team_hdr_del_preview_state", None)
                st.session_state.pop("last_team_hdr_del_error", None)
                actions_txt = "; ".join(outcome["repair"].get("repaired_actions") or ["Verified headers"])
                if outcome["status"] == "repaired":
                    st.session_state["last_team_hdr_del_feedback"] = (
                        f"Repaired headers for `{target_team}` ({actions_txt}) and refreshed team snapshot."
                    )
                    st.session_state["_select_latest_snapshot"] = True
                    cache_clear_cb()
                    st.rerun()
                else:
                    st.session_state["last_team_hdr_del_warning"] = (
                        f"Repaired headers for `{target_team}` ({actions_txt}), "
                        f"but refreshing snapshot failed: {outcome.get('refresh_error')}."
                    )
                    st.rerun()
        else:
            trash_drive = True
            if accessible and eff_sid:
                trash_drive = st.checkbox(
                    f"Also move empty Google Spreadsheet (`{eff_sid}`) to Google Drive Trash",
                    value=True,
                    key=f"hdr_del_trash_drive_chk_{preview['fingerprint'][:8]}",
                )
            confirm_del = st.checkbox(
                (
                    f"I confirm `master_evaluations` has 0 records and want to delete/remove team `{target_team}` "
                    "from the team registry and monitoring snapshot."
                ),
                key=f"hdr_del_confirm_del_{preview['fingerprint'][:8]}",
            )
            if st.button(
                "Delete Empty Team & Refresh Snapshot",
                type="primary",
                disabled=not confirm_del,
                key="hdr_del_apply_delete_btn",
            ):
                try:
                    with st.spinner(f"Removing empty team `{target_team}` and refreshing snapshot..."):
                        outcome = execute_delete_empty_team_resolution(
                            role=role,
                            snapshot=snapshot,
                            team_name=target_team,
                            expected_fingerprint=preview["fingerprint"],
                            spreadsheet_id=eff_sid,
                            trash_in_drive=trash_drive,
                        )
                except Exception as error:
                    st.session_state["last_team_hdr_del_error"] = f"Delete team failed ({type(error).__name__}): {error}"
                    _render_quick_action_error(
                        st.session_state["last_team_hdr_del_error"],
                        snapshot,
                        target_team,
                        eff_sid,
                    )
                    return

                st.session_state.pop("team_hdr_del_preview_state", None)
                st.session_state.pop("last_team_hdr_del_error", None)
                st.session_state.pop("last_team_hdr_del_warning", None)
                st.session_state.pop("last_team_hdr_del_feedback", None)
                st.session_state.pop("tab2_registry", None)
                tres = outcome["trash"]
                drive_err = tres.get("drive_trash_error")
                if tres.get("trashed_in_drive"):
                    drive_note = "moved empty spreadsheet to Drive Trash, "
                elif tres.get("archived_in_drive"):
                    drive_note = f"renamed spreadsheet to `{tres.get('archived_title', '[ARCHIVED]')}` so live scans ignore it, "
                else:
                    drive_note = ""
                if outcome["status"] == "deleted":
                    st.session_state["last_team_hdr_del_feedback"] = (
                        f"Deleted empty team `{target_team}` ({drive_note}unregistered from team registry, "
                        "and refreshed monitoring snapshot)."
                    )
                    if drive_err and tres.get("archived_in_drive"):
                        st.session_state["last_team_hdr_del_warning"] = (
                            f"Drive Trash was blocked ({drive_err}), so the spreadsheet was renamed to "
                            f"`{tres.get('archived_title', '[ARCHIVED]')}` to prevent future rescans from rediscovering it."
                        )
                    elif drive_err:
                        st.session_state["last_team_hdr_del_warning"] = (
                            f"File could not be deleted or renamed in Google Drive ({drive_err}). "
                            f"Team `{target_team}` was still removed from the tracker/registry and the snapshot was refreshed."
                        )
                    st.session_state["_select_latest_snapshot"] = True
                    cache_clear_cb()
                    st.rerun()
                else:
                    drive_warn_prefix = (
                        f"File could not be deleted from Google Drive ({drive_err}). " if drive_err else ""
                    )
                    st.session_state["last_team_hdr_del_warning"] = (
                        f"{drive_warn_prefix}Processed deletion for `{target_team}`, "
                        f"but refreshing snapshot failed: {outcome.get('refresh_error')}."
                    )
                    st.rerun()


def _render_no_relationships_resolution_panel(
    role: str,
    snapshot: dict,
    no_rel_issues: pd.DataFrame,
    selected_sid: str,
    cache_clear_cb: Callable[[], None],
    mode: str = "no_relationships",
) -> None:
    """Admin-only quick action to resolve NO_RELATIONSHIPS or INSUFFICIENT_PEERS via Supervisor, Subordinates & Teammate Peers."""
    if role != "admin":
        return

    is_insuff = mode == "insufficient_peers"
    key_prefix = "insuff_peers" if is_insuff else "no_rel"
    issue_label = "INSUFFICIENT_PEERS" if is_insuff else "NO_RELATIONSHIPS"
    default_include_peers = True if is_insuff else False
    default_manual_rel = "Peer" if is_insuff else "Supervisor"
    preview_state_key = f"{key_prefix}_preview_state"
    feedback_key = f"last_{key_prefix}_feedback"
    warning_key = f"last_{key_prefix}_warning"
    error_key = f"last_{key_prefix}_error"
    expander_title = (
        f"Quick Action: Resolve INSUFFICIENT_PEERS — Find Supervisor, Subordinates & Teammate Peers ({len(no_rel_issues)})"
        if is_insuff
        else f"Quick Action: Resolve NO_RELATIONSHIPS — Find Supervisor, Subordinates & Optional Teammate Peers ({len(no_rel_issues)})"
    )

    with st.expander(
        expander_title,
        expanded=True,
    ):
        st.caption(
            "Finds each employee's **Supervisor** (`team_member.user_supervisor_id`, baseline roster, or reverse "
            "`Subordinate` row) and **Subordinates** (direct reports or reverse `Supervisor` rows), and "
            "suggests working teammates from `team_member` as **Peer** evaluators."
            if is_insuff
            else "Finds each employee's **Supervisor** (`team_member.user_supervisor_id`, baseline roster, or reverse "
            "`Subordinate` row) and **Subordinates** (direct reports or reverse `Supervisor` rows), and **optionally** "
            "adds working teammates from `team_member` as **Peer** evaluators."
        )
        teams = sorted(
            {
                str(t).strip()
                for t in no_rel_issues["Team"].tolist()
                if str(t).strip()
            }
        )
        if not teams:
            st.caption("No target teams found in current issue filter.")
            return

        if len(teams) == 1:
            target_team = teams[0]
            st.markdown(f"**Target Team:** `{target_team}`")
        else:
            target_team = st.selectbox(
                "Target Team",
                options=teams,
                key=f"{key_prefix}_team_select",
            )

        team_issue_rows = no_rel_issues[
            no_rel_issues["Team"].astype(str).str.strip() == target_team
        ]
        team_emp_ids = sorted(
            {
                str(e).strip().upper()
                for e in team_issue_rows["Employee ID"].tolist()
                if str(e).strip()
            }
        )
        selected_emps = st.multiselect(
            f"Target Employee(s) with {issue_label}",
            options=team_emp_ids,
            default=team_emp_ids,
            key=f"{key_prefix}_emp_select_{target_team}",
            help=f"Select which {issue_label} employees in this team to resolve.",
        )

        opt_c1, opt_c2 = st.columns([1.6, 1], vertical_alignment="center")
        include_peers = opt_c1.checkbox(
            "Include teammates as Peers" if is_insuff else "Optionally add teammates as Peers",
            value=default_include_peers,
            key=f"{key_prefix}_include_peers_chk",
            help=(
                "When enabled, adds working teammates from team_member as Peer evaluators "
                "(prioritizing reciprocal peers and teammates sharing the same supervisor)."
            ),
        )
        max_peers = int(
            opt_c2.number_input(
                "Max Teammate Peers per Employee",
                min_value=1,
                max_value=15,
                value=int(MIN_PEER_COUNT),
                step=1,
                disabled=not include_peers,
                key=f"{key_prefix}_max_peers_num",
            )
        )

        sid_for_team = selected_sid if len(teams) == 1 and selected_sid else ""
        resolved_sid_hint = _resolve_team_spreadsheet_id_lenient(snapshot, target_team, sid_for_team)

        btn_c1, btn_c2 = st.columns([2, 1])
        if btn_c1.button(
            "Find Supervisor / Subordinates & Teammate Peers"
            if is_insuff
            else "Find Supervisor / Subordinates (& Optional Peers)",
            key=f"{key_prefix}_preview_btn",
            type="primary",
            disabled=(len(selected_emps) == 0),
            width="stretch",
        ):
            try:
                with st.spinner(f"Scanning `{target_team}` relationships & roster..."):
                    prev = load_no_relationships_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_ids=selected_emps,
                        include_teammate_peers=include_peers,
                        max_peers_per_employee=max_peers,
                        spreadsheet_id=sid_for_team,
                    )
                st.session_state[preview_state_key] = {
                    "team_name": target_team,
                    "employee_ids": list(selected_emps),
                    "include_peers": bool(include_peers),
                    "max_peers": int(max_peers),
                    "preview": prev,
                }
                st.session_state.pop(error_key, None)
            except Exception as error:
                st.session_state.pop(preview_state_key, None)
                _render_quick_action_error(
                    f"Preview failed ({type(error).__name__}): {error}",
                    snapshot,
                    target_team,
                    resolved_sid_hint,
                )
                return

        if resolved_sid_hint:
            btn_c2.link_button(
                "Open Google Sheet",
                url=f"https://docs.google.com/spreadsheets/d/{resolved_sid_hint}",
                width="stretch",
            )

        prev_state = st.session_state.get(preview_state_key)
        if not isinstance(prev_state, dict) or prev_state.get("team_name") != target_team:
            return

        if (
            bool(prev_state.get("include_peers")) != bool(include_peers)
            or (include_peers and int(prev_state.get("max_peers", max_peers)) != int(max_peers))
            or list(prev_state.get("employee_ids") or []) != list(selected_emps)
        ):
            refresh_btn_label = (
                "Find Supervisor / Subordinates & Teammate Peers"
                if is_insuff
                else "Find Supervisor / Subordinates (& Optional Peers)"
            )
            st.info(
                f"Options or selected employees changed since the last lookup — click "
                f"**{refresh_btn_label}** to refresh candidate rows."
            )

        preview = prev_state["preview"]
        rows = list(preview.get("rows") or [])
        user_info = preview.get("user_info_by_uid") or {}
        yr_default = str(snapshot.get("evaluation_year") or "")
        rnd_default = str(snapshot.get("evaluation_round") or "")

        render_kpi_strip([
            {
                "label": "Matched Employees",
                "value": f"{preview.get('matched_employee_count', 0)} / {preview.get('target_employee_count', 0)}",
            },
            {"label": "Supervisor Rows", "value": int(preview.get("supervisor_count", 0))},
            {"label": "Subordinate Rows", "value": int(preview.get("subordinate_count", 0))},
            {"label": "Teammate Peer Rows", "value": int(preview.get("peer_count", 0))},
        ])

        matched_emp_set = {str(r.get("employee_user_id", "")).strip().upper() for r in rows}
        unmatched_emps = [
            e for e in (prev_state.get("employee_ids") or []) if e and e not in matched_emp_set
        ]
        table_records: list[dict] = [
            {
                "Include": True,
                "Employee ID": r["employee_user_id"],
                "Employee Name": r.get("employee_name", ""),
                "Relationship Type": r.get("relationship_type", default_manual_rel),
                "Evaluator ID": r.get("evaluator_user_id", ""),
                "Evaluator Name": r.get("evaluator_name", ""),
                "Source": r.get("source", ""),
                "Year": r.get("year", yr_default),
                "Round": r.get("round", rnd_default),
            }
            for r in rows
        ]
        for u_emp in unmatched_emps:
            u_meta = user_info.get(u_emp) or {}
            table_records.append({
                "Include": True,
                "Employee ID": u_emp,
                "Employee Name": u_meta.get("name", ""),
                "Relationship Type": default_manual_rel,
                "Evaluator ID": "",
                "Evaluator Name": "",
                "Source": "Manual entry (no auto-match found)",
                "Year": yr_default,
                "Round": rnd_default,
            })

        if not table_records:
            st.warning(
                f"No Supervisor, Subordinate, or Teammate Peer candidates were found for `{target_team}`. "
                "Try enabling teammate peers or enter relationships in the Google Sheet."
            )
            return

        if unmatched_emps:
            st.caption(
                f"Note: `{len(unmatched_emps)}` employee(s) had no automatic candidate match "
                f"({', '.join(f'`{e}`' for e in unmatched_emps[:6])}). "
                "You can type an `Evaluator ID` directly in the table below."
            )

        preview_table = pd.DataFrame(table_records)
        editor_suffix = (
            f"{preview['fingerprint'][:8]}_"
            f"{int(bool(prev_state.get('include_peers')))}_"
            f"{int(prev_state.get('max_peers', 0))}_"
            f"{len(table_records)}"
        )
        edited_df = st.data_editor(
            preview_table,
            width="stretch",
            hide_index=True,
            disabled=["Employee ID", "Employee Name", "Evaluator Name", "Source", "Year", "Round"],
            column_config={
                "Include": st.column_config.CheckboxColumn("Include", default=True),
                "Relationship Type": st.column_config.SelectboxColumn(
                    "Relationship Type",
                    options=["Supervisor", "Subordinate", "Peer"],
                    required=True,
                ),
                "Evaluator ID": st.column_config.TextColumn("Evaluator ID"),
            },
            key=f"{key_prefix}_editor_{editor_suffix}",
        )

        rows_to_add = [
            {
                "employee_user_id": str(erow["Employee ID"]).strip(),
                "evaluator_user_id": str(erow["Evaluator ID"]).strip(),
                "relationship_type": str(erow["Relationship Type"]).strip(),
                "year": str(erow["Year"]).strip(),
                "round": str(erow["Round"]).strip(),
            }
            for _, erow in edited_df.iterrows()
            if bool(erow.get("Include", False))
            and str(erow.get("Employee ID", "") or "").strip()
            and str(erow.get("Evaluator ID", "") or "").strip()
        ]

        confirm_add = st.checkbox(
            f"I confirm adding {len(rows_to_add)} relationship row(s) to `{target_team}` (`master_evaluations`).",
            disabled=(len(rows_to_add) == 0),
            key=f"{key_prefix}_confirm_chk_{editor_suffix}",
        )
        if st.button(
            "Add Selected Relationship Row(s) & Refresh Team",
            type="primary",
            disabled=(not confirm_add or len(rows_to_add) == 0),
            key=f"{key_prefix}_apply_btn",
        ):
            try:
                with st.spinner(
                    f"Adding {len(rows_to_add)} relationship row(s) to '{target_team}' and refreshing team snapshot..."
                ):
                    outcome = execute_no_relationships_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        rows_to_add=rows_to_add,
                        expected_fingerprint=preview["fingerprint"],
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state[error_key] = (
                    f"Add failed ({type(error).__name__}): {error}"
                )
                _render_quick_action_error(
                    st.session_state[error_key],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop(preview_state_key, None)
            st.session_state.pop(error_key, None)
            ares = outcome["add"]
            if outcome["status"] == "added":
                st.session_state[feedback_key] = (
                    f"Added {ares['added_count']} relationship row(s) "
                    f"in `{target_team}` and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state[warning_key] = (
                    f"Added {ares['added_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()


def _render_name_issues_resolution_panel(
    role: str,
    snapshot: dict,
    name_issues: pd.DataFrame,
    selected_sid: str = "",
    cache_clear_cb: Callable[[], None] = lambda: None,
) -> None:
    """Admin-only quick resolution panel for broken, blank, and mismatched names."""
    teams = sorted({
        str(t).strip()
        for t in name_issues["Team"].tolist()
        if str(t).strip()
    })
    if not teams:
        return

    with st.expander(
        "Quick Action: Fix Name Issues (Roster & Evaluations)",
        expanded=(len(teams) == 1),
    ):
        feedback_msg = st.session_state.pop("name_issues_feedback", None)
        if feedback_msg:
            st.success(feedback_msg)
        warning_msg = st.session_state.pop("name_issues_warning", None)
        if warning_msg:
            st.warning(warning_msg)
        last_err = st.session_state.get("name_issues_error")
        if last_err:
            _render_quick_action_error(last_err, snapshot, teams[0], selected_sid)

        c1, c2 = st.columns([1.4, 1.4])
        target_team = c1.selectbox(
            "Team",
            options=teams,
            index=0,
            key="name_issues_team_select",
        )
        team_emps = sorted({
            str(r.get("Employee ID", "")).strip()
            for r in name_issues.to_dict("records")
            if str(r.get("Team", "")).strip() == target_team and str(r.get("Employee ID", "")).strip()
        })
        emp_choice = c2.selectbox(
            "Employee ID Filter (Optional)",
            options=["All Employees (Team Batch)"] + team_emps,
            index=0,
            key="name_issues_emp_select",
        )
        filter_emp = None if emp_choice == "All Employees (Team Batch)" else emp_choice

        target_key = (
            target_team,
            filter_emp or "",
            str(selected_sid or "").strip(),
            str(snapshot.get("run_id", "")),
        )
        prev_state = st.session_state.get("name_issues_preview_state")
        if prev_state and prev_state.get("target_key") != target_key:
            st.session_state.pop("name_issues_preview_state", None)
            prev_state = None

        if st.button("Load Name Issues", key="name_issues_load_btn"):
            try:
                with st.spinner(f"Loading name issues from '{target_team}' Google Sheet..."):
                    loaded = load_name_issues_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=filter_emp,
                        spreadsheet_id=selected_sid,
                    )
                st.session_state["name_issues_preview_state"] = {
                    "target_key": target_key,
                    "spreadsheet_id": loaded["spreadsheet_id"],
                    "preview": loaded["preview"],
                }
                st.session_state.pop("name_issues_error", None)
                prev_state = st.session_state["name_issues_preview_state"]
            except Exception as error:
                st.session_state.pop("name_issues_preview_state", None)
                st.session_state["name_issues_error"] = f"Preview failed ({type(error).__name__}): {error}"
                st.error(st.session_state["name_issues_error"])
                return

        if prev_state is None:
            st.caption("Click 'Load Name Issues' to inspect broken, blank, or mismatched name cells.")
            return

        preview = prev_state["preview"]
        rows = preview.get("rows", [])
        if not rows:
            st.info("No live name issues found in `team_member` or `master_evaluations` for this selection.")
            return

        st.caption(
            f"Found **{len(rows)}** name cell(s) (**{preview.get('fixable_count', 0)}** with known official names). "
            "Edit **New Name** or toggle **Include** before applying."
        )
        editor_df = pd.DataFrame([
            {
                "Include": bool(str(r.get("expected_value", "")).strip()),
                "Tab": r.get("tab_name", ""),
                "Row": r.get("sheet_row_number", 0),
                "Cell": r.get("cell_a1", ""),
                "Issue Type": r.get("issue_type", ""),
                "Target ID": r.get("target_id", ""),
                "Current Value": r.get("actual_value", ""),
                "New Name": r.get("expected_value", ""),
            }
            for r in rows
        ])
        edited_df = st.data_editor(
            editor_df,
            width="stretch",
            hide_index=True,
            disabled=["Tab", "Row", "Cell", "Issue Type", "Target ID", "Current Value"],
            key=f"name_issues_editor_{preview['fingerprint'][:12]}",
        )

        _DECISION_NEW_NAME = "1. Update master_evaluations / team_member by New Name (this team)"
        _DECISION_CURRENT_NAME = "2. Update other sheets & team_member by Current Name (all teams)"
        decision_mode = st.radio(
            "Resolution Decision",
            options=[_DECISION_NEW_NAME, _DECISION_CURRENT_NAME],
            index=0,
            key="name_issues_decision_mode",
        )

        if decision_mode == _DECISION_NEW_NAME:
            selected_updates = [
                {
                    "cell_a1": str(r["Cell"]).strip(),
                    "new_value": str(r["New Name"] or "").strip(),
                }
                for r in edited_df.to_dict("records")
                if bool(r.get("Include")) and str(r.get("New Name") or "").strip()
            ]
            confirm = st.checkbox(
                f"Confirm updating {len(selected_updates)} selected name cell(s) in '{target_team}'",
                value=False,
                key="name_issues_confirm_chk",
            )
            if st.button(
                "Apply Name Fixes & Re-scan Team",
                type="primary",
                disabled=(not confirm or not selected_updates),
                key="name_issues_apply_btn",
            ):
                try:
                    with st.status(
                        f"Updating {len(selected_updates)} name cell(s) in '{target_team}'...",
                        expanded=True,
                    ) as status_box:
                        outcome = execute_name_issues_resolution(
                            role=role,
                            snapshot=snapshot,
                            team_name=target_team,
                            updates=selected_updates,
                            expected_fingerprint=preview["fingerprint"],
                            employee_id=filter_emp,
                            spreadsheet_id=preview["spreadsheet_id"],
                            progress_callback=status_box.write,
                        )
                        status_box.update(
                            label=f"Finished '{target_team}' name update.",
                            state="complete",
                        )
                except Exception as error:
                    st.session_state["name_issues_error"] = f"Update failed ({type(error).__name__}): {error}"
                    _render_quick_action_error(
                        st.session_state["name_issues_error"],
                        snapshot,
                        target_team,
                        preview["spreadsheet_id"],
                    )
                    return

                st.session_state.pop("name_issues_preview_state", None)
                st.session_state.pop("name_issues_error", None)
                ures = outcome["update"]
                blocked_cnt = int(ures.get("protected_blocked_count", 0) or 0)
                blocked_cells = ures.get("protected_blocked_cells", [])
                blocked_note = (
                    f" ({blocked_cnt} protected formula cell(s) blocked by Google Sheets: {', '.join(blocked_cells[:5])})"
                    if blocked_cnt
                    else ""
                )
                if int(ures.get("updated_count", 0) or 0) == 0 and blocked_cnt > 0:
                    st.session_state["name_issues_warning"] = (
                        f"No cells were updated in `{target_team}` because Google Sheets blocked editing "
                        f"protected formula cell(s): {', '.join(blocked_cells[:5])}. "
                        "Please restore the formula or edit those cells directly in the Google Sheet."
                    )
                    st.rerun()
                elif outcome["status"] == "updated":
                    st.session_state["name_issues_feedback"] = (
                        f"Updated {ures['updated_count']} name cell(s) in `{target_team}` and refreshed team snapshot.{blocked_note}"
                    )
                    if blocked_cnt > 0:
                        st.session_state["name_issues_warning"] = (
                            f"Skipped {blocked_cnt} protected formula cell(s): {', '.join(blocked_cells[:5])}. "
                            "Edit those directly in the Google Sheet."
                        )
                    st.session_state["_select_latest_snapshot"] = True
                    cache_clear_cb()
                    st.rerun()
                else:
                    st.session_state["name_issues_warning"] = (
                        f"Updated {ures['updated_count']} cell(s) in Google Sheets{blocked_note}, "
                        f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                    )
                    st.rerun()
        else:
            target_name_by_id: dict[str, str] = {}
            for r in edited_df.to_dict("records"):
                if not bool(r.get("Include")):
                    continue
                tid = str(r.get("Target ID") or "").strip().upper()
                cur_val = str(r.get("Current Value") or "").strip()
                if (
                    tid
                    and cur_val
                    and cur_val.lower() != "(blank)"
                    and not is_broken_formula_text(cur_val)
                ):
                    target_name_by_id[tid] = cur_val

            if not target_name_by_id:
                st.warning(
                    "Select at least one row with a valid non-blank **Current Value** to propagate across teams."
                )
                return

            mapping_summary = ", ".join(f"`{k}` → **{v}**" for k, v in sorted(target_name_by_id.items()))
            st.caption(f"Target mappings (from **Current Value**): {mapping_summary}")
            prop_key = tuple(sorted(target_name_by_id.items()))
            prop_state = st.session_state.get("name_issues_propagate_state")
            if prop_state and prop_state.get("prop_key") != prop_key:
                st.session_state.pop("name_issues_propagate_state", None)
                prop_state = None

            if st.button("Preview Cross-Team Updates", key="name_issues_propagate_preview_btn"):
                try:
                    with st.status("Scanning team spreadsheets for matching IDs...", expanded=True) as scan_box:
                        loaded_prop = load_cross_team_name_propagation_preview(
                            role=role,
                            snapshot=snapshot,
                            target_name_by_id=target_name_by_id,
                            progress_callback=scan_box.write,
                        )
                        scan_box.update(label="Cross-team scan complete.", state="complete")
                    st.session_state["name_issues_propagate_state"] = {
                        "prop_key": prop_key,
                        "preview": loaded_prop["preview"],
                    }
                    prop_state = st.session_state["name_issues_propagate_state"]
                except Exception as error:
                    st.session_state.pop("name_issues_propagate_state", None)
                    st.error(f"Cross-team preview failed ({type(error).__name__}): {error}")
                    return

            if prop_state is None:
                st.caption(
                    "Click **Preview Cross-Team Updates** to find cells in `team_member` and `master_evaluations` "
                    "across all teams that differ from the selected **Current Value**(s)."
                )
                return

            p_prev = prop_state["preview"]
            p_rows = p_prev.get("rows") or []
            p_errs = p_prev.get("scan_errors") or []
            if p_errs:
                with st.expander(f"Scan Warnings / Skipped Sheets ({len(p_errs)})", expanded=False):
                    st.dataframe(pd.DataFrame(p_errs), width="stretch", hide_index=True)

            if not p_rows:
                st.info(
                    f"No cells across {len(p_prev.get('scanned_teams') or [])} scanned team(s) differ "
                    "from the selected **Current Value**(s)."
                )
                return

            st.caption(
                f"Found **{len(p_rows)}** cell(s) across **{len(p_prev.get('affected_teams') or [])}** team(s)."
            )
            prop_editor_df = pd.DataFrame([
                {
                    "Include": True,
                    "Team": r["team_name"],
                    "Tab": r["tab_name"],
                    "Row": r["sheet_row_number"],
                    "Cell": r["cell_a1"],
                    "Target ID": r["target_id"],
                    "Old Value": r["current_value"],
                    "New Value": r["new_value"],
                    "_spreadsheet_id": r["spreadsheet_id"],
                }
                for r in p_rows
            ])
            edited_prop_df = st.data_editor(
                prop_editor_df.drop(columns=["_spreadsheet_id"]),
                width="stretch",
                hide_index=True,
                disabled=["Team", "Tab", "Row", "Cell", "Target ID", "Old Value", "New Value"],
                key=f"name_issues_prop_editor_{p_prev['fingerprint'][:12]}",
            )
            selected_by_sid: dict[str, list[str]] = {}
            selected_total = 0
            for idx, r_edit in enumerate(edited_prop_df.to_dict("records")):
                if bool(r_edit.get("Include")):
                    sid_val = str(prop_editor_df.iloc[idx]["_spreadsheet_id"])
                    selected_by_sid.setdefault(sid_val, []).append(str(r_edit["Cell"]))
                    selected_total += 1

            prop_confirm = st.checkbox(
                f"Confirm updating {selected_total} cell(s) across {len(selected_by_sid)} team spreadsheet(s)",
                value=False,
                key="name_issues_propagate_confirm_chk",
            )
            if st.button(
                "Apply Cross-Team Name Updates & Re-scan",
                type="primary",
                disabled=(not prop_confirm or selected_total == 0),
                key="name_issues_propagate_apply_btn",
            ):
                try:
                    with st.status(
                        f"Propagating {selected_total} cell update(s) across {len(selected_by_sid)} team(s)...",
                        expanded=True,
                    ) as apply_box:
                        outcome = execute_cross_team_name_propagation(
                            role=role,
                            snapshot=snapshot,
                            target_name_by_id=target_name_by_id,
                            selected_cells_by_sid=selected_by_sid,
                            expected_fingerprint=p_prev["fingerprint"],
                            progress_callback=apply_box.write,
                        )
                        apply_box.update(label="Cross-team name propagation complete.", state="complete")
                except Exception as error:
                    st.error(f"Cross-team update failed ({type(error).__name__}): {error}")
                    return

                st.session_state.pop("name_issues_propagate_state", None)
                st.session_state.pop("name_issues_preview_state", None)
                st.session_state.pop("name_issues_error", None)
                ures = outcome["update"]
                blocked_cnt = int(ures.get("protected_blocked_count", 0) or 0)
                blocked_cells = ures.get("protected_blocked_cells") or []
                blocked_note = (
                    f" ({blocked_cnt} protected cell(s) skipped: {', '.join(blocked_cells[:5])})"
                    if blocked_cnt
                    else ""
                )
                if outcome["status"] == "blocked_by_protection":
                    st.session_state["name_issues_warning"] = (
                        f"No cells were updated because Google Sheets blocked protected cell(s): "
                        f"{', '.join(blocked_cells[:5])}."
                    )
                elif outcome["status"] == "updated":
                    st.session_state["name_issues_feedback"] = (
                        f"Propagated {ures['updated_count']} name cell(s) across "
                        f"{len(ures['updated_teams'])} team(s): {', '.join(ures['updated_teams'])}.{blocked_note}"
                    )
                    if blocked_cnt > 0:
                        st.session_state["name_issues_warning"] = (
                            f"Skipped {blocked_cnt} protected cell(s): {', '.join(blocked_cells[:5])}."
                        )
                    st.session_state["_select_latest_snapshot"] = True
                    cache_clear_cb()
                else:
                    ref_errs = "; ".join(
                        f"{t}: {e}" for t, e in (outcome.get("refresh_errors") or {}).items()
                    )
                    st.session_state["name_issues_warning"] = (
                        f"Updated {ures['updated_count']} cell(s) across {len(ures['updated_teams'])} team(s)"
                        f"{blocked_note}, but snapshot refresh had errors: {ref_errs}"
                    )
                st.rerun()


def _render_register_team_spreadsheet_panel(
    role: str,
    snapshot: dict,
    unreg_issues: pd.DataFrame,
    selected_sid: str = "",
    cache_clear_cb: Callable[[], None] = lambda: None,
) -> None:
    """Admin-only quick action to register an unregistered team spreadsheet & verify its cycle."""
    teams = sorted({
        str(t).strip()
        for t in unreg_issues["Team"].tolist()
        if str(t).strip()
    })
    if not teams:
        return

    with st.expander(
        f"Quick Action: Register Team Spreadsheet & Verify Cycle ({len(teams)})",
        expanded=(len(teams) == 1),
    ):
        fb_msg = st.session_state.pop("reg_team_feedback", None)
        if fb_msg:
            st.success(fb_msg)
        warn_msg = st.session_state.pop("reg_team_warning", None)
        if warn_msg:
            st.warning(warn_msg)

        st.caption(
            "Adds the discovered team spreadsheet to `config/team_spreadsheets.json` and optionally "
            "verifies its evaluation year/round in `config/spreadsheet_cycles.json`, then re-scans the team."
        )
        target_team = st.selectbox(
            "Team to Register",
            options=teams,
            index=0,
            key="reg_team_select",
        )
        team_issue_rows = unreg_issues[unreg_issues["Team"].astype(str).str.strip() == target_team]
        detected_sid = str(selected_sid or "").strip()
        if not detected_sid:
            for r in team_issue_rows.to_dict("records"):
                if str(r.get("Issue Type", "")).strip() == "UNREGISTERED_TEAM_SPREADSHEET":
                    cand = str(r.get("Actual Value", "") or "").strip()
                    if cand:
                        detected_sid = cand
                        break
        if not detected_sid:
            try:
                detected_sid = _qa_svc.resolve_team_spreadsheet_id(snapshot, target_team)
            except Exception:
                detected_sid = ""

        eval_year = str(
            (snapshot.get("summary") or {}).get("Evaluation Year") or DEFAULT_EVALUATION_YEAR
        ).strip()
        eval_round = int(
            str((snapshot.get("summary") or {}).get("Evaluation Round") or DEFAULT_EVALUATION_ROUND).strip()
        )
        st.caption(f"Spreadsheet ID: `{detected_sid or '(resolved from tracker)'}`")
        verify_cycle = st.checkbox(
            f"Also verify evaluation cycle (Year {eval_year} Round {eval_round}) in `spreadsheet_cycles.json`",
            value=True,
            key="reg_team_verify_cycle_chk",
        )
        confirm = st.checkbox(
            f"Confirm registering `{target_team}` and re-scanning its snapshot",
            value=False,
            key="reg_team_confirm_chk",
        )
        if st.button(
            "Register Team & Re-scan",
            type="primary",
            disabled=(not confirm),
            key="reg_team_apply_btn",
        ):
            try:
                with st.spinner(f"Registering '{target_team}' and re-scanning..."):
                    outcome = execute_register_unregistered_team(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        spreadsheet_id=detected_sid,
                        evaluation_year=eval_year,
                        evaluation_round=eval_round,
                        verify_cycle=bool(verify_cycle),
                    )
            except Exception as exc:
                st.error(f"Registration failed ({type(exc).__name__}): {exc}")
                return

            if outcome["status"] == "registered":
                st.session_state["reg_team_feedback"] = (
                    f"Registered `{target_team}` (`{outcome['register']['spreadsheet_id']}`)"
                    + (
                        f" and verified {eval_year} R{eval_round}"
                        if outcome["register"]["cycle_verified"]
                        else ""
                    )
                    + "; team snapshot refreshed."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
            else:
                st.session_state["reg_team_warning"] = (
                    f"Registered `{target_team}`, but re-scan failed: {outcome.get('refresh_error')}."
                )
            st.rerun()


def _render_duplicate_evaluator_pair_resolution_panel(
    role: str,
    snapshot: dict,
    dup_pair_issues: pd.DataFrame,
    selected_sid: str = "",
    cache_clear_cb: Callable[[], None] = lambda: None,
) -> None:
    """Admin-only quick resolution panel for DUPLICATE_EVALUATOR_PAIR issues."""
    teams = sorted({
        str(t).strip()
        for t in dup_pair_issues["Team"].tolist()
        if str(t).strip()
    })
    if not teams:
        return

    with st.expander(
        "Quick Action: Resolve Duplicate Evaluator Pairs (Cross-Role)",
        expanded=(len(teams) == 1),
    ):
        feedback_msg = st.session_state.pop("dup_pair_feedback", None)
        if feedback_msg:
            st.success(feedback_msg)
        warning_msg = st.session_state.pop("dup_pair_warning", None)
        if warning_msg:
            st.warning(warning_msg)
        last_err = st.session_state.get("dup_pair_error")
        if last_err:
            _render_quick_action_error(last_err, snapshot, teams[0], selected_sid)

        c1, c2 = st.columns([1.4, 1.4])
        target_team = c1.selectbox(
            "Team",
            options=teams,
            index=0,
            key="dup_pair_team_select",
        )
        team_emps = sorted({
            str(r.get("Employee ID", "")).strip()
            for r in dup_pair_issues.to_dict("records")
            if str(r.get("Team", "")).strip() == target_team and str(r.get("Employee ID", "")).strip()
        })
        emp_choice = c2.selectbox(
            "Employee ID Filter (Optional)",
            options=["All Employees (Team Batch)"] + team_emps,
            index=0,
            key="dup_pair_emp_select",
        )
        filter_emp = None if emp_choice == "All Employees (Team Batch)" else emp_choice

        target_key = (
            target_team,
            filter_emp or "",
            str(selected_sid or "").strip(),
            str(snapshot.get("run_id", "")),
        )
        prev_state = st.session_state.get("dup_pair_preview_state")
        if prev_state and prev_state.get("target_key") != target_key:
            st.session_state.pop("dup_pair_preview_state", None)
            prev_state = None

        if st.button("Load Conflicting Evaluator Pairs", key="dup_pair_load_btn"):
            try:
                with st.spinner(f"Loading conflicting evaluator pairs from '{target_team}'..."):
                    loaded = load_duplicate_evaluator_pair_preview(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        employee_id=filter_emp,
                        spreadsheet_id=selected_sid,
                    )
                st.session_state["dup_pair_preview_state"] = {
                    "target_key": target_key,
                    "spreadsheet_id": loaded["spreadsheet_id"],
                    "preview": loaded["preview"],
                }
                st.session_state.pop("dup_pair_error", None)
                prev_state = st.session_state["dup_pair_preview_state"]
            except Exception as error:
                st.session_state.pop("dup_pair_preview_state", None)
                st.session_state["dup_pair_error"] = f"Preview failed ({type(error).__name__}): {error}"
                st.error(st.session_state["dup_pair_error"])
                return

        if prev_state is None:
            st.caption("Click 'Load Conflicting Evaluator Pairs' to review rows where the same evaluator appears under multiple roles.")
            return

        preview = prev_state["preview"]
        rows = preview.get("rows", [])
        if not rows:
            st.info("No conflicting cross-role evaluator pairs found in `master_evaluations` for this selection.")
            return

        st.caption(
            f"Found **{preview.get('conflict_group_count', 0)}** conflicting pair(s) across **{len(rows)}** row(s). "
            "Rows without `team_member.user_supervisor_id` proof are pre-selected—delete the extra conflicting row(s) or change selected to **Peer**."
        )
        editor_df = pd.DataFrame([
            {
                "Select": bool(r.get("recommended_delete", False)),
                "Sheet Row": int(r["sheet_row_number"]),
                "employee_user_id": r.get("employee_user_id", ""),
                "employee_name": r.get("employee_name", ""),
                "employee_team": r.get("employee_team", ""),
                "evaluator_user_id": r.get("evaluator_user_id", ""),
                "evaluator_name": r.get("evaluator_name", ""),
                "evaluator_team": r.get("evaluator_team", ""),
                "relationship_type": r.get("relationship_type", ""),
                "team_member.supervisor_id Proof": r.get("supervisor_proof", ""),
                "year": r.get("year", ""),
            }
            for r in rows
        ])
        edited_df = st.data_editor(
            editor_df,
            width="stretch",
            hide_index=True,
            disabled=[
                "Sheet Row",
                "employee_user_id",
                "employee_name",
                "employee_team",
                "evaluator_user_id",
                "evaluator_name",
                "evaluator_team",
                "relationship_type",
                "team_member.supervisor_id Proof",
                "year",
            ],
            key=f"dup_pair_editor_{preview['fingerprint'][:12]}",
        )
        selected_rows = [
            int(r["Sheet Row"])
            for r in edited_df.to_dict("records")
            if bool(r.get("Select"))
        ]
        confirm = st.checkbox(
            f"Confirm action on {len(selected_rows)} selected conflicting row(s) in '{target_team}'",
            value=False,
            key="dup_pair_confirm_chk",
        )
        btn_c1, btn_c2 = st.columns(2)
        if btn_c1.button(
            "Delete Selected Rows & Re-scan Team",
            type="primary",
            disabled=(not confirm or not selected_rows),
            key="dup_pair_apply_btn",
        ):
            try:
                with st.spinner(f"Deleting {len(selected_rows)} row(s) in '{target_team}'..."):
                    outcome = execute_duplicate_evaluator_pair_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        row_numbers=selected_rows,
                        expected_fingerprint=preview["fingerprint"],
                        action="delete",
                        employee_id=filter_emp,
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["dup_pair_error"] = f"Delete failed ({type(error).__name__}): {error}"
                _render_quick_action_error(
                    st.session_state["dup_pair_error"],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop("dup_pair_preview_state", None)
            st.session_state.pop("dup_pair_error", None)
            dres = outcome["deletion"]
            if outcome["status"] == "deleted":
                st.session_state["dup_pair_feedback"] = (
                    f"Deleted {dres['deleted_count']} conflicting row(s) in `{target_team}` and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["dup_pair_warning"] = (
                    f"Deleted {dres['deleted_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()

        if btn_c2.button(
            "Change Selected to Peer & Re-scan Team",
            disabled=(not confirm or not selected_rows),
            key="dup_pair_to_peer_btn",
        ):
            try:
                with st.spinner(f"Changing {len(selected_rows)} row(s) to Peer in '{target_team}'..."):
                    outcome = execute_duplicate_evaluator_pair_resolution(
                        role=role,
                        snapshot=snapshot,
                        team_name=target_team,
                        row_numbers=selected_rows,
                        expected_fingerprint=preview["fingerprint"],
                        action="change_to_peer",
                        employee_id=filter_emp,
                        spreadsheet_id=preview["spreadsheet_id"],
                    )
            except Exception as error:
                st.session_state["dup_pair_error"] = f"Update failed ({type(error).__name__}): {error}"
                _render_quick_action_error(
                    st.session_state["dup_pair_error"],
                    snapshot,
                    target_team,
                    preview["spreadsheet_id"],
                )
                return

            st.session_state.pop("dup_pair_preview_state", None)
            st.session_state.pop("dup_pair_error", None)
            ures = outcome["update"]
            if outcome["status"] == "updated":
                st.session_state["dup_pair_feedback"] = (
                    f"Changed {ures['updated_count']} row(s) to Peer in `{target_team}` and refreshed team snapshot."
                )
                st.session_state["_select_latest_snapshot"] = True
                cache_clear_cb()
                st.rerun()
            else:
                st.session_state["dup_pair_warning"] = (
                    f"Updated {ures['updated_count']} row(s) in Google Sheets, "
                    f"but refreshing `{target_team}` failed: {outcome['refresh_error']}."
                )
                st.rerun()



