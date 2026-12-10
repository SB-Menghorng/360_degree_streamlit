"""Cycle-independent team_member vs. master_evaluations roster reconciliation & sync preview."""

import json

import pandas as pd

from src.account_data import classify_employment_status, validate_employee_id
from src.core.identifiers import is_broken_formula_text, normalize_person_name
from src.team_collection import is_template_or_empty_evaluation_row

REQUIRED_TEAM_MEMBER_COLUMNS = ("user_id", "user_eng_name", "club", "team")
REQUIRED_SYNC_SOURCE_COLUMNS = ("employee_user_id", "employee_name", "employee_club", "employee_team")

TEAM_MEMBER_SYNC_COLUMNS = [
    "Team",
    "Spreadsheet ID",
    "Employee ID",
    "Employee Name",
    "Employment Status",
    "Exists In Team Member",
    "Exists In Master Evaluations",
    "Synchronization Status",
    "Proposed Action",
    "Proposed Employee Data",
    "Missing Required Fields",
    "Review Notes",
]


def _clean_field(val: object) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    text = str(val).strip()
    if text.lower() in ("nan", "none", "<na>") or text == "Invalid ID":
        return ""
    return text


def validate_team_member_headers(df_team_member: pd.DataFrame) -> list[str]:
    """Return missing required column names from a team_member DataFrame."""
    cols = {str(c).strip() for c in df_team_member.columns}
    return [col for col in REQUIRED_TEAM_MEMBER_COLUMNS if col not in cols]


def reconcile_team_roster(
    team_name: str,
    spreadsheet_id: str,
    df_team_member: pd.DataFrame,
    df_master_evaluations: pd.DataFrame,
    working_ids: set[str],
) -> dict:
    """Reconcile a team's team_member roster against all master_evaluations employee_user_ids.

    Operates independently of evaluation_year and evaluation_round. Never writes to
    any spreadsheet and never treats evaluator-only IDs as team members.
    """
    clean_team = str(team_name).strip()
    header_issues: list[str] = []

    missing_tm_cols = validate_team_member_headers(df_team_member)
    if missing_tm_cols:
        header_issues.append(f"team_member missing columns: {missing_tm_cols}")

    if "employee_user_id" not in {str(c).strip() for c in df_master_evaluations.columns}:
        header_issues.append("master_evaluations missing column: ['employee_user_id']")

    # 1. Index existing team_member rows (preserve all non-blank roster rows)
    tm_df = df_team_member.copy()
    tm_df.columns = [str(c).strip() for c in tm_df.columns]
    roster_records: dict[str, dict[str, str]] = {}
    duplicate_roster_ids: list[str] = []
    broken_roster_names: list[dict[str, str]] = []
    blank_roster_names: list[str] = []
    name_to_ids: dict[str, list[str]] = {}
    name_display: dict[str, str] = {}

    if "user_id" in tm_df.columns:
        for row in tm_df.to_dict("records"):
            raw_uid = str(row.get("user_id", "")).strip()
            if not raw_uid:
                continue  # skip 50 formula-padded blank rows at bottom of team_member

            norm_uid, id_issue = validate_employee_id(raw_uid)
            key = norm_uid if norm_uid is not None else raw_uid

            if key in roster_records:
                duplicate_roster_ids.append(key)
                continue

            raw_eng_name = _clean_field(row.get("user_eng_name", ""))
            if is_broken_formula_text(raw_eng_name):
                broken_roster_names.append({"employee_id": key, "actual_value": raw_eng_name})
            else:
                norm_eng_name = normalize_person_name(raw_eng_name)
                if not norm_eng_name:
                    blank_roster_names.append(key)
                else:
                    nk = norm_eng_name.casefold()
                    name_display.setdefault(nk, norm_eng_name)
                    name_to_ids.setdefault(nk, []).append(key)

            roster_records[key] = {
                "employee_id": key,
                "id_issue": id_issue or "",
                "user_kh_name": _clean_field(row.get("user_kh_name", "")),
                "user_eng_name": raw_eng_name,
                "user_supervisor_id": _clean_field(row.get("user_supervisor_id", "")).upper(),
                "role": _clean_field(row.get("role", "")),
                "club": _clean_field(row.get("club", "")),
                "team": _clean_field(row.get("team", "")),
                "unit": _clean_field(row.get("unit", "")),
                "status": _clean_field(row.get("status", "")),
            }

    duplicate_roster_names = [
        {"display_name": name_display[nk], "employee_ids": ids}
        for nk, ids in name_to_ids.items()
        if len(ids) > 1
    ]

    # 2. Index unique employee_user_id profiles from ALL master_evaluations rows
    # (cycle-independent; never include evaluator_user_id-only IDs)
    me_df = df_master_evaluations.copy()
    me_df.columns = [str(c).strip() for c in me_df.columns]
    eval_records: dict[str, dict[str, str]] = {}

    if "employee_user_id" in me_df.columns:
        for row in me_df.to_dict("records"):
            if is_template_or_empty_evaluation_row(row):
                continue
            raw_emp = str(row.get("employee_user_id", "")).strip()
            if not raw_emp:
                continue

            norm_emp, id_issue = validate_employee_id(raw_emp)
            key = norm_emp if norm_emp is not None else raw_emp

            candidate_profile = {
                "employee_id": key,
                "id_issue": id_issue or "",
                "employee_name": _clean_field(row.get("employee_name", "")),
                "employee_club": _clean_field(row.get("employee_club", "")),
                "employee_team": _clean_field(row.get("employee_team", "")),
            }
            if key not in eval_records:
                eval_records[key] = candidate_profile
            else:
                # Fill blank fields from later rows without overwriting non-empty ones
                for field in ("employee_name", "employee_club", "employee_team"):
                    if not eval_records[key][field] and candidate_profile[field]:
                        eval_records[key][field] = candidate_profile[field]

    # 3. Reconcile union of roster_records and eval_records
    all_member_keys = list(dict.fromkeys(list(roster_records.keys()) + list(eval_records.keys())))
    expected_members: list[dict] = []
    sync_rows: list[dict[str, str]] = []

    counts = {
        "SYNCED": 0,
        "READY_TO_ADD": 0,
        "NOT_WORKING": 0,
        "UNKNOWN_EMPLOYMENT_STATUS": 0,
        "REVIEW_REQUIRED": 0,
        "MISSING_MEMBER_INFORMATION": 0,
    }

    for key in all_member_keys:
        in_tm = key in roster_records
        in_me = key in eval_records
        tm_rec = roster_records.get(key, {})
        me_rec = eval_records.get(key, {})

        employment_status = classify_employment_status(key, working_ids)
        emp_name = tm_rec.get("user_eng_name") or me_rec.get("employee_name", "")
        emp_club = tm_rec.get("club") or me_rec.get("employee_club", "")
        emp_team = tm_rec.get("team") or me_rec.get("employee_team", "")

        if in_tm and in_me:
            diffs: list[str] = []
            if tm_rec.get("team") and me_rec.get("employee_team") and tm_rec["team"] != me_rec["employee_team"]:
                diffs.append(f"team(roster={tm_rec['team']!r}, eval={me_rec['employee_team']!r})")
            if tm_rec.get("club") and me_rec.get("employee_club") and tm_rec["club"] != me_rec["employee_club"]:
                diffs.append(f"club(roster={tm_rec['club']!r}, eval={me_rec['employee_club']!r})")

            if employment_status == "UNKNOWN":
                sync_status = "UNKNOWN_EMPLOYMENT_STATUS"
                action = "MANUAL_REVIEW"
                notes = "Employee ID malformed or ambiguous in Account Excel check."
            elif diffs:
                sync_status = "REVIEW_REQUIRED"
                action = "MANUAL_REVIEW"
                notes = "Existing roster fields differ from master_evaluations: " + "; ".join(diffs)
            else:
                sync_status = "SYNCED"
                action = "NONE"
                notes = ""
            missing_fields: list[str] = []
            proposed_payload = ""

        elif in_tm and not in_me:
            if employment_status == "UNKNOWN":
                sync_status = "UNKNOWN_EMPLOYMENT_STATUS"
                action = "MANUAL_REVIEW"
                notes = "Roster ID malformed or cannot be verified against Account Excel."
            elif employment_status == "NOT_WORKING":
                sync_status = "NOT_WORKING"
                action = "KEEP_HISTORICAL_ROSTER"
                notes = "Employee absent from Account Excel; keep historical record."
            else:
                sync_status = "SYNCED"
                action = "KEEP_ROSTER_RECORD"
                notes = "Present in team_member; no relationship rows yet."
            missing_fields = []
            proposed_payload = ""

        else:
            # in_me and not in_tm
            missing_fields = []
            if not me_rec.get("employee_name"):
                missing_fields.append("user_eng_name")
            if not me_rec.get("employee_club"):
                missing_fields.append("club")
            if not me_rec.get("employee_team"):
                missing_fields.append("team")

            proposed_obj = {
                "user_id": key,
                "user_eng_name": me_rec.get("employee_name", ""),
                "club": me_rec.get("employee_club", ""),
                "team": me_rec.get("employee_team", ""),
                "status": "working" if employment_status == "WORKING" else "",
            }
            proposed_payload = json.dumps(proposed_obj, ensure_ascii=False)

            if employment_status == "UNKNOWN":
                sync_status = "UNKNOWN_EMPLOYMENT_STATUS"
                action = "MANUAL_REVIEW"
                notes = "Employee ID malformed or ambiguous; cannot verify employment."
            elif employment_status == "NOT_WORKING":
                sync_status = "NOT_WORKING"
                action = "DO_NOT_ADD"
                notes = "Employee not in Account Excel; preserve historical evaluations only."
            elif me_rec.get("employee_team") and me_rec["employee_team"] != clean_team:
                sync_status = "REVIEW_REQUIRED"
                action = "VERIFY_TEAM_OWNERSHIP"
                notes = (
                    f"employee_team={me_rec['employee_team']!r} does not match "
                    f"sheet team {clean_team!r}."
                )
            elif missing_fields:
                sync_status = "MISSING_MEMBER_INFORMATION"
                action = "COMPLETE_FIELDS_BEFORE_SYNC"
                notes = "Missing required fields in master_evaluations; will not invent values."
            elif missing_tm_cols:
                sync_status = "MISSING_MEMBER_INFORMATION"
                action = "FIX_TEAM_MEMBER_HEADERS"
                notes = f"Cannot sync until team_member headers fixed: {missing_tm_cols}"
            else:
                sync_status = "READY_TO_ADD"
                action = "ADD_TO_TEAM_MEMBER"
                notes = "Verified WORKING member missing from team_member."

        counts[sync_status] = counts.get(sync_status, 0) + 1
        expected_members.append({
            "team": clean_team,
            "employee_id": key,
            "employee_name": emp_name,
            "employment_status": employment_status,
            "exists_in_team_member": in_tm,
            "exists_in_master_evaluations": in_me,
            "user_supervisor_id": tm_rec.get("user_supervisor_id", ""),
            "club": emp_club,
            "team_field": emp_team,
            "sync_status": sync_status,
        })

        # Team_Member_Sync lists actionable candidates / non-synced rows (or all missing/review rows)
        if not (in_tm and sync_status == "SYNCED"):
            sync_rows.append({
                "Team": clean_team,
                "Spreadsheet ID": spreadsheet_id,
                "Employee ID": key,
                "Employee Name": emp_name,
                "Employment Status": employment_status,
                "Exists In Team Member": str(in_tm),
                "Exists In Master Evaluations": str(in_me),
                "Synchronization Status": sync_status,
                "Proposed Action": action,
                "Proposed Employee Data": proposed_payload,
                "Missing Required Fields": ", ".join(missing_fields),
                "Review Notes": notes,
            })

    sync_df = pd.DataFrame(sync_rows, columns=TEAM_MEMBER_SYNC_COLUMNS)
    return {
        "expected_members": expected_members,
        "sync_candidates_df": sync_df,
        "duplicate_roster_ids": duplicate_roster_ids,
        "broken_roster_names": broken_roster_names,
        "blank_roster_names": blank_roster_names,
        "duplicate_roster_names": duplicate_roster_names,
        "header_issues": header_issues,
        "counts": counts,
    }


def build_multi_team_member_sync(
    teams_payload: list[dict],
    working_ids: set[str],
) -> tuple[pd.DataFrame, dict[str, dict]]:
    """Run reconcile_team_roster across multiple teams and return (Team_Member_Sync DF, per_team_results)."""
    frames: list[pd.DataFrame] = []
    per_team: dict[str, dict] = {}

    for item in teams_payload:
        team_name = item["team_name"]
        res = reconcile_team_roster(
            team_name=team_name,
            spreadsheet_id=item.get("spreadsheet_id", ""),
            df_team_member=item["df_team_member"],
            df_master_evaluations=item["df_master_evaluations"],
            working_ids=working_ids,
        )
        per_team[team_name] = res
        if not res["sync_candidates_df"].empty:
            frames.append(res["sync_candidates_df"])

    if not frames:
        return pd.DataFrame(columns=TEAM_MEMBER_SYNC_COLUMNS), per_team
    return pd.concat(frames, ignore_index=True), per_team
