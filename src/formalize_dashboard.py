"""Streamlit-independent backend adapter for Tab 2 (Formalize Outputs & Master Sheet)."""

import copy
from datetime import datetime
import hashlib
import hmac
import io
import json
import math
from pathlib import Path
import secrets
import time
from typing import IO, Callable

import gspread
import pandas as pd

from src.config import (
    CHECKPOINTS_DIR,
    EVALUATION_COLUMNS,
    EXPORTS_DIR,
    FINAL_MASTER_SPREADSHEET_ID,
    FINAL_MASTER_WORKSHEET_GID,
    REPORT_SPREADSHEET_ID,
    REPORTS_DIR,
)
from src.export_builder import (
    build_master_export_dataframe,
    inspect_target_worksheet_schema,
    save_local_export_backup,
    upload_master_export_a_to_n,
)
from src.master_reconciliation import (
    load_master_checkpoints,
    reconcile_master_evaluations,
)
from src.reporting import generate_run_context, save_and_publish_execution_reports
from src.sheets_client import call_with_429_retry, read_worksheet_values_with_retry
from src.team_collection import (
    is_template_or_empty_evaluation_row,
    validate_collected_team_data,
)

REQUIRED_STANDARDIZED_USER_COLUMNS = [
    "user_id",
    "user_eng_name",
    "user_supervisor_id",
    "role",
    "club",
    "team",
    "unit",
    "status",
]
REQUIRED_MASTER_BASELINE_COLUMNS = list(EVALUATION_COLUMNS)
_COLLECTION_METADATA_COLUMNS = ["_source_team", "_source_spreadsheet_id", "_source_row_number"]
_RETRY_SEAL_KEY = secrets.token_bytes(32)


def assert_admin_role(role: str | None, operation: str = "this operation") -> None:
    """Enforce Admin-only access at the backend operation boundary."""
    if role != "admin":
        raise PermissionError(f"Admin authorization required for {operation}.")


def _normalize_dataframe_strings(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out.columns = [str(c).strip() for c in out.columns]
    for col in out.columns:
        out[col] = out[col].apply(
            lambda v: ""
            if v is None or (isinstance(v, float) and pd.isna(v))
            else str(v).strip()
        )
    return out


def validate_and_normalize_checkpoints(
    df_users: pd.DataFrame,
    df_master: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Validate checkpoint schemas and preserve all employee IDs as stripped strings."""
    users_norm = _normalize_dataframe_strings(df_users)
    master_norm = _normalize_dataframe_strings(df_master)

    missing_user_cols = [
        col for col in REQUIRED_STANDARDIZED_USER_COLUMNS if col not in users_norm.columns
    ]
    if missing_user_cols:
        raise ValueError(
            f"standardized_users checkpoint missing required columns: {missing_user_cols}"
        )
    if users_norm.empty or users_norm["user_id"].eq("").all():
        raise ValueError("standardized_users checkpoint is empty or has no valid user_id values.")

    missing_master_cols = [
        col for col in REQUIRED_MASTER_BASELINE_COLUMNS if col not in master_norm.columns
    ]
    if missing_master_cols:
        raise ValueError(
            f"master_relationships checkpoint missing required columns: {missing_master_cols}"
        )
    if master_norm.empty or master_norm["employee_user_id"].eq("").all():
        raise ValueError(
            "master_relationships checkpoint is empty or has no valid employee_user_id values."
        )

    return users_norm, master_norm


def load_checkpoints_from_local(
    checkpoint_dir: Path = CHECKPOINTS_DIR,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load and validate local checkpoint CSVs without modifying notebook outputs."""
    expected_files = ("standardized_users.csv", "master_relationships.csv")
    missing_files = [name for name in expected_files if not (checkpoint_dir / name).exists()]
    if missing_files:
        raise FileNotFoundError(
            f"Missing local checkpoint file(s) in '{checkpoint_dir}': {', '.join(missing_files)}. "
            "Run notebooks/01_process_and_distribute.ipynb first."
        )
    df_users, df_master = load_master_checkpoints(checkpoint_dir=checkpoint_dir)
    return validate_and_normalize_checkpoints(df_users, df_master)


def _read_csv_source_as_str(source: IO[bytes] | bytes | Path) -> pd.DataFrame:
    if isinstance(source, Path):
        return pd.read_csv(source, dtype=str, keep_default_na=False)
    if isinstance(source, (bytes, bytearray)):
        return pd.read_csv(io.BytesIO(source), dtype=str, keep_default_na=False)
    if hasattr(source, "seek"):
        source.seek(0)
    return pd.read_csv(source, dtype=str, keep_default_na=False)


def load_checkpoints_from_uploads(
    users_source: IO[bytes] | bytes | Path,
    master_source: IO[bytes] | bytes | Path,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Parse and validate uploaded checkpoint CSVs while preserving leading-zero IDs."""
    df_users = _read_csv_source_as_str(users_source)
    df_master = _read_csv_source_as_str(master_source)
    return validate_and_normalize_checkpoints(df_users, df_master)


def collect_teams_with_progress(
    gc: gspread.Client,
    registry: dict,
    worksheet_name: str = "master_evaluations",
    delay_seconds: float = 1.2,
    max_retries: int = 5,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> tuple[pd.DataFrame, list[dict[str, str]]]:
    """Collect master_evaluations across registered teams with bounded retries & progress."""
    if max_retries < 1:
        raise ValueError("max_retries must be >= 1 for bounded retry behavior.")

    collected_frames: list[pd.DataFrame] = []
    errors: list[dict[str, str]] = []
    items = list(registry.items())
    total = len(items)

    for idx, (team_name, info) in enumerate(items):
        spreadsheet_id = str(info.get("spreadsheet_id", "")).strip()
        if not spreadsheet_id:
            errors.append({
                "team_name": team_name,
                "spreadsheet_id": "",
                "error": "Missing spreadsheet_id in registry",
            })
            if progress_callback is not None:
                progress_callback(idx + 1, total, team_name)
            continue

        try:
            df_raw = read_worksheet_values_with_retry(
                gc=gc,
                spreadsheet_id=spreadsheet_id,
                tab_name=worksheet_name,
                max_retries=max_retries,
                retry_forever=False,
            )
            if not df_raw.empty:
                missing_cols = [
                    col for col in EVALUATION_COLUMNS if col not in df_raw.columns
                ]
                if missing_cols:
                    errors.append({
                        "team_name": team_name,
                        "spreadsheet_id": spreadsheet_id,
                        "error": f"Missing required columns: {missing_cols}",
                    })
                else:
                    df_team = df_raw.copy()
                    df_team["_source_row_number"] = [
                        str(row_i + 2) for row_i in range(len(df_team))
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

        if progress_callback is not None:
            progress_callback(idx + 1, total, team_name)
        if delay_seconds > 0 and idx < total - 1:
            time.sleep(delay_seconds)

    if not collected_frames:
        return pd.DataFrame(columns=EVALUATION_COLUMNS + _COLLECTION_METADATA_COLUMNS), errors

    df_all = pd.concat(collected_frames, ignore_index=True).fillna("")
    ordered_cols = (
        list(EVALUATION_COLUMNS)
        + [
            c
            for c in df_all.columns
            if c not in EVALUATION_COLUMNS and c not in _COLLECTION_METADATA_COLUMNS
        ]
        + [c for c in _COLLECTION_METADATA_COLUMNS if c in df_all.columns]
    )
    return df_all[ordered_cols], errors


def run_formalize_validation_and_reconciliation(
    df_collected: pd.DataFrame,
    df_master_baseline: pd.DataFrame,
    df_standardized_users: pd.DataFrame,
    include_unreturned: bool = False,
    include_conflicted_baseline: bool = False,
) -> dict:
    """Orchestrate existing validation and reconciliation logic without duplication."""
    validation_report = validate_collected_team_data(df_collected, df_standardized_users)
    reconciliation_result = reconcile_master_evaluations(
        df_master_baseline=df_master_baseline,
        df_collected=df_collected,
        df_standardized_users=df_standardized_users,
        include_unreturned=include_unreturned,
        include_conflicted_baseline=include_conflicted_baseline,
    )
    return {
        "validation": validation_report,
        "reconciliation": reconciliation_result,
    }


def _normalize_sheet_rows(rows: list[list], width: int) -> list[list[str]]:
    normalized: list[list[str]] = []
    for row in rows:
        padded = [
            "" if val is None else str(val)
            for val in (list(row) + [""] * width)[:width]
        ]
        normalized.append(padded)
    while normalized and all(cell == "" for cell in normalized[-1]):
        normalized.pop()
    return normalized


def compute_export_batch_hash(df_export: pd.DataFrame) -> str:
    """Compute a deterministic SHA-256 digest of the prepared A:N export payload."""
    headers = [str(c) for c in df_export.columns]
    body = df_export.fillna("").astype(str).values.tolist()
    payload = json.dumps({"headers": headers, "rows": body}, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_or_create_batch_run_context(
    df_export: pd.DataFrame,
    previous_batch: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Reuse run_id only when the prepared export batch hash is identical."""
    batch_hash = compute_export_batch_hash(df_export)
    if (
        isinstance(previous_batch, dict)
        and previous_batch.get("batch_hash") == batch_hash
        and isinstance(previous_batch.get("run_context"), dict)
        and previous_batch["run_context"].get("run_id")
    ):
        return {
            "batch_hash": batch_hash,
            "run_context": dict(previous_batch["run_context"]),
            "reused": True,
        }
    return {
        "batch_hash": batch_hash,
        "run_context": generate_run_context(now=now),
        "reused": False,
    }


def capture_destination_state(
    gc: gspread.Client,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    max_retries: int = 5,
) -> dict:
    """Read live A:N values and O:Z headers from the destination Master worksheet."""
    schema_info = inspect_target_worksheet_schema(
        gc,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )
    sh = call_with_429_retry(gc.open_by_key, spreadsheet_id, max_retries=max_retries)
    ws = sh.get_worksheet_by_id(worksheet_gid)
    if ws is None:
        raise ValueError(
            f"Worksheet GID {worksheet_gid} not found in spreadsheet '{spreadsheet_id}'."
        )

    raw_a_to_n = call_with_429_retry(
        ws.get,
        "A1:N",
        value_render_option="FORMATTED_VALUE",
        max_retries=max_retries,
    )
    raw_o_to_z_headers = call_with_429_retry(
        ws.get,
        "O1:Z1",
        value_render_option="FORMATTED_VALUE",
        max_retries=max_retries,
    )

    norm_a_to_n = _normalize_sheet_rows(raw_a_to_n or [], 14)
    headers_a_to_n = norm_a_to_n[0] if norm_a_to_n else list(schema_info.get("headers_a_to_n", []))
    body_rows_a_to_n = norm_a_to_n[1:] if len(norm_a_to_n) > 1 else []
    headers_o_plus = (
        [str(c) for c in raw_o_to_z_headers[0]]
        if raw_o_to_z_headers and raw_o_to_z_headers[0]
        else list(schema_info.get("extra_headers_o_plus", []))
    )

    content_hash = hashlib.sha256(
        json.dumps(
            {
                "headers_a_to_n": headers_a_to_n,
                "body_rows_a_to_n": body_rows_a_to_n,
                "headers_o_plus": headers_o_plus,
            },
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()

    return {
        "spreadsheet_title": schema_info["spreadsheet_title"],
        "worksheet_title": schema_info["worksheet_title"],
        "worksheet_gid": schema_info["worksheet_gid"],
        "row_count": schema_info["row_count"],
        "col_count": schema_info["col_count"],
        "headers_a_to_n": headers_a_to_n,
        "headers_o_plus": headers_o_plus,
        "populated_body_rows": len(body_rows_a_to_n),
        "body_rows_a_to_n": body_rows_a_to_n,
        "content_hash": content_hash,
    }


def prepare_master_export_preview(
    gc: gspread.Client,
    reconciliation_result: dict,
    df_standardized_users: pd.DataFrame,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    previous_batch: dict | None = None,
) -> dict:
    """Build the 14-column A:N export, inspect destination state, and assign batch run_id."""
    df_export = build_master_export_dataframe(
        reconciliation_result["df_updated_master"],
        df_standardized_users,
    )
    destination_snapshot = capture_destination_state(
        gc,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )
    schema_match = destination_snapshot["headers_a_to_n"] == list(df_export.columns)
    batch_info = get_or_create_batch_run_context(df_export, previous_batch=previous_batch)

    return {
        "df_export": df_export,
        "destination_snapshot": destination_snapshot,
        "schema_match": schema_match,
        "batch_info": batch_info,
    }


def execute_protected_master_sync(
    role: str | None,
    confirmed: bool,
    gc: gspread.Client,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
    df_export: pd.DataFrame,
    expected_destination_snapshot: dict,
    batch_info: dict,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
    enable_sheets_reporting: bool = True,
    ack_partial_collection: bool = False,
    export_dir: Path = EXPORTS_DIR,
    reports_dir: Path = REPORTS_DIR,
) -> dict:
    """Safely synchronize A:N to the Master Google Sheet with pre/post verification."""
    assert_admin_role(role, "Master Google Sheet Synchronization")
    if not confirmed:
        raise PermissionError(
            "Explicit administrator confirmation is required before writing to the Master Google Sheet."
        )
    if collection_errors and not ack_partial_collection:
        raise PermissionError(
            "Partial collection detected: explicit administrator acknowledgment is required "
            "before synchronizing with failed teams."
        )

    live_before = capture_destination_state(
        gc,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )
    if (
        live_before["content_hash"] != expected_destination_snapshot.get("content_hash")
        or live_before["headers_o_plus"] != expected_destination_snapshot.get("headers_o_plus")
    ):
        raise RuntimeError(
            "Stale destination detected: the Master Google Sheet changed after your preview. "
            "Re-run preview before synchronizing."
        )

    if live_before["headers_a_to_n"] != list(df_export.columns):
        raise ValueError(
            "Target worksheet A1:N1 headers do not match df_export columns. "
            f"Sheet={live_before['headers_a_to_n']} | Export={list(df_export.columns)}"
        )

    backup_path = save_local_export_backup(df_export, export_dir=export_dir)
    upload_master_export_a_to_n(
        gc=gc,
        df_export=df_export,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )

    live_after = capture_destination_state(
        gc,
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
    )
    expected_body = _normalize_sheet_rows(
        df_export.fillna("").astype(str).values.tolist(),
        14,
    )
    actual_body = live_after["body_rows_a_to_n"]

    headers_match = live_after["headers_a_to_n"] == list(df_export.columns)
    o_to_z_intact = live_after["headers_o_plus"] == expected_destination_snapshot.get("headers_o_plus")
    values_match = actual_body == expected_body
    verification_passed = headers_match and o_to_z_intact and values_match

    verification = {
        "passed": verification_passed,
        "headers_match": headers_match,
        "o_to_z_intact": o_to_z_intact,
        "values_match": values_match,
        "expected_rows": len(expected_body),
        "actual_rows": len(actual_body),
    }

    report_result, report_error, reporting_ok = _publish_reports_for_sync(
        gc=gc,
        registry=registry,
        df_collected=df_collected,
        collection_errors=collection_errors,
        validation_report=validation_report,
        reconciliation_result=reconciliation_result,
        df_export=df_export,
        backup_path=backup_path,
        batch_info=batch_info,
        report_spreadsheet_id=report_spreadsheet_id,
        enable_sheets_reporting=enable_sheets_reporting,
        reports_dir=reports_dir,
    )

    if verification_passed and reporting_ok:
        overall_status = "SUCCESS"
    elif not verification_passed:
        overall_status = "VERIFICATION_FAILED"
    else:
        overall_status = "PARTIAL_FAILURE"

    retry_context = (
        _build_verified_retry_context(
            run_id=batch_info["run_context"]["run_id"],
            batch_hash=batch_info["batch_hash"],
            backup_path=backup_path,
            spreadsheet_id=spreadsheet_id,
            worksheet_gid=worksheet_gid,
            report_spreadsheet_id=report_spreadsheet_id,
            verification=verification,
            batch_info=batch_info,
            registry=registry,
            df_collected=df_collected,
            collection_errors=collection_errors,
            validation_report=validation_report,
            reconciliation_result=reconciliation_result,
        )
        if overall_status == "PARTIAL_FAILURE"
        else None
    )

    return {
        "status": overall_status,
        "run_id": batch_info["run_context"]["run_id"],
        "batch_hash": batch_info["batch_hash"],
        "backup_path": backup_path,
        "verification": verification,
        "report_result": report_result,
        "report_error": report_error,
        "retry_context": retry_context,
    }


def _canonicalize_for_hash(value: object) -> object:
    """Deterministically serialize supported Python/pandas structures or fail closed."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return {"__float__": "NaN"}
        if math.isinf(value):
            raise TypeError("Infinite float values are not supported in reporting payload fingerprint.")
        return value
    if isinstance(value, Path):
        return {"__path__": str(value)}
    if isinstance(value, pd.DataFrame):
        return {
            "__dataframe__": True,
            "columns": [str(c) for c in value.columns],
            "rows": [
                [
                    "" if (cell is None or (isinstance(cell, float) and pd.isna(cell))) else str(cell)
                    for cell in row
                ]
                for row in value.itertuples(index=False, name=None)
            ],
        }
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda item: str(item[0]))
        out: dict[str, object] = {}
        for k, v in items:
            sk = str(k)
            if sk in out:
                raise TypeError(f"Duplicate stringified dict key '{sk}' in reporting payload.")
            out[sk] = _canonicalize_for_hash(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_canonicalize_for_hash(item) for item in value]
    if isinstance(value, (set, frozenset)):
        serialized = [_canonicalize_for_hash(item) for item in value]
        return sorted(serialized, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    raise TypeError(f"Unsupported type in reporting payload fingerprint: {type(value).__name__}")


def _clone_reporting_value(value: object) -> object:
    """Deep-clone nested dicts/lists/DataFrames so caller mutations cannot affect snapshots."""
    if isinstance(value, pd.DataFrame):
        return value.copy(deep=True)
    if isinstance(value, dict):
        return {k: _clone_reporting_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_reporting_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_clone_reporting_value(item) for item in value)
    return copy.deepcopy(value)


def _compute_reporting_payload_hash(
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
    batch_info: dict,
    report_spreadsheet_id: str,
) -> str:
    canonical = _canonicalize_for_hash({
        "registry": registry,
        "df_collected": df_collected,
        "collection_errors": collection_errors,
        "validation_report": validation_report,
        "reconciliation_result": reconciliation_result,
        "batch_info": {
            "batch_hash": batch_info.get("batch_hash", ""),
            "run_context": batch_info.get("run_context", {}),
            "reused": bool(batch_info.get("reused", False)),
        },
        "report_spreadsheet_id": str(report_spreadsheet_id),
    })
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compute_retry_seal(
    run_id: str,
    batch_hash: str,
    report_payload_hash: str,
    backup_path: Path,
    spreadsheet_id: str,
    worksheet_gid: int,
    report_spreadsheet_id: str,
) -> str:
    payload = json.dumps(
        {
            "run_id": run_id,
            "batch_hash": batch_hash,
            "report_payload_hash": report_payload_hash,
            "backup_path": str(backup_path),
            "spreadsheet_id": spreadsheet_id,
            "worksheet_gid": int(worksheet_gid),
            "report_spreadsheet_id": str(report_spreadsheet_id),
            "verified": True,
        },
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hmac.new(_RETRY_SEAL_KEY, payload, hashlib.sha256).hexdigest()


def _build_verified_retry_context(
    run_id: str,
    batch_hash: str,
    backup_path: Path,
    spreadsheet_id: str,
    worksheet_gid: int,
    report_spreadsheet_id: str,
    verification: dict,
    batch_info: dict,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
) -> dict:
    batch_copy = {
        "batch_hash": batch_info["batch_hash"],
        "run_context": dict(batch_info["run_context"]),
        "reused": bool(batch_info.get("reused", False)),
    }
    report_payload_hash = _compute_reporting_payload_hash(
        registry=registry,
        df_collected=df_collected,
        collection_errors=collection_errors,
        validation_report=validation_report,
        reconciliation_result=reconciliation_result,
        batch_info=batch_copy,
        report_spreadsheet_id=report_spreadsheet_id,
    )
    snapshot = {
        "registry": _clone_reporting_value(registry),
        "df_collected": _clone_reporting_value(df_collected),
        "collection_errors": _clone_reporting_value(collection_errors),
        "validation_report": _clone_reporting_value(validation_report),
        "reconciliation_result": _clone_reporting_value(reconciliation_result),
    }
    return {
        "run_id": run_id,
        "batch_hash": batch_hash,
        "report_payload_hash": report_payload_hash,
        "backup_path": str(backup_path),
        "spreadsheet_id": spreadsheet_id,
        "worksheet_gid": int(worksheet_gid),
        "report_spreadsheet_id": str(report_spreadsheet_id),
        "verification": dict(verification),
        "batch_info": batch_copy,
        "snapshot": snapshot,
        "seal": _compute_retry_seal(
            run_id=run_id,
            batch_hash=batch_hash,
            report_payload_hash=report_payload_hash,
            backup_path=backup_path,
            spreadsheet_id=spreadsheet_id,
            worksheet_gid=worksheet_gid,
            report_spreadsheet_id=report_spreadsheet_id,
        ),
    }


def _publish_reports_for_sync(
    gc: gspread.Client,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
    df_export: pd.DataFrame,
    backup_path: Path,
    batch_info: dict,
    report_spreadsheet_id: str,
    enable_sheets_reporting: bool,
    reports_dir: Path,
) -> tuple[dict | None, str | None, bool]:
    report_error: str | None = None
    report_result: dict | None = None
    try:
        report_result = save_and_publish_execution_reports(
            registry=registry,
            df_collected=df_collected,
            collection_errors=collection_errors,
            validation_report=validation_report,
            reconciliation=reconciliation_result,
            df_final_export=df_export,
            backup_path=backup_path,
            reports_dir=reports_dir,
            gc=gc,
            report_spreadsheet_id=report_spreadsheet_id,
            enable_sheets_upload=enable_sheets_reporting,
            run_context=batch_info["run_context"],
        )
    except Exception as exc:
        report_error = f"{type(exc).__name__}: {exc}"

    summary = report_result.get("summary", {}) if isinstance(report_result, dict) else {}
    sheets_status = str(summary.get("sheets_reporting_status", "FAILED"))
    sheets_errors = str(summary.get("sheets_reporting_errors", "")).strip()
    if report_error is None and sheets_errors:
        report_error = sheets_errors

    if report_error is not None and not enable_sheets_reporting:
        reporting_ok = False
    elif not enable_sheets_reporting:
        reporting_ok = report_error is None and sheets_status == "DISABLED"
    else:
        reporting_ok = report_error is None and sheets_status == "SUCCESS"

    return report_result, report_error, reporting_ok


def retry_execution_reports(
    role: str | None,
    previous_sync_result: dict | None,
    gc: gspread.Client,
    registry: dict,
    df_collected: pd.DataFrame,
    collection_errors: list[dict],
    validation_report: dict,
    reconciliation_result: dict,
    df_export: pd.DataFrame,
    spreadsheet_id: str = FINAL_MASTER_SPREADSHEET_ID,
    worksheet_gid: int = FINAL_MASTER_WORKSHEET_GID,
    report_spreadsheet_id: str = REPORT_SPREADSHEET_ID,
    enable_sheets_reporting: bool = True,
    reports_dir: Path = REPORTS_DIR,
) -> dict:
    """Retry report publishing only after a verified Master write without touching Master A:N."""
    assert_admin_role(role, "Retry Execution Reports")

    if not isinstance(previous_sync_result, dict):
        raise PermissionError("Verified execution context is required to retry execution reports.")

    retry_ctx = previous_sync_result.get("retry_context")
    if not isinstance(retry_ctx, dict):
        raise PermissionError(
            "Cannot retry execution reports without a verified partial-failure retry_context."
        )

    verification = retry_ctx.get("verification")
    if not isinstance(verification, dict) or verification.get("passed") is not True:
        raise PermissionError("Cannot retry reports because the Master write was not verified.")

    run_id = str(retry_ctx.get("run_id", ""))
    batch_hash = str(retry_ctx.get("batch_hash", ""))
    report_payload_hash = str(retry_ctx.get("report_payload_hash", ""))
    backup_path_str = str(retry_ctx.get("backup_path", ""))
    sealed_report_sid = str(retry_ctx.get("report_spreadsheet_id", ""))
    if not run_id or not batch_hash or not report_payload_hash or not backup_path_str:
        raise ValueError(
            "Incomplete verified retry_context; missing run_id, batch_hash, report_payload_hash, or backup_path."
        )

    if str(report_spreadsheet_id) != sealed_report_sid:
        raise PermissionError("Report spreadsheet destination does not match verified retry_context.")

    expected_seal = _compute_retry_seal(
        run_id=run_id,
        batch_hash=batch_hash,
        report_payload_hash=report_payload_hash,
        backup_path=Path(backup_path_str),
        spreadsheet_id=spreadsheet_id,
        worksheet_gid=worksheet_gid,
        report_spreadsheet_id=sealed_report_sid,
    )
    if not hmac.compare_digest(expected_seal, str(retry_ctx.get("seal", ""))):
        raise PermissionError("Invalid or mismatched verified retry_context seal.")

    batch_info = retry_ctx.get("batch_info")
    snapshot = retry_ctx.get("snapshot")
    if not isinstance(batch_info, dict) or not isinstance(snapshot, dict):
        raise ValueError("Malformed verified retry_context; missing batch_info or snapshot.")

    snapshot_payload_hash = _compute_reporting_payload_hash(
        registry=snapshot.get("registry"),
        df_collected=snapshot.get("df_collected"),
        collection_errors=snapshot.get("collection_errors"),
        validation_report=snapshot.get("validation_report"),
        reconciliation_result=snapshot.get("reconciliation_result"),
        batch_info=batch_info,
        report_spreadsheet_id=sealed_report_sid,
    )
    if not hmac.compare_digest(snapshot_payload_hash, report_payload_hash):
        raise PermissionError("Verified retry_context snapshot failed integrity check.")

    actual_batch_hash = compute_export_batch_hash(df_export)
    if actual_batch_hash != batch_hash:
        raise ValueError(
            "Export payload changed since the verified Master write; start a new preview/sync instead."
        )

    caller_payload_hash = _compute_reporting_payload_hash(
        registry=registry,
        df_collected=df_collected,
        collection_errors=collection_errors,
        validation_report=validation_report,
        reconciliation_result=reconciliation_result,
        batch_info=batch_info,
        report_spreadsheet_id=report_spreadsheet_id,
    )
    if not hmac.compare_digest(caller_payload_hash, report_payload_hash):
        raise ValueError(
            "Reporting inputs do not match the verified execution context; retry rejected."
        )

    backup_path = Path(backup_path_str)

    report_result, report_error, reporting_ok = _publish_reports_for_sync(
        gc=gc,
        registry=_clone_reporting_value(snapshot["registry"]),
        df_collected=_clone_reporting_value(snapshot["df_collected"]),
        collection_errors=_clone_reporting_value(snapshot["collection_errors"]),
        validation_report=_clone_reporting_value(snapshot["validation_report"]),
        reconciliation_result=_clone_reporting_value(snapshot["reconciliation_result"]),
        df_export=df_export,
        backup_path=backup_path,
        batch_info=batch_info,
        report_spreadsheet_id=sealed_report_sid,
        enable_sheets_reporting=enable_sheets_reporting,
        reports_dir=reports_dir,
    )

    overall_status = "SUCCESS" if reporting_ok else "PARTIAL_FAILURE"
    return {
        "status": overall_status,
        "run_id": run_id,
        "batch_hash": batch_hash,
        "backup_path": backup_path,
        "verification": dict(verification),
        "report_result": report_result,
        "report_error": report_error,
        "retry_context": retry_ctx if overall_status == "PARTIAL_FAILURE" else None,
    }


def compute_reconcile_input_hash(
    df_users: pd.DataFrame | None,
    df_master_baseline: pd.DataFrame | None,
    df_collected: pd.DataFrame | None,
    include_unreturned: bool,
    include_conflicted_baseline: bool,
) -> str:
    """Compute a deterministic fingerprint of Step 2 inputs and options."""
    if df_users is None or df_master_baseline is None or df_collected is None:
        return ""
    canonical = _canonicalize_for_hash({
        "df_users": df_users,
        "df_master_baseline": df_master_baseline,
        "df_collected": df_collected,
        "include_unreturned": bool(include_unreturned),
        "include_conflicted_baseline": bool(include_conflicted_baseline),
    })
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_preview_source_hash(
    reconciliation: dict | None,
    df_users: pd.DataFrame | None,
) -> str:
    """Compute a deterministic fingerprint of the reconciliation + user baseline inputs to preview."""
    if not isinstance(reconciliation, dict) or df_users is None:
        return ""
    canonical = _canonicalize_for_hash({
        "reconciliation": reconciliation,
        "df_users": df_users,
    })
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _count_blocking_validation_errors(validation_report: dict | None) -> int:
    if not isinstance(validation_report, dict):
        return 0
    v_sum = validation_report.get("summary", {})
    blocking_keys = (
        "missing_columns_count",
        "missing_employee_id",
        "missing_evaluator_id",
        "unknown_user_ids",
        "self_evaluations",
        "invalid_relationships",
    )
    return sum(int(v_sum.get(k, 0) or 0) for k in blocking_keys)


def evaluate_step4_readiness(
    role: str | None,
    df_users: pd.DataFrame | None,
    df_master_baseline: pd.DataFrame | None,
    df_collected: pd.DataFrame | None,
    registry: dict | None,
    collection_errors: list[dict] | None,
    validation_reconcile: dict | None,
    include_unreturned: bool,
    include_conflicted_baseline: bool,
    reconcile_input_hash: str | None,
    export_preview: dict | None,
    preview_reconcile_hash: str | None,
    ack_partial_collection: bool = False,
    ack_conflicts: bool = False,
    ack_rejected: bool = False,
) -> dict:
    """Evaluate all Step 4 prerequisites, blocking issues, and required acknowledgments."""
    blocking_reasons: list[str] = []
    required_acks: list[str] = []

    if role != "admin":
        blocking_reasons.append("Admin authorization is required.")
    if df_users is None or df_master_baseline is None:
        blocking_reasons.append("Valid baseline checkpoints (standardized_users & master_relationships) are required.")
    if df_collected is None:
        blocking_reasons.append("Team collection results are required.")
    if not isinstance(registry, dict) or not registry:
        blocking_reasons.append("Team registry from collection is missing.")

    expected_rec_hash = compute_reconcile_input_hash(
        df_users, df_master_baseline, df_collected, include_unreturned, include_conflicted_baseline
    )
    if validation_reconcile is None:
        blocking_reasons.append("Validation and reconciliation results are required.")
    elif not expected_rec_hash or reconcile_input_hash != expected_rec_hash:
        blocking_reasons.append(
            "Validation/reconciliation results are stale for the current checkpoints, collection, or options."
        )

    validation = validation_reconcile.get("validation", {}) if isinstance(validation_reconcile, dict) else {}
    reconciliation = validation_reconcile.get("reconciliation", {}) if isinstance(validation_reconcile, dict) else {}
    r_sum = reconciliation.get("summary", {}) if isinstance(reconciliation, dict) else {}

    blocking_val_count = _count_blocking_validation_errors(validation)
    if blocking_val_count > 0:
        blocking_reasons.append(
            f"Blocking validation errors remain ({blocking_val_count} issue(s)). Fix team data and re-collect."
        )

    errs = list(collection_errors or [])
    if errs and not ack_partial_collection:
        required_acks.append(
            f"Partial collection ({len(errs)} failed team(s)) must be explicitly acknowledged."
        )

    conflict_count = int(r_sum.get("conflict_rows", 0) or 0)
    if conflict_count > 0 and not ack_conflicts:
        required_acks.append(
            f"Reconciliation conflicts ({conflict_count} row(s)) must be explicitly reviewed and acknowledged."
        )

    rejected_count = int(r_sum.get("rejected_rows", 0) or 0)
    if rejected_count > 0 and not ack_rejected:
        required_acks.append(
            f"Rejected rows ({rejected_count} row(s)) must be explicitly reviewed and acknowledged."
        )

    can_preview = len(blocking_reasons) == 0 and len(required_acks) == 0

    preview_reasons: list[str] = []
    if export_preview is None:
        preview_reasons.append("Generate the Master export preview before synchronizing.")
    else:
        expected_prev_hash = compute_preview_source_hash(reconciliation, df_users)
        if not expected_prev_hash or preview_reconcile_hash != expected_prev_hash:
            preview_reasons.append("Export preview is stale; regenerate preview before synchronizing.")
        elif not export_preview.get("schema_match", False):
            preview_reasons.append("Target Master worksheet A1:N1 schema does not match the export columns.")

    can_sync = can_preview and len(preview_reasons) == 0
    return {
        "can_preview": can_preview,
        "can_sync": can_sync,
        "blocking_reasons": blocking_reasons,
        "required_acks": required_acks,
        "preview_reasons": preview_reasons,
        "blocking_validation_count": blocking_val_count,
        "collection_error_count": len(errs),
        "conflict_count": conflict_count,
        "rejected_count": rejected_count,
    }
