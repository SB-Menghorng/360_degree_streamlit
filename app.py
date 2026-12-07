"""KFP 360-Degree Collection Monitoring Streamlit Dashboard."""

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd
import streamlit as st

from src.collection_monitoring import publish_monitoring_reports_to_sheets
from src.config import (
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    MIN_PEER_COUNT,
    MONITORING_REPORTS_DIR,
    REPORT_SPREADSHEET_ID,
)
from src.monitoring_dashboard import (
    filter_issue_details,
    filter_member_progress,
    filter_project_tracker,
    get_dashboard_setting,
    list_monitoring_runs,
    load_monitoring_snapshot,
    load_monitoring_snapshot_from_sheets,
    read_dashboard_passwords,
    run_live_monitoring_scan,
    verify_access_password,
)

st.set_page_config(
    page_title="KFP 360° Collection Monitoring",
    page_icon="📊",
    layout="wide",
)


@st.cache_data(ttl=300)
def _cached_load_snapshot(summary_path_str: str | None) -> dict | None:
    path = Path(summary_path_str) if summary_path_str else None
    return load_monitoring_snapshot(summary_path=path, reports_dir=MONITORING_REPORTS_DIR)


@st.cache_data(ttl=300)
def _cached_load_sheets_snapshot(report_id: str) -> dict | None:
    return load_monitoring_snapshot_from_sheets(report_spreadsheet_id=report_id)


def _render_auth_gate(viewer_pw: str, admin_pw: str) -> str:
    if not viewer_pw and not admin_pw:
        st.title("KFP 360° Collection Monitoring")
        st.error(
            "Dashboard is locked because STREAMLIT_VIEWER_PASSWORD / "
            "STREAMLIT_ADMIN_PASSWORD are empty in .env. Please configure .env on the host PC."
        )
        st.stop()

    role = st.session_state.get("auth_role")
    if role in ("viewer", "admin"):
        return role

    st.title("KFP 360° Collection Monitoring")
    st.caption("Sign in with your Viewer or Admin password to view evaluation progress.")
    with st.form("login_form"):
        entered = st.text_input("Access Password", type="password", key="login_password")
        submitted = st.form_submit_button("Sign In")
        if submitted:
            matched_role = verify_access_password(entered, viewer_pw, admin_pw)
            if matched_role:
                st.session_state["auth_role"] = matched_role
                st.rerun()
            else:
                st.error("Invalid password.")
    st.stop()


def _main() -> None:
    viewer_pw, admin_pw = read_dashboard_passwords()
    role = _render_auth_gate(viewer_pw, admin_pw)

    st.title("KFP 360° Collection Monitoring")

    report_id = get_dashboard_setting("REPORT_SPREADSHEET_ID", REPORT_SPREADSHEET_ID)
    runs = list_monitoring_runs(MONITORING_REPORTS_DIR)
    selected_summary_path: Path | None = runs[0]["summary_path"] if runs else None

    with st.sidebar:
        st.subheader("Access")
        if role == "admin":
            st.success("Role: ADMIN")
        else:
            st.info("Role: VIEWER (Read-Only)")

        if st.button("Sign Out", key="sign_out_btn"):
            st.session_state.clear()
            st.rerun()

        if role == "viewer" and admin_pw:
            with st.expander("Unlock Admin Controls"):
                with st.form("admin_unlock_form"):
                    admin_entry = st.text_input(
                        "Admin Password", type="password", key="admin_unlock_password"
                    )
                    if st.form_submit_button("Unlock Admin"):
                        if verify_access_password(admin_entry, "", admin_pw) == "admin":
                            st.session_state["auth_role"] = "admin"
                            st.rerun()
                        else:
                            st.error("Invalid admin password.")

        st.divider()
        st.subheader("Snapshot")
        if runs:
            selected_label = st.selectbox(
                "Saved Monitoring Run",
                options=[r["label"] for r in runs],
                index=0,
                key="snapshot_selector",
            )
            for r in runs:
                if r["label"] == selected_label:
                    selected_summary_path = r["summary_path"]
                    break
        elif report_id:
            st.caption("Cloud mode: loading latest published snapshot from Google Sheets.")
        else:
            st.caption("No saved snapshots found.")

        if st.button("Refresh Data", key="refresh_disk_btn"):
            _cached_load_snapshot.clear()
            _cached_load_sheets_snapshot.clear()
            st.rerun()

        snapshot = (
            _cached_load_snapshot(str(selected_summary_path))
            if selected_summary_path
            else (_cached_load_sheets_snapshot(report_id) if report_id else None)
        )

        if role == "admin":
            st.divider()
            st.subheader("Admin Controls")
            min_peer = st.number_input(
                "Min Peers (0 Direct Reports)",
                min_value=1,
                max_value=15,
                value=int(MIN_PEER_COUNT),
                step=1,
                key="admin_min_peer_input",
            )
            if st.button("Run Live Google Drive Scan", type="primary", key="live_scan_btn"):
                progress_bar = st.progress(0.0, text="Discovering team spreadsheets...")

                def _on_progress(current: int, total: int, team_name: str) -> None:
                    frac = current / max(total, 1)
                    progress_bar.progress(
                        frac, text=f"Reading {current}/{total}: {team_name}"
                    )

                with st.spinner("Scanning Google Drive spreadsheets..."):
                    scan_out = run_live_monitoring_scan(
                        progress_callback=_on_progress,
                        evaluation_year=DEFAULT_EVALUATION_YEAR,
                        evaluation_round=DEFAULT_EVALUATION_ROUND,
                        min_peer_count=int(min_peer),
                    )
                progress_bar.progress(1.0, text="Scan complete!")
                _cached_load_snapshot.clear()
                _cached_load_sheets_snapshot.clear()
                st.success(
                    f"Saved live snapshot: {scan_out['monitoring_result']['run_id']}"
                )
                st.rerun()

            if snapshot is not None:
                st.markdown("#### Google Sheets Publish")
                confirm_publish = st.checkbox(
                    "Confirm overwrite of monitoring snapshot tabs in KFP_360_Evaluation_Audit_Reports",
                    value=False,
                    key="confirm_sheets_publish",
                )
                if st.button("Publish to Google Sheets", key="publish_sheets_btn"):
                    if not confirm_publish:
                        st.warning("Please check the confirmation box first.")
                    elif not report_id:
                        st.error("REPORT_SPREADSHEET_ID is not configured in .env or Secrets.")
                    else:
                        with st.spinner("Publishing monitoring tabs to Google Sheets..."):
                            pub_result = publish_monitoring_reports_to_sheets(
                                monitoring_result={
                                    "run_id": snapshot["run_id"],
                                    "reports": snapshot["reports"],
                                },
                                report_spreadsheet_id=report_id,
                                enable_sheets_upload=True,
                            )
                        _cached_load_sheets_snapshot.clear()
                        st.success(
                            f"Publish status: {pub_result.get('status')} (Run ID: {snapshot['run_id']})"
                        )

    if snapshot is None:
        st.info(
            "No local monitoring snapshot found yet. Run Notebook 03 or sign in as Admin "
            "and click 'Run Live Google Drive Scan' in the sidebar."
        )
        return

    summary = snapshot["summary"]
    st.caption(
        f"Run ID: `{snapshot['run_id']}` | Timestamp: `{snapshot['execution_timestamp']}` | "
        f"Year: `{snapshot['evaluation_year']}` | Round: `{snapshot['evaluation_round']}`"
    )

    total_teams = int(summary.get("Total Discovered Teams", 0) or 0)
    teams_completed = int(summary.get("Teams Completed", 0) or 0)
    working_members = int(summary.get("Total Expected Working Members", 0) or 0)
    completed_members = int(summary.get("Completed Members", 0) or 0)
    in_progress_members = int(summary.get("In Progress Members", 0) or 0)
    not_started_members = int(summary.get("Not Started Members", 0) or 0)
    total_issues = int(summary.get("Total Issues", 0) or 0)
    completed_pct = (completed_members / working_members * 100.0) if working_members else 0.0

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Teams Completed", f"{teams_completed} / {total_teams}")
    c2.metric("Working Members", f"{working_members:,}")
    c3.metric("Completed Members", f"{completed_members:,}", f"{completed_pct:.1f}%")
    c4.metric("In Progress", f"{in_progress_members:,}")
    c5.metric("Not Started", f"{not_started_members:,}")
    c6.metric("Open Issues", f"{total_issues:,}")

    reports = snapshot["reports"]
    df_tracker_raw = reports["project_tracker"]
    df_tracker_display = snapshot["project_tracker_display"]
    df_members = reports["member_progress"]
    df_issues = reports["issue_details"]
    df_sync = reports["team_member_sync"]
    df_history = snapshot["run_history_all"]

    tab1, tab2, tab3, tab4, tab5 = st.tabs([
        "Team Progress",
        "Member Progress",
        "Issue Details",
        "Team Member Sync",
        "Run History",
    ])

    with tab1:
        f1, f2 = st.columns([1, 1])
        status_opts = sorted(
            [s for s in df_tracker_display["Team Progress Status"].unique() if s]
        ) if not df_tracker_display.empty else []
        sel_team_statuses = f1.multiselect(
            "Team Progress Status", options=status_opts, default=[], key="tracker_status_filter"
        )
        team_search = f2.text_input(
            "Search Team Name / Issue Summary", value="", key="tracker_search"
        )
        filtered_tracker = filter_project_tracker(
            df_tracker_display, statuses=sel_team_statuses, search_query=team_search
        )
        st.dataframe(
            filtered_tracker,
            width="stretch",
            hide_index=True,
            column_config={
                "Progress (%)": st.column_config.ProgressColumn(
                    "Progress (%)", min_value=0, max_value=100, format="%.1f%%"
                ),
                "Spreadsheet URL": st.column_config.LinkColumn(
                    "Spreadsheet URL", display_text="Open Sheet"
                ),
            },
        )
        st.download_button(
            "Download Project_Tracker CSV",
            data=df_tracker_raw.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"project_tracker_{snapshot['run_id']}.csv",
            mime="text/csv",
            key="dl_tracker",
        )

    with tab2:
        m1, m2, m3, m4 = st.columns(4)
        team_opts = sorted([t for t in df_members["Team"].unique() if t]) if not df_members.empty else []
        overall_opts = (
            sorted([s for s in df_members["Overall Member Status"].unique() if s])
            if not df_members.empty
            else []
        )
        emp_opts = (
            sorted([s for s in df_members["Employment Status"].unique() if s])
            if not df_members.empty
            else []
        )
        sel_m_teams = m1.multiselect("Team", options=team_opts, default=[], key="member_team_filter")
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
            df_members,
            teams=sel_m_teams,
            overall_statuses=sel_m_status,
            employment_statuses=sel_m_emp,
            search_query=member_search,
        )
        st.dataframe(filtered_members, width="stretch", hide_index=True)
        st.download_button(
            "Download Filtered Member_Progress CSV",
            data=filtered_members.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"member_progress_{snapshot['run_id']}.csv",
            mime="text/csv",
            key="dl_members",
        )

    with tab3:
        if not df_issues.empty and "Issue Type" in df_issues.columns:
            counts_df = (
                df_issues["Issue Type"]
                .value_counts()
                .rename_axis("Issue Type")
                .reset_index(name="Count")
            )
            st.caption("Issue Type Breakdown")
            st.dataframe(counts_df, width="stretch", hide_index=True)

        i1, i2, i3 = st.columns(3)
        iss_team_opts = sorted([t for t in df_issues["Team"].unique() if t]) if not df_issues.empty else []
        iss_type_opts = (
            sorted([t for t in df_issues["Issue Type"].unique() if t])
            if not df_issues.empty
            else []
        )
        sel_i_teams = i1.multiselect("Team", options=iss_team_opts, default=[], key="issue_team_filter")
        sel_i_types = i2.multiselect(
            "Issue Type", options=iss_type_opts, default=[], key="issue_type_filter"
        )
        issue_search = i3.text_input(
            "Search Employee ID / Description", value="", key="issue_search"
        )
        filtered_issues = filter_issue_details(
            df_issues,
            teams=sel_i_teams,
            issue_types=sel_i_types,
            search_query=issue_search,
        )
        st.dataframe(filtered_issues, width="stretch", hide_index=True)
        st.download_button(
            "Download Filtered Issue_Details CSV",
            data=filtered_issues.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"issue_details_{snapshot['run_id']}.csv",
            mime="text/csv",
            key="dl_issues",
        )

    with tab4:
        st.dataframe(df_sync, width="stretch", hide_index=True)
        st.download_button(
            "Download Team_Member_Sync CSV",
            data=df_sync.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"team_member_sync_{snapshot['run_id']}.csv",
            mime="text/csv",
            key="dl_sync",
        )

    with tab5:
        st.dataframe(df_history, width="stretch", hide_index=True)
        st.download_button(
            "Download Monitoring_Run_History CSV",
            data=df_history.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"monitoring_run_history_{snapshot['run_id']}.csv",
            mime="text/csv",
            key="dl_history",
        )


_main()
