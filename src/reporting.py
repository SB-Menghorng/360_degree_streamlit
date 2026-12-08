"""Dual execution audit reporting (local timestamped CSV/JSON + append-only Google Sheets)."""

from datetime import datetime
import json
import os
from pathlib import Path
from uuid import uuid4

import gspread
import pandas as pd

from src.config import (
    BASE_DIR,
    FINAL_MASTER_EXPORT_COLUMNS,
    REPORT_SPREADSHEET_ID,
    REPORT_WORKSHEET_NAMES,
    REPORTS_DIR,
    _load_dotenv,
    now_phnom_penh,
)
from src.sheets_client import append_dataframe_to_worksheet


def generate_run_context(now: datetime | None = None) -> dict[str, str]:
    """Generate a unique run_id and consistent timestamp formats for an execution run."""
    current = now or now_phnom_penh()
    return {
        "timestamp_slug": current.strftime("%Y-%m-%d_%H%M%S"),
        "execution_timestamp": current.strftime("%Y-%m-%dT%H:%M:%S"),
        "run_id": f"RUN_{current.strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:6].upper()}",
    }


def _unique_report_path(
    directory: Path,
    stem: str,
    suffix: str,
    run_id: str,
) -> Path:
    """Return a non-overwriting path inside directory, appending a suffix if needed."""
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate

    short_id = run_id.rsplit("_", 1)[-1]
    candidate = directory / f"{stem}_{short_id}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = directory / f"{stem}_{short_id}_{counter}{suffix}"
        counter += 1
    return candidate


def build_collection_report(
    run_id: str,
    execution_timestamp: str,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
) -> pd.DataFrame:
    """Build per-team collection status report using IDs and team names only."""
    columns = [
        "run_id",
        "execution_timestamp",
        "team_name",
        "spreadsheet_id",
        "status",
        "records_collected",
        "error_details",
    ]
    error_by_team = {
        str(err.get("team_name", "")).strip(): str(err.get("error", ""))
        for err in collection_errors
    }

    counts_by_team: dict[str, int] = {}
    if not df_collected.empty and "_source_team" in df_collected.columns:
        counts_by_team = (
            df_collected["_source_team"].astype(str).str.strip().value_counts().to_dict()
        )

    rows = []
    for team_name, info in registry.items():
        clean_team = str(team_name).strip()
        spreadsheet_id = str(info.get("spreadsheet_id", "")).strip()
        if clean_team in error_by_team:
            status = "FAILED"
            error_details = error_by_team[clean_team]
        else:
            status = "SUCCESS"
            error_details = ""
        rows.append({
            "run_id": run_id,
            "execution_timestamp": execution_timestamp,
            "team_name": clean_team,
            "spreadsheet_id": spreadsheet_id,
            "status": status,
            "records_collected": str(counts_by_team.get(clean_team, 0)),
            "error_details": error_details,
        })

    return pd.DataFrame(rows, columns=columns)


def build_validation_report(
    run_id: str,
    execution_timestamp: str,
    validation_report: dict,
) -> pd.DataFrame:
    """Build ID-only data validation report DataFrame from validate_collected_team_data()."""
    columns = [
        "run_id",
        "execution_timestamp",
        "issue_type",
        "source_team",
        "source_row_number",
        "employee_user_id",
        "evaluator_user_id",
        "relationship_type",
        "status",
        "details",
    ]
    rows: list[dict[str, str]] = []

    unexpected_cols = validation_report.get("unexpected_columns", [])
    if unexpected_cols:
        rows.append({
            "run_id": run_id,
            "execution_timestamp": execution_timestamp,
            "issue_type": "unexpected_columns",
            "source_team": "",
            "source_row_number": "",
            "employee_user_id": "",
            "evaluator_user_id": "",
            "relationship_type": "",
            "status": "WARNING",
            "details": f"Unexpected columns: {unexpected_cols}",
        })

    missing_cols = validation_report.get("missing_columns", [])
    if missing_cols:
        rows.append({
            "run_id": run_id,
            "execution_timestamp": execution_timestamp,
            "issue_type": "missing_columns",
            "source_team": "",
            "source_row_number": "",
            "employee_user_id": "",
            "evaluator_user_id": "",
            "relationship_type": "",
            "status": "FAILED",
            "details": f"Missing required columns: {missing_cols}",
        })

    issue_keys = (
        ("missing_employee_id", "Missing employee_user_id"),
        ("missing_evaluator_id", "Missing evaluator_user_id"),
        ("unknown_user_ids", "Unknown employee/evaluator ID or Invalid ID formula"),
        ("self_evaluations", "employee_user_id equals evaluator_user_id"),
        ("invalid_relationships", "Unsupported relationship_type"),
        ("duplicate_records", "Duplicate (employee_user_id, evaluator_user_id, relationship_type)"),
        ("wrong_team_records", "Employee belongs to a different team than _source_team"),
        ("incomplete_evaluations", "Missing relationship_type, status, or year"),
    )

    for key, detail_msg in issue_keys:
        df_issue = validation_report.get(key)
        if df_issue is None or df_issue.empty:
            continue
        for row in df_issue.to_dict("records"):
            rows.append({
                "run_id": run_id,
                "execution_timestamp": execution_timestamp,
                "issue_type": key,
                "source_team": str(row.get("_source_team", "")),
                "source_row_number": str(row.get("_source_row_number", "")),
                "employee_user_id": str(row.get("employee_user_id", "")),
                "evaluator_user_id": str(row.get("evaluator_user_id", "")),
                "relationship_type": str(row.get("relationship_type", "")),
                "status": "FAILED",
                "details": detail_msg,
            })

    if not rows:
        rows.append({
            "run_id": run_id,
            "execution_timestamp": execution_timestamp,
            "issue_type": "NONE",
            "source_team": "",
            "source_row_number": "",
            "employee_user_id": "",
            "evaluator_user_id": "",
            "relationship_type": "",
            "status": "PASSED",
            "details": "All validation checks passed",
        })

    return pd.DataFrame(rows, columns=columns)


def build_reconciliation_report(
    run_id: str,
    execution_timestamp: str,
    reconciliation: dict,
) -> pd.DataFrame:
    """Build ID-only record-level reconciliation audit report."""
    columns = [
        "run_id",
        "execution_timestamp",
        "employee_user_id",
        "evaluator_user_id",
        "relationship_type",
        "reconcile_status",
        "source_team",
        "details",
    ]
    rows: list[dict[str, str]] = []

    df_audit = reconciliation.get("df_audit_log")
    if df_audit is not None and not df_audit.empty:
        for row in df_audit.to_dict("records"):
            rows.append({
                "run_id": run_id,
                "execution_timestamp": execution_timestamp,
                "employee_user_id": str(row.get("employee_user_id", "")),
                "evaluator_user_id": str(row.get("evaluator_user_id", "")),
                "relationship_type": str(row.get("relationship_type", "")),
                "reconcile_status": str(row.get("_reconcile_status", "")),
                "source_team": str(row.get("_source_team", "")),
                "details": str(row.get("_changed_fields", "")),
            })

    df_conflicts = reconciliation.get("df_conflicts")
    if df_conflicts is not None and not df_conflicts.empty:
        for row in df_conflicts.to_dict("records"):
            rows.append({
                "run_id": run_id,
                "execution_timestamp": execution_timestamp,
                "employee_user_id": str(row.get("employee_user_id", "")),
                "evaluator_user_id": str(row.get("evaluator_user_id", "")),
                "relationship_type": str(row.get("relationship_type", "")),
                "reconcile_status": "CONFLICT",
                "source_team": str(row.get("_source_team", "")),
                "details": str(row.get("_conflict_reason", "")),
            })

    df_rejected = reconciliation.get("df_rejected")
    if df_rejected is not None and not df_rejected.empty:
        for row in df_rejected.to_dict("records"):
            rows.append({
                "run_id": run_id,
                "execution_timestamp": execution_timestamp,
                "employee_user_id": str(row.get("employee_user_id", "")),
                "evaluator_user_id": str(row.get("evaluator_user_id", "")),
                "relationship_type": str(row.get("relationship_type", "")),
                "reconcile_status": "REJECTED",
                "source_team": str(row.get("_source_team", "")),
                "details": str(row.get("_reject_reason", "")),
            })

    return pd.DataFrame(rows, columns=columns)


def build_export_report(
    run_id: str,
    execution_timestamp: str,
    df_final_export: pd.DataFrame,
    expected_headers: list[str] = FINAL_MASTER_EXPORT_COLUMNS,
    backup_path: Path | None = None,
) -> tuple[pd.DataFrame, str]:
    """Build final A:N export validation report and overall PASSED/FAILED status."""
    columns = [
        "run_id",
        "execution_timestamp",
        "check_name",
        "status",
        "metric_value",
        "details",
    ]
    col_count = int(df_final_export.shape[1])
    actual_headers = list(df_final_export.columns)
    headers_ok = actual_headers == list(expected_headers)

    missing_emp_ids = (
        int((df_final_export.iloc[:, 1].astype(str).str.strip() == "").sum())
        if col_count >= 2
        else len(df_final_export)
    )
    missing_peer_ids = (
        int((df_final_export.iloc[:, 10].astype(str).str.strip() == "").sum())
        if col_count >= 11
        else len(df_final_export)
    )

    checks = [
        {
            "check_name": "column_count_14",
            "status": "PASSED" if col_count == 14 else "FAILED",
            "metric_value": str(col_count),
            "details": "Expected exactly 14 columns (A:N)",
        },
        {
            "check_name": "header_exact_match",
            "status": "PASSED" if headers_ok else "FAILED",
            "metric_value": str(headers_ok),
            "details": "A1:N1 matches target worksheet headers",
        },
        {
            "check_name": "missing_employee_ids",
            "status": "PASSED" if missing_emp_ids == 0 else "FAILED",
            "metric_value": str(missing_emp_ids),
            "details": "Rows with blank Column B (ID)",
        },
        {
            "check_name": "missing_peer_ids",
            "status": "PASSED" if missing_peer_ids == 0 else "FAILED",
            "metric_value": str(missing_peer_ids),
            "details": "Rows with blank Column K (ID Peer)",
        },
    ]

    if backup_path is not None:
        backup_exists = backup_path.exists()
        checks.append({
            "check_name": "local_backup_saved",
            "status": "PASSED" if backup_exists else "FAILED",
            "metric_value": str(len(df_final_export)),
            "details": str(backup_path),
        })

    rows = [
        {
            "run_id": run_id,
            "execution_timestamp": execution_timestamp,
            **check,
        }
        for check in checks
    ]
    overall_status = (
        "PASSED" if all(c["status"] == "PASSED" for c in checks) else "FAILED"
    )
    return pd.DataFrame(rows, columns=columns), overall_status


def build_run_summary_record(
    run_id: str,
    execution_timestamp: str,
    df_collection_report: pd.DataFrame,
    reconciliation_summary: dict,
    df_final_export: pd.DataFrame,
    export_validation_status: str,
    sheets_reporting_status: str,
    sheets_reporting_errors: str = "",
) -> tuple[dict, pd.DataFrame]:
    """Create the JSON-serializable run summary dict and its 1-row DataFrame."""
    total_teams = len(df_collection_report)
    successful_teams = (
        int((df_collection_report["status"] == "SUCCESS").sum())
        if total_teams > 0
        else 0
    )
    failed_teams = (
        int((df_collection_report["status"] == "FAILED").sum())
        if total_teams > 0
        else 0
    )

    summary = {
        "run_id": run_id,
        "execution_timestamp": execution_timestamp,
        "total_teams_processed": total_teams,
        "successful_teams": successful_teams,
        "failed_teams": failed_teams,
        "total_records_collected": int(reconciliation_summary.get("collected_records", 0)),
        "total_records_updated": int(reconciliation_summary.get("updated_records", 0)),
        "total_unchanged_records": int(reconciliation_summary.get("unchanged_records", 0)),
        "total_added_records": int(reconciliation_summary.get("added_records", 0)),
        "total_excluded_unreturned_records": int(
            reconciliation_summary.get("excluded_unreturned_records", 0)
        ),
        "total_conflict_records": int(reconciliation_summary.get("conflict_rows", 0)),
        "total_rejected_records": int(reconciliation_summary.get("rejected_rows", 0)),
        "final_export_rows": int(len(df_final_export)),
        "export_validation_status": export_validation_status,
        "sheets_reporting_status": sheets_reporting_status,
        "sheets_reporting_errors": sheets_reporting_errors,
    }
    return summary, pd.DataFrame([summary])


def save_and_publish_execution_reports(
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation: dict,
    df_final_export: pd.DataFrame,
    expected_headers: list[str] = FINAL_MASTER_EXPORT_COLUMNS,
    backup_path: Path | None = None,
    reports_dir: Path = REPORTS_DIR,
    gc: gspread.Client | None = None,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
    enable_sheets_upload: bool = False,
    run_context: dict[str, str] | None = None,
) -> dict:
    """Generate reports once, save locally under reports/, and optionally append to Google Sheets."""
    ctx = run_context or generate_run_context()
    run_id = ctx["run_id"]
    exec_ts = ctx["execution_timestamp"]
    ts_slug = ctx["timestamp_slug"]

    df_collection = build_collection_report(
        run_id, exec_ts, registry, df_collected, collection_errors
    )
    df_validation = build_validation_report(run_id, exec_ts, validation_report)
    df_reconciliation = build_reconciliation_report(run_id, exec_ts, reconciliation)
    df_export, export_status = build_export_report(
        run_id,
        exec_ts,
        df_final_export,
        expected_headers=expected_headers,
        backup_path=backup_path,
    )

    # 1. Save local CSV reports first (never overwrite existing files)
    local_paths = {
        "collection": _unique_report_path(
            reports_dir / "collection", f"collection_{ts_slug}", ".csv", run_id
        ),
        "validation": _unique_report_path(
            reports_dir / "validation", f"validation_{ts_slug}", ".csv", run_id
        ),
        "reconciliation": _unique_report_path(
            reports_dir / "reconciliation", f"reconciliation_{ts_slug}", ".csv", run_id
        ),
        "export": _unique_report_path(
            reports_dir / "export", f"export_{ts_slug}", ".csv", run_id
        ),
    }
    report_frames = {
        "collection": df_collection,
        "validation": df_validation,
        "reconciliation": df_reconciliation,
        "export": df_export,
    }
    for key, frame in report_frames.items():
        frame.to_csv(local_paths[key], index=False, encoding="utf-8-sig")

    # 2. Optionally append the exact same DataFrames to Google Sheets
    sheets_results: dict[str, dict] = {}
    sheets_status = "DISABLED"
    sheets_errors = ""
    report_sh = None

    if enable_sheets_upload:
        if not report_spreadsheet_id:
            _load_dotenv(BASE_DIR / ".env")
            report_spreadsheet_id = os.getenv("REPORT_SPREADSHEET_ID", "").strip()
        if not report_spreadsheet_id:
            sheets_status = "FAILED"
            sheets_errors = "REPORT_SPREADSHEET_ID is not configured."
        elif gc is None:
            sheets_status = "FAILED"
            sheets_errors = "Google Sheets client (gc) is None."
        else:
            try:
                report_sh = gc.open_by_key(report_spreadsheet_id)
                for key in ("collection", "validation", "reconciliation", "export"):
                    ws_name = REPORT_WORKSHEET_NAMES[key]
                    sheets_results[key] = append_dataframe_to_worksheet(
                        report_sh, ws_name, report_frames[key], run_id=run_id
                    )
                sheets_status = "SUCCESS"
            except Exception as error:
                sheets_status = "FAILED"
                sheets_errors = str(error)

    summary, df_summary = build_run_summary_record(
        run_id=run_id,
        execution_timestamp=exec_ts,
        df_collection_report=df_collection,
        reconciliation_summary=reconciliation.get("summary", {}),
        df_final_export=df_final_export,
        export_validation_status=export_status,
        sheets_reporting_status=sheets_status,
        sheets_reporting_errors=sheets_errors,
    )

    if enable_sheets_upload and sheets_status == "SUCCESS" and report_sh is not None:
        try:
            sheets_results["summary"] = append_dataframe_to_worksheet(
                report_sh, REPORT_WORKSHEET_NAMES["summary"], df_summary, run_id=run_id
            )
        except Exception as error:
            sheets_status = "PARTIAL_FAILURE"
            sheets_errors = str(error)
            summary["sheets_reporting_status"] = sheets_status
            summary["sheets_reporting_errors"] = sheets_errors

    summary_path = _unique_report_path(
        reports_dir, f"run_summary_{ts_slug}", ".json", run_id
    )
    with summary_path.open("w", encoding="utf-8") as file:
        json.dump(summary, file, indent=4, ensure_ascii=False)
    local_paths["summary"] = summary_path

    return {
        "run_id": run_id,
        "execution_timestamp": exec_ts,
        "local_paths": local_paths,
        "summary": summary,
        "sheets_results": sheets_results,
        "reports": {**report_frames, "summary": df_summary},
    }
