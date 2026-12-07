"""Collect and validate updated evaluation records from registered team spreadsheets."""

import time

import gspread
import pandas as pd

from src.config import EVALUATION_COLUMNS, VALID_RELATIONSHIP_TYPES
from src.sheets_client import read_worksheet_values_with_retry

_TEMPLATE_PLACEHOLDER_MARKERS = {"example", "sample", "template"}
_METADATA_COLUMNS = ["_source_team", "_source_spreadsheet_id", "_source_row_number"]


def is_template_or_empty_evaluation_row(row: dict | pd.Series) -> bool:
    """Return True if a row is blank padding, a repeated header, or a placeholder."""
    emp_id = str(row.get("employee_user_id", "")).strip()
    eval_id = str(row.get("evaluator_user_id", "")).strip()

    if not emp_id and not eval_id:
        return True
    if emp_id.lower() == "employee_user_id" or eval_id.lower() == "evaluator_user_id":
        return True
    if (
        emp_id.lower() in _TEMPLATE_PLACEHOLDER_MARKERS
        or eval_id.lower() in _TEMPLATE_PLACEHOLDER_MARKERS
    ):
        return True
    return False


def collect_all_team_evaluations(
    gc: gspread.Client,
    registry: dict,
    worksheet_name: str = "master_evaluations",
    delay_seconds: float = 1.2,
) -> tuple[pd.DataFrame, list[dict[str, str]]]:
    """Read evaluation records dynamically across all teams in team_spreadsheets.json."""
    collected_frames: list[pd.DataFrame] = []
    errors: list[dict[str, str]] = []

    for team_name, info in registry.items():
        spreadsheet_id = str(info.get("spreadsheet_id", "")).strip()
        if not spreadsheet_id:
            errors.append({
                "team_name": team_name,
                "spreadsheet_id": "",
                "error": "Missing spreadsheet_id in registry",
            })
            continue

        try:
            df_raw = read_worksheet_values_with_retry(
                gc=gc,
                spreadsheet_id=spreadsheet_id,
                tab_name=worksheet_name,
            )
            if df_raw.empty:
                if delay_seconds > 0:
                    time.sleep(delay_seconds)
                continue

            missing_cols = [
                col for col in EVALUATION_COLUMNS if col not in df_raw.columns
            ]
            if missing_cols:
                errors.append({
                    "team_name": team_name,
                    "spreadsheet_id": spreadsheet_id,
                    "error": f"Missing required columns: {missing_cols}",
                })
                if delay_seconds > 0:
                    time.sleep(delay_seconds)
                continue

            df_team = df_raw.copy()
            df_team["_source_row_number"] = [
                str(idx + 2) for idx in range(len(df_team))
            ]
            keep_mask = [
                not is_template_or_empty_evaluation_row(row)
                for _, row in df_team.iterrows()
            ]
            df_team = df_team.loc[keep_mask].copy()
            if not df_team.empty:
                df_team["_source_team"] = str(team_name).strip()
                df_team["_source_spreadsheet_id"] = spreadsheet_id
                collected_frames.append(df_team)
        except Exception as error:
            errors.append({
                "team_name": team_name,
                "spreadsheet_id": spreadsheet_id,
                "error": str(error),
            })

        if delay_seconds > 0:
            time.sleep(delay_seconds)

    if not collected_frames:
        return pd.DataFrame(columns=EVALUATION_COLUMNS + _METADATA_COLUMNS), errors

    df_all = pd.concat(collected_frames, ignore_index=True).fillna("")
    ordered_cols = list(EVALUATION_COLUMNS) + [
        c for c in df_all.columns if c not in EVALUATION_COLUMNS and c not in _METADATA_COLUMNS
    ] + [c for c in _METADATA_COLUMNS if c in df_all.columns]
    return df_all[ordered_cols], errors


def validate_collected_team_data(
    df_collected: pd.DataFrame,
    df_standardized_users: pd.DataFrame,
) -> dict:
    """Validate collected team rows and return summary counts plus offending subsets."""
    expected_cols = set(EVALUATION_COLUMNS + _METADATA_COLUMNS)
    actual_cols = list(df_collected.columns)
    unexpected_columns = [c for c in actual_cols if c not in expected_cols]
    missing_columns = [c for c in EVALUATION_COLUMNS if c not in actual_cols]

    if df_collected.empty:
        empty = df_collected.copy()
        return {
            "unexpected_columns": unexpected_columns,
            "missing_columns": missing_columns,
            "missing_employee_id": empty,
            "missing_evaluator_id": empty,
            "unknown_user_ids": empty,
            "self_evaluations": empty,
            "invalid_relationships": empty,
            "duplicate_records": empty,
            "wrong_team_records": empty,
            "incomplete_evaluations": empty,
            "summary": {
                "total_collected": 0,
                "unexpected_columns_count": len(unexpected_columns),
                "missing_columns_count": len(missing_columns),
                "missing_employee_id": 0,
                "missing_evaluator_id": 0,
                "unknown_user_ids": 0,
                "self_evaluations": 0,
                "invalid_relationships": 0,
                "duplicate_records": 0,
                "wrong_team_records": 0,
                "incomplete_evaluations": 0,
            },
        }

    df = df_collected.copy()
    for col in EVALUATION_COLUMNS + _METADATA_COLUMNS:
        if col not in df.columns:
            df[col] = ""
        df[col] = df[col].fillna("").astype(str).str.strip()

    user_team_map = (
        df_standardized_users.assign(
            _uid=df_standardized_users["user_id"].astype(str).str.strip(),
            _team=df_standardized_users["team"].astype(str).str.strip(),
        )
        .drop_duplicates(subset=["_uid"])
        .set_index("_uid")["_team"]
        .to_dict()
    )
    valid_ids = set(user_team_map.keys())

    missing_emp_mask = df["employee_user_id"] == ""
    missing_eval_mask = df["evaluator_user_id"] == ""
    unknown_emp = (df["employee_user_id"] != "") & (~df["employee_user_id"].isin(valid_ids))
    unknown_eval = (df["evaluator_user_id"] != "") & (~df["evaluator_user_id"].isin(valid_ids))
    invalid_formula = (df["employee_name"] == "Invalid ID") | (df["evaluator_name"] == "Invalid ID")
    unknown_mask = unknown_emp | unknown_eval | invalid_formula

    self_eval_mask = (
        (df["employee_user_id"] != "")
        & (df["employee_user_id"] == df["evaluator_user_id"])
    )
    invalid_rel_mask = (df["relationship_type"] != "") & (
        ~df["relationship_type"].isin(VALID_RELATIONSHIP_TYPES)
    )
    dup_mask = df.duplicated(
        subset=["employee_user_id", "evaluator_user_id", "relationship_type"],
        keep=False,
    )

    canonical_teams = df["employee_user_id"].map(lambda uid: user_team_map.get(uid, ""))
    wrong_team_mask = (
        (df["_source_team"] != "")
        & (canonical_teams != "")
        & (canonical_teams != df["_source_team"])
    )
    incomplete_mask = (
        (df["relationship_type"] == "")
        | (df["status"] == "")
        | (df["year"] == "")
    )

    results = {
        "unexpected_columns": unexpected_columns,
        "missing_columns": missing_columns,
        "missing_employee_id": df[missing_emp_mask].copy(),
        "missing_evaluator_id": df[missing_eval_mask].copy(),
        "unknown_user_ids": df[unknown_mask].copy(),
        "self_evaluations": df[self_eval_mask].copy(),
        "invalid_relationships": df[invalid_rel_mask].copy(),
        "duplicate_records": df[dup_mask].copy(),
        "wrong_team_records": df[wrong_team_mask].copy(),
        "incomplete_evaluations": df[incomplete_mask].copy(),
    }
    results["summary"] = {
        "total_collected": len(df),
        "unexpected_columns_count": len(unexpected_columns),
        "missing_columns_count": len(missing_columns),
        "missing_employee_id": int(missing_emp_mask.sum()),
        "missing_evaluator_id": int(missing_eval_mask.sum()),
        "unknown_user_ids": int(unknown_mask.sum()),
        "self_evaluations": int(self_eval_mask.sum()),
        "invalid_relationships": int(invalid_rel_mask.sum()),
        "duplicate_records": int(dup_mask.sum()),
        "wrong_team_records": int(wrong_team_mask.sum()),
        "incomplete_evaluations": int(incomplete_mask.sum()),
    }
    return results
