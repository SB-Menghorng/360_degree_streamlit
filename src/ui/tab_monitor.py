"""Tab 3: Refresh & Validate Team Progress presentation module."""

from typing import Callable

import pandas as pd
import streamlit as st

from src.collection_monitoring import publish_monitoring_reports_to_sheets
from src.config import (
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    MIN_PEER_COUNT,
    MONITORING_WORKSHEET_NAMES,
)
from src.monitoring_dashboard import (
    SnapshotPersistenceError,
    TeamRescanError,
    filter_issue_details,
    filter_member_progress,
    filter_project_tracker,
    rescan_single_team_into_snapshot,
    run_live_monitoring_scan,
)
from src.sheets_client import (
    delete_duplicate_team_member_rows,
    fill_missing_evaluation_year_cells,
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
    """Resolve unique Spreadsheet ID for a team from snapshot Project_Tracker."""
    clean_sid = str(spreadsheet_id).strip()
    if clean_sid:
        return clean_sid

    clean_team = str(team_name).strip()
    df_tracker = snapshot.get("reports", {}).get("project_tracker", pd.DataFrame())
    if not df_tracker.empty and "Team Name" in df_tracker.columns and "Spreadsheet ID" in df_tracker.columns:
        matched = df_tracker[df_tracker["Team Name"].astype(str).str.strip() == clean_team]
        sids = [str(s).strip() for s in matched["Spreadsheet ID"].tolist() if str(s).strip()]
        if len(set(sids)) > 1:
            raise ValueError(
                f"Multiple Spreadsheet IDs found for team '{clean_team}'; select the team row first."
            )
        if sids:
            return sids[0]

    raise ValueError(f"Could not find Spreadsheet ID for team '{clean_team}'.")


def load_duplicate_roster_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str,
    spreadsheet_id: str = "",
    gc=None,
) -> dict:
    """Admin-authorized preview of duplicate team_member rows in Google Sheets."""
    require_admin(role, "Preview Duplicate Roster ID")
    if snapshot is None:
        raise ValueError("No monitoring snapshot is loaded.")
    resolved_sid = _resolve_team_spreadsheet_id(snapshot, team_name, spreadsheet_id)
    client = gc or get_authenticated_gspread_client()
    preview = find_duplicate_team_member_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
    )
    return {
        "team_name": str(team_name).strip(),
        "spreadsheet_id": resolved_sid,
        "preview": preview,
    }


def execute_duplicate_roster_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str,
    keep_row_number: int,
    delete_row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    spreadsheet_id: str = "",
    gc=None,
) -> dict:
    """Execute Admin-authorized duplicate deletion and single-team snapshot refresh."""
    require_admin(role, "Resolve Duplicate Roster ID")
    if snapshot is None:
        raise ValueError("No monitoring snapshot is loaded.")

    resolved_sid = _resolve_team_spreadsheet_id(snapshot, team_name, spreadsheet_id)
    client = gc or get_authenticated_gspread_client()

    deletion_result = delete_duplicate_team_member_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
        keep_row_number=keep_row_number,
        delete_row_numbers=delete_row_numbers,
        expected_fingerprint=expected_fingerprint,
    )

    try:
        rescan_result = rescan_single_team_into_snapshot(
            snapshot=snapshot,
            team_name=str(team_name).strip(),
            spreadsheet_id=resolved_sid,
            gc=client,
        )
    except SnapshotPersistenceError as error:
        return {
            "status": "deleted_but_persistence_failed",
            "deletion": deletion_result,
            "refresh_error": str(error),
            "snapshot": error.updated_snapshot,
        }
    except (TeamRescanError, Exception) as error:
        return {
            "status": "deleted_but_refresh_failed",
            "deletion": deletion_result,
            "refresh_error": str(error),
            "snapshot": None,
        }

    return {
        "status": "resolved",
        "deletion": deletion_result,
        "rescan": rescan_result,
        "snapshot": rescan_result["snapshot"],
    }


def load_missing_year_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
) -> dict:
    """Admin-authorized preview of master_evaluations rows with a blank 'year' cell."""
    require_admin(role, "Preview Missing Evaluation Year")
    if snapshot is None:
        raise ValueError("No monitoring snapshot is loaded.")
    resolved_sid = _resolve_team_spreadsheet_id(snapshot, team_name, spreadsheet_id)
    client = gc or get_authenticated_gspread_client()
    preview = find_missing_evaluation_year_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
    )
    return {
        "team_name": str(team_name).strip(),
        "spreadsheet_id": resolved_sid,
        "preview": preview,
    }


def execute_missing_year_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    target_year: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
) -> dict:
    """Execute Admin-authorized batch year fill and single-team snapshot refresh."""
    require_admin(role, "Fill Missing Evaluation Year")
    if snapshot is None:
        raise ValueError("No monitoring snapshot is loaded.")

    resolved_sid = _resolve_team_spreadsheet_id(snapshot, team_name, spreadsheet_id)
    client = gc or get_authenticated_gspread_client()

    update_result = fill_missing_evaluation_year_cells(
        gc=client,
        spreadsheet_id=resolved_sid,
        target_year=target_year,
        row_numbers=row_numbers,
        expected_fingerprint=expected_fingerprint,
        employee_id=employee_id,
    )

    try:
        rescan_result = rescan_single_team_into_snapshot(
            snapshot=snapshot,
            team_name=str(team_name).strip(),
            spreadsheet_id=resolved_sid,
            gc=client,
        )
    except SnapshotPersistenceError as error:
        return {
            "status": "updated_but_persistence_failed",
            "update": update_result,
            "refresh_error": str(error),
            "snapshot": error.updated_snapshot,
        }
    except (TeamRescanError, Exception) as error:
        return {
            "status": "updated_but_refresh_failed",
            "update": update_result,
            "refresh_error": str(error),
            "snapshot": None,
        }

    return {
        "status": "updated",
        "update": update_result,
        "rescan": rescan_result,
        "snapshot": rescan_result["snapshot"],
    }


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


def _run_inline_live_scan(
    role: str,
    min_peer: int,
    on_cache_clear: Callable[[], None],
) -> None:
    require_admin(role, "Run Live Google Drive Scan")
    with st.status("Running live Google Drive scan...", expanded=True) as status_box:
        progress_bar = st.progress(0.0, text="Authenticating and discovering team spreadsheets...")
        current_label = st.empty()

        def _on_progress(current: int, total: int, team_name: str) -> None:
            frac = current / max(total, 1)
            msg = f"Completed {current}/{total} team(s) • Current: {team_name}"
            progress_bar.progress(frac, text=msg)
            current_label.caption(msg)

        try:
            scan_out = run_live_monitoring_scan(
                progress_callback=_on_progress,
                evaluation_year=DEFAULT_EVALUATION_YEAR,
                evaluation_round=DEFAULT_EVALUATION_ROUND,
                min_peer_count=int(min_peer),
            )
            res = scan_out["monitoring_result"]
            summary = res.get("summary", {})
            total_teams = summary.get("Total Discovered Teams", "0")
            ok_teams = summary.get("Successfully Inspected Teams", "0")
            failed_teams = summary.get("Failed Teams", "0")
            progress_bar.progress(1.0, text=f"Finished {ok_teams}/{total_teams} teams ({failed_teams} failed)")
            st.session_state["last_scan_feedback"] = (
                f"Live scan `{res['run_id']}` saved: {ok_teams}/{total_teams} teams inspected, "
                f"{failed_teams} failed, {summary.get('Total Issues', 0)} issues."
            )
            st.session_state.pop("last_scan_error", None)
            on_cache_clear()
            status_box.update(
                label=f"Live scan complete ({ok_teams}/{total_teams} teams, {failed_teams} failed)",
                state="complete",
                expanded=False,
            )
            st.rerun()
        except Exception as error:
            err_msg = f"Live scan failed ({type(error).__name__}): {error}"
            st.session_state["last_scan_error"] = err_msg
            status_box.update(label="Live Google Drive scan failed", state="error", expanded=True)
            st.error(err_msg)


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
                st.dataframe(filtered_issues, width="stretch", hide_index=True)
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
        col_hdr, col_cfg, col_scan, col_pub = st.columns([2.8, 0.9, 1.3, 1.2])
        with col_hdr:
            render_section_header("Team Progress Overview", subtitle=subtitle)
        with col_cfg:
            with st.popover("Scan Settings"):
                min_peer = st.number_input(
                    "Min Peers (0 Direct Reports)",
                    min_value=1,
                    max_value=15,
                    value=int(MIN_PEER_COUNT),
                    step=1,
                    key="admin_min_peer_input",
                )
        with col_scan:
            scan_clicked = st.button(
                "Run Live Google Drive Scan",
                type="primary",
                width="stretch",
                key="live_scan_btn",
            )
        with col_pub:
            publish_clicked = st.button(
                "Publish to Google Sheets",
                disabled=(snapshot is None or not report_id),
                width="stretch",
                key="publish_sheets_btn",
            )

        if scan_clicked:
            _run_inline_live_scan(role, int(min_peer), cache_clear_cb)
        if publish_clicked and snapshot is not None:
            _open_publish_dialog(role, snapshot, report_id, cache_clear_cb)
    else:
        render_section_header("Team Progress Overview", subtitle=subtitle)

    if st.session_state.get("last_scan_feedback"):
        st.success(st.session_state["last_scan_feedback"])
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

    total_teams = int(summary.get("Total Discovered Teams", 0) or 0)
    teams_completed = int(summary.get("Teams Completed", 0) or 0)
    working_members = int(summary.get("Total Expected Working Members", 0) or 0)
    completed_members = int(summary.get("Completed Members", 0) or 0)
    in_progress_members = int(summary.get("In Progress Members", 0) or 0)
    not_started_members = int(summary.get("Not Started Members", 0) or 0)
    total_issues = int(summary.get("Total Issues", 0) or 0)
    completed_pct = (completed_members / working_members * 100.0) if working_members else 0.0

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

    reports = snapshot["reports"]
    df_tracker_raw = reports["project_tracker"]
    df_tracker_display = snapshot["project_tracker_display"]
    df_members = reports["member_progress"]
    df_issues = reports["issue_details"]
    df_sync = reports["team_member_sync"]
    df_history = snapshot["run_history_all"]

    with st.container(border=True):
        st.subheader("Team Progress")
        preset_choice = st.pills(
            "Quick Filter",
            options=TRACKER_PRESET_OPTIONS,
            default="All",
            selection_mode="single",
            key="tracker_preset_pill",
        )
        f1, f2, f3 = st.columns([1.2, 1.4, 0.8])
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
            st.session_state["dup_roster_confirm_delete"] = False
            prev_state = None

        if st.button("Load Duplicate Rows", key="dup_roster_load_btn"):
            try:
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
                st.session_state["dup_roster_confirm_delete"] = False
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
            key="dup_roster_confirm_delete",
        )

        if st.button(
            "Delete Duplicate Row(s) & Refresh Team",
            type="primary",
            disabled=not confirmed,
            key="dup_roster_delete_btn",
        ):
            try:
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
                st.error(st.session_state["last_dup_resolution_error"])
                return

            st.session_state.pop("dup_roster_preview_state", None)
            st.session_state["dup_roster_confirm_delete"] = False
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
            st.session_state["missing_year_confirm_update"] = False
            prev_state = None

        if st.button("Load Missing Year Rows", key="missing_year_load_btn"):
            try:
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
                st.session_state["missing_year_confirm_update"] = False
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
                st.error(st.session_state["last_year_resolution_error"])
                return

            st.session_state.pop("missing_year_preview_state", None)
            st.session_state["missing_year_confirm_update"] = False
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
