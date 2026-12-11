"""Overview page: reuses Team Progress visualization, Excel-based team issue fix, and guarded Master synchronization."""

import hashlib
from typing import Any, Callable, Mapping

import pandas as pd
import streamlit as st

from src.config import (
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
)
from src.formalize_dashboard import (
    compute_preview_source_hash,
    fetch_team_member_profiles_across_teams,
    prepare_master_export_preview,
)
from src.registry import load_spreadsheet_registry
from src.sheets_client import get_authenticated_gspread_client
from src.team_excel_sync import (
    execute_team_excel_sync_with_rescan,
    list_xlsx_sheet_names,
    preview_team_excel_sync,
)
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


def _available_team_options(
    snapshot: dict | None,
    registry_fn: Callable[[], dict] = load_spreadsheet_registry,
) -> tuple[list[str], dict[str, str]]:
    """Return sorted team names and team->spreadsheet_id map from snapshot and/or local registry."""
    sid_by_team: dict[str, str] = {}
    if isinstance(snapshot, dict):
        df_tracker = (snapshot.get("reports") or {}).get("project_tracker")
        if df_tracker is not None and not df_tracker.empty and "Team Name" in df_tracker.columns:
            has_sid = "Spreadsheet ID" in df_tracker.columns
            for _, row in df_tracker.iterrows():
                tname = str(row.get("Team Name", "")).strip()
                sid = str(row.get("Spreadsheet ID", "")).strip() if has_sid else ""
                if tname and tname not in sid_by_team:
                    sid_by_team[tname] = sid

    if not sid_by_team:
        try:
            reg = registry_fn()
            if isinstance(reg, dict):
                for tname, info in reg.items():
                    clean_name = str(tname).strip()
                    if clean_name and isinstance(info, dict):
                        sid_by_team[clean_name] = str(info.get("spreadsheet_id", "")).strip()
        except Exception:
            pass

    return sorted(sid_by_team.keys()), sid_by_team


def render_team_excel_sync_panel(
    snapshot: dict | None,
    role: str = "viewer",
    on_cache_clear: Callable[[], None] | None = None,
    *,
    client_fn: Callable[[], Any] = get_authenticated_gspread_client,
    preview_fn: Callable[..., dict[str, Any]] = preview_team_excel_sync,
    execute_fn: Callable[..., dict[str, Any]] = execute_team_excel_sync_with_rescan,
    registry_fn: Callable[[], dict] = load_spreadsheet_registry,
) -> None:
    """Render Admin-only panel in Overview to fix a team Google Sheet by uploading its Excel file."""
    with st.container(border=True):
        st.subheader("Fix Team Issues from Uploaded Excel")
        st.caption(
            "Upload a team Excel workbook (`.xlsx`) to filter working employees against Account data, "
            "fairly redistribute multi-supervisor assignments, deduplicate `team_member`, repair `#REF!` / lookup formulas, "
            "and sync missing relationships to the team Google Sheet."
        )

        if not is_admin_role(role):
            render_readonly_notice("Fix Team Issues from Uploaded Excel")
            return

        uploaded_file = st.file_uploader(
            "Upload Team Excel (.xlsx)",
            type=["xlsx"],
            key="overview_excel_sync_uploader",
            help="Parsed in memory only. Employee PII is never written to local disk.",
        )

        team_names, sid_by_team = _available_team_options(snapshot, registry_fn=registry_fn)
        if not uploaded_file:
            st.info("Upload a `.xlsx` file above to choose its worksheet tab and preview changes for a team.")
            return

        excel_bytes = uploaded_file.getvalue()
        excel_filename = str(getattr(uploaded_file, "name", "uploaded_team.xlsx") or "uploaded_team.xlsx")
        file_sha = hashlib.sha256(excel_bytes).hexdigest()[:16]

        try:
            sheet_names = list_xlsx_sheet_names(excel_bytes)
        except Exception as exc:
            st.error(f"Could not read worksheets from `{excel_filename}` ({type(exc).__name__}): {exc}")
            return

        if not sheet_names:
            st.warning(f"No worksheets found inside `{excel_filename}`.")
            return

        col_sheet, col_team = st.columns(2)
        with col_sheet:
            selected_sheet = st.selectbox(
                "Excel Worksheet Tab",
                options=sheet_names,
                key="overview_excel_sync_sheet",
            )

        # Auto-default target team to match the selected Excel sheet name if present
        default_team_idx = 0
        norm_sheet = str(selected_sheet or "").strip().lower()
        for idx, tname in enumerate(team_names):
            if tname.strip().lower() == norm_sheet:
                default_team_idx = idx
                break

        with col_team:
            if team_names:
                selected_team = st.selectbox(
                    "Target Team Google Sheet",
                    options=team_names,
                    index=default_team_idx,
                    key="overview_excel_sync_team",
                )
            else:
                selected_team = st.text_input(
                    "Target Team Name",
                    value=str(selected_sheet or "").strip(),
                    key="overview_excel_sync_team_text",
                )

        opt_c1, opt_c2, opt_c3, opt_c4 = st.columns(4)
        with opt_c1:
            rebalance_multi = st.checkbox(
                "Fairly redistribute multi-supervisors",
                value=True,
                key="overview_excel_sync_rebalance",
            )
        with opt_c2:
            balance_power = float(
                st.number_input(
                    "Load-balance priority",
                    min_value=0.5,
                    max_value=5.0,
                    value=2.0,
                    step=0.5,
                    key="overview_excel_sync_power",
                    help="Higher values give stronger priority to supervisors with fewer subordinates.",
                )
            )
        with opt_c3:
            remove_extra_sups = st.checkbox(
                "Remove extra/old Supervisor rows",
                value=True,
                key="overview_excel_sync_remove_extra_sup",
            )
        with opt_c4:
            remove_not_working = st.checkbox(
                "Remove non-working IDs",
                value=False,
                key="overview_excel_sync_remove_nw",
            )

        current_preview_key = (
            file_sha,
            str(selected_sheet or "").strip(),
            str(selected_team or "").strip(),
            bool(rebalance_multi),
            balance_power,
        )

        if st.button(
            "Preview Changes & Supervisor Balance",
            key="overview_excel_sync_preview_btn",
            width="stretch",
        ):
            assert_admin_role(role, "preview team Excel sync")
            try:
                gc = client_fn()
                eval_year = str(
                    (snapshot or {}).get("summary", {}).get("Evaluation Year")
                    or DEFAULT_EVALUATION_YEAR
                )
                eval_round = str(
                    (snapshot or {}).get("summary", {}).get("Evaluation Round")
                    or DEFAULT_EVALUATION_ROUND
                )
                preview = preview_fn(
                    gc,
                    excel_sheet_name=str(selected_sheet),
                    target_team_name=str(selected_team).strip(),
                    target_spreadsheet_id=sid_by_team.get(str(selected_team).strip(), ""),
                    excel_bytes=excel_bytes,
                    excel_filename=excel_filename,
                    evaluation_year=eval_year,
                    evaluation_round=eval_round,
                    rebalance_existing_multi_sup=bool(rebalance_multi),
                    balance_weight_power=balance_power,
                )
                st.session_state["overview_excel_sync_preview"] = preview
                st.session_state["overview_excel_sync_preview_key"] = current_preview_key
                st.session_state["overview_excel_sync_result"] = None
                st.session_state["overview_excel_sync_error"] = ""
            except Exception as exc:
                st.session_state["overview_excel_sync_preview"] = None
                st.session_state["overview_excel_sync_preview_key"] = None
                st.session_state["overview_excel_sync_error"] = ""
                st.error(f"Preview failed ({type(exc).__name__}): {exc or repr(exc)}")

        preview = st.session_state.get("overview_excel_sync_preview")
        preview_is_fresh = (
            isinstance(preview, dict)
            and st.session_state.get("overview_excel_sync_preview_key") == current_preview_key
        )
        if isinstance(preview, dict) and not preview_is_fresh:
            st.warning(
                "Upload, worksheet tab, target team, or balancing options changed since the last preview. "
                "Click **Preview Changes & Supervisor Balance** again before applying."
            )

        if preview_is_fresh:
            render_kpi_strip([
                {"label": "Working Members (Excel)", "value": len(preview.get("excel_member_ids") or [])},
                {"label": "+Team Member IDs", "value": len(preview.get("missing_tm_ids") or [])},
                {"label": "+Relationships", "value": len(preview.get("missing_rels") or [])},
                {"label": "Extra Supervisors", "value": len(preview.get("extra_sup_me_rows") or [])},
                {"label": "Duplicate Roster IDs", "value": len(preview.get("dup_tm_ids") or [])},
                {"label": "Non-Working Excluded", "value": len(preview.get("not_working_members") or [])},
            ])

            if preview.get("missing_from_user_tab"):
                st.warning(
                    f"{len(preview['missing_from_user_tab'])} Excel member(s) were not found in the sheet's `user` tab: "
                    f"`{', '.join(preview['missing_from_user_tab'][:15])}`"
                )
            if preview.get("live_not_working_ids"):
                st.info(
                    f"{len(preview['live_not_working_ids'])} non-working ID(s) detected on the live team sheet: "
                    f"`{', '.join(preview['live_not_working_ids'][:15])}`"
                )

            df_sup_bal = preview.get("df_sup_balance")
            if isinstance(df_sup_bal, pd.DataFrame) and not df_sup_bal.empty:
                st.markdown("**Balanced Supervisor Workload Distribution**")
                st.dataframe(df_sup_bal, width="stretch", hide_index=True)

            df_multi = preview.get("df_multi_sup")
            if isinstance(df_multi, pd.DataFrame) and not df_multi.empty:
                with st.expander(f"Multi-Supervisor Selections ({len(df_multi)})", expanded=False):
                    st.dataframe(df_multi, width="stretch", hide_index=True)

            df_extra = preview.get("df_extra_sup_me")
            if isinstance(df_extra, pd.DataFrame) and not df_extra.empty:
                with st.expander(f"Extra / Mismatched Supervisor Rows to Remove ({len(df_extra)})", expanded=False):
                    st.dataframe(df_extra, width="stretch", hide_index=True)

            confirm_apply = st.checkbox(
                f"I reviewed the preview above and confirm updating `{preview['target_team_name']}` Google Sheet.",
                value=False,
                key="overview_excel_sync_confirm",
            )
            btn_col, link_col = st.columns([3, 1])
            with link_col:
                target_sid_val = str(preview.get("target_spreadsheet_id", "")).strip()
                if target_sid_val:
                    st.link_button(
                        f"Open '{preview['target_team_name']}' Sheet",
                        f"https://docs.google.com/spreadsheets/d/{target_sid_val}/edit",
                        type="secondary",
                        width="stretch",
                    )
            with btn_col:
                apply_clicked = st.button(
                    "Apply Fix to Team Google Sheet",
                    key="overview_excel_sync_apply_btn",
                    type="primary",
                    disabled=not confirm_apply,
                    width="stretch",
                )
            if apply_clicked:
                assert_admin_role(role, "apply team Excel sync")
                try:
                    gc = client_fn()
                    exec_result = execute_fn(
                        role,
                        gc,
                        preview,
                        snapshot=snapshot,
                        remove_extra_supervisors=bool(remove_extra_sups),
                        remove_not_working_rows=bool(remove_not_working),
                    )
                    st.session_state["overview_excel_sync_result"] = exec_result
                    st.session_state["overview_excel_sync_error"] = ""
                    sync_sum = exec_result.get("sync_summary") or {}
                    record_stage_audit_event(
                        "overview_excel_team_sync",
                        role,
                        f"Synced '{preview['target_team_name']}' from Excel "
                        f"(+tm={sync_sum.get('tm_ids_added', 0)}, +rels={sync_sum.get('me_rels_added', 0)}, "
                        f"extra_sup_del={sync_sum.get('me_extra_sup_deleted', 0)}, "
                        f"status={exec_result.get('status')})",
                    )
                    if exec_result.get("status") in {"synced_and_refreshed", "synced_but_persistence_failed"}:
                        if on_cache_clear is not None:
                            on_cache_clear()
                        st.session_state["_select_latest_snapshot"] = True
                except Exception as exc:
                    st.session_state["overview_excel_sync_error"] = f"Apply failed ({type(exc).__name__}): {exc or repr(exc)}"

            sync_err = str(st.session_state.get("overview_excel_sync_error") or "").strip()
            if sync_err:
                st.error(sync_err)
                target_sid_val = str(preview.get("target_spreadsheet_id", "")).strip()
                if target_sid_val:
                    st.link_button(
                        f"Open '{preview['target_team_name']}' Google Sheet",
                        f"https://docs.google.com/spreadsheets/d/{target_sid_val}/edit",
                        type="secondary",
                    )

        exec_result = st.session_state.get("overview_excel_sync_result")
        if isinstance(exec_result, dict):
            status = str(exec_result.get("status", ""))
            sync_sum = exec_result.get("sync_summary") or {}
            msg = (
                f"Updated `{sync_sum.get('team_name', '')}`: "
                f"user cells={sync_sum.get('user_cells_updated', 0)}, "
                f"+team_member={sync_sum.get('tm_ids_added', 0)}, "
                f"deduplicated={len(sync_sum.get('tm_deduplicated_users') or [])}, "
                f"spill cleared={len(sync_sum.get('tm_spill_cleared') or []) + len(sync_sum.get('me_spill_cleared') or [])}, "
                f"formulas repaired={sync_sum.get('tm_formulas_repaired', 0) + sync_sum.get('me_formulas_repaired', 0)}, "
                f"extra supervisors removed={sync_sum.get('me_extra_sup_deleted', 0)}, "
                f"+relationships={sync_sum.get('me_rels_added', 0)}."
            )
            if status in {"synced_and_refreshed", "synced"}:
                st.success(msg)
            elif status == "synced_but_persistence_failed":
                st.warning(f"{msg} Snapshot refreshed in memory, but disk persistence failed: {exec_result.get('refresh_error')}")
            elif status == "synced_but_refresh_failed":
                st.warning(f"{msg} Live team rescan failed: {exec_result.get('refresh_error')}")
            if sync_sum.get("user_tab_protected"):
                st.warning(
                    "The `user` tab is protected for the service account, so `user_supervisor_id` could not be updated there. "
                    "Open the Google Sheet to update the `user` tab or remove protection."
                )
                sid_link = str(sync_sum.get("spreadsheet_id", "")).strip()
                if sid_link:
                    st.link_button(
                        f"Open '{sync_sum.get('team_name', '')}' Google Sheet",
                        f"https://docs.google.com/spreadsheets/d/{sid_link}/edit",
                        type="secondary",
                    )

            verification = exec_result.get("verification")
            if isinstance(verification, dict):
                st.markdown("**Post-Update Verification State**")
                v_kpis = [
                    {"label": "Team Member Rows", "value": verification.get("tm_row_count", 0)},
                    {"label": "Duplicate IDs", "value": len(verification.get("duplicate_tm_ids") or [])},
                    {"label": "#REF! Errors", "value": verification.get("tm_ref_errors", 0)},
                    {"label": "Missing Members", "value": verification.get("remaining_missing_tm_ids", 0)},
                    {"label": "Extra Supervisors", "value": verification.get("remaining_extra_supervisors", 0)},
                    {"label": "Missing Relationships", "value": verification.get("remaining_missing_rels", 0)},
                ]
                if verification.get("snapshot_issue_count") is not None:
                    v_kpis.append({"label": "Snapshot Issues", "value": verification["snapshot_issue_count"]})
                render_kpi_strip(v_kpis)
                if verification.get("verified_clean"):
                    st.success(f"Verified `{verification.get('team_name', '')}`: all Excel sync checks passed.")
                else:
                    st.warning(
                        f"Verification for `{verification.get('team_name', '')}` still shows remaining items "
                        "(check protected cells or run Preview again)."
                    )


def render_overview_page(
    snapshot: dict | None,
    role: str = "viewer",
    report_id: str = "",
    on_cache_clear: Callable[[], None] | None = None,
) -> None:
    """Render the Overview page reusing Tab 1 progress visualization + Excel fix + guarded sync."""
    render_monitor_tab(
        snapshot,
        role=role,
        report_id=report_id,
        on_cache_clear=on_cache_clear,
    )

    st.divider()
    render_team_excel_sync_panel(
        snapshot,
        role=role,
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
                            tm_profiles = st.session_state.get("tab2_team_member_profiles")
                            if not isinstance(tm_profiles, dict) or not tm_profiles:
                                with st.spinner("Fetching Position & Unit from each team's `team_member` sheet..."):
                                    tm_profiles, _ = fetch_team_member_profiles_across_teams(gc, snapshot=snapshot)
                                st.session_state["tab2_team_member_profiles"] = tm_profiles
                            preview = prepare_master_export_preview(
                                gc=gc,
                                reconciliation_result=val_rec["reconciliation"],
                                df_standardized_users=df_users,
                                spreadsheet_id=target_sid,
                                worksheet_gid=target_gid,
                                previous_batch=st.session_state.get("tab2_previous_batch"),
                                team_member_profiles=tm_profiles,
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
