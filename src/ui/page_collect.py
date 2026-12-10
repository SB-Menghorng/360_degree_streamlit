"""Collect Updates page: summary, source/scope/team configuration, and non-destructive merge."""

import pandas as pd
import streamlit as st

from src.account_data import (
    load_account_employees_from_bytes,
    sync_account_excel_to_google_sheet,
)
from src.config import (
    ACCOUNT_SPREADSHEET_ID,
    ACCOUNT_WORKSHEET_NAME,
    CHECKPOINT_MASTER_TAB,
    CHECKPOINT_SPREADSHEET_ID,
    CHECKPOINT_USERS_TAB,
    CHECKPOINTS_DIR,
    COLLECTED_CACHE_SPREADSHEET_ID,
    COLLECTED_CACHE_WORKSHEET_NAME,
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    now_phnom_penh,
)
from src.formalize_dashboard import (
    assert_admin_role,
    collect_selected_teams_and_merge,
    consolidate_unique_master_evaluations,
    extract_working_users_from_collected_relationships,
    filter_collected_active_cycle,
    load_checkpoints_from_local,
    load_checkpoints_from_sheets,
    load_checkpoints_from_uploads,
    load_collected_teams_from_sheet,
    plan_team_collection,
    save_collected_teams_to_sheet,
    sync_updated_baseline_to_sheet,
    update_baseline_users_from_collected,
)
from src.monitoring_dashboard import get_dashboard_setting
from src.registry import load_spreadsheet_registry
from src.sheets_client import get_authenticated_gspread_client
from src.ui.components import is_admin_role, render_kpi_strip, render_readonly_notice, render_section_header
from src.ui.tab_formalize import (
    _resolve_accounting_records,
    init_formalize_wizard_state,
    invalidate_from_checkpoints,
    invalidate_from_collection,
)
from src.workflow_state import (
    compute_workflow_stage_statuses,
    navigate_to_section,
    record_stage_audit_event,
)


def _extract_incomplete_teams(snapshot: dict | None) -> set[str] | None:
    if not isinstance(snapshot, dict):
        return None
    df_tracker = (snapshot.get("reports") or {}).get("project_tracker")
    if df_tracker is None or df_tracker.empty or "Team Name" not in df_tracker.columns:
        return None
    status_col = "Team Progress Status"
    if status_col not in df_tracker.columns:
        return None
    incomplete = df_tracker[df_tracker[status_col].astype(str).str.strip().str.upper() != "COMPLETED"]
    return {str(v).strip() for v in incomplete["Team Name"].tolist() if str(v).strip()}


def _extract_overview_employment_sets(snapshot: dict | None) -> tuple[set[str], set[str]]:
    """Extract WORKING and NOT_WORKING employee ID sets from the 4A Overview snapshot."""
    if not isinstance(snapshot, dict):
        return set(), set()
    df_members = (snapshot.get("reports") or {}).get("member_progress")
    if df_members is None or df_members.empty:
        return set(), set()
    if "Employee ID" not in df_members.columns or "Employment Status" not in df_members.columns:
        return set(), set()
    working: set[str] = set()
    not_working: set[str] = set()
    for _, row in df_members.iterrows():
        uid = str(row.get("Employee ID", "")).strip().upper()
        emp_st = str(row.get("Employment Status", "")).strip().upper()
        if not uid:
            continue
        if emp_st == "WORKING":
            working.add(uid)
        elif emp_st == "NOT_WORKING":
            not_working.add(uid)
    return working, not_working


def render_collect_page(snapshot: dict | None, role: str | None) -> None:
    """Render the dedicated Collect Updates page for Admin and read-only Viewer."""
    init_formalize_wizard_state()
    admin = is_admin_role(role)
    workflow = compute_workflow_stage_statuses(snapshot)
    stage_info = workflow["stages"]["Collect Updates"]

    render_section_header(
        "Collect Updates",
        subtitle="Configure baseline checkpoints and team collection scope while preserving existing cached data.",
        badge_status=stage_info["status"],
    )

    if not admin:
        render_readonly_notice("Collect Updates")

    # 4A Completion Readiness Banner
    if isinstance(snapshot, dict):
        s_sum = snapshot.get("summary") or {}
        st.caption(
            f"4A Overview Snapshot (`{snapshot.get('run_id', 'loaded')}`): "
            f"Teams Completed `{s_sum.get('Teams Completed', 'N/A')}` / `{s_sum.get('Total Discovered Teams', 'N/A')}` • "
            f"Open Issues `{s_sum.get('Total Issues', 'N/A')}`"
        )
    else:
        st.info("4A Overview snapshot is not loaded yet. Complete 4A monitoring in **2. Overview** before finalizing updates.")

    # Ensure registry is loaded for team summary & selection
    registry = st.session_state.get("tab2_registry")
    if not isinstance(registry, dict) or not registry:
        try:
            registry = load_spreadsheet_registry()
            st.session_state["tab2_registry"] = registry
        except Exception:
            registry = {}

    # 3.1 Baseline Checkpoints (needed by Data Processing)
    with st.container(border=True):
        st.subheader("3.1 Baseline Checkpoints (Canonical Roster & Master Baseline)")
        default_cp_sheet_id = get_dashboard_setting("CHECKPOINT_SPREADSHEET_ID", CHECKPOINT_SPREADSHEET_ID)
        st.session_state.setdefault("collect_cp_sheet_id", str(default_cp_sheet_id or ""))
        st.session_state.setdefault("collect_cp_users_tab", str(CHECKPOINT_USERS_TAB or "user"))
        st.session_state.setdefault("collect_cp_master_tab", str(CHECKPOINT_MASTER_TAB or "master_evaluations"))

        has_cp = (
            st.session_state.get("tab2_df_users") is not None
            and (
                st.session_state.get("tab2_df_master_baseline") is not None
                or st.session_state.get("tab2_df_master") is not None
            )
        )
        if has_cp:
            df_m_disp = (
                st.session_state.get("tab2_df_master_baseline")
                if st.session_state.get("tab2_df_master_baseline") is not None
                else st.session_state.get("tab2_df_master")
            )
            st.success(
                f"Checkpoints loaded ({st.session_state.get('tab2_checkpoint_source') or 'Session'}): "
                f"`{len(st.session_state['tab2_df_users'])}` user(s), "
                f"`{len(df_m_disp)}` baseline row(s)."
            )
        else:
            st.info("Load baseline checkpoints (`standardized_users` and `master_evaluations`) before Data Processing.")

        if admin:
            with st.expander("Configure Baseline Google Sheet", expanded=False):
                b_c1, b_c2 = st.columns([3, 1], vertical_alignment="bottom")
                cfg_cp_sheet_id = str(
                    b_c1.text_input(
                        "Baseline Spreadsheet ID",
                        key="collect_cp_sheet_id",
                        help="Google Spreadsheet ID containing the canonical user roster and master baseline tabs.",
                    )
                    or ""
                ).strip()
                b_c2.link_button(
                    "Open Sheet",
                    url=(
                        f"https://docs.google.com/spreadsheets/d/{cfg_cp_sheet_id}"
                        if cfg_cp_sheet_id
                        else "https://docs.google.com/spreadsheets/"
                    ),
                    disabled=not cfg_cp_sheet_id,
                    width="stretch",
                )
                t_c1, t_c2 = st.columns(2)
                cfg_cp_users_tab = str(
                    t_c1.text_input(
                        "Users Tab Name",
                        key="collect_cp_users_tab",
                    )
                    or CHECKPOINT_USERS_TAB
                ).strip()
                cfg_cp_master_tab = str(
                    t_c2.text_input(
                        "Master Baseline Tab Name",
                        key="collect_cp_master_tab",
                    )
                    or CHECKPOINT_MASTER_TAB
                ).strip()

            cp_c1, cp_c2 = st.columns(2)
            with cp_c1:
                if st.button(
                    "Load Checkpoints from Google Sheet",
                    key="collect_load_sheet_cp_btn",
                    type="primary" if not has_cp else "secondary",
                    disabled=not cfg_cp_sheet_id,
                    width="stretch",
                ):
                    assert_admin_role(role, "load checkpoints from Google Sheet")
                    try:
                        gc = get_authenticated_gspread_client()
                        df_u, df_m = load_checkpoints_from_sheets(
                            spreadsheet_id=cfg_cp_sheet_id,
                            users_tab=cfg_cp_users_tab,
                            master_tab=cfg_cp_master_tab,
                            gc=gc,
                        )
                        st.session_state["tab2_df_users"] = df_u
                        st.session_state["tab2_df_master"] = df_m
                        st.session_state["tab2_df_master_baseline"] = df_m
                        st.session_state["tab2_checkpoint_source"] = f"Google Sheet ({cfg_cp_sheet_id})"
                        st.session_state["tab2_checkpoint_error"] = ""
                        invalidate_from_checkpoints()
                        record_stage_audit_event("checkpoints", role, f"Loaded {len(df_u)} users from Google Sheet")
                    except Exception as exc:
                        st.session_state["tab2_checkpoint_error"] = str(exc)
            with cp_c2:
                if st.button("Load Local Checkpoints", key="collect_load_local_cp_btn", width="stretch"):
                    assert_admin_role(role, "load local checkpoints")
                    try:
                        df_u, df_m = load_checkpoints_from_local(CHECKPOINTS_DIR)
                        st.session_state["tab2_df_users"] = df_u
                        st.session_state["tab2_df_master"] = df_m
                        st.session_state["tab2_df_master_baseline"] = df_m
                        st.session_state["tab2_checkpoint_source"] = f"Local ({CHECKPOINTS_DIR})"
                        st.session_state["tab2_checkpoint_error"] = ""
                        invalidate_from_checkpoints()
                        record_stage_audit_event("checkpoints", role, f"Loaded {len(df_u)} users from local checkpoints")
                    except Exception as exc:
                        st.session_state["tab2_checkpoint_error"] = str(exc)

            with st.expander("Or Upload Checkpoint CSVs Manually"):
                up_u = st.file_uploader("standardized_users.csv", type=["csv"], key="collect_up_users")
                up_m = st.file_uploader("master_evaluations.csv", type=["csv"], key="collect_up_master")
                if st.button(
                    "Use Uploaded CSVs",
                    key="collect_use_uploads_btn",
                    disabled=(up_u is None or up_m is None),
                ):
                    assert_admin_role(role, "load uploaded checkpoints")
                    try:
                        df_u, df_m = load_checkpoints_from_uploads(up_u, up_m)
                        st.session_state["tab2_df_users"] = df_u
                        st.session_state["tab2_df_master"] = df_m
                        st.session_state["tab2_df_master_baseline"] = df_m
                        st.session_state["tab2_checkpoint_source"] = "Manual CSV Upload"
                        st.session_state["tab2_checkpoint_error"] = ""
                        invalidate_from_checkpoints()
                    except Exception as exc:
                        st.session_state["tab2_checkpoint_error"] = str(exc)

        if st.session_state.get("tab2_checkpoint_error"):
            st.error(st.session_state["tab2_checkpoint_error"])

    # 3.1 Collection Summary + 3.2 Configuration + 3.3 Behavior
    all_teams = sorted(registry.keys())
    df_existing = st.session_state.get("tab2_df_collected")
    incomplete_teams = _extract_incomplete_teams(snapshot)

    with st.container(border=True):
        st.subheader("3.2 Team Collection Scope & Execution")
        has_existing_data = bool(
            df_existing is not None
            and not df_existing.empty
            and "_source_team" in df_existing.columns
            and df_existing["_source_team"].astype(str).str.strip().ne("").any()
        )
        source_options = (
            ["Reuse existing collected data", "Re-collect updates from source"]
            if has_existing_data
            else ["Re-collect updates from source"]
        )
        if not has_existing_data and st.session_state.get("collect_source_mode_radio") == "Reuse existing collected data":
            st.session_state.pop("collect_source_mode_radio", None)

        cfg_c1, cfg_c2 = st.columns(2)
        with cfg_c1:
            source_choice = st.radio(
                "Collection Source",
                options=source_options,
                index=0,
                horizontal=True,
                key="collect_source_mode_radio",
                disabled=not admin,
            )
            if not has_existing_data:
                st.caption("No existing team collection is staged yet — collect from source or load Cloud Cache below.")
        source_mode = "reuse" if source_choice == "Reuse existing collected data" else "recollect"

        with cfg_c2:
            scope_choice = st.radio(
                "Collection Scope",
                options=["Collect all teams", "Collect only incomplete teams"],
                index=0,
                horizontal=True,
                key="collect_scope_mode_radio",
                disabled=not admin,
            )
        scope_mode = "incomplete_only" if scope_choice == "Collect only incomplete teams" else "all"

        select_all = st.checkbox(
            "Select All Teams",
            value=True,
            key="collect_select_all_chk",
            disabled=not admin,
        )
        default_sel = all_teams if select_all else st.session_state.get("collect_selected_teams", [])
        selected_teams = st.multiselect(
            "Team Selection",
            options=all_teams,
            default=default_sel,
            key="collect_selected_teams_ms",
            disabled=(not admin or select_all),
        )
        effective_selection = all_teams if select_all else selected_teams

        replace_all = False
        if source_mode == "recollect" and admin:
            replace_all = st.checkbox(
                "Replace entire existing collection (unchecked = merge selected teams only)",
                value=False,
                key="collect_replace_all_chk",
            )

        plan = plan_team_collection(
            registry=registry,
            df_existing_collected=df_existing,
            source_mode=source_mode,
            scope_mode=scope_mode,
            selected_teams=effective_selection,
            incomplete_teams=incomplete_teams,
        )

        active_source_label = st.session_state.get("tab2_collection_source") or "Not Loaded"
        render_kpi_strip([
            {"label": "Total Available Teams", "value": plan["total_available"]},
            {"label": "Selected Teams", "value": plan["selected_count"]},
            {"label": "Reused (0 API Calls)", "value": len(plan["teams_to_reuse"])},
            {"label": "To Collect (Live API)", "value": len(plan["teams_to_fetch"])},
            {"label": "Status", "value": stage_info["status"]},
        ])
        st.caption(
            f"Active Collection Source: `{active_source_label}` • "
            f"Cached Teams: `{len(plan['cached_teams'])}` • "
            f"Staged Rows: `{len(df_existing) if df_existing is not None else 0}`"
        )

        with st.expander("Preview Reuse vs. Re-Collect Plan", expanded=False):
            p_c1, p_c2 = st.columns(2)
            p_c1.markdown(f"**Reused Teams ({len(plan['teams_to_reuse'])}):**")
            p_c1.write(plan["teams_to_reuse"][:25] if plan["teams_to_reuse"] else ["None"])
            p_c2.markdown(f"**Teams to Fetch ({len(plan['teams_to_fetch'])}):**")
            p_c2.write(plan["teams_to_fetch"][:25] if plan["teams_to_fetch"] else ["None"])

        if admin:
            cache_sid = get_dashboard_setting(
                "COLLECTED_CACHE_SPREADSHEET_ID", COLLECTED_CACHE_SPREADSHEET_ID
            )
            btn_c1, btn_c2 = st.columns(2)
            with btn_c1:
                if st.button(
                    "Load Cached Collection from Google Sheet",
                    key="collect_load_cache_btn",
                    disabled=not cache_sid,
                    width="stretch",
                ):
                    assert_admin_role(role, "load cached team collection")
                    try:
                        gc = get_authenticated_gspread_client()
                        df_c = load_collected_teams_from_sheet(
                            spreadsheet_id=cache_sid,
                            worksheet_name=COLLECTED_CACHE_WORKSHEET_NAME,
                            gc=gc,
                        )
                        if df_c is not None and not df_c.empty:
                            st.session_state["tab2_df_collected"] = df_c
                            st.session_state["tab2_collection_errors"] = []
                            st.session_state["tab2_collection_source"] = f"Cloud Cache ({COLLECTED_CACHE_WORKSHEET_NAME})"
                            st.session_state["tab2_collection_meta"] = {}
                            invalidate_from_collection()
                            record_stage_audit_event("collection", role, f"Loaded {len(df_c)} cached rows")
                        else:
                            st.warning("Cloud cache sheet is empty.")
                    except Exception as exc:
                        st.error(f"Failed to load cloud cache: {exc}")

            with btn_c2:
                if st.button(
                    "Execute Collection Plan",
                    key="collect_execute_btn",
                    type="primary",
                    disabled=(not registry or (source_mode == "reuse" and not plan["teams_to_fetch"])),
                    width="stretch",
                ):
                    assert_admin_role(role, "collect team evaluations")
                    with st.status("Executing Team Collection Plan...", expanded=True) as status_box:
                        steps_box = st.empty()
                        prog = st.progress(0.0, text="Preparing collection plan...")
                        log_box = st.empty()
                        log_lines: list[str] = []

                        def _render_csteps(step_idx: int, detail: str = "") -> None:
                            s1 = "[x]" if step_idx > 1 else "[>]"
                            s2 = "[x]" if step_idx > 2 else ("[>]" if step_idx == 2 else "[ ]")
                            s3 = "[x]" if step_idx > 3 else ("[>]" if step_idx == 3 else "[ ]")
                            suffix = f" ({detail})" if detail else ""
                            steps_box.markdown(
                                f"**Processing Steps:**  \n"
                                f"- `{s1}` Step 1: Authenticate Google Sheets client  \n"
                                f"- `{s2}` Step 2: Fetch selected team sheets{suffix}  \n"
                                f"- `{s3}` Step 3: Merge staging data & sync cloud cache"
                            )

                        def _append_clog(text: str) -> None:
                            ts = now_phnom_penh().strftime("%H:%M:%S")
                            log_lines.append(f"[{ts}] {text}")
                            log_box.code("\n".join(log_lines[-12:]), language="text")

                        try:
                            _render_csteps(1)
                            _append_clog(
                                f"Plan: reuse={len(plan['teams_to_reuse'])} team(s), fetch={len(plan['teams_to_fetch'])} team(s)"
                            )
                            gc = get_authenticated_gspread_client()
                            _render_csteps(2, f"0/{len(plan['teams_to_fetch'])}")

                            def _on_collect_prog(done: int, total: int, tname: str) -> None:
                                _render_csteps(2, f"{done}/{total}")
                                prog.progress(done / max(total, 1), text=f"Collected {done}/{total}: {tname}")
                                _append_clog(f"[{done}/{total}] Fetched team: {tname}")

                            df_merged, errs = collect_selected_teams_and_merge(
                                gc=gc,
                                registry=registry,
                                df_existing_collected=df_existing,
                                teams_to_fetch=plan["teams_to_fetch"],
                                replace_all=replace_all,
                                progress_callback=_on_collect_prog,
                            )
                            _render_csteps(3)
                            _append_clog(f"Merged {len(df_merged)} staged row(s) ({len(errs)} error(s)).")
                            st.session_state["tab2_df_collected"] = df_merged
                            st.session_state["tab2_collection_errors"] = errs
                            st.session_state["tab2_collection_source"] = (
                                f"Live Collection ({len(plan['teams_to_fetch'])} team(s) fetched, "
                                f"{'replace' if replace_all else 'merge'})"
                            )
                            if cache_sid and not df_merged.empty:
                                _append_clog(f"Saving merged staging data to '{COLLECTED_CACHE_WORKSHEET_NAME}'...")
                                save_collected_teams_to_sheet(
                                    df_collected=df_merged,
                                    spreadsheet_id=cache_sid,
                                    worksheet_name=COLLECTED_CACHE_WORKSHEET_NAME,
                                    gc=gc,
                                )
                            _render_csteps(4)
                            _append_clog("Collection plan complete.")
                            st.session_state["last_collect_logs"] = list(log_lines)
                            invalidate_from_collection()
                            record_stage_audit_event(
                                "collection",
                                role,
                                f"Staged {len(df_merged)} rows ({len(plan['teams_to_fetch'])} fetched, {len(errs)} errors)",
                            )
                            status_box.update(label="Collection plan complete", state="complete", expanded=False)
                            st.rerun()
                        except Exception as exc:
                            _append_clog(f"ERROR: {exc}")
                            st.session_state["last_collect_logs"] = list(log_lines)
                            status_box.update(label="Collection failed", state="error", expanded=True)
                            st.error(f"Collection failed: {exc}")

    if st.session_state.get("last_collect_logs"):
        with st.expander(f"Last Collection Log ({len(st.session_state['last_collect_logs'])} entries)", expanded=False):
            st.code("\n".join(st.session_state["last_collect_logs"]), language="text")

    if st.session_state.get("tab2_collection_errors"):
        st.warning("Collection Errors:")
        st.dataframe(pd.DataFrame(st.session_state["tab2_collection_errors"]), width="stretch", hide_index=True)

    # 3.3 Update Baseline Users & Consolidate Unique Master Evaluations
    df_staged = st.session_state.get("tab2_df_collected")
    if df_staged is not None and not df_staged.empty:
        with st.container(border=True):
            st.subheader("3.3 Update Baseline Users & Consolidate Unique Master Evaluations")
            st.caption(
                "Enriches baseline `users` with missing fields (`user_supervisor_id` from **Supervisor relationship -> "
                "`team_member` -> Accounting**, exact `user_eng_name` / `supervisor_name` from **Accounting users**, "
                "and `user_kh_name` / `role` / `unit` from `team_member` & Accounting) and removes duplicate "
                "`master_evaluations` rows across teams before Stage 3 review."
            )
            df_base_u = st.session_state.get("tab2_df_users")
            opt_c1, opt_c2 = st.columns(2)
            with opt_c1:
                working_only = st.checkbox(
                    "Only keep working users in Baseline",
                    value=True,
                    key="collect_baseline_working_only",
                    help=(
                        "Combines all collected team relationships, takes unique employee_user_id values, "
                        "and keeps only those confirmed as working in Accounting."
                    ),
                )
            with opt_c2:
                active_cycle_only = st.checkbox(
                    f"Only keep active {DEFAULT_EVALUATION_YEAR} cycle rows (exclude historical years & INACTIVE)",
                    value=True,
                    key="collect_active_cycle_only",
                    help=(
                        f"Excludes historical evaluation years (e.g. != {DEFAULT_EVALUATION_YEAR}), "
                        f"other rounds (when specified), and INACTIVE rows so Unique Master Rows matches Overview."
                    ),
                )

            cycle_res = (
                filter_collected_active_cycle(
                    df_staged,
                    target_year=DEFAULT_EVALUATION_YEAR,
                    target_round=DEFAULT_EVALUATION_ROUND,
                    exclude_inactive=True,
                )
                if active_cycle_only
                else {
                    "df_filtered": df_staged,
                    "excluded_rows": 0,
                    "breakdown_df": pd.DataFrame(),
                }
            )
            df_staged_for_33 = cycle_res["df_filtered"]
            excluded_non_cycle_rows = int(cycle_res["excluded_rows"])

            overview_direct_reports = (
                snapshot.get("global_direct_reports")
                if isinstance(snapshot, dict) and isinstance(snapshot.get("global_direct_reports"), dict)
                else None
            )
            acc_records = _resolve_accounting_records()
            acc_working_ids = {
                str(uid).strip().upper()
                for uid in (st.session_state.get("tab2_accounting_working_ids") or set())
                if str(uid).strip()
            } or set(acc_records.keys())
            acc_detected_cols = list(st.session_state.get("tab2_accounting_detected_columns") or [])

            rel_emp_res = extract_working_users_from_collected_relationships(
                df_staged_for_33,
                accounting_working_ids=acc_working_ids or None,
            )
            rel_working_ids = rel_emp_res["working_ids"]
            rel_not_working_ids = rel_emp_res["not_working_ids"]

            user_preview = update_baseline_users_from_collected(
                df_base_u,
                df_staged_for_33,
                working_only=working_only,
                working_ids=rel_working_ids if working_only else None,
                not_working_ids=rel_not_working_ids if working_only else None,
                accounting_records=acc_records or None,
                global_direct_reports=overview_direct_reports,
            )
            master_preview = consolidate_unique_master_evaluations(
                df_staged,
                default_year=DEFAULT_EVALUATION_YEAR,
                df_baseline_users=df_base_u,
                active_year_only=active_cycle_only,
                target_round=DEFAULT_EVALUATION_ROUND,
            )

            render_kpi_strip([
                {"label": "Working Baseline Users", "value": user_preview["updated_user_count"]},
                {"label": "Non-Working Removed", "value": user_preview.get("non_working_removed_count", 0)},
                {"label": "New Users to Add", "value": user_preview["added_users_count"]},
                {"label": "Fields Enriched", "value": user_preview["filled_fields_count"]},
                {"label": "Team Updates (Maintain)", "value": user_preview["team_updates_count"]},
                {"label": "Unique Master Rows", "value": master_preview["unique_rows"]},
                {"label": "Excluded (Old Year/Inactive)", "value": excluded_non_cycle_rows},
                {"label": "Duplicates Removed", "value": master_preview["duplicates_removed"]},
            ])

            if excluded_non_cycle_rows > 0 and not cycle_res["breakdown_df"].empty:
                with st.expander(
                    f"Cycle Filter Breakdown ({excluded_non_cycle_rows:,} historical/inactive row(s) excluded -> "
                    f"{len(df_staged_for_33):,} active {DEFAULT_EVALUATION_YEAR} row(s) kept)",
                    expanded=False,
                ):
                    st.dataframe(cycle_res["breakdown_df"], width="stretch", hide_index=True)

            enr = user_preview.get("enrichment_summary") or {}
            st.caption(
                f"Working users (Combined Relationships -> Unique `employee_user_id` -> Accounting): "
                f"**{len(rel_emp_res['unique_employee_ids'])}** unique `employee_user_id`(s) -> "
                f"**{len(rel_working_ids)}** working in Accounting"
                + (
                    f" (**{len(rel_not_working_ids)}** not found in Accounting)."
                    if rel_emp_res["accounting_checked"]
                    else " (Accounting not loaded yet)."
                )
                + f" | Supervisor ID resolution: **{enr.get('supervisor_from_relationship', 0)}** from `Supervisor`/`Subordinate` relationships • "
                f"**{enr.get('supervisor_from_team_member', 0)}** from `team_member` (`global_direct_reports`) • "
                f"**{enr.get('supervisor_from_accounting', 0)}** from Accounting • "
                f"**{enr.get('supervisor_still_missing', 0)}** without supervisor (e.g. CEO/top-level). "
                f"Exact Accounting names applied: **{enr.get('names_from_accounting', 0)}** user(s)."
            )

            missing_acc_fields = [
                f for f in ("name", "name_kh", "role", "unit") if f not in acc_detected_cols
            ]
            if not acc_records:
                st.warning(
                    "Accounting users are not loaded yet. Upload your local Accounting Excel below (or reload "
                    "from the Accounting Google Sheet) so exact English names, Khmer names, roles, and units are populated."
                )
            elif missing_acc_fields:
                st.info(
                    f"Accounting source loaded ({len(acc_records)} employees; detected columns: "
                    f"`{', '.join(acc_detected_cols) or 'Code only'}`). Missing optional columns in Accounting Google Sheet: "
                    f"`{', '.join(missing_acc_fields)}`. Upload your local Accounting Excel below to sync these columns "
                    "to the Accounting Google Sheet."
                )

            if admin:
                acc_sid_live = (
                    str(get_dashboard_setting("ACCOUNT_SPREADSHEET_ID") or "").strip()
                    or str(ACCOUNT_SPREADSHEET_ID or "").strip()
                    or "1029jUlRASjW9ouIAsl_lxxGEOtGJaHtqq822uc_ALO0"
                )
                acc_ws_live = (
                    str(get_dashboard_setting("ACCOUNT_WORKSHEET_NAME") or "").strip()
                    or str(ACCOUNT_WORKSHEET_NAME or "").strip()
                    or None
                )
                with st.expander(
                    "Upload & Sync Local Accounting Excel → Accounting Google Sheet (Enrich Missing Fields)",
                    expanded=bool(missing_acc_fields or not acc_records),
                ):
                    st.caption(
                        f"Target Accounting Google Sheet: `{acc_sid_live}` • "
                        "Upload your local Accounting Excel (`.xlsx`) containing `Code`, `Name (Eng)`, `Name (Kh)`, "
                        "`Position`/`Role`, `Unit`, `Club`/`Group`, `Team`, and/or `Supervisor ID` to enrich Baseline Users "
                        "and sync all columns to the Accounting Google Sheet."
                    )
                    btn_reload_col, _ = st.columns([0.35, 0.65])
                    if btn_reload_col.button(
                        "Reload Accounting Google Sheet",
                        key="collect_reload_accounting_sheet_btn",
                        width="stretch",
                    ):
                        reloaded = _resolve_accounting_records(force_reload=True)
                        if reloaded:
                            st.success(f"Reloaded {len(reloaded)} employees from Accounting Google Sheet.")
                            st.rerun()
                        else:
                            st.warning("Could not load employees from Accounting Google Sheet.")

                    acc_upload = st.file_uploader(
                        "Upload Local Accounting Excel (.xlsx)",
                        type=["xlsx"],
                        key="collect_account_excel_uploader",
                    )
                    if acc_upload is not None:
                        try:
                            parsed_acc = load_account_employees_from_bytes(
                                acc_upload.getvalue(),
                                filename=acc_upload.name,
                            )
                            df_acc_preview = parsed_acc.get("df_table")
                            det_cols = parsed_acc.get("detected_columns") or []
                            st.success(
                                f"Parsed **{len(parsed_acc['working_ids'])}** valid employees from `{acc_upload.name}` "
                                f"(worksheet `{parsed_acc['worksheet_name']}`). Detected enrichment fields: "
                                f"`{', '.join(det_cols) or 'Code only'}`."
                            )
                            if df_acc_preview is not None and not df_acc_preview.empty:
                                st.dataframe(df_acc_preview.head(10), width="stretch", hide_index=True)

                            act_c1, act_c2 = st.columns(2)
                            with act_c1:
                                if st.button(
                                    "Apply Uploaded Excel to Session Preview",
                                    key="collect_apply_acc_session_btn",
                                    width="stretch",
                                ):
                                    st.session_state["tab2_accounting_records"] = parsed_acc["records_by_id"]
                                    st.session_state["tab2_accounting_working_ids"] = {
                                        str(u).strip().upper() for u in parsed_acc["working_ids"]
                                    }
                                    st.session_state["tab2_accounting_detected_columns"] = list(det_cols)
                                    st.session_state["tab2_accounting_source"] = f"Uploaded Excel: {acc_upload.name}"
                                    st.rerun()
                            with act_c2:
                                confirm_acc_sync = st.checkbox(
                                    f"Confirm syncing {len(df_acc_preview) if df_acc_preview is not None else 0} row(s) to Accounting Sheet `{acc_sid_live}`",
                                    key="collect_confirm_acc_sheet_sync_chk",
                                )
                                if st.button(
                                    "Upload & Sync to Accounting Google Sheet",
                                    key="collect_sync_acc_sheet_btn",
                                    type="primary",
                                    disabled=not confirm_acc_sync,
                                    width="stretch",
                                ):
                                    assert_admin_role(role, "sync Accounting Excel to Accounting Google Sheet")
                                    with st.spinner("Syncing local Accounting Excel to Accounting Google Sheet..."):
                                        gc = get_authenticated_gspread_client()
                                        sync_acc_res = sync_account_excel_to_google_sheet(
                                            gc=gc,
                                            xlsx_bytes_or_path=acc_upload.getvalue(),
                                            spreadsheet_id=acc_sid_live,
                                            target_worksheet=acc_ws_live,
                                            role=role,
                                            filename=acc_upload.name,
                                        )
                                    acc_info = sync_acc_res["account_info"]
                                    st.session_state["tab2_accounting_records"] = acc_info["records_by_id"]
                                    st.session_state["tab2_accounting_working_ids"] = {
                                        str(u).strip().upper() for u in acc_info["working_ids"]
                                    }
                                    st.session_state["tab2_accounting_detected_columns"] = list(
                                        sync_acc_res["detected_columns"]
                                    )
                                    st.session_state["tab2_accounting_source"] = (
                                        f"Google Sheet ({sync_acc_res['spreadsheet_id']}: {sync_acc_res['worksheet_name']})"
                                    )
                                    record_stage_audit_event(
                                        "accounting_sheet_sync",
                                        role,
                                        (
                                            f"Synced {sync_acc_res['rows_written']} rows "
                                            f"({sync_acc_res['valid_employee_count']} valid IDs, "
                                            f"cols={sync_acc_res['detected_columns']}) to "
                                            f"{sync_acc_res['spreadsheet_id']}/{sync_acc_res['worksheet_name']}"
                                        ),
                                    )
                                    st.success(
                                        f"Synced {sync_acc_res['rows_written']} row(s) to Accounting Google Sheet "
                                        f"`{sync_acc_res['worksheet_name']}` and refreshed Baseline preview."
                                    )
                                    st.rerun()
                        except Exception as exc:
                            st.error(f"Could not parse/sync Accounting Excel: {exc}")

            if not user_preview["team_comparison_df"].empty:
                with st.expander(
                    f"Team Comparison: Maintain Team vs Baseline Team ({len(user_preview['team_comparison_df'])} — chooses Maintain Team)",
                    expanded=True,
                ):
                    st.dataframe(user_preview["team_comparison_df"], width="stretch", hide_index=True)

            if not user_preview["added_users_df"].empty:
                with st.expander(f"Preview New Baseline Users ({user_preview['added_users_count']})", expanded=False):
                    st.dataframe(user_preview["added_users_df"], width="stretch", hide_index=True)
            elif not user_preview["df_updated_users"].empty:
                with st.expander(
                    f"Preview Enriched Baseline Users ({user_preview['updated_user_count']})",
                    expanded=False,
                ):
                    st.dataframe(user_preview["df_updated_users"], width="stretch", hide_index=True)

            if not master_preview["duplicate_preview_df"].empty:
                with st.expander(
                    f"Preview Consolidated Duplicates ({master_preview['duplicates_removed']} to remove, "
                    f"{master_preview['cross_team_duplicates']} cross-team)",
                    expanded=False,
                ):
                    st.dataframe(master_preview["duplicate_preview_df"], width="stretch", hide_index=True)

            if admin:
                has_consolidation_changes = (
                    user_preview["added_users_count"] > 0
                    or user_preview["filled_fields_count"] > 0
                    or user_preview["team_updates_count"] > 0
                    or user_preview.get("non_working_removed_count", 0) > 0
                    or excluded_non_cycle_rows > 0
                    or master_preview["duplicates_removed"] > 0
                )
                if st.button(
                    "Apply Baseline Users & Master Consolidation",
                    key="collect_consolidate_apply_btn",
                    type="primary" if has_consolidation_changes else "secondary",
                    disabled=not has_consolidation_changes,
                ):
                    assert_admin_role(role, "consolidate baseline users and master evaluations")
                    st.session_state["tab2_df_users"] = user_preview["df_updated_users"]
                    st.session_state["tab2_df_collected"] = master_preview["df_consolidated"]
                    st.session_state["tab2_review_confirmed"] = False
                    st.session_state["tab2_review_confirmed_hash"] = ""
                    invalidate_from_collection()
                    nw_removed = int(user_preview.get("non_working_removed_count", 0) or 0)
                    record_stage_audit_event(
                        "baseline_consolidation",
                        role,
                        (
                            f"Added {user_preview['added_users_count']} user(s), removed {nw_removed} non-working user(s), "
                            f"updated {user_preview['team_updates_count']} team(s) to Maintain Team, "
                            f"filled {user_preview['filled_fields_count']} field(s), "
                            f"consolidated to {master_preview['unique_rows']} unique master rows "
                            f"({master_preview['duplicates_removed']} duplicate(s) removed)"
                        ),
                    )
                    st.success(
                        f"Updated baseline users ({user_preview['updated_user_count']} working user(s), "
                        f"+{user_preview['added_users_count']} new, -{nw_removed} non-working, "
                        f"{user_preview['team_updates_count']} team(s) updated to Maintain Team, "
                        f"{user_preview['filled_fields_count']} field(s) filled) and consolidated "
                        f"{master_preview['unique_rows']} unique master evaluation row(s)."
                    )
                    st.rerun()

                cp_sid_live = str(
                    st.session_state.get("collect_cp_sheet_id")
                    or get_dashboard_setting("CHECKPOINT_SPREADSHEET_ID", CHECKPOINT_SPREADSHEET_ID)
                    or ""
                ).strip()
                cp_utab_live = str(
                    st.session_state.get("collect_cp_users_tab") or CHECKPOINT_USERS_TAB or "user"
                ).strip()
                cp_mtab_live = str(
                    st.session_state.get("collect_cp_master_tab") or CHECKPOINT_MASTER_TAB or "master_evaluations"
                ).strip()
                if cp_sid_live and df_base_u is not None and not df_base_u.empty:
                    with st.expander(
                        f"Sync Updated Baseline (`{cp_utab_live}` & `{cp_mtab_live}`) to Baseline Google Sheet",
                        expanded=False,
                    ):
                        st.caption(
                            f"Target Baseline Spreadsheet: `{cp_sid_live}` • "
                            f"Users Tab: `{cp_utab_live}` (`{len(df_base_u)}` row(s)) • "
                            f"Master Tab: `{cp_mtab_live}` (`{len(df_staged)}` row(s))"
                        )
                        confirm_sync_u = st.checkbox(
                            (
                                f"I confirm writing {len(df_base_u)} user row(s) to '{cp_utab_live}' and "
                                f"{len(df_staged)} master row(s) to '{cp_mtab_live}' in '{cp_sid_live}'."
                            ),
                            key="collect_sync_baseline_users_chk",
                        )
                        if st.button(
                            f"Update Baseline '{cp_utab_live}' & '{cp_mtab_live}'",
                            key="collect_sync_baseline_users_btn",
                            disabled=not confirm_sync_u,
                        ):
                            assert_admin_role(role, "sync updated baseline to Google Sheet")
                            try:
                                with st.spinner(
                                    f"Updating `{cp_utab_live}` and `{cp_mtab_live}` in Baseline Google Sheet..."
                                ):
                                    gc = get_authenticated_gspread_client()
                                    sync_res = sync_updated_baseline_to_sheet(
                                        role=role,
                                        gc=gc,
                                        df_updated_users=df_base_u,
                                        df_updated_master=df_staged,
                                        spreadsheet_id=cp_sid_live,
                                        users_tab=cp_utab_live,
                                        master_tab=cp_mtab_live,
                                    )
                                if sync_res.get("df_master_synced") is not None:
                                    st.session_state["tab2_df_master_baseline"] = sync_res["df_master_synced"]
                                    st.session_state["tab2_df_master"] = sync_res["df_master_synced"]
                                    invalidate_from_collection()
                                record_stage_audit_event(
                                    "baseline_sheet_sync",
                                    role,
                                    (
                                        f"Synced {sync_res['users_rows_written']} user row(s) to {sync_res['users_worksheet']} "
                                        f"and {sync_res['master_rows_written']} master row(s) to {sync_res['master_worksheet']}"
                                    ),
                                )
                                st.success(
                                    f"Synced `{sync_res['users_rows_written']}` user row(s) to `{sync_res['users_worksheet']}` "
                                    f"and `{sync_res['master_rows_written']}` master row(s) to `{sync_res['master_worksheet']}` "
                                    f"in `{sync_res['spreadsheet_id']}`."
                                )
                            except Exception as exc:
                                st.error(f"Baseline sheet sync failed: {exc}")

    col_nav = st.columns([1, 2, 1])
    with col_nav[0]:
        if st.button("← Back to Overview", key="collect_back_overview_btn", width="stretch"):
            navigate_to_section("Overview")
            st.rerun()
    with col_nav[2]:
        if st.button("Next: Data Processing →", key="collect_next_processing_btn", type="primary", width="stretch"):
            navigate_to_section("Data Processing")
            st.rerun()
