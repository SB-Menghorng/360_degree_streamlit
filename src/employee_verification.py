"""Official Accounting Department employee verification (Check -> Preview -> Update)."""

from datetime import datetime, timezone
from typing import Any

import pandas as pd

from src.account_data import validate_employee_id
from src.formalize_dashboard import assert_admin_role

STATUS_MATCHED = "MATCHED"
STATUS_POTENTIALLY_RESIGNED = "POTENTIALLY_RESIGNED"
STATUS_OFFICIALLY_RESIGNED = "OFFICIALLY_RESIGNED"
STATUS_INCONSISTENT = "INCONSISTENT"
STATUS_UNMATCHED = "UNMATCHED"


def _norm(val: object) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    text = str(val).strip()
    return "" if text.lower() in ("nan", "none", "<na>") else text


def check_employees_against_accounting(
    df_standardized_users: pd.DataFrame,
    accounting_data: dict[str, Any],
    df_collected: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Compare standardized_users & collected IDs against official Accounting records."""
    working_ids: set[str] = {
        str(uid).strip().upper()
        for uid in (accounting_data.get("working_ids") or set())
        if str(uid).strip()
    }
    raw_records = accounting_data.get("records_by_id") or {}
    records_by_id: dict[str, dict[str, str]] = {
        str(k).strip().upper(): {fk: _norm(fv) for fk, fv in (v or {}).items()}
        for k, v in raw_records.items()
        if str(k).strip()
    }

    rows: list[dict[str, Any]] = []
    known_user_ids: set[str] = set()

    if df_standardized_users is not None and not df_standardized_users.empty:
        for _, urow in df_standardized_users.iterrows():
            raw_uid = _norm(urow.get("user_id"))
            norm_uid, _ = validate_employee_id(raw_uid)
            key_uid = (norm_uid or raw_uid).upper()
            if not key_uid:
                continue
            known_user_ids.add(key_uid)

            roster_name = _norm(urow.get("user_eng_name") or urow.get("user_kh_name"))
            roster_team = _norm(urow.get("team"))
            roster_status = _norm(urow.get("status") or "working")

            acc_rec = records_by_id.get(key_uid, {})
            acc_name = _norm(acc_rec.get("name"))
            acc_team = _norm(acc_rec.get("team"))
            acc_resign_date = _norm(acc_rec.get("resign_date"))

            in_accounting = key_uid in working_ids or key_uid in records_by_id
            discrepancy_fields: list[str] = []

            if not in_accounting:
                if roster_status.lower() == "resigned":
                    v_status = STATUS_OFFICIALLY_RESIGNED
                    proposed = "None (already marked resigned)"
                else:
                    v_status = STATUS_POTENTIALLY_RESIGNED
                    proposed = "Verify employment before marking resigned"
            elif acc_resign_date:
                v_status = STATUS_OFFICIALLY_RESIGNED
                proposed = f"Mark resigned (Resign Date: {acc_resign_date})"
            else:
                if acc_name and roster_name and acc_name.lower() != roster_name.lower():
                    discrepancy_fields.append("user_eng_name")
                if acc_team and roster_team and acc_team.lower() != roster_team.lower():
                    discrepancy_fields.append("team")

                if discrepancy_fields:
                    v_status = STATUS_INCONSISTENT
                    proposed = f"Update {', '.join(discrepancy_fields)} from Accounting"
                else:
                    v_status = STATUS_MATCHED
                    proposed = "No change"

            rows.append({
                "user_id": raw_uid,
                "roster_name": roster_name,
                "roster_team": roster_team,
                "roster_status": roster_status,
                "accounting_name": acc_name,
                "accounting_team": acc_team,
                "accounting_resign_date": acc_resign_date,
                "verification_status": v_status,
                "discrepancy_fields": ", ".join(discrepancy_fields),
                "proposed_action": proposed,
            })

    # Detect IDs appearing in collected data that do not match standardized_users or Accounting
    if df_collected is not None and not df_collected.empty:
        seen_unmatched: set[str] = set()
        for col in ("employee_user_id", "evaluator_user_id"):
            if col not in df_collected.columns:
                continue
            for raw_cid in df_collected[col].tolist():
                cid = _norm(raw_cid)
                if not cid:
                    continue
                norm_cid, _ = validate_employee_id(cid)
                key_cid = (norm_cid or cid).upper()
                if key_cid not in known_user_ids and key_cid not in working_ids and key_cid not in seen_unmatched:
                    seen_unmatched.add(key_cid)
                    rows.append({
                        "user_id": cid,
                        "roster_name": "",
                        "roster_team": "",
                        "roster_status": "",
                        "accounting_name": "",
                        "accounting_team": "",
                        "accounting_resign_date": "",
                        "verification_status": STATUS_UNMATCHED,
                        "discrepancy_fields": "missing_from_roster_and_accounting",
                        "proposed_action": "Review / correct ID in Data Processing",
                    })

    df_check = pd.DataFrame(rows)
    counts = {
        "total_checked": len(df_check),
        "matched": int((df_check["verification_status"] == STATUS_MATCHED).sum()) if not df_check.empty else 0,
        "potentially_resigned": int((df_check["verification_status"] == STATUS_POTENTIALLY_RESIGNED).sum()) if not df_check.empty else 0,
        "officially_resigned": int((df_check["verification_status"] == STATUS_OFFICIALLY_RESIGNED).sum()) if not df_check.empty else 0,
        "inconsistent": int((df_check["verification_status"] == STATUS_INCONSISTENT).sum()) if not df_check.empty else 0,
        "unmatched": int((df_check["verification_status"] == STATUS_UNMATCHED).sum()) if not df_check.empty else 0,
    }
    return {
        "df_check": df_check,
        "summary": counts,
        "source_file": accounting_data.get("source_file", ""),
        "detected_columns": list(accounting_data.get("detected_columns") or []),
    }


def build_employee_update_preview(
    df_standardized_users: pd.DataFrame,
    df_check: pd.DataFrame,
    approved_user_ids: list[str] | set[str],
    mark_potentially_resigned: bool = False,
) -> dict[str, Any]:
    """Build a preview of approved updates without mutating df_standardized_users."""
    approved_set = {str(u).strip().upper() for u in (approved_user_ids or []) if str(u).strip()}
    if df_check is None or df_check.empty or not approved_set:
        return {"df_preview": pd.DataFrame(), "updates": []}

    updates: list[dict[str, Any]] = []
    for _, crow in df_check.iterrows():
        uid = _norm(crow.get("user_id"))
        if uid.upper() not in approved_set:
            continue
        v_status = _norm(crow.get("verification_status"))
        if v_status == STATUS_INCONSISTENT:
            changes: dict[str, str] = {}
            if "user_eng_name" in _norm(crow.get("discrepancy_fields")) and _norm(crow.get("accounting_name")):
                changes["user_eng_name"] = _norm(crow.get("accounting_name"))
            if "team" in _norm(crow.get("discrepancy_fields")) and _norm(crow.get("accounting_team")):
                changes["team"] = _norm(crow.get("accounting_team"))
            if changes:
                updates.append({
                    "user_id": uid,
                    "verification_status": v_status,
                    "changes": changes,
                    "reason": "Sync supporting fields from official Accounting records",
                })
        elif v_status == STATUS_OFFICIALLY_RESIGNED:
            updates.append({
                "user_id": uid,
                "verification_status": v_status,
                "changes": {"status": "resigned"},
                "reason": f"Officially resigned ({_norm(crow.get('accounting_resign_date')) or 'Accounting confirmed'})",
            })
        elif v_status == STATUS_POTENTIALLY_RESIGNED and mark_potentially_resigned:
            updates.append({
                "user_id": uid,
                "verification_status": v_status,
                "changes": {"status": "resigned"},
                "reason": "Manually verified resignation (absent from latest Accounting records)",
            })

    preview_rows = [
        {
            "user_id": u["user_id"],
            "verification_status": u["verification_status"],
            "fields_to_update": ", ".join(f"{k}={v}" for k, v in u["changes"].items()),
            "reason": u["reason"],
        }
        for u in updates
    ]
    return {"df_preview": pd.DataFrame(preview_rows), "updates": updates}


def apply_approved_employee_updates(
    role: str | None,
    df_standardized_users: pd.DataFrame,
    preview_result: dict[str, Any],
    original_users_backup: pd.DataFrame | None = None,
    audit_log: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Apply explicitly approved updates to standardized_users while preserving original & audit trail."""
    assert_admin_role(role, "apply approved employee updates")
    original_df = (
        original_users_backup.copy()
        if isinstance(original_users_backup, pd.DataFrame)
        else df_standardized_users.copy()
    )
    df_updated = df_standardized_users.copy()
    if "status" not in df_updated.columns:
        df_updated["status"] = "working"

    logs = list(audit_log or [])
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    applied_count = 0

    for item in preview_result.get("updates") or []:
        uid = _norm(item.get("user_id"))
        changes = item.get("changes") or {}
        if not uid or not changes:
            continue
        mask = df_updated["user_id"].astype(str).str.strip().str.upper() == uid.upper()
        if not mask.any():
            continue
        for field, new_val in changes.items():
            if field not in df_updated.columns:
                df_updated[field] = ""
            df_updated.loc[mask, field] = new_val
        applied_count += int(mask.sum())
        logs.append({
            "timestamp": ts,
            "actor_role": role,
            "user_id": uid,
            "verification_status": item.get("verification_status", ""),
            "updated_fields": ", ".join(f"{k}->{v}" for k, v in changes.items()),
            "reason": item.get("reason", ""),
        })

    return {
        "df_updated_users": df_updated,
        "original_users_backup": original_df,
        "audit_log": logs,
        "applied_count": applied_count,
    }
