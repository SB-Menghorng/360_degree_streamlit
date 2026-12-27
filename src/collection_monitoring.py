"""360-degree collection monitoring engine, local report writer, and gated Sheets publisher."""

from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any
from uuid import uuid4

import gspread
import pandas as pd

try:
    from tqdm.auto import tqdm
except ImportError:
    tqdm = None

from src.config import (
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    EVALUATION_COLUMNS,
    EXACT_SUPERVISOR_COUNT,
    MIN_PEER_COUNT,
    MIN_PEER_COUNT_MULTI_SUBORDINATE,
    MIN_PEER_COUNT_ONE_SUBORDINATE,
    MIN_SUBORDINATE_COUNT_IF_MANAGER,
    MONITORING_REPORTS_DIR,
    MONITORING_WORKSHEET_NAMES,
    NO_SUPERVISOR_TEAMS,
    REPORT_SPREADSHEET_ID,
    REPORT_WORKSHEET_NAMES,
    SPREADSHEET_CYCLES_FILE,
    TEAM_SPREADSHEET_PREFIX,
    now_phnom_penh,
)
from src.core.identifiers import (
    _CANONICAL_REL_TYPES as _CANONICAL_REL_TYPES,
)
from src.core.identifiers import (
    _REL_NORMALIZATION_MAP as _REL_NORMALIZATION_MAP,
)
from src.core.identifiers import (
    classify_employment_status,
    is_broken_formula_text,
    is_template_or_empty_evaluation_row,
    normalize_person_name,
    normalize_relationship_type,
    validate_employee_id,
    validate_name_against_roster,
)
from src.core.sheets_utils import (
    col_index_to_letter as _excel_col_letter,
)
from src.core.sheets_utils import (
    safe_non_overwriting_path as _safe_non_overwriting_path,
)
from src.sheets_client import (
    append_dataframe_to_worksheet,
    discover_team_spreadsheets,
    read_spreadsheet_tabs_with_retry,
    replace_worksheet_snapshot,
)
from src.team_member_sync import (
    TEAM_MEMBER_SYNC_COLUMNS,
    reconcile_team_roster,
    validate_team_member_headers,
)

MONITORING_METADATA_VERSION = 1
_SCAN_PARAM_INT_KEYS: tuple[str, ...] = (
    "min_peer_count",
    "min_peer_count_one_subordinate",
    "min_peer_count_multi_subordinate",
    "exact_supervisor_count",
    "min_subordinate_count_if_manager",
)
_SCAN_PARAM_REQUIRED_KEYS: tuple[str, ...] = (
    *_SCAN_PARAM_INT_KEYS,
    "auto_derive_subordinates",
    "no_supervisor_teams",
)


def validate_scan_params(raw_params: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate and normalize persisted scan_params threshold configuration."""
    if not isinstance(raw_params, dict):
        return None, ["scan_params must be a JSON object."]

    missing = [k for k in _SCAN_PARAM_REQUIRED_KEYS if k not in raw_params]
    if missing:
        return None, [f"scan_params missing required key(s): {', '.join(missing)}."]

    errors: list[str] = []
    normalized: dict[str, Any] = {}
    for key in _SCAN_PARAM_INT_KEYS:
        val = raw_params[key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            errors.append(f"scan_params.{key} must be a non-negative integer.")
        else:
            normalized[key] = int(val)

    auto_derive = raw_params["auto_derive_subordinates"]
    if not isinstance(auto_derive, bool):
        errors.append("scan_params.auto_derive_subordinates must be a boolean.")
    else:
        normalized["auto_derive_subordinates"] = auto_derive

    no_sup = raw_params["no_supervisor_teams"]
    if no_sup is None:
        normalized["no_supervisor_teams"] = None
    elif isinstance(no_sup, (list, tuple, set)) and all(isinstance(x, str) for x in no_sup):
        normalized["no_supervisor_teams"] = sorted({x.strip() for x in no_sup if x.strip()})
    else:
        errors.append("scan_params.no_supervisor_teams must be null or a list of team names.")

    if errors:
        return None, errors
    return normalized, []


def validate_global_direct_reports(raw_gdr: Any) -> tuple[dict[str, list[str]] | None, list[str]]:
    """Validate and normalize {supervisor_id: [subordinate_ids]} mapping."""
    if not isinstance(raw_gdr, dict):
        return None, ["global_direct_reports must be a JSON object."]

    errors: list[str] = []
    normalized: dict[str, list[str]] = {}
    for raw_sup, raw_subs in raw_gdr.items():
        if not isinstance(raw_sup, str) or not raw_sup.strip():
            errors.append("global_direct_reports contains an invalid supervisor ID key.")
            continue
        sup_id = raw_sup.strip()
        if not isinstance(raw_subs, (list, tuple, set)):
            errors.append(f"global_direct_reports['{sup_id}'] must be a list of member IDs.")
            continue
        clean_subs: set[str] = set()
        invalid_sub = False
        for item in raw_subs:
            if not isinstance(item, str) or not item.strip():
                errors.append(f"global_direct_reports['{sup_id}'] contains an invalid member ID.")
                invalid_sub = True
                break
            sub_id = item.strip()
            if sub_id != sup_id:
                clean_subs.add(sub_id)
        if not invalid_sub and clean_subs:
            normalized[sup_id] = sorted(clean_subs)

    if errors:
        return None, errors
    return normalized, []


PROJECT_TRACKER_COLUMNS = [
    "Evaluation Year",
    "Evaluation Round",
    "Team Name",
    "Spreadsheet ID",
    "Spreadsheet URL",
    "Discovery Status",
    "Access Status",
    "Worksheet Status",
    "Header Status",
    "Total Members",
    "Working Members",
    "Not Working Members",
    "Unknown Employment Status",
    "Members Not Started",
    "Members In Progress",
    "Completed Members",
    "Members With Issues",
    "Missing From Team Member",
    "Ready To Add",
    "Synchronization Issues",
    "Progress Percentage",
    "Progress Bar",
    "Team Progress Status",
    "Last Checked",
    "Issue Summary",
]

MEMBER_PROGRESS_COLUMNS = [
    "Evaluation Year",
    "Evaluation Round",
    "Team",
    "Employee ID",
    "Employee Name",
    "Employment Status",
    "Collection Status",
    "Exists In Team Member",
    "Exists In Master Evaluations",
    "Raw Row Count",
    "Valid Row Count",
    "Peer Count",
    "Supervisor Count",
    "Subordinate Count",
    "Peer Requirement Status",
    "Supervisor Requirement Status",
    "Subordinate Requirement Status",
    "Overall Member Status",
    "Issue Description",
]

ISSUE_DETAILS_COLUMNS = [
    "Evaluation Year",
    "Evaluation Round",
    "Issue ID",
    "Team",
    "Employee ID",
    "Issue Type",
    "Relationship Type",
    "Expected Value",
    "Actual Value",
    "Description",
    "Recommended Action",
    "Resolution Status",
]

SYNC_REPORT_COLUMNS = ["Evaluation Year", "Evaluation Round"] + TEAM_MEMBER_SYNC_COLUMNS

MONITORING_RUN_HISTORY_COLUMNS = [
    "Run ID",
    "Execution Timestamp",
    "Evaluation Year",
    "Evaluation Round",
    "Total Discovered Teams",
    "Successfully Inspected Teams",
    "Failed Teams",
    "Total Expected Working Members",
    "Completed Members",
    "In Progress Members",
    "Not Started Members",
    "Not Working Members",
    "Teams Completed",
    "Teams In Progress",
    "Teams Not Started",
    "Teams With Inspection Errors",
    "Synchronization Candidates",
    "Total Issues",
]


def resolve_member_requirements(
    direct_reports_count: int,
    min_peer_no_sub: int = MIN_PEER_COUNT,
    min_peer_one_sub: int = MIN_PEER_COUNT_ONE_SUBORDINATE,
    min_peer_multi_sub: int = MIN_PEER_COUNT_MULTI_SUBORDINATE,
    min_sub_if_multi: int = MIN_SUBORDINATE_COUNT_IF_MANAGER,
) -> tuple[int, int]:
    """Return (required_peers, required_subordinates) from global working direct_reports_count."""
    if direct_reports_count >= 2:
        return min_peer_multi_sub, min_sub_if_multi
    if direct_reports_count == 1:
        return min_peer_one_sub, 1
    return min_peer_no_sub, 0


def build_progress_bar_formula(row_number: int, pct_col_letter: str = "U") -> str:
    """Build a Google Sheets SPARKLINE progress bar formula referencing Progress Percentage."""
    ref = f"{pct_col_letter}{row_number}"
    return (
        f'=IF(ISNUMBER({ref}), SPARKLINE({ref}, '
        f'{{"charttype","bar";"max",1;"min",0;'
        f'"color1",IF({ref}>=1,"#16A34A",IF({ref}>=0.5,"#2563EB","#EA580C"))}}), "")'
    )


def load_spreadsheet_cycles(cycles_path: Path = SPREADSHEET_CYCLES_FILE) -> dict:
    """Load explicit spreadsheet-to-round verification config."""
    if not cycles_path.exists():
        return {}
    try:
        with cycles_path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except (json.JSONDecodeError, OSError) as error:
        raise RuntimeError(f"Could not load {cycles_path}: {error}") from error


def reconcile_discovered_with_registry(
    discovered_teams: list[dict[str, str]],
    registry: dict,
) -> dict:
    """Compare live-discovered Drive spreadsheets against config/team_spreadsheets.json."""
    reg_by_id = {
        str(info.get("spreadsheet_id", "")).strip(): team
        for team, info in registry.items()
        if str(info.get("spreadsheet_id", "")).strip()
    }
    disc_by_id = {d["spreadsheet_id"]: d for d in discovered_teams if d.get("spreadsheet_id")}

    title_counts: dict[str, list[str]] = {}
    for d in discovered_teams:
        title_counts.setdefault(d["spreadsheet_title"], []).append(d["spreadsheet_id"])

    duplicate_titles = {t: ids for t, ids in title_counts.items() if len(ids) > 1}
    unregistered = [d for d in discovered_teams if d["spreadsheet_id"] not in reg_by_id]
    missing_from_drive = [
        {"team_name": team, "spreadsheet_id": str(info.get("spreadsheet_id", ""))}
        for team, info in registry.items()
        if str(info.get("spreadsheet_id", "")).strip() not in disc_by_id
    ]

    return {
        "discovered": discovered_teams,
        "unregistered": unregistered,
        "missing_from_drive": missing_from_drive,
        "duplicate_titles": duplicate_titles,
        "reg_by_id": reg_by_id,
    }


def resolve_row_evaluation_round(
    row: dict,
    cycle_entry: dict | None,
) -> tuple[int | None, str | None]:
    """Resolve a row's evaluation_round strictly without title/data inference."""
    raw_round = ""
    for col in ("evaluation_round", "round"):
        if col in row and row[col] is not None and not (isinstance(row[col], float) and pd.isna(row[col])):
            candidate = str(row[col]).strip()
            if candidate:
                raw_round = candidate
                break

    if raw_round:
        if raw_round in ("1", "2"):
            return int(raw_round), None
        return None, "INVALID_EVALUATION_ROUND"

    if not cycle_entry or not bool(cycle_entry.get("verified", False)):
        return None, "UNVERIFIED_EVALUATION_ROUND"

    if bool(cycle_entry.get("contains_multiple_rounds", False)):
        return None, "AMBIGUOUS_MULTI_ROUND_RECORD"

    cfg_round = cycle_entry.get("evaluation_round")
    if cfg_round in (1, 2, "1", "2"):
        return int(cfg_round), None

    return None, "MISSING_EVALUATION_ROUND"


def _find_team_member_supervisor_columns(df_tm: pd.DataFrame | None) -> tuple[str | None, str | None]:
    """Return actual column labels matching user_id and user_supervisor_id (trimmed, case-insensitive)."""
    if df_tm is None or not isinstance(df_tm, pd.DataFrame):
        return None, None
    col_map = {str(c).strip().lower(): c for c in df_tm.columns}
    return col_map.get("user_id"), col_map.get("user_supervisor_id")


def _diagnose_incomplete_roster_teams(teams_data: list[dict]) -> list[str]:
    """Return human-readable reasons for any team_member sheet preventing global_roster_complete."""
    reasons: list[str] = []
    for team in teams_data:
        tname = str(team.get("team_name", "")).strip() or "(unnamed team)"
        access_st = team.get("access_status")
        tm_st = team.get("team_member_status")
        if access_st != "OK" or tm_st != "OK":
            reasons.append(f"{tname} (access={access_st}, team_member={tm_st})")
            continue
        uid_col, sup_col = _find_team_member_supervisor_columns(team.get("df_team_member"))
        missing_cols: list[str] = []
        if uid_col is None:
            missing_cols.append("user_id")
        if sup_col is None:
            missing_cols.append("user_supervisor_id")
        if missing_cols:
            reasons.append(f"{tname} (missing {', '.join(missing_cols)})")
    return reasons


def compute_global_direct_reports(
    teams_data: list[dict],
    working_ids: set[str] | None = None,
) -> tuple[dict[str, set[str]], bool]:
    """Aggregate direct reports across all accessible team_member tabs globally."""
    direct_reports: dict[str, set[str]] = {}
    all_accessible_and_valid = True

    for team in teams_data:
        if team.get("access_status") != "OK" or team.get("team_member_status") != "OK":
            all_accessible_and_valid = False
            continue

        df_tm = team.get("df_team_member")
        uid_col, sup_col = _find_team_member_supervisor_columns(df_tm)
        if df_tm is None or uid_col is None or sup_col is None:
            all_accessible_and_valid = False
            continue

        for row in df_tm.to_dict("records"):
            raw_uid = str(row.get(uid_col, "")).strip()
            if not raw_uid:
                continue
            member_id, m_issue = validate_employee_id(raw_uid)
            raw_sup = str(row.get(sup_col, "")).strip()
            if not raw_sup or member_id is None or m_issue is not None:
                continue
            if working_ids is not None and classify_employment_status(member_id, working_ids) != "WORKING":
                continue
            sup_id, s_issue = validate_employee_id(raw_sup)
            if sup_id is not None and s_issue is None and sup_id != member_id:
                direct_reports.setdefault(sup_id, set()).add(member_id)

    return direct_reports, all_accessible_and_valid


def compute_global_roster_names(
    teams_data: list[dict],
    fallback_names: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build {employee_id: official_name} across all accessible team_member tabs with optional fallback."""
    roster_names: dict[str, str] = {}
    if isinstance(fallback_names, dict):
        for raw_id, raw_name in fallback_names.items():
            norm_id, id_issue = validate_employee_id(str(raw_id or "").strip())
            key = norm_id if norm_id is not None and id_issue is None else str(raw_id or "").strip().upper()
            if not key or is_broken_formula_text(raw_name):
                continue
            clean_name = normalize_person_name(raw_name)
            if clean_name:
                roster_names[key] = clean_name

    for team in teams_data:
        if team.get("access_status") != "OK" or team.get("team_member_status") != "OK":
            continue
        df_tm = team.get("df_team_member")
        if df_tm is None or "user_id" not in df_tm.columns or "user_eng_name" not in df_tm.columns:
            continue
        for row in df_tm.to_dict("records"):
            raw_uid = str(row.get("user_id", "")).strip()
            if not raw_uid:
                continue
            member_id, m_issue = validate_employee_id(raw_uid)
            if member_id is None or m_issue is not None:
                continue
            raw_name = row.get("user_eng_name", "")
            if is_broken_formula_text(raw_name):
                continue
            clean_name = normalize_person_name(raw_name)
            if clean_name:
                roster_names[member_id] = clean_name

    return roster_names


def extract_direct_reports_from_users_df(
    df_users: pd.DataFrame | None,
    working_ids: set[str] | None = None,
) -> dict[str, set[str]]:
    """Extract {supervisor_id: {subordinate_ids}} from a users DataFrame (e.g. tab2_df_users)."""
    direct_reports: dict[str, set[str]] = {}
    if df_users is None or not isinstance(df_users, pd.DataFrame) or df_users.empty:
        return direct_reports
    if "user_id" not in df_users.columns or "user_supervisor_id" not in df_users.columns:
        return direct_reports

    for row in df_users.to_dict("records"):
        raw_uid = str(row.get("user_id", "")).strip()
        raw_sup = str(row.get("user_supervisor_id", "")).strip()
        if not raw_uid or not raw_sup:
            continue
        member_id, m_issue = validate_employee_id(raw_uid)
        if member_id is None or m_issue is not None:
            continue
        if working_ids is not None and classify_employment_status(member_id, working_ids) != "WORKING":
            continue
        sup_id, s_issue = validate_employee_id(raw_sup)
        if sup_id is not None and s_issue is None and sup_id != member_id:
            direct_reports.setdefault(sup_id, set()).add(member_id)

    return direct_reports


def fetch_team_spreadsheets_data(
    gc: gspread.Client,
    registry: dict,
    name_prefix: str = TEAM_SPREADSHEET_PREFIX,
    retry_until_success: bool = True,
    delay_seconds: float = 1.5,
    show_progress: bool = True,
) -> tuple[list[dict], dict]:
    """Read-only discovery + collection of team_member and master_evaluations across Drive."""
    discovered = discover_team_spreadsheets(
        gc,
        name_prefix=name_prefix,
        retry_forever=retry_until_success,
    )
    recon = reconcile_discovered_with_registry(discovered, registry)
    reg_by_id = recon["reg_by_id"]

    teams_data: list[dict] = []
    iterator = (
        tqdm(discovered, desc="Reading team spreadsheets")
        if show_progress and tqdm is not None
        else discovered
    )
    total_discovered = len(discovered)
    for idx, item in enumerate(iterator):
        sid = item["spreadsheet_id"]
        discovery_status = "REGISTERED" if sid in reg_by_id else "UNREGISTERED"
        record = {
            "team_name": item["team_name"],
            "spreadsheet_id": sid,
            "spreadsheet_url": item["spreadsheet_url"],
            "discovery_status": discovery_status,
            "access_status": "OK",
            "worksheet_status": "OK",
            "team_member_status": "OK",
            "master_evaluations_status": "OK",
            "df_team_member": pd.DataFrame(),
            "df_master_evaluations": pd.DataFrame(),
            "error_message": "",
        }
        try:
            tab_titles, tab_dfs = read_spreadsheet_tabs_with_retry(
                gc,
                sid,
                ("team_member", "master_evaluations"),
                retry_forever=retry_until_success,
            )
            missing_tabs = [
                t for t in ("team_member", "master_evaluations") if t not in tab_titles
            ]
            if missing_tabs:
                record["worksheet_status"] = "FAILED"
                if "team_member" not in tab_titles:
                    record["team_member_status"] = "MISSING"
                if "master_evaluations" not in tab_titles:
                    record["master_evaluations_status"] = "MISSING"
                record["error_message"] = f"Missing worksheets: {missing_tabs}"

            if "team_member" in tab_dfs:
                record["df_team_member"] = tab_dfs["team_member"]
            if "master_evaluations" in tab_dfs:
                record["df_master_evaluations"] = tab_dfs["master_evaluations"]
        except Exception as error:
            record["access_status"] = "FAILED"
            record["worksheet_status"] = "FAILED"
            record["team_member_status"] = "FAILED"
            record["master_evaluations_status"] = "FAILED"
            record["error_message"] = str(error)

        teams_data.append(record)
        if delay_seconds > 0 and idx < total_discovered - 1:
            time.sleep(delay_seconds)

    for missing in recon["missing_from_drive"]:
        sid = missing["spreadsheet_id"]
        teams_data.append({
            "team_name": missing["team_name"],
            "spreadsheet_id": sid,
            "spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{sid}" if sid else "",
            "discovery_status": "MISSING_IN_DRIVE",
            "access_status": "FAILED",
            "worksheet_status": "FAILED",
            "team_member_status": "FAILED",
            "master_evaluations_status": "FAILED",
            "df_team_member": pd.DataFrame(),
            "df_master_evaluations": pd.DataFrame(),
            "error_message": "Spreadsheet registered in team_spreadsheets.json but missing/trashed in Drive",
        })

    return teams_data, recon


def _build_issue(
    year: str,
    round_num: int,
    counter: list[int],
    team: str,
    employee_id: str,
    issue_type: str,
    relationship_type: str,
    expected_val: str,
    actual_val: str,
    description: str,
    action: str,
) -> dict[str, str | int]:
    counter[0] += 1
    return {
        "Evaluation Year": year,
        "Evaluation Round": str(round_num),
        "Issue ID": f"ISS-{counter[0]:05d}",
        "Team": team,
        "Employee ID": employee_id,
        "Issue Type": issue_type,
        "Relationship Type": relationship_type,
        "Expected Value": expected_val,
        "Actual Value": actual_val,
        "Description": description,
        "Recommended Action": action,
        "Resolution Status": "OPEN",
    }


def run_collection_monitoring(
    teams_data: list[dict],
    working_ids: set[str],
    spreadsheet_cycles: dict | None = None,
    evaluation_year: str = DEFAULT_EVALUATION_YEAR,
    evaluation_round: int = DEFAULT_EVALUATION_ROUND,
    min_peer_count: int = MIN_PEER_COUNT,
    min_peer_count_one_subordinate: int = MIN_PEER_COUNT_ONE_SUBORDINATE,
    min_peer_count_multi_subordinate: int = MIN_PEER_COUNT_MULTI_SUBORDINATE,
    exact_supervisor_count: int = EXACT_SUPERVISOR_COUNT,
    min_subordinate_count_if_manager: int = MIN_SUBORDINATE_COUNT_IF_MANAGER,
    auto_derive_subordinates: bool = True,
    no_supervisor_teams: set[str] | list[str] | tuple[str, ...] | None = None,
    now: datetime | None = None,
    extra_direct_reports: dict[str, set[str] | list[str]] | None = None,
    fallback_names: dict[str, str] | None = None,
) -> dict:
    """Run complete Round/Year collection monitoring and return all 5 report DataFrames."""
    if evaluation_round not in (1, 2):
        raise ValueError(f"evaluation_round must be 1 or 2; got {evaluation_round}")

    current = now or now_phnom_penh()
    run_id = f"MON_{current.strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:6].upper()}"
    exec_ts = current.strftime("%Y-%m-%dT%H:%M:%S")
    ts_slug = current.strftime("%Y%m%d_%H%M%S")
    cycles = spreadsheet_cycles or {}
    no_sup_set = {
        str(t).strip().lower()
        for t in (NO_SUPERVISOR_TEAMS if no_supervisor_teams is None else no_supervisor_teams)
        if str(t).strip()
    }

    issue_counter = [0]
    issue_rows: list[dict] = []
    tracker_rows: list[dict] = []
    member_rows: list[dict] = []
    sync_frames: list[pd.DataFrame] = []

    # 1. Pre-pass: check headers + compute global direct reports across all accessible teams
    for team in teams_data:
        df_tm = team.get("df_team_member", pd.DataFrame())
        df_me = team.get("df_master_evaluations", pd.DataFrame())

        tm_missing = validate_team_member_headers(df_tm) if team.get("team_member_status") == "OK" else []
        me_cols = {str(c).strip() for c in df_me.columns}
        me_missing = (
            [col for col in EVALUATION_COLUMNS if col not in me_cols]
            if team.get("master_evaluations_status") == "OK"
            else []
        )

        team["_tm_missing_headers"] = tm_missing
        team["_me_missing_headers"] = me_missing
        if tm_missing and team.get("team_member_status") == "OK":
            team["team_member_status"] = "INVALID_HEADER"
        if me_missing and team.get("master_evaluations_status") == "OK":
            team["master_evaluations_status"] = "INVALID_HEADER"

        if team.get("access_status") != "OK" or team.get("worksheet_status") != "OK" or me_missing:
            team["header_status"] = "FAILED" if (me_missing or team.get("access_status") != "OK" or team.get("worksheet_status") != "OK") else "OK"
        else:
            team["header_status"] = "OK"

    global_direct_reports, global_roster_complete = compute_global_direct_reports(
        teams_data,
        working_ids=working_ids,
    )
    incomplete_roster_reasons = _diagnose_incomplete_roster_teams(teams_data)
    if incomplete_roster_reasons:
        preview_reasons = ", ".join(incomplete_roster_reasons[:5])
        if len(incomplete_roster_reasons) > 5:
            preview_reasons += f" (+{len(incomplete_roster_reasons) - 5} more)"
        incomplete_roster_summary = f"Affected team_member sheet(s): {preview_reasons}."
    else:
        incomplete_roster_summary = ""
    clean_fallback_names: dict[str, str] = {}
    if isinstance(fallback_names, dict):
        for raw_id, raw_name in fallback_names.items():
            norm_id, id_issue = validate_employee_id(str(raw_id or "").strip())
            key = norm_id if norm_id is not None and id_issue is None else str(raw_id or "").strip().upper()
            if key and not is_broken_formula_text(raw_name):
                clean_name = normalize_person_name(raw_name)
                if clean_name:
                    clean_fallback_names[key] = clean_name
    global_roster_names = compute_global_roster_names(
        teams_data,
        fallback_names=clean_fallback_names or None,
    )
    if isinstance(extra_direct_reports, dict):
        for raw_sup, raw_subs in extra_direct_reports.items():
            sup_id, s_issue = validate_employee_id(str(raw_sup or "").strip())
            if sup_id is None or s_issue is not None or not raw_subs:
                continue
            for raw_sub in raw_subs:
                member_id, m_issue = validate_employee_id(str(raw_sub or "").strip())
                if member_id is None or m_issue is not None or member_id == sup_id:
                    continue
                if working_ids is not None and classify_employment_status(member_id, working_ids) != "WORKING":
                    continue
                global_direct_reports.setdefault(sup_id, set()).add(member_id)

    # 2. Evaluate each discovered/registered team
    total_working_members = 0
    total_completed_members = 0
    total_in_progress_members = 0
    total_not_started_members = 0
    total_not_working_members = 0
    teams_completed = 0
    teams_in_progress = 0
    teams_not_started = 0
    teams_with_inspection_errors = 0
    successfully_inspected_teams = 0

    for team in teams_data:
        team_name = str(team["team_name"]).strip()
        sid = str(team.get("spreadsheet_id", "")).strip()
        surl = str(team.get("spreadsheet_url", "")).strip()
        discovery_status = team.get("discovery_status", "REGISTERED")
        access_status = team.get("access_status", "OK")
        worksheet_status = team.get("worksheet_status", "OK")
        header_status = team.get("header_status", "OK")
        cycle_entry = cycles.get(sid)

        if discovery_status == "UNREGISTERED":
            issue_rows.append(
                _build_issue(
                    evaluation_year, evaluation_round, issue_counter, team_name, "",
                    "UNREGISTERED_TEAM_SPREADSHEET", "", "Registered in team_spreadsheets.json",
                    sid, f"Discovered team spreadsheet '{team_name}' is missing from registry.",
                    "Review and approve adding spreadsheet to config/team_spreadsheets.json.",
                )
            )

        if access_status != "OK" or worksheet_status != "OK" or team["_me_missing_headers"]:
            teams_with_inspection_errors += 1
            if access_status != "OK":
                issue_type = "INACCESSIBLE_SPREADSHEET"
                desc = team.get("error_message") or "Spreadsheet cannot be opened."
                action = "Verify Drive permissions and spreadsheet ID."
            else:
                issue_type = "INVALID_HEADER"
                desc = f"Missing required master_evaluations columns: {team['_me_missing_headers']} | {team.get('error_message', '')}".strip(" |")
                action = "Restore required columns in team spreadsheet."
            issue_rows.append(
                _build_issue(
                    evaluation_year, evaluation_round, issue_counter, team_name, "",
                    issue_type, "", "Valid accessible worksheet & headers",
                    desc, desc, action,
                )
            )
            tracker_rows.append({
                "Evaluation Year": evaluation_year,
                "Evaluation Round": str(evaluation_round),
                "Team Name": team_name,
                "Spreadsheet ID": sid,
                "Spreadsheet URL": surl,
                "Discovery Status": discovery_status,
                "Access Status": access_status,
                "Worksheet Status": worksheet_status,
                "Header Status": header_status,
                "Total Members": "0",
                "Working Members": "0",
                "Not Working Members": "0",
                "Unknown Employment Status": "0",
                "Members Not Started": "0",
                "Members In Progress": "0",
                "Completed Members": "0",
                "Members With Issues": "0",
                "Missing From Team Member": "0",
                "Ready To Add": "0",
                "Synchronization Issues": "0",
                "Progress Percentage": "N/A",
                "Team Progress Status": "INSPECTION_FAILED",
                "Last Checked": exec_ts,
                "Issue Summary": desc,
            })
            continue

        successfully_inspected_teams += 1
        df_tm = team.get("df_team_member", pd.DataFrame()).copy()
        df_me = team.get("df_master_evaluations", pd.DataFrame()).copy()

        # Cycle-independent Team_Member_Sync
        sync_res = reconcile_team_roster(
            team_name=team_name,
            spreadsheet_id=sid,
            df_team_member=df_tm,
            df_master_evaluations=df_me,
            working_ids=working_ids,
        )
        if not sync_res["sync_candidates_df"].empty:
            sync_df_with_cycle = sync_res["sync_candidates_df"].copy()
            sync_df_with_cycle.insert(0, "Evaluation Round", str(evaluation_round))
            sync_df_with_cycle.insert(0, "Evaluation Year", evaluation_year)
            sync_frames.append(sync_df_with_cycle[SYNC_REPORT_COLUMNS])

        for dup_id in sync_res["duplicate_roster_ids"]:
            issue_rows.append(
                _build_issue(
                    evaluation_year, evaluation_round, issue_counter, team_name, dup_id,
                    "DUPLICATE_ROSTER_ID", "", "1 roster row", "Duplicate in team_member",
                    f"Employee '{dup_id}' appears multiple times in team_member.",
                    "Remove duplicate row in team_member.",
                )
            )
        roster_issue_codes_by_emp: dict[str, list[str]] = {}
        for broken_item in sync_res.get("broken_roster_names", []):
            b_emp_id = broken_item["employee_id"]
            b_actual = broken_item["actual_value"]
            b_expected = clean_fallback_names.get(b_emp_id, "") or "Valid employee name"
            roster_issue_codes_by_emp.setdefault(b_emp_id, []).append("BROKEN_ROSTER_NAME")
            issue_rows.append(
                _build_issue(
                    evaluation_year, evaluation_round, issue_counter, team_name, b_emp_id,
                    "BROKEN_ROSTER_NAME", "", b_expected, b_actual,
                    f"Broken formula/error text {b_actual!r} in team_member user_eng_name for '{b_emp_id}'.",
                    "Restore the employee's official name in team_member.",
                )
            )
        for blank_emp_id in sync_res.get("blank_roster_names", []):
            b_expected = clean_fallback_names.get(blank_emp_id, "") or "Valid employee name"
            roster_issue_codes_by_emp.setdefault(blank_emp_id, []).append("BLANK_ROSTER_NAME")
            issue_rows.append(
                _build_issue(
                    evaluation_year, evaluation_round, issue_counter, team_name, blank_emp_id,
                    "BLANK_ROSTER_NAME", "", b_expected, "(blank)",
                    f"Blank user_eng_name in team_member for '{blank_emp_id}'.",
                    "Fill in the employee's official name in team_member.",
                )
            )
        for dup_name_info in sync_res.get("duplicate_roster_names", []):
            dup_ids = dup_name_info["employee_ids"]
            disp_name = dup_name_info["display_name"]
            ids_str = ", ".join(dup_ids)
            for dup_emp_id in dup_ids:
                roster_issue_codes_by_emp.setdefault(dup_emp_id, []).append("DUPLICATE_ROSTER_NAME")
            issue_rows.append(
                _build_issue(
                    evaluation_year, evaluation_round, issue_counter, team_name, dup_ids[0],
                    "DUPLICATE_ROSTER_NAME", "", "Unique person per roster name", f"{disp_name} ({ids_str})",
                    f"Name '{disp_name}' appears on multiple team_member IDs: {ids_str}.",
                    "Verify whether these are duplicate entries or distinct employees sharing a name.",
                )
            )
        for hdr_issue in sync_res["header_issues"]:
            issue_rows.append(
                _build_issue(
                    evaluation_year, evaluation_round, issue_counter, team_name, "",
                    "INVALID_HEADER", "", "Standard team_member headers", hdr_issue,
                    hdr_issue, "Restore missing team_member header columns before syncing.",
                )
            )
        _, tm_sup_col = _find_team_member_supervisor_columns(df_tm)
        if team.get("team_member_status") == "OK" and tm_sup_col is None:
            issue_rows.append(
                _build_issue(
                    evaluation_year, evaluation_round, issue_counter, team_name, "",
                    "INVALID_HEADER", "", "user_supervisor_id column in team_member",
                    "Missing user_supervisor_id",
                    f"team_member worksheet for '{team_name}' is missing the 'user_supervisor_id' column, preventing global subordinate verification.",
                    "Add or restore the 'user_supervisor_id' header column in team_member.",
                )
            )

        # Log Team_Member_Sync issues for missing/problematic roster members
        if not sync_res["sync_candidates_df"].empty:
            for srow in sync_res["sync_candidates_df"].to_dict("records"):
                st = srow["Synchronization Status"]
                emp_id = srow["Employee ID"]
                if st == "READY_TO_ADD":
                    issue_rows.append(
                        _build_issue(
                            evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                            "MISSING_FROM_TEAM_MEMBER", "", "Present in team_member",
                            "Missing from team_member",
                            f"Working employee '{emp_id}' appears in master_evaluations but is missing from team_member.",
                            "Approve synchronization to add missing working member to team_member.",
                        )
                    )
                elif st == "MISSING_MEMBER_INFORMATION":
                    issue_rows.append(
                        _build_issue(
                            evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                            "MISSING_MEMBER_INFORMATION", "", "Complete profile fields",
                            srow["Missing Required Fields"],
                            srow["Review Notes"],
                            "Fill missing employee fields in team spreadsheet.",
                        )
                    )
                elif st == "REVIEW_REQUIRED":
                    issue_rows.append(
                        _build_issue(
                            evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                            "TEAM_MEMBERSHIP_UNRESOLVED", "", team_name,
                            srow["Review Notes"], srow["Review Notes"],
                            "Verify which operational team owns this employee.",
                        )
                    )

        # Build local team_member name lookup & normalize master_evaluations strictly for (evaluation_year, evaluation_round)
        team_local_roster_names: dict[str, str] = {}
        if "user_id" in df_tm.columns and "user_eng_name" in df_tm.columns:
            for tm_row in df_tm.to_dict("records"):
                raw_tm_uid = str(tm_row.get("user_id", "")).strip()
                if not raw_tm_uid:
                    continue
                tm_uid, tm_uid_err = validate_employee_id(raw_tm_uid)
                if tm_uid is None or tm_uid_err is not None:
                    continue
                raw_tm_name = tm_row.get("user_eng_name", "")
                if not is_broken_formula_text(raw_tm_name):
                    clean_tm_name = normalize_person_name(raw_tm_name)
                    if clean_tm_name:
                        team_local_roster_names[tm_uid] = clean_tm_name

        df_me.columns = [str(c).strip() for c in df_me.columns]
        raw_rows_by_emp: dict[str, int] = {}
        valid_rows_by_emp: dict[str, list[dict]] = {}
        invalid_issue_emps: set[str] = set()
        for b_emp_id, codes in roster_issue_codes_by_emp.items():
            if any(c in ("BROKEN_ROSTER_NAME", "BLANK_ROSTER_NAME") for c in codes):
                invalid_issue_emps.add(b_emp_id)
        member_eval_name_issues: dict[str, set[str]] = {}
        seen_name_issues: set[tuple[str, str, str, str]] = set()
        seen_pair_rels: dict[tuple[str, str], str] = {}
        seen_pair_conflicts: set[tuple[str, str, str]] = set()
        seen_5tuple: dict[tuple[str, int, str, str, str], dict[str, Any]] = {}
        unverified_round_logged = False

        for data_row_idx, row in enumerate(df_me.to_dict("records"), start=1):
            if is_template_or_empty_evaluation_row(row):
                continue

            raw_emp = str(row.get("employee_user_id", "")).strip()
            emp_id, emp_issue = validate_employee_id(raw_emp)
            emp_key = emp_id if emp_id is not None else raw_emp

            # Check year & round strictly BEFORE counting
            row_year = str(row.get("year", "")).strip()
            if not row_year:
                invalid_issue_emps.add(emp_key)
                raw_rows_by_emp[emp_key] = raw_rows_by_emp.get(emp_key, 0) + 1
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        "MISSING_EVALUATION_YEAR", "", evaluation_year, "(blank)",
                        "Relationship row is missing evaluation year.",
                        f"Set year='{evaluation_year}' if row belongs to current cycle.",
                    )
                )
                continue
            if row_year != evaluation_year:
                continue  # Belongs to a different evaluation year; preserve untouched, do not count

            row_round, round_issue = resolve_row_evaluation_round(row, cycle_entry)
            if round_issue is not None:
                if round_issue == "UNVERIFIED_EVALUATION_ROUND":
                    if not unverified_round_logged:
                        unverified_round_logged = True
                        issue_rows.append(
                            _build_issue(
                                evaluation_year, evaluation_round, issue_counter, team_name, "",
                                "UNVERIFIED_EVALUATION_ROUND", "",
                                f"Verified Round {evaluation_round} or row evaluation_round",
                                "verified=false",
                                f"Team '{team_name}' spreadsheet round is unverified; rows without row-level evaluation_round are excluded from Round {evaluation_round}.",
                                "Verify spreadsheet round in config/spreadsheet_cycles.json or add evaluation_round column.",
                            )
                        )
                    invalid_issue_emps.add(emp_key)
                    raw_rows_by_emp[emp_key] = raw_rows_by_emp.get(emp_key, 0) + 1
                else:
                    invalid_issue_emps.add(emp_key)
                    raw_rows_by_emp[emp_key] = raw_rows_by_emp.get(emp_key, 0) + 1
                    issue_rows.append(
                        _build_issue(
                            evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                            round_issue, "", str(evaluation_round),
                            str(row.get("evaluation_round", row.get("round", ""))),
                            f"Row excluded due to round verification issue ({round_issue}).",
                            "Provide valid explicit evaluation_round (1 or 2).",
                        )
                    )
                continue

            if row_round != evaluation_round:
                continue  # Belongs to the other round (e.g. Round 1); never count toward Round 2!

            raw_rows_by_emp[emp_key] = raw_rows_by_emp.get(emp_key, 0) + 1

            # Employee ID check
            if emp_issue is not None or emp_id is None:
                invalid_issue_emps.add(emp_key)
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        "INVALID_EMPLOYEE", "", "Valid Account ID", raw_emp,
                        f"Malformed or blank employee_user_id ({emp_issue}).",
                        "Correct employee_user_id in master_evaluations.",
                    )
                )
                continue

            # Status check (strict ACTIVE only)
            raw_status = str(row.get("status", "")).strip()
            upper_status = raw_status.upper()
            if upper_status == "INACTIVE":
                continue
            if upper_status != "ACTIVE":
                invalid_issue_emps.add(emp_key)
                iss_type = "MISSING_RELATIONSHIP_STATUS" if not raw_status else "UNKNOWN_RELATIONSHIP_STATUS"
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        iss_type, "", "ACTIVE", raw_status or "(blank)",
                        f"Relationship row has non-ACTIVE status {raw_status!r} and is excluded from completion.",
                        "Set status='ACTIVE' for valid active evaluations.",
                    )
                )
                continue

            # Relationship normalization
            canon_rel, was_norm, orig_rel = normalize_relationship_type(row.get("relationship_type"))
            if canon_rel is None:
                invalid_issue_emps.add(emp_key)
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        "UNKNOWN_RELATIONSHIP_TYPE", orig_rel,
                        "Peer | Supervisor | Subordinate", orig_rel or "(blank)",
                        f"Unrecognized relationship_type {orig_rel!r}.",
                        "Fix relationship_type to Peer, Supervisor, or Subordinate.",
                    )
                )
                continue

            if was_norm:
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        "NORMALIZED_RELATIONSHIP_TYPE", canon_rel, canon_rel, orig_rel,
                        f"Normalized spelling variant {orig_rel!r} -> {canon_rel!r}.",
                        "Standardize spelling in master_evaluations.",
                    )
                )

            # Employee name check against team_member roster
            expected_emp_name = team_local_roster_names.get(emp_id) or global_roster_names.get(emp_id, "")
            emp_name_issue, norm_emp_actual, norm_emp_expected = validate_name_against_roster(
                row.get("employee_name", ""),
                expected_emp_name,
            )
            if emp_name_issue is not None:
                if emp_name_issue == "BROKEN_NAME":
                    iss_type = "BROKEN_EMPLOYEE_NAME"
                    invalid_issue_emps.add(emp_key)
                    exp_disp = norm_emp_expected or f"Valid name for {emp_id}"
                    act_disp = norm_emp_actual
                    desc = f"Broken formula/error text {act_disp!r} in master_evaluations employee_name for '{emp_id}'."
                    act_msg = "Restore the employee's official name from team_member."
                elif emp_name_issue == "BLANK_NAME":
                    iss_type = "BLANK_EMPLOYEE_NAME"
                    invalid_issue_emps.add(emp_key)
                    exp_disp = norm_emp_expected or f"Valid name for {emp_id}"
                    act_disp = "(blank)"
                    desc = f"Blank employee_name in master_evaluations for '{emp_id}'."
                    act_msg = "Fill in the employee's official name from team_member."
                else:
                    iss_type = "EMPLOYEE_NAME_MISMATCH"
                    exp_disp = norm_emp_expected
                    act_disp = norm_emp_actual
                    desc = f"employee_name {act_disp!r} does not match team_member name {exp_disp!r}."
                    act_msg = "Update employee_name in master_evaluations to match team_member."
                member_eval_name_issues.setdefault(emp_key, set()).add(iss_type)
                dedup_sig = (emp_key, "", iss_type, act_disp)
                if dedup_sig not in seen_name_issues:
                    seen_name_issues.add(dedup_sig)
                    issue_rows.append(
                        _build_issue(
                            evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                            iss_type, canon_rel, exp_disp, act_disp, desc, act_msg,
                        )
                    )

            # Evaluator ID check (global Account Excel)
            raw_eval = str(row.get("evaluator_user_id", "")).strip()
            eval_id, eval_issue = validate_employee_id(raw_eval)
            if eval_issue is not None or eval_id is None:
                invalid_issue_emps.add(emp_key)
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        "INVALID_EVALUATOR", canon_rel, "Valid WORKING Account ID", raw_eval,
                        f"Invalid or malformed evaluator_user_id ({eval_issue}).",
                        "Replace with a valid working employee ID.",
                    )
                )
                continue

            if eval_id == emp_id:
                invalid_issue_emps.add(emp_key)
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        "SELF_EVALUATION", canon_rel, "evaluator_user_id != employee_user_id", eval_id,
                        "Self-evaluation is not permitted.",
                        "Remove or replace self-evaluation row.",
                    )
                )
                continue

            eval_emp_status = classify_employment_status(eval_id, working_ids)
            if eval_emp_status == "NOT_WORKING":
                invalid_issue_emps.add(emp_key)
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        "NOT_WORKING_EVALUATOR", canon_rel, "WORKING Account ID", eval_id,
                        f"Evaluator '{eval_id}' is not in the authoritative working Account Excel.",
                        "Replace inactive evaluator with an active working employee.",
                    )
                )
                continue

            # 5-tuple duplicate check (strictly year, round, employee_id, evaluator_id, relationship_type)
            dup_key = (row_year, row_round, emp_id, eval_id, canon_rel)
            first_match = seen_5tuple.get(dup_key)
            if first_match is not None:
                invalid_issue_emps.add(emp_key)
                cur_emp_name = normalize_person_name(row.get("employee_name", ""))
                cur_eval_name = normalize_person_name(row.get("evaluator_name", ""))
                name_diff_cols: list[str] = []
                if cur_emp_name.casefold() != first_match["emp_name"].casefold():
                    name_diff_cols.append("employee_name")
                if cur_eval_name.casefold() != first_match["eval_name"].casefold():
                    name_diff_cols.append("evaluator_name")
                desc = (
                    f"Duplicate relationship ({row_year} R{row_round}: {emp_id}->{eval_id}, {canon_rel}) "
                    f"at data row #{data_row_idx}, matching earlier data row #{first_match['data_row_idx']}."
                )
                rec_action = "Remove duplicate row in master_evaluations."
                if name_diff_cols:
                    diff_label = " and ".join(name_diff_cols)
                    desc += f" Warning: {diff_label} differs between these rows (IDs are identical)."
                    rec_action = (
                        f"Verify {diff_label} and IDs between data rows #{first_match['data_row_idx']} "
                        f"and #{data_row_idx} before deleting; fix the wrong ID or remove the duplicate row."
                    )
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                        "DUPLICATE_RELATIONSHIP", canon_rel, "Unique relationship",
                        f"{emp_id}->{eval_id} ({canon_rel}, {row_year} R{row_round})",
                        desc,
                        rec_action,
                    )
                )
                continue

            seen_5tuple[dup_key] = {
                "data_row_idx": data_row_idx,
                "emp_name": normalize_person_name(row.get("employee_name", "")),
                "eval_name": normalize_person_name(row.get("evaluator_name", "")),
            }

            # Cross-role duplicate check: same (employee_id, evaluator_id) under multiple relationship types
            pair_key = (emp_id, eval_id)
            prev_rel = seen_pair_rels.get(pair_key)
            if prev_rel is None:
                seen_pair_rels[pair_key] = canon_rel
            elif prev_rel != canon_rel:
                conflict_sig = (emp_id, eval_id, canon_rel)
                if conflict_sig not in seen_pair_conflicts:
                    seen_pair_conflicts.add(conflict_sig)
                    member_eval_name_issues.setdefault(emp_key, set()).add("DUPLICATE_EVALUATOR_PAIR")
                    issue_rows.append(
                        _build_issue(
                            evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                            "DUPLICATE_EVALUATOR_PAIR", canon_rel,
                            f"Single relationship role ({prev_rel})",
                            f"{emp_id}->{eval_id} ({prev_rel} & {canon_rel})",
                            f"Evaluator '{eval_id}' appears multiple times for '{emp_id}' under different roles ({prev_rel} and {canon_rel}).",
                            "Verify evaluator's true relationship role and remove duplicate entry.",
                        )
                    )

            # Evaluator name check against global team_member roster
            expected_eval_name = global_roster_names.get(eval_id, "")
            eval_name_issue, norm_eval_actual, norm_eval_expected = validate_name_against_roster(
                row.get("evaluator_name", ""),
                expected_eval_name,
            )
            if eval_name_issue is not None:
                if eval_name_issue == "BROKEN_NAME":
                    iss_type = "BROKEN_EVALUATOR_NAME"
                    invalid_issue_emps.add(emp_key)
                    exp_disp = norm_eval_expected or f"Valid name for {eval_id}"
                    act_disp = norm_eval_actual
                    desc = f"Broken formula/error text {act_disp!r} in evaluator_name for evaluator '{eval_id}'."
                    act_msg = "Restore the evaluator's official name from team_member."
                elif eval_name_issue == "BLANK_NAME":
                    iss_type = "BLANK_EVALUATOR_NAME"
                    invalid_issue_emps.add(emp_key)
                    exp_disp = norm_eval_expected or f"Valid name for {eval_id}"
                    act_disp = "(blank)"
                    desc = f"Blank evaluator_name in master_evaluations for evaluator '{eval_id}'."
                    act_msg = "Fill in the evaluator's official name from team_member."
                else:
                    iss_type = "EVALUATOR_NAME_MISMATCH"
                    exp_disp = norm_eval_expected
                    act_disp = norm_eval_actual
                    desc = f"evaluator_name {act_disp!r} for '{eval_id}' does not match team_member name {exp_disp!r}."
                    act_msg = "Update evaluator_name in master_evaluations to match team_member."
                member_eval_name_issues.setdefault(emp_key, set()).add(iss_type)
                dedup_sig = (emp_key, eval_id, iss_type, act_disp)
                if dedup_sig not in seen_name_issues:
                    seen_name_issues.add(dedup_sig)
                    issue_rows.append(
                        _build_issue(
                            evaluation_year, evaluation_round, issue_counter, team_name, emp_key,
                            iss_type, canon_rel, exp_disp, act_disp, desc, act_msg,
                        )
                    )

            valid_rows_by_emp.setdefault(emp_key, []).append({
                "evaluator_user_id": eval_id,
                "relationship_type": canon_rel,
                "original_relationship_type": orig_rel,
            })

        # Evaluate expected team members
        team_working = 0
        team_not_working = 0
        team_unknown = 0
        team_not_started = 0
        team_in_progress = 0
        team_completed = 0
        team_members_with_issues = 0

        for m in sync_res["expected_members"]:
            emp_id = m["employee_id"]
            emp_name = m["employee_name"]
            emp_status = m["employment_status"]
            in_tm = m["exists_in_team_member"]
            in_me = m["exists_in_master_evaluations"]
            roster_sup_id = m["user_supervisor_id"]

            raw_count = raw_rows_by_emp.get(emp_id, 0)
            valid_list = valid_rows_by_emp.get(emp_id, [])
            valid_count = len(valid_list)
            peer_count = sum(1 for r in valid_list if r["relationship_type"] == "Peer")
            sup_eval_ids = [r["evaluator_user_id"] for r in valid_list if r["relationship_type"] == "Supervisor"]
            sup_count = len(sup_eval_ids)
            sub_eval_ids = [r["evaluator_user_id"] for r in valid_list if r["relationship_type"] == "Subordinate"]
            sub_count = len(sub_eval_ids)

            member_issues: list[str] = list(roster_issue_codes_by_emp.get(emp_id, []))
            for eval_iss in sorted(member_eval_name_issues.get(emp_id, set())):
                if eval_iss not in member_issues:
                    member_issues.append(eval_iss)

            if emp_status == "NOT_WORKING":
                team_not_working += 1
                total_not_working_members += 1
                peer_req = "N/A"
                sup_req = "N/A"
                sub_req = "N/A"
                collection_status = "NOT_APPLICABLE"
                overall_status = "NOT_APPLICABLE"
                member_issues.append("NOT_WORKING_EMPLOYEE")
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                        "NOT_WORKING_EMPLOYEE", "", "In Account Excel", "Absent",
                        f"Employee '{emp_id}' is not in Account Excel; excluded from active requirements.",
                        "Preserve historical records; exclude from active completion.",
                    )
                )
            elif emp_status == "UNKNOWN":
                team_unknown += 1
                team_members_with_issues += 1
                peer_req = "UNRESOLVED"
                sup_req = "UNRESOLVED"
                sub_req = "UNRESOLVED"
                collection_status = "IN_PROGRESS" if raw_count > 0 else "NOT_STARTED"
                overall_status = "IN_PROGRESS" if raw_count > 0 else "NOT_STARTED"
                member_issues.append("UNKNOWN_EMPLOYMENT_STATUS")
                issue_rows.append(
                    _build_issue(
                        evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                        "UNKNOWN_EMPLOYMENT_STATUS", "", "Valid Account ID", emp_id,
                        f"Employee ID '{emp_id}' could not be verified reliably.",
                        "Fix malformed or ambiguous employee ID.",
                    )
                )
            else:
                # WORKING member
                team_working += 1
                total_working_members += 1

                direct_reports = global_direct_reports.get(emp_id, set())
                direct_reports_count = len(direct_reports)
                effective_direct_reports_count = len(direct_reports | set(sub_eval_ids))
                required_peers, required_subs = resolve_member_requirements(
                    effective_direct_reports_count,
                    min_peer_no_sub=min_peer_count,
                    min_peer_one_sub=min_peer_count_one_subordinate,
                    min_peer_multi_sub=min_peer_count_multi_subordinate,
                    min_sub_if_multi=min_subordinate_count_if_manager,
                )

                effective_sub_count = (
                    len(set(sub_eval_ids) | direct_reports)
                    if auto_derive_subordinates
                    else sub_count
                )

                if raw_count == 0:
                    team_not_started += 1
                    total_not_started_members += 1
                    team_members_with_issues += 1
                    peer_req = "FAIL"
                    exempt_sup = team_name.strip().lower() in no_sup_set
                    sup_req = "N/A (PASS)" if exempt_sup else "FAIL"
                    if auto_derive_subordinates:
                        if direct_reports_count > 0:
                            sub_req = "PASS"
                        elif global_roster_complete:
                            sub_req = "N/A (PASS)"
                        else:
                            sub_req = "UNRESOLVED"
                    elif required_subs > 0:
                        sub_req = "FAIL"
                    elif global_roster_complete:
                        sub_req = "N/A (PASS)"
                    else:
                        sub_req = "UNRESOLVED"
                    sub_count = effective_sub_count
                    collection_status = "NOT_STARTED"
                    overall_status = "NOT_STARTED"
                    member_issues.append("NO_RELATIONSHIPS")
                    expected_summary = f">={required_peers} Peer(s), 1 Supervisor"
                    if required_subs > 0 and not auto_derive_subordinates:
                        expected_summary += f", >={required_subs} Subordinate(s)"
                    issue_rows.append(
                        _build_issue(
                            evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                            "NO_RELATIONSHIPS", "", expected_summary, "0 rows",
                            f"Working employee '{emp_id}' has 0 relationship rows for {evaluation_year} Round {evaluation_round}.",
                            "Team must enter evaluation relationships in master_evaluations.",
                        )
                    )
                else:
                    # Peer check (3-tier threshold by global working direct_reports_count)
                    if peer_count >= required_peers:
                        peer_req = "PASS"
                    else:
                        peer_req = "FAIL"
                        member_issues.append("INSUFFICIENT_PEERS")
                        issue_rows.append(
                            _build_issue(
                                evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                                "INSUFFICIENT_PEERS", "Peer", f">={required_peers}", str(peer_count),
                                f"Only {peer_count} valid Peer relationships (minimum {required_peers} for {effective_direct_reports_count} direct report(s)).",
                                f"Add {required_peers - peer_count} valid Peer evaluation(s).",
                            )
                        )

                    # Supervisor check (exempt configured top-level teams like CEO)
                    exempt_sup = team_name.strip().lower() in no_sup_set
                    has_sup_conflict = False
                    if sup_count == 0:
                        if exempt_sup:
                            sup_req = "N/A (PASS)"
                        else:
                            sup_req = "FAIL"
                            member_issues.append("MISSING_SUPERVISOR")
                            issue_rows.append(
                                _build_issue(
                                    evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                                    "MISSING_SUPERVISOR", "Supervisor", "1", "0",
                                    "Missing valid Supervisor evaluation relationship.",
                                    "Add the employee's Supervisor evaluation row.",
                                )
                            )
                    elif sup_count > exact_supervisor_count:
                        sup_req = "FAIL"
                        member_issues.append("INVALID_SUPERVISOR_COUNT")
                        issue_rows.append(
                            _build_issue(
                                evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                                "INVALID_SUPERVISOR_COUNT", "Supervisor", "1", str(sup_count),
                                f"Expected 1 Supervisor evaluation, found {sup_count}.",
                                "Keep only 1 active Supervisor relationship.",
                            )
                        )
                    else:
                        # sup_count == 1
                        if roster_sup_id and sup_eval_ids[0] != roster_sup_id:
                            has_sup_conflict = True
                            sup_req = "UNRESOLVED"
                            member_issues.append("SUPERVISOR_CONFLICT")
                            issue_rows.append(
                                _build_issue(
                                    evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                                    "SUPERVISOR_CONFLICT", "Supervisor", roster_sup_id, sup_eval_ids[0],
                                    f"team_member user_supervisor_id ({roster_sup_id}) conflicts with master_evaluations Supervisor ({sup_eval_ids[0]}).",
                                    "Confirm correct supervisor and align team_member and master_evaluations.",
                                )
                            )
                        else:
                            sup_req = "PASS"

                    # Subordinate check (auto-derived from global org chart or manual requirement)
                    sub_count = effective_sub_count
                    if auto_derive_subordinates:
                        if direct_reports_count > 0 or sub_count > 0:
                            sub_req = "PASS"
                        elif global_roster_complete and not team["_tm_missing_headers"] and not has_sup_conflict:
                            sub_req = "N/A (PASS)"
                        else:
                            sub_req = "UNRESOLVED"
                            member_issues.append("UNRESOLVED_SUBORDINATE_APPLICABILITY")
                            if not global_roster_complete and incomplete_roster_summary:
                                unres_desc = (
                                    "Cannot confirm zero subordinates because some team_member sheets "
                                    f"failed inspection or have missing headers. {incomplete_roster_summary}"
                                )
                            elif team["_tm_missing_headers"]:
                                unres_desc = (
                                    f"Cannot confirm zero subordinates because '{team_name}' team_member "
                                    f"is missing headers: {team['_tm_missing_headers']}."
                                )
                            elif has_sup_conflict:
                                unres_desc = (
                                    "Cannot confirm zero subordinates because this employee has an "
                                    "unresolved SUPERVISOR_CONFLICT."
                                )
                            else:
                                unres_desc = (
                                    "Cannot confirm zero subordinates because some team_member sheets "
                                    "failed inspection or have missing headers."
                                )
                            issue_rows.append(
                                _build_issue(
                                    evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                                    "UNRESOLVED_SUBORDINATE_APPLICABILITY", "Subordinate",
                                    "Complete global team_member supervisor data", "Incomplete",
                                    unres_desc,
                                    "Fix inaccessible/invalid team_member headers to verify subordinates.",
                                )
                            )
                    elif required_subs > 0:
                        if sub_count >= required_subs:
                            sub_req = "PASS"
                        else:
                            sub_req = "FAIL"
                            member_issues.append("INSUFFICIENT_SUBORDINATES")
                            issue_rows.append(
                                _build_issue(
                                    evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                                    "INSUFFICIENT_SUBORDINATES", "Subordinate",
                                    f">={required_subs}", str(sub_count),
                                    f"Manager has {direct_reports_count} working direct report(s) in global team_member rosters; requires >={required_subs} valid Subordinate relationship(s).",
                                    f"Add {required_subs - sub_count} valid Subordinate evaluation(s).",
                                )
                            )
                    elif global_roster_complete and not team["_tm_missing_headers"] and not has_sup_conflict:
                        sub_req = "N/A (PASS)"
                    else:
                        sub_req = "UNRESOLVED"
                        member_issues.append("UNRESOLVED_SUBORDINATE_APPLICABILITY")
                        if not global_roster_complete and incomplete_roster_summary:
                            unres_desc = (
                                "Cannot confirm zero direct reports because some team_member sheets "
                                f"failed inspection or have missing headers. {incomplete_roster_summary}"
                            )
                        elif team["_tm_missing_headers"]:
                            unres_desc = (
                                f"Cannot confirm zero direct reports because '{team_name}' team_member "
                                f"is missing headers: {team['_tm_missing_headers']}."
                            )
                        elif has_sup_conflict:
                            unres_desc = (
                                "Cannot confirm zero direct reports because this employee has an "
                                "unresolved SUPERVISOR_CONFLICT."
                            )
                        else:
                            unres_desc = (
                                "Cannot confirm zero direct reports because some team_member sheets "
                                "failed inspection or have missing headers."
                            )
                        issue_rows.append(
                            _build_issue(
                                evaluation_year, evaluation_round, issue_counter, team_name, emp_id,
                                "UNRESOLVED_SUBORDINATE_APPLICABILITY", "Subordinate",
                                "Complete global team_member supervisor data", "Incomplete",
                                unres_desc,
                                "Fix inaccessible/invalid team_member headers to verify direct reports.",
                            )
                        )

                    has_data_quality_errors = emp_id in invalid_issue_emps
                    all_reqs_passed = (
                        peer_req == "PASS"
                        and sup_req in ("PASS", "N/A (PASS)")
                        and sub_req in ("PASS", "N/A (PASS)")
                    )
                    if all_reqs_passed and not has_data_quality_errors:
                        collection_status = "COMPLETED"
                        overall_status = "COMPLETED"
                        team_completed += 1
                        total_completed_members += 1
                    else:
                        collection_status = "IN_PROGRESS"
                        overall_status = "IN_PROGRESS"
                        team_in_progress += 1
                        total_in_progress_members += 1
                        team_members_with_issues += 1

            member_rows.append({
                "Evaluation Year": evaluation_year,
                "Evaluation Round": str(evaluation_round),
                "Team": team_name,
                "Employee ID": emp_id,
                "Employee Name": emp_name,
                "Employment Status": emp_status,
                "Collection Status": collection_status,
                "Exists In Team Member": str(in_tm),
                "Exists In Master Evaluations": str(in_me),
                "Raw Row Count": str(raw_count),
                "Valid Row Count": str(valid_count),
                "Peer Count": str(peer_count),
                "Supervisor Count": str(sup_count),
                "Subordinate Count": str(sub_count),
                "Peer Requirement Status": peer_req,
                "Supervisor Requirement Status": sup_req,
                "Subordinate Requirement Status": sub_req,
                "Overall Member Status": overall_status,
                "Issue Description": "; ".join(member_issues),
            })

        # Determine Team Progress Status
        total_team_raw_rows = sum(raw_rows_by_emp.values())
        team_has_roster_or_header_errors = bool(
            sync_res["header_issues"] or sync_res["duplicate_roster_ids"] or invalid_issue_emps
        )

        if team_working == 0:
            team_progress_status = "NO_ACTIVE_MEMBERS"
            progress_pct = "N/A"
        elif total_team_raw_rows == 0:
            team_progress_status = "NOT_STARTED"
            progress_pct = "0.0%"
            teams_not_started += 1
        elif (
            team_completed == team_working
            and team_unknown == 0
            and not team_has_roster_or_header_errors
        ):
            team_progress_status = "COMPLETED"
            progress_pct = "100.0%"
            teams_completed += 1
        else:
            team_progress_status = "IN_PROGRESS"
            progress_pct = f"{(team_completed / team_working) * 100:.1f}%"
            teams_in_progress += 1

        missing_from_tm = sum(
            1
            for m in sync_res["expected_members"]
            if m["exists_in_master_evaluations"] and not m["exists_in_team_member"]
        )
        ready_to_add = sync_res["counts"].get("READY_TO_ADD", 0)
        sync_issues = (
            sync_res["counts"].get("REVIEW_REQUIRED", 0)
            + sync_res["counts"].get("MISSING_MEMBER_INFORMATION", 0)
            + sync_res["counts"].get("UNKNOWN_EMPLOYMENT_STATUS", 0)
        )

        tracker_rows.append({
            "Evaluation Year": evaluation_year,
            "Evaluation Round": str(evaluation_round),
            "Team Name": team_name,
            "Spreadsheet ID": sid,
            "Spreadsheet URL": surl,
            "Discovery Status": discovery_status,
            "Access Status": access_status,
            "Worksheet Status": worksheet_status,
            "Header Status": header_status,
            "Total Members": str(len(sync_res["expected_members"])),
            "Working Members": str(team_working),
            "Not Working Members": str(team_not_working),
            "Unknown Employment Status": str(team_unknown),
            "Members Not Started": str(team_not_started),
            "Members In Progress": str(team_in_progress),
            "Completed Members": str(team_completed),
            "Members With Issues": str(team_members_with_issues),
            "Missing From Team Member": str(missing_from_tm),
            "Ready To Add": str(ready_to_add),
            "Synchronization Issues": str(sync_issues),
            "Progress Percentage": progress_pct,
            "Team Progress Status": team_progress_status,
            "Last Checked": exec_ts,
            "Issue Summary": (
                f"{team_members_with_issues} member(s) with issues"
                if team_members_with_issues
                else ("No active working members" if team_working == 0 else "All requirements met")
            ),
        })

    pct_col_letter = _excel_col_letter(PROJECT_TRACKER_COLUMNS.index("Progress Percentage"))
    for row_num, trow in enumerate(tracker_rows, start=2):
        trow["Progress Bar"] = build_progress_bar_formula(row_num, pct_col_letter)

    df_tracker = pd.DataFrame(tracker_rows, columns=PROJECT_TRACKER_COLUMNS)
    df_members = pd.DataFrame(member_rows, columns=MEMBER_PROGRESS_COLUMNS)
    df_issues = pd.DataFrame(issue_rows, columns=ISSUE_DETAILS_COLUMNS)
    df_sync = (
        pd.concat(sync_frames, ignore_index=True)
        if sync_frames
        else pd.DataFrame(columns=SYNC_REPORT_COLUMNS)
    )

    history_row = {
        "Run ID": run_id,
        "Execution Timestamp": exec_ts,
        "Evaluation Year": evaluation_year,
        "Evaluation Round": str(evaluation_round),
        "Total Discovered Teams": str(len(teams_data)),
        "Successfully Inspected Teams": str(successfully_inspected_teams),
        "Failed Teams": str(teams_with_inspection_errors),
        "Total Expected Working Members": str(total_working_members),
        "Completed Members": str(total_completed_members),
        "In Progress Members": str(total_in_progress_members),
        "Not Started Members": str(total_not_started_members),
        "Not Working Members": str(total_not_working_members),
        "Teams Completed": str(teams_completed),
        "Teams In Progress": str(teams_in_progress),
        "Teams Not Started": str(teams_not_started),
        "Teams With Inspection Errors": str(teams_with_inspection_errors),
        "Synchronization Candidates": str(len(df_sync)),
        "Total Issues": str(len(df_issues)),
    }
    df_history = pd.DataFrame([history_row], columns=MONITORING_RUN_HISTORY_COLUMNS)

    return {
        "run_id": run_id,
        "execution_timestamp": exec_ts,
        "timestamp_slug": ts_slug,
        "evaluation_year": evaluation_year,
        "evaluation_round": evaluation_round,
        "global_roster_complete": global_roster_complete,
        "global_direct_reports": {k: sorted(v) for k, v in global_direct_reports.items()},
        "scan_params": {
            "min_peer_count": int(min_peer_count),
            "min_peer_count_one_subordinate": int(min_peer_count_one_subordinate),
            "min_peer_count_multi_subordinate": int(min_peer_count_multi_subordinate),
            "exact_supervisor_count": int(exact_supervisor_count),
            "min_subordinate_count_if_manager": int(min_subordinate_count_if_manager),
            "auto_derive_subordinates": bool(auto_derive_subordinates),
            "no_supervisor_teams": (
                list(no_supervisor_teams) if no_supervisor_teams is not None else None
            ),
        },
        "reports": {
            "project_tracker": df_tracker,
            "member_progress": df_members,
            "issue_details": df_issues,
            "team_member_sync": df_sync,
            "run_history": df_history,
        },
        "summary": history_row,
    }


def _atomic_write_text(target_path: Path, content: str, encoding: str = "utf-8") -> None:
    tmp_path = target_path.parent / f".{target_path.name}.{secrets.token_hex(4)}.tmp"
    try:
        tmp_path.write_text(content, encoding=encoding)
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _atomic_write_csv(target_path: Path, df: pd.DataFrame) -> None:
    tmp_path = target_path.parent / f".{target_path.name}.{secrets.token_hex(4)}.tmp"
    try:
        df.to_csv(tmp_path, index=False, encoding="utf-8-sig")
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def save_monitoring_reports_locally(
    monitoring_result: dict,
    reports_dir: Path = MONITORING_REPORTS_DIR,
) -> dict[str, Path]:
    """Save timestamped monitoring CSVs and run_summary JSON atomically without overwriting."""
    run_id = monitoring_result["run_id"]
    ts_slug = monitoring_result["timestamp_slug"]
    reports = monitoring_result["reports"]

    paths = {
        "project_tracker": _safe_non_overwriting_path(
            reports_dir, f"project_tracker_{ts_slug}", ".csv", run_id
        ),
        "member_progress": _safe_non_overwriting_path(
            reports_dir, f"member_progress_{ts_slug}", ".csv", run_id
        ),
        "issue_details": _safe_non_overwriting_path(
            reports_dir, f"issue_details_{ts_slug}", ".csv", run_id
        ),
        "team_member_sync": _safe_non_overwriting_path(
            reports_dir, f"team_member_sync_{ts_slug}", ".csv", run_id
        ),
        "run_history": _safe_non_overwriting_path(
            reports_dir, f"monitoring_run_history_{ts_slug}", ".csv", run_id
        ),
    }

    for key, out_path in paths.items():
        _atomic_write_csv(out_path, reports[key])

    metadata_block: dict[str, Any] = {"version": MONITORING_METADATA_VERSION}
    if monitoring_result.get("scan_params") is not None:
        valid_sp, _ = validate_scan_params(monitoring_result["scan_params"])
        if valid_sp is not None:
            metadata_block["scan_params"] = valid_sp
    if monitoring_result.get("global_direct_reports") is not None:
        valid_gdr, _ = validate_global_direct_reports(monitoring_result["global_direct_reports"])
        if valid_gdr is not None:
            metadata_block["global_direct_reports"] = valid_gdr

    summary_path = _safe_non_overwriting_path(
        reports_dir, f"run_summary_{ts_slug}", ".json", run_id
    )
    summary_payload: dict[str, Any] = {
        **monitoring_result["summary"],
        "local_files": {k: str(v) for k, v in paths.items()},
    }
    if len(metadata_block) > 1:
        summary_payload["monitoring_metadata"] = metadata_block

    _atomic_write_text(
        summary_path,
        json.dumps(summary_payload, indent=4, ensure_ascii=False),
        encoding="utf-8",
    )
    paths["summary"] = summary_path
    return paths


def _validate_reports_before_publish(reports: dict[str, pd.DataFrame]) -> None:
    expected_schemas = {
        "project_tracker": PROJECT_TRACKER_COLUMNS,
        "member_progress": MEMBER_PROGRESS_COLUMNS,
        "issue_details": ISSUE_DETAILS_COLUMNS,
        "team_member_sync": SYNC_REPORT_COLUMNS,
        "run_history": MONITORING_RUN_HISTORY_COLUMNS,
    }
    for key, expected_cols in expected_schemas.items():
        if key not in reports:
            raise ValueError(f"Missing required monitoring report '{key}'.")
        df = reports[key]
        if list(df.columns) != expected_cols:
            raise ValueError(
                f"Schema mismatch in '{key}': expected={expected_cols}, actual={list(df.columns)}"
            )


def publish_monitoring_reports_to_sheets(
    monitoring_result: dict,
    gc: gspread.Client | None = None,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
    enable_sheets_upload: bool = False,
) -> dict:
    """Publish validated monitoring reports to Google Sheets ONLY when explicitly enabled."""
    if not enable_sheets_upload:
        return {"status": "DISABLED", "worksheets": {}}

    reports = monitoring_result["reports"]
    _validate_reports_before_publish(reports)

    if not report_spreadsheet_id:
        raise ValueError("REPORT_SPREADSHEET_ID is not configured.")
    if gc is None:
        raise ValueError("Authenticated gspread client ('gc') is required for publishing.")

    protected_tabs = set(REPORT_WORKSHEET_NAMES.values())
    for ws_name in MONITORING_WORKSHEET_NAMES.values():
        if ws_name in protected_tabs:
            raise ValueError(f"Target worksheet '{ws_name}' conflicts with protected audit tabs.")

    sh = gc.open_by_key(report_spreadsheet_id)
    results: dict[str, dict] = {}

    for key in ("project_tracker", "member_progress", "issue_details", "team_member_sync"):
        ws_name = MONITORING_WORKSHEET_NAMES[key]
        results[key] = replace_worksheet_snapshot(sh, ws_name, reports[key])

    results["run_history"] = append_dataframe_to_worksheet(
        sh,
        MONITORING_WORKSHEET_NAMES["run_history"],
        reports["run_history"],
        run_id=monitoring_result["run_id"],
    )
    return {"status": "PUBLISHED", "worksheets": results}
