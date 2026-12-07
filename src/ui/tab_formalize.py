"""Tab 2: Formalize Outputs & Master Sheet (Admin-only Steps 1-3 workflow)."""

from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from src.config import (
    CHECKPOINTS_DIR,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
    REPORT_SPREADSHEET_ID,
)
from src.formalize_dashboard import (
    assert_admin_role,
    collect_teams_with_progress,
    compute_preview_source_hash,
    compute_reconcile_input_hash,
    evaluate_step4_readiness,
    execute_protected_master_sync,
    load_checkpoints_from_local,
    load_checkpoints_from_uploads,
    prepare_master_export_preview,
    retry_execution_reports,
    run_formalize_validation_and_reconciliation,
)
from src.monitoring_dashboard import get_dashboard_setting
from src.registry import load_spreadsheet_registry
from src.sheets_client import get_authenticated_gspread_client
from src.ui.components import (
    render_csv_download,
    render_kpi_strip,
    render_section_header,
    require_admin,
)

REVIEW_CATEGORIES = [
    "Validation Issues",
    "Conflicts",
    "Rejected Rows",
    "Added / Updated",
    "Missing from Teams",
]

_VALIDATION_ISSUE_SPECS = [
    ("missing_employee_id", "Missing Employee ID", "BLOCKING"),
    ("missing_evaluator_id", "Missing Evaluator ID", "BLOCKING"),
    ("unknown_user_ids", "Unknown / Invalid User ID", "BLOCKING"),
    ("self_evaluations", "Self Evaluation", "BLOCKING"),
    ("invalid_relationships", "Invalid Relationship Type", "BLOCKING"),
    ("duplicate_records", "Duplicate Record", "WARNING"),
    ("wrong_team_records", "Wrong Team Assignment", "WARNING"),
    ("incomplete_evaluations", "Incomplete Evaluation", "WARNING"),
]

_STEP_TITLES = {
    1: "1. Collect Updates",
    2: "2. Validate & Reconcile",
    3: "3. Review Changes",
    4: "4. Sync Master",
}


def init_formalize_wizard_state() -> None:
    """Initialize Tab 2 session state keys without overwriting existing values."""
    st.session_state.setdefault("tab2_step", 1)
    st.session_state.setdefault("tab2_df_users", None)
    st.session_state.setdefault("tab2_df_master_baseline", None)
    st.session_state.setdefault("tab2_checkpoint_source", "")
    st.session_state.setdefault("tab2_checkpoint_error", "")
    st.session_state.setdefault("tab2_df_collected", None)
    st.session_state.setdefault("tab2_collection_errors", [])
    st.session_state.setdefault("tab2_last_collected_at", "")
    st.session_state.setdefault("tab2_registry", None)
    st.session_state.setdefault("tab2_validation_reconcile", None)
    st.session_state.setdefault("tab2_reconcile_error", "")
    st.session_state.setdefault("tab2_reconcile_input_hash", "")
    st.session_state.setdefault("tab2_export_preview", None)
    st.session_state.setdefault("tab2_preview_reconcile_hash", "")
    st.session_state.setdefault("tab2_previous_batch", None)
    st.session_state.setdefault("tab2_ack_partial_collection", False)
    st.session_state.setdefault("tab2_ack_conflicts", False)
    st.session_state.setdefault("tab2_ack_rejected", False)
    st.session_state.setdefault("tab2_sync_result", None)
    st.session_state.setdefault("tab2_sync_error", "")
    st.session_state.setdefault("tab2_include_unreturned", False)
    st.session_state.setdefault("tab2_include_conflicted_baseline", False)
    st.session_state.setdefault("tab2_review_category", REVIEW_CATEGORIES[0])
    st.session_state.setdefault("tab2_review_search", "")


def invalidate_from_reconciliation() -> None:
    """Clear future preview, sync result, and batch state derived from reconciliation results."""
    st.session_state["tab2_export_preview"] = None
    st.session_state["tab2_preview_reconcile_hash"] = ""
    st.session_state["tab2_previous_batch"] = None
    st.session_state["tab2_sync_result"] = None
    st.session_state["tab2_sync_error"] = ""


def invalidate_from_collection() -> None:
    """Clear reconciliation and downstream preview state when collection changes or fails."""
    st.session_state["tab2_validation_reconcile"] = None
    st.session_state["tab2_reconcile_error"] = ""
    st.session_state["tab2_reconcile_input_hash"] = ""
    st.session_state["tab2_ack_conflicts"] = False
    st.session_state["tab2_ack_rejected"] = False
    invalidate_from_reconciliation()


def invalidate_from_checkpoints() -> None:
    """Clear collected team data and all downstream state when checkpoints change or fail."""
    st.session_state["tab2_df_collected"] = None
    st.session_state["tab2_collection_errors"] = []
    st.session_state["tab2_last_collected_at"] = ""
    st.session_state["tab2_registry"] = None
    st.session_state["tab2_ack_partial_collection"] = False
    invalidate_from_collection()


def _sync_reconcile_options_from_widgets() -> None:
    """Persist Step 2 checkbox widget values into durable non-widget state and invalidate."""
    if "tab2_widget_include_unreturned" in st.session_state:
        st.session_state["tab2_include_unreturned"] = bool(
            st.session_state["tab2_widget_include_unreturned"]
        )
    if "tab2_widget_include_conflicted_baseline" in st.session_state:
        st.session_state["tab2_include_conflicted_baseline"] = bool(
            st.session_state["tab2_widget_include_conflicted_baseline"]
        )
    invalidate_from_collection()


def _clear_checkpoint_state(error_message: str) -> None:
    """Reset loaded checkpoints and all downstream state after a checkpoint failure."""
    st.session_state["tab2_df_users"] = None
    st.session_state["tab2_df_master_baseline"] = None
    st.session_state["tab2_checkpoint_source"] = ""
    st.session_state["tab2_checkpoint_error"] = error_message
    invalidate_from_checkpoints()


def check_local_checkpoints_availability(
    checkpoint_dir: Path = CHECKPOINTS_DIR,
) -> dict[str, object]:
    """Return existence status and file paths for local Notebook 01 checkpoints."""
    users_path = checkpoint_dir / "standardized_users.csv"
    master_path = checkpoint_dir / "master_relationships.csv"
    users_exists = users_path.exists()
    master_exists = master_path.exists()
    return {
        "available": bool(users_exists and master_exists),
        "users_exists": users_exists,
        "master_exists": master_exists,
        "users_path": users_path,
        "master_path": master_path,
    }


def build_validation_issues_table(validation_report: dict) -> pd.DataFrame:
    """Combine validation issue DataFrames with explicit issue_category and severity."""
    frames: list[pd.DataFrame] = []
    for key, label, severity in _VALIDATION_ISSUE_SPECS:
        df_issue = validation_report.get(key)
        if isinstance(df_issue, pd.DataFrame) and not df_issue.empty:
            part = df_issue.copy()
            part.insert(0, "issue_category", label)
            part.insert(1, "severity", severity)
            frames.append(part)

    if not frames:
        return pd.DataFrame(columns=["issue_category", "severity"])
    return pd.concat(frames, ignore_index=True).fillna("")


def build_added_updated_table(reconciliation_result: dict) -> pd.DataFrame:
    """Extract added and updated records from reconciliation audit log."""
    df_audit = reconciliation_result.get("df_audit_log")
    if not isinstance(df_audit, pd.DataFrame) or df_audit.empty:
        return pd.DataFrame(
            columns=[
                "employee_user_id",
                "evaluator_user_id",
                "relationship_type",
                "_reconcile_status",
                "_changed_fields",
                "_source_team",
            ]
        )
    mask = df_audit["_reconcile_status"].isin(["added", "updated"])
    return df_audit.loc[mask].copy().reset_index(drop=True)


def get_review_category_dataframe(
    validation_reconcile: dict,
    category: str,
) -> tuple[pd.DataFrame, str]:
    """Return (dataframe, classification_note) for the requested Step 3 review category."""
    validation = validation_reconcile.get("validation", {})
    reconciliation = validation_reconcile.get("reconciliation", {})

    if category == "Validation Issues":
        return (
            build_validation_issues_table(validation),
            "Includes both BLOCKING validation errors and WARNING notices (see 'severity' column).",
        )
    if category == "Conflicts":
        df = reconciliation.get("df_conflicts")
        return (
            df.copy() if isinstance(df, pd.DataFrame) else pd.DataFrame(),
            "BLOCKING: Conflicting evaluations for the same employee-evaluator pair.",
        )
    if category == "Rejected Rows":
        df = reconciliation.get("df_rejected")
        return (
            df.copy() if isinstance(df, pd.DataFrame) else pd.DataFrame(),
            "BLOCKING: Collected rows excluded due to missing/unknown IDs, self-eval, or invalid relationship.",
        )
    if category == "Added / Updated":
        return (
            build_added_updated_table(reconciliation),
            "CHANGE SUMMARY: Clean records that will be added or updated in the reconciled master.",
        )
    if category == "Missing from Teams":
        df = reconciliation.get("df_missing_from_teams")
        return (
            df.copy() if isinstance(df, pd.DataFrame) else pd.DataFrame(),
            "WARNING: Baseline relationships not returned by any team sheet.",
        )
    raise ValueError(f"Unsupported review category: {category}")


def filter_review_dataframe(df: pd.DataFrame, search_query: str) -> pd.DataFrame:
    """Case-insensitive substring search across all columns of a review DataFrame."""
    if df is None or df.empty:
        return pd.DataFrame(columns=df.columns if df is not None else [])
    query = str(search_query or "").strip().lower()
    if not query:
        return df.copy()
    mask = df.fillna("").astype(str).apply(
        lambda row: any(query in val.lower() for val in row),
        axis=1,
    )
    return df.loc[mask].copy().reset_index(drop=True)


def split_validation_errors_and_warnings(
    validation_reconcile: dict,
) -> tuple[list[str], list[str]]:
    """Separate blocking errors from non-blocking warnings for Step 2 display."""
    validation = validation_reconcile.get("validation", {})
    v_summary = validation.get("summary", {})
    r_summary = validation_reconcile.get("reconciliation", {}).get("summary", {})

    errors: list[str] = []
    warnings: list[str] = []

    if v_summary.get("missing_columns_count", 0) > 0:
        errors.append(f"Missing required columns: {validation.get('missing_columns', [])}")
    if v_summary.get("missing_employee_id", 0) > 0:
        errors.append(f"Missing employee_user_id: {v_summary['missing_employee_id']} row(s)")
    if v_summary.get("missing_evaluator_id", 0) > 0:
        errors.append(f"Missing evaluator_user_id: {v_summary['missing_evaluator_id']} row(s)")
    if v_summary.get("unknown_user_ids", 0) > 0:
        errors.append(f"Unknown or invalid user IDs: {v_summary['unknown_user_ids']} row(s)")
    if v_summary.get("self_evaluations", 0) > 0:
        errors.append(f"Self-evaluations detected: {v_summary['self_evaluations']} row(s)")
    if v_summary.get("invalid_relationships", 0) > 0:
        errors.append(f"Invalid relationship_type: {v_summary['invalid_relationships']} row(s)")
    if r_summary.get("conflict_rows", 0) > 0:
        errors.append(f"Reconciliation conflicts: {r_summary['conflict_rows']} row(s)")
    if r_summary.get("rejected_rows", 0) > 0:
        errors.append(f"Rejected collected rows: {r_summary['rejected_rows']} row(s)")

    if v_summary.get("unexpected_columns_count", 0) > 0:
        warnings.append(f"Unexpected columns ignored: {validation.get('unexpected_columns', [])}")
    if v_summary.get("duplicate_records", 0) > 0:
        warnings.append(f"Duplicate collected records: {v_summary['duplicate_records']} row(s)")
    if v_summary.get("wrong_team_records", 0) > 0:
        warnings.append(f"Wrong team assignments: {v_summary['wrong_team_records']} row(s)")
    if v_summary.get("incomplete_evaluations", 0) > 0:
        warnings.append(f"Incomplete evaluations: {v_summary['incomplete_evaluations']} row(s)")
    if r_summary.get("excluded_unreturned_records", 0) > 0:
        warnings.append(
            f"Excluded unreturned baseline records: {r_summary['excluded_unreturned_records']} row(s)"
        )

    return errors, warnings


def _render_step_navigation_bar() -> None:
    current_step = int(st.session_state.get("tab2_step", 1))
    cols = st.columns(4)
    for step_num, col in enumerate(cols, start=1):
        label = _STEP_TITLES[step_num]
        button_type = "primary" if step_num == current_step else "secondary"
        if col.button(label, key=f"tab2_nav_step_{step_num}", type=button_type, use_container_width=True):
            st.session_state["tab2_step"] = step_num
            st.rerun()


def _render_step_1_collect(role: str | None) -> None:
    st.markdown("### Step 1 — Collect Updates")
    avail = check_local_checkpoints_availability(CHECKPOINTS_DIR)

    # Auto-load local checkpoints when both files are available and not yet loaded
    if (
        avail["available"]
        and st.session_state.get("tab2_df_users") is None
        and st.session_state.get("tab2_df_master_baseline") is None
        and not st.session_state.get("tab2_checkpoint_error")
    ):
        try:
            df_u, df_m = load_checkpoints_from_local(CHECKPOINTS_DIR)
            st.session_state["tab2_df_users"] = df_u
            st.session_state["tab2_df_master_baseline"] = df_m
            st.session_state["tab2_checkpoint_source"] = f"local ({CHECKPOINTS_DIR})"
        except Exception as exc:
            st.session_state["tab2_checkpoint_error"] = str(exc)

    missing_local = [
        name
        for name, exists_flag in (
            ("standardized_users.csv", avail["users_exists"]),
            ("master_relationships.csv", avail["master_exists"]),
        )
        if not exists_flag
    ]

    with st.container(border=True):
        st.markdown("**1A. Baseline Checkpoints (`standardized_users.csv` & `master_relationships.csv`)**")
        if avail["available"]:
            st.success(f"Local checkpoints available in `{CHECKPOINTS_DIR}`.")
            if st.button("Reload Local Checkpoints", key="tab2_load_local_cp_btn"):
                assert_admin_role(role, "load local checkpoints")
                try:
                    df_u, df_m = load_checkpoints_from_local(CHECKPOINTS_DIR)
                    st.session_state["tab2_df_users"] = df_u
                    st.session_state["tab2_df_master_baseline"] = df_m
                    st.session_state["tab2_checkpoint_source"] = f"local ({CHECKPOINTS_DIR})"
                    st.session_state["tab2_checkpoint_error"] = ""
                    invalidate_from_checkpoints()
                    st.rerun()
                except Exception as exc:
                    _clear_checkpoint_state(str(exc))
        else:
            st.warning(
                f"Missing local checkpoint file(s) in `{CHECKPOINTS_DIR}`: "
                f"`{', '.join(missing_local)}`. "
                "Generate them via `notebooks/01_process_and_distribute.ipynb` or upload both CSVs below."
            )

            with st.expander("Upload Checkpoint CSVs", expanded=True):
                col_u, col_m = st.columns(2)
                with col_u:
                    users_upload = st.file_uploader(
                        "standardized_users.csv",
                        type=["csv"],
                        key="tab2_upload_users",
                    )
                with col_m:
                    master_upload = st.file_uploader(
                        "master_relationships.csv",
                        type=["csv"],
                        key="tab2_upload_master",
                    )
                if st.button("Validate & Load Uploaded Checkpoints", key="tab2_load_upload_cp_btn"):
                    assert_admin_role(role, "validate uploaded checkpoints")
                    missing_uploads = [
                        name
                        for name, obj in (
                            ("standardized_users.csv", users_upload),
                            ("master_relationships.csv", master_upload),
                        )
                        if obj is None
                    ]
                    if missing_uploads:
                        _clear_checkpoint_state(
                            f"Missing uploaded checkpoint file(s): {', '.join(missing_uploads)}."
                        )
                    else:
                        try:
                            df_u, df_m = load_checkpoints_from_uploads(users_upload, master_upload)
                            st.session_state["tab2_df_users"] = df_u
                            st.session_state["tab2_df_master_baseline"] = df_m
                            st.session_state["tab2_checkpoint_source"] = (
                                f"upload ({users_upload.name}, {master_upload.name})"
                            )
                            st.session_state["tab2_checkpoint_error"] = ""
                            invalidate_from_checkpoints()
                            st.rerun()
                        except Exception as exc:
                            _clear_checkpoint_state(str(exc))

        if st.session_state.get("tab2_checkpoint_error"):
            st.error(f"Checkpoint validation failed: {st.session_state['tab2_checkpoint_error']}")

        df_u_loaded = st.session_state.get("tab2_df_users")
        df_m_loaded = st.session_state.get("tab2_df_master_baseline")
        if df_u_loaded is not None and df_m_loaded is not None:
            st.info(
                f"Checkpoints loaded from **{st.session_state.get('tab2_checkpoint_source')}**: "
                f"{len(df_u_loaded)} users, {len(df_m_loaded)} baseline relationships."
            )

    with st.container(border=True):
        st.markdown("**1B. Collect Team `master_evaluations` Worksheets**")
        try:
            registry = load_spreadsheet_registry()
        except Exception as exc:
            registry = {}
            st.error(f"Unable to load team spreadsheet registry: {exc}")

        checkpoints_ready = (
            st.session_state.get("tab2_df_users") is not None
            and st.session_state.get("tab2_df_master_baseline") is not None
        )
        collect_label = (
            "Re-collect Team Updates"
            if st.session_state.get("tab2_df_collected") is not None
            else "Collect Team Updates"
        )

        if st.button(
            collect_label,
            key="tab2_collect_teams_btn",
            type="primary",
            disabled=not (checkpoints_ready and bool(registry)),
        ):
            assert_admin_role(role, "collect team updates")
            with st.status("Collecting team evaluations...", expanded=True) as status:
                progress_bar = st.progress(0.0)
                progress_text = st.empty()

                def _on_progress(completed: int, total: int, team_name: str) -> None:
                    frac = (completed / total) if total > 0 else 1.0
                    progress_bar.progress(min(max(frac, 0.0), 1.0))
                    progress_text.caption(f"Completed {completed}/{total} — Current team: {team_name}")

                try:
                    gc = get_authenticated_gspread_client()
                    df_collected, errors = collect_teams_with_progress(
                        gc=gc,
                        registry=registry,
                        progress_callback=_on_progress,
                    )
                    st.session_state["tab2_df_collected"] = df_collected
                    st.session_state["tab2_collection_errors"] = errors
                    st.session_state["tab2_last_collected_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    st.session_state["tab2_registry"] = registry
                    invalidate_from_collection()
                    status.update(
                        label=f"Collection finished: {len(df_collected)} rows, {len(errors)} error(s).",
                        state="complete" if not errors else "error",
                        expanded=bool(errors),
                    )
                except Exception as exc:
                    st.session_state["tab2_df_collected"] = None
                    st.session_state["tab2_collection_errors"] = []
                    st.session_state["tab2_last_collected_at"] = ""
                    st.session_state["tab2_registry"] = None
                    invalidate_from_collection()
                    status.update(label=f"Collection failed: {exc}", state="error", expanded=True)
                    st.error(f"Team collection failed: {exc}")

        df_coll = st.session_state.get("tab2_df_collected")
        coll_errors = st.session_state.get("tab2_collection_errors", [])
        if df_coll is not None:
            st.caption(
                f"Last collected at `{st.session_state.get('tab2_last_collected_at', '-')}` • "
                f"{len(df_coll)} non-empty evaluation row(s)."
            )
        if coll_errors:
            st.warning(f"{len(coll_errors)} team(s) reported collection errors. You can safely re-collect.")
            st.dataframe(pd.DataFrame(coll_errors), use_container_width=True, hide_index=True)

    col_next, _ = st.columns([0.3, 0.7])
    if col_next.button(
        "Next: Validate & Reconcile →",
        key="tab2_step1_next_btn",
        disabled=st.session_state.get("tab2_df_collected") is None,
    ):
        st.session_state["tab2_step"] = 2
        st.rerun()


def _render_step_2_validate_reconcile(role: str | None) -> None:
    st.markdown("### Step 2 — Validate & Reconcile")
    df_coll = st.session_state.get("tab2_df_collected")
    df_u = st.session_state.get("tab2_df_users")
    df_m = st.session_state.get("tab2_df_master_baseline")

    if df_coll is None or df_u is None or df_m is None:
        st.info("Complete Step 1 (load checkpoints and collect team updates) before validating.")
        if st.button("← Back to Step 1", key="tab2_step2_missing_back_btn"):
            st.session_state["tab2_step"] = 1
            st.rerun()
        return

    with st.expander("Reconciliation Options (Defaults Preserved)", expanded=False):
        st.checkbox(
            "Include unreturned baseline records",
            value=bool(st.session_state.get("tab2_include_unreturned", False)),
            key="tab2_widget_include_unreturned",
            on_change=_sync_reconcile_options_from_widgets,
        )
        st.checkbox(
            "Preserve conflicted baseline records",
            value=bool(st.session_state.get("tab2_include_conflicted_baseline", False)),
            key="tab2_widget_include_conflicted_baseline",
            on_change=_sync_reconcile_options_from_widgets,
        )

    if st.button("Run Validation & Reconciliation", key="tab2_run_reconcile_btn", type="primary"):
        assert_admin_role(role, "run validation and reconciliation")
        try:
            inc_unret = bool(st.session_state.get("tab2_include_unreturned", False))
            inc_conf = bool(st.session_state.get("tab2_include_conflicted_baseline", False))
            result = run_formalize_validation_and_reconciliation(
                df_collected=df_coll,
                df_master_baseline=df_m,
                df_standardized_users=df_u,
                include_unreturned=inc_unret,
                include_conflicted_baseline=inc_conf,
            )
            st.session_state["tab2_validation_reconcile"] = result
            st.session_state["tab2_reconcile_error"] = ""
            st.session_state["tab2_reconcile_input_hash"] = compute_reconcile_input_hash(
                df_u, df_m, df_coll, inc_unret, inc_conf
            )
            st.session_state["tab2_ack_conflicts"] = False
            st.session_state["tab2_ack_rejected"] = False
            invalidate_from_reconciliation()
        except Exception as exc:
            invalidate_from_collection()
            st.session_state["tab2_reconcile_error"] = str(exc)

    if st.session_state.get("tab2_reconcile_error"):
        st.error(f"Validation and reconciliation failed: {st.session_state['tab2_reconcile_error']}")

    val_rec = st.session_state.get("tab2_validation_reconcile")
    if val_rec is not None:
        r_sum = val_rec["reconciliation"]["summary"]
        render_kpi_strip([
            {"label": "Collected Records", "value": r_sum.get("collected_records", 0)},
            {"label": "Updated Records", "value": r_sum.get("updated_records", 0)},
            {"label": "Added Records", "value": r_sum.get("added_records", 0)},
            {"label": "Unchanged Records", "value": r_sum.get("unchanged_records", 0)},
        ])
        render_kpi_strip([
            {"label": "Conflicts", "value": r_sum.get("conflict_rows", 0)},
            {"label": "Rejected Records", "value": r_sum.get("rejected_rows", 0)},
            {"label": "Excluded Unreturned", "value": r_sum.get("excluded_unreturned_records", 0)},
        ])

        errors, warnings = split_validation_errors_and_warnings(val_rec)
        if errors:
            st.error("**Blocking Errors / Issues:**\n" + "\n".join(f"- {item}" for item in errors))
        if warnings:
            st.warning("**Warnings:**\n" + "\n".join(f"- {item}" for item in warnings))
        if not errors and not warnings:
            st.success("Validation and reconciliation completed with zero errors or warnings.")

    col_back, col_next, _ = st.columns([0.25, 0.3, 0.45])
    if col_back.button("← Back to Collect", key="tab2_step2_back_btn"):
        st.session_state["tab2_step"] = 1
        st.rerun()
    if col_next.button(
        "Next: Review Changes →",
        key="tab2_step2_next_btn",
        disabled=val_rec is None,
    ):
        st.session_state["tab2_step"] = 3
        st.rerun()


def _render_step_3_review() -> None:
    st.markdown("### Step 3 — Review Changes")
    val_rec = st.session_state.get("tab2_validation_reconcile")
    if val_rec is None:
        st.info("Run Step 2 (Validate & Reconcile) before reviewing changes.")
        if st.button("← Back to Step 2", key="tab2_step3_missing_back_btn"):
            st.session_state["tab2_step"] = 2
            st.rerun()
        return

    errors, warnings = split_validation_errors_and_warnings(val_rec)
    col_err, col_warn = st.columns(2)
    with col_err:
        if errors:
            st.error(f"Blocking issues: {len(errors)} category(ies) require attention.")
        else:
            st.success("Blocking issues: None")
    with col_warn:
        if warnings:
            st.warning(f"Warnings: {len(warnings)} notice(s) for review.")
        else:
            st.info("Warnings: None")

    col_cat, col_search = st.columns([0.4, 0.6])
    with col_cat:
        category = st.selectbox(
            "Review Category",
            options=REVIEW_CATEGORIES,
            key="tab2_review_category",
        )
    with col_search:
        search_query = st.text_input(
            "Search Table",
            placeholder="Filter by employee ID, evaluator ID, team, reason...",
            key="tab2_review_search",
        )

    df_raw, classification_note = get_review_category_dataframe(val_rec, category)
    df_filtered = filter_review_dataframe(df_raw, search_query)

    if classification_note.startswith("BLOCKING"):
        st.error(classification_note)
    elif classification_note.startswith("WARNING"):
        st.warning(classification_note)
    else:
        st.info(classification_note)

    st.caption(f"Showing {len(df_filtered)} of {len(df_raw)} record(s) in **{category}**.")
    st.dataframe(df_filtered, use_container_width=True, hide_index=True)

    slug = category.lower().replace(" / ", "_").replace(" ", "_")
    render_csv_download(
        f"Download {category} CSV",
        df_filtered,
        file_name=f"formalize_{slug}.csv",
        key=f"tab2_download_{slug}",
    )

    col_back, col_next, _ = st.columns([0.3, 0.35, 0.35])
    if col_back.button("← Back to Validate & Reconcile", key="tab2_step3_back_btn"):
        st.session_state["tab2_step"] = 2
        st.rerun()
    if col_next.button("Next: Sync Master Sheet →", key="tab2_step3_next_btn"):
        st.session_state["tab2_step"] = 4
        st.rerun()


def _current_step4_readiness(role: str | None) -> dict:
    return evaluate_step4_readiness(
        role=role,
        df_users=st.session_state.get("tab2_df_users"),
        df_master_baseline=st.session_state.get("tab2_df_master_baseline"),
        df_collected=st.session_state.get("tab2_df_collected"),
        registry=st.session_state.get("tab2_registry"),
        collection_errors=st.session_state.get("tab2_collection_errors", []),
        validation_reconcile=st.session_state.get("tab2_validation_reconcile"),
        include_unreturned=bool(st.session_state.get("tab2_include_unreturned", False)),
        include_conflicted_baseline=bool(st.session_state.get("tab2_include_conflicted_baseline", False)),
        reconcile_input_hash=st.session_state.get("tab2_reconcile_input_hash", ""),
        export_preview=st.session_state.get("tab2_export_preview"),
        preview_reconcile_hash=st.session_state.get("tab2_preview_reconcile_hash", ""),
        ack_partial_collection=bool(st.session_state.get("tab2_ack_partial_collection", False)),
        ack_conflicts=bool(st.session_state.get("tab2_ack_conflicts", False)),
        ack_rejected=bool(st.session_state.get("tab2_ack_rejected", False)),
    )


@st.dialog("Confirm Master Google Sheet Synchronization", width="large")
def _open_master_sync_dialog(role: str | None) -> None:
    require_admin(role, "Master Google Sheet Synchronization")
    readiness = _current_step4_readiness(role)
    if not readiness["can_sync"]:
        st.error(
            "Synchronization prerequisites are not met:\n"
            + "\n".join(f"- {r}" for r in readiness["blocking_reasons"] + readiness["required_acks"] + readiness["preview_reasons"])
        )
        return

    preview = st.session_state["tab2_export_preview"]
    dest = preview["destination_snapshot"]
    batch_info = preview["batch_info"]
    df_export = preview["df_export"]
    run_id = batch_info["run_context"]["run_id"]

    st.warning(
        "This operation updates **columns A:N** of the Master Google Sheet "
        f"(`{dest['worksheet_title']}`, GID `{dest['worksheet_gid']}`) while preserving columns **O:Z**."
    )
    st.markdown(
        f"- **Target Spreadsheet:** `{dest['spreadsheet_title']}` (`{FINAL_MASTER_SPREADSHEET_ID}`)\n"
        f"- **Target Worksheet:** `{dest['worksheet_title']}` (GID `{dest['worksheet_gid']}`)\n"
        f"- **Final Export Rows:** `{len(df_export)}` (current body rows: `{dest['populated_body_rows']}`)\n"
        f"- **Batch Run ID:** `{run_id}`"
    )

    confirm_checked = st.checkbox(
        "I confirm updating columns A:N on the Master Google Sheet.",
        key="tab2_dialog_confirm_sync",
    )
    col_confirm, col_cancel = st.columns(2)
    with col_confirm:
        if st.button(
            "Confirm & Synchronize Master Sheet",
            key="tab2_confirm_sync_btn",
            type="primary",
            disabled=not confirm_checked,
        ):
            assert_admin_role(role, "Master Google Sheet Synchronization")
            val_rec = st.session_state["tab2_validation_reconcile"]
            report_id = get_dashboard_setting("REPORT_SPREADSHEET_ID", REPORT_SPREADSHEET_ID)
            try:
                gc = get_authenticated_gspread_client()
                sync_res = execute_protected_master_sync(
                    role=role,
                    confirmed=True,
                    gc=gc,
                    registry=st.session_state["tab2_registry"],
                    df_collected=st.session_state["tab2_df_collected"],
                    collection_errors=st.session_state.get("tab2_collection_errors", []),
                    validation_report=val_rec["validation"],
                    reconciliation_result=val_rec["reconciliation"],
                    df_export=df_export,
                    expected_destination_snapshot=dest,
                    batch_info=batch_info,
                    spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                    worksheet_gid=FINAL_MASTER_WORKSHEET_GID,
                    report_spreadsheet_id=report_id,
                    enable_sheets_reporting=bool(report_id),
                    ack_partial_collection=bool(st.session_state.get("tab2_ack_partial_collection", False)),
                )
                st.session_state["tab2_sync_result"] = sync_res
                st.session_state["tab2_sync_error"] = ""
            except Exception as exc:
                st.session_state["tab2_sync_result"] = None
                st.session_state["tab2_sync_error"] = str(exc)
                st.session_state["tab2_export_preview"] = None
                st.session_state["tab2_preview_reconcile_hash"] = ""
            st.rerun()
    with col_cancel:
        if st.button("Cancel", key="tab2_cancel_sync_btn"):
            st.rerun()


def _render_step_4_sync(role: str | None) -> None:
    require_admin(role, "Master Google Sheet Synchronization")
    st.markdown("### Step 4 — Preview & Sync Master Sheet")

    readiness = _current_step4_readiness(role)
    if readiness["blocking_reasons"]:
        st.error(
            "**Step 4 Blocked — Prerequisites Not Met:**\n"
            + "\n".join(f"- {item}" for item in readiness["blocking_reasons"])
        )
        if st.button("← Back to Review Changes", key="tab2_step4_blocked_back_btn"):
            st.session_state["tab2_step"] = 3
            st.rerun()
        return

    val_rec = st.session_state["tab2_validation_reconcile"]
    reconciliation = val_rec["reconciliation"]
    r_sum = reconciliation["summary"]
    df_u = st.session_state["tab2_df_users"]
    registry = st.session_state["tab2_registry"]
    coll_errors = st.session_state.get("tab2_collection_errors", [])
    total_teams = len(registry)
    failed_teams = len(coll_errors)
    succeeded_teams = max(total_teams - failed_teams, 0)
    inc_unret = bool(st.session_state.get("tab2_include_unreturned", False))
    inc_conf = bool(st.session_state.get("tab2_include_conflicted_baseline", False))
    missing_from_teams_count = len(reconciliation.get("df_missing_from_teams", pd.DataFrame()))
    excluded_unreturned_count = int(r_sum.get("excluded_unreturned_records", 0))
    final_master_count = int(r_sum.get("final_master_records", 0))

    with st.container(border=True):
        st.markdown("**4A. Synchronization Impact Summary**")
        render_kpi_strip([
            {"label": "Collected Records", "value": int(r_sum.get("collected_records", 0))},
            {"label": "Teams Succeeded / Failed", "value": f"{succeeded_teams} / {failed_teams}"},
            {"label": "Added / Updated / Unchanged", "value": f"{r_sum.get('added_records', 0)} / {r_sum.get('updated_records', 0)} / {r_sum.get('unchanged_records', 0)}"},
            {"label": "Final Reconciled Rows", "value": final_master_count},
        ])
        render_kpi_strip([
            {"label": "Conflicts", "value": readiness["conflict_count"]},
            {"label": "Rejected Rows", "value": readiness["rejected_count"]},
            {"label": "Missing from Teams", "value": missing_from_teams_count},
            {"label": "Excluded Unreturned", "value": excluded_unreturned_count},
        ])
        st.caption(
            f"Target Master Sheet: `{FINAL_MASTER_SPREADSHEET_ID}` (Worksheet GID `{FINAL_MASTER_WORKSHEET_GID}`) • "
            f"Options: `include_unreturned={inc_unret}`, `include_conflicted_baseline={inc_conf}`"
        )
        if excluded_unreturned_count > 0:
            st.info(
                f"{excluded_unreturned_count} baseline record(s) not returned by teams are excluded from the final export "
                "because `include_unreturned=False`."
            )
        elif inc_unret and missing_from_teams_count > 0:
            st.info(
                f"{missing_from_teams_count} unreturned baseline record(s) are preserved in the final export "
                "because `include_unreturned=True`."
            )

    if coll_errors:
        with st.container(border=True):
            st.warning(
                f"**Partial Collection Detected:** {failed_teams} team(s) failed during collection. "
                "Synchronization is blocked until you explicitly acknowledge partial collection."
            )
            st.dataframe(pd.DataFrame(coll_errors), use_container_width=True, hide_index=True)
            st.checkbox(
                "I acknowledge the partial collection and understand unreturned records from failed teams follow the selected reconciliation options.",
                key="tab2_ack_partial_collection",
            )

    if readiness["conflict_count"] > 0 or readiness["rejected_count"] > 0:
        with st.container(border=True):
            if readiness["conflict_count"] > 0:
                st.warning(
                    f"**Conflicts Present ({readiness['conflict_count']}):** Conflicting rows are handled per the selected "
                    "`include_conflicted_baseline` option; acknowledgment does not alter conflict resolution."
                )
                st.checkbox(
                    "I have reviewed the conflicts in Step 3 and acknowledge proceeding.",
                    key="tab2_ack_conflicts",
                )
            if readiness["rejected_count"] > 0:
                st.warning(
                    f"**Rejected Rows Present ({readiness['rejected_count']}):** Rejected rows are excluded from the Master export."
                )
                st.checkbox(
                    "I have reviewed the rejected rows in Step 3 and acknowledge they will be excluded.",
                    key="tab2_ack_rejected",
                )

    readiness = _current_step4_readiness(role)
    if readiness["required_acks"]:
        st.warning(
            "**Required Acknowledgments Remaining:**\n"
            + "\n".join(f"- {item}" for item in readiness["required_acks"])
        )

    with st.container(border=True):
        st.markdown("**4B. Master Export Preview (Columns A:N Only)**")
        if st.button(
            "Refresh Master Export Preview" if st.session_state.get("tab2_export_preview") is not None else "Generate Master Export Preview",
            key="tab2_generate_preview_btn",
            disabled=not readiness["can_preview"],
        ):
            assert_admin_role(role, "preview Master Google Sheet export")
            try:
                gc = get_authenticated_gspread_client()
                preview = prepare_master_export_preview(
                    gc=gc,
                    reconciliation_result=reconciliation,
                    df_standardized_users=df_u,
                    spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                    worksheet_gid=FINAL_MASTER_WORKSHEET_GID,
                    previous_batch=st.session_state.get("tab2_previous_batch"),
                )
                st.session_state["tab2_export_preview"] = preview
                st.session_state["tab2_preview_reconcile_hash"] = compute_preview_source_hash(
                    reconciliation, df_u
                )
                st.session_state["tab2_previous_batch"] = preview["batch_info"]
                st.session_state["tab2_sync_error"] = ""
            except Exception as exc:
                st.session_state["tab2_export_preview"] = None
                st.session_state["tab2_preview_reconcile_hash"] = ""
                st.error(f"Unable to prepare Master export preview: {exc}")

        readiness = _current_step4_readiness(role)
        preview = st.session_state.get("tab2_export_preview")
        if preview is not None and not readiness["preview_reasons"]:
            dest = preview["destination_snapshot"]
            batch_info = preview["batch_info"]
            df_export = preview["df_export"]
            st.success(
                f"Preview ready for **{dest['spreadsheet_title']}** → `{dest['worksheet_title']}` "
                f"(GID `{dest['worksheet_gid']}`) • **Final Export Rows:** `{len(df_export)}` • "
                f"**Batch Run ID:** `{batch_info['run_context']['run_id']}`"
            )
            st.caption(
                f"Columns O:Z preserved intact: `{dest.get('headers_o_plus', [])}` • "
                f"Current destination body rows: `{dest['populated_body_rows']}`"
            )
            df_preview_display = df_export.head(20).copy()
            seen_cols: dict[str, int] = {}
            display_cols: list[str] = []
            for col in df_preview_display.columns:
                col_str = str(col)
                count = seen_cols.get(col_str, 0) + 1
                seen_cols[col_str] = count
                display_cols.append(col_str if count == 1 else f"{col_str} ({count})")
            df_preview_display.columns = display_cols
            st.dataframe(df_preview_display, use_container_width=True, hide_index=True)
        elif readiness["preview_reasons"]:
            st.info("\n".join(readiness["preview_reasons"]))

    if st.button(
        "Synchronize Master Google Sheet…",
        key="tab2_open_sync_dialog_btn",
        type="primary",
        disabled=not readiness["can_sync"],
    ):
        _open_master_sync_dialog(role)

    _render_step4_sync_result(role)

    if st.button("← Back to Review Changes", key="tab2_step4_back_btn"):
        st.session_state["tab2_step"] = 3
        st.rerun()


def _render_step4_sync_result(role: str | None) -> None:
    sync_error = st.session_state.get("tab2_sync_error", "")
    if sync_error:
        st.error(f"**Master Synchronization Failed:** {sync_error}")

    res = st.session_state.get("tab2_sync_result")
    if not isinstance(res, dict):
        return

    status = res.get("status", "")
    ver = res.get("verification", {})
    run_id = res.get("run_id", "")
    backup_path = res.get("backup_path", "")
    report_res = res.get("report_result") or {}
    sheets_status = str(report_res.get("summary", {}).get("sheets_reporting_status", "UNKNOWN"))
    report_err = res.get("report_error")

    if status == "VERIFICATION_FAILED":
        st.error(
            "**Master Synchronization Failed Post-Write Verification (`VERIFICATION_FAILED`):**\n"
            f"- `headers_match={ver.get('headers_match')}`, `o_to_z_intact={ver.get('o_to_z_intact')}`, "
            f"`values_match={ver.get('values_match')}` (`expected={ver.get('expected_rows')}`, `actual={ver.get('actual_rows')}`)\n"
            f"- Local backup saved at: `{backup_path}`"
        )
    elif status == "SUCCESS":
        report_note = (
            "Google Sheets reporting is disabled; local audit reports were saved."
            if sheets_status == "DISABLED"
            else f"Audit reports published (`{sheets_status}`)."
        )
        st.success(
            "**Master Synchronization & Verification Succeeded (`SUCCESS`):**\n"
            f"- Batch Run ID: `{run_id}` • Verified rows: `{ver.get('actual_rows')}` • Columns O:Z intact: `{ver.get('o_to_z_intact')}`\n"
            f"- Local backup: `{backup_path}`\n"
            f"- {report_note}"
        )
    elif status == "PARTIAL_FAILURE":
        failure_kind = (
            "Report publishing partially failed"
            if sheets_status == "PARTIAL_FAILURE"
            else "Report publishing failed"
        )
        st.warning(
            f"**Master Google Sheet A:N Update Succeeded & Verified — {failure_kind} (`PARTIAL_FAILURE`):**\n"
            f"- Batch Run ID: `{run_id}` • Verified Master rows: `{ver.get('actual_rows')}` • Columns O:Z intact: `{ver.get('o_to_z_intact')}`\n"
            f"- Local backup: `{backup_path}`\n"
            f"- Report error: `{report_err or sheets_status}`"
        )
        retry_ctx = res.get("retry_context")
        if isinstance(retry_ctx, dict) and st.session_state.get("tab2_export_preview") is not None:
            if st.button("Retry Report Publishing Only", key="tab2_retry_reports_btn"):
                assert_admin_role(role, "Retry Execution Reports")
                val_rec = st.session_state["tab2_validation_reconcile"]
                df_export = st.session_state["tab2_export_preview"]["df_export"]
                report_id = get_dashboard_setting("REPORT_SPREADSHEET_ID", REPORT_SPREADSHEET_ID)
                try:
                    gc = get_authenticated_gspread_client()
                    retry_res = retry_execution_reports(
                        role=role,
                        previous_sync_result=res,
                        gc=gc,
                        registry=st.session_state["tab2_registry"],
                        df_collected=st.session_state["tab2_df_collected"],
                        collection_errors=st.session_state.get("tab2_collection_errors", []),
                        validation_report=val_rec["validation"],
                        reconciliation_result=val_rec["reconciliation"],
                        df_export=df_export,
                        spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                        worksheet_gid=FINAL_MASTER_WORKSHEET_GID,
                        report_spreadsheet_id=report_id,
                        enable_sheets_reporting=bool(report_id),
                    )
                    st.session_state["tab2_sync_result"] = retry_res
                    st.rerun()
                except Exception as exc:
                    st.error(
                        f"Report-only retry rejected or failed: {exc}. "
                        "A new preview and full synchronization may be required if the verified retry context is no longer valid."
                    )
        else:
            st.info(
                "Verified report-retry context is unavailable (for example after a session restart). "
                "A new full synchronization may be required to republish audit reports."
            )


def render_formalize_tab(role: str | None) -> None:
    """Render Admin-only collection, reconciliation, and Master Google Sheet sync workspace."""
    require_admin(role, "Formalize Outputs & Master Sheet")
    init_formalize_wizard_state()

    render_section_header(
        "Formalize Outputs & Master Sheet",
        subtitle="Admin lifecycle workflow to collect team sheets, validate & reconcile, and safely update the Master Google Sheet.",
        badge_status="NEEDS REVIEW",
    )
    _render_step_navigation_bar()

    step = int(st.session_state.get("tab2_step", 1))
    if step == 1:
        _render_step_1_collect(role)
    elif step == 2:
        _render_step_2_validate_reconcile(role)
    elif step == 3:
        _render_step_3_review()
    else:
        _render_step_4_sync(role)
