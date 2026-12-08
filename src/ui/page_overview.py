"""Overview page: reuses Team Progress visualization and guarded Master synchronization."""

from typing import Any, Callable, Mapping

import pandas as pd
import streamlit as st

from src.config import FINAL_MASTER_SPREADSHEET_ID, FINAL_MASTER_WORKSHEET_GID
from src.formalize_dashboard import (
    compute_preview_source_hash,
    prepare_master_export_preview,
)
from src.sheets_client import get_authenticated_gspread_client
from src.ui.components import is_admin_role, render_kpi_strip, render_readonly_notice
from src.ui.tab_formalize import (
    assert_admin_role,
    build_added_updated_table,
    current_step4_readiness,
    open_master_sync_dialog,
    render_step4_sync_result,
)
from src.ui.tab_monitor import render_monitor_tab
from src.workflow_state import (
    compute_workflow_stage_statuses,
    navigate_to_section,
    record_stage_audit_event,
)


def build_team_sync_readiness_table(
    snapshot: dict | None,
    state: Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    """Summarize per-team Collection, Processing, and Sync Ready status from SSOT without re-collecting."""
    s = st.session_state if state is None else state
    summary = compute_workflow_stage_statuses(snapshot, state=s)
    reconcile_fresh = bool(summary["reconcile_fresh"])
    processing_status = summary["stages"]["Data Processing"]["status"]

    df_collected = s.get("tab2_df_collected")
    err_teams = {
        str(err.get("team_name", "")).strip().lower(): str(err.get("error", ""))
        for err in (s.get("tab2_collection_errors") or [])
        if str(err.get("team_name", "")).strip()
    }
    collected_counts: dict[str, int] = {}
    if df_collected is not None and not df_collected.empty and "_source_team" in df_collected.columns:
        for tname, grp in df_collected.groupby(df_collected["_source_team"].astype(str).str.strip()):
            collected_counts[tname.lower()] = len(grp)

    val_rec = s.get("tab2_validation_reconcile") or s.get("tab2_val_rec")
    df_users = s.get("tab2_df_users")
    emp_team_lookup: dict[str, str] = {}
    if df_users is not None and not df_users.empty and {"user_id", "team"}.issubset(df_users.columns):
        for _, urow in df_users.iterrows():
            uid = str(urow.get("user_id", "")).strip()
            uteam = str(urow.get("team", "")).strip()
            if uid and uteam:
                emp_team_lookup[uid] = uteam
    if df_collected is not None and not df_collected.empty and {"employee_user_id", "_source_team"}.issubset(df_collected.columns):
        for _, crow in df_collected.iterrows():
            uid = str(crow.get("employee_user_id", "")).strip()
            cteam = str(crow.get("_source_team", "")).strip()
            if uid and cteam and uid not in emp_team_lookup:
                emp_team_lookup[uid] = cteam

    updated_by_team: dict[str, int] = {}
    if isinstance(val_rec, dict) and reconcile_fresh:
        df_changed = build_added_updated_table(val_rec.get("reconciliation") or {})
        if not df_changed.empty:
            for _, r in df_changed.iterrows():
                tname = (
                    str(r.get("_source_team") or r.get("employee_team") or "").strip()
                    or emp_team_lookup.get(str(r.get("employee_user_id", "")).strip(), "")
                )
                if tname:
                    updated_by_team[tname.lower()] = updated_by_team.get(tname.lower(), 0) + 1

    team_names: list[str] = []
    if isinstance(snapshot, dict):
        df_tracker = (snapshot.get("reports") or {}).get("project_tracker")
        if df_tracker is not None and not df_tracker.empty and "Team Name" in df_tracker.columns:
            team_names = [str(v).strip() for v in df_tracker["Team Name"].tolist() if str(v).strip()]
    if not team_names and df_collected is not None and not df_collected.empty and "_source_team" in df_collected.columns:
        team_names = sorted({str(v).strip() for v in df_collected["_source_team"].tolist() if str(v).strip()})

    rows: list[dict[str, Any]] = []
    for team in team_names:
        key = team.lower()
        row_count = collected_counts.get(key, 0)
        if key in err_teams and row_count == 0:
            col_status = "Failed"
        elif key in err_teams:
            col_status = "Partial"
        elif row_count > 0:
            col_status = "Collected"
        else:
            col_status = "Not Collected"

        changed_rows = updated_by_team.get(key, 0)
        if not reconcile_fresh:
            proc_label = "Pending / Stale"
        elif processing_status == "Failed":
            proc_label = "Blocking Errors"
        else:
            proc_label = "Validated"

        sync_ready = (
            reconcile_fresh
            and processing_status == "Completed"
            and col_status == "Collected"
            and changed_rows > 0
        )
        rows.append({
            "Team Name": team,
            "Collection Status": col_status,
            "Staged Rows": row_count,
            "Processing Status": proc_label,
            "Updated / Added Rows": changed_rows,
            "Ready for Sync": "Yes" if sync_ready else "No",
        })

    return pd.DataFrame(rows)


def render_overview_page(
    snapshot: dict | None,
    role: str = "viewer",
    report_id: str = "",
    on_cache_clear: Callable[[], None] | None = None,
) -> None:
    """Render the Overview page reusing Tab 1 progress visualization + guarded sync."""
    render_monitor_tab(
        snapshot,
        role=role,
        report_id=report_id,
        on_cache_clear=on_cache_clear,
    )

    st.divider()
    with st.container(border=True):
        st.subheader("Team Collection & Processing Synchronization")
        st.caption(
            "Reuses validated Data Processing output (Single Source of Truth) without re-collecting or re-validating."
        )

        df_sync_status = build_team_sync_readiness_table(snapshot)
        if not df_sync_status.empty:
            ready_teams = int((df_sync_status["Ready for Sync"] == "Yes").sum())
            collected_teams = int((df_sync_status["Collection Status"] == "Collected").sum())
            total_changed = int(df_sync_status["Updated / Added Rows"].sum())
            render_kpi_strip([
                {"label": "Teams Listed", "value": len(df_sync_status)},
                {"label": "Collected Teams", "value": collected_teams},
                {"label": "Teams Ready for Sync", "value": ready_teams},
                {"label": "Validated Updated/Added Rows", "value": total_changed},
            ])
            only_ready = st.checkbox(
                "Show only teams ready for synchronization",
                value=False,
                key="overview_only_ready_teams",
            )
            df_view = (
                df_sync_status[df_sync_status["Ready for Sync"] == "Yes"]
                if only_ready
                else df_sync_status
            )
            st.dataframe(
                df_view,
                width="stretch",
                hide_index=True,
                column_config={
                    "Staged Rows": st.column_config.NumberColumn("Staged Rows", format="%d"),
                    "Updated / Added Rows": st.column_config.NumberColumn("Updated / Added Rows", format="%d"),
                },
            )
        else:
            st.info("No team progress or staged collection data available yet.")

        if not is_admin_role(role):
            render_readonly_notice("Overview Synchronization")
        else:
            workflow = compute_workflow_stage_statuses(snapshot)
            if not workflow["reconcile_fresh"] or workflow["stages"]["Data Processing"]["status"] != "Completed":
                st.info(
                    "Run or complete **Data Processing** before synchronizing updated team data."
                )
                if st.button("Go to Data Processing →", key="overview_goto_processing_btn"):
                    navigate_to_section("Data Processing")
                    st.rerun()
            else:
                val_rec = st.session_state.get("tab2_validation_reconcile")
                df_users = st.session_state.get("tab2_df_users")
                readiness = current_step4_readiness(role)
                target_sid = str(
                    st.session_state.get("tab2_target_master_sid") or FINAL_MASTER_SPREADSHEET_ID
                ).strip()
                target_gid_str = str(
                    st.session_state.get("tab2_target_master_gid") or FINAL_MASTER_WORKSHEET_GID
                ).strip()
                target_gid = int(target_gid_str) if target_gid_str.isdigit() else target_gid_str

                col_prev, col_sync = st.columns(2)
                with col_prev:
                    if st.button(
                        "Preview Affected Sync Records",
                        key="overview_preview_sync_btn",
                        disabled=not readiness["can_preview"],
                        width="stretch",
                    ):
                        assert_admin_role(role, "preview Master synchronization from Overview")
                        try:
                            gc = get_authenticated_gspread_client()
                            preview = prepare_master_export_preview(
                                gc=gc,
                                reconciliation_result=val_rec["reconciliation"],
                                df_standardized_users=df_users,
                                spreadsheet_id=target_sid,
                                worksheet_gid=target_gid,
                                previous_batch=st.session_state.get("tab2_previous_batch"),
                            )
                            st.session_state["tab2_export_preview"] = preview
                            preview_hash = compute_preview_source_hash(val_rec["reconciliation"], df_users)
                            st.session_state["tab2_preview_reconcile_hash"] = preview_hash
                            st.session_state["tab2_previous_batch"] = preview["batch_info"]
                            st.session_state["tab2_sync_error"] = ""
                            record_stage_audit_event(
                                "synchronization_preview",
                                role,
                                f"Prepared sync preview ({len(preview['df_export'])} rows)",
                                data_hash=preview_hash,
                            )
                        except Exception as exc:
                            st.session_state["tab2_export_preview"] = None
                            st.session_state["tab2_preview_reconcile_hash"] = ""
                            st.error(f"Unable to prepare sync preview ({type(exc).__name__}): {exc or repr(exc)}")

                readiness = current_step4_readiness(role)
                with col_sync:
                    if st.button(
                        "Synchronize Updated Team Data…",
                        key="overview_sync_btn",
                        type="primary",
                        disabled=not readiness["can_sync"],
                        width="stretch",
                    ):
                        open_master_sync_dialog(role)

                render_step4_sync_result(role)

    ov_nav = st.columns([1, 2, 1])
    with ov_nav[0]:
        if st.button("← Back to Home", key="overview_back_home_btn", width="stretch"):
            navigate_to_section("Home")
            st.rerun()
    with ov_nav[2]:
        if st.button("Next: Collect Updates →", key="overview_next_collect_btn", type="primary", width="stretch"):
            navigate_to_section("Collect Updates")
            st.rerun()
