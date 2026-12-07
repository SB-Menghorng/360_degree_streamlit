"""Streamlit-independent backend adapter for Tab 1 (Configure New Evaluation Process)."""

from pathlib import Path
from typing import Callable

import gspread
import pandas as pd

from src.config import (
    CHECKPOINTS_DIR,
    DEFAULT_EVALUATION_YEAR,
    EVALUATION_COLUMNS,
    OFFICIAL_EXPECTED_COLUMNS,
    OFFICIAL_USERS_WORKSHEET_ID,
    RAW_DATA_WORKSHEET_ID,
    REGISTRY_JSON_FILE,
    SOURCE_SPREADSHEET_ID,
    STANDARDIZED_USER_COLUMNS,
    TEAM_SPREADSHEET_PREFIX,
    TEMPLATE_EXTRA_ROWS,
    TEMPLATE_SPREADSHEET_ID,
)
from src.data_cleaning import (
    audit_non_khmer_names,
    check_team_org_consistency,
    clean_and_rename_dataframe,
    clean_official_users,
    create_unique_standardized_users,
    get_missing_official_users,
    merge_missing_into_standardized,
)
from src.master_reconciliation import save_master_checkpoints
from src.registry import load_spreadsheet_registry
from src.relationships import (
    build_standardized_relationship_dataframe,
    build_standardized_subordinate_dataframe_from_standard,
    build_standardized_supervisor_dataframe_from_standard,
    combine_all_evaluation_relationships,
)
from src.sheets_client import call_with_429_retry, read_source
from src.team_distribution import split_evaluations_by_team_template


def assert_admin_role(role: str | None, operation: str = "this operation") -> None:
    """Enforce Admin-only access at the backend operation boundary."""
    if role != "admin":
        raise PermissionError(f"Admin authorization required for {operation}.")


def load_configure_sources(
    role: str | None,
    gc: gspread.Client,
    source_spreadsheet_id: str = SOURCE_SPREADSHEET_ID,
    raw_worksheet_id: int = RAW_DATA_WORKSHEET_ID,
    official_worksheet_id: int = OFFICIAL_USERS_WORKSHEET_ID,
) -> dict:
    """Load and validate raw evaluation logs and official roster from the source Google Sheet."""
    assert_admin_role(role, "load configuration sources")
    if not str(source_spreadsheet_id or "").strip():
        raise ValueError("source_spreadsheet_id is required.")

    source_sh = call_with_429_retry(gc.open_by_key, source_spreadsheet_id)
    df_raw_data = read_source(raw_worksheet_id, source_sh)
    df_official_raw = read_source(official_worksheet_id, source_sh)

    if df_raw_data is None or df_raw_data.empty:
        raise ValueError(
            f"Raw evaluation worksheet (GID {raw_worksheet_id}) is empty or missing."
        )
    if df_official_raw is None or df_official_raw.empty:
        raise ValueError(
            f"Official users worksheet (GID {official_worksheet_id}) is empty or missing."
        )
    if len(df_official_raw.columns) != len(OFFICIAL_EXPECTED_COLUMNS):
        raise ValueError(
            f"Official users worksheet must have {len(OFFICIAL_EXPECTED_COLUMNS)} columns; "
            f"found {len(df_official_raw.columns)}."
        )

    return {
        "df_raw_data": df_raw_data,
        "df_official_raw": df_official_raw,
        "source_spreadsheet_id": source_spreadsheet_id,
        "source_title": getattr(source_sh, "title", source_spreadsheet_id),
    }


def run_user_standardization(
    role: str | None,
    df_raw_data: pd.DataFrame,
    df_official_raw: pd.DataFrame,
    drop_last_row: bool = True,
    merge_missing_official: bool = False,
) -> dict:
    """Orchestrate existing data_cleaning functions to produce standardized users."""
    assert_admin_role(role, "standardize users")
    if df_raw_data is None or df_raw_data.empty:
        raise ValueError("Raw evaluation DataFrame is empty.")
    if df_official_raw is None or df_official_raw.empty:
        raise ValueError("Official users DataFrame is empty.")

    df_clean_raw = clean_and_rename_dataframe(df_raw_data)
    df_official_user = clean_official_users(df_official_raw, drop_last_row=drop_last_row)
    df_standardized = create_unique_standardized_users(df_clean_raw, df_official_user)
    df_missing_official = get_missing_official_users(
        df_official_user,
        df_standardized,
        drop_last_row=drop_last_row,
    )

    if merge_missing_official and not df_missing_official.empty:
        df_standardized = merge_missing_into_standardized(
            df_standardized,
            df_official_user,
            drop_last_row=drop_last_row,
        )
        df_missing_official = get_missing_official_users(
            df_official_user,
            df_standardized,
            drop_last_row=drop_last_row,
        )

    if df_standardized.empty:
        raise ValueError("Standardization produced an empty user table.")

    missing_cols = [c for c in STANDARDIZED_USER_COLUMNS if c not in df_standardized.columns]
    if missing_cols:
        raise ValueError(f"Standardized users missing required columns: {missing_cols}")

    org_inconsistencies = check_team_org_consistency(df_standardized)
    non_khmer_audit = audit_non_khmer_names(df_standardized, column="user_kh_name")

    return {
        "df_clean_raw": df_clean_raw,
        "df_official_user": df_official_user,
        "df_standardized_users": df_standardized,
        "df_missing_official": df_missing_official,
        "org_inconsistencies": org_inconsistencies,
        "non_khmer_audit": non_khmer_audit,
        "summary": {
            "raw_rows": len(df_clean_raw),
            "official_users": len(df_official_user),
            "standardized_users": len(df_standardized),
            "missing_official_users": len(df_missing_official),
            "org_inconsistency_teams": len(org_inconsistencies),
            "non_khmer_names": len(non_khmer_audit),
        },
    }


def run_relationship_generation(
    role: str | None,
    df_clean_raw: pd.DataFrame,
    df_standardized_users: pd.DataFrame,
    year: str = DEFAULT_EVALUATION_YEAR,
) -> dict:
    """Orchestrate relationship builders and validate generated master relationships."""
    assert_admin_role(role, "generate evaluation relationships")
    if df_clean_raw is None or df_clean_raw.empty:
        raise ValueError("Cleaned raw evaluation DataFrame is empty.")
    if df_standardized_users is None or df_standardized_users.empty:
        raise ValueError("Standardized users DataFrame is empty.")

    df_peer = build_standardized_relationship_dataframe(
        df_clean_raw,
        df_standardized_users,
        year=year,
    )
    df_supervisor = build_standardized_supervisor_dataframe_from_standard(
        df_standardized_users,
        year=year,
    )
    df_subordinate = build_standardized_subordinate_dataframe_from_standard(
        df_standardized_users,
        year=year,
    )
    df_master = combine_all_evaluation_relationships(
        df_peer=df_peer,
        df_supervisor=df_supervisor,
        df_subordinate=df_subordinate,
        df_standardized_users=df_standardized_users,
    )

    if df_master.empty:
        raise ValueError("Relationship generation produced zero evaluation relationships.")

    missing_cols = [c for c in EVALUATION_COLUMNS if c not in df_master.columns]
    if missing_cols:
        raise ValueError(f"Generated master relationships missing columns: {missing_cols}")

    valid_ids = set(df_standardized_users["user_id"].astype(str).str.strip())
    emp_ids = df_master["employee_user_id"].astype(str).str.strip()
    eval_ids = df_master["evaluator_user_id"].astype(str).str.strip()

    invalid_mask = (~emp_ids.isin(valid_ids)) | (~eval_ids.isin(valid_ids)) | (emp_ids == eval_ids)
    df_invalid = df_master.loc[invalid_mask].copy()
    dup_mask = df_master.duplicated(
        subset=["employee_user_id", "evaluator_user_id", "relationship_type"],
        keep=False,
    )
    df_duplicates = df_master.loc[dup_mask].copy()

    rel_counts = (
        df_master["relationship_type"].astype(str).value_counts().to_dict()
        if not df_master.empty
        else {}
    )
    return {
        "df_master_relationships": df_master,
        "df_duplicates": df_duplicates,
        "df_invalid_relationships": df_invalid,
        "relationship_counts": rel_counts,
        "summary": {
            "total_relationships": len(df_master),
            "peer_count": int(rel_counts.get("Peer", 0)),
            "supervisor_count": int(rel_counts.get("Supervisor", 0)),
            "subordinate_count": int(rel_counts.get("Subordinate", 0)),
            "duplicate_count": len(df_duplicates),
            "invalid_count": len(df_invalid),
        },
    }


def save_configure_checkpoints(
    role: str | None,
    df_standardized_users: pd.DataFrame,
    df_master_relationships: pd.DataFrame,
    checkpoint_dir: Path = CHECKPOINTS_DIR,
) -> dict[str, Path]:
    """Validate schemas/data integrity and save canonical Tab 1 checkpoints."""
    assert_admin_role(role, "save baseline checkpoints")
    if df_standardized_users is None or df_standardized_users.empty:
        raise ValueError("Cannot save checkpoints: standardized_users is empty.")
    if df_master_relationships is None or df_master_relationships.empty:
        raise ValueError("Cannot save checkpoints: master_relationships is empty.")

    missing_user_cols = [c for c in STANDARDIZED_USER_COLUMNS if c not in df_standardized_users.columns]
    if missing_user_cols:
        raise ValueError(f"standardized_users missing required columns: {missing_user_cols}")
    missing_master_cols = [c for c in EVALUATION_COLUMNS if c not in df_master_relationships.columns]
    if missing_master_cols:
        raise ValueError(f"master_relationships missing required columns: {missing_master_cols}")

    user_ids = df_standardized_users["user_id"].astype(str).str.strip()
    if (user_ids == "").any():
        raise ValueError("standardized_users contains blank user_id values.")
    if user_ids.duplicated().any():
        raise ValueError("standardized_users contains duplicate user_id values.")

    valid_ids = set(user_ids)
    emp_ids = df_master_relationships["employee_user_id"].astype(str).str.strip()
    eval_ids = df_master_relationships["evaluator_user_id"].astype(str).str.strip()
    if (~emp_ids.isin(valid_ids)).any() or (~eval_ids.isin(valid_ids)).any():
        raise ValueError("master_relationships contains employee or evaluator IDs missing from standardized_users.")
    if (emp_ids == eval_ids).any():
        raise ValueError("master_relationships contains self-evaluation rows.")

    return save_master_checkpoints(
        df_standardized_users=df_standardized_users,
        df_master_relationships=df_master_relationships,
        checkpoint_dir=checkpoint_dir,
    )


def _normalize_team_list(selected_teams: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in selected_teams:
        name = str(raw or "").strip()
        if not name or name.lower() == "nan" or name in seen:
            continue
        seen.add(name)
        cleaned.append(name)
    return cleaned


def plan_team_distribution(
    selected_teams: list[str],
    df_standardized_users: pd.DataFrame,
    df_master_relationships: pd.DataFrame,
    registry_path: Path = REGISTRY_JSON_FILE,
    reuse_existing: bool = False,
    extra_rows: int = TEMPLATE_EXTRA_ROWS,
) -> dict:
    """Compute a deterministic dry-run distribution plan with zero Drive/Sheets writes."""
    teams = _normalize_team_list(selected_teams)
    if not teams:
        raise ValueError("Select at least one valid team to plan distribution.")
    if df_standardized_users is None or df_standardized_users.empty:
        raise ValueError("Standardized users are required for distribution planning.")
    if df_master_relationships is None or df_master_relationships.empty:
        raise ValueError("Master relationships are required for distribution planning.")

    registry = load_spreadsheet_registry(registry_path)
    df_std = df_standardized_users.copy()
    df_std["team_clean"] = df_std["team"].astype(str).str.strip()
    df_std["user_id_clean"] = df_std["user_id"].astype(str).str.strip()
    df_rel = df_master_relationships.copy()
    df_rel["emp_clean"] = df_rel["employee_user_id"].astype(str).str.strip()

    plan_rows: list[dict[str, object]] = []
    new_count = 0
    reuse_count = 0
    overwrite_warning_count = 0
    total_members = 0
    total_evals = 0

    for team_name in teams:
        team_users = df_std[df_std["team_clean"] == team_name]
        team_ids = set(team_users["user_id_clean"])
        team_evals = df_rel[df_rel["emp_clean"].isin(team_ids)]

        existing_info = registry.get(team_name, {})
        existing_id = str(existing_info.get("spreadsheet_id", "")).strip()
        if existing_id and reuse_existing:
            action = "REUSE_AND_UPDATE"
            reuse_count += 1
        elif existing_id:
            action = "CREATE_REPLACEMENT_WARNING"
            overwrite_warning_count += 1
        else:
            action = "CREATE_NEW"
            new_count += 1

        member_count = len(team_users)
        eval_count = len(team_evals)
        total_members += member_count
        total_evals += eval_count

        plan_rows.append({
            "team_name": team_name,
            "target_title": f"{TEAM_SPREADSHEET_PREFIX}{team_name}",
            "action": action,
            "existing_spreadsheet_id": existing_id,
            "team_members": member_count,
            "master_evaluations": eval_count,
            "user_reference_rows": len(df_std),
            "extra_rows": int(extra_rows),
        })

    return {
        "plan_rows": plan_rows,
        "df_plan": pd.DataFrame(plan_rows),
        "summary": {
            "total_teams": len(plan_rows),
            "new_teams": new_count,
            "reused_teams": reuse_count,
            "existing_overwrite_warnings": overwrite_warning_count,
            "total_members": total_members,
            "total_evaluations": total_evals,
        },
    }


def _verify_distributed_team_sheet(
    gc: gspread.Client,
    spreadsheet_id: str,
    expected_members: int,
    expected_evals: int,
) -> dict[str, object]:
    sh = call_with_429_retry(gc.open_by_key, spreadsheet_id)
    titles = {ws.title for ws in sh.worksheets()}
    required = {"team_member", "master_evaluations", "user"}
    missing_tabs = sorted(required - titles)
    if missing_tabs:
        return {
            "passed": False,
            "reason": f"Missing required worksheet(s): {missing_tabs}",
        }

    ws_tm = sh.worksheet("team_member")
    ws_ev = sh.worksheet("master_evaluations")
    tm_vals = ws_tm.get_all_values()
    ev_vals = ws_ev.get_all_values()
    tm_nonempty = max(len([r for r in tm_vals[1:] if r and str(r[0]).strip()]), 0)
    ev_nonempty = max(len([r for r in ev_vals[1:] if r and str(r[0]).strip()]), 0)

    if tm_nonempty < expected_members or ev_nonempty < expected_evals:
        return {
            "passed": False,
            "reason": (
                f"Row count mismatch after distribution: team_member={tm_nonempty} (expected>={expected_members}), "
                f"master_evaluations={ev_nonempty} (expected>={expected_evals})"
            ),
        }

    return {"passed": True, "reason": ""}


def execute_protected_team_distribution(
    role: str | None,
    confirmed: bool,
    gc: gspread.Client,
    selected_teams: list[str],
    df_standardized_users: pd.DataFrame,
    df_master_relationships: pd.DataFrame,
    template_spreadsheet_id: str = TEMPLATE_SPREADSHEET_ID,
    registry_path: Path = REGISTRY_JSON_FILE,
    reuse_existing: bool = False,
    allow_overwrite_existing: bool = False,
    extra_rows: int = TEMPLATE_EXTRA_ROWS,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Execute Admin-confirmed team distribution with per-team progress & post-write verification."""
    assert_admin_role(role, "distribute team spreadsheets")
    if not confirmed:
        raise PermissionError(
            "Explicit administrator confirmation is required before distributing team spreadsheets."
        )

    plan = plan_team_distribution(
        selected_teams=selected_teams,
        df_standardized_users=df_standardized_users,
        df_master_relationships=df_master_relationships,
        registry_path=registry_path,
        reuse_existing=reuse_existing,
        extra_rows=extra_rows,
    )
    if plan["summary"]["existing_overwrite_warnings"] > 0 and not allow_overwrite_existing:
        existing_teams = [
            row["team_name"]
            for row in plan["plan_rows"]
            if row["action"] == "CREATE_REPLACEMENT_WARNING"
        ]
        raise PermissionError(
            f"Existing team spreadsheet(s) found for {existing_teams}. "
            "Enable reuse_existing or allow_overwrite_existing explicitly."
        )

    successful_teams: list[str] = []
    failed_teams: list[dict[str, str]] = []
    verification_failures: list[dict[str, str]] = []
    total = len(plan["plan_rows"])

    for idx, row in enumerate(plan["plan_rows"]):
        team_name = str(row["team_name"])
        try:
            succ, fails = split_evaluations_by_team_template(
                teams=[team_name],
                gc=gc,
                df_unique_standardized=df_standardized_users,
                df_master_relationships=df_master_relationships,
                template_spreadsheet_id=template_spreadsheet_id,
                registry_path=registry_path,
                reuse_existing=reuse_existing,
                extra_rows=extra_rows,
                return_failures=True,
            )
            if fails:
                failed_teams.extend(fails)
            elif team_name in succ:
                registry_now = load_spreadsheet_registry(registry_path)
                sid = str(registry_now.get(team_name, {}).get("spreadsheet_id", "")).strip()
                if not sid:
                    err_msg = "Team spreadsheet_id missing from registry after distribution."
                    verification_failures.append({"team_name": team_name, "error": err_msg})
                    failed_teams.append({"team_name": team_name, "error": err_msg})
                else:
                    ver = _verify_distributed_team_sheet(
                        gc=gc,
                        spreadsheet_id=sid,
                        expected_members=int(row["team_members"]),
                        expected_evals=int(row["master_evaluations"]),
                    )
                    if ver["passed"]:
                        successful_teams.append(team_name)
                    else:
                        verification_failures.append({"team_name": team_name, "error": str(ver["reason"])})
                        failed_teams.append({"team_name": team_name, "error": str(ver["reason"])})
        except Exception as exc:
            failed_teams.append({"team_name": team_name, "error": str(exc)})

        if progress_callback is not None:
            progress_callback(idx + 1, total, team_name)

    if not failed_teams:
        status = "SUCCESS"
    elif successful_teams:
        status = "PARTIAL_FAILURE"
    else:
        status = "FAILED"

    return {
        "status": status,
        "successful_teams": successful_teams,
        "failed_teams": failed_teams,
        "verification_failures": verification_failures,
        "registry": load_spreadsheet_registry(registry_path),
    }


def retry_failed_team_distribution(
    role: str | None,
    confirmed: bool,
    gc: gspread.Client,
    previous_distribution_result: dict,
    df_standardized_users: pd.DataFrame,
    df_master_relationships: pd.DataFrame,
    teams_to_retry: list[str] | None = None,
    template_spreadsheet_id: str = TEMPLATE_SPREADSHEET_ID,
    registry_path: Path = REGISTRY_JSON_FILE,
    reuse_existing: bool = True,
    allow_overwrite_existing: bool = False,
    extra_rows: int = TEMPLATE_EXTRA_ROWS,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Retry distribution strictly for failed teams; never re-run already succeeded teams."""
    assert_admin_role(role, "retry failed team distribution")
    if not confirmed:
        raise PermissionError(
            "Explicit administrator confirmation is required before retrying team distribution."
        )
    if not isinstance(previous_distribution_result, dict):
        raise ValueError("previous_distribution_result is required.")

    prior_succeeded = set(previous_distribution_result.get("successful_teams", []))
    prior_failed = [
        str(item.get("team_name", "")).strip()
        for item in previous_distribution_result.get("failed_teams", [])
        if str(item.get("team_name", "")).strip()
    ]
    if not prior_failed:
        raise ValueError("No failed teams exist to retry.")

    target_teams = _normalize_team_list(teams_to_retry) if teams_to_retry is not None else prior_failed
    if not target_teams:
        raise ValueError("No valid failed teams selected for retry.")

    invalid_already_ok = [t for t in target_teams if t in prior_succeeded]
    if invalid_already_ok:
        raise ValueError(
            f"Cannot retry team(s) that already succeeded: {invalid_already_ok}"
        )
    unknown_retry = [t for t in target_teams if t not in set(prior_failed)]
    if unknown_retry:
        raise ValueError(
            f"Team(s) not present in prior failed_teams list: {unknown_retry}"
        )

    return execute_protected_team_distribution(
        role=role,
        confirmed=True,
        gc=gc,
        selected_teams=target_teams,
        df_standardized_users=df_standardized_users,
        df_master_relationships=df_master_relationships,
        template_spreadsheet_id=template_spreadsheet_id,
        registry_path=registry_path,
        reuse_existing=reuse_existing,
        allow_overwrite_existing=allow_overwrite_existing,
        extra_rows=extra_rows,
        progress_callback=progress_callback,
    )
