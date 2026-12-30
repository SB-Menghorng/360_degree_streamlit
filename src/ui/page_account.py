"""Account Employees page: inspect, sync (Excel or Google Sheet), and CRUD working employees."""

from typing import Any, Callable

import pandas as pd
import streamlit as st

from src.account_data import (
    build_source_preview_dataframe,
    compute_account_diff_summary,
    delete_account_employee_rows,
    detect_header_row_index,
    find_code_column,
    list_source_spreadsheet_worksheets,
    load_account_employees_from_bytes,
    load_account_employees_from_sheet,
    map_and_merge_account_dataframe,
    parse_pasted_employee_codes,
    read_raw_source_worksheet_values,
    sync_account_dataframe_to_google_sheet,
    sync_account_excel_to_google_sheet,
    upsert_account_employee_row,
)
from src.config import ACCOUNT_SPREADSHEET_ID, ACCOUNT_WORKSHEET_NAME
from src.core.auth import assert_admin_role
from src.monitoring_dashboard import get_dashboard_setting
from src.overview_collect_export import parse_spreadsheet_id
from src.sheets_client import get_authenticated_gspread_client
from src.ui.components import (
    is_admin_role,
    render_csv_download,
    render_kpi_strip,
    render_readonly_notice,
    render_section_header,
)
from src.workflow_state import navigate_to_section, record_stage_audit_event

_CUSTOM_SOURCE_TAB = "(Auto-detect / Type custom tab)"


def _resolve_accounting_target() -> tuple[str, str | None]:
    sid = (
        str(get_dashboard_setting("ACCOUNT_SPREADSHEET_ID") or "").strip()
        or str(ACCOUNT_SPREADSHEET_ID or "").strip()
    )
    ws = (
        str(get_dashboard_setting("ACCOUNT_WORKSHEET_NAME") or "").strip()
        or str(ACCOUNT_WORKSHEET_NAME or "").strip()
        or None
    )
    return sid, ws


def _store_loaded_account_data(loaded: dict[str, Any]) -> None:
    st.session_state["account_page_data"] = loaded
    st.session_state["tab2_accounting_records"] = loaded.get("records_by_id") or {}
    st.session_state["tab2_accounting_working_ids"] = {
        str(u).strip().upper() for u in (loaded.get("working_ids") or set())
    }
    st.session_state["tab2_accounting_detected_columns"] = list(
        loaded.get("detected_columns") or []
    )
    st.session_state["tab2_accounting_source"] = str(loaded.get("source_file") or "")


def render_account_page(
    role: str = "viewer",
    *,
    client_fn: Callable[[], Any] = get_authenticated_gspread_client,
) -> None:
    """Render the Account Employees maintenance page (Viewer read-only, Admin sync & CRUD)."""
    admin = is_admin_role(role)
    acc_sid, acc_ws = _resolve_accounting_target()

    render_section_header(
        "Account Employees",
        subtitle=(
            "Authoritative working-employee roster used to verify WORKING vs. NOT_WORKING (resigned) IDs. "
            "Sync from Excel or another Google Sheet, or add/edit/delete employees directly."
        ),
        badge_status="Completed" if st.session_state.get("account_page_data") else "Pending",
    )

    feedback = st.session_state.pop("account_page_feedback", None)
    if feedback:
        st.success(feedback)

    if not acc_sid:
        st.warning(
            "`ACCOUNT_SPREADSHEET_ID` is not configured in `.env` or Streamlit Secrets. "
            "Configure it to load and maintain the Accounting Google Sheet."
        )

    # 1. Current Accounting Google Sheet Viewer
    with st.container(border=True):
        st.subheader("1. Authoritative Accounting Google Sheet")
        top_c1, top_c2, top_c3 = st.columns([2.4, 1.0, 1.0], vertical_alignment="bottom")
        top_c1.caption(
            f"Target Spreadsheet ID: `{acc_sid or '(not configured)'}`"
            + (f" • Tab: `{acc_ws}`" if acc_ws else " • Tab: *(auto-detect `Code` column)*")
        )
        if top_c2.button(
            "Load / Reload from Google Sheet",
            key="account_reload_btn",
            type="primary",
            disabled=not bool(acc_sid),
            width="stretch",
        ):
            try:
                with st.spinner("Loading Accounting Google Sheet..."):
                    gc = client_fn()
                    loaded = load_account_employees_from_sheet(
                        gc=gc,
                        spreadsheet_id=acc_sid,
                        target_worksheet=acc_ws,
                    )
                _store_loaded_account_data(loaded)
                st.success(
                    f"Loaded **{len(loaded['working_ids']):,}** working employees from tab `{loaded['worksheet_name']}`."
                )
            except Exception as exc:
                st.error(f"Could not load Accounting Google Sheet ({type(exc).__name__}): {exc}")

        if acc_sid:
            top_c3.link_button(
                "Open Accounting Sheet",
                f"https://docs.google.com/spreadsheets/d/{acc_sid}/edit",
                type="secondary",
                width="stretch",
            )

        acc_data = st.session_state.get("account_page_data")
        df_current: pd.DataFrame | None = (
            acc_data.get("df_table") if isinstance(acc_data, dict) else None
        )
        if isinstance(acc_data, dict) and isinstance(df_current, pd.DataFrame):
            counts = acc_data.get("counts") or {}
            issues = acc_data.get("issues") or []
            render_kpi_strip([
                {"label": "Working Employees", "value": f"{len(acc_data.get('working_ids') or set()):,}"},
                {"label": "Total Sheet Rows", "value": f"{len(df_current):,}"},
                {"label": "Columns", "value": f"{len(df_current.columns)}"},
                {"label": "Duplicates / Issues", "value": f"{len(issues):,}"},
                {"label": "Worksheet", "value": str(acc_data.get("worksheet_name") or "-")},
            ])
            if counts.get("duplicate_count", 0) or counts.get("malformed_count", 0):
                st.warning(
                    f"Detected {counts.get('duplicate_count', 0)} duplicate ID(s) and "
                    f"{counts.get('malformed_count', 0)} malformed ID(s) in the Accounting sheet."
                )

            search_q = str(
                st.text_input(
                    "Search Accounting Employees (ID, Name, Team, Unit, etc.)",
                    placeholder="e.g., G4A-054 or Sokha...",
                    key="account_search_input",
                )
                or ""
            ).strip()
            df_view = df_current
            if search_q:
                q_low = search_q.lower()
                mask = pd.Series(False, index=df_current.index)
                for col in df_current.columns:
                    mask = mask | df_current[col].fillna("").astype(str).str.lower().str.contains(q_low, regex=False)
                df_view = df_current.loc[mask]
                st.caption(f"Showing **{len(df_view):,}** of **{len(df_current):,}** row(s) matching `{search_q}`.")

            st.dataframe(df_view.head(500), width="stretch", hide_index=True)
            render_csv_download(
                "Download Accounting Employees CSV",
                df_view,
                file_name="account_employees.csv",
                key="account_download_csv_btn",
            )
        else:
            st.info("Click **Load / Reload from Google Sheet** above to inspect the live working-employee roster.")

    if not admin:
        render_readonly_notice("Account Employees Sync & CRUD")
        if st.button("← Back to Home", key="account_back_home_btn"):
            navigate_to_section("Home")
            st.rerun()
        return

    current_working_ids = (
        set(acc_data.get("working_ids") or set()) if isinstance(acc_data, dict) else set()
    )

    # 2. Sync from Excel Upload OR Another Google Sheet
    st.divider()
    with st.container(border=True):
        st.subheader("2. Sync Accounting Sheet (Excel Upload or Google Sheet)")
        sync_tab_excel, sync_tab_sheet = st.tabs(
            ["Sync from Excel (.xlsx)", "Sync from Another Google Sheet"]
        )

        with sync_tab_excel:
            acc_upload = st.file_uploader(
                "Upload Accounting Excel (.xlsx)",
                type=["xlsx"],
                key="account_excel_uploader",
                help="Parsed in memory only; employee PII is never written to local disk.",
            )
            if acc_upload is not None:
                try:
                    parsed_acc = load_account_employees_from_bytes(
                        acc_upload.getvalue(),
                        filename=acc_upload.name,
                    )
                    df_excel_prev = parsed_acc.get("df_table")
                    det_cols = parsed_acc.get("detected_columns") or []
                    st.success(
                        f"Parsed **{len(parsed_acc['working_ids']):,}** valid employee(s) from `{acc_upload.name}` "
                        f"(tab `{parsed_acc['worksheet_name']}`). Detected columns: `{', '.join(det_cols) or 'Code only'}`."
                    )
                    if current_working_ids:
                        diff = compute_account_diff_summary(current_working_ids, parsed_acc["working_ids"])
                        render_kpi_strip([
                            {"label": "+Added Working IDs", "value": len(diff["added_ids"])},
                            {"label": "-Removed (Resigned) IDs", "value": len(diff["removed_ids"])},
                            {"label": "Unchanged IDs", "value": diff["unchanged_count"]},
                        ])
                        if diff["added_ids"]:
                            st.caption(f"Added sample: `{', '.join(diff['added_ids'][:20])}`")
                        if diff["removed_ids"]:
                            st.caption(f"Removed sample: `{', '.join(diff['removed_ids'][:20])}`")

                    if isinstance(df_excel_prev, pd.DataFrame) and not df_excel_prev.empty:
                        st.dataframe(df_excel_prev.head(50), width="stretch", hide_index=True)

                    confirm_excel = st.checkbox(
                        f"Confirm replacing Accounting Google Sheet `{acc_sid}` with {len(df_excel_prev) if df_excel_prev is not None else 0:,} Excel row(s)",
                        value=False,
                        key="account_excel_sync_confirm",
                    )
                    if st.button(
                        "Sync Excel to Accounting Google Sheet",
                        key="account_excel_sync_btn",
                        type="primary",
                        disabled=(not confirm_excel or not acc_sid),
                        width="stretch",
                    ):
                        assert_admin_role(role, "sync Accounting Excel to Accounting Google Sheet")
                        with st.spinner("Syncing Accounting Excel to Google Sheet..."):
                            gc = client_fn()
                            sync_res = sync_account_excel_to_google_sheet(
                                gc=gc,
                                xlsx_bytes_or_path=acc_upload.getvalue(),
                                spreadsheet_id=acc_sid,
                                target_worksheet=acc_ws,
                                role=role,
                                filename=acc_upload.name,
                            )
                            reloaded = load_account_employees_from_sheet(
                                gc=gc,
                                spreadsheet_id=acc_sid,
                                target_worksheet=sync_res["worksheet_name"],
                            )
                        _store_loaded_account_data(reloaded)
                        record_stage_audit_event(
                            "account_excel_sync",
                            role,
                            f"Synced {sync_res['rows_written']} rows ({sync_res['valid_employee_count']} valid IDs) "
                            f"from Excel to {sync_res['spreadsheet_id']}/{sync_res['worksheet_name']}",
                        )
                        st.session_state["account_page_feedback"] = (
                            f"Synced **{sync_res['rows_written']:,}** row(s) from `{acc_upload.name}` to "
                            f"Accounting Google Sheet tab `{sync_res['worksheet_name']}`."
                        )
                        st.rerun()
                except Exception as exc:
                    st.error(f"Could not parse/sync Excel ({type(exc).__name__}): {exc}")

        with sync_tab_sheet:
            sc1, sc2 = st.columns([3.2, 1.0], vertical_alignment="bottom")
            raw_src_sid = sc1.text_input(
                "Source Google Sheet (ID or URL)",
                placeholder="Paste Google Sheet ID or https://docs.google.com/spreadsheets/d/...",
                key="account_src_sid",
            )
            load_src_tabs = sc2.button(
                "Load Source Tabs",
                key="account_load_src_tabs_btn",
                width="stretch",
            )

            parsed_src_sid = ""
            src_sid_err = ""
            if str(raw_src_sid or "").strip():
                try:
                    parsed_src_sid = parse_spreadsheet_id(raw_src_sid)
                except ValueError as exc:
                    src_sid_err = str(exc)

            if load_src_tabs:
                assert_admin_role(role, "load source Accounting sheet tabs")
                if src_sid_err or not parsed_src_sid:
                    st.error(src_sid_err or "Enter a valid source Google Sheet ID or URL.")
                else:
                    try:
                        gc = client_fn()
                        tabs = list_source_spreadsheet_worksheets(gc, parsed_src_sid)
                        st.session_state["account_src_tabs"] = list(tabs)
                        st.session_state["account_src_tabs_sid"] = parsed_src_sid
                        st.success(f"Loaded {len(tabs)} tab(s) from source spreadsheet.")
                    except Exception as exc:
                        st.error(f"Could not load source tabs ({type(exc).__name__}): {exc}")

            loaded_src_tabs = (
                st.session_state.get("account_src_tabs")
                if parsed_src_sid and st.session_state.get("account_src_tabs_sid") == parsed_src_sid
                else None
            )
            if isinstance(loaded_src_tabs, list) and loaded_src_tabs:
                sel_src_tab = st.selectbox(
                    "Source Worksheet Tab",
                    options=loaded_src_tabs,
                    key="account_src_tab_select",
                )
                src_ws_name = str(sel_src_tab).strip()
            else:
                src_ws_name = str(
                    st.text_input(
                        "Source Worksheet Tab (click 'Load Source Tabs' or type tab name)",
                        value="",
                        key="account_src_tab_text",
                    )
                    or ""
                ).strip()

            if src_sid_err:
                st.warning(src_sid_err)

            if st.button(
                "Load Source Sheet for Column Mapping",
                key="account_preview_src_sheet_btn",
                disabled=(not parsed_src_sid or bool(src_sid_err) or not src_ws_name),
                width="stretch",
            ):
                assert_admin_role(role, "preview source Accounting Google Sheet")
                try:
                    with st.spinner(f"Reading raw rows from `{src_ws_name}`..."):
                        gc = client_fn()
                        raw_vals = read_raw_source_worksheet_values(
                            gc=gc,
                            spreadsheet_id=parsed_src_sid,
                            worksheet_name=src_ws_name,
                        )
                    if not raw_vals:
                        st.warning(f"Tab `{src_ws_name}` is empty.")
                        st.session_state.pop("account_src_preview", None)
                    else:
                        detected_hdr = detect_header_row_index(raw_vals)
                        st.session_state["account_src_preview"] = {
                            "source_sid": parsed_src_sid,
                            "source_ws": src_ws_name,
                            "raw_values": raw_vals,
                            "default_header_row": detected_hdr,
                        }
                except Exception as exc:
                    st.session_state.pop("account_src_preview", None)
                    st.error(f"Could not read source Google Sheet ({type(exc).__name__}): {exc}")

            src_prev = st.session_state.get("account_src_preview")
            if (
                isinstance(src_prev, dict)
                and src_prev.get("source_sid") == parsed_src_sid
                and src_prev.get("source_ws") == src_ws_name
            ):
                raw_vals = src_prev["raw_values"]
                hdr_row_num = int(
                    st.number_input(
                        "Header Row Number (1-based)",
                        min_value=1,
                        max_value=min(len(raw_vals), 20),
                        value=min(int(src_prev.get("default_header_row", 1)), min(len(raw_vals), 20)),
                        step=1,
                        key=f"account_src_hdr_row_{parsed_src_sid}_{src_ws_name}",
                        help="Set to row 2 if row 1 contains Khmer titles and row 2 contains English headers (e.g. 'Code', 'Name').",
                    )
                )
                df_src_raw = build_source_preview_dataframe(raw_vals, header_row_1based=hdr_row_num)
                if df_src_raw.empty:
                    st.warning("No data rows found below the selected header row.")
                else:
                    st.caption(
                        f"Loaded **{len(df_src_raw):,}** raw row(s) and **{len(df_src_raw.columns)}** column(s) "
                        f"from `{src_ws_name}` (preview of first 5 rows):"
                    )
                    st.dataframe(df_src_raw.head(5), width="stretch", hide_index=True)

                    target_cols = (
                        list(df_current.columns)
                        if isinstance(df_current, pd.DataFrame) and not df_current.empty
                        else ["Code", "Name (Kh)", "Name (Eng)"]
                    )
                    src_col_options = ["(Skip)", *list(df_src_raw.columns)]

                    def _guess_default_src_col(t_col: str) -> int:
                        tl = t_col.strip().lower()
                        for idx, opt in enumerate(src_col_options):
                            if idx == 0:
                                continue
                            hdr_part = opt.split(": ", 1)[1].strip().lower() if ": " in opt else opt.lower()
                            if tl == "code" and hdr_part == "code":
                                return idx
                            if tl == hdr_part and hdr_part and not hdr_part.startswith("(col "):
                                return idx
                        return 0

                    st.markdown("**Match Source Columns → Accounting Sheet Columns**")
                    col_mapping: dict[str, str] = {}
                    map_cols = st.columns(2)
                    for idx, t_col in enumerate(target_cols):
                        with map_cols[idx % 2]:
                            chosen = st.selectbox(
                                f"Target `{t_col}` ← Source Column",
                                options=src_col_options,
                                index=_guess_default_src_col(t_col),
                                key=f"account_col_map_{parsed_src_sid}_{src_ws_name}_{hdr_row_num}_{t_col}",
                            )
                            if chosen != "(Skip)":
                                col_mapping[t_col] = str(chosen)

                    _MODE_UPSERT = "Update existing & Add new (keep other existing rows)"
                    _MODE_REPLACE = "Replace entire Accounting sheet (remove employees not in source)"
                    merge_choice = st.radio(
                        "Sync Action",
                        options=[_MODE_UPSERT, _MODE_REPLACE],
                        index=0,
                        key="account_src_merge_mode",
                    )
                    merge_mode_val = "upsert" if merge_choice == _MODE_UPSERT else "replace"

                    try:
                        df_merged, merge_sum = map_and_merge_account_dataframe(
                            df_source=df_src_raw,
                            column_mapping=col_mapping,
                            df_existing=df_current,
                            target_columns=target_cols,
                            merge_mode=merge_mode_val,
                        )
                        render_kpi_strip([
                            {"label": "Valid Source IDs", "value": f"{merge_sum['incoming_valid']:,}"},
                            {"label": "Updated Existing", "value": f"{merge_sum['updated_existing']:,}"},
                            {"label": "+Added New", "value": f"{merge_sum['added_new']:,}"},
                            {"label": "-Removed", "value": f"{merge_sum['removed']:,}"},
                            {"label": "Output Rows", "value": f"{merge_sum['total_output_rows']:,}"},
                        ])
                        st.markdown("**Mapped Output Preview (first 30 rows)**")
                        st.dataframe(df_merged.head(30), width="stretch", hide_index=True)

                        confirm_src_sync = st.checkbox(
                            f"Confirm writing {len(df_merged):,} row(s) ({merge_sum['updated_existing']} updated, "
                            f"{merge_sum['added_new']} added) to Accounting Sheet `{acc_sid}`",
                            value=False,
                            key="account_src_sync_confirm",
                        )
                        if st.button(
                            "Sync Mapped Data to Accounting Google Sheet",
                            key="account_src_sync_btn",
                            type="primary",
                            disabled=(not confirm_src_sync or not acc_sid),
                            width="stretch",
                        ):
                            assert_admin_role(role, "sync mapped Accounting employees from source Google Sheet")
                            try:
                                with st.spinner("Writing mapped data to Accounting Google Sheet..."):
                                    gc = client_fn()
                                    target_ws_name = (
                                        str(acc_data.get("worksheet_name") or acc_ws or "").strip()
                                        if isinstance(acc_data, dict)
                                        else (acc_ws or "")
                                    ) or None
                                    sync_res = sync_account_dataframe_to_google_sheet(
                                        gc=gc,
                                        df_table=df_merged,
                                        spreadsheet_id=acc_sid,
                                        target_worksheet=target_ws_name,
                                        role=role,
                                    )
                                    reloaded = load_account_employees_from_sheet(
                                        gc=gc,
                                        spreadsheet_id=acc_sid,
                                        target_worksheet=sync_res["worksheet_name"],
                                    )
                                _store_loaded_account_data(reloaded)
                                st.session_state.pop("account_src_preview", None)
                                record_stage_audit_event(
                                    "account_sheet_mapped_sync",
                                    role,
                                    f"Synced {sync_res['rows_written']} rows (mode={merge_mode_val}, "
                                    f"updated={merge_sum['updated_existing']}, added={merge_sum['added_new']}) "
                                    f"from {parsed_src_sid}/{src_ws_name} to {acc_sid}/{sync_res['worksheet_name']}",
                                )
                                st.session_state["account_page_feedback"] = (
                                    f"Synced **{sync_res['rows_written']:,}** row(s) "
                                    f"({merge_sum['updated_existing']} updated, {merge_sum['added_new']} added) "
                                    f"into Accounting tab `{sync_res['worksheet_name']}`."
                                )
                                st.rerun()
                            except Exception as exc:
                                st.error(f"Mapped sync failed ({type(exc).__name__}): {exc}")
                    except ValueError as map_err:
                        st.info(str(map_err))

    # 3. Employee CRUD (Create / Update / Delete)
    st.divider()
    with st.container(border=True):
        st.subheader("3. Manage Employees (Create, Update, Delete)")
        if not isinstance(df_current, pd.DataFrame) or df_current.empty:
            st.info(
                "Load the Accounting Google Sheet in Section 1 first to add, edit, or remove individual employees."
            )
        else:
            code_col = find_code_column(df_current.columns)
            other_cols = [c for c in df_current.columns if c != code_col]
            crud_tab_upsert, crud_tab_delete = st.tabs(
                ["Add / Update Employee", "Delete Employee(s) (Resigned)"]
            )

            with crud_tab_upsert:
                crud_mode = st.radio(
                    "Action",
                    options=["Create New Employee", "Edit Existing Employee"],
                    horizontal=True,
                    key="account_crud_mode",
                )
                prefill_row: dict[str, str] = {}
                if crud_mode == "Edit Existing Employee":
                    existing_codes = sorted(
                        {
                            str(v).strip()
                            for v in df_current[code_col].fillna("").astype(str).tolist()
                            if str(v).strip()
                        }
                    )
                    sel_edit_code = st.selectbox(
                        "Select Employee Code to Edit",
                        options=existing_codes,
                        key="account_crud_edit_select",
                    )
                    matched = df_current[
                        df_current[code_col].fillna("").astype(str).str.strip() == str(sel_edit_code)
                    ]
                    if not matched.empty:
                        prefill_row = {
                            c: str(matched.iloc[0].get(c, "") or "").strip()
                            for c in df_current.columns
                        }

                with st.form("account_crud_upsert_form"):
                    form_vals: dict[str, str] = {}
                    form_vals[code_col] = str(
                        st.text_input(
                            f"{code_col} (Employee ID)*",
                            value=prefill_row.get(code_col, ""),
                            disabled=(crud_mode == "Edit Existing Employee"),
                        )
                        or ""
                    ).strip()
                    if crud_mode == "Edit Existing Employee":
                        form_vals[code_col] = prefill_row.get(code_col, form_vals[code_col])

                    field_cols = st.columns(2)
                    for idx, col_name in enumerate(other_cols):
                        with field_cols[idx % 2]:
                            form_vals[col_name] = str(
                                st.text_input(
                                    col_name,
                                    value=prefill_row.get(col_name, ""),
                                )
                                or ""
                            ).strip()

                    submitted_upsert = st.form_submit_button(
                        "Save Employee to Accounting Google Sheet",
                        type="primary",
                        width="stretch",
                    )
                    if submitted_upsert:
                        assert_admin_role(role, "upsert Accounting employee")
                        try:
                            updated_df, action_taken = upsert_account_employee_row(df_current, form_vals)
                            with st.spinner("Saving to Accounting Google Sheet..."):
                                gc = client_fn()
                                target_ws_name = str(acc_data.get("worksheet_name") or acc_ws or "").strip() or None
                                sync_res = sync_account_dataframe_to_google_sheet(
                                    gc=gc,
                                    df_table=updated_df,
                                    spreadsheet_id=acc_sid,
                                    target_worksheet=target_ws_name,
                                    role=role,
                                )
                                reloaded = load_account_employees_from_sheet(
                                    gc=gc,
                                    spreadsheet_id=acc_sid,
                                    target_worksheet=sync_res["worksheet_name"],
                                )
                            _store_loaded_account_data(reloaded)
                            record_stage_audit_event(
                                f"account_employee_{action_taken}",
                                role,
                                f"{action_taken.title()} employee ID {form_vals[code_col].upper()} in {acc_sid}/{sync_res['worksheet_name']}",
                            )
                            st.session_state["account_page_feedback"] = (
                                f"Successfully **{action_taken}** employee `{form_vals[code_col].upper()}` "
                                f"in Accounting Google Sheet tab `{sync_res['worksheet_name']}`."
                            )
                            st.rerun()
                        except Exception as exc:
                            st.error(f"Could not save employee ({type(exc).__name__}): {exc}")

            with crud_tab_delete:
                existing_codes = sorted(
                    {
                        str(v).strip()
                        for v in df_current[code_col].fillna("").astype(str).tolist()
                        if str(v).strip()
                    }
                )
                existing_by_upper = {c.upper(): c for c in existing_codes}

                pasted_raw = str(
                    st.text_area(
                        "Paste Employee Codes to Remove (space, comma, tab, or newline separated)",
                        placeholder="e.g., G4B-1932 G4B-1920 G4B-1829 G4B-1759...",
                        height=90,
                        key="account_delete_paste_text",
                    )
                    or ""
                )
                pasted_tokens = parse_pasted_employee_codes(pasted_raw)
                pasted_matched = [existing_by_upper[t] for t in pasted_tokens if t in existing_by_upper]
                pasted_missing = [t for t in pasted_tokens if t not in existing_by_upper]

                if pasted_tokens:
                    if pasted_matched:
                        st.success(
                            f"Matched **{len(pasted_matched)}** pasted ID(s) in Accounting Sheet: "
                            f"`{', '.join(pasted_matched[:30])}`"
                            + (f" (+{len(pasted_matched) - 30} more)" if len(pasted_matched) > 30 else "")
                        )
                    if pasted_missing:
                        st.warning(
                            f"**{len(pasted_missing)}** pasted ID(s) not found in Accounting Sheet: "
                            f"`{', '.join(pasted_missing[:30])}`"
                            + (f" (+{len(pasted_missing) - 30} more)" if len(pasted_missing) > 30 else "")
                        )

                selected_codes = st.multiselect(
                    "Or Select Individual Employee Code(s) to Remove (Resigned / Inactive)",
                    options=existing_codes,
                    key="account_delete_codes",
                )
                codes_to_delete = list(dict.fromkeys([*pasted_matched, *selected_codes]))

                confirm_delete = st.checkbox(
                    f"Confirm permanently removing {len(codes_to_delete)} employee(s) from Accounting Google Sheet `{acc_sid}`",
                    value=False,
                    key="account_delete_confirm",
                )
                if st.button(
                    "Delete Selected from Accounting Google Sheet",
                    key="account_delete_btn",
                    type="primary",
                    disabled=(not confirm_delete or not codes_to_delete or not acc_sid),
                    width="stretch",
                ):
                    assert_admin_role(role, "delete Accounting employee(s)")
                    try:
                        remaining_df, deleted_cnt = delete_account_employee_rows(df_current, codes_to_delete)
                        with st.spinner("Updating Accounting Google Sheet..."):
                            gc = client_fn()
                            target_ws_name = str(acc_data.get("worksheet_name") or acc_ws or "").strip() or None
                            sync_res = sync_account_dataframe_to_google_sheet(
                                gc=gc,
                                df_table=remaining_df,
                                spreadsheet_id=acc_sid,
                                target_worksheet=target_ws_name,
                                role=role,
                            )
                            reloaded = load_account_employees_from_sheet(
                                gc=gc,
                                spreadsheet_id=acc_sid,
                                target_worksheet=sync_res["worksheet_name"],
                            )
                        _store_loaded_account_data(reloaded)
                        record_stage_audit_event(
                            "account_employee_deleted",
                            role,
                            f"Deleted {deleted_cnt} employee(s) from {acc_sid}/{sync_res['worksheet_name']}",
                        )
                        st.session_state["account_page_feedback"] = (
                            f"Removed **{deleted_cnt}** employee(s) from Accounting Google Sheet tab "
                            f"`{sync_res['worksheet_name']}`."
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not delete employee(s) ({type(exc).__name__}): {exc}")

    if st.button("← Back to Home", key="account_back_home_btn"):
        navigate_to_section("Home")
        st.rerun()
