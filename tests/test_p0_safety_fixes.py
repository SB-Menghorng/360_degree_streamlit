"""Offline regression tests for P0 production safety, security, and bug fixes (R-01 through R-04)."""

import ast
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class TestR01NotebookUploadGuard(unittest.TestCase):
    def test_notebook_02_requires_explicit_false_default_and_has_no_true_override(self):
        nb_path = PROJECT_ROOT / "notebooks" / "02_collect_and_update_master.ipynb"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        code_cells = [c for c in nb.get("cells", []) if c.get("cell_type") == "code"]
        self.assertGreater(len(code_cells), 2)

        assignments: list[tuple[int, bool]] = []
        for idx, cell in enumerate(code_cells):
            src = "".join(cell.get("source", []))
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "APPROVE_FINAL_MASTER_UPLOAD":
                            self.assertIsInstance(node.value, ast.Constant)
                            assignments.append((idx, bool(node.value.value)))

        self.assertEqual(assignments, [(0, False)])


class TestR02SheetsClientDeduplicationAndGuards(unittest.TestCase):
    def test_sheets_client_has_no_duplicate_top_level_functions_or_col_idx_helper(self):
        src_path = PROJECT_ROOT / "src" / "sheets_client.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        top_level_defs = [
            node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        duplicates = sorted({name for name in top_level_defs if top_level_defs.count(name) > 1})
        self.assertEqual(duplicates, [], f"Duplicate top-level functions found: {duplicates}")
        self.assertNotIn("_col_idx_to_letter", top_level_defs)

        from src import sheets_client

        self.assertFalse(hasattr(sheets_client, "_col_idx_to_letter"))
        self.assertEqual(sheets_client._col_index_to_letter(0), "A")
        self.assertEqual(sheets_client._col_index_to_letter(26), "AA")

    def test_all_quick_action_mutators_reject_protected_system_spreadsheets(self):
        from src import sheets_client
        from src.config import FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID

        fake_gc = MagicMock()
        fp = "deadbeef"
        invocations = [
            lambda sid: sheets_client.delete_duplicate_team_member_rows(
                fake_gc, sid, "EMP001", 2, [3], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.fill_missing_evaluation_year_cells(
                fake_gc, sid, "2026", [2], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.resolve_supervisor_conflict_cells(
                fake_gc, sid, "expected", ["EMP001"], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.delete_not_working_rows(
                fake_gc, sid, ["EMP999"], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.fill_missing_relationship_status_cells(
                fake_gc, sid, "ACTIVE", [2], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.fill_unknown_relationship_type_cells(
                fake_gc, sid, [{"row_number": 2, "relationship_type": "Peer"}], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.delete_invalid_evaluator_rows(
                fake_gc, sid, [2], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.add_missing_supervisor_rows(
                fake_gc,
                sid,
                [{"employee_user_id": "EMP001", "supervisor_user_id": "SUP001"}],
                expected_fingerprint=fp,
            ),
            lambda sid: sheets_client.delete_extra_supervisor_rows(
                fake_gc, sid, "EMP001", 2, [3], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.delete_duplicate_relationship_rows(
                fake_gc, sid, [3], expected_fingerprint=fp
            ),
            lambda sid: sheets_client.repair_team_sheet_headers(
                fake_gc, sid, expected_fingerprint=fp
            ),
            lambda sid: sheets_client.trash_empty_team_spreadsheet(
                fake_gc, sid, expected_fingerprint=fp
            ),
            lambda sid: sheets_client.add_no_relationships_rows(
                fake_gc,
                sid,
                [{"employee_user_id": "EMP001"}],
                expected_fingerprint=fp,
            ),
        ]

        for protected_id in (FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID):
            for call in invocations:
                with self.subTest(protected_id=protected_id):
                    with self.assertRaises(PermissionError):
                        call(protected_id)

        fake_gc.http_client.request.assert_not_called()
        fake_gc.open_by_key.assert_not_called()


class TestR03BugFixes(unittest.TestCase):
    def test_bug02_remove_team_uses_phnom_penh_timestamp(self):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        import tempfile
        from unittest.mock import patch

        import pandas as pd

        from src.collection_monitoring import (
            ISSUE_DETAILS_COLUMNS,
            MEMBER_PROGRESS_COLUMNS,
            MONITORING_RUN_HISTORY_COLUMNS,
            PROJECT_TRACKER_COLUMNS,
            SYNC_REPORT_COLUMNS,
        )
        from src.monitoring_dashboard import remove_team_from_registry_and_snapshot

        tracker = pd.DataFrame(
            [
                {
                    **{c: "" for c in PROJECT_TRACKER_COLUMNS},
                    "Evaluation Year": "2026",
                    "Evaluation Round": "2",
                    "Team Name": "Empty Team",
                    "Spreadsheet ID": "sid_empty",
                    "Discovery Status": "REGISTERED",
                }
            ],
            columns=PROJECT_TRACKER_COLUMNS,
        )
        snapshot = {
            "run_id": "MON_20260405_100000_ABC123",
            "execution_timestamp": "2026-04-05T10:00:00",
            "evaluation_year": "2026",
            "evaluation_round": "2",
            "reports": {
                "project_tracker": tracker,
                "member_progress": pd.DataFrame(columns=MEMBER_PROGRESS_COLUMNS),
                "issue_details": pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS),
                "team_member_sync": pd.DataFrame(columns=SYNC_REPORT_COLUMNS),
                "run_history": pd.DataFrame(columns=MONITORING_RUN_HISTORY_COLUMNS),
            },
        }
        fixed_pp = datetime(2026, 4, 5, 17, 30, 45, tzinfo=timezone(timedelta(hours=7)))
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "team_spreadsheets.json"
            reg_path.write_text(json.dumps({"Empty Team": {"spreadsheet_id": "sid_empty"}}), encoding="utf-8")
            with patch("src.monitoring_dashboard.now_phnom_penh", return_value=fixed_pp):
                res = remove_team_from_registry_and_snapshot(
                    snapshot=snapshot,
                    team_name="Empty Team",
                    spreadsheet_id="sid_empty",
                    registry_path=reg_path,
                    reports_dir=None,
                )
        self.assertEqual(res["snapshot"]["execution_timestamp"], "2026-04-05T17:30:45")
        self.assertTrue(res["snapshot"]["run_id"].startswith("MON_20260405_173045_"))

    def test_bug03_and_bug04_page_export_widget_key_and_workflow_decoupling(self):
        import pandas as pd
        from streamlit.testing.v1 import AppTest

        from src.config import EVALUATION_COLUMNS, FINAL_MASTER_EXPORT_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.workflow_state import compute_workflow_stage_statuses

        df_users = pd.DataFrame(
            [
                {
                    **{c: "" for c in STANDARDIZED_USER_COLUMNS},
                    "user_id": "KFP1-001",
                    "user_eng_name": "Sok",
                    "user_team": "Team A",
                    "status": "working",
                },
                {
                    **{c: "" for c in STANDARDIZED_USER_COLUMNS},
                    "user_id": "KFP1-002",
                    "user_eng_name": "Dara",
                    "user_team": "Team A",
                    "status": "working",
                },
            ],
            columns=STANDARDIZED_USER_COLUMNS,
        )
        df_base = pd.DataFrame(
            [
                {
                    **{c: "" for c in EVALUATION_COLUMNS},
                    "employee_user_id": "KFP1-001",
                    "evaluator_user_id": "KFP1-002",
                    "relationship_type": "Peer",
                    "status": "ACTIVE",
                }
            ],
            columns=EVALUATION_COLUMNS,
        )
        from src.formalize_dashboard import (
            compute_preview_source_hash,
            compute_reconcile_input_hash,
            run_formalize_validation_and_reconciliation,
        )

        val_rec = run_formalize_validation_and_reconciliation(df_base, df_base, df_users)
        p_hash = compute_preview_source_hash(val_rec["reconciliation"], df_users)
        r_hash = compute_reconcile_input_hash(df_users, df_base, df_base, False, False)

        # BUG-03: picking an existing worksheet transfers cleanly via _pending_export_target_ws_name without crashing
        def _render_export(v_rec, u_df, b_df):
            import streamlit as st

            from src.ui.page_export import render_export_page

            st.session_state.setdefault("auth_role", "admin")
            st.session_state.setdefault("tab2_df_users", u_df)
            st.session_state.setdefault("tab2_df_master_baseline", b_df)
            st.session_state.setdefault("tab2_df_collected", b_df)
            st.session_state.setdefault("tab2_validation_reconcile", v_rec)
            st.session_state.setdefault("tab2_review_confirmed", True)
            st.session_state.setdefault("export_target_ws_options", ["Existing_Tab_1", "Existing_Tab_2"])
            st.session_state.setdefault("export_target_ws_sid", "target_sid_123")
            st.session_state.setdefault("export_target_sid", "target_sid_123")
            render_export_page(snapshot=None, role="admin")

        at = AppTest.from_function(_render_export, args=(val_rec, df_users, df_base))
        at.run()
        self.assertEqual(len(at.exception), 0)
        at.selectbox(key="export_existing_ws_sel").select("Existing_Tab_2").run()
        self.assertEqual(len(at.exception), 0)
        self.assertEqual(at.session_state["export_target_ws_name"], "Existing_Tab_2")

        # BUG-04: configurable export status tracked separately without colliding with tab2_sync_result
        state_cfg_done = {
            "tab2_df_users": df_users,
            "tab2_df_master_baseline": df_base,
            "tab2_df_collected": df_base,
            "tab2_validation_reconcile": val_rec,
            "tab2_reconcile_input_hash": r_hash,
            "export_config_preview": {"column_headers": FINAL_MASTER_EXPORT_COLUMNS},
            "export_config_result": {"rows_written": 1},
            "export_config_reconcile_hash": p_hash,
            "tab2_sync_result": None,
            "tab2_export_preview": None,
        }
        status_out = compute_workflow_stage_statuses(snapshot=None, state=state_cfg_done)
        self.assertEqual(status_out["stages"]["Export"]["status"], "Completed")
        self.assertIsNone(state_cfg_done["tab2_sync_result"])

    def test_bug05_registry_shape_and_blank_discovery_status(self):
        from unittest.mock import patch

        import pandas as pd

        from src.collection_monitoring import (
            ISSUE_DETAILS_COLUMNS,
            MEMBER_PROGRESS_COLUMNS,
            MONITORING_RUN_HISTORY_COLUMNS,
            PROJECT_TRACKER_COLUMNS,
            SYNC_REPORT_COLUMNS,
        )
        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.monitoring_dashboard import (
            _resolve_target_team_from_snapshot,
            rescan_single_team_into_snapshot,
        )

        tracker = pd.DataFrame(
            [
                {
                    **{c: "" for c in PROJECT_TRACKER_COLUMNS},
                    "Team Name": "Alpha",
                    "Spreadsheet ID": "sid_alpha",
                    "Discovery Status": "",
                }
            ],
            columns=PROJECT_TRACKER_COLUMNS,
        )
        snapshot = {
            "evaluation_year": "2026",
            "evaluation_round": "2",
            "reports": {
                "project_tracker": tracker,
                "member_progress": pd.DataFrame(columns=MEMBER_PROGRESS_COLUMNS),
                "issue_details": pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS),
                "team_member_sync": pd.DataFrame(columns=SYNC_REPORT_COLUMNS),
                "run_history": pd.DataFrame(columns=MONITORING_RUN_HISTORY_COLUMNS),
            },
        }
        _, _, _, resolved_disc = _resolve_target_team_from_snapshot(snapshot, "Alpha", "sid_alpha")
        self.assertEqual(resolved_disc, "")

        df_tm = pd.DataFrame(
            [{c: "" for c in STANDARDIZED_USER_COLUMNS} | {"user_id": "KFP1-001", "user_team": "Alpha"}],
            columns=STANDARDIZED_USER_COLUMNS,
        )
        df_me = pd.DataFrame(columns=EVALUATION_COLUMNS)

        for reg_shape in (
            {"Alpha": {"spreadsheet_id": "sid_alpha"}},
            {"teams": {"Alpha": {"spreadsheet_id": "sid_alpha"}}},
        ):
            with (
                patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": {"KFP1-001"}, "source_file": "x"}),
                patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value=reg_shape),
                patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value={}),
                patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", return_value=(["team_member", "master_evaluations"], {"team_member": df_tm, "master_evaluations": df_me})),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            ):
                out = rescan_single_team_into_snapshot(snapshot, "Alpha", "sid_alpha", gc=MagicMock(), reports_dir=None)
            row = out["snapshot"]["reports"]["project_tracker"].iloc[0]
            self.assertEqual(row["Discovery Status"], "REGISTERED")

    def test_bug06_cross_team_direct_reports_and_thresholds_preserved_on_rescan(self):
        from unittest.mock import patch

        import pandas as pd

        from src.collection_monitoring import (
            ISSUE_DETAILS_COLUMNS,
            MEMBER_PROGRESS_COLUMNS,
            MONITORING_RUN_HISTORY_COLUMNS,
            PROJECT_TRACKER_COLUMNS,
            SYNC_REPORT_COLUMNS,
            extract_direct_reports_from_users_df,
        )
        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.monitoring_dashboard import rescan_single_team_into_snapshot

        # Manager KFP1-001 sits in Team A; their direct report KFP1-200 sits in Team B
        df_all_users = pd.DataFrame(
            [
                {"user_id": "KFP1-001", "user_supervisor_id": ""},
                {"user_id": "KFP1-200", "user_supervisor_id": "KFP1-001"},
                {"user_id": "KFP1-999", "user_supervisor_id": "KFP1-001"},  # non-working should be excluded
            ]
        )
        extra_dr = extract_direct_reports_from_users_df(df_all_users, working_ids={"KFP1-001", "KFP1-200"})
        self.assertEqual(extra_dr, {"KFP1-001": {"KFP1-200"}})

        tracker = pd.DataFrame(
            [{**{c: "" for c in PROJECT_TRACKER_COLUMNS}, "Team Name": "Team A", "Spreadsheet ID": "sid_a", "Discovery Status": "REGISTERED"}],
            columns=PROJECT_TRACKER_COLUMNS,
        )
        snapshot = {
            "evaluation_year": "2026",
            "evaluation_round": "2",
            "global_direct_reports": {"KFP1-001": ["KFP1-200"]},
            "scan_params": {
                "min_peer_count": 5,
                "min_peer_count_one_subordinate": 3,
                "min_peer_count_multi_subordinate": 1,
                "exact_supervisor_count": 1,
                "min_subordinate_count_if_manager": 1,
                "auto_derive_subordinates": True,
                "no_supervisor_teams": ["Team A"],
            },
            "reports": {
                "project_tracker": tracker,
                "member_progress": pd.DataFrame(columns=MEMBER_PROGRESS_COLUMNS),
                "issue_details": pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS),
                "team_member_sync": pd.DataFrame(columns=SYNC_REPORT_COLUMNS),
                "run_history": pd.DataFrame(columns=MONITORING_RUN_HISTORY_COLUMNS),
            },
        }
        df_tm_a = pd.DataFrame(
            [{c: "" for c in STANDARDIZED_USER_COLUMNS} | {"user_id": "KFP1-001", "user_name": "Mgr", "user_team": "Team A"}],
            columns=STANDARDIZED_USER_COLUMNS,
        )
        # Only 3 Peers + 1 Subordinate (should PASS under 1-subordinate threshold=3 from snapshot scan_params, NOT fail Peer<5!)
        me_rows = [
            {**{c: "" for c in EVALUATION_COLUMNS}, "employee_user_id": "KFP1-001", "evaluator_user_id": f"KFP1-01{i}", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"}
            for i in range(1, 4)
        ] + [
            {**{c: "" for c in EVALUATION_COLUMNS}, "employee_user_id": "KFP1-001", "evaluator_user_id": "KFP1-200", "relationship_type": "Subordinate", "status": "ACTIVE", "year": "2026"}
        ]
        df_me_a = pd.DataFrame(me_rows, columns=EVALUATION_COLUMNS)
        df_me_a["evaluation_round"] = "2"

        with (
            patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": {"KFP1-001", "KFP1-200", "KFP1-011", "KFP1-012", "KFP1-013"}, "source_file": "x"}),
            patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"Team A": {"spreadsheet_id": "sid_a"}}),
            patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value={"sid_a": {"evaluation_round": 2, "verified": True}}),
            patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", return_value=(["team_member", "master_evaluations"], {"team_member": df_tm_a, "master_evaluations": df_me_a})),
            patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
        ):
            out = rescan_single_team_into_snapshot(snapshot, "Team A", "sid_a", gc=MagicMock(), reports_dir=None)

        issues_df = out["snapshot"]["reports"]["issue_details"]
        self.assertFalse((issues_df["Issue Type"] == "INSUFFICIENT_PEERS").any())
        self.assertFalse((issues_df["Issue Type"] == "MISSING_SUPERVISOR").any())

    def test_bug07_and_bug10_standardization_team_count_and_no_double_drop(self):
        import pandas as pd

        from src.config import OFFICIAL_EXPECTED_COLUMNS
        from src.configure_dashboard import run_user_standardization
        from src.data_cleaning import get_missing_official_users, merge_missing_into_standardized

        raw_df = pd.DataFrame(
            [
                {
                    "No": "1",
                    "ID": "KFP1-001",
                    "Name ": "Nary",
                    "Position": "Staff",
                    "Unit": "Unit 1",
                    "Club": "Club A",
                    "Team": "Team One",
                    "ID Supervisor": "",
                    "Supervisor's name ": "",
                    "NO": "1",
                    "ID Peer": "KFP1-002",
                    "Name peer (English)": "Dara",
                    "Club.1": "Club A",
                    "Team.1": "Team One",
                },
                {
                    "No": "2",
                    "ID": "KFP1-002",
                    "Name ": "Dara",
                    "Position": "Staff",
                    "Unit": "Unit 1",
                    "Club": "Club A",
                    "Team": "Team One",
                    "ID Supervisor": "",
                    "Supervisor's name ": "",
                    "NO": "1",
                    "ID Peer": "KFP1-001",
                    "Name peer (English)": "Nary",
                    "Club.1": "Club A",
                    "Team.1": "Team One",
                },
            ]
        )
        # 3 official users + 1 trailing summary row (dropped once by clean_official_users when drop_last_row=True)
        off_rows = []
        for idx, (uid, name) in enumerate([("KFP1-001", "Nary"), ("KFP1-002", "Dara"), ("KFP1-003", "Missing Last"), ("TOTAL", "Footer Row")], start=1):
            r = {c: "" for c in OFFICIAL_EXPECTED_COLUMNS}
            r["id"] = uid
            r["name_eng"] = name
            r["name_kh"] = "សុខ"
            r["unit"] = "Unit 1"
            r["team"] = "Team One"
            r["club"] = "Club A"
            r["fingerprint_id"] = str(idx)
            off_rows.append(r)
        official_df = pd.DataFrame(off_rows, columns=OFFICIAL_EXPECTED_COLUMNS)

        res = run_user_standardization(role="admin", df_raw_data=raw_df, df_official_raw=official_df, drop_last_row=True, merge_missing_official=False)
        # Clean org -> must be 0 teams (NOT len((dict, dict)) == 2!)
        self.assertEqual(res["summary"]["org_inconsistency_teams"], 0)

        # Inconsistent club within 1 team -> must report 1 team (NOT len((dict, dict)) == 2!)
        raw_inconsistent = raw_df.copy()
        raw_inconsistent.loc[1, "Club"] = "Club B"
        res_inc = run_user_standardization(
            role="admin",
            df_raw_data=raw_inconsistent,
            df_official_raw=official_df,
            drop_last_row=True,
            merge_missing_official=False,
        )
        self.assertEqual(res_inc["summary"]["org_inconsistency_teams"], 1)

        # BUG-10: subset standardized table missing KFP1-003 against cleaned official df (already drop_last_row=True)
        df_std_subset = res["df_standardized_users"][
            res["df_standardized_users"]["user_id"].isin(["KFP1-001", "KFP1-002"])
        ].copy()
        missing_df = get_missing_official_users(res["df_official_user"], df_std_subset)
        self.assertEqual(len(missing_df), 1)
        self.assertEqual(missing_df.iloc[0]["id"], "KFP1-003")
        merged = merge_missing_into_standardized(df_std_subset, res["df_official_user"])
        self.assertIn("KFP1-003", set(merged["user_id"]))

        # When drop_last_row=True is passed directly with a raw trailing footer row, drop happens before filtering
        missing_with_drop = get_missing_official_users(official_df, df_std_subset, drop_last_row=True)
        self.assertEqual(missing_with_drop["id"].tolist(), ["KFP1-003"])

    def test_bug08_viewer_processing_page_displays_conflict_rows(self):
        import pandas as pd
        from streamlit.testing.v1 import AppTest

        val_rec = {
            "validation": {"summary": {"missing_employee_id": 0}, "invalid_rows": pd.DataFrame()},
            "reconciliation": {
                "summary": {
                    "collected_records": 10,
                    "updated_records": 2,
                    "added_records": 1,
                    "conflict_rows": 7,
                },
                "conflict_details": pd.DataFrame(),
            },
        }

        def _render_viewer(vr):
            import streamlit as st

            from src.ui.page_processing import render_processing_page

            st.session_state["auth_role"] = "viewer"
            st.session_state["tab2_validation_reconcile"] = vr
            render_processing_page(snapshot=None, role="viewer")

        at = AppTest.from_function(_render_viewer, args=(val_rec,))
        at.run()
        self.assertEqual(len(at.exception), 0)
        metrics = {m.label: m.value for m in at.metric}
        self.assertEqual(metrics.get("Conflicts"), "7")

    def test_bug09_auto_backfill_subordinate_rows_preserves_comment_column(self):
        import pandas as pd

        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.master_reconciliation import auto_backfill_subordinate_rows

        df_master = pd.DataFrame(columns=EVALUATION_COLUMNS)
        df_users = pd.DataFrame(
            [
                {**{c: "" for c in STANDARDIZED_USER_COLUMNS}, "user_id": "MGR-001", "user_eng_name": "Boss", "user_club": "C1", "user_team": "T1"},
                {**{c: "" for c in STANDARDIZED_USER_COLUMNS}, "user_id": "EMP-002", "user_eng_name": "Dev", "user_supervisor_id": "MGR-001", "user_club": "C1", "user_team": "T1"},
            ],
            columns=STANDARDIZED_USER_COLUMNS,
        )
        df_out, entries = auto_backfill_subordinate_rows(df_master, df_users, year="2026")
        self.assertEqual(len(df_out), 1)
        self.assertIn("Comment", df_out.columns)
        self.assertEqual(df_out.iloc[0]["Comment"], "Auto-derived from organization hierarchy")
        self.assertEqual(len(entries), 1)

    def test_bug11_timestamps_use_phnom_penh_instead_of_utc(self):
        from datetime import datetime, timedelta, timezone
        import tempfile
        from unittest.mock import patch

        import pandas as pd

        from src.employee_verification import apply_approved_employee_updates
        from src.workflow_state import record_stage_audit_event, save_local_session_snapshot

        fixed_pp = datetime(2026, 4, 5, 19, 0, 0, tzinfo=timezone(timedelta(hours=7)))
        state = {}
        with patch("src.workflow_state.now_phnom_penh", return_value=fixed_pp):
            with patch("src.workflow_state.st") as mock_st:
                mock_st.session_state = state
                entry = record_stage_audit_event("export", "admin", "Done")
        self.assertEqual(entry["timestamp"], "2026-04-05T19:00:00+07:00")

        df_users = pd.DataFrame([{"user_id": "EMP-001", "user_eng_name": "Sok", "status": "working"}])
        with tempfile.TemporaryDirectory() as tmp, patch("src.workflow_state.now_phnom_penh", return_value=fixed_pp):
            ok = save_local_session_snapshot(snapshot_dir=Path(tmp), state={"tab2_df_users": df_users}, role="admin", session_id="sess123456")
            self.assertTrue(ok)
            meta = json.loads((Path(tmp) / "sessions" / "admin_sess123456" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["saved_at"], "2026-04-05T19:00:00+07:00")

        preview = {"updates": [{"user_id": "EMP-001", "changes": {"user_eng_name": "Sokha"}}]}
        with patch("src.employee_verification.now_phnom_penh", return_value=fixed_pp):
            upd_res = apply_approved_employee_updates("admin", df_users, preview)
        self.assertEqual(upd_res["audit_log"][0]["timestamp"], "2026-04-05T19:00:00+07:00")

        for rel_path in ("src/ui/page_collect.py", "src/ui/tab_monitor.py", "src/workflow_state.py", "src/employee_verification.py"):
            src_text = (PROJECT_ROOT / rel_path).read_text(encoding="utf-8")
            self.assertNotIn("timezone.utc", src_text, f"{rel_path} still references timezone.utc")


class TestR04SessionSnapshotIsolation(unittest.TestCase):
    def test_viewer_blocked_from_admin_session_snapshots_and_concurrent_admins_isolated(self):
        import tempfile

        import pandas as pd

        from src.workflow_state import (
            clear_local_session_snapshot,
            resolve_session_snapshot_dir,
            restore_local_session_snapshot,
            save_local_session_snapshot,
        )

        # Fail-closed when production snapshot_dir=None and role != admin
        self.assertIsNone(resolve_session_snapshot_dir(snapshot_dir=None, role="viewer", state={}))
        self.assertIsNone(resolve_session_snapshot_dir(snapshot_dir=None, role="", state={}))
        self.assertIsNone(resolve_session_snapshot_dir(snapshot_dir=None, role="admin", session_id="../../evil", state={}))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            df_admin_a = pd.DataFrame([{"user_id": "A-001", "user_eng_name": "Alice"}])
            df_admin_b = pd.DataFrame([{"user_id": "B-001", "user_eng_name": "Bob"}])

            state_a = {"auth_role": "admin", "tab2_df_users": df_admin_a, "nav_active_section": "Data Processing"}
            state_b = {"auth_role": "admin", "tab2_df_users": df_admin_b, "nav_active_section": "Export"}

            self.assertTrue(save_local_session_snapshot(snapshot_dir=base, state=state_a, role="admin", session_id="admin_sess_aaaa"))
            self.assertTrue(save_local_session_snapshot(snapshot_dir=base, state=state_b, role="admin", session_id="admin_sess_bbbb"))

            # No leftover .tmp files after atomic writes
            self.assertEqual(list(base.rglob("*.tmp")), [])

            # Viewer cannot save, restore, or clear Admin's snapshot (even knowing Admin's session_id!)
            viewer_state = {"auth_role": "viewer", "tab2_df_users": pd.DataFrame([{"user_id": "V-001"}])}
            self.assertFalse(save_local_session_snapshot(snapshot_dir=base, state=viewer_state, role="viewer", session_id="admin_sess_aaaa"))
            viewer_restore = {"auth_role": "viewer"}
            self.assertFalse(restore_local_session_snapshot(snapshot_dir=base, state=viewer_restore, role="viewer", session_id="admin_sess_aaaa"))
            self.assertNotIn("tab2_df_users", viewer_restore)
            clear_local_session_snapshot(snapshot_dir=base, role="viewer", session_id="admin_sess_aaaa", state=viewer_restore)
            self.assertTrue((base / "sessions" / "admin_admin_sess_aaaa" / "meta.json").exists())

            # Admin A & B restore strictly their own isolated data
            restored_a = {"auth_role": "admin"}
            restored_b = {"auth_role": "admin"}
            self.assertTrue(restore_local_session_snapshot(snapshot_dir=base, state=restored_a, role="admin", session_id="admin_sess_aaaa"))
            self.assertTrue(restore_local_session_snapshot(snapshot_dir=base, state=restored_b, role="admin", session_id="admin_sess_bbbb"))
            self.assertEqual(restored_a["tab2_df_users"]["user_id"].tolist(), ["A-001"])
            self.assertEqual(restored_b["tab2_df_users"]["user_id"].tolist(), ["B-001"])

            # Cross-session tampering rejected (meta session_id != caller session_id)
            meta_b_path = base / "sessions" / "admin_admin_sess_bbbb" / "meta.json"
            bad_meta = json.loads(meta_b_path.read_text(encoding="utf-8"))
            bad_meta["session_id"] = "other_session_9999"
            meta_b_path.write_text(json.dumps(bad_meta), encoding="utf-8")
            self.assertFalse(restore_local_session_snapshot(snapshot_dir=base, state={"auth_role": "admin"}, role="admin", session_id="admin_sess_bbbb"))

            # Clearing Admin A leaves Admin B intact
            clear_local_session_snapshot(snapshot_dir=base, role="admin", session_id="admin_sess_aaaa", state={"auth_role": "admin"})
            self.assertFalse((base / "sessions" / "admin_admin_sess_aaaa").exists())
            self.assertTrue((base / "sessions" / "admin_admin_sess_bbbb").exists())


if __name__ == "__main__":
    unittest.main()
