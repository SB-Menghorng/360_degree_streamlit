"""Collect Updates page: summary, source/scope/team configuration, and non-destructive merge."""

import pandas as pd
import streamlit as st

from src.config import (
    CHECKPOINT_MASTER_TAB,
    CHECKPOINT_SPREADSHEET_ID,
    CHECKPOINT_USERS_TAB,
    CHECKPOINTS_DIR,
    COLLECTED_CACHE_SPREADSHEET_ID,
    COLLECTED_CACHE_WORKSHEET_NAME,
)
from src.formalize_dashboard import (
    assert_admin_role,
    collect_selected_teams_and_merge,
    load_checkpoints_from_local,
    load_checkpoints_from_sheets,
    load_checkpoints_from_uploads,
    load_collected_teams_from_sheet,
    plan_team_collection,
    save_collected_teams_to_sheet,
)
from src.monitoring_dashboard import get_dashboard_setting
from src.registry import load_spreadsheet_registry
from src.sheets_client import get_authenticated_gspread_client
from src.ui.components import is_admin_role, render_kpi_strip, render_readonly_notice, render_section_header
from src.ui.tab_formalize import (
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

    # Ensure registry is loaded for team summary & selection
    registry = st.session_state.get("tab2_registry")
    if not isinstance(registry, dict) or not registry:
        try:
            registry = load_spreadsheet_registry()
            st.session_state["tab2_registry"] = registry
        except Exception:
            registry = {}

    # 3.0 Baseline Checkpoints (needed by Data Processing)
    with st.container(border=True):
        st.markdown("**Baseline Checkpoints (Canonical Roster & Master Baseline)**")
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
        st.subheader("3.1 Collection Summary & 3.2 Configuration")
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
                    from datetime import datetime, timezone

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
                            ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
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

    if st.button("Next: Data Processing →", key="collect_next_processing_btn", type="primary"):
        navigate_to_section("Data Processing")
        st.rerun()
