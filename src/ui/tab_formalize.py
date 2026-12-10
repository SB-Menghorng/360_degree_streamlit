"""Tab 2: Formalize Outputs & Master Sheet (Admin-only Steps 1-3 workflow)."""

from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from src.config import (
    CHECKPOINT_MASTER_TAB,
    CHECKPOINT_SPREADSHEET_ID,
    CHECKPOINT_USERS_TAB,
    CHECKPOINTS_DIR,
    COLLECTED_CACHE_SPREADSHEET_ID,
    COLLECTED_CACHE_WORKSHEET_NAME,
    DEFAULT_EVALUATION_YEAR,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
    RAW_EXPORT_COLUMNS,
    REPORT_SPREADSHEET_ID,
    TARGET_SPREADSHEET_ID,
)
from src.formalize_dashboard import (
    STAGING_EDITABLE_COLUMNS,
    apply_conflict_resolution,
    apply_incomplete_evaluation_autofill,
    apply_relationship_typo_fixes,
    apply_staging_category_deletion,
    apply_staging_duplicate_resolution,
    apply_staging_manual_edits,
    apply_wrong_team_resolution,
    assert_admin_role,
    collect_teams_with_progress,
    commit_staging_changes_and_revalidate,
    compute_preview_source_hash,
    compute_reconcile_input_hash,
    evaluate_step4_readiness,
    execute_protected_master_sync,
    load_checkpoints_from_local,
    load_checkpoints_from_sheets,
    load_checkpoints_from_uploads,
    load_collected_teams_from_sheet,
    prepare_master_export_preview,
    preview_conflict_resolution,
    preview_incomplete_evaluation_autofill,
    preview_relationship_typo_fixes,
    preview_staging_category_deletion,
    preview_staging_duplicate_resolution,
    preview_wrong_team_groups,
    retry_execution_reports,
    run_formalize_validation_and_reconciliation,
    save_collected_teams_to_sheet,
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

_VALIDATION_ISSUE_HELP = {
    "missing_employee_id": "**Missing Employee ID (BLOCKING):** `employee_user_id` is blank. Fill in the employee's ID or delete the row.",
    "missing_evaluator_id": "**Missing Evaluator ID (BLOCKING):** `evaluator_user_id` is blank. Fill in the evaluator's ID or delete the row.",
    "unknown_user_ids": "**Unknown / Invalid User ID (BLOCKING):** `employee_user_id` or `evaluator_user_id` is not in the authoritative Accounting users list (or shows `Invalid ID`). Fix the ID or delete the row.",
    "self_evaluations": "**Self Evaluation (BLOCKING):** `employee_user_id` equals `evaluator_user_id`. Assign the correct evaluator or delete the row.",
    "invalid_relationships": "**Invalid Relationship Type (BLOCKING):** `relationship_type` must be `Peer`, `Supervisor`, or `Subordinate`. Use the suggested typo fix above or edit manually.",
    "duplicate_records": "**Duplicate Record (WARNING):** Multiple rows share the same `(employee_user_id, evaluator_user_id, relationship_type)`. Use **Resolve Duplicate Records** above to keep 1 canonical row.",
    "wrong_team_records": (
        "**Wrong Team Assignment (WARNING):** The employee (`employee_user_id`) belongs to a different **Expected Team** "
        "in `standardized_users` than the **Submitted Team Sheet (`_source_team`)** (e.g., team transfer or cross-team submission). "
        "Compare `expected_team` vs. `_source_team` below — keep if valid, or delete if submitted by the wrong team."
    ),
    "incomplete_evaluations": "**Incomplete Evaluation (WARNING):** `relationship_type`, `status`, or `year` is blank. Fill in the missing fields if needed.",
}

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
    st.session_state.setdefault("tab2_auto_backfill_subordinates", True)
    st.session_state.setdefault("tab2_review_category", REVIEW_CATEGORIES[0])
    st.session_state.setdefault("tab2_review_search", "")
    st.session_state.setdefault("tab2_staging_audit_log", [])
    st.session_state.setdefault("tab2_staging_feedback", "")
    st.session_state.setdefault("tab2_staging_error", "")
    st.session_state.setdefault("tab2_durable_cache_auto_save", True)
    st.session_state.setdefault("tab2_target_master_sid", str(FINAL_MASTER_SPREADSHEET_ID))
    st.session_state.setdefault("tab2_target_master_gid", str(FINAL_MASTER_WORKSHEET_GID))


def invalidate_from_reconciliation() -> None:
    """Clear future preview, sync result, and batch state derived from reconciliation results."""
    st.session_state["tab2_export_preview"] = None
    st.session_state["tab2_preview_reconcile_hash"] = ""
    st.session_state["tab2_previous_batch"] = None
    st.session_state["tab2_sync_result"] = None
    st.session_state["tab2_sync_error"] = ""
    st.session_state["export_config_preview"] = None
    st.session_state["export_config_reconcile_hash"] = ""
    st.session_state["export_config_result"] = None
    st.session_state["export_config_error"] = ""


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


def _resolve_accounting_working_ids(force_reload: bool = False) -> set[str] | None:
    """Return authoritative Accounting working employee IDs from Accounting Google Sheet, cached in session."""
    if not force_reload:
        cached = st.session_state.get("tab2_accounting_working_ids")
        if isinstance(cached, set) and cached:
            return cached

        acc_res = st.session_state.get("acc_verification_result")
        if isinstance(acc_res, dict) and acc_res.get("accounting_ids"):
            ids = {str(u).strip().upper() for u in acc_res["accounting_ids"] if str(u).strip()}
            if ids:
                st.session_state["tab2_accounting_working_ids"] = ids
                return ids

        if st.session_state.get("tab2_accounting_auto_attempted"):
            return None

    st.session_state["tab2_accounting_auto_attempted"] = True
    try:
        from src.account_data import load_account_employees_from_sheet
        from src.config import ACCOUNT_SPREADSHEET_ID, ACCOUNT_WORKSHEET_NAME

        acc_sid = (
            str(get_dashboard_setting("ACCOUNT_SPREADSHEET_ID") or "").strip()
            or str(ACCOUNT_SPREADSHEET_ID or "").strip()
            or "1029jUlRASjW9ouIAsl_lxxGEOtGJaHtqq822uc_ALO0"
        )
        acc_ws = (
            str(get_dashboard_setting("ACCOUNT_WORKSHEET_NAME") or "").strip()
            or str(ACCOUNT_WORKSHEET_NAME or "").strip()
            or None
        )
        gc = get_authenticated_gspread_client()
        info = load_account_employees_from_sheet(gc, spreadsheet_id=acc_sid, target_worksheet=acc_ws)
        ids = {str(u).strip().upper() for u in (info.get("working_ids") or set()) if str(u).strip()}
        recs = info.get("records_by_id") or {}
        if isinstance(recs, dict) and recs:
            st.session_state["tab2_accounting_records"] = recs
            st.session_state["tab2_accounting_detected_columns"] = list(
                info.get("detected_columns") or []
            )
            st.session_state["tab2_accounting_source"] = str(info.get("source_file") or "")
        if ids:
            st.session_state["tab2_accounting_working_ids"] = ids
            return ids
    except Exception:
        pass
    return None


def _resolve_accounting_records(force_reload: bool = False) -> dict[str, dict[str, str]]:
    """Return authoritative Accounting records_by_id (cached in session or loaded from Accounting Google Sheet)."""
    if not force_reload:
        cached_recs = st.session_state.get("tab2_accounting_records")
        if isinstance(cached_recs, dict) and cached_recs:
            return cached_recs
    else:
        st.session_state.pop("tab2_accounting_records", None)
        st.session_state.pop("tab2_accounting_working_ids", None)
        st.session_state.pop("tab2_accounting_detected_columns", None)
        st.session_state["tab2_accounting_auto_attempted"] = False

    _resolve_accounting_working_ids(force_reload=force_reload)
    recs = st.session_state.get("tab2_accounting_records")
    return recs if isinstance(recs, dict) else {}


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
    if "tab2_widget_auto_backfill_subordinates" in st.session_state:
        st.session_state["tab2_auto_backfill_subordinates"] = bool(
            st.session_state["tab2_widget_auto_backfill_subordinates"]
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


def _explain_validation_issue_row(
    issue_key: str,
    row: dict,
    valid_user_ids: set[str] | None = None,
) -> str:
    """Build a concise, plain-English explanation for a single validation issue row."""
    emp_id = str(row.get("employee_user_id", "")).strip()
    emp_name = str(row.get("employee_name", "")).strip()
    eval_id = str(row.get("evaluator_user_id", "")).strip()
    eval_name = str(row.get("evaluator_name", "")).strip()
    rel = str(row.get("relationship_type", "")).strip()

    if issue_key == "missing_employee_id":
        return "Employee ID is blank. Fill in employee_user_id or delete this row."
    if issue_key == "missing_evaluator_id":
        return "Evaluator ID is blank. Fill in evaluator_user_id or delete this row."
    if issue_key == "unknown_user_ids":
        source_label = "Accounting users" if valid_user_ids else "Accounting / standardized users"
        if valid_user_ids:
            emp_ok = emp_id.upper() in valid_user_ids if emp_id else False
            eval_ok = eval_id.upper() in valid_user_ids if eval_id else False
            if not emp_ok and not eval_ok:
                return f"Both Employee '{emp_id}' and Evaluator '{eval_id}' are missing from {source_label} (likely resigned/non-working)."
            if not emp_ok:
                who = f"{emp_id} ({emp_name})" if emp_name else emp_id
                return f"Employee '{who}' is missing from {source_label} (likely resigned/non-working)."
            if not eval_ok:
                who = f"{eval_id} ({eval_name})" if eval_name else eval_id
                return f"Evaluator '{who}' is missing from {source_label} (likely resigned/non-working)."
        return f"Employee '{emp_id}' or Evaluator '{eval_id}' is not in {source_label} (likely resigned/non-working or invalid ID)."
    if issue_key == "self_evaluations":
        return f"Self-evaluation is not allowed: Employee and Evaluator are both '{emp_id}'."
    if issue_key == "invalid_relationships":
        return f"Unrecognized relationship_type '{rel or '(blank)'}'; expected Peer, Supervisor, or Subordinate."
    if issue_key == "duplicate_records":
        return f"Duplicate row for {emp_id} -> {eval_id} ({rel}). Keep 1 canonical row."
    if issue_key == "wrong_team_records":
        src_team = str(row.get("_source_team", "")).strip()
        exp_team = str(row.get("expected_team", "")).strip()
        return f"Submitted by team '{src_team}' but standardized_users assigns employee to '{exp_team}'."
    if issue_key == "incomplete_evaluations":
        return "Missing relationship_type, status, or year."
    return ""


def build_validation_issues_table(
    validation_report: dict,
    valid_user_ids: set[str] | None = None,
) -> pd.DataFrame:
    """Combine validation issue DataFrames with explicit issue_category, severity, and problem_explanation."""
    frames: list[pd.DataFrame] = []
    for key, label, severity in _VALIDATION_ISSUE_SPECS:
        df_issue = validation_report.get(key)
        if isinstance(df_issue, pd.DataFrame) and not df_issue.empty:
            part = df_issue.copy()
            explanations = [
                _explain_validation_issue_row(key, r, valid_user_ids=valid_user_ids)
                for r in part.to_dict("records")
            ]
            part.insert(0, "issue_category", label)
            part.insert(1, "severity", severity)
            part.insert(2, "problem_explanation", explanations)
            frames.append(part)

    if not frames:
        return pd.DataFrame(columns=["issue_category", "severity", "problem_explanation"])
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
    valid_user_ids: set[str] | None = None,
) -> tuple[pd.DataFrame, str]:
    """Return (dataframe, classification_note) for the requested Step 3 review category."""
    validation = validation_reconcile.get("validation", {})
    reconciliation = validation_reconcile.get("reconciliation", {})

    if category == "Validation Issues":
        return (
            build_validation_issues_table(validation, valid_user_ids=valid_user_ids),
            "Includes both BLOCKING validation errors and WARNING notices (see 'Severity' and 'Problem Explanation').",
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
        if col.button(label, key=f"tab2_nav_step_{step_num}", type=button_type, width="stretch"):
            st.session_state["tab2_step"] = step_num
            st.rerun()


def _render_step_1_collect(role: str | None) -> None:
    st.markdown("### Step 1 — Collect Updates")
    avail = check_local_checkpoints_availability(CHECKPOINTS_DIR)
    default_cp_sid = str(
        get_dashboard_setting("CHECKPOINT_SPREADSHEET_ID", CHECKPOINT_SPREADSHEET_ID)
        or get_dashboard_setting("TARGET_SPREADSHEET_ID", TARGET_SPREADSHEET_ID)
    ).strip()
    default_users_tab = str(
        get_dashboard_setting("CHECKPOINT_USERS_TAB", CHECKPOINT_USERS_TAB) or "user"
    ).strip()
    default_master_tab = str(
        get_dashboard_setting("CHECKPOINT_MASTER_TAB", CHECKPOINT_MASTER_TAB) or "master_evaluations"
    ).strip()

    st.session_state.setdefault("tab2_cp_sheet_id", default_cp_sid)
    st.session_state.setdefault("tab2_cp_users_tab", default_users_tab)
    st.session_state.setdefault("tab2_cp_master_tab", default_master_tab)

    # Auto-load local checkpoints when available; otherwise auto-load from configured Google Sheet
    if (
        st.session_state.get("tab2_df_users") is None
        and st.session_state.get("tab2_df_master_baseline") is None
        and not st.session_state.get("tab2_checkpoint_error")
    ):
        if avail["available"]:
            try:
                df_u, df_m = load_checkpoints_from_local(CHECKPOINTS_DIR)
                st.session_state["tab2_df_users"] = df_u
                st.session_state["tab2_df_master_baseline"] = df_m
                st.session_state["tab2_checkpoint_source"] = f"local ({CHECKPOINTS_DIR})"
            except Exception as exc:
                st.session_state["tab2_checkpoint_error"] = str(exc)
        elif st.session_state.get("tab2_cp_sheet_id"):
            try:
                sid = st.session_state["tab2_cp_sheet_id"]
                u_tab = st.session_state["tab2_cp_users_tab"]
                m_tab = st.session_state["tab2_cp_master_tab"]
                df_u, df_m = load_checkpoints_from_sheets(
                    spreadsheet_id=sid,
                    users_tab=u_tab,
                    master_tab=m_tab,
                )
                st.session_state["tab2_df_users"] = df_u
                st.session_state["tab2_df_master_baseline"] = df_m
                st.session_state["tab2_checkpoint_source"] = f"Google Sheet ({sid}: {u_tab}, {m_tab})"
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
        st.markdown("**1A. Baseline Checkpoints (`standardized_users` & `master_relationships`)**")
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
                "Using configurable Google Sheet baseline or upload both CSVs below."
            )

        with st.expander("Google Sheet Checkpoint Source (Configurable)", expanded=(not avail["available"])):
            gs1, gs2, gs3 = st.columns([2.0, 1.0, 1.0])
            cfg_sid = gs1.text_input(
                "Checkpoint Spreadsheet ID",
                key="tab2_cp_sheet_id",
            ).strip()
            cfg_users_tab = gs2.text_input(
                "Users Tab",
                key="tab2_cp_users_tab",
            ).strip()
            cfg_master_tab = gs3.text_input(
                "Master Evaluations Tab",
                key="tab2_cp_master_tab",
            ).strip()
            if st.button("Load / Reload from Google Sheet", key="tab2_load_sheet_cp_btn"):
                assert_admin_role(role, "load checkpoints from Google Sheet")
                try:
                    df_u, df_m = load_checkpoints_from_sheets(
                        spreadsheet_id=cfg_sid,
                        users_tab=cfg_users_tab,
                        master_tab=cfg_master_tab,
                    )
                    st.session_state["tab2_df_users"] = df_u
                    st.session_state["tab2_df_master_baseline"] = df_m
                    st.session_state["tab2_checkpoint_source"] = (
                        f"Google Sheet ({cfg_sid}: {cfg_users_tab}, {cfg_master_tab})"
                    )
                    st.session_state["tab2_checkpoint_error"] = ""
                    invalidate_from_checkpoints()
                    st.rerun()
                except Exception as exc:
                    _clear_checkpoint_state(str(exc))

        if not avail["available"]:
            with st.expander("Upload Checkpoint CSVs (Fallback)", expanded=False):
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

        default_cache_sid = str(
            get_dashboard_setting("COLLECTED_CACHE_SPREADSHEET_ID", COLLECTED_CACHE_SPREADSHEET_ID)
            or get_dashboard_setting("TARGET_SPREADSHEET_ID", TARGET_SPREADSHEET_ID)
        ).strip()
        default_cache_ws = str(
            get_dashboard_setting("COLLECTED_CACHE_WORKSHEET_NAME", COLLECTED_CACHE_WORKSHEET_NAME)
            or "collected_team_updates"
        ).strip()

        st.session_state.setdefault("tab2_coll_cache_sheet_id", default_cache_sid)
        st.session_state.setdefault("tab2_coll_cache_ws_name", default_cache_ws)
        st.session_state.setdefault("tab2_coll_recollect_mode", False)
        st.session_state.setdefault("tab2_coll_auto_save", True)

        # Auto-load existing cached worksheet unless user enabled re-collecting
        if (
            checkpoints_ready
            and bool(registry)
            and st.session_state.get("tab2_df_collected") is None
            and not st.session_state.get("tab2_coll_recollect_mode")
            and not st.session_state.get("tab2_coll_cache_checked")
            and st.session_state.get("tab2_coll_cache_sheet_id")
        ):
            st.session_state["tab2_coll_cache_checked"] = True
            try:
                cached_df = load_collected_teams_from_sheet(
                    spreadsheet_id=st.session_state["tab2_coll_cache_sheet_id"],
                    worksheet_name=st.session_state["tab2_coll_cache_ws_name"],
                )
                if cached_df is not None and not cached_df.empty:
                    st.session_state["tab2_df_collected"] = cached_df
                    st.session_state["tab2_collection_errors"] = []
                    st.session_state["tab2_last_collected_at"] = (
                        f"Google Sheet ({st.session_state['tab2_coll_cache_ws_name']})"
                    )
                    st.session_state["tab2_registry"] = registry
                    invalidate_from_collection()
            except Exception as exc:
                st.warning(f"Could not auto-load cached worksheet '{st.session_state['tab2_coll_cache_ws_name']}': {exc}")

        with st.expander("Google Sheet Collection Cache (Configurable)", expanded=False):
            c_sid, c_ws = st.columns([2.0, 1.2])
            cfg_cache_sid = c_sid.text_input(
                "Target Spreadsheet ID",
                key="tab2_coll_cache_sheet_id",
            ).strip()
            cfg_cache_ws = c_ws.text_input(
                "Worksheet Name",
                key="tab2_coll_cache_ws_name",
            ).strip()
            recollect_enabled = st.checkbox(
                "Re-collect from all team sheets (ignore cached worksheet)",
                key="tab2_coll_recollect_mode",
            )
            auto_save_cache = st.checkbox(
                "Save collected rows to Google Sheet after collecting",
                key="tab2_coll_auto_save",
            )
            if st.button(
                "Load Existing from Google Sheet",
                key="tab2_load_cached_coll_btn",
                disabled=not (checkpoints_ready and bool(registry) and bool(cfg_cache_sid) and bool(cfg_cache_ws)),
            ):
                assert_admin_role(role, "load cached collected updates")
                try:
                    cached_df = load_collected_teams_from_sheet(
                        spreadsheet_id=cfg_cache_sid,
                        worksheet_name=cfg_cache_ws,
                    )
                    if cached_df is None or cached_df.empty:
                        st.warning(f"No cached rows found in worksheet '{cfg_cache_ws}'. Click Collect Team Updates.")
                    else:
                        st.session_state["tab2_df_collected"] = cached_df
                        st.session_state["tab2_collection_errors"] = []
                        st.session_state["tab2_last_collected_at"] = f"Google Sheet ({cfg_cache_ws})"
                        st.session_state["tab2_registry"] = registry
                        invalidate_from_collection()
                        st.rerun()
                except Exception as exc:
                    st.error(f"Failed to load cached worksheet '{cfg_cache_ws}': {exc}")

        collect_label = (
            "Re-collect Team Updates"
            if (st.session_state.get("tab2_df_collected") is not None or recollect_enabled)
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
                    cache_note = ""
                    if auto_save_cache and not df_collected.empty and cfg_cache_sid and cfg_cache_ws:
                        try:
                            saved = save_collected_teams_to_sheet(
                                df_collected=df_collected,
                                spreadsheet_id=cfg_cache_sid,
                                worksheet_name=cfg_cache_ws,
                                gc=gc,
                            )
                            cache_note = f" Saved {saved['rows_written']} rows to '{cfg_cache_ws}'."
                        except Exception as cache_exc:
                            st.warning(f"Collected rows in memory, but saving to '{cfg_cache_ws}' failed: {cache_exc}")
                    status.update(
                        label=f"Collection finished: {len(df_collected)} rows, {len(errors)} error(s).{cache_note}",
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
            st.dataframe(pd.DataFrame(coll_errors), width="stretch", hide_index=True)

    col_next, _ = st.columns([0.3, 0.7])
    if col_next.button(
        "Next: Validate & Reconcile →",
        key="tab2_step1_next_btn",
        disabled=st.session_state.get("tab2_df_collected") is None,
    ):
        st.session_state["tab2_step"] = 2
        st.rerun()


def _resolve_session_master_baseline() -> pd.DataFrame | None:
    df_m = (
        st.session_state.get("tab2_df_master_baseline")
        if st.session_state.get("tab2_df_master_baseline") is not None
        else st.session_state.get("tab2_df_master")
    )
    if df_m is None:
        df_m = st.session_state.get("tab2_df_collected")
    return df_m


def _render_step_2_validate_reconcile(role: str | None) -> None:
    st.markdown("### Step 2 — Validate & Reconcile")
    df_coll = st.session_state.get("tab2_df_collected")
    df_u = st.session_state.get("tab2_df_users")
    df_m = _resolve_session_master_baseline()

    if df_coll is None or df_u is None or df_m is None:
        st.info("Complete Step 1 (load checkpoints and collect team updates) before validating.")
        if st.session_state.get("nav_active_section") != "Data Processing":
            if st.button("← Back to Step 1", key="tab2_step2_missing_back_btn"):
                from src.workflow_state import navigate_to_section

                st.session_state["tab2_step"] = 1
                navigate_to_section("Collect Updates")
                st.rerun()
        return

    with st.container(border=True):
        st.caption(
            f"Ready to analyze **{len(df_coll):,}** collected team row(s) against "
            f"**{len(df_m):,}** baseline relationship(s) and **{len(df_u):,}** standardized user(s). "
            "This step is **read-only** and will not modify any Google Sheet."
        )
        col_val, col_rec = st.columns(2)
        with col_val:
            st.markdown(
                "**1. What Validation Checks**\n"
                "- Missing `employee_user_id` or `evaluator_user_id`\n"
                "- Unknown IDs not present in Accounting users\n"
                "- Self-evaluations (`employee == evaluator`)\n"
                "- Invalid `relationship_type` or duplicate rows\n"
                "- Cross-team ownership mismatches"
            )
        with col_rec:
            st.markdown(
                "**2. What Reconciliation Does**\n"
                "- Compares team updates against baseline relationships\n"
                "- Separates **Clean/Valid** updates from **Rejected** rows\n"
                "- Flags **Conflicts** when multiple teams edit the same pair\n"
                "- Tracks **Unreturned** baseline pairs missing from team sheets\n"
                "- Builds the final candidate dataset for Step 3 review"
            )

    with st.expander("Reconciliation Options (Defaults Preserved)", expanded=False):
        st.checkbox(
            "Include unreturned baseline records",
            value=bool(st.session_state.get("tab2_include_unreturned", False)),
            key="tab2_widget_include_unreturned",
            on_change=_sync_reconcile_options_from_widgets,
            help=(
                "Keep baseline relationships that were not returned by any team sheet "
                "in the reconciled output (off by default)."
            ),
        )
        st.checkbox(
            "Preserve conflicted baseline records",
            value=bool(st.session_state.get("tab2_include_conflicted_baseline", False)),
            key="tab2_widget_include_conflicted_baseline",
            on_change=_sync_reconcile_options_from_widgets,
            help=(
                "When multiple teams submit conflicting updates for the same pair, "
                "keep the original baseline record instead of excluding it (off by default)."
            ),
        )
        st.checkbox(
            "Auto-backfill missing Subordinate rows from org hierarchy (matches Overview)",
            value=bool(st.session_state.get("tab2_auto_backfill_subordinates", True)),
            key="tab2_widget_auto_backfill_subordinates",
            on_change=_sync_reconcile_options_from_widgets,
            help=(
                "Derives missing Subordinate rows from Supervisor relationships and user_supervisor_id "
                "so Data Processing matches Overview's Relationship Unique Rows."
            ),
        )

    if st.button("Run Validation & Reconciliation", key="tab2_run_reconcile_btn", type="primary"):
        assert_admin_role(role, "run validation and reconciliation")
        try:
            inc_unret = bool(st.session_state.get("tab2_include_unreturned", False))
            inc_conf = bool(st.session_state.get("tab2_include_conflicted_baseline", False))
            auto_sub = bool(st.session_state.get("tab2_auto_backfill_subordinates", True))
            acc_working_ids = _resolve_accounting_working_ids()
            ov_direct_reports = st.session_state.get("tab2_overview_direct_reports")
            result = run_formalize_validation_and_reconciliation(
                df_collected=df_coll,
                df_master_baseline=df_m,
                df_standardized_users=df_u,
                include_unreturned=inc_unret,
                include_conflicted_baseline=inc_conf,
                auto_backfill_subordinates=auto_sub,
                accounting_working_ids=acc_working_ids,
                extra_direct_reports=ov_direct_reports if isinstance(ov_direct_reports, dict) else None,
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

    if st.session_state.get("nav_active_section") != "Data Processing":
        with st.container(horizontal=True):
            if st.button("← Back to Collect", key="tab2_step2_back_btn"):
                from src.workflow_state import navigate_to_section

                st.session_state["tab2_step"] = 1
                navigate_to_section("Collect Updates")
                st.rerun()
            if st.button(
                "Next: Review Changes →",
                key="tab2_step2_next_btn",
                disabled=val_rec is None,
            ):
                st.session_state["tab2_step"] = 3
                st.session_state["_pending_processing_subview"] = "Review & Fix Issues"
                st.rerun()


def _commit_staging_update(
    role: str | None,
    df_candidate: pd.DataFrame,
    action_label: str,
    action_details: str,
    df_candidate_users: pd.DataFrame | None = None,
) -> None:
    """Commit staging dataset change atomically, re-validate, and update session state."""
    assert_admin_role(role, action_label)
    df_orig = st.session_state.get("tab2_df_collected")
    df_u = df_candidate_users if df_candidate_users is not None else st.session_state.get("tab2_df_users")
    df_m = _resolve_session_master_baseline()
    save_cache = bool(
        st.session_state.get(
            "tab2_step3_save_cache",
            st.session_state.get("tab2_durable_cache_auto_save", True),
        )
    )
    cache_sid = str(
        st.session_state.get("tab2_coll_cache_sheet_id")
        or get_dashboard_setting("COLLECTED_CACHE_SPREADSHEET_ID", COLLECTED_CACHE_SPREADSHEET_ID)
        or get_dashboard_setting("TARGET_SPREADSHEET_ID", TARGET_SPREADSHEET_ID)
    ).strip()
    cache_ws = str(
        st.session_state.get("tab2_coll_cache_ws_name")
        or get_dashboard_setting("COLLECTED_CACHE_WORKSHEET_NAME", COLLECTED_CACHE_WORKSHEET_NAME)
        or "collected_team_updates"
    ).strip()

    try:
        res = commit_staging_changes_and_revalidate(
            role=role,
            df_original_collected=df_orig,
            df_candidate_collected=df_candidate,
            df_users=df_u,
            df_master_baseline=df_m,
            action_label=action_label,
            action_details=action_details,
            include_unreturned=bool(st.session_state.get("tab2_include_unreturned", False)),
            include_conflicted_baseline=bool(st.session_state.get("tab2_include_conflicted_baseline", False)),
            save_to_cache=save_cache,
            cache_spreadsheet_id=cache_sid,
            cache_worksheet_name=cache_ws or "collected_team_updates",
        )
    except Exception as error:
        st.session_state["tab2_staging_error"] = f"{action_label} failed: {error}"
        st.session_state["tab2_staging_feedback"] = ""
        st.error(st.session_state["tab2_staging_error"])
        return

    st.session_state["tab2_df_collected"] = res["df_collected"]
    if res.get("df_users") is not None:
        st.session_state["tab2_df_users"] = res["df_users"]
    st.session_state["tab2_validation_reconcile"] = res["validation_reconcile"]
    st.session_state["tab2_reconcile_input_hash"] = res["reconcile_input_hash"]
    st.session_state["tab2_ack_conflicts"] = False
    st.session_state["tab2_ack_rejected"] = False
    invalidate_from_reconciliation()

    audit_log = list(st.session_state.get("tab2_staging_audit_log", []))
    audit_log.append(res["audit_entry"])
    st.session_state["tab2_staging_audit_log"] = audit_log
    st.session_state["_reset_step3_confirms"] = True
    st.session_state["tab2_staging_error"] = ""
    entry = res["audit_entry"]
    cache_msg = f" Saved to `{cache_ws}`." if entry["cache_saved"] else ""
    st.session_state["tab2_staging_feedback"] = (
        f"{action_label}: {entry['before_rows']} → {entry['after_rows']} row(s). "
        f"Blocking errors remaining: {entry['blocking_errors_after']}.{cache_msg}"
    )
    st.rerun()


def _render_step_3_resolution_tools(role: str | None, val_rec: dict) -> None:
    """Render Admin-only hybrid staging resolution controls (quick actions + inline editor)."""
    if role != "admin":
        return
    if st.session_state.pop("_reset_step3_confirms", False):
        st.session_state["tab2_dedup_confirm"] = False
        st.session_state["tab2_cat_del_confirm"] = False
        st.session_state["tab2_rel_fix_confirm"] = False
        st.session_state["tab2_wrong_team_confirm"] = False
        st.session_state["tab2_incomp_confirm"] = False
        st.session_state["tab2_conflict_res_confirm"] = False
        st.session_state["tab2_unknown_del_confirm"] = False
        st.session_state["tab2_missing_teams_confirm"] = False
    df_collected = st.session_state.get("tab2_df_collected")
    if df_collected is None or df_collected.empty:
        return

    validation = val_rec.get("validation", {})
    reconciliation = val_rec.get("reconciliation", {})
    df_missing_from_teams = reconciliation.get("df_missing_from_teams")
    has_missing_from_teams = (
        isinstance(df_missing_from_teams, pd.DataFrame) and not df_missing_from_teams.empty
    )
    dup_plan = preview_staging_duplicate_resolution(df_collected, validation)

    active_specs = [
        (key, label, sev)
        for key, label, sev in _VALIDATION_ISSUE_SPECS
        if isinstance(validation.get(key), pd.DataFrame) and not validation[key].empty
    ]
    if not active_specs and not has_missing_from_teams:
        return

    with st.expander("Quick Actions — Staging Cleanup (Does Not Modify Source Team Sheets)", expanded=True):
        c_save, c_btn = st.columns([0.7, 0.3])
        save_to_cache_checked = c_save.checkbox(
            "Save changes to Google Sheet cache (`collected_team_updates`) on apply",
            value=bool(st.session_state.get("tab2_durable_cache_auto_save", True)),
            key="tab2_step3_save_cache",
            on_change=lambda: st.session_state.__setitem__(
                "tab2_durable_cache_auto_save",
                bool(st.session_state.get("tab2_step3_save_cache", True)),
            ),
        )
        cache_sid_now = str(
            st.session_state.get("tab2_coll_cache_sheet_id")
            or get_dashboard_setting("COLLECTED_CACHE_SPREADSHEET_ID", COLLECTED_CACHE_SPREADSHEET_ID)
            or get_dashboard_setting("TARGET_SPREADSHEET_ID", TARGET_SPREADSHEET_ID)
        ).strip()
        cache_ws_now = str(
            st.session_state.get("tab2_coll_cache_ws_name")
            or get_dashboard_setting("COLLECTED_CACHE_WORKSHEET_NAME", COLLECTED_CACHE_WORKSHEET_NAME)
            or "collected_team_updates"
        ).strip()
        if c_btn.button(
            "Save Staging to Sheet Now",
            disabled=not (bool(cache_sid_now) and bool(cache_ws_now) and save_to_cache_checked),
            key="tab2_step3_save_now_btn",
        ):
            _commit_staging_update(
                role=role,
                df_candidate=df_collected,
                action_label="Save Staging to Cache",
                action_details=f"Persisted {len(df_collected)} row(s) to '{cache_ws_now}'.",
            )
        if active_specs:
            q1, q2 = st.columns(2)
            with q1:
                st.markdown("**1. Resolve Duplicate Records**")
                if dup_plan["drop_count"] == 0:
                    st.caption("No duplicate records found.")
                else:
                    st.caption(
                        f"Found **{dup_plan['group_count']}** duplicate group(s): "
                        f"will keep **{dup_plan['keep_count']}** canonical row(s) and remove **{dup_plan['drop_count']}** duplicate(s)."
                    )
                    with st.expander("Preview Keep vs. Delete", expanded=False):
                        st.dataframe(dup_plan["preview_df"], width="stretch", hide_index=True)
                    dedup_ok = st.checkbox(
                        f"Confirm removing {dup_plan['drop_count']} duplicate row(s) from staging",
                        key="tab2_dedup_confirm",
                    )
                    if st.button(
                        "Deduplicate & Re-Validate",
                        type="primary",
                        disabled=not dedup_ok,
                        key="tab2_dedup_apply_btn",
                    ):
                        df_cand = apply_staging_duplicate_resolution(df_collected, dup_plan["drop_indices"])
                        _commit_staging_update(
                            role=role,
                            df_candidate=df_cand,
                            action_label="Deduplicate Staging Records",
                            action_details=f"Kept {dup_plan['keep_count']}, removed {dup_plan['drop_count']} duplicate(s).",
                        )

            with q2:
                st.markdown("**2. Bulk Delete by Issue Category**")
                cat_labels = [f"{label} ({sev}) — {len(validation[key])} row(s)" for key, label, sev in active_specs]
                sel_cat_label = st.selectbox(
                    "Issue Category to Delete",
                    options=cat_labels,
                    index=0,
                    key="tab2_cat_del_select",
                )
                sel_key, sel_name, _ = active_specs[cat_labels.index(sel_cat_label)]
                del_plan = preview_staging_category_deletion(df_collected, validation, sel_key)
                cat_ok = st.checkbox(
                    f"Confirm deleting {del_plan['delete_count']} '{sel_name}' row(s) from staging",
                    key="tab2_cat_del_confirm",
                )
                if st.button(
                    "Delete Matching Rows & Re-Validate",
                    disabled=not cat_ok or del_plan["delete_count"] == 0,
                    key="tab2_cat_del_apply_btn",
                ):
                    df_cand = apply_staging_category_deletion(df_collected, del_plan["target_indices"])
                    _commit_staging_update(
                        role=role,
                        df_candidate=df_cand,
                        action_label=f"Bulk Delete ({sel_name})",
                        action_details=f"Deleted {del_plan['delete_count']} row(s) in '{sel_key}'.",
                    )

        unk_plan = preview_staging_category_deletion(df_collected, validation, "unknown_user_ids")
        if unk_plan["delete_count"] > 0:
            st.divider()
            st.markdown("**2b. Remove Rows Referencing Non-Working / Unknown Users**")
            st.caption(
                f"Detected **{unk_plan['delete_count']}** row(s) where `employee_user_id` or `evaluator_user_id` "
                "is not present in the working `standardized_users` baseline."
            )
            unk_ok = st.checkbox(
                f"Confirm removing all {unk_plan['delete_count']} row(s) referencing non-working/unknown user IDs",
                key="tab2_unknown_del_confirm",
            )
            if st.button(
                "Remove Non-Working / Unknown User Rows & Re-Validate",
                type="primary",
                disabled=not unk_ok,
                key="tab2_unknown_del_apply_btn",
            ):
                df_cand = apply_staging_category_deletion(df_collected, unk_plan["target_indices"])
                _commit_staging_update(
                    role=role,
                    df_candidate=df_cand,
                    action_label="Remove Non-Working / Unknown User Rows",
                    action_details=f"Removed {unk_plan['delete_count']} row(s) referencing non-working/unknown user IDs.",
                )

        rel_fix_plan = preview_relationship_typo_fixes(df_collected, validation)
        if rel_fix_plan["fixable_count"] > 0:
            st.divider()
            st.markdown("**3. Fix Relationship Type Typos (Suggested)**")
            st.caption(
                f"Detected **{rel_fix_plan['fixable_count']}** row(s) with recognizable spelling/case typos "
                "(e.g., `peer` → `Peer`, `Suppervisor` → `Supervisor`, `Sabodinate` → `Subordinate`)."
            )
            with st.expander("Preview Suggested Typo Fixes", expanded=False):
                st.dataframe(rel_fix_plan["preview_df"], width="stretch", hide_index=True)
            rel_fix_ok = st.checkbox(
                f"Confirm applying {rel_fix_plan['fixable_count']} suggested relationship_type fix(es) in staging",
                key="tab2_rel_fix_confirm",
            )
            if st.button(
                "Apply Suggested Relationship Fixes & Re-Validate",
                type="primary",
                disabled=not rel_fix_ok,
                key="tab2_rel_fix_apply_btn",
            ):
                df_cand = apply_relationship_typo_fixes(df_collected, rel_fix_plan["updates"])
                _commit_staging_update(
                    role=role,
                    df_candidate=df_cand,
                    action_label="Fix Relationship Type Typos",
                    action_details=f"Normalized {rel_fix_plan['fixable_count']} relationship_type typo(s).",
                )

        df_u_curr = st.session_state.get("tab2_df_users")
        wt_groups = preview_wrong_team_groups(df_collected, df_u_curr, validation)
        if wt_groups:
            st.divider()
            st.markdown("**4. Resolve Wrong Team Assignment (Select Team)**")
            wt_labels = [
                f"All Wrong-Team Employees ({sum(g['row_count'] for g in wt_groups)} row(s))"
            ] + [
                f"{g['employee_user_id']}: {g['expected_team']} vs. {g['source_team']} ({g['row_count']} row(s))"
                for g in wt_groups
            ]
            sel_wt = st.selectbox(
                "Target Employee / Team Pair",
                options=wt_labels,
                index=0,
                key="tab2_wrong_team_group_select",
            )
            wt_idx = wt_labels.index(sel_wt)
            if wt_idx == 0:
                wt_target_indices = [i for g in wt_groups for i in g["indices"]]
                exp_label = "each employee's Expected Team"
                src_label = "each row's Submitted Team"
            else:
                grp = wt_groups[wt_idx - 1]
                wt_target_indices = grp["indices"]
                exp_label = grp["expected_team"]
                src_label = grp["source_team"]

            strategy_labels = {
                "use_expected_team": f"Assign to Expected Team ({exp_label}) & remove other team's rows",
                "use_source_team": f"Assign to Submitted Team ({src_label}) & remove other team's rows",
                "delete_rows": f"Delete Wrong-Team Rows Only ({len(wt_target_indices)} row(s))",
            }
            chosen_strategy = st.radio(
                "Resolution Choice",
                options=list(strategy_labels.keys()),
                format_func=lambda k: strategy_labels[k],
                key="tab2_wrong_team_strategy",
            )
            wt_ok = st.checkbox(
                f"Confirm applying '{chosen_strategy}' to {len(wt_target_indices)} row(s)",
                key="tab2_wrong_team_confirm",
            )
            if st.button(
                "Apply Team Resolution & Re-Validate",
                type="primary",
                disabled=not wt_ok,
                key="tab2_wrong_team_apply_btn",
            ):
                df_cand_coll, df_cand_users = apply_wrong_team_resolution(
                    df_collected=df_collected,
                    df_users=df_u_curr,
                    target_indices=wt_target_indices,
                    strategy=chosen_strategy,
                )
                _commit_staging_update(
                    role=role,
                    df_candidate=df_cand_coll,
                    df_candidate_users=df_cand_users,
                    action_label=f"Resolve Wrong Team ({chosen_strategy})",
                    action_details=f"Applied '{chosen_strategy}' on {len(wt_target_indices)} row(s).",
                )

        inc_df = validation.get("incomplete_evaluations")
        if isinstance(inc_df, pd.DataFrame) and not inc_df.empty:
            st.divider()
            st.markdown("**5. Auto-Fill Incomplete Evaluations (Suggested)**")
            ic1, ic2 = st.columns(2)
            inc_year = ic1.text_input(
                "Default Year",
                value=str(DEFAULT_EVALUATION_YEAR),
                key="tab2_incomp_year_input",
            ).strip()
            inc_status = ic2.text_input(
                "Default Status",
                value="ACTIVE",
                key="tab2_incomp_status_input",
            ).strip()
            inc_plan = preview_incomplete_evaluation_autofill(
                df_collected=df_collected,
                df_users=df_u_curr,
                validation_report=validation,
                default_year=inc_year,
                default_status=inc_status,
            )
            if inc_plan["fixable_count"] == 0:
                st.caption("No auto-fillable fields found for remaining incomplete evaluations.")
            else:
                st.caption(
                    f"Will auto-fill **{inc_plan['fixable_count']}** incomplete row(s): "
                    "`relationship_type` (`Supervisor` / `Subordinate` from user hierarchy, otherwise `Peer`), "
                    f"`year` (`{inc_year}`), `status` (`{inc_status}`), and `strength` (`1`) — only where currently blank."
                )
                with st.expander("Preview Suggested Auto-Fill", expanded=False):
                    st.dataframe(inc_plan["preview_df"], width="stretch", hide_index=True)
                inc_ok = st.checkbox(
                    f"Confirm auto-filling {inc_plan['fixable_count']} incomplete evaluation row(s) in staging",
                    key="tab2_incomp_confirm",
                )
                if st.button(
                    "Apply Auto-Fill & Re-Validate",
                    type="primary",
                    disabled=not inc_ok,
                    key="tab2_incomp_apply_btn",
                ):
                    df_cand = apply_incomplete_evaluation_autofill(df_collected, inc_plan["updates"])
                    _commit_staging_update(
                        role=role,
                        df_candidate=df_cand,
                        action_label="Auto-Fill Incomplete Evaluations",
                        action_details=f"Auto-filled {inc_plan['fixable_count']} row(s) (year='{inc_year}', status='{inc_status}').",
                    )

        if has_missing_from_teams:
            if active_specs:
                st.divider()
            st.markdown("**Handle Missing from Teams (Unreturned Baseline Rows)**")
            st.caption(
                f"**{len(df_missing_from_teams)}** baseline relationship row(s) are not in the current staged team collection. "
                "Choose whether to **Accept Removal** (if intentionally deleted from teams) or **Restore into Staging** (to keep in Export)."
            )
            mt_ok = st.checkbox(
                f"Confirm action on {len(df_missing_from_teams)} Missing from Teams row(s)",
                key="tab2_missing_teams_confirm",
            )
            mt_col1, mt_col2 = st.columns(2)
            if mt_col1.button(
                "Accept Removal from Session Baseline",
                type="primary",
                disabled=not mt_ok,
                key="tab2_missing_drop_baseline_btn",
                width="stretch",
            ):
                assert_admin_role(role, "accept removal of missing baseline rows")
                df_m_curr = _resolve_session_master_baseline()
                df_u_curr2 = st.session_state.get("tab2_df_users")
                if df_m_curr is not None and not df_m_curr.empty:
                    drop_keys = {
                        (
                            str(r.get("employee_user_id", "")).strip().upper(),
                            str(r.get("evaluator_user_id", "")).strip().upper(),
                            str(r.get("relationship_type", "")).strip().lower(),
                        )
                        for _, r in df_missing_from_teams.iterrows()
                    }
                    keep_mask = [
                        (
                            str(r.get("employee_user_id", "")).strip().upper(),
                            str(r.get("evaluator_user_id", "")).strip().upper(),
                            str(r.get("relationship_type", "")).strip().lower(),
                        ) not in drop_keys
                        for _, r in df_m_curr.iterrows()
                    ]
                    df_m_new = df_m_curr.loc[keep_mask].reset_index(drop=True)
                    st.session_state["tab2_df_master_baseline"] = df_m_new
                    st.session_state["tab2_df_master"] = df_m_new
                    inc_u = bool(st.session_state.get("tab2_include_unreturned", False))
                    inc_c = bool(st.session_state.get("tab2_include_conflicted_baseline", False))
                    auto_sub = bool(st.session_state.get("tab2_auto_backfill_subordinates", True))
                    acc_working_ids = _resolve_accounting_working_ids()
                    ov_direct_reports = st.session_state.get("tab2_overview_direct_reports")
                    st.session_state["tab2_validation_reconcile"] = run_formalize_validation_and_reconciliation(
                        df_collected=df_collected,
                        df_master_baseline=df_m_new,
                        df_standardized_users=df_u_curr2,
                        include_unreturned=inc_u,
                        include_conflicted_baseline=inc_c,
                        auto_backfill_subordinates=auto_sub,
                        accounting_working_ids=acc_working_ids,
                        extra_direct_reports=ov_direct_reports if isinstance(ov_direct_reports, dict) else None,
                    )
                    st.session_state["tab2_reconcile_input_hash"] = compute_reconcile_input_hash(
                        df_u_curr2, df_m_new, df_collected, inc_u, inc_c
                    )
                    invalidate_from_reconciliation()
                    st.session_state["_reset_step3_confirms"] = True
                    st.session_state["tab2_staging_feedback"] = (
                        f"Accepted removal of {len(df_missing_from_teams)} unreturned baseline row(s) from session baseline."
                    )
                    st.rerun()
            if mt_col2.button(
                "Restore Missing Rows into Staging",
                disabled=not mt_ok,
                key="tab2_missing_restore_btn",
                width="stretch",
            ):
                df_add = df_missing_from_teams.copy()
                if "_source_team" not in df_add.columns:
                    df_add["_source_team"] = df_add.get("employee_team", "Baseline_Restored")
                if "_source_spreadsheet_id" not in df_add.columns:
                    df_add["_source_spreadsheet_id"] = ""
                if "_source_row_number" not in df_add.columns:
                    df_add["_source_row_number"] = ""
                for col in df_collected.columns:
                    if col not in df_add.columns:
                        df_add[col] = ""
                df_cand = pd.concat([df_collected, df_add[df_collected.columns]], ignore_index=True)
                _commit_staging_update(
                    role=role,
                    df_candidate=df_cand,
                    action_label="Restore Missing from Teams",
                    action_details=f"Restored {len(df_add)} baseline row(s) into staging.",
                )

    if not active_specs:
        return

    with st.expander("Inline Issue Editor (Manual Fix / Delete Individual Rows)", expanded=False):
        edit_labels = ["All Active Issues"] + [f"{label} ({sev})" for _, label, sev in active_specs]
        sel_edit_label = st.selectbox(
            "Filter Editor by Issue Category",
            options=edit_labels,
            index=0,
            key="tab2_editor_cat_filter",
        )
        if sel_edit_label == "All Active Issues":
            chosen_key = ""
            target_indices = []
            seen_idx = set()
            for key, _, _ in active_specs:
                for idx in validation[key].index:
                    if idx in df_collected.index and idx not in seen_idx:
                        seen_idx.add(idx)
                        target_indices.append(idx)
        else:
            sel_idx = edit_labels.index(sel_edit_label) - 1
            chosen_key = active_specs[sel_idx][0]
            target_indices = [idx for idx in validation[chosen_key].index if idx in df_collected.index]

        if chosen_key and chosen_key in _VALIDATION_ISSUE_HELP:
            st.info(_VALIDATION_ISSUE_HELP[chosen_key])

        if not target_indices:
            st.info("No matching rows to edit.")
            return

        max_editor_rows = 200
        if len(target_indices) > max_editor_rows:
            st.caption(
                f"Showing first {max_editor_rows} of {len(target_indices)} matching row(s) in the inline editor. "
                "Use Quick Actions above for bulk cleanup."
            )
            target_indices = target_indices[:max_editor_rows]

        edit_base = df_collected.loc[target_indices].copy()
        display_cols = [c for c in STAGING_EDITABLE_COLUMNS if c in edit_base.columns] + [
            c for c in ("_source_team", "_source_spreadsheet_id", "_source_row_number") if c in edit_base.columns
        ]
        editor_df = edit_base[display_cols].copy()
        if chosen_key in ("wrong_team_records", ""):
            df_u = st.session_state.get("tab2_df_users")
            if isinstance(df_u, pd.DataFrame) and not df_u.empty and "user_id" in df_u.columns and "team" in df_u.columns:
                team_map = (
                    df_u.assign(
                        _uid=df_u["user_id"].astype(str).str.strip(),
                        _team=df_u["team"].astype(str).str.strip(),
                    )
                    .drop_duplicates(subset=["_uid"])
                    .set_index("_uid")["_team"]
                    .to_dict()
                )
                insert_pos = editor_df.columns.get_loc("_source_team") if "_source_team" in editor_df.columns else len(editor_df.columns)
                editor_df.insert(
                    insert_pos,
                    "expected_team",
                    editor_df["employee_user_id"].astype(str).str.strip().map(lambda uid: team_map.get(uid, "")),
                )

        editor_df.insert(0, "Delete", False)
        editor_df.insert(0, "_staging_idx", [int(i) if isinstance(i, (int,)) else str(i) for i in edit_base.index])

        disabled_cols = ["_staging_idx", "expected_team", "_source_team", "_source_spreadsheet_id", "_source_row_number"]
        edited = st.data_editor(
            editor_df,
            width="stretch",
            hide_index=True,
            disabled=[c for c in disabled_cols if c in editor_df.columns],
            column_config={
                "_staging_idx": st.column_config.NumberColumn("Row #", disabled=True),
                "Delete": st.column_config.CheckboxColumn("Delete", default=False),
                "employee_user_id": st.column_config.TextColumn("employee_user_id"),
                "evaluator_user_id": st.column_config.TextColumn("evaluator_user_id"),
            },
            key="tab2_inline_issue_editor",
        )
        if st.button("Apply Edits & Re-Validate", type="primary", key="tab2_inline_apply_btn"):
            df_cand, stats = apply_staging_manual_edits(df_collected, edited)
            if stats["modified_count"] == 0 and stats["deleted_count"] == 0:
                st.info("No cell edits or deletions were detected.")
            else:
                _commit_staging_update(
                    role=role,
                    df_candidate=df_cand,
                    action_label="Manual Inline Edit",
                    action_details=f"Modified {stats['modified_count']} row(s), deleted {stats['deleted_count']} row(s).",
                )


def _render_step_3_review(role: str | None = None) -> None:
    st.markdown("### Step 3 — Review Changes")
    val_rec = st.session_state.get("tab2_validation_reconcile")
    if val_rec is None:
        st.info("Run Step 2 (Validate & Reconcile) before reviewing changes.")
        if st.button("← Back to Step 2", key="tab2_step3_missing_back_btn"):
            st.session_state["tab2_step"] = 2
            st.rerun()
        return

    if st.session_state.get("tab2_staging_feedback"):
        st.success(st.session_state["tab2_staging_feedback"])
    if st.session_state.get("tab2_staging_error"):
        st.error(st.session_state["tab2_staging_error"])

    errors, warnings = split_validation_errors_and_warnings(val_rec)
    acc_ids_for_explain = st.session_state.get("tab2_accounting_working_ids")
    df_users_for_explain = st.session_state.get("tab2_df_users")
    valid_uids_for_explain: set[str] | None = None
    if isinstance(acc_ids_for_explain, set) and acc_ids_for_explain:
        valid_uids_for_explain = {str(u).strip().upper() for u in acc_ids_for_explain if str(u).strip()}
    elif isinstance(df_users_for_explain, pd.DataFrame) and "user_id" in df_users_for_explain.columns:
        valid_uids_for_explain = {
            str(u).strip().upper()
            for u in df_users_for_explain["user_id"].tolist()
            if str(u).strip()
        }

    df_val_issues, _ = get_review_category_dataframe(
        val_rec,
        "Validation Issues",
        valid_user_ids=valid_uids_for_explain,
    )
    df_conf_cat, _ = get_review_category_dataframe(val_rec, "Conflicts")
    df_rej_cat, _ = get_review_category_dataframe(val_rec, "Rejected Rows")
    df_add_upd_cat, _ = get_review_category_dataframe(val_rec, "Added / Updated")
    df_miss_cat, _ = get_review_category_dataframe(val_rec, "Missing from Teams")
    blocking_rows_cnt = (
        int((df_val_issues["severity"].astype(str).str.upper() == "BLOCKING").sum())
        if not df_val_issues.empty and "severity" in df_val_issues.columns
        else 0
    )
    render_kpi_strip([
        {
            "label": "Validation Issues",
            "value": len(df_val_issues),
            "delta": f"{blocking_rows_cnt} blocking" if blocking_rows_cnt else "0 blocking",
            "delta_color": "inverse" if blocking_rows_cnt else "normal",
        },
        {"label": "Conflicts", "value": len(df_conf_cat)},
        {"label": "Rejected Rows", "value": len(df_rej_cat)},
        {"label": "Added / Updated", "value": len(df_add_upd_cat)},
        {"label": "Missing from Teams", "value": len(df_miss_cat)},
    ])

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

    df_raw, classification_note = get_review_category_dataframe(
        val_rec,
        category,
        valid_user_ids=valid_uids_for_explain,
    )
    df_filtered = filter_review_dataframe(df_raw, search_query)

    if classification_note.startswith("BLOCKING"):
        st.error(classification_note)
    elif classification_note.startswith("WARNING"):
        st.warning(classification_note)
    else:
        st.info(classification_note)

    # Render active issue guide + Issue View Table AT THE TOP before resolution tools
    if category == "Validation Issues" and not df_raw.empty:
        present_keys = [
            key
            for key, _lbl, _sev in _VALIDATION_ISSUE_SPECS
            if isinstance(val_rec.get("validation", {}).get(key), pd.DataFrame)
            and not val_rec["validation"][key].empty
        ]
        if present_keys:
            with st.expander(f"What These Issues Mean ({len(present_keys)} type(s) found)", expanded=True):
                for key in present_keys:
                    help_text = _VALIDATION_ISSUE_HELP.get(key)
                    if help_text:
                        st.markdown(f"- {help_text}")

    st.caption(f"Showing **{len(df_filtered):,}** of **{len(df_raw):,}** record(s) in **{category}**.")
    df_display = df_filtered.copy()
    column_config = {}
    if not df_display.empty:
        if "severity" in df_display.columns:
            column_config["severity"] = st.column_config.TextColumn("Severity")
        if "issue_category" in df_display.columns:
            column_config["issue_category"] = st.column_config.TextColumn("Issue Type")
        if "problem_explanation" in df_display.columns:
            column_config["problem_explanation"] = st.column_config.TextColumn(
                "Problem Explanation",
                width="large",
            )
        if "_source_spreadsheet_id" in df_display.columns:
            df_display["Source Sheet"] = df_display["_source_spreadsheet_id"].map(
                lambda sid: f"https://docs.google.com/spreadsheets/d/{str(sid).strip()}"
                if str(sid).strip()
                else ""
            )
            column_config["Source Sheet"] = st.column_config.LinkColumn(
                "Source Sheet",
                display_text="Open Sheet",
            )
    if df_display.empty and category in ("Validation Issues", "Conflicts", "Rejected Rows"):
        st.success(f"Zero records in **{category}** — this check is clean.")
    st.dataframe(
        df_display,
        width="stretch",
        hide_index=True,
        column_config=column_config or None,
    )

    slug = category.lower().replace(" / ", "_").replace(" ", "_")
    render_csv_download(
        f"Download {category} CSV",
        df_filtered,
        file_name=f"formalize_{slug}.csv",
        key=f"tab2_download_{slug}",
    )

    if category in ("Validation Issues", "Missing from Teams"):
        _render_step_3_resolution_tools(role, val_rec)
    elif category == "Conflicts" and role == "admin" and not df_raw.empty:
        if st.session_state.pop("_reset_step3_confirms", False):
            st.session_state["tab2_conflict_res_confirm"] = False
        df_collected_curr = st.session_state.get("tab2_df_collected")
        df_users_curr = st.session_state.get("tab2_df_users")
        conf_plan = preview_conflict_resolution(
            df_collected=df_collected_curr,
            df_users=df_users_curr,
            reconciliation_result=val_rec.get("reconciliation", {}),
        )
        if conf_plan["drop_count"] > 0:
            with st.expander("Quick Action — Resolve Conflicts (Hierarchy Precedence)", expanded=True):
                st.caption(
                    f"Found **{conf_plan['group_count']}** conflicting pair(s): will keep **{conf_plan['keep_count']}** "
                    f"and remove **{conf_plan['drop_count']}** row(s) "
                    "(checks `standardized_users`: true `Subordinate` takes precedence; otherwise `Peer` takes precedence)."
                )
                with st.expander("Preview Conflict Resolution", expanded=False):
                    st.dataframe(conf_plan["preview_df"], width="stretch", hide_index=True)
                conf_ok = st.checkbox(
                    f"Confirm removing {conf_plan['drop_count']} losing conflict row(s) from staging",
                    key="tab2_conflict_res_confirm",
                )
                if st.button(
                    "Resolve Conflicts & Re-Validate",
                    type="primary",
                    disabled=not conf_ok,
                    key="tab2_conflict_res_apply_btn",
                ):
                    df_cand = apply_conflict_resolution(df_collected_curr, conf_plan["drop_indices"])
                    _commit_staging_update(
                        role=role,
                        df_candidate=df_cand,
                        action_label="Resolve Conflicts (Precedence)",
                        action_details=f"Kept {conf_plan['keep_count']}, removed {conf_plan['drop_count']} conflicting row(s).",
                    )

    audit_log = st.session_state.get("tab2_staging_audit_log", [])
    if audit_log:
        with st.expander(f"Staging Modification Audit Log ({len(audit_log)})", expanded=False):
            st.dataframe(pd.DataFrame(audit_log), width="stretch", hide_index=True)

    if st.session_state.get("nav_active_section") != "Data Processing":
        col_back, col_next, _ = st.columns([0.3, 0.35, 0.35])
        if col_back.button("← Back to Validate & Reconcile", key="tab2_step3_back_btn"):
            st.session_state["tab2_step"] = 2
            st.session_state["_pending_processing_subview"] = "Validate & Reconcile"
            st.rerun()
        if col_next.button("Next: Sync Master Sheet →", key="tab2_step3_next_btn"):
            st.session_state["tab2_step"] = 4
            if "nav_active_section" in st.session_state:
                st.session_state["nav_active_section"] = "Export"
            st.rerun()


def _current_step4_readiness(role: str | None) -> dict:
    return evaluate_step4_readiness(
        role=role,
        df_users=st.session_state.get("tab2_df_users"),
        df_master_baseline=_resolve_session_master_baseline(),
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
    target_sid = str(
        dest.get("spreadsheet_id")
        or st.session_state.get("tab2_target_master_sid")
        or FINAL_MASTER_SPREADSHEET_ID
    ).strip()
    target_gid_str = str(
        dest.get("worksheet_gid")
        if dest.get("worksheet_gid") is not None
        else (st.session_state.get("tab2_target_master_gid") or FINAL_MASTER_WORKSHEET_GID)
    ).strip()
    target_gid = int(target_gid_str) if target_gid_str.isdigit() else target_gid_str
    st.markdown(
        f"- **Target Spreadsheet:** `{dest['spreadsheet_title']}` (`{target_sid}`)\n"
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
                    spreadsheet_id=target_sid,
                    worksheet_gid=target_gid,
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
        active_target_sid = str(
            st.session_state.get("tab2_target_master_sid") or FINAL_MASTER_SPREADSHEET_ID
        ).strip()
        active_target_gid = str(
            st.session_state.get("tab2_target_master_gid") or FINAL_MASTER_WORKSHEET_GID
        ).strip()
        st.caption(
            f"Target Master Sheet: `{active_target_sid}` (Worksheet GID `{active_target_gid}`) • "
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
            st.dataframe(pd.DataFrame(coll_errors), width="stretch", hide_index=True)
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
        with st.expander("Target Google Sheet & Worksheet Configuration", expanded=True):
            raw_sid = st.session_state.get("tab2_target_master_sid")
            if raw_sid is None or not isinstance(raw_sid, str) or not raw_sid.strip():
                st.session_state["tab2_target_master_sid"] = str(FINAL_MASTER_SPREADSHEET_ID)
            raw_gid = st.session_state.get("tab2_target_master_gid")
            if raw_gid is None or not isinstance(raw_gid, str) or not str(raw_gid).strip():
                st.session_state["tab2_target_master_gid"] = str(
                    raw_gid if raw_gid not in (None, "") else FINAL_MASTER_WORKSHEET_GID
                )

            cfg_col1, cfg_col2, cfg_col3 = st.columns([3, 1.2, 1], vertical_alignment="bottom")
            cfg_master_sid = str(
                cfg_col1.text_input(
                    "Target Master Spreadsheet ID",
                    key="tab2_target_master_sid",
                    on_change=invalidate_from_reconciliation,
                    help="Google Spreadsheet ID where the finalized Master records will be stored.",
                )
                or ""
            ).strip()
            cfg_master_gid = str(
                cfg_col2.text_input(
                    "Target Worksheet GID",
                    key="tab2_target_master_gid",
                    on_change=invalidate_from_reconciliation,
                    help="Numeric Worksheet GID inside the target spreadsheet (e.g., 1255188154).",
                )
                or ""
            ).strip()
            target_sheet_url = (
                f"https://docs.google.com/spreadsheets/d/{cfg_master_sid}/edit#gid={cfg_master_gid}"
                if cfg_master_sid and cfg_master_gid
                else (
                    f"https://docs.google.com/spreadsheets/d/{cfg_master_sid}"
                    if cfg_master_sid
                    else "https://docs.google.com/spreadsheets/"
                )
            )
            cfg_col3.link_button(
                "Open Sheet",
                url=target_sheet_url,
                disabled=not cfg_master_sid,
                width="stretch",
            )
            st.text_input(
                "Target Columns (A:N — Read-Only Schema)",
                value=", ".join(RAW_EXPORT_COLUMNS),
                disabled=True,
                key="tab2_target_cols_ghost",
                help="Fixed Columns A:N schema enforced for Master Sheet export.",
            )

        if st.button(
            "Refresh Master Export Preview" if st.session_state.get("tab2_export_preview") is not None else "Generate Master Export Preview",
            key="tab2_generate_preview_btn",
            disabled=not readiness["can_preview"] or not cfg_master_sid or not cfg_master_gid,
        ):
            assert_admin_role(role, "preview Master Google Sheet export")
            cfg_master_gid_val = int(cfg_master_gid) if cfg_master_gid.isdigit() else cfg_master_gid
            try:
                gc = get_authenticated_gspread_client()
                preview = prepare_master_export_preview(
                    gc=gc,
                    reconciliation_result=reconciliation,
                    df_standardized_users=df_u,
                    spreadsheet_id=cfg_master_sid,
                    worksheet_gid=cfg_master_gid_val,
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
                err_detail = str(exc).strip() or repr(exc)
                st.error(f"Unable to prepare Master export preview ({type(exc).__name__}): {err_detail}")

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
            df_preview_all = df_export.copy()
            seen_cols: dict[str, int] = {}
            display_cols: list[str] = []
            for col in df_preview_all.columns:
                col_str = str(col)
                count = seen_cols.get(col_str, 0) + 1
                seen_cols[col_str] = count
                display_cols.append(col_str if count == 1 else f"{col_str} ({count})")
            df_preview_all.columns = display_cols

            f_col1, f_col2, f_col3, f_col4 = st.columns([2, 1.5, 1.5, 1])
            preview_search = str(
                f_col1.text_input(
                    "Search Preview",
                    key="tab2_preview_search",
                    placeholder="Filter by ID, Name, Supervisor, Peer...",
                )
                or ""
            ).strip().lower()

            team_options = (
                sorted({str(v).strip() for v in df_preview_all["Team"].dropna() if str(v).strip()})
                if "Team" in df_preview_all.columns
                else []
            )
            selected_teams = f_col2.multiselect(
                "Filter by Team",
                options=team_options,
                key="tab2_preview_team_filter",
            )

            club_options = (
                sorted({str(v).strip() for v in df_preview_all["Club"].dropna() if str(v).strip()})
                if "Club" in df_preview_all.columns
                else []
            )
            selected_clubs = f_col3.multiselect(
                "Filter by Club",
                options=club_options,
                key="tab2_preview_club_filter",
            )

            preview_limit = f_col4.selectbox(
                "Rows to Show",
                options=[20, 50, 100, 500, "All"],
                index=0,
                key="tab2_preview_limit",
            )

            df_filtered = df_preview_all
            if selected_teams and "Team" in df_filtered.columns:
                df_filtered = df_filtered[df_filtered["Team"].astype(str).str.strip().isin(selected_teams)]
            if selected_clubs and "Club" in df_filtered.columns:
                df_filtered = df_filtered[df_filtered["Club"].astype(str).str.strip().isin(selected_clubs)]
            if preview_search:
                mask = (
                    df_filtered.astype(str)
                    .apply(lambda col: col.str.lower().str.contains(preview_search, regex=False, na=False))
                    .any(axis=1)
                )
                df_filtered = df_filtered[mask]

            df_preview_display = (
                df_filtered if preview_limit == "All" else df_filtered.head(int(preview_limit))
            )
            st.caption(
                f"Showing {len(df_preview_display)} of {len(df_filtered)} matching row(s) "
                f"(total export rows: {len(df_preview_all)})."
            )
            st.dataframe(df_preview_display, width="stretch", hide_index=True)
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
        _render_step_3_review(role=role)
    else:
        _render_step_4_sync(role)


open_master_sync_dialog = _open_master_sync_dialog
render_step4_sync_result = _render_step4_sync_result
current_step4_readiness = _current_step4_readiness
render_step_2_validate_reconcile = _render_step_2_validate_reconcile
render_step_3_review = _render_step_3_review
