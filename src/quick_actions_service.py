"""Backend service orchestrators for Admin Quick Actions on team spreadsheets.

Extracted from ``src/ui/tab_monitor.py`` so UI modules remain presentation-only while
legacy ``tab_monitor`` imports continue working via thin facade wrappers.
"""

from typing import Any, Callable

import pandas as pd

from src.core.auth import assert_admin_role as require_admin
from src.core.identifiers import is_broken_formula_text, normalize_person_name
from src.monitoring_dashboard import (
    SnapshotPersistenceError,
    TeamRescanError,
    remove_team_from_registry_and_snapshot,
    rescan_single_team_into_snapshot,
)
from src.registry import load_spreadsheet_registry, save_spreadsheet_registry
from src.sheets_client import (
    add_missing_supervisor_rows,
    add_no_relationships_rows,
    change_duplicate_evaluator_pair_to_peer,
    delete_duplicate_evaluator_pair_rows,
    delete_duplicate_relationship_rows,
    delete_duplicate_roster_name_rows,
    delete_duplicate_team_member_rows,
    delete_extra_supervisor_rows,
    delete_invalid_evaluator_rows,
    delete_not_working_rows,
    discover_team_spreadsheets,
    fill_missing_evaluation_year_cells,
    fill_missing_relationship_status_cells,
    fill_unknown_relationship_type_cells,
    find_cross_team_name_cells_for_targets,
    find_duplicate_evaluator_pair_rows,
    find_duplicate_relationship_rows,
    find_duplicate_roster_name_rows,
    find_duplicate_team_member_rows,
    find_extra_supervisor_rows,
    find_invalid_evaluator_rows,
    find_missing_evaluation_year_rows,
    find_missing_relationship_status_rows,
    find_missing_supervisor_candidates,
    find_name_issue_cells,
    find_no_relationships_candidates,
    find_not_working_rows,
    find_supervisor_conflict_rows,
    find_unknown_relationship_type_rows,
    get_authenticated_gspread_client,
    inspect_team_sheet_header_and_records,
    propagate_name_updates_across_teams,
    repair_name_issue_cells,
    repair_team_sheet_headers,
    resolve_supervisor_conflict_cells,
    trash_empty_team_spreadsheet,
)


def resolve_team_spreadsheet_id(snapshot: dict, team_name: str, spreadsheet_id: str = "") -> str:
    """Resolve unique Spreadsheet ID for a team from snapshot Project_Tracker."""
    clean_sid = str(spreadsheet_id).strip()
    if clean_sid:
        return clean_sid

    clean_team = str(team_name).strip()
    df_tracker = snapshot.get("reports", {}).get("project_tracker", pd.DataFrame())
    if not df_tracker.empty and "Team Name" in df_tracker.columns and "Spreadsheet ID" in df_tracker.columns:
        matched = df_tracker[df_tracker["Team Name"].astype(str).str.strip() == clean_team]
        sids = [str(s).strip() for s in matched["Spreadsheet ID"].tolist() if str(s).strip()]
        if len(set(sids)) > 1:
            raise ValueError(
                f"Multiple Spreadsheet IDs found for team '{clean_team}'; select the team row first."
            )
        if sids:
            return sids[0]

    raise ValueError(f"Could not find Spreadsheet ID for team '{clean_team}'.")


def resolve_team_spreadsheet_id_lenient(
    snapshot: dict,
    team_name: str,
    spreadsheet_id: str = "",
) -> str:
    """Resolve Spreadsheet ID from snapshot or registry, returning '' if none exists."""
    try:
        return resolve_team_spreadsheet_id(snapshot, team_name, spreadsheet_id)
    except ValueError:
        try:
            reg = load_spreadsheet_registry()
            entry = reg.get(str(team_name).strip(), {}) if isinstance(reg, dict) else {}
            return str(entry.get("spreadsheet_id", "")).strip() if isinstance(entry, dict) else ""
        except Exception:
            return ""


def _prepare_action(
    role: str | None,
    snapshot: dict | None,
    action_label: str,
    team_name: str,
    spreadsheet_id: str,
    gc: Any,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> tuple[str, Any]:
    require_admin(role, action_label)
    if snapshot is None:
        raise ValueError("No monitoring snapshot is loaded.")
    resolved_sid = resolve_team_spreadsheet_id(snapshot, team_name, spreadsheet_id)
    client = gc or (client_fn or get_authenticated_gspread_client)()
    return resolved_sid, client


def _refresh_after_mutation(
    *,
    snapshot: dict,
    team_name: str,
    resolved_sid: str,
    client: Any,
    mutation_key: str,
    mutation_result: dict,
    success_status: str,
    failure_prefix: str,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    do_rescan = rescan_fn or rescan_single_team_into_snapshot
    try:
        rescan_result = do_rescan(
            snapshot=snapshot,
            team_name=str(team_name).strip(),
            spreadsheet_id=resolved_sid,
            gc=client,
        )
    except SnapshotPersistenceError as error:
        return {
            "status": f"{failure_prefix}_but_persistence_failed",
            mutation_key: mutation_result,
            "refresh_error": str(error),
            "snapshot": error.updated_snapshot,
        }
    except (TeamRescanError, Exception) as error:
        return {
            "status": f"{failure_prefix}_but_refresh_failed",
            mutation_key: mutation_result,
            "refresh_error": str(error),
            "snapshot": None,
        }

    return {
        "status": success_status,
        mutation_key: mutation_result,
        "rescan": rescan_result,
        "snapshot": rescan_result["snapshot"],
    }


def load_duplicate_roster_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    finder_fn: Callable[..., dict] | None = None,
) -> dict:
    """Admin-authorized preview of duplicate team_member rows in Google Sheets."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Duplicate Roster ID", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    preview = (finder_fn or find_duplicate_team_member_rows)(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
    )
    return {"team_name": str(team_name).strip(), "spreadsheet_id": resolved_sid, "preview": preview}


def execute_duplicate_roster_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str,
    keep_row_number: int,
    delete_row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized duplicate deletion and single-team snapshot refresh."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Resolve Duplicate Roster ID", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    deletion_result = delete_duplicate_team_member_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
        keep_row_number=keep_row_number,
        delete_row_numbers=delete_row_numbers,
        expected_fingerprint=expected_fingerprint,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="deletion",
        mutation_result=deletion_result,
        success_status="resolved",
        failure_prefix="deleted",
        rescan_fn=rescan_fn,
    )


def load_missing_year_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    finder_fn: Callable[..., dict] | None = None,
) -> dict:
    """Admin-authorized preview of master_evaluations rows with a blank 'year' cell."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Missing Evaluation Year", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    preview = (finder_fn or find_missing_evaluation_year_rows)(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
    )
    return {"team_name": str(team_name).strip(), "spreadsheet_id": resolved_sid, "preview": preview}


def execute_missing_year_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    target_year: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized batch year fill and single-team snapshot refresh."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Fill Missing Evaluation Year", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    update_result = fill_missing_evaluation_year_cells(
        gc=client,
        spreadsheet_id=resolved_sid,
        target_year=target_year,
        row_numbers=row_numbers,
        expected_fingerprint=expected_fingerprint,
        employee_id=employee_id,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="update",
        mutation_result=update_result,
        success_status="updated",
        failure_prefix="updated",
        rescan_fn=rescan_fn,
    )


def load_supervisor_conflict_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_ids: list[str] | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated read-only preview of live SUPERVISOR_CONFLICT rows in Google Sheets."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Supervisor Conflict Resolution", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_supervisor_conflict_rows(gc=client, spreadsheet_id=resolved_sid, employee_ids=employee_ids)


def execute_supervisor_conflict_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    source_choice: str,
    employee_ids: list[str] | tuple[str, ...],
    expected_fingerprint: str,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized SUPERVISOR_CONFLICT fix on Google Sheets and refresh team snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Resolve Supervisor Conflict", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    update_result = resolve_supervisor_conflict_cells(
        gc=client,
        spreadsheet_id=resolved_sid,
        source_choice=source_choice,
        employee_ids=employee_ids,
        expected_fingerprint=expected_fingerprint,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="update",
        mutation_result=update_result,
        success_status="updated",
        failure_prefix="updated",
        rescan_fn=rescan_fn,
    )


def load_not_working_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    target_user_ids: list[str] | set[str],
    include_team_member: bool = True,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated read-only preview of Google Sheet rows referencing NOT_WORKING IDs."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Remove Not Working Employee/Evaluator Rows", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_not_working_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        target_user_ids=target_user_ids,
        include_team_member=include_team_member,
    )


def execute_not_working_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    target_user_ids: list[str] | tuple[str, ...] | set[str],
    expected_fingerprint: str,
    include_team_member: bool = True,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized deletion of NOT_WORKING rows in Google Sheets and refresh team snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Remove Not Working Employee/Evaluator Rows", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    delete_result = delete_not_working_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        target_user_ids=list(target_user_ids),
        expected_fingerprint=expected_fingerprint,
        include_team_member=include_team_member,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="delete",
        mutation_result=delete_result,
        success_status="deleted",
        failure_prefix="deleted",
        rescan_fn=rescan_fn,
    )


def load_missing_status_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated read-only preview of master_evaluations rows with missing/non-ACTIVE status."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Missing Relationship Status Fill", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_missing_relationship_status_rows(gc=client, spreadsheet_id=resolved_sid, employee_id=employee_id)


def execute_missing_status_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    target_status: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized missing relationship status fill on Google Sheets and refresh team snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Fill Missing Relationship Status", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    update_result = fill_missing_relationship_status_cells(
        gc=client,
        spreadsheet_id=resolved_sid,
        target_status=target_status,
        row_numbers=row_numbers,
        expected_fingerprint=expected_fingerprint,
        employee_id=employee_id,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="update",
        mutation_result=update_result,
        success_status="updated",
        failure_prefix="updated",
        rescan_fn=rescan_fn,
    )


def load_unknown_rel_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    mode: str = "unknown",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated read-only preview of UNKNOWN_RELATIONSHIP_TYPE or NORMALIZED_RELATIONSHIP_TYPE rows."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Unknown Relationship Type Fix", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_unknown_relationship_type_rows(
        gc=client, spreadsheet_id=resolved_sid, employee_id=employee_id, mode=mode
    )


def execute_unknown_rel_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    row_updates: list[dict] | list[tuple[int, str]],
    expected_fingerprint: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    mode: str = "unknown",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized relationship_type fix on Google Sheets and refresh team snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Fix Unknown Relationship Type", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    update_result = fill_unknown_relationship_type_cells(
        gc=client,
        spreadsheet_id=resolved_sid,
        row_updates=row_updates,
        expected_fingerprint=expected_fingerprint,
        employee_id=employee_id,
        mode=mode,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="update",
        mutation_result=update_result,
        success_status="updated",
        failure_prefix="updated",
        rescan_fn=rescan_fn,
    )


def load_invalid_evaluator_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    mode: str = "invalid_evaluator",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated read-only preview of INVALID_EVALUATOR or SELF_EVALUATION rows in master_evaluations."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Delete Invalid Evaluator Rows", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_invalid_evaluator_rows(
        gc=client, spreadsheet_id=resolved_sid, employee_id=employee_id, mode=mode
    )


def execute_invalid_evaluator_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    mode: str = "invalid_evaluator",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized deletion of INVALID_EVALUATOR / SELF_EVALUATION rows and refresh team snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Delete Invalid Evaluator Rows", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    delete_result = delete_invalid_evaluator_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        row_numbers=row_numbers,
        expected_fingerprint=expected_fingerprint,
        employee_id=employee_id,
        mode=mode,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="delete",
        mutation_result=delete_result,
        success_status="deleted",
        failure_prefix="deleted",
        rescan_fn=rescan_fn,
    )


def load_extra_supervisor_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated read-only preview of active Supervisor rows for INVALID_SUPERVISOR_COUNT."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Delete Extra Supervisor Row", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_extra_supervisor_rows(gc=client, spreadsheet_id=resolved_sid, employee_id=employee_id)


def execute_extra_supervisor_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str,
    keep_row_number: int,
    delete_row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized deletion of extra Supervisor row(s) and refresh team snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Delete Extra Supervisor Row", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    delete_result = delete_extra_supervisor_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
        keep_row_number=keep_row_number,
        delete_row_numbers=delete_row_numbers,
        expected_fingerprint=expected_fingerprint,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="delete",
        mutation_result=delete_result,
        success_status="deleted",
        failure_prefix="deleted",
        rescan_fn=rescan_fn,
    )


def load_duplicate_relationship_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated read-only preview of DUPLICATE_RELATIONSHIP rows in master_evaluations."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Delete Duplicate Relationship Rows", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_duplicate_relationship_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
        default_year=str(snapshot.get("evaluation_year") or ""),
        default_round=str(snapshot.get("evaluation_round") or ""),
    )


def execute_duplicate_relationship_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized deletion of DUPLICATE_RELATIONSHIP rows and refresh team snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Delete Duplicate Relationship Rows", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    delete_result = delete_duplicate_relationship_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        row_numbers=row_numbers,
        expected_fingerprint=expected_fingerprint,
        employee_id=employee_id,
        default_year=str(snapshot.get("evaluation_year") or ""),
        default_round=str(snapshot.get("evaluation_round") or ""),
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="delete",
        mutation_result=delete_result,
        success_status="deleted",
        failure_prefix="deleted",
        rescan_fn=rescan_fn,
    )


def load_missing_supervisor_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_ids: list[str] | set[str] | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    global_users_df: pd.DataFrame | None = None,
    collected_evals_df: pd.DataFrame | None = None,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated read-only lookup of missing Supervisor evaluators for MISSING_SUPERVISOR."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Add Missing Supervisor", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_missing_supervisor_candidates(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_ids=employee_ids,
        default_year=str(snapshot.get("evaluation_year") or ""),
        default_round=str(snapshot.get("evaluation_round") or ""),
        global_direct_reports=snapshot.get("global_direct_reports"),
        global_users_df=global_users_df,
        collected_evals_df=collected_evals_df,
        not_working_ids=extract_snapshot_not_working_ids(snapshot),
    )


def execute_missing_supervisor_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    rows_to_add: list[dict],
    expected_fingerprint: str,
    employee_ids: list[str] | set[str] | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    global_users_df: pd.DataFrame | None = None,
    collected_evals_df: pd.DataFrame | None = None,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized append of missing Supervisor row(s) and refresh team snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Add Missing Supervisor", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    add_result = add_missing_supervisor_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        rows_to_add=rows_to_add,
        expected_fingerprint=expected_fingerprint,
        employee_ids=employee_ids,
        default_year=str(snapshot.get("evaluation_year") or ""),
        default_round=str(snapshot.get("evaluation_round") or ""),
        global_direct_reports=snapshot.get("global_direct_reports"),
        global_users_df=global_users_df,
        collected_evals_df=collected_evals_df,
        not_working_ids=extract_snapshot_not_working_ids(snapshot),
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="add",
        mutation_result=add_result,
        success_status="added",
        failure_prefix="added",
        rescan_fn=rescan_fn,
    )


def extract_snapshot_not_working_ids(snapshot: dict | None) -> set[str]:
    """Extract normalized Employee IDs marked NOT_WORKING in the current monitoring snapshot."""
    if not isinstance(snapshot, dict):
        return set()
    df_mp = (snapshot.get("reports") or {}).get("member_progress")
    if not isinstance(df_mp, pd.DataFrame) or df_mp.empty:
        return set()
    if "Employee ID" not in df_mp.columns or "Employment Status" not in df_mp.columns:
        return set()
    mask = df_mp["Employment Status"].astype(str).str.strip().str.upper() == "NOT_WORKING"
    return {
        str(uid).strip().upper()
        for uid in df_mp.loc[mask, "Employee ID"].tolist()
        if str(uid).strip()
    }


def load_no_relationships_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_ids: list[str] | set[str] | None = None,
    include_teammate_peers: bool = False,
    max_peers_per_employee: int = 5,
    spreadsheet_id: str = "",
    global_users_df: pd.DataFrame | None = None,
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated lookup of Supervisor, Subordinates, and optional Teammate Peers for NO_RELATIONSHIPS."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Resolve NO_RELATIONSHIPS", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    return find_no_relationships_candidates(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_ids=employee_ids,
        include_teammate_peers=bool(include_teammate_peers),
        max_peers_per_employee=int(max_peers_per_employee),
        default_year=str(snapshot.get("evaluation_year") or ""),
        default_round=str(snapshot.get("evaluation_round") or ""),
        global_users_df=global_users_df,
        not_working_ids=extract_snapshot_not_working_ids(snapshot),
    )


def execute_no_relationships_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    rows_to_add: list[dict],
    expected_fingerprint: str,
    spreadsheet_id: str = "",
    global_users_df: pd.DataFrame | None = None,
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized append of NO_RELATIONSHIPS Supervisor/Subordinate/Peer rows and refresh snapshot."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Resolve NO_RELATIONSHIPS", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    add_result = add_no_relationships_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        rows_to_add=rows_to_add,
        expected_fingerprint=expected_fingerprint,
        default_year=str(snapshot.get("evaluation_year") or ""),
        default_round=str(snapshot.get("evaluation_round") or ""),
        global_users_df=global_users_df,
        not_working_ids=extract_snapshot_not_working_ids(snapshot),
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="add",
        mutation_result=add_result,
        success_status="added",
        failure_prefix="added",
        rescan_fn=rescan_fn,
    )


def load_team_header_or_delete_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Admin-gated inspection of team spreadsheet headers and relationship record count."""
    require_admin(role, "Preview Team Header Repair or Deletion")
    if snapshot is None:
        raise ValueError("No monitoring snapshot is loaded.")
    clean_team = str(team_name).strip()
    resolved_sid = resolve_team_spreadsheet_id_lenient(snapshot, clean_team, spreadsheet_id)
    client = gc or (client_fn or get_authenticated_gspread_client)()

    preview = inspect_team_sheet_header_and_records(client, resolved_sid)
    if not preview["accessible"]:
        try:
            discovered = discover_team_spreadsheets(client, retry_forever=False)
            for item in discovered:
                if str(item.get("team_name", "")).strip().lower() == clean_team.lower():
                    alt_sid = str(item.get("spreadsheet_id", "")).strip()
                    if alt_sid and alt_sid != resolved_sid:
                        alt_preview = inspect_team_sheet_header_and_records(client, alt_sid)
                        if alt_preview["accessible"]:
                            alt_preview["discovered_replacement_sid"] = alt_sid
                            return alt_preview
        except Exception:
            pass
    return preview


def execute_team_header_repair_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    expected_fingerprint: str,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized header creation/restoration and refresh the team snapshot."""
    require_admin(role, "Add or Restore Team Headers")
    if snapshot is None:
        raise ValueError("No monitoring snapshot is loaded.")
    clean_team = str(team_name).strip()
    resolved_sid = resolve_team_spreadsheet_id_lenient(snapshot, clean_team, spreadsheet_id)
    if not resolved_sid:
        raise ValueError(f"Could not resolve Spreadsheet ID for team '{clean_team}'.")
    client = gc or (client_fn or get_authenticated_gspread_client)()

    repair_result = repair_team_sheet_headers(
        gc=client,
        spreadsheet_id=resolved_sid,
        expected_fingerprint=expected_fingerprint,
    )
    try:
        reg = load_spreadsheet_registry()
        if isinstance(reg, dict) and clean_team in reg and isinstance(reg[clean_team], dict):
            if str(reg[clean_team].get("spreadsheet_id", "")).strip() != resolved_sid:
                reg[clean_team]["spreadsheet_id"] = resolved_sid
                save_spreadsheet_registry(reg)
    except Exception:
        pass

    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=clean_team,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="repair",
        mutation_result=repair_result,
        success_status="repaired",
        failure_prefix="repaired",
        rescan_fn=rescan_fn,
    )


def execute_delete_empty_team_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    expected_fingerprint: str,
    spreadsheet_id: str = "",
    trash_in_drive: bool = True,
    registry_path=None,
    reports_dir=None,
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
) -> dict:
    """Verify master_evaluations has 0 records, optionally trash sheet, and remove team from registry & snapshot."""
    from src.config import MONITORING_REPORTS_DIR as _DEFAULT_MON_DIR

    require_admin(role, "Delete Empty Team")
    if snapshot is None:
        raise ValueError("No monitoring snapshot is loaded.")
    clean_team = str(team_name).strip()
    resolved_sid = resolve_team_spreadsheet_id_lenient(snapshot, clean_team, spreadsheet_id)
    client = gc or (client_fn or get_authenticated_gspread_client)()

    trash_result = trash_empty_team_spreadsheet(
        gc=client,
        spreadsheet_id=resolved_sid,
        expected_fingerprint=expected_fingerprint,
        trash_in_drive=trash_in_drive,
    )

    eff_reports_dir = _DEFAULT_MON_DIR if reports_dir is None else reports_dir
    try:
        remove_result = remove_team_from_registry_and_snapshot(
            snapshot=snapshot,
            team_name=clean_team,
            spreadsheet_id=resolved_sid,
            registry_path=registry_path,
            reports_dir=eff_reports_dir,
        )
    except SnapshotPersistenceError as error:
        return {
            "status": "deleted_but_persistence_failed",
            "trash": trash_result,
            "refresh_error": str(error),
            "snapshot": error.updated_snapshot,
        }
    except (TeamRescanError, Exception) as error:
        return {
            "status": "deleted_but_refresh_failed",
            "trash": trash_result,
            "refresh_error": str(error),
            "snapshot": None,
        }

    return {
        "status": "deleted",
        "trash": trash_result,
        "removal": remove_result,
        "snapshot": remove_result["snapshot"],
    }


def _load_account_fallback_names(gc=None) -> dict[str, str]:
    """Best-effort load of Accounting official names for cross-team evaluators missing from member_progress."""
    try:
        from src.account_data import load_account_employees, load_account_employees_from_sheet
        from src.config import ACCOUNT_DATA_DIR, ACCOUNT_SPREADSHEET_ID, ACCOUNT_WORKSHEET_NAME
        from src.monitoring_dashboard import _build_fallback_names

        account_sheet_id = str(ACCOUNT_SPREADSHEET_ID or "").strip()
        if account_sheet_id and gc is not None:
            info = load_account_employees_from_sheet(
                gc,
                account_sheet_id,
                target_worksheet=str(ACCOUNT_WORKSHEET_NAME or "").strip() or None,
            )
        else:
            info = load_account_employees(account_dir=ACCOUNT_DATA_DIR)
        return _build_fallback_names(info, None)
    except Exception:
        return {}


def _extract_expected_names_from_snapshot(
    snapshot: dict | None,
    explicit_names: dict[str, str] | None = None,
    gc=None,
) -> dict[str, str]:
    """Build {employee_id: official_name} from Accounting fallback, snapshot member_progress, issue_details, and explicit overrides."""
    names: dict[str, str] = _load_account_fallback_names(gc)
    reports = (snapshot or {}).get("reports") or {}

    df_members = reports.get("member_progress")
    if isinstance(df_members, pd.DataFrame) and not df_members.empty:
        if {"Employee ID", "Employee Name"}.issubset(df_members.columns):
            for row in df_members[["Employee ID", "Employee Name"]].to_dict("records"):
                eid = str(row.get("Employee ID", "")).strip().upper()
                ename = row.get("Employee Name", "")
                if eid and not is_broken_formula_text(ename):
                    clean = normalize_person_name(ename)
                    if clean:
                        names[eid] = clean

    df_issues = reports.get("issue_details")
    if isinstance(df_issues, pd.DataFrame) and not df_issues.empty:
        if {"Employee ID", "Issue Type", "Expected Value"}.issubset(df_issues.columns):
            for row in df_issues[["Employee ID", "Issue Type", "Expected Value"]].to_dict("records"):
                itype = str(row.get("Issue Type", "")).strip()
                if itype not in {"BROKEN_ROSTER_NAME", "BLANK_ROSTER_NAME", "BROKEN_EMPLOYEE_NAME", "BLANK_EMPLOYEE_NAME", "EMPLOYEE_NAME_MISMATCH"}:
                    continue
                eid = str(row.get("Employee ID", "")).strip().upper()
                exp_val = str(row.get("Expected Value", "")).strip()
                if (
                    eid
                    and exp_val
                    and not exp_val.startswith("Valid ")
                    and not is_broken_formula_text(exp_val)
                    and eid not in names
                ):
                    clean = normalize_person_name(exp_val)
                    if clean:
                        names[eid] = clean

    if isinstance(explicit_names, dict):
        for raw_id, raw_name in explicit_names.items():
            eid = str(raw_id or "").strip().upper()
            if eid and not is_broken_formula_text(raw_name):
                clean = normalize_person_name(raw_name)
                if clean:
                    names[eid] = clean
    return names


def load_name_issues_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    expected_names_by_id: dict[str, str] | None = None,
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    finder_fn: Callable[..., dict] | None = None,
) -> dict:
    """Admin-authorized preview of broken, blank, and mismatched names in team_member & master_evaluations."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Name Issues", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    resolved_names = _extract_expected_names_from_snapshot(snapshot, expected_names_by_id, gc=client)
    preview = (finder_fn or find_name_issue_cells)(
        gc=client,
        spreadsheet_id=resolved_sid,
        expected_names_by_id=resolved_names,
        employee_id=employee_id,
    )
    return {"team_name": str(team_name).strip(), "spreadsheet_id": resolved_sid, "preview": preview}


def execute_name_issues_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    updates: list[dict[str, str]] | tuple[dict[str, str], ...],
    expected_fingerprint: str,
    employee_id: str | None = None,
    expected_names_by_id: dict[str, str] | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> dict:
    """Execute Admin-authorized batch name repair and single-team snapshot refresh."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Repair Name Issues", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    resolved_names = _extract_expected_names_from_snapshot(snapshot, expected_names_by_id, gc=client)
    update_result = repair_name_issue_cells(
        gc=client,
        spreadsheet_id=resolved_sid,
        updates=updates,
        expected_fingerprint=expected_fingerprint,
        expected_names_by_id=resolved_names,
        employee_id=employee_id,
        progress_callback=progress_callback,
    )
    if int(update_result.get("updated_count", 0) or 0) == 0 and int(
        update_result.get("protected_blocked_count", 0) or 0
    ) > 0:
        return {
            "status": "blocked_by_protection",
            "update": update_result,
            "snapshot": snapshot,
        }
    if callable(progress_callback):
        progress_callback(f"Re-scanning '{str(team_name).strip()}' snapshot...")
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="update",
        mutation_result=update_result,
        success_status="updated",
        failure_prefix="updated",
        rescan_fn=rescan_fn,
    )


def _collect_team_spreadsheets_map(
    snapshot: dict | None,
    registry_fn: Callable[[], dict] = load_spreadsheet_registry,
) -> dict[str, str]:
    """Collect {team_name: spreadsheet_id} from snapshot project_tracker supplemented by registry."""
    team_map: dict[str, str] = {}
    df_tracker = ((snapshot or {}).get("reports") or {}).get("project_tracker")
    if isinstance(df_tracker, pd.DataFrame) and not df_tracker.empty:
        if {"Team Name", "Spreadsheet ID"}.issubset(df_tracker.columns):
            for row in df_tracker[["Team Name", "Spreadsheet ID"]].to_dict("records"):
                tname = str(row.get("Team Name", "")).strip()
                sid = str(row.get("Spreadsheet ID", "")).strip()
                if tname and sid and tname not in team_map:
                    team_map[tname] = sid

    try:
        reg = registry_fn()
        if isinstance(reg, dict):
            for tname, info in reg.items():
                clean_name = str(tname).strip()
                if clean_name and clean_name not in team_map and isinstance(info, dict):
                    sid = str(info.get("spreadsheet_id", "")).strip()
                    if sid:
                        team_map[clean_name] = sid
    except Exception:
        pass

    return team_map


def load_cross_team_name_propagation_preview(
    role: str | None,
    snapshot: dict | None,
    target_name_by_id: dict[str, str],
    *,
    gc=None,
    client_fn: Callable[[], Any] | None = None,
    registry_fn: Callable[[], dict] = load_spreadsheet_registry,
    finder_fn: Callable[..., dict] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> dict:
    """Admin-gated preview of cells across all team sheets differing from target_name_by_id."""
    require_admin(role, "Preview Cross-Team Name Update")
    client = gc if gc is not None else (client_fn or get_authenticated_gspread_client)()
    team_spreadsheets = _collect_team_spreadsheets_map(snapshot, registry_fn=registry_fn)
    preview = (finder_fn or find_cross_team_name_cells_for_targets)(
        gc=client,
        team_spreadsheets=team_spreadsheets,
        target_name_by_id=target_name_by_id,
        progress_callback=progress_callback,
    )
    return {
        "team_spreadsheets": team_spreadsheets,
        "preview": preview,
    }


def execute_cross_team_name_propagation(
    role: str | None,
    snapshot: dict | None,
    target_name_by_id: dict[str, str],
    selected_cells_by_sid: dict[str, list[str] | tuple[str, ...] | set[str]],
    expected_fingerprint: str,
    *,
    gc=None,
    client_fn: Callable[[], Any] | None = None,
    registry_fn: Callable[[], dict] = load_spreadsheet_registry,
    rescan_fn: Callable[..., dict] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> dict:
    """Execute Admin-gated cross-team name propagation and refresh updated teams in snapshot."""
    require_admin(role, "Propagate Name Updates Across Teams")
    client = gc if gc is not None else (client_fn or get_authenticated_gspread_client)()
    team_spreadsheets = _collect_team_spreadsheets_map(snapshot, registry_fn=registry_fn)

    update_result = propagate_name_updates_across_teams(
        gc=client,
        team_spreadsheets=team_spreadsheets,
        target_name_by_id=target_name_by_id,
        selected_cells_by_sid=selected_cells_by_sid,
        expected_fingerprint=expected_fingerprint,
        progress_callback=progress_callback,
    )

    if int(update_result.get("updated_count", 0) or 0) == 0 and int(
        update_result.get("protected_blocked_count", 0) or 0
    ) > 0:
        return {
            "status": "blocked_by_protection",
            "update": update_result,
            "snapshot": snapshot,
            "refreshed_teams": [],
            "refresh_errors": {},
        }

    refreshed_teams: list[str] = []
    refresh_errors: dict[str, str] = {}
    current_snapshot = snapshot
    active_rescan = rescan_fn or rescan_single_team_into_snapshot

    if isinstance(current_snapshot, dict):
        for team_res in update_result.get("team_results") or []:
            if int(team_res.get("updated_count", 0) or 0) <= 0:
                continue
            tname = str(team_res.get("team_name", "")).strip()
            sid = str(team_res.get("spreadsheet_id", "")).strip()
            if not tname or not sid:
                continue
            if callable(progress_callback):
                progress_callback(f"Re-scanning '{tname}' snapshot...")
            try:
                rescanned = active_rescan(
                    gc=client,
                    snapshot=current_snapshot,
                    team_name=tname,
                    spreadsheet_id=sid,
                )
                if isinstance(rescanned, dict) and rescanned.get("snapshot") is not None:
                    current_snapshot = rescanned["snapshot"]
                refreshed_teams.append(tname)
            except (TeamRescanError, SnapshotPersistenceError, Exception) as exc:
                refresh_errors[tname] = str(exc)

    status = "updated" if not refresh_errors else "updated_but_refresh_failed"
    return {
        "status": status,
        "update": update_result,
        "snapshot": current_snapshot,
        "refreshed_teams": refreshed_teams,
        "refresh_errors": refresh_errors,
    }


def execute_register_unregistered_team(
    role: str | None,
    snapshot: dict,
    team_name: str,
    spreadsheet_id: str = "",
    *,
    evaluation_year: str | None = None,
    evaluation_round: int | str | None = None,
    verify_cycle: bool = True,
    registry_path=None,
    cycles_path=None,
    gc=None,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Admin-gated Quick Action to register a discovered team in team_spreadsheets.json & spreadsheet_cycles.json."""
    import json
    from pathlib import Path

    from src.config import (
        DEFAULT_EVALUATION_ROUND,
        DEFAULT_EVALUATION_YEAR,
        REGISTRY_JSON_FILE,
        SPREADSHEET_CYCLES_FILE,
        TEAM_SPREADSHEET_PREFIX,
        now_phnom_penh,
    )
    from src.sheets_client import _assert_not_protected_system_spreadsheet

    resolved_sid, client = _prepare_action(
        role, snapshot, "Register Team Spreadsheet", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    _assert_not_protected_system_spreadsheet(resolved_sid)

    clean_team = str(team_name or "").strip()
    if not clean_team:
        raise ValueError("team_name must be non-empty.")

    eff_year = str(
        evaluation_year
        or (snapshot.get("summary") or {}).get("Evaluation Year")
        or DEFAULT_EVALUATION_YEAR
    ).strip()
    eff_round_raw = (
        evaluation_round
        if evaluation_round is not None
        else (snapshot.get("summary") or {}).get("Evaluation Round", DEFAULT_EVALUATION_ROUND)
    )
    eff_round = int(str(eff_round_raw).strip() or DEFAULT_EVALUATION_ROUND)
    title = f"{TEAM_SPREADSHEET_PREFIX}{clean_team}"

    reg_file = Path(registry_path) if registry_path is not None else REGISTRY_JSON_FILE
    reg = load_spreadsheet_registry(reg_file)
    reg[clean_team] = {
        "spreadsheet_id": resolved_sid,
        "spreadsheet_title": title,
    }
    save_spreadsheet_registry(reg, reg_file)

    cycle_verified = False
    if verify_cycle:
        cyc_file = Path(cycles_path) if cycles_path is not None else SPREADSHEET_CYCLES_FILE
        cycles: dict[str, Any] = {}
        if cyc_file.exists():
            with cyc_file.open("r", encoding="utf-8") as fh:
                cycles = json.load(fh)
        today_str = now_phnom_penh().strftime("%Y-%m-%d")
        cycles[resolved_sid] = {
            "team_name": clean_team,
            "spreadsheet_title": title,
            "evaluation_year": eff_year,
            "evaluation_round": eff_round,
            "contains_multiple_rounds": False,
            "verified": True,
            "notes": f"Registered & verified via Admin Quick Action on {today_str}",
        }
        with cyc_file.open("w", encoding="utf-8") as fh:
            json.dump(cycles, fh, indent=4, ensure_ascii=False)
        cycle_verified = True

    reg_result = {
        "team_name": clean_team,
        "spreadsheet_id": resolved_sid,
        "spreadsheet_title": title,
        "registry_updated": True,
        "cycle_verified": cycle_verified,
        "evaluation_year": eff_year,
        "evaluation_round": eff_round,
    }
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=clean_team,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="register",
        mutation_result=reg_result,
        success_status="registered",
        failure_prefix="registered",
        rescan_fn=rescan_fn,
    )


def _extract_expected_teams_from_snapshot(snapshot: dict | None) -> dict[str, str]:
    """Build {employee_id: team_name} from snapshot member_progress."""
    teams: dict[str, str] = {}
    df_members = ((snapshot or {}).get("reports") or {}).get("member_progress")
    if isinstance(df_members, pd.DataFrame) and not df_members.empty:
        if {"Employee ID", "Team"}.issubset(df_members.columns):
            for row in df_members[["Employee ID", "Team"]].to_dict("records"):
                eid = str(row.get("Employee ID", "")).strip().upper()
                tname = str(row.get("Team", "")).strip()
                if eid and tname:
                    teams[eid] = tname
    return teams


def load_duplicate_evaluator_pair_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    finder_fn: Callable[..., dict] | None = None,
) -> dict:
    """Admin-authorized preview of (employee, evaluator) pairs appearing under multiple relationship roles."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Duplicate Evaluator Pairs", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    resolved_names = _extract_expected_names_from_snapshot(snapshot)
    resolved_teams = _extract_expected_teams_from_snapshot(snapshot)
    preview = (finder_fn or find_duplicate_evaluator_pair_rows)(
        gc=client,
        spreadsheet_id=resolved_sid,
        employee_id=employee_id,
        default_year=str(snapshot.get("evaluation_year") or ""),
        default_round=str(snapshot.get("evaluation_round") or ""),
        expected_names_by_id=resolved_names,
        expected_teams_by_id=resolved_teams,
    )
    return {"team_name": str(team_name).strip(), "spreadsheet_id": resolved_sid, "preview": preview}


def execute_duplicate_evaluator_pair_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    action: str = "delete",
    employee_id: str | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized deletion or conversion to Peer for conflicting evaluator-pair rows."""
    action_label = (
        "Change Duplicate Evaluator Pair to Peer"
        if action == "change_to_peer"
        else "Delete Duplicate Evaluator Pair Rows"
    )
    resolved_sid, client = _prepare_action(
        role, snapshot, action_label, team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    resolved_names = _extract_expected_names_from_snapshot(snapshot)
    resolved_teams = _extract_expected_teams_from_snapshot(snapshot)
    if action == "change_to_peer":
        upd_result = change_duplicate_evaluator_pair_to_peer(
            gc=client,
            spreadsheet_id=resolved_sid,
            row_numbers=row_numbers,
            expected_fingerprint=expected_fingerprint,
            employee_id=employee_id,
            default_year=str(snapshot.get("evaluation_year") or ""),
            default_round=str(snapshot.get("evaluation_round") or ""),
            expected_names_by_id=resolved_names,
            expected_teams_by_id=resolved_teams,
        )
        return _refresh_after_mutation(
            snapshot=snapshot,
            team_name=team_name,
            resolved_sid=resolved_sid,
            client=client,
            mutation_key="update",
            mutation_result=upd_result,
            success_status="updated",
            failure_prefix="updated",
            rescan_fn=rescan_fn,
        )

    del_result = delete_duplicate_evaluator_pair_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        row_numbers=row_numbers,
        expected_fingerprint=expected_fingerprint,
        employee_id=employee_id,
        default_year=str(snapshot.get("evaluation_year") or ""),
        default_round=str(snapshot.get("evaluation_round") or ""),
        expected_names_by_id=resolved_names,
        expected_teams_by_id=resolved_teams,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="deletion",
        mutation_result=del_result,
        success_status="deleted",
        failure_prefix="deleted",
        rescan_fn=rescan_fn,
    )


def load_duplicate_roster_name_preview(
    role: str | None,
    snapshot: dict,
    team_name: str,
    target_name: str = "",
    employee_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    finder_fn: Callable[..., dict] | None = None,
) -> dict:
    """Admin-authorized preview of team_member rows sharing a display name."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Preview Duplicate Roster Name", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    preview = (finder_fn or find_duplicate_roster_name_rows)(
        gc=client,
        spreadsheet_id=resolved_sid,
        target_name=target_name,
        employee_ids=employee_ids,
    )
    return {"team_name": str(team_name).strip(), "spreadsheet_id": resolved_sid, "preview": preview}


def execute_duplicate_roster_name_resolution(
    role: str | None,
    snapshot: dict,
    team_name: str,
    delete_row_numbers: list[int] | tuple[int, ...],
    expected_fingerprint: str,
    also_delete_me_rows: bool = False,
    target_name: str = "",
    employee_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    spreadsheet_id: str = "",
    gc=None,
    *,
    client_fn: Callable[[], Any] | None = None,
    rescan_fn: Callable[..., dict] | None = None,
) -> dict:
    """Execute Admin-authorized DUPLICATE_ROSTER_NAME deletion and single-team snapshot refresh."""
    resolved_sid, client = _prepare_action(
        role, snapshot, "Resolve Duplicate Roster Name", team_name, spreadsheet_id, gc, client_fn=client_fn
    )
    del_result = delete_duplicate_roster_name_rows(
        gc=client,
        spreadsheet_id=resolved_sid,
        delete_row_numbers=delete_row_numbers,
        expected_fingerprint=expected_fingerprint,
        also_delete_me_rows=also_delete_me_rows,
        target_name=target_name,
        employee_ids=employee_ids,
    )
    return _refresh_after_mutation(
        snapshot=snapshot,
        team_name=team_name,
        resolved_sid=resolved_sid,
        client=client,
        mutation_key="deletion",
        mutation_result=del_result,
        success_status="resolved",
        failure_prefix="deleted",
        rescan_fn=rescan_fn,
    )
