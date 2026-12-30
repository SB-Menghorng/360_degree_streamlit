"""Overview page: reuses Team Progress visualization, Excel-based team issue fix, and guarded Master synchronization."""

import hashlib
from typing import Any, Callable, Mapping

import pandas as pd
import streamlit as st

from src.account_data import (
    list_source_spreadsheet_worksheets,
    load_account_employees_from_sheet,
)
from src.config import (
    ACCOUNT_SPREADSHEET_ID,
    ACCOUNT_WORKSHEET_NAME,
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    EXPORT_TARGET_SPREADSHEET_ID,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
)
from src.formalize_dashboard import list_target_spreadsheet_worksheets
from src.monitoring_dashboard import get_dashboard_setting
from src.overview_collect_export import (
    RELATIONSHIP_TYPES,
    collect_and_filter_team_relationships,
    find_missing_account_employees_in_export,
    parse_spreadsheet_id,
    write_relationships_to_google_sheet,
    write_relationships_to_master_a_to_n,
)
from src.registry import load_spreadsheet_registry
from src.sheets_client import get_authenticated_gspread_client
from src.team_excel_sync import (
    execute_team_excel_sync_with_rescan,
    list_xlsx_sheet_names,
    preview_team_excel_sync,
)
from src.ui.components import (
    is_admin_role,
    render_csv_download,
    render_kpi_strip,
    render_readonly_notice,
)
from src.ui.tab_formalize import (
    assert_admin_role,
    build_added_updated_table,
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


_CUSTOM_TAB_OPTION = "(Custom / New Tab)"


def render_overview_collect_export_panel(
    snapshot: dict | None,
    role: str = "viewer",
    *,
    client_fn: Callable[[], Any] = get_authenticated_gspread_client,
    registry_fn: Callable[[], dict] = load_spreadsheet_registry,
) -> None:
    """Render Admin-only Collect & Export section inside Overview."""
    with st.container(border=True):
        st.subheader("Collect & Export Team Relationships (master_evaluations)")
        st.caption(
            "After cleaning issues above, collect finalized `master_evaluations` across all teams, "
            "filter by relationship type, revalidate, and export to a target Google Sheet."
        )

        if not is_admin_role(role):
            render_readonly_notice("Collect & Export Team Relationships")
            return

        eval_year = str(
            (snapshot or {}).get("summary", {}).get("Evaluation Year")
            or DEFAULT_EVALUATION_YEAR
        )
        eval_round = str(
            (snapshot or {}).get("summary", {}).get("Evaluation Round")
            or DEFAULT_EVALUATION_ROUND
        )

        c_rel, c_active, c_btn = st.columns([2.2, 1.3, 1.5], vertical_alignment="bottom")
        selected_rel_types = c_rel.multiselect(
            "Relationship Types to Collect",
            options=list(RELATIONSHIP_TYPES),
            default=list(RELATIONSHIP_TYPES),
            key="overview_ce_rel_types",
        )
        active_only = c_active.checkbox(
            "Active rows only (status = ACTIVE)",
            value=True,
            key="overview_ce_active_only",
        )
        collect_clicked = c_btn.button(
            "Collect All Teams (master_evaluations)",
            key="overview_ce_collect_btn",
            type="primary",
            disabled=not bool(selected_rel_types),
            width="stretch",
        )

        if collect_clicked:
            assert_admin_role(role, "collect team relationships")
            _, sid_by_team = _available_team_options(snapshot, registry_fn=registry_fn)
            registry_to_collect = {
                team: {"spreadsheet_id": sid}
                for team, sid in sid_by_team.items()
                if str(sid or "").strip()
            }
            if not registry_to_collect:
                st.warning("No team spreadsheets with valid spreadsheet IDs are available to collect.")
            else:
                try:
                    gc = client_fn()
                    progress_bar = st.progress(0.0, text="Starting team collection...")

                    def _on_progress(done: int, total: int, team_name: str) -> None:
                        frac = (done / total) if total > 0 else 1.0
                        progress_bar.progress(
                            min(max(frac, 0.0), 1.0),
                            text=f"Collecting team {done}/{total}: {team_name}",
                        )

                    result = collect_and_filter_team_relationships(
                        gc=gc,
                        registry=registry_to_collect,
                        evaluation_year=eval_year,
                        evaluation_round=eval_round,
                        relationship_types=selected_rel_types,
                        active_only=bool(active_only),
                        df_standardized_users=st.session_state.get("tab2_df_users"),
                        progress_callback=_on_progress,
                    )
                    progress_bar.empty()
                    st.session_state["overview_ce_result"] = result
                    st.session_state["overview_ce_export_result"] = None
                    if not isinstance(st.session_state.get("account_page_data"), dict):
                        acc_sid = (
                            str(get_dashboard_setting("ACCOUNT_SPREADSHEET_ID") or "").strip()
                            or str(ACCOUNT_SPREADSHEET_ID or "").strip()
                        )
                        acc_ws = (
                            str(get_dashboard_setting("ACCOUNT_WORKSHEET_NAME") or "").strip()
                            or str(ACCOUNT_WORKSHEET_NAME or "").strip()
                            or None
                        )
                        if acc_sid:
                            try:
                                st.session_state["overview_ce_account_data"] = load_account_employees_from_sheet(
                                    gc=gc,
                                    spreadsheet_id=acc_sid,
                                    target_worksheet=acc_ws,
                                )
                            except Exception:
                                pass
                    summary = result["summary"]
                    record_stage_audit_event(
                        "overview_collect",
                        role,
                        f"Collected {summary['clean_rows']} clean row(s) "
                        f"({summary['issue_rows']} issue(s), {summary['teams_failed']} team error(s)) "
                        f"for types={','.join(selected_rel_types)}",
                    )
                except Exception as exc:
                    st.error(f"Collection failed ({type(exc).__name__}): {exc or repr(exc)}")

        ce_result = st.session_state.get("overview_ce_result")
        if not isinstance(ce_result, dict):
            return

        summary = ce_result.get("summary") or {}
        df_export_for_check = ce_result.get("df_export")
        acc_source_data = (
            st.session_state.get("account_page_data")
            if isinstance(st.session_state.get("account_page_data"), dict)
            else st.session_state.get("overview_ce_account_data")
        )
        acc_working_ids: set[str] = set()
        acc_records_by_id: dict[str, dict[str, str]] | None = None
        df_acc_table: pd.DataFrame | None = None
        if isinstance(acc_source_data, dict) and acc_source_data.get("working_ids"):
            acc_working_ids = set(acc_source_data["working_ids"])
            acc_records_by_id = acc_source_data.get("records_by_id")
            df_acc_table = acc_source_data.get("df_table")
        elif st.session_state.get("tab2_accounting_working_ids"):
            acc_working_ids = set(st.session_state["tab2_accounting_working_ids"])
            acc_records_by_id = st.session_state.get("tab2_accounting_records")

        df_missing_acc: pd.DataFrame | None = None
        if acc_working_ids:
            df_missing_acc = find_missing_account_employees_in_export(
                df_export=df_export_for_check,
                account_working_ids=acc_working_ids,
                account_records_by_id=acc_records_by_id,
                df_account_table=df_acc_table,
            )

        kpi_items = [
            {
                "label": "Teams Collected",
                "value": f"{summary.get('teams_succeeded', 0)} / {summary.get('teams_attempted', 0)}",
            },
            {"label": "Clean Rows", "value": f"{summary.get('clean_rows', 0):,}"},
            {"label": "Issues / Duplicates", "value": f"{summary.get('issue_rows', 0):,}"},
            {"label": "Team Errors", "value": f"{summary.get('teams_failed', 0):,}"},
        ]
        if df_missing_acc is not None:
            kpi_items.append({
                "label": "Missing from Export (Account)",
                "value": f"{len(df_missing_acc):,}",
            })
        render_kpi_strip(kpi_items)

        rel_counts = summary.get("relationship_counts") or {}
        rel_summary_parts = [f"{rel}: `{cnt:,}`" for rel, cnt in rel_counts.items() if cnt]
        if rel_summary_parts:
            st.caption("Relationship Breakdown — " + " • ".join(rel_summary_parts))

        if df_missing_acc is not None:
            if df_missing_acc.empty:
                st.caption(
                    f"Account Coverage: all **{len(acc_working_ids):,}** working Account employee(s) "
                    "are present in this export."
                )
            else:
                with st.expander(
                    f"Working Account Employees Missing from Export ({len(df_missing_acc):,})",
                    expanded=False,
                ):
                    st.caption(
                        "These employees are listed as working in the Accounting Google Sheet "
                        "but have 0 rows in the collected `master_evaluations` export below."
                    )
                    miss_q = str(
                        st.text_input(
                            "Filter Missing Account Employees (Code, Name, Team, etc.)",
                            placeholder="e.g., G4A-054 or Laboratory...",
                            key="overview_ce_missing_acc_search",
                        )
                        or ""
                    ).strip()
                    df_miss_view = df_missing_acc
                    if miss_q:
                        mq = miss_q.lower()
                        m_mask = pd.Series(False, index=df_missing_acc.index)
                        for col in df_missing_acc.columns:
                            m_mask = m_mask | df_missing_acc[col].fillna("").astype(str).str.lower().str.contains(mq, regex=False)
                        df_miss_view = df_missing_acc.loc[m_mask]
                        st.caption(
                            f"Showing **{len(df_miss_view):,}** of **{len(df_missing_acc):,}** missing employee(s) matching `{miss_q}`."
                        )
                    st.dataframe(df_miss_view, width="stretch", hide_index=True)
                    render_csv_download(
                        "Download Missing Account Employees CSV",
                        df_miss_view,
                        file_name=f"missing_account_employees_{eval_year}_R{eval_round}.csv",
                        key="overview_ce_download_missing_acc_csv_btn",
                    )

        df_issues = ce_result.get("df_issues")
        if isinstance(df_issues, pd.DataFrame) and not df_issues.empty:
            with st.expander(f"Excluded Issues & Duplicates ({len(df_issues):,})", expanded=False):
                issues_query = str(
                    st.text_input(
                        "Filter issues by Employee ID, Evaluator ID, Team, or Issue Type",
                        placeholder="e.g., G4A-054, Packing T, DUPLICATE_RELATIONSHIP...",
                        key="overview_ce_issues_search",
                    )
                    or ""
                ).strip()
                df_issues_view = df_issues
                if issues_query:
                    iq = issues_query.lower()
                    i_cols = [
                        c for c in ("Team", "Issue Type", "Employee ID", "Evaluator ID", "Relationship Type", "Description")
                        if c in df_issues.columns
                    ]
                    if i_cols:
                        i_mask = pd.Series(False, index=df_issues.index)
                        for col in i_cols:
                            i_mask = i_mask | df_issues[col].fillna("").astype(str).str.lower().str.contains(iq, regex=False)
                        df_issues_view = df_issues.loc[i_mask]
                    st.caption(f"Showing **{len(df_issues_view):,}** of **{len(df_issues):,}** issue(s) matching `{issues_query}`.")
                st.dataframe(df_issues_view, width="stretch", hide_index=True)
                render_csv_download(
                    "Download Excluded Issues & Duplicates CSV",
                    df_issues_view,
                    file_name=f"excluded_issues_{eval_year}_R{eval_round}.csv",
                    key="overview_ce_download_issues_csv_btn",
                )

        coll_errors = ce_result.get("collection_errors") or []
        if coll_errors:
            with st.expander(f"Team Collection Errors ({len(coll_errors)})", expanded=False):
                st.dataframe(pd.DataFrame(coll_errors), width="stretch", hide_index=True)

        df_export = ce_result.get("df_export")
        if not isinstance(df_export, pd.DataFrame) or df_export.empty:
            st.info("No clean rows matched the selected filters.")
            return

        dup_pair_map: dict[str, tuple[str, str, str]] = {}
        if isinstance(df_issues, pd.DataFrame) and not df_issues.empty and "Issue Type" in df_issues.columns:
            dup_rows = df_issues[df_issues["Issue Type"].astype(str).str.strip() == "DUPLICATE_RELATIONSHIP"]
            for r in dup_rows.to_dict("records"):
                e_id = str(r.get("Employee ID", "") or "").strip().upper()
                v_id = str(r.get("Evaluator ID", "") or "").strip().upper()
                r_type = str(r.get("Relationship Type", "") or "").strip()
                if e_id and v_id:
                    label = f"{e_id} -> {v_id} ({r_type})" if r_type else f"{e_id} -> {v_id}"
                    dup_pair_map[label] = (e_id, v_id, r_type)

        _NO_PAIR_OPTION = "(None — filter manually below)"
        selected_dup_pair = _NO_PAIR_OPTION
        if dup_pair_map:
            selected_dup_pair = str(
                st.selectbox(
                    "Inspect Duplicate Pair (1-click exact match)",
                    options=[_NO_PAIR_OPTION, *sorted(dup_pair_map.keys())],
                    index=0,
                    key="overview_ce_dup_pair_select",
                )
                or _NO_PAIR_OPTION
            )

        col_emp_q, col_eval_q = st.columns(2)
        emp_query = str(
            col_emp_q.text_input(
                "Filter Employee ID",
                placeholder="e.g., G4B-913",
                key="overview_ce_search_emp",
            )
            or ""
        ).strip()
        eval_query = str(
            col_eval_q.text_input(
                "Filter Evaluator ID",
                placeholder="e.g., KFP3-492",
                key="overview_ce_search_eval",
            )
            or ""
        ).strip()

        def _filter_pair_df(
            df_src: pd.DataFrame,
            exact_pair: tuple[str, str, str] | None,
            emp_q: str,
            eval_q: str,
        ) -> pd.DataFrame:
            mask = pd.Series(True, index=df_src.index)
            if exact_pair is not None:
                e_id, v_id, r_type = exact_pair
                if "employee_user_id" in df_src.columns:
                    mask = mask & (df_src["employee_user_id"].fillna("").astype(str).str.strip().str.upper() == e_id)
                if "evaluator_user_id" in df_src.columns:
                    mask = mask & (df_src["evaluator_user_id"].fillna("").astype(str).str.strip().str.upper() == v_id)
                if r_type and "relationship_type" in df_src.columns:
                    from src.core.identifiers import normalize_relationship_type

                    canon_target = r_type.casefold()
                    rel_match = df_src["relationship_type"].fillna("").astype(str).apply(
                        lambda raw: ((normalize_relationship_type(raw)[0] or raw.strip()).casefold() == canon_target)
                    )
                    mask = mask & rel_match
                return df_src.loc[mask]

            if emp_q:
                eq = emp_q.lower()
                emp_mask = pd.Series(False, index=df_src.index)
                for col in ("employee_user_id", "employee_name"):
                    if col in df_src.columns:
                        emp_mask = emp_mask | df_src[col].fillna("").astype(str).str.lower().str.contains(eq, regex=False)
                mask = mask & emp_mask
            if eval_q:
                vq = eval_q.lower()
                eval_mask = pd.Series(False, index=df_src.index)
                for col in ("evaluator_user_id", "evaluator_name"):
                    if col in df_src.columns:
                        eval_mask = eval_mask | df_src[col].fillna("").astype(str).str.lower().str.contains(vq, regex=False)
                mask = mask & eval_mask
            return df_src.loc[mask]

        def _make_unique_display_columns(df_src: pd.DataFrame) -> pd.DataFrame:
            df_disp = df_src.copy()
            seen: dict[str, int] = {}
            new_cols: list[str] = []
            for col in df_disp.columns:
                name = str(col)
                count = seen.get(name, 0) + 1
                seen[name] = count
                if count == 1:
                    new_cols.append(name)
                elif name == "No":
                    new_cols.append("No (Peer)")
                else:
                    new_cols.append(f"{name} ({count})")
            df_disp.columns = new_cols
            return df_disp

        exact_pair = dup_pair_map.get(selected_dup_pair) if selected_dup_pair != _NO_PAIR_OPTION else None
        has_filter = exact_pair is not None or bool(emp_query) or bool(eval_query)
        df_rels = ce_result.get("df_relationships")

        if has_filter:
            if exact_pair is not None:
                filter_label = selected_dup_pair
            else:
                parts = []
                if emp_query:
                    parts.append(f"employee={emp_query}")
                if eval_query:
                    parts.append(f"evaluator={eval_query}")
                filter_label = " & ".join(parts)

            if isinstance(df_rels, pd.DataFrame) and len(df_rels) == len(df_export):
                rel_match = _filter_pair_df(df_rels.reset_index(drop=True), exact_pair, emp_query, eval_query)
                df_export_view = df_export.iloc[rel_match.index.tolist()]
            else:
                df_export_view = df_export
                mask = pd.Series(True, index=df_export_view.index)
                if exact_pair is not None:
                    e_id, v_id, _ = exact_pair
                    if "ID" in df_export_view.columns:
                        mask = mask & (df_export_view["ID"].fillna("").astype(str).str.strip().str.upper() == e_id)
                    if "ID Peer" in df_export_view.columns:
                        mask = mask & (df_export_view["ID Peer"].fillna("").astype(str).str.strip().str.upper() == v_id)
                else:
                    if emp_query:
                        eq = emp_query.lower()
                        em = pd.Series(False, index=df_export_view.index)
                        for col in ("ID", "Name"):
                            if col in df_export_view.columns:
                                em = em | df_export_view[col].fillna("").astype(str).str.lower().str.contains(eq, regex=False)
                        mask = mask & em
                    if eval_query:
                        vq = eval_query.lower()
                        vm = pd.Series(False, index=df_export_view.index)
                        for col in ("ID Peer", "Name 's Peer"):
                            if col in df_export_view.columns:
                                vm = vm | df_export_view[col].fillna("").astype(str).str.lower().str.contains(vq, regex=False)
                        mask = mask & vm
                df_export_view = df_export_view.loc[mask]

            st.markdown(
                f"**Preview — {len(df_export_view):,} clean row(s) matching `{filter_label}` "
                f"(showing up to 500 of {len(df_export):,} total)**"
            )
            st.dataframe(_make_unique_display_columns(df_export_view.head(500)), width="stretch", hide_index=True)

            df_raw = ce_result.get("df_raw")
            if isinstance(df_raw, pd.DataFrame) and not df_raw.empty:
                df_raw_match = _filter_pair_df(df_raw, exact_pair, emp_query, eval_query)
                raw_display_cols = [
                    c for c in (
                        "_source_team",
                        "_source_row_number",
                        "employee_user_id",
                        "employee_name",
                        "evaluator_user_id",
                        "evaluator_name",
                        "relationship_type",
                        "year",
                        "evaluation_round",
                        "round",
                        "status",
                    )
                    if c in df_raw_match.columns
                ]
                st.markdown(
                    f"**All Raw Occurrences Matching `{filter_label}` "
                    f"(including duplicates & source team/row — {len(df_raw_match):,} row(s))**"
                )
                if df_raw_match.empty:
                    st.caption("No raw occurrences matched the selected pair/filter.")
                else:
                    st.dataframe(
                        df_raw_match[raw_display_cols].head(500),
                        width="stretch",
                        hide_index=True,
                    )
        else:
            st.markdown(f"**Preview (showing first {min(len(df_export), 200)} of {len(df_export):,} rows)**")
            st.dataframe(_make_unique_display_columns(df_export.head(200)), width="stretch", hide_index=True)

        render_csv_download(
            "Download Collected Relationships CSV",
            df_export,
            file_name=f"collected_relationships_{eval_year}_R{eval_round}.csv",
            key="overview_ce_download_csv_btn",
        )

        st.markdown("**Export to Google Sheet**")
        _DEST_MASTER = "Guarded Master Sheet Upload (A2:N only — preserves O:Z formulas)"
        _DEST_OTHER = "Other Google Sheet (non-Master target)"
        dest_mode = st.radio(
            "Export Destination Mode",
            options=[_DEST_MASTER, _DEST_OTHER],
            index=0,
            horizontal=True,
            key="overview_ce_export_dest_mode",
        )

        if dest_mode == _DEST_MASTER:
            master_sid = str(
                get_dashboard_setting("FINAL_MASTER_SPREADSHEET_ID") or FINAL_MASTER_SPREADSHEET_ID or ""
            ).strip()
            master_gid_raw = str(
                get_dashboard_setting("FINAL_MASTER_WORKSHEET_GID") or FINAL_MASTER_WORKSHEET_GID or ""
            ).strip()
            master_gid = int(master_gid_raw) if master_gid_raw.isdigit() else int(FINAL_MASTER_WORKSHEET_GID)

            st.info(
                f"Master A2:N Guarded Mode — Target: `{master_sid}` (Default GID: `{master_gid}`). "
                "Verifies exact 14-column `A1:N1` headers, updates **ONLY `A2:N`**, and leaves `O:Z` formulas untouched."
            )
            mc1, mc2 = st.columns([3.0, 1.2], vertical_alignment="bottom")
            if mc2.button(
                "Load Master Tabs",
                key="overview_ce_load_master_tabs_btn",
                disabled=not bool(master_sid),
                width="stretch",
            ):
                assert_admin_role(role, "load Master Google Sheet tabs")
                try:
                    gc = client_fn()
                    m_tabs = list_source_spreadsheet_worksheets(gc, master_sid)
                    st.session_state["overview_ce_master_tabs"] = list(m_tabs)
                    st.success(f"Loaded {len(m_tabs)} tab(s) from Master Spreadsheet.")
                except Exception as exc:
                    st.error(f"Could not load Master tabs ({type(exc).__name__}): {exc}")

            loaded_m_tabs = st.session_state.get("overview_ce_master_tabs")
            _DEFAULT_GID_OPT = f"(Default Master Tab — GID {master_gid})"
            if isinstance(loaded_m_tabs, list) and loaded_m_tabs:
                sel_m_tab = mc1.selectbox(
                    "Master Worksheet Tab",
                    options=[_DEFAULT_GID_OPT, *loaded_m_tabs],
                    key="overview_ce_master_tab_select",
                )
                chosen_master_tab = "" if sel_m_tab == _DEFAULT_GID_OPT else str(sel_m_tab).strip()
            else:
                chosen_master_tab = str(
                    mc1.text_input(
                        "Master Worksheet Tab Name (leave blank for default Master GID)",
                        value="",
                        key="overview_ce_master_tab_text",
                    )
                    or ""
                ).strip()

            tab_display = chosen_master_tab or f"GID {master_gid}"
            confirm_master = st.checkbox(
                f"I confirm uploading {len(df_export):,} row(s) to Master Sheet `{master_sid}` → `{tab_display}` (A2:N only, O:Z preserved).",
                value=False,
                key="overview_ce_master_confirm",
            )
            if st.button(
                "Upload to Master Sheet (A2:N Only)",
                key="overview_ce_master_upload_btn",
                type="primary",
                disabled=(not confirm_master or not master_sid),
                width="stretch",
            ):
                assert_admin_role(role, "upload collected relationships to Master Sheet A2:N")
                try:
                    with st.spinner("Uploading A2:N to Master Google Sheet (preserving O:Z formulas)..."):
                        gc = client_fn()
                        export_res = write_relationships_to_master_a_to_n(
                            gc=gc,
                            df_export=df_export,
                            spreadsheet_id=master_sid,
                            worksheet_name=chosen_master_tab,
                            worksheet_gid=master_gid,
                        )
                    st.session_state["overview_ce_export_result"] = export_res
                    record_stage_audit_event(
                        "overview_master_a2n_upload",
                        role,
                        f"Uploaded {export_res['rows_written']} row(s) (A2:N only) to Master "
                        f"{export_res['spreadsheet_id']}::{export_res['worksheet_name']}",
                    )
                except Exception as exc:
                    st.error(f"Master upload failed ({type(exc).__name__}): {exc or repr(exc)}")
        else:
            col_sid, col_load = st.columns([3.5, 1.0], vertical_alignment="bottom")
            raw_target_sid = col_sid.text_input(
                "Target Google Sheet (ID or URL)",
                value=EXPORT_TARGET_SPREADSHEET_ID,
                key="overview_ce_target_sid",
            )
            load_tabs_clicked = col_load.button(
                "Load Sheet Tabs",
                key="overview_ce_load_tabs_btn",
                width="stretch",
            )

            parsed_target_sid = ""
            target_sid_error = ""
            if str(raw_target_sid or "").strip():
                try:
                    parsed_target_sid = parse_spreadsheet_id(raw_target_sid)
                except ValueError as exc:
                    target_sid_error = str(exc)

            if load_tabs_clicked:
                assert_admin_role(role, "load target Google Sheet tabs")
                if target_sid_error or not parsed_target_sid:
                    st.error(target_sid_error or "Please enter a valid target Google Sheet ID or URL.")
                else:
                    try:
                        gc = client_fn()
                        tabs = list_target_spreadsheet_worksheets(gc, parsed_target_sid)
                        st.session_state["overview_ce_tabs"] = list(tabs)
                        st.session_state["overview_ce_tabs_sid"] = parsed_target_sid
                        st.success(f"Loaded {len(tabs)} tab(s) from target spreadsheet.")
                    except Exception as exc:
                        st.session_state["overview_ce_tabs"] = []
                        st.session_state["overview_ce_tabs_sid"] = ""
                        st.error(f"Could not load sheet tabs ({type(exc).__name__}): {exc or repr(exc)}")

            loaded_tabs = (
                st.session_state.get("overview_ce_tabs")
                if (
                    parsed_target_sid
                    and st.session_state.get("overview_ce_tabs_sid") == parsed_target_sid
                )
                else None
            )
            if isinstance(loaded_tabs, list) and loaded_tabs:
                tab_options = [*loaded_tabs, _CUSTOM_TAB_OPTION]
                selected_tab = st.selectbox(
                    "Target Sheet (Tab) Name",
                    options=tab_options,
                    key="overview_ce_tab_select",
                )
                if selected_tab == _CUSTOM_TAB_OPTION:
                    target_tab_name = str(
                        st.text_input(
                            "New / Custom Tab Name",
                            value="master_evaluations_export",
                            key="overview_ce_target_tab",
                        )
                        or ""
                    ).strip()
                else:
                    target_tab_name = str(selected_tab).strip()
            else:
                target_tab_name = str(
                    st.text_input(
                        "Target Sheet (Tab) Name",
                        value="master_evaluations_export",
                        key="overview_ce_target_tab",
                    )
                    or ""
                ).strip()

            if target_sid_error:
                st.warning(target_sid_error)

            confirm_export = st.checkbox(
                f"I confirm exporting {len(df_export):,} row(s) to tab `{target_tab_name or '(blank)'}`.",
                value=False,
                key="overview_ce_export_confirm",
            )
            export_disabled = (
                not confirm_export
                or not parsed_target_sid
                or not target_tab_name
                or bool(target_sid_error)
            )
            if st.button(
                "Export to Google Sheet",
                key="overview_ce_export_btn",
                type="primary",
                disabled=export_disabled,
                width="stretch",
            ):
                assert_admin_role(role, "export collected relationships")
                try:
                    gc = client_fn()
                    export_res = write_relationships_to_google_sheet(
                        gc=gc,
                        df_export=df_export,
                        spreadsheet_id_or_url=parsed_target_sid,
                        worksheet_name=target_tab_name,
                    )
                    st.session_state["overview_ce_export_result"] = export_res
                    record_stage_audit_event(
                        "overview_export",
                        role,
                        f"Exported {export_res['rows_written']} row(s) to "
                        f"{export_res['spreadsheet_id']}::{export_res['worksheet_name']}",
                    )
                except Exception as exc:
                    st.error(f"Export failed ({type(exc).__name__}): {exc or repr(exc)}")

        export_res = st.session_state.get("overview_ce_export_result")
        if isinstance(export_res, dict):
            st.success(
                f"Exported **{export_res['rows_written']:,}** row(s) "
                f"({export_res['columns_written']} columns) to "
                f"**{export_res['spreadsheet_title']}** → tab `{export_res['worksheet_name']}`."
            )
            exp_sid = str(export_res.get("spreadsheet_id", "")).strip()
            if exp_sid:
                st.link_button(
                    "Open Exported Google Sheet",
                    f"https://docs.google.com/spreadsheets/d/{exp_sid}/edit",
                    type="secondary",
                )


def render_overview_page(
    snapshot: dict | None,
    role: str = "viewer",
    report_id: str = "",
    on_cache_clear: Callable[[], None] | None = None,
) -> None:
    """Render the Overview page with live monitoring, Excel fix, and Collect & Export."""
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
    render_overview_collect_export_panel(snapshot, role=role)

    ov_nav = st.columns([1, 3])
    with ov_nav[0]:
        if st.button("← Back to Home", key="overview_back_home_btn", width="stretch"):
            navigate_to_section("Home")
            st.rerun()
