"""KFP 360-Degree Evaluation Management & Monitoring Dashboard."""

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import streamlit as st

from src.config import (
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    MONITORING_REPORTS_DIR,
    REPORT_SPREADSHEET_ID,
)
from src.monitoring_dashboard import (
    get_dashboard_setting,
    list_monitoring_runs,
    load_monitoring_snapshot,
    load_monitoring_snapshot_from_sheets,
    read_dashboard_passwords,
    verify_access_password,
)
from src.ui.components import (
    is_admin_role,
    render_auth_gate,
    render_kpi_strip,
    render_pipeline_stepper,
    render_readonly_notice,
    render_section_header,
)
from src.ui.page_collect import render_collect_page
from src.ui.page_export import render_export_page
from src.ui.page_home import render_home_page
from src.ui.page_overview import render_overview_page
from src.ui.page_processing import render_processing_page
from src.ui.theme import inject_global_styles, stage_status_icon
from src.workflow_state import (
    NAV_SECTIONS,
    clear_local_session_snapshot,
    compute_workflow_stage_statuses,
    init_workflow_state,
    navigate_to_section,
    restore_local_session_snapshot,
    save_local_session_snapshot,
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


def _clear_snapshot_caches() -> None:
    _cached_load_snapshot.clear()
    _cached_load_sheets_snapshot.clear()


def _render_viewer_readonly_section(section: str, snapshot: dict | None) -> None:
    """Render a read-only summary for Viewer users on Admin-actionable workflow sections."""
    summary = compute_workflow_stage_statuses(snapshot)
    stage_info = summary["stages"][section]
    render_section_header(
        section,
        subtitle=stage_info["detail"],
        badge_status=stage_info["status"],
    )
    render_readonly_notice(section)

    df_users = st.session_state.get("tab2_df_users")
    df_collected = st.session_state.get("tab2_df_collected")
    val_rec = st.session_state.get("tab2_val_rec")
    render_kpi_strip([
        {"label": "Stage Status", "value": stage_info["status"]},
        {"label": "Standardized Users", "value": len(df_users) if df_users is not None else 0},
        {"label": "Staged Collection Rows", "value": len(df_collected) if df_collected is not None else 0},
        {
            "label": "Validation State",
            "value": "Ready" if val_rec is not None else "Not Run",
        },
    ])


def _main() -> None:
    viewer_pw, admin_pw = read_dashboard_passwords()
    role = render_auth_gate(viewer_pw, admin_pw)
    init_workflow_state()
    inject_global_styles()
    if is_admin_role(role) and restore_local_session_snapshot(role=role):
        st.toast("Restored your previous session data from local cache.")

    report_id = get_dashboard_setting("REPORT_SPREADSHEET_ID", REPORT_SPREADSHEET_ID)
    runs = list_monitoring_runs(MONITORING_REPORTS_DIR)
    selected_summary_path: Path | None = runs[0]["summary_path"] if runs else None

    with st.sidebar:
        st.markdown("### KFP 360° Workspace")
        role_cls = "kfp-role-admin" if role == "admin" else "kfp-role-viewer"
        role_label = "ADMIN" if role == "admin" else "VIEWER (Read-Only)"
        st.markdown(
            f"<div class='kfp-role-banner {role_cls}'>"
            f"<span>Role: {role_label}</span>"
            f"<span>{DEFAULT_EVALUATION_YEAR} • R{DEFAULT_EVALUATION_ROUND}</span>"
            f"</div>",
            unsafe_allow_html=True,
        )

        sb_c1, sb_c2 = st.columns(2)
        if sb_c1.button("Sign Out", key="sign_out_btn", width="stretch"):
            if is_admin_role(role):
                clear_local_session_snapshot(role=role)
            try:
                st.query_params.pop("sid", None)
            except Exception:
                pass
            st.session_state.clear()
            st.rerun()
        if sb_c2.button(
            "Reset Cache",
            key="reset_session_btn",
            help="Clear in-memory staged datasets and local session snapshot while staying signed in.",
            width="stretch",
        ):
            saved_role = st.session_state.get("auth_role")
            saved_nav = st.session_state.get("nav_active_section", "Home")
            if is_admin_role(role):
                clear_local_session_snapshot(role=role)
            st.session_state.clear()
            if saved_role:
                st.session_state["auth_role"] = saved_role
            st.session_state["nav_active_section"] = saved_nav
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
            run_options = [r["label"] for r in runs]
            if report_id:
                run_options.append("Latest Published (Google Sheets)")
            if st.session_state.pop("_select_latest_snapshot", False) or (
                st.session_state.get("snapshot_selector") not in run_options
            ):
                st.session_state["snapshot_selector"] = run_options[0]
            selected_label = st.selectbox(
                "Saved Monitoring Run",
                options=run_options,
                index=0,
                key="snapshot_selector",
            )
            if selected_label == "Latest Published (Google Sheets)":
                selected_summary_path = None
            else:
                for run in runs:
                    if run["label"] == selected_label:
                        selected_summary_path = run["summary_path"]
                        break
        elif report_id:
            st.caption("Cloud mode: loading latest published snapshot from Google Sheets.")
        else:
            st.caption("No saved snapshots found.")

        if st.button("Refresh Data", key="refresh_disk_btn", width="stretch"):
            _clear_snapshot_caches()
            st.session_state["_select_latest_snapshot"] = True
            st.session_state["_refresh_feedback"] = "Snapshot data refreshed (latest run selected)."
            st.rerun()

        refresh_msg = st.session_state.pop("_refresh_feedback", "")
        if refresh_msg:
            st.toast(refresh_msg)
            st.caption(refresh_msg)

        with st.spinner("Loading snapshot data..."):
            snapshot = (
                _cached_load_snapshot(str(selected_summary_path))
                if selected_summary_path
                else (_cached_load_sheets_snapshot(report_id) if report_id else None)
            )

        st.divider()
        st.markdown("**Workflow Navigation**")
        nav_summary = compute_workflow_stage_statuses(snapshot)
        pipeline_secs = ("Overview", "Collect Updates", "Data Processing", "Export")
        done_stages = sum(
            1 for sec in pipeline_secs if nav_summary["stages"][sec]["status"] == "Completed"
        )
        st.progress(
            done_stages / len(pipeline_secs),
            text=f"Pipeline Progress: {done_stages}/{len(pipeline_secs)} stages completed",
        )
        active_section = str(st.session_state.get("nav_active_section", "Home"))
        for idx, section_name in enumerate(NAV_SECTIONS, start=1):
            sec_status = nav_summary["stages"][section_name]["status"]
            icon = stage_status_icon(sec_status)
            btn_key = f"nav_btn_{section_name.lower().replace(' ', '_')}"
            if st.button(
                f"{icon}  {idx}. {section_name} ({sec_status})",
                key=btn_key,
                type="primary" if active_section == section_name else "secondary",
                width="stretch",
            ):
                navigate_to_section(section_name)
                st.rerun()

    active_section = str(st.session_state.get("nav_active_section", "Home"))
    st.title("KFP 360° Evaluation Management")
    render_pipeline_stepper(nav_summary["stages"], active_section)
    if active_section == "Home":
        render_home_page(snapshot, role)
    elif active_section == "Overview":
        render_overview_page(
            snapshot,
            role=role,
            report_id=report_id,
            on_cache_clear=_clear_snapshot_caches,
        )
    elif active_section == "Collect Updates":
        render_collect_page(snapshot, role)
    elif active_section == "Data Processing":
        render_processing_page(snapshot, role)
    elif active_section == "Export":
        render_export_page(snapshot, role)
    else:
        render_home_page(snapshot, role)

    if is_admin_role(role):
        save_local_session_snapshot(role=role)


_main()
