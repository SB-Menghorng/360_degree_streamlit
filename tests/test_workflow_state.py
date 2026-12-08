"""Unit tests for the workflow_state coordinator (stage status, freshness, audit metadata)."""

from pathlib import Path
import sys
import unittest

import pandas as pd
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.formalize_dashboard import (
    compute_preview_source_hash,
    compute_reconcile_input_hash,
    run_formalize_validation_and_reconciliation,
)
from src.workflow_state import (
    NAV_SECTIONS,
    STAGE_STATUS_COMPLETED,
    STAGE_STATUS_FAILED,
    STAGE_STATUS_IN_PROGRESS,
    STAGE_STATUS_PENDING,
    compute_workflow_stage_statuses,
    init_workflow_state,
    navigate_to_section,
    record_stage_audit_event,
)


def _sample_users() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "user_id": "001",
            "user_eng_name": "Alice",
            "user_kh_name": "Alice",
            "team": "TeamA",
            "club": "ClubA",
            "unit": "UnitA",
            "role": "Staff",
            "user_supervisor_id": "002",
        },
        {
            "user_id": "002",
            "user_eng_name": "Bob",
            "user_kh_name": "Bob",
            "team": "TeamA",
            "club": "ClubA",
            "unit": "UnitA",
            "role": "Lead",
            "user_supervisor_id": "",
        },
    ])


def _sample_collected() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "employee_user_id": "001",
            "employee_name": "Alice",
            "employee_club": "ClubA",
            "employee_team": "TeamA",
            "evaluator_user_id": "002",
            "evaluator_name": "Bob",
            "evaluator_club": "ClubA",
            "evaluator_team": "TeamA",
            "relationship_type": "Supervisor",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
            "Comment": "",
            "_source_team": "TeamA",
            "_source_spreadsheet_id": "sid_a",
            "_source_row_number": "2",
        }
    ])


class TestWorkflowState(unittest.TestCase):
    def setUp(self):
        st.session_state.clear()

    def test_initial_empty_state_is_pending(self):
        result = compute_workflow_stage_statuses(snapshot=None, state={})
        self.assertEqual(result["stages"]["Overview"]["status"], STAGE_STATUS_PENDING)
        self.assertEqual(result["stages"]["Collect Updates"]["status"], STAGE_STATUS_PENDING)
        self.assertEqual(result["stages"]["Data Processing"]["status"], STAGE_STATUS_PENDING)
        self.assertEqual(result["stages"]["Export"]["status"], STAGE_STATUS_PENDING)
        self.assertEqual(result["stages"]["Home"]["status"], STAGE_STATUS_PENDING)
        self.assertEqual(result["current_stage"], "Collect Updates")
        self.assertEqual(result["next_action"]["section"], "Collect Updates")

    def test_failed_collection_and_blocking_validation_states(self):
        state = {
            "tab2_df_users": _sample_users(),
            "tab2_df_master": pd.DataFrame(),
            "tab2_df_collected": pd.DataFrame(),
            "tab2_collection_errors": [{"team_name": "TeamA", "error": "403"}],
        }
        res = compute_workflow_stage_statuses(snapshot={"project_tracker": pd.DataFrame()}, state=state)
        self.assertEqual(res["stages"]["Overview"]["status"], STAGE_STATUS_COMPLETED)
        self.assertEqual(res["stages"]["Collect Updates"]["status"], STAGE_STATUS_FAILED)
        self.assertEqual(res["stages"]["Home"]["status"], STAGE_STATUS_FAILED)

        # Blocking self-evaluation error triggers Failed in Data Processing
        df_bad = _sample_collected().copy()
        df_bad.loc[0, "evaluator_user_id"] = "001"
        df_users = _sample_users()
        df_master = pd.DataFrame()
        val_rec = run_formalize_validation_and_reconciliation(df_bad, df_master, df_users)
        r_hash = compute_reconcile_input_hash(df_users, df_master, df_bad, False, False)
        state_bad = {
            "tab2_df_users": df_users,
            "tab2_df_master": df_master,
            "tab2_df_collected": df_bad,
            "tab2_val_rec": val_rec,
            "tab2_reconcile_input_hash": r_hash,
        }
        res_bad = compute_workflow_stage_statuses(snapshot=None, state=state_bad)
        self.assertEqual(res_bad["stages"]["Collect Updates"]["status"], STAGE_STATUS_COMPLETED)
        self.assertEqual(res_bad["stages"]["Data Processing"]["status"], STAGE_STATUS_FAILED)
        self.assertEqual(res_bad["current_stage"], "Data Processing")

    def test_completed_pipeline_and_staleness_detection(self):
        df_users = _sample_users()
        df_master = pd.DataFrame()
        df_collected = _sample_collected()
        val_rec = run_formalize_validation_and_reconciliation(df_collected, df_master, df_users)
        r_hash = compute_reconcile_input_hash(df_users, df_master, df_collected, False, False)
        p_hash = compute_preview_source_hash(val_rec["reconciliation"], df_users)

        state = {
            "tab2_df_users": df_users,
            "tab2_df_master": df_master,
            "tab2_df_collected": df_collected,
            "tab2_val_rec": val_rec,
            "tab2_reconcile_input_hash": r_hash,
            "tab2_export_preview": {"df_export": pd.DataFrame()},
            "tab2_preview_reconcile_hash": p_hash,
            "tab2_sync_result": {"status": "ok"},
        }
        res = compute_workflow_stage_statuses(snapshot={"project_tracker": pd.DataFrame()}, state=state)
        self.assertEqual(res["stages"]["Data Processing"]["status"], STAGE_STATUS_COMPLETED)
        self.assertEqual(res["stages"]["Export"]["status"], STAGE_STATUS_COMPLETED)
        self.assertEqual(res["stages"]["Home"]["status"], STAGE_STATUS_COMPLETED)
        self.assertTrue(res["reconcile_fresh"])
        self.assertTrue(res["preview_fresh"])

        # Mutate option -> hash mismatch -> Data Processing becomes In Progress
        state["tab2_include_unreturned"] = True
        stale_res = compute_workflow_stage_statuses(snapshot={"project_tracker": pd.DataFrame()}, state=state)
        self.assertFalse(stale_res["reconcile_fresh"])
        self.assertEqual(stale_res["stages"]["Data Processing"]["status"], STAGE_STATUS_IN_PROGRESS)
        self.assertEqual(stale_res["stages"]["Export"]["status"], STAGE_STATUS_PENDING)

    def test_navigation_and_audit_metadata(self):
        init_workflow_state()
        self.assertEqual(st.session_state["nav_active_section"], "Home")
        self.assertEqual(len(NAV_SECTIONS), 5)

        navigate_to_section("Collect Updates")
        self.assertEqual(st.session_state["nav_active_section"], "Collect Updates")
        self.assertEqual(st.session_state["tab2_step"], 1)

        navigate_to_section("Data Processing")
        self.assertEqual(st.session_state["tab2_step"], 2)

        navigate_to_section("Export")
        self.assertEqual(st.session_state["tab2_step"], 4)

        with self.assertRaises(ValueError):
            navigate_to_section("InvalidSection")

        entry = record_stage_audit_event("collection", "admin", "Collected 2 teams", data_hash="abc123")
        self.assertEqual(entry["actor_role"], "admin")
        self.assertEqual(st.session_state["workflow_audit_meta"]["collection"]["data_hash"], "abc123")


if __name__ == "__main__":
    unittest.main()
