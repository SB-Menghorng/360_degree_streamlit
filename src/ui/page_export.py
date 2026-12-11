"""Export page: separate target configuration, read-only Master template, preview & safe export."""

import pandas as pd
import streamlit as st

from src.config import (
    EXPORT_TARGET_SPREADSHEET_ID,
    FINAL_MASTER_EXPORT_COLUMNS,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
)
from src.export_builder import assert_not_master_spreadsheet, validate_export_column_config
from src.formalize_dashboard import (
    assert_admin_role,
    compute_preview_source_hash,
    execute_safe_target_export,
    fetch_team_member_profiles_across_teams,
    inspect_master_template,
    list_target_spreadsheet_worksheets,
    prepare_configurable_export_preview,
    prepare_master_export_preview,
)
from src.sheets_client import get_authenticated_gspread_client
from src.ui.components import (
    is_admin_role,
    render_csv_download,
    render_kpi_strip,
    render_readonly_notice,
    render_section_header,
)
from src.ui.tab_formalize import (
    current_step4_readiness,
    init_formalize_wizard_state,
    open_master_sync_dialog,
    render_step4_sync_result,
)
from src.workflow_state import (
    compute_workflow_stage_statuses,
    navigate_to_section,
    record_stage_audit_event,
)


def _df_users_missing_position_or_unit(df_users: pd.DataFrame | None) -> bool:
    if df_users is None or df_users.empty:
        return False
    for col in ("role", "unit"):
        if col not in df_users.columns:
            return True
        vals = df_users[col].fillna("").astype(str).str.strip()
        if (vals == "").any():
            return True
    return False


def _get_or_fetch_team_member_profiles(
    df_users: pd.DataFrame | None,
    snapshot: dict | None,
    gc=None,
) -> dict[str, dict[str, str]]:
    """Fetch `role` (Position) & `unit` from each team's `team_member` tab when blank in `df_users`."""
    cached = st.session_state.get("tab2_team_member_profiles")
    if isinstance(cached, dict) and cached:
        return cached
    if not _df_users_missing_position_or_unit(df_users):
        return {}
    client = gc or get_authenticated_gspread_client()
    with st.spinner("Fetching Position (`role`) and `unit` from each team's `team_member` sheet..."):
        profiles, stats = fetch_team_member_profiles_across_teams(client, snapshot=snapshot)
    st.session_state["tab2_team_member_profiles"] = profiles
    st.session_state["tab2_team_member_profiles_stats"] = stats
    return profiles


def _invalidate_export_preview() -> None:
    st.session_state["export_config_preview"] = None
    st.session_state["export_config_reconcile_hash"] = ""
    st.session_state["export_config_result"] = None
    st.session_state["export_config_error"] = ""


def _init_export_config_state() -> None:
    init_formalize_wizard_state()
    st.session_state.setdefault(
        "export_target_sid",
        str(EXPORT_TARGET_SPREADSHEET_ID or ""),
    )
    st.session_state.setdefault("export_target_ws_name", "list Name 360-Degree")
    st.session_state.setdefault("export_grid_rows", 1000)
    st.session_state.setdefault("export_grid_cols", 26)
    st.session_state.setdefault(
        "export_column_headers_csv",
        ", ".join(FINAL_MASTER_EXPORT_COLUMNS),
    )
    st.session_state.setdefault("export_master_template_info", None)
    st.session_state.setdefault("export_config_preview", None)
    st.session_state.setdefault("export_config_reconcile_hash", "")
    st.session_state.setdefault("export_config_result", None)
    st.session_state.setdefault("export_config_error", "")


def _render_overview_vs_export_comparison(
    snapshot: dict | None,
    val_rec: dict | None,
    df_export: pd.DataFrame,
) -> None:
    """Compare 2. Overview Relationship Unique Rows against 5. Export Rows and list exact differences."""
    df_members = ((snapshot or {}).get("reports") or {}).get("member_progress")
    rec = (val_rec or {}).get("reconciliation") or {}
    df_master = rec.get("df_updated_master")
    df_rejected = rec.get("df_rejected")

    if not isinstance(df_members, pd.DataFrame) or df_members.empty:
        return
    if not isinstance(df_master, pd.DataFrame):
        return

    def _sum_col(df: pd.DataFrame, col: str) -> int:
        if col not in df.columns:
            return 0
        return int(pd.to_numeric(df[col], errors="coerce").fillna(0).sum())

    ov_peer = _sum_col(df_members, "Peer Count")
    ov_sub = _sum_col(df_members, "Subordinate Count")
    ov_sup = _sum_col(df_members, "Supervisor Count")
    ov_total = ov_peer + ov_sub + ov_sup

    # Export active-only rows from df_updated_master
    if "status" in df_master.columns:
        inactive_mask = df_master["status"].fillna("").astype(str).str.strip().str.upper() == "INACTIVE"
        df_inactive = df_master[inactive_mask].copy()
        df_active_master = df_master[~inactive_mask].copy()
    else:
        df_inactive = pd.DataFrame()
        df_active_master = df_master.copy()

    rel_series = (
        df_active_master["relationship_type"].fillna("").astype(str).str.strip()
        if "relationship_type" in df_active_master.columns
        else pd.Series(dtype=str)
    )
    ex_peer = int((rel_series == "Peer").sum())
    ex_sub = int((rel_series == "Subordinate").sum())
    ex_sup = int((rel_series == "Supervisor").sum())
    ex_total = len(df_export)
    diff_total = ov_total - ex_total

    with st.expander(
        f"Overview vs. Export Row Comparison (Overview: {ov_total:,} vs. Export: {ex_total:,} | Diff: {diff_total:+,})",
        expanded=(diff_total != 0),
    ):
        comp_df = pd.DataFrame([
            {"Relationship Type": "Peer", "2. Overview": ov_peer, "5. Export": ex_peer, "Difference": ov_peer - ex_peer},
            {"Relationship Type": "Subordinate", "2. Overview": ov_sub, "5. Export": ex_sub, "Difference": ov_sub - ex_sub},
            {"Relationship Type": "Supervisor", "2. Overview": ov_sup, "5. Export": ex_sup, "Difference": ov_sup - ex_sup},
            {"Relationship Type": "Total", "2. Overview": ov_total, "5. Export": ex_total, "Difference": diff_total},
        ])
        st.dataframe(comp_df, width="stretch", hide_index=True)

        rej_cnt = len(df_rejected) if isinstance(df_rejected, pd.DataFrame) else 0
        inact_cnt = len(df_inactive)

        # Find virtual org-chart subordinates from Overview global_direct_reports not in physical Export
        gdr = (snapshot or {}).get("global_direct_reports") or {}
        export_sub_pairs: set[tuple[str, str]] = set()
        if {"employee_user_id", "evaluator_user_id", "relationship_type"}.issubset(df_active_master.columns):
            for r in df_active_master.to_dict("records"):
                if str(r.get("relationship_type", "")).strip() == "Subordinate":
                    export_sub_pairs.add((
                        str(r.get("employee_user_id", "")).strip().upper(),
                        str(r.get("evaluator_user_id", "")).strip().upper(),
                    ))

        missing_sub_rows: list[dict[str, str]] = []
        if isinstance(gdr, dict):
            for mgr_id, subs in gdr.items():
                mgr_u = str(mgr_id or "").strip().upper()
                for sub_id in (subs or []):
                    sub_u = str(sub_id or "").strip().upper()
                    if mgr_u and sub_u and (mgr_u, sub_u) not in export_sub_pairs:
                        missing_sub_rows.append({
                            "Manager ID": mgr_u,
                            "Subordinate ID": sub_u,
                            "Reason": "Virtual org-chart subordinate in Overview (not a physical Subordinate row in Export)",
                        })
        df_missing_subs = pd.DataFrame(missing_sub_rows)

        if diff_total == 0:
            st.success("2. Overview and 5. Export match 100% — zero unexplained row difference.")
        else:
            unexplained = diff_total - rej_cnt - inact_cnt - len(df_missing_subs)
            lines = [
                "**Why these counts differ:**",
                f"- **Rejected Rows (invalid/unknown ID or self-eval excluded in Data Processing):** `{rej_cnt:,}`",
                f"- **INACTIVE Rows (present in collected sheets, excluded by Export active-only filter):** `{inact_cnt:,}`",
                f"- **Virtual Org-Chart Subordinates (counted in Overview, not physical rows in Export):** `{len(df_missing_subs):,}`",
            ]
            if unexplained > 0:
                lines.append(
                    f"- **Cross-team deduplication / duplicate member rows in Overview:** `{unexplained:,}` "
                    "(Overview sums per-team member counts; Export deduplicates across all 66 teams into unique `(employee, evaluator, role)` rows)."
                )
            elif unexplained < 0:
                lines.append(
                    f"- **Extra rows in Export beyond Overview (`{-unexplained:,}`):** "
                    "e.g. non-working/historical employees or auto-backfilled Subordinate pairs not counted in Overview's active working total."
                )
            st.markdown("\n".join(lines))

        if rej_cnt > 0:
            with st.expander(f"Inspect Rejected Rows ({rej_cnt:,})", expanded=False):
                st.dataframe(df_rejected, width="stretch", hide_index=True)
                render_csv_download(
                    "Download Rejected Rows CSV",
                    df_rejected,
                    file_name="export_diff_rejected_rows.csv",
                    key="export_diff_dl_rejected",
                )
        if inact_cnt > 0:
            with st.expander(f"Inspect Excluded INACTIVE Rows ({inact_cnt:,})", expanded=False):
                st.dataframe(df_inactive, width="stretch", hide_index=True)
                render_csv_download(
                    "Download Excluded INACTIVE Rows CSV",
                    df_inactive,
                    file_name="export_diff_inactive_rows.csv",
                    key="export_diff_dl_inactive",
                )
        if not df_missing_subs.empty:
            with st.expander(f"Inspect Virtual Org-Chart Subordinates Not in Export ({len(df_missing_subs):,})", expanded=False):
                st.dataframe(df_missing_subs, width="stretch", hide_index=True)
                render_csv_download(
                    "Download Missing Virtual Subordinates CSV",
                    df_missing_subs,
                    file_name="export_diff_virtual_subordinates.csv",
                    key="export_diff_dl_virtual_subs",
                )


def render_export_page(snapshot: dict | None, role: str | None) -> None:
    """Render the dedicated Export page with non-Master target config and safety guards."""
    _init_export_config_state()
    admin = is_admin_role(role)
    workflow = compute_workflow_stage_statuses(snapshot)
    stage_info = workflow["stages"]["Export"]

    render_section_header(
        "Export",
        subtitle="Configure destination spreadsheet, worksheet, grid, and column names using Master as a read-only template.",
        badge_status=stage_info["status"],
    )

    if not admin:
        render_readonly_notice("Export")

    val_rec = st.session_state.get("tab2_validation_reconcile")
    df_users = st.session_state.get("tab2_df_users")
    reconcile_fresh = bool(workflow["reconcile_fresh"])
    processing_ok = workflow["stages"]["Data Processing"]["status"] == "Completed"
    stored_r_hash = str(st.session_state.get("tab2_reconcile_input_hash") or "")
    review_confirmed = (
        bool(st.session_state.get("tab2_review_confirmed", False))
        and bool(stored_r_hash)
        and str(st.session_state.get("tab2_review_confirmed_hash") or "") == stored_r_hash
    )

    target_sid_preview = str(st.session_state.get("export_target_sid") or EXPORT_TARGET_SPREADSHEET_ID or "").strip()
    is_non_master_ok = bool(target_sid_preview and target_sid_preview != str(FINAL_MASTER_SPREADSHEET_ID).strip())
    render_kpi_strip([
        {"label": "Data Processing", "value": "Ready" if (processing_ok and reconcile_fresh) else "Pending"},
        {"label": "Review Sign-Off", "value": "Confirmed" if review_confirmed else "Required"},
        {"label": "Master Guardrail", "value": "Protected" if is_non_master_ok else "Check ID"},
        {"label": "Export Status", "value": stage_info["status"]},
    ])

    if not isinstance(val_rec, dict) or not reconcile_fresh or not processing_ok:
        st.warning(
            "Data Processing must be completed cleanly before configuring and executing an export."
        )
        if st.button("Go to Data Processing →", key="export_goto_processing_btn"):
            navigate_to_section("Data Processing")
            st.rerun()
    elif not review_confirmed:
        st.warning(
            "User review confirmation is required in **Data Processing** before exporting."
        )
        if st.button("Review & Confirm in Data Processing →", key="export_goto_review_confirm_btn"):
            navigate_to_section("Data Processing")
            st.rerun()

    # 5.1 Read-only Master Template Reference (kept strictly separate from destination config)
    with st.container(border=True):
        st.markdown("**Master Template Reference (Read-Only Structure & Formatting)**")
        tpl_info = st.session_state.get("export_master_template_info")
        tpl_c1, tpl_c2 = st.columns([3, 1], vertical_alignment="bottom")
        tpl_c1.text_input(
            "Master Template Spreadsheet ID (Read-Only)",
            value=str(FINAL_MASTER_SPREADSHEET_ID),
            disabled=True,
            key="export_master_tpl_sid_ro",
        )
        if admin:
            if tpl_c2.button(
                "Load Master Template Defaults",
                key="export_load_master_tpl_btn",
                disabled=not FINAL_MASTER_SPREADSHEET_ID,
                width="stretch",
            ):
                assert_admin_role(role, "inspect Master template")
                try:
                    gc = get_authenticated_gspread_client()
                    tpl = inspect_master_template(
                        gc,
                        master_spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                        master_worksheet_gid=FINAL_MASTER_WORKSHEET_GID,
                    )
                    st.session_state["export_master_template_info"] = tpl
                    st.session_state["export_target_ws_name"] = str(tpl["worksheet_title"])
                    st.session_state["export_grid_rows"] = int(tpl["row_count"])
                    st.session_state["export_grid_cols"] = max(int(tpl["col_count"]), 14)
                    if len(tpl.get("headers_a_to_n") or []) == 14:
                        st.session_state["export_column_headers_csv"] = ", ".join(
                            tpl["headers_a_to_n"]
                        )
                    _invalidate_export_preview()
                    st.success(f"Loaded template defaults from `{tpl['worksheet_title']}`.")
                except Exception as exc:
                    st.error(f"Unable to inspect Master template: {exc}")
        if isinstance(tpl_info, dict):
            st.caption(
                f"Template: `{tpl_info['spreadsheet_title']}` → `{tpl_info['worksheet_title']}` "
                f"(Grid: `{tpl_info['row_count']}x{tpl_info['col_count']}`)"
            )

    # 5.1 Destination Configuration
    with st.container(border=True):
        st.markdown("**5.1 Export Destination Configuration**")
        raw_sid = st.session_state.get("export_target_sid")
        if raw_sid is None or not isinstance(raw_sid, str) or not raw_sid.strip():
            st.session_state["export_target_sid"] = str(EXPORT_TARGET_SPREADSHEET_ID or "")

        d_c1, d_c2, d_c3 = st.columns([3, 1.5, 1], vertical_alignment="bottom")
        target_sid = str(
            d_c1.text_input(
                "Target Google Spreadsheet ID (Non-Master)",
                key="export_target_sid",
                on_change=_invalidate_export_preview,
                disabled=not admin,
                help="Defaults to TARGET_SPREADSHEET_ID. Writes to FINAL_MASTER_SPREADSHEET_ID are strictly blocked.",
            )
            or ""
        ).strip()
        pending_ws = st.session_state.pop("_pending_export_target_ws_name", None)
        if pending_ws is not None:
            st.session_state["export_target_ws_name"] = str(pending_ws)
        target_ws = str(
            d_c2.text_input(
                "Destination Worksheet Name",
                key="export_target_ws_name",
                on_change=_invalidate_export_preview,
                disabled=not admin,
            )
            or ""
        ).strip()
        d_c3.link_button(
            "Open Sheet",
            url=f"https://docs.google.com/spreadsheets/d/{target_sid}" if target_sid else "https://docs.google.com/spreadsheets/",
            disabled=not target_sid,
            width="stretch",
        )

        if admin and target_sid:
            ws_c1, ws_c2 = st.columns([1.2, 2.8], vertical_alignment="bottom")
            if ws_c1.button(
                "Load Target Worksheets",
                key="export_load_target_ws_btn",
                width="stretch",
            ):
                assert_admin_role(role, "inspect target export worksheets")
                try:
                    with st.spinner("Reading worksheets from target spreadsheet..."):
                        gc = get_authenticated_gspread_client()
                        ws_titles = list_target_spreadsheet_worksheets(
                            gc,
                            target_spreadsheet_id=target_sid,
                            master_spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                        )
                    st.session_state["export_target_ws_options"] = ws_titles
                    st.session_state["export_target_ws_sid"] = target_sid
                except Exception as exc:
                    st.error(f"Could not list worksheets: {exc}")

            loaded_ws_opts = (
                st.session_state.get("export_target_ws_options")
                if st.session_state.get("export_target_ws_sid") == target_sid
                else None
            )
            if isinstance(loaded_ws_opts, list) and loaded_ws_opts:
                picked_ws = ws_c2.selectbox(
                    "Or Select Existing Target Worksheet",
                    options=["(Keep custom name above)", *loaded_ws_opts],
                    key="export_existing_ws_sel",
                )
                if picked_ws != "(Keep custom name above)" and picked_ws != target_ws:
                    st.session_state["_pending_export_target_ws_name"] = picked_ws
                    _invalidate_export_preview()
                    st.rerun()

        g_c1, g_c2 = st.columns(2)
        grid_rows = int(
            g_c1.number_input(
                "Grid Rows",
                min_value=2,
                max_value=500000,
                key="export_grid_rows",
                on_change=_invalidate_export_preview,
                disabled=not admin,
            )
        )
        grid_cols = int(
            g_c2.number_input(
                "Grid Columns",
                min_value=14,
                max_value=100,
                key="export_grid_cols",
                on_change=_invalidate_export_preview,
                disabled=not admin,
            )
        )

        cols_raw = str(
            st.text_area(
                "Column Configuration (14 comma-separated column names for A:N)",
                key="export_column_headers_csv",
                on_change=_invalidate_export_preview,
                disabled=not admin,
                height=72,
            )
            or ""
        )
        parsed_cols = [c.strip() for c in cols_raw.split(",")]

        # Live safety checks
        safety_errors: list[str] = []
        try:
            assert_not_master_spreadsheet(target_sid, FINAL_MASTER_SPREADSHEET_ID)
        except Exception as exc:
            safety_errors.append(str(exc))
        try:
            cleaned_cols = validate_export_column_config(parsed_cols, required_count=14)
        except Exception as exc:
            cleaned_cols = []
            safety_errors.append(str(exc))
        if not target_ws:
            safety_errors.append("Destination worksheet name cannot be blank.")

        for err in safety_errors:
            st.error(err)

        can_preview_export = (
            admin
            and not safety_errors
            and isinstance(val_rec, dict)
            and df_users is not None
            and reconcile_fresh
            and processing_ok
            and review_confirmed
        )
        if admin and st.button(
            "5.2 Preview Export",
            key="export_preview_btn",
            disabled=not can_preview_export,
            type="primary",
        ):
            assert_admin_role(role, "preview export")
            try:
                tm_profiles = _get_or_fetch_team_member_profiles(df_users, snapshot)
                prev = prepare_configurable_export_preview(
                    reconciliation_result=val_rec["reconciliation"],
                    df_standardized_users=df_users,
                    target_spreadsheet_id=target_sid,
                    worksheet_name=target_ws,
                    grid_rows=grid_rows,
                    grid_cols=grid_cols,
                    column_headers=cleaned_cols,
                    master_spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                    team_member_profiles=tm_profiles,
                )
                p_hash = compute_preview_source_hash(val_rec["reconciliation"], df_users)
                st.session_state["export_config_preview"] = prev
                st.session_state["export_config_reconcile_hash"] = p_hash
                st.session_state["export_config_error"] = ""
            except Exception as exc:
                st.session_state["export_config_preview"] = None
                st.session_state["export_config_reconcile_hash"] = ""
                st.session_state["export_config_error"] = str(exc)

    if st.session_state.get("export_config_error"):
        st.error(st.session_state["export_config_error"])

    prev = st.session_state.get("export_config_preview")
    if isinstance(prev, dict):
        df_export = prev["df_export"]
        with st.container(border=True):
            st.markdown("**Export Preview & Execution**")
            render_kpi_strip([
                {"label": "Export Rows", "value": len(df_export)},
                {"label": "Target Worksheet", "value": prev["worksheet_name"]},
                {"label": "Grid", "value": f"{prev['grid_rows']} x {prev['grid_cols']}"},
            ])

            _render_overview_vs_export_comparison(snapshot, val_rec, df_export)

            df_disp = df_export.copy()
            seen: dict[str, int] = {}
            uniq_cols: list[str] = []
            for c in df_disp.columns:
                cs = str(c)
                cnt = seen.get(cs, 0) + 1
                seen[cs] = cnt
                uniq_cols.append(cs if cnt == 1 else f"{cs} ({cnt})")
            df_disp.columns = uniq_cols

            f1, f2, f3, f4 = st.columns([2, 1.5, 1.5, 1])
            q = str(f1.text_input("Search Export Preview", key="export_prev_search") or "").strip().lower()
            team_opts = sorted({str(v).strip() for v in df_disp["Team"].dropna() if str(v).strip()}) if "Team" in df_disp.columns else []
            sel_teams = f2.multiselect("Filter by Team", options=team_opts, key="export_prev_team")
            club_opts = sorted({str(v).strip() for v in df_disp["Club"].dropna() if str(v).strip()}) if "Club" in df_disp.columns else []
            sel_clubs = f3.multiselect("Filter by Club", options=club_opts, key="export_prev_club")
            limit = f4.selectbox("Rows to Show", options=[20, 50, 100, 500, "All"], index=0, key="export_prev_limit")

            df_f = df_disp
            if sel_teams and "Team" in df_f.columns:
                df_f = df_f[df_f["Team"].astype(str).str.strip().isin(sel_teams)]
            if sel_clubs and "Club" in df_f.columns:
                df_f = df_f[df_f["Club"].astype(str).str.strip().isin(sel_clubs)]
            if q:
                df_f = df_f[df_f.astype(str).apply(lambda col: col.str.lower().str.contains(q, regex=False, na=False)).any(axis=1)]
            df_shown = df_f if limit == "All" else df_f.head(int(limit))
            st.caption(f"Showing {len(df_shown)} of {len(df_f)} matching row(s) (total: {len(df_disp)}).")
            st.dataframe(df_shown, width="stretch", hide_index=True)

            render_csv_download(
                "Download Export Preview CSV",
                df_disp,
                file_name=f"export_preview_{prev['worksheet_name']}.csv",
                key="export_download_preview_csv_btn",
            )

            if admin:
                confirm_export = st.checkbox(
                    f"I confirm exporting {len(df_export)} rows to `{prev['target_spreadsheet_id']}` / `{prev['worksheet_name']}`.",
                    key="export_confirm_chk",
                )
                if st.button(
                    "Execute Export to Target Google Sheet",
                    key="export_execute_btn",
                    type="primary",
                    disabled=not confirm_export,
                ):
                    assert_admin_role(role, "Export to Target Google Sheet")
                    try:
                        gc = get_authenticated_gspread_client()
                        res = execute_safe_target_export(
                            role=role,
                            confirmed=True,
                            gc=gc,
                            df_export=df_export,
                            target_spreadsheet_id=prev["target_spreadsheet_id"],
                            worksheet_name=prev["worksheet_name"],
                            grid_rows=prev["grid_rows"],
                            grid_cols=prev["grid_cols"],
                            master_spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                        )
                        p_hash = compute_preview_source_hash(val_rec["reconciliation"], df_users)
                        st.session_state["export_config_result"] = res
                        st.session_state["export_config_reconcile_hash"] = p_hash
                        record_stage_audit_event(
                            "export",
                            role,
                            f"Exported {res['rows_written']} rows to {res['worksheet_name']}",
                            data_hash=p_hash,
                        )
                    except Exception as exc:
                        st.session_state["export_config_error"] = str(exc)

    res = st.session_state.get("export_config_result")
    if isinstance(res, dict):
        st.success(
            f"Export succeeded: `{res.get('rows_written', 0)}` row(s) written to "
            f"`{res.get('spreadsheet_title')}` → `{res.get('worksheet_name')}`. "
            f"Local backup: `{res.get('backup_path')}`"
        )

    st.divider()
    with st.container(border=True):
        st.markdown("**5.4 Guarded Master Sheet Upload (`A2:N` Only)**")
        st.caption(
            f"Directly updates the protected Master Sheet (`{FINAL_MASTER_SPREADSHEET_ID}`, GID `{FINAL_MASTER_WORKSHEET_GID}`) "
            "using fixed `A2:N` columns only—preserving `O:Z` formulas and `A1:N1` headers."
        )
        if not admin:
            render_readonly_notice("Master Sheet Upload")
        elif not isinstance(val_rec, dict) or not reconcile_fresh or not processing_ok or not review_confirmed:
            st.info("Complete **Data Processing** and confirm **Review Sign-Off** before uploading to the Master Sheet.")
        else:
            master_readiness = current_step4_readiness(role)
            m_col1, m_col2 = st.columns(2)
            with m_col1:
                if st.button(
                    "Preview Master Upload (A2:N)",
                    key="export_master_preview_btn",
                    disabled=not master_readiness["can_preview"],
                    width="stretch",
                ):
                    assert_admin_role(role, "preview Master upload from Export")
                    try:
                        gc = get_authenticated_gspread_client()
                        tm_profiles = _get_or_fetch_team_member_profiles(df_users, snapshot, gc=gc)
                        m_prev = prepare_master_export_preview(
                            gc=gc,
                            reconciliation_result=val_rec["reconciliation"],
                            df_standardized_users=df_users,
                            spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                            worksheet_gid=FINAL_MASTER_WORKSHEET_GID,
                            previous_batch=st.session_state.get("tab2_previous_batch"),
                            team_member_profiles=tm_profiles,
                        )
                        st.session_state["tab2_export_preview"] = m_prev
                        m_hash = compute_preview_source_hash(val_rec["reconciliation"], df_users)
                        st.session_state["tab2_preview_reconcile_hash"] = m_hash
                        st.session_state["tab2_previous_batch"] = m_prev["batch_info"]
                        st.session_state["tab2_sync_error"] = ""
                        record_stage_audit_event(
                            "master_upload_preview",
                            role,
                            f"Prepared Master A2:N preview ({len(m_prev['df_export'])} rows)",
                            data_hash=m_hash,
                        )
                    except Exception as exc:
                        st.session_state["tab2_export_preview"] = None
                        st.session_state["tab2_preview_reconcile_hash"] = ""
                        st.error(f"Unable to preview Master upload ({type(exc).__name__}): {exc or repr(exc)}")

            master_readiness = current_step4_readiness(role)
            with m_col2:
                if st.button(
                    "Upload to Master Sheet (A2:N)…",
                    key="export_master_sync_btn",
                    type="primary",
                    disabled=not master_readiness["can_sync"],
                    width="stretch",
                ):
                    open_master_sync_dialog(role)

            render_step4_sync_result(role)

    exp_nav = st.columns([1, 2, 1])
    with exp_nav[0]:
        if st.button("← Back to Data Processing", key="export_back_processing_btn", width="stretch"):
            navigate_to_section("Data Processing")
            st.rerun()
