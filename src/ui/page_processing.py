"""Data Processing page: reuses validation/reconciliation + Official Accounting Employee Verification."""

import pandas as pd
import streamlit as st

from src.account_data import load_account_employees, load_account_employees_from_sheet
from src.config import ACCOUNT_SPREADSHEET_ID, ACCOUNT_WORKSHEET_NAME
from src.employee_verification import (
    STATUS_INCONSISTENT,
    STATUS_OFFICIALLY_RESIGNED,
    STATUS_POTENTIALLY_RESIGNED,
    apply_approved_employee_updates,
    build_employee_update_preview,
    check_employees_against_accounting,
)
from src.formalize_dashboard import (
    assert_admin_role,
    compute_reconcile_input_hash,
    run_formalize_validation_and_reconciliation,
)
from src.monitoring_dashboard import get_dashboard_setting
from src.sheets_client import get_authenticated_gspread_client
from src.ui.components import (
    is_admin_role,
    render_kpi_strip,
    render_readonly_notice,
    render_section_header,
)
from src.ui.tab_formalize import (
    init_formalize_wizard_state,
    invalidate_from_reconciliation,
    render_step_2_validate_reconcile,
    render_step_3_review,
)
from src.workflow_state import (
    compute_workflow_stage_statuses,
    navigate_to_section,
    record_stage_audit_event,
)


def render_processing_page(snapshot: dict | None, role: str | None) -> None:
    """Render Data Processing: validation/reconciliation + Official Accounting Verification."""
    init_formalize_wizard_state()
    if isinstance(snapshot, dict) and isinstance(snapshot.get("global_direct_reports"), dict):
        st.session_state["tab2_overview_direct_reports"] = snapshot["global_direct_reports"]
    admin = is_admin_role(role)
    workflow = compute_workflow_stage_statuses(snapshot)
    stage_info = workflow["stages"]["Data Processing"]

    render_section_header(
        "Data Processing",
        subtitle="Clean and validate collected updates against the updated working baseline so the dataset is ready for Export.",
        badge_status=stage_info["status"],
    )

    if not admin:
        render_readonly_notice("Data Processing")

    df_u_live = st.session_state.get("tab2_df_users")
    df_coll_live = st.session_state.get("tab2_df_collected")
    val_rec_live = st.session_state.get("tab2_validation_reconcile")
    r_sum_live = (val_rec_live or {}).get("reconciliation", {}).get("summary", {}) if isinstance(val_rec_live, dict) else {}
    df_ready_live = (val_rec_live or {}).get("reconciliation", {}).get("df_updated_master") if isinstance(val_rec_live, dict) else None
    ready_count = len(df_ready_live) if df_ready_live is not None and hasattr(df_ready_live, "__len__") else 0
    is_confirmed_live = (
        bool(st.session_state.get("tab2_review_confirmed", False))
        and str(st.session_state.get("tab2_review_confirmed_hash") or "") == str(st.session_state.get("tab2_reconcile_input_hash") or "")
        and bool(st.session_state.get("tab2_reconcile_input_hash"))
    )
    render_kpi_strip([
        {"label": "Working Baseline Users", "value": f"{len(df_u_live):,}" if df_u_live is not None else "0"},
        {"label": "Collected Master Rows", "value": f"{len(df_coll_live):,}" if df_coll_live is not None else "0"},
        {"label": "Cleaned Ready Rows", "value": f"{ready_count:,}" if val_rec_live is not None else "Pending"},
        {"label": "Conflicts", "value": f"{int(r_sum_live.get('conflict_rows', 0) or 0):,}" if val_rec_live is not None else "0"},
        {"label": "Rejected Rows", "value": f"{int(r_sum_live.get('rejected_rows', 0) or 0):,}" if val_rec_live is not None else "0"},
        {"label": "Export Sign-Off", "value": "Confirmed" if is_confirmed_live else "Pending"},
    ])

    tab_val, tab_acc = st.tabs([
        "Validation, Reconciliation & Staging Fixes",
        "Official Employee Verification (Accounting Dept)",
    ])

    with tab_val:
        if admin:
            pending_subview = st.session_state.pop("_pending_processing_subview", None)
            if pending_subview in ("Validate & Reconcile", "Review & Fix Issues"):
                st.session_state["processing_subview_radio"] = pending_subview
            mode = st.radio(
                "Processing View",
                options=["Validate & Reconcile", "Review & Fix Issues"],
                index=0 if int(st.session_state.get("tab2_step", 2)) == 2 else 1,
                horizontal=True,
                key="processing_subview_radio",
            )
            if mode == "Validate & Reconcile":
                st.session_state["tab2_step"] = 2
                render_step_2_validate_reconcile(role)
            else:
                st.session_state["tab2_step"] = 3
                render_step_3_review(role=role)
        else:
            val_rec = st.session_state.get("tab2_validation_reconcile")
            if isinstance(val_rec, dict):
                v_sum = (val_rec.get("validation") or {}).get("summary", {})
                r_sum = (val_rec.get("reconciliation") or {}).get("summary", {})
                render_kpi_strip([
                    {"label": "Collected Rows", "value": r_sum.get("collected_records", 0)},
                    {"label": "Updated", "value": r_sum.get("updated_records", 0)},
                    {"label": "Added", "value": r_sum.get("added_records", 0)},
                    {"label": "Conflicts", "value": r_sum.get("conflict_rows", 0)},
                    {"label": "Missing Employee IDs", "value": v_sum.get("missing_employee_id", 0)},
                ])
            else:
                st.info("Validation & reconciliation has not been executed in this session yet.")

    with tab_acc:
        _render_accounting_verification_panel(role, admin)

    # Re-evaluate workflow state after Step 2/3 interactions in this run so Sign-Off and Next buttons reflect fresh validation results
    workflow = compute_workflow_stage_statuses(st.session_state)
    stage_info = workflow["stages"]["Data Processing"]
    val_rec_live = st.session_state.get("tab2_validation_reconcile") or st.session_state.get("tab2_val_rec")
    current_r_hash = str(st.session_state.get("tab2_reconcile_input_hash") or "")
    is_confirmed_live = (
        bool(st.session_state.get("tab2_review_confirmed", False))
        and bool(current_r_hash)
        and str(st.session_state.get("tab2_review_confirmed_hash") or "") == current_r_hash
    )
    processing_completed = (
        stage_info["status"] == "Completed"
        and bool(workflow.get("reconcile_fresh"))
        and bool(current_r_hash)
    )
    if admin and processing_completed:
        with st.container(border=True):
            st.markdown("**Review Sign-Off (Required Before Export)**")
            is_already_confirmed = (
                bool(st.session_state.get("tab2_review_confirmed", False))
                and str(st.session_state.get("tab2_review_confirmed_hash") or "") == current_r_hash
            )
            confirmed_ready = st.checkbox(
                "I have reviewed missing/inconsistent data and confirm the consolidated dataset is ready for export.",
                value=is_already_confirmed,
                key=f"processing_review_confirm_chk_{current_r_hash[:8]}",
            )
            if confirmed_ready != is_already_confirmed:
                st.session_state["tab2_review_confirmed"] = bool(confirmed_ready)
                st.session_state["tab2_review_confirmed_hash"] = current_r_hash if confirmed_ready else ""
                if confirmed_ready:
                    record_stage_audit_event(
                        "review_confirmation",
                        role,
                        "Admin confirmed consolidated dataset is ready for export",
                        data_hash=current_r_hash,
                    )
            if confirmed_ready:
                st.success("Dataset confirmed ready for Configurable Export.")
            is_confirmed_live = bool(confirmed_ready)
    elif admin:
        with st.container(border=True):
            st.markdown("**Review Sign-Off (Locked Until Validation Passes)**")
            if val_rec_live is None:
                st.caption("Run **Validation & Reconciliation** above to inspect data quality and unlock Export Sign-Off.")
            else:
                st.caption(
                    f"Resolve remaining blocking issues ({stage_info['detail']}) in **Review & Fix Issues** "
                    "to unlock Export Sign-Off."
                )

    step_now = int(st.session_state.get("tab2_step", 2))
    show_to_review = admin and step_now == 2 and val_rec_live is not None
    show_to_validate = admin and step_now == 3
    nav_cols = st.columns(3) if (show_to_review or show_to_validate) else st.columns([1, 2, 1])
    with nav_cols[0]:
        if show_to_validate:
            if st.button("← Back to Validate & Reconcile", key="processing_to_validate_btn", width="stretch"):
                st.session_state["tab2_step"] = 2
                st.session_state["_pending_processing_subview"] = "Validate & Reconcile"
                st.rerun()
        else:
            if st.button("← Back to Collect Updates", key="processing_back_collect_btn", width="stretch"):
                st.session_state["tab2_step"] = 1
                navigate_to_section("Collect Updates")
                st.rerun()
    if show_to_review:
        with nav_cols[1]:
            if st.button(
                "Next: Review & Fix Issues →",
                key="processing_to_review_btn",
                type="secondary" if is_confirmed_live else "primary",
                width="stretch",
            ):
                st.session_state["tab2_step"] = 3
                st.session_state["_pending_processing_subview"] = "Review & Fix Issues"
                st.rerun()
    elif show_to_validate:
        with nav_cols[1]:
            if st.button("← Back to Collect Updates", key="processing_back_collect_btn", width="stretch"):
                st.session_state["tab2_step"] = 1
                navigate_to_section("Collect Updates")
                st.rerun()
    with nav_cols[2]:
        export_ready = bool(processing_completed and is_confirmed_live)
        if st.button(
            "Next: Export →",
            key="processing_next_export_btn",
            type="primary" if export_ready else "secondary",
            disabled=not export_ready,
            help=(
                "Proceed to Configurable Export."
                if export_ready
                else "Complete validation with 0 blocking errors and check Review Sign-Off above first."
            ),
            width="stretch",
        ):
            navigate_to_section("Export")
            st.rerun()


def filter_official_verification_df(
    df_check: pd.DataFrame,
    *,
    status_filter: list[str] | None = None,
    selected_ids: list[str] | None = None,
    id_query: str = "",
    selected_names: list[str] | None = None,
    name_query: str = "",
) -> pd.DataFrame:
    """Filter Official Employee Verification DataFrame by status, selected/typed ID, and selected/typed name."""
    if df_check.empty:
        return df_check

    mask = pd.Series(True, index=df_check.index)
    if status_filter and "verification_status" in df_check.columns:
        mask &= df_check["verification_status"].isin(status_filter)

    if selected_ids and "user_id" in df_check.columns:
        want_ids = {str(v).strip() for v in selected_ids if str(v).strip()}
        mask &= df_check["user_id"].astype(str).str.strip().isin(want_ids)

    clean_id_q = str(id_query or "").strip().lower()
    if clean_id_q and "user_id" in df_check.columns:
        mask &= df_check["user_id"].astype(str).str.lower().str.contains(clean_id_q, regex=False, na=False)

    roster_col = (
        df_check["roster_name"].astype(str).str.strip()
        if "roster_name" in df_check.columns
        else pd.Series("", index=df_check.index)
    )
    acc_col = (
        df_check["accounting_name"].astype(str).str.strip()
        if "accounting_name" in df_check.columns
        else pd.Series("", index=df_check.index)
    )

    if selected_names:
        want_names = {str(v).strip().lower() for v in selected_names if str(v).strip()}
        mask &= roster_col.str.lower().isin(want_names) | acc_col.str.lower().isin(want_names)

    clean_name_q = str(name_query or "").strip().lower()
    if clean_name_q:
        mask &= (
            roster_col.str.lower().str.contains(clean_name_q, regex=False, na=False)
            | acc_col.str.lower().str.contains(clean_name_q, regex=False, na=False)
        )

    return df_check[mask]


def _render_accounting_verification_panel(role: str | None, admin: bool) -> None:
    df_users = st.session_state.get("tab2_df_users")
    df_collected = st.session_state.get("tab2_df_collected")
    if df_users is None or df_users.empty:
        st.info("Load baseline checkpoints in **Collect Updates** before running Accounting verification.")
        return

    st.markdown("**Official Employee Verification (Accounting Department)**")
    st.caption(
        "Matches Employee ID (`Code`) against official Accounting records and checks Name, Team, and Resign Date when present. "
        "Employees absent from the latest Accounting list are flagged as `POTENTIALLY_RESIGNED` and require manual verification."
    )

    acc_sid = get_dashboard_setting("ACCOUNT_SPREADSHEET_ID", ACCOUNT_SPREADSHEET_ID)
    acc_ws = get_dashboard_setting("ACCOUNT_WORKSHEET_NAME", ACCOUNT_WORKSHEET_NAME) or None

    if admin:
        src_col1, src_col2 = st.columns(2)
        with src_col1:
            if st.button(
                "1. User Check (Accounting Google Sheet)",
                key="acc_check_sheet_btn",
                disabled=not acc_sid,
                type="primary",
                width="stretch",
            ):
                assert_admin_role(role, "run Accounting employee check")
                try:
                    gc = get_authenticated_gspread_client()
                    acc_data = load_account_employees_from_sheet(
                        gc, spreadsheet_id=acc_sid, target_worksheet=acc_ws
                    )
                    st.session_state["tab2_accounting_records"] = acc_data.get("records_by_id") or {}
                    st.session_state["tab2_accounting_working_ids"] = {
                        str(u).strip().upper() for u in (acc_data.get("working_ids") or set())
                    }
                    st.session_state["tab2_accounting_detected_columns"] = list(
                        acc_data.get("detected_columns") or []
                    )
                    res = check_employees_against_accounting(df_users, acc_data, df_collected=df_collected)
                    st.session_state["acc_verification_result"] = res
                    st.session_state["acc_preview_result"] = None
                    record_stage_audit_event(
                        "accounting_check",
                        role,
                        f"Checked {res['summary']['total_checked']} IDs via {res['source_file']}",
                    )
                except Exception as exc:
                    st.error(f"Accounting Sheet check failed: {exc}")

        with src_col2:
            if st.button(
                "1. User Check (Local Account Excel)",
                key="acc_check_local_btn",
                width="stretch",
            ):
                assert_admin_role(role, "run local Accounting employee check")
                try:
                    acc_data = load_account_employees()
                    st.session_state["tab2_accounting_records"] = acc_data.get("records_by_id") or {}
                    st.session_state["tab2_accounting_working_ids"] = {
                        str(u).strip().upper() for u in (acc_data.get("working_ids") or set())
                    }
                    st.session_state["tab2_accounting_detected_columns"] = list(
                        acc_data.get("detected_columns") or []
                    )
                    res = check_employees_against_accounting(df_users, acc_data, df_collected=df_collected)
                    st.session_state["acc_verification_result"] = res
                    st.session_state["acc_preview_result"] = None
                    record_stage_audit_event(
                        "accounting_check",
                        role,
                        f"Checked {res['summary']['total_checked']} IDs via {res['source_file']}",
                    )
                except Exception as exc:
                    st.error(f"Local Accounting check failed: {exc}")

    acc_res = st.session_state.get("acc_verification_result")
    if not isinstance(acc_res, dict):
        return

    s = acc_res["summary"]
    render_kpi_strip([
        {"label": "Checked", "value": s["total_checked"]},
        {"label": "Matched", "value": s["matched"]},
        {"label": "Potentially Resigned", "value": s["potentially_resigned"]},
        {"label": "Officially Resigned", "value": s["officially_resigned"]},
        {"label": "Inconsistent", "value": s["inconsistent"]},
        {"label": "Unmatched", "value": s["unmatched"]},
    ])

    df_check = acc_res["df_check"]
    id_options = (
        sorted({str(v).strip() for v in df_check["user_id"].tolist() if str(v).strip()})
        if not df_check.empty and "user_id" in df_check.columns
        else []
    )
    name_options_set: set[str] = set()
    if not df_check.empty:
        for col_name in ("roster_name", "accounting_name"):
            if col_name in df_check.columns:
                name_options_set |= {str(v).strip() for v in df_check[col_name].tolist() if str(v).strip()}
    name_options = sorted(name_options_set)

    status_filter = st.multiselect(
        "Filter Verification Status",
        options=sorted(df_check["verification_status"].unique().tolist()) if not df_check.empty else [],
        default=[],
        key="acc_status_filter",
    )
    f_col1, f_col2, f_col3, f_col4 = st.columns(4)
    with f_col1:
        selected_ids = st.multiselect(
            "Select User ID(s)",
            options=id_options,
            default=[],
            key="acc_id_select",
        )
    with f_col2:
        id_query = st.text_input(
            "Type User ID",
            value="",
            placeholder="e.g. G4A-119",
            key="acc_id_search",
        )
    with f_col3:
        selected_names = st.multiselect(
            "Select Name(s)",
            options=name_options,
            default=[],
            key="acc_name_select",
        )
    with f_col4:
        name_query = st.text_input(
            "Type Name",
            value="",
            placeholder="Search roster or accounting name...",
            key="acc_name_search",
        )

    df_view = filter_official_verification_df(
        df_check,
        status_filter=status_filter,
        selected_ids=selected_ids,
        id_query=id_query,
        selected_names=selected_names,
        name_query=name_query,
    )
    st.caption(f"Showing **{len(df_view)}** of **{len(df_check)}** employee record(s).")
    st.dataframe(df_view, width="stretch", hide_index=True)

    # 2. User Preview & 3. User Update
    actionable = (
        df_check[
            df_check["verification_status"].isin([
                STATUS_INCONSISTENT,
                STATUS_OFFICIALLY_RESIGNED,
                STATUS_POTENTIALLY_RESIGNED,
            ])
        ]
        if not df_check.empty
        else pd.DataFrame()
    )
    if actionable.empty:
        st.success("All checked employees match official Accounting records with zero pending updates.")
        return

    if not admin:
        return

    st.markdown("**2. User Preview & 3. User Update**")
    selected_ids = st.multiselect(
        "Select Employee IDs to Approve for Preview / Update",
        options=actionable["user_id"].tolist(),
        key="acc_approved_ids_ms",
    )
    confirm_pot_resigned = st.checkbox(
        "I have manually verified that selected `POTENTIALLY_RESIGNED` employees have resigned",
        value=False,
        key="acc_confirm_pot_resigned_chk",
    )

    if st.button(
        "2. Preview Approved Updates",
        key="acc_preview_btn",
        disabled=not selected_ids,
    ):
        prev = build_employee_update_preview(
            df_users,
            df_check,
            approved_user_ids=selected_ids,
            mark_potentially_resigned=confirm_pot_resigned,
        )
        st.session_state["acc_preview_result"] = prev

    prev_res = st.session_state.get("acc_preview_result")
    if isinstance(prev_res, dict) and not prev_res["df_preview"].empty:
        st.dataframe(prev_res["df_preview"], width="stretch", hide_index=True)
        if st.button(
            "3. Apply Approved User Updates to Source of Truth",
            key="acc_apply_update_btn",
            type="primary",
        ):
            assert_admin_role(role, "apply approved employee updates")
            applied = apply_approved_employee_updates(
                role=role,
                df_standardized_users=df_users,
                preview_result=prev_res,
                original_users_backup=st.session_state.get("tab2_df_users_original"),
                audit_log=st.session_state.get("tab2_user_audit_log"),
            )
            st.session_state["tab2_df_users_original"] = applied["original_users_backup"]
            st.session_state["tab2_df_users"] = applied["df_updated_users"]
            st.session_state["tab2_user_audit_log"] = applied["audit_log"]
            invalidate_from_reconciliation()

            # Re-run validation & reconciliation if collected data exists so SSOT stays fresh
            df_master = (
                st.session_state.get("tab2_df_master_baseline")
                if st.session_state.get("tab2_df_master_baseline") is not None
                else st.session_state.get("tab2_df_master")
            )
            if df_master is None and df_collected is not None:
                df_master = df_collected
            if df_master is not None and df_collected is not None:
                inc_u = bool(st.session_state.get("tab2_include_unreturned", False))
                inc_c = bool(st.session_state.get("tab2_include_conflicted_baseline", False))
                new_vr = run_formalize_validation_and_reconciliation(
                    df_collected=df_collected,
                    df_master_baseline=df_master,
                    df_standardized_users=applied["df_updated_users"],
                    include_unreturned=inc_u,
                    include_conflicted_baseline=inc_c,
                )
                new_hash = compute_reconcile_input_hash(
                    applied["df_updated_users"], df_master, df_collected, inc_u, inc_c
                )
                st.session_state["tab2_validation_reconcile"] = new_vr
                st.session_state["tab2_reconcile_input_hash"] = new_hash
            else:
                new_hash = ""

            record_stage_audit_event(
                "accounting_verification",
                role,
                f"Applied {applied['applied_count']} approved user update(s)",
                data_hash=new_hash,
            )
            st.session_state["acc_preview_result"] = None
            st.success(f"Applied {applied['applied_count']} approved update(s) and preserved audit trail.")
            st.rerun()

    audit_log = st.session_state.get("tab2_user_audit_log") or []
    if audit_log:
        with st.expander(f"User Update Audit Trail ({len(audit_log)})", expanded=False):
            st.dataframe(pd.DataFrame(audit_log), width="stretch", hide_index=True)
