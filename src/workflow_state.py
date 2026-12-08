"""Lightweight workflow state coordinator for sidebar navigation, stage status, and freshness.

This module coordinates navigation, stage status evaluation, and audit metadata.
It does not store or duplicate persistent business datasets.
"""

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
from typing import Any, Mapping

import pandas as pd
import streamlit as st

from src.config import CHECKPOINTS_DIR
from src.formalize_dashboard import (
    compute_preview_source_hash,
    compute_reconcile_input_hash,
    evaluate_step4_readiness,
    run_formalize_validation_and_reconciliation,
)

SESSION_SNAPSHOT_DIR = CHECKPOINTS_DIR / ".session_snapshot"

NAV_SECTIONS: tuple[str, ...] = (
    "Home",
    "Overview",
    "Collect Updates",
    "Data Processing",
    "Export",
)

STAGE_STATUS_PENDING = "Pending"
STAGE_STATUS_IN_PROGRESS = "In Progress"
STAGE_STATUS_COMPLETED = "Completed"
STAGE_STATUS_FAILED = "Failed"

_SECTION_TO_DEFAULT_STEP: dict[str, int] = {
    "Collect Updates": 1,
    "Data Processing": 2,
    "Export": 4,
}


def init_workflow_state() -> None:
    """Initialize navigation and audit metadata keys in Streamlit session state."""
    st.session_state.setdefault("nav_active_section", "Home")
    if st.session_state.get("nav_active_section") not in NAV_SECTIONS:
        st.session_state["nav_active_section"] = "Home"
    st.session_state.setdefault("workflow_audit_meta", {})


def navigate_to_section(section: str) -> None:
    """Switch the active sidebar section and align legacy wizard step if needed."""
    if section not in NAV_SECTIONS:
        raise ValueError(f"Unknown navigation section: {section!r}")
    st.session_state["nav_active_section"] = section
    if section == "Collect Updates":
        st.session_state["tab2_step"] = 1
    elif section == "Data Processing":
        current_step = int(st.session_state.get("tab2_step", 2))
        st.session_state["tab2_step"] = current_step if current_step in (2, 3) else 2
    elif section == "Export":
        st.session_state["tab2_step"] = 4


def record_stage_audit_event(
    stage_key: str,
    actor_role: str | None,
    summary: str,
    data_hash: str = "",
) -> dict[str, str]:
    """Record non-PII versioning and audit metadata for a workflow stage."""
    audit_meta = st.session_state.setdefault("workflow_audit_meta", {})
    entry = {
        "stage": str(stage_key),
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "actor_role": str(actor_role or "unknown"),
        "summary": str(summary),
        "data_hash": str(data_hash),
    }
    audit_meta[str(stage_key)] = entry
    return entry


def _has_rows(value: object) -> bool:
    return value is not None and hasattr(value, "empty") and not value.empty


def compute_workflow_stage_statuses(
    snapshot: dict | None,
    state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute live stage statuses, current stage, and next action from SSOT state."""
    s = st.session_state if state is None else state

    df_users = s.get("tab2_df_users")
    df_collected = s.get("tab2_df_collected")
    df_master = (
        s.get("tab2_df_master_baseline")
        if s.get("tab2_df_master_baseline") is not None
        else (s.get("tab2_df_master") if s.get("tab2_df_master") is not None else df_collected)
    )
    registry = s.get("tab2_registry") or {}
    collection_errors = list(s.get("tab2_collection_errors") or [])
    val_rec = s.get("tab2_validation_reconcile") or s.get("tab2_val_rec")
    inc_unreturned = bool(s.get("tab2_include_unreturned", False))
    inc_conflicted = bool(s.get("tab2_include_conflicted_baseline", False))
    stored_reconcile_hash = str(s.get("tab2_reconcile_input_hash") or "")
    export_preview = s.get("tab2_export_preview")
    stored_preview_hash = str(s.get("tab2_preview_reconcile_hash") or "")
    sync_error = str(s.get("tab2_sync_error") or "")
    sync_result = s.get("tab2_sync_result")

    # 1. Overview
    has_snapshot_tracker = isinstance(snapshot, dict) and (
        snapshot.get("project_tracker") is not None
        or snapshot.get("project_tracker_display") is not None
        or (isinstance(snapshot.get("reports"), dict) and snapshot["reports"].get("project_tracker") is not None)
    )
    if has_snapshot_tracker:
        overview_status = STAGE_STATUS_COMPLETED
        overview_detail = "Monitoring snapshot loaded."
    else:
        overview_status = STAGE_STATUS_PENDING
        overview_detail = "No monitoring snapshot loaded yet."

    # 2. Collect Updates
    has_checkpoints = _has_rows(df_users) and df_master is not None
    has_collected = _has_rows(df_collected)
    collected_teams: set[str] = set()
    if has_collected and "_source_team" in df_collected.columns:
        collected_teams = {
            str(v).strip()
            for v in df_collected["_source_team"].dropna().tolist()
            if str(v).strip()
        }
    total_reg_teams = len(registry) if isinstance(registry, dict) else 0

    if collection_errors and not has_collected:
        collect_status = STAGE_STATUS_FAILED
        collect_detail = f"Collection failed ({len(collection_errors)} team error(s))."
    elif has_collected and collection_errors:
        collect_status = STAGE_STATUS_IN_PROGRESS
        collect_detail = (
            f"{len(df_collected)} row(s) collected with {len(collection_errors)} team error(s)."
        )
    elif has_collected:
        collect_status = STAGE_STATUS_COMPLETED
        if total_reg_teams > 0 and collected_teams:
            collect_detail = (
                f"{len(df_collected)} row(s) across {len(collected_teams)}/{total_reg_teams} "
                "team(s) staged for processing."
            )
        else:
            collect_detail = f"{len(df_collected)} row(s) staged for processing."
    elif has_checkpoints:
        collect_status = STAGE_STATUS_IN_PROGRESS
        collect_detail = "Checkpoints loaded; ready to collect team updates."
    else:
        collect_status = STAGE_STATUS_PENDING
        collect_detail = "Load checkpoints and collect team updates."

    # 3. Data Processing
    reconcile_fresh = False
    if val_rec is not None and has_checkpoints and df_collected is not None:
        current_reconcile_hash = compute_reconcile_input_hash(
            df_users, df_master, df_collected, inc_unreturned, inc_conflicted
        )
        reconcile_fresh = bool(
            stored_reconcile_hash and stored_reconcile_hash == current_reconcile_hash
        )

    readiness = evaluate_step4_readiness(
        role="admin",
        df_users=df_users,
        df_master_baseline=df_master,
        df_collected=df_collected,
        registry=s.get("tab2_registry") or {},
        collection_errors=collection_errors,
        validation_reconcile=val_rec,
        include_unreturned=inc_unreturned,
        include_conflicted_baseline=inc_conflicted,
        reconcile_input_hash=stored_reconcile_hash,
        export_preview=export_preview,
        preview_reconcile_hash=stored_preview_hash,
        ack_partial_collection=bool(s.get("tab2_ack_partial_collection", False)),
        ack_conflicts=bool(s.get("tab2_ack_conflicts", False)),
        ack_rejected=bool(s.get("tab2_ack_rejected", False)),
    )

    if val_rec is not None and reconcile_fresh and readiness["blocking_validation_count"] > 0:
        processing_status = STAGE_STATUS_FAILED
        processing_detail = f"{readiness['blocking_validation_count']} blocking validation error(s) require resolution."
    elif val_rec is not None and reconcile_fresh:
        processing_status = STAGE_STATUS_COMPLETED
        processing_detail = "Validation & reconciliation up to date with 0 blocking errors."
    elif has_collected or val_rec is not None:
        processing_status = STAGE_STATUS_IN_PROGRESS
        processing_detail = "Validation/reconciliation needs to be run or refreshed."
    else:
        processing_status = STAGE_STATUS_PENDING
        processing_detail = "Waiting for collected team updates."

    # 4. Export
    preview_fresh = False
    if (
        export_preview is not None
        and isinstance(val_rec, dict)
        and _has_rows(df_users)
        and reconcile_fresh
    ):
        current_preview_hash = compute_preview_source_hash(
            val_rec["reconciliation"], df_users
        )
        preview_fresh = bool(
            stored_preview_hash and stored_preview_hash == current_preview_hash
        )

    if sync_error:
        export_status = STAGE_STATUS_FAILED
        export_detail = "Last synchronization/export reported an error."
    elif isinstance(sync_result, dict) and preview_fresh:
        export_status = STAGE_STATUS_COMPLETED
        export_detail = "Export/sync completed for the latest validated data."
    elif export_preview is not None and preview_fresh:
        export_status = STAGE_STATUS_IN_PROGRESS
        export_detail = "Export preview is ready for final execution."
    elif processing_status == STAGE_STATUS_COMPLETED:
        export_status = STAGE_STATUS_IN_PROGRESS
        export_detail = "Validated data is ready to configure and preview for export."
    else:
        export_status = STAGE_STATUS_PENDING
        export_detail = "Waiting for Data Processing to complete."

    stage_list = [overview_status, collect_status, processing_status, export_status]
    if STAGE_STATUS_FAILED in stage_list:
        home_status = STAGE_STATUS_FAILED
    elif export_status == STAGE_STATUS_COMPLETED:
        home_status = STAGE_STATUS_COMPLETED
    elif any(st_val in (STAGE_STATUS_IN_PROGRESS, STAGE_STATUS_COMPLETED) for st_val in stage_list):
        home_status = STAGE_STATUS_IN_PROGRESS
    else:
        home_status = STAGE_STATUS_PENDING

    stages = {
        "Home": {
            "status": home_status,
            "detail": "Interactive workflow roadmap and stage overview.",
        },
        "Overview": {
            "status": overview_status,
            "detail": overview_detail,
        },
        "Collect Updates": {
            "status": collect_status,
            "detail": collect_detail,
        },
        "Data Processing": {
            "status": processing_status,
            "detail": processing_detail,
        },
        "Export": {
            "status": export_status,
            "detail": export_detail,
        },
    }

    # Determine current stage and next available action
    if collect_status in (STAGE_STATUS_PENDING, STAGE_STATUS_FAILED):
        current_stage = "Collect Updates"
        next_action = {
            "section": "Collect Updates",
            "label": "Go to Collect Updates",
            "description": "Load checkpoints and collect team updates to start processing.",
        }
    elif collect_status == STAGE_STATUS_IN_PROGRESS and not has_collected:
        current_stage = "Collect Updates"
        next_action = {
            "section": "Collect Updates",
            "label": "Continue Collect Updates",
            "description": "Collect team updates from Google Sheets or cached staging.",
        }
    elif processing_status != STAGE_STATUS_COMPLETED:
        current_stage = "Data Processing"
        next_action = {
            "section": "Data Processing",
            "label": "Go to Data Processing",
            "description": "Run validation, Accounting employee checks, and resolve any issues.",
        }
    elif export_status != STAGE_STATUS_COMPLETED:
        current_stage = "Export"
        next_action = {
            "section": "Export",
            "label": "Go to Export",
            "description": "Preview the validated dataset and run target export.",
        }
    else:
        current_stage = "Overview"
        next_action = {
            "section": "Overview",
            "label": "Review Overview",
            "description": "All stages completed. Review team progress and audit reports.",
        }

    return {
        "stages": stages,
        "current_stage": current_stage,
        "next_action": next_action,
        "reconcile_fresh": reconcile_fresh,
        "preview_fresh": preview_fresh,
    }


def _session_snapshot_signature(s: Mapping[str, Any]) -> str:
    df_u = s.get("tab2_df_users")
    df_m = s.get("tab2_df_master_baseline") if s.get("tab2_df_master_baseline") is not None else s.get("tab2_df_master")
    df_c = s.get("tab2_df_collected")
    parts = [
        str(len(df_u) if df_u is not None and hasattr(df_u, "__len__") else 0),
        str(len(df_m) if df_m is not None and hasattr(df_m, "__len__") else 0),
        str(len(df_c) if df_c is not None and hasattr(df_c, "__len__") else 0),
        str(s.get("nav_active_section", "")),
        str(s.get("tab2_step", 1)),
        str(bool(s.get("tab2_review_confirmed", False))),
        str(s.get("tab2_review_confirmed_hash", "")),
        str(s.get("tab2_reconcile_input_hash", "")),
        str(bool(s.get("tab2_include_unreturned", False))),
        str(bool(s.get("tab2_include_conflicted_baseline", False))),
    ]
    return "|".join(parts)


def save_local_session_snapshot(
    snapshot_dir: Path | None = None,
    state: dict[str, Any] | None = None,
) -> bool:
    """Persist loaded workflow DataFrames and stage metadata locally so browser refresh preserves progress."""
    import sys

    if snapshot_dir is None:
        if "unittest" in sys.modules:
            return False
        snapshot_dir = SESSION_SNAPSHOT_DIR
    s = st.session_state if state is None else state
    df_u = s.get("tab2_df_users")
    df_m = s.get("tab2_df_master_baseline") if s.get("tab2_df_master_baseline") is not None else s.get("tab2_df_master")
    df_c = s.get("tab2_df_collected")

    if not any(_has_rows(df) for df in (df_u, df_m, df_c)):
        return False

    sig = _session_snapshot_signature(s)
    if s.get("_session_snapshot_sig") == sig and (snapshot_dir / "meta.json").exists():
        return False

    snapshot_dir.mkdir(parents=True, exist_ok=True)
    for fname, df in (
        ("tab2_df_users.csv", df_u),
        ("tab2_df_master_baseline.csv", df_m),
        ("tab2_df_collected.csv", df_c),
    ):
        fpath = snapshot_dir / fname
        if _has_rows(df):
            df.to_csv(fpath, index=False, encoding="utf-8-sig")
        elif fpath.exists():
            fpath.unlink()

    meta = {
        "nav_active_section": str(s.get("nav_active_section") or "Home"),
        "tab2_step": int(s.get("tab2_step", 1) or 1),
        "tab2_checkpoint_source": str(s.get("tab2_checkpoint_source") or ""),
        "tab2_collection_source": str(s.get("tab2_collection_source") or ""),
        "tab2_last_collected_at": str(s.get("tab2_last_collected_at") or ""),
        "tab2_include_unreturned": bool(s.get("tab2_include_unreturned", False)),
        "tab2_include_conflicted_baseline": bool(s.get("tab2_include_conflicted_baseline", False)),
        "tab2_reconcile_input_hash": str(s.get("tab2_reconcile_input_hash") or ""),
        "tab2_review_confirmed": bool(s.get("tab2_review_confirmed", False)),
        "tab2_review_confirmed_hash": str(s.get("tab2_review_confirmed_hash") or ""),
        "collect_cp_sheet_id": str(s.get("collect_cp_sheet_id") or ""),
        "collect_cp_users_tab": str(s.get("collect_cp_users_tab") or ""),
        "collect_cp_master_tab": str(s.get("collect_cp_master_tab") or ""),
        "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (snapshot_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    s["_session_snapshot_sig"] = sig
    return True


def restore_local_session_snapshot(
    snapshot_dir: Path | None = None,
    state: dict[str, Any] | None = None,
    restore_nav: bool = False,
) -> bool:
    """Restore workflow DataFrames and stage metadata on a fresh session after browser refresh."""
    import sys

    if snapshot_dir is None:
        if "unittest" in sys.modules:
            return False
        snapshot_dir = SESSION_SNAPSHOT_DIR
    s = st.session_state if state is None else state
    if s.get("_session_snapshot_restored"):
        return False
    s["_session_snapshot_restored"] = True

    if any(_has_rows(s.get(k)) for k in ("tab2_df_users", "tab2_df_master_baseline", "tab2_df_collected")):
        return False

    meta_path = snapshot_dir / "meta.json"
    if not meta_path.exists():
        return False

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        for key, fname in (
            ("tab2_df_users", "tab2_df_users.csv"),
            ("tab2_df_master_baseline", "tab2_df_master_baseline.csv"),
            ("tab2_df_collected", "tab2_df_collected.csv"),
        ):
            fpath = snapshot_dir / fname
            if fpath.exists():
                s[key] = pd.read_csv(fpath, dtype=str, keep_default_na=False)
        if s.get("tab2_df_master_baseline") is not None:
            s["tab2_df_master"] = s["tab2_df_master_baseline"]

        if restore_nav:
            nav = str(meta.get("nav_active_section") or "")
            if nav in NAV_SECTIONS:
                s["nav_active_section"] = nav
        for k in (
            "tab2_step",
            "tab2_checkpoint_source",
            "tab2_collection_source",
            "tab2_last_collected_at",
            "tab2_include_unreturned",
            "tab2_include_conflicted_baseline",
            "tab2_reconcile_input_hash",
            "tab2_review_confirmed",
            "tab2_review_confirmed_hash",
            "collect_cp_sheet_id",
            "collect_cp_users_tab",
            "collect_cp_master_tab",
        ):
            if k in meta and meta[k] != "":
                s[k] = meta[k]

        if (
            meta.get("tab2_reconcile_input_hash")
            and _has_rows(s.get("tab2_df_users"))
            and _has_rows(s.get("tab2_df_master_baseline"))
            and _has_rows(s.get("tab2_df_collected"))
        ):
            inc_u = bool(s.get("tab2_include_unreturned", False))
            inc_c = bool(s.get("tab2_include_conflicted_baseline", False))
            s["tab2_validation_reconcile"] = run_formalize_validation_and_reconciliation(
                df_collected=s["tab2_df_collected"],
                df_master_baseline=s["tab2_df_master_baseline"],
                df_standardized_users=s["tab2_df_users"],
                include_unreturned=inc_u,
                include_conflicted_baseline=inc_c,
            )
            s["tab2_reconcile_input_hash"] = compute_reconcile_input_hash(
                s["tab2_df_users"], s["tab2_df_master_baseline"], s["tab2_df_collected"], inc_u, inc_c
            )
        s["_session_snapshot_sig"] = _session_snapshot_signature(s)
        return True
    except Exception:
        return False


def clear_local_session_snapshot(snapshot_dir: Path = SESSION_SNAPSHOT_DIR) -> None:
    """Delete the local session snapshot directory when signing out or resetting."""
    if snapshot_dir.exists():
        shutil.rmtree(snapshot_dir, ignore_errors=True)
