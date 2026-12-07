"""Offline unit tests for Phase 4 Task 4A (src/configure_dashboard.py)."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

from src.config import EVALUATION_COLUMNS, OFFICIAL_EXPECTED_COLUMNS, STANDARDIZED_USER_COLUMNS
from src.configure_dashboard import (
    assert_admin_role,
    execute_protected_team_distribution,
    load_configure_sources,
    plan_team_distribution,
    retry_failed_team_distribution,
    run_relationship_generation,
    run_user_standardization,
    save_configure_checkpoints,
)


def _sample_raw_eval_df() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "No": "1",
            "ID": "00123",
            "Name ": "User One",
            "Position": "Staff",
            "Unit": "Unit 1",
            "Club": "Club A",
            "Team": "TeamA",
            "ID Supervisor": "00999",
            "Supervisor's name ": "Sup One",
            "NO": "1",
            "ID Peer": "00456",
            "Name peer (English)": "User Two",
            "Club.1": "Club A",
            "Team.1": "TeamA",
        },
        {
            "No": "2",
            "ID": "00456",
            "Name ": "User Two",
            "Position": "Staff",
            "Unit": "Unit 1",
            "Club": "Club A",
            "Team": "TeamA",
            "ID Supervisor": "00999",
            "Supervisor's name ": "Sup One",
            "NO": "1",
            "ID Peer": "00123",
            "Name peer (English)": "User One",
            "Club.1": "Club A",
            "Team.1": "TeamA",
        },
    ])


def _sample_official_raw_df() -> pd.DataFrame:
    cols = [f"col_{i}" for i in range(len(OFFICIAL_EXPECTED_COLUMNS))]
    rows = [
        ["fp1", "00123", "G1", "User One", "ក", "M", "Unit 1", "Staff", "TeamA", "Club A", "", "", "", "00999", "Sup One", "", ""],
        ["fp2", "00456", "G1", "User Two", "ខ", "F", "Unit 1", "Staff", "TeamA", "Club A", "", "", "", "00999", "Sup One", "", ""],
        ["fp3", "00999", "G1", "Sup One", "គ", "M", "Unit 1", "Manager", "TeamB", "Club A", "", "", "", "", "", "", ""],
        ["fp_tot", "TOTAL", "", "", "", "", "", "", "", "", "", "", "", "", "", "", ""],
    ]
    return pd.DataFrame(rows, columns=cols)


def _mock_distributed_gc(missing_tab: bool = False, empty_tm: bool = False) -> MagicMock:
    def _open_by_key(sid):
        sh = MagicMock()
        tabs = ["team_member", "user"] if missing_tab else ["team_member", "master_evaluations", "user"]
        sh.worksheets.return_value = [MagicMock(title=t) for t in tabs]

        def _ws(name):
            ws = MagicMock()
            if name == "team_member":
                ws.get_all_values.return_value = (
                    [STANDARDIZED_USER_COLUMNS]
                    if empty_tm
                    else [STANDARDIZED_USER_COLUMNS, ["00123"] + [""] * 9, ["00456"] + [""] * 9]
                )
            elif name == "master_evaluations":
                ws.get_all_values.return_value = [EVALUATION_COLUMNS] + [
                    ["00123"] + [""] * 11 for _ in range(10)
                ]
            else:
                ws.get_all_values.return_value = [STANDARDIZED_USER_COLUMNS]
            return ws

        sh.worksheet.side_effect = _ws
        return sh

    gc = MagicMock()
    gc.open_by_key.side_effect = _open_by_key
    return gc


class TestConfigureDashboardAdapter(unittest.TestCase):
    def test_admin_authorization_enforced_across_operations(self):
        with self.assertRaises(PermissionError):
            assert_admin_role("viewer", "op")
        with self.assertRaises(PermissionError):
            load_configure_sources("viewer", MagicMock())
        with self.assertRaises(PermissionError):
            run_user_standardization(None, _sample_raw_eval_df(), _sample_official_raw_df())
        with self.assertRaises(PermissionError):
            run_relationship_generation("viewer", _sample_raw_eval_df(), pd.DataFrame())
        with self.assertRaises(PermissionError):
            save_configure_checkpoints("viewer", pd.DataFrame(), pd.DataFrame())
        with self.assertRaises(PermissionError):
            execute_protected_team_distribution(
                "viewer", True, MagicMock(), ["TeamA"], pd.DataFrame(), pd.DataFrame()
            )
        with self.assertRaises(PermissionError):
            retry_failed_team_distribution(
                "viewer", True, MagicMock(), {}, pd.DataFrame(), pd.DataFrame()
            )

    def test_source_loading_validation_and_missing_invalid_sources(self):
        mock_gc = MagicMock()
        mock_sh = MagicMock(title="Source 360")
        mock_gc.open_by_key.return_value = mock_sh

        with self.assertRaises(ValueError):
            load_configure_sources("admin", mock_gc, source_spreadsheet_id="")

        # Empty raw sheet
        with patch("src.configure_dashboard.read_source", side_effect=[pd.DataFrame(), _sample_official_raw_df()]):
            with self.assertRaises(ValueError):
                load_configure_sources("admin", mock_gc)

        # Wrong official column count
        bad_official = pd.DataFrame([{"only_one": "x"}])
        with patch("src.configure_dashboard.read_source", side_effect=[_sample_raw_eval_df(), bad_official]):
            with self.assertRaises(ValueError):
                load_configure_sources("admin", mock_gc)

        # Valid load
        with patch(
            "src.configure_dashboard.read_source",
            side_effect=[_sample_raw_eval_df(), _sample_official_raw_df()],
        ):
            loaded = load_configure_sources("admin", mock_gc, source_spreadsheet_id="src_123")
        self.assertEqual(loaded["source_title"], "Source 360")
        self.assertEqual(len(loaded["df_raw_data"]), 2)

    def test_standardization_relationships_and_checkpoint_validation(self):
        std_res = run_user_standardization(
            "admin",
            _sample_raw_eval_df(),
            _sample_official_raw_df(),
            drop_last_row=True,
            merge_missing_official=True,
        )
        df_std = std_res["df_standardized_users"]
        self.assertIn("00123", set(df_std["user_id"]))
        self.assertIn("00999", set(df_std["user_id"]))

        rel_res = run_relationship_generation(
            "admin",
            std_res["df_clean_raw"],
            df_std,
            year="2026",
        )
        df_master = rel_res["df_master_relationships"]
        self.assertEqual(rel_res["summary"]["invalid_count"], 0)
        self.assertEqual(rel_res["summary"]["duplicate_count"], 0)
        self.assertGreater(len(df_master), 0)

        with tempfile.TemporaryDirectory() as tmpdir:
            cp_dir = Path(tmpdir)
            paths = save_configure_checkpoints("admin", df_std, df_master, checkpoint_dir=cp_dir)
            self.assertTrue(paths["standardized_users"].exists())
            self.assertTrue(paths["master_relationships"].exists())
            loaded_u = pd.read_csv(paths["standardized_users"], dtype=str, keep_default_na=False)
            self.assertIn("00123", set(loaded_u["user_id"]))

            # Invalid checkpoints rejected
            dup_users = pd.concat([df_std, df_std.iloc[[0]]], ignore_index=True)
            with self.assertRaises(ValueError):
                save_configure_checkpoints("admin", dup_users, df_master, checkpoint_dir=cp_dir)

            self_eval_master = df_master.copy()
            self_eval_master.iloc[0, self_eval_master.columns.get_loc("evaluator_user_id")] = (
                self_eval_master.iloc[0]["employee_user_id"]
            )
            with self.assertRaises(ValueError):
                save_configure_checkpoints("admin", df_std, self_eval_master, checkpoint_dir=cp_dir)

    def test_dry_run_plan_existing_vs_new_and_zero_writes(self):
        std_res = run_user_standardization(
            "admin",
            _sample_raw_eval_df(),
            _sample_official_raw_df(),
            merge_missing_official=True,
        )
        df_std = std_res["df_standardized_users"]
        df_master = run_relationship_generation("admin", std_res["df_clean_raw"], df_std)["df_master_relationships"]

        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = Path(tmpdir) / "team_spreadsheets.json"
            reg_path.write_text(json.dumps({"TeamA": {"spreadsheet_id": "sid_existing_a"}}), encoding="utf-8")

            plan_warn = plan_team_distribution(
                selected_teams=["TeamA", "TeamB"],
                df_standardized_users=df_std,
                df_master_relationships=df_master,
                registry_path=reg_path,
                reuse_existing=False,
            )
            actions = {r["team_name"]: r["action"] for r in plan_warn["plan_rows"]}
            self.assertEqual(actions["TeamA"], "CREATE_REPLACEMENT_WARNING")
            self.assertEqual(actions["TeamB"], "CREATE_NEW")
            self.assertEqual(plan_warn["summary"]["existing_overwrite_warnings"], 1)

            plan_reuse = plan_team_distribution(
                selected_teams=["TeamA", "TeamB"],
                df_standardized_users=df_std,
                df_master_relationships=df_master,
                registry_path=reg_path,
                reuse_existing=True,
            )
            actions_reuse = {r["team_name"]: r["action"] for r in plan_reuse["plan_rows"]}
            self.assertEqual(actions_reuse["TeamA"], "REUSE_AND_UPDATE")
            self.assertEqual(plan_reuse["summary"]["existing_overwrite_warnings"], 0)

    def test_distribution_confirmation_progress_verification_and_failed_only_retry(self):
        std_res = run_user_standardization(
            "admin",
            _sample_raw_eval_df(),
            _sample_official_raw_df(),
            merge_missing_official=True,
        )
        df_std = std_res["df_standardized_users"]
        df_master = run_relationship_generation("admin", std_res["df_clean_raw"], df_std)["df_master_relationships"]

        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = Path(tmpdir) / "team_spreadsheets.json"
            reg_path.write_text(json.dumps({"TeamA": {"spreadsheet_id": "sid_existing_a"}}), encoding="utf-8")
            gc = _mock_distributed_gc()

            # 1. Confirmation required
            with self.assertRaises(PermissionError):
                execute_protected_team_distribution(
                    "admin", False, gc, ["TeamB"], df_std, df_master, registry_path=reg_path
                )

            # 2. Existing team blocked unless reuse_existing or allow_overwrite_existing
            with self.assertRaises(PermissionError):
                execute_protected_team_distribution(
                    "admin", True, gc, ["TeamA"], df_std, df_master, registry_path=reg_path, reuse_existing=False
                )

            # 3. Partial failure + progress callback + failed-team-only retry
            reg_path2 = Path(tmpdir) / "team_spreadsheets_2.json"
            reg_path2.write_text("{}", encoding="utf-8")
            progress_events: list[tuple[int, int, str]] = []

            def fake_split(teams, gc, **kwargs):
                team = teams[0]
                if team == "TeamB":
                    return [], [{"team_name": "TeamB", "error": "Drive 429 quota"}]
                reg_now = json.loads(reg_path2.read_text(encoding="utf-8"))
                reg_now[team] = {"spreadsheet_id": f"sid_{team}"}
                reg_path2.write_text(json.dumps(reg_now), encoding="utf-8")
                return [team], []

            with patch("src.configure_dashboard.split_evaluations_by_team_template", side_effect=fake_split):
                dist1 = execute_protected_team_distribution(
                    "admin",
                    True,
                    gc,
                    ["TeamA", "TeamB"],
                    df_std,
                    df_master,
                    registry_path=reg_path2,
                    progress_callback=lambda c, t, name: progress_events.append((c, t, name)),
                )

            self.assertEqual(progress_events, [(1, 2, "TeamA"), (2, 2, "TeamB")])
            self.assertEqual(dist1["status"], "PARTIAL_FAILURE")
            self.assertEqual(dist1["successful_teams"], ["TeamA"])
            self.assertEqual(len(dist1["failed_teams"]), 1)

            # Reject retrying already-succeeded TeamA
            with self.assertRaises(ValueError):
                retry_failed_team_distribution(
                    "admin", True, gc, dist1, df_std, df_master, teams_to_retry=["TeamA"], registry_path=reg_path2
                )

            # Retry failed TeamB only
            def fake_split_ok(teams, gc, **kwargs):
                team = teams[0]
                reg_now = json.loads(reg_path2.read_text(encoding="utf-8"))
                reg_now[team] = {"spreadsheet_id": f"sid_{team}"}
                reg_path2.write_text(json.dumps(reg_now), encoding="utf-8")
                return [team], []

            with patch("src.configure_dashboard.split_evaluations_by_team_template", side_effect=fake_split_ok) as mock_retry_split:
                dist_retry = retry_failed_team_distribution(
                    "admin", True, gc, dist1, df_std, df_master, registry_path=reg_path2
                )
            mock_retry_split.assert_called_once()
            self.assertEqual(mock_retry_split.call_args.kwargs["teams"], ["TeamB"])
            self.assertEqual(dist_retry["status"], "SUCCESS")
            self.assertEqual(dist_retry["successful_teams"], ["TeamB"])

            # 4. Post-distribution verification failure (missing tab)
            reg_path3 = Path(tmpdir) / "team_spreadsheets_3.json"
            reg_path3.write_text("{}", encoding="utf-8")
            gc_missing_tab = _mock_distributed_gc(missing_tab=True)

            def fake_split_write_reg(teams, gc, **kwargs):
                team = teams[0]
                reg_path3.write_text(json.dumps({team: {"spreadsheet_id": f"sid_{team}"}}), encoding="utf-8")
                return [team], []

            with patch("src.configure_dashboard.split_evaluations_by_team_template", side_effect=fake_split_write_reg):
                dist_ver_fail = execute_protected_team_distribution(
                    "admin", True, gc_missing_tab, ["TeamA"], df_std, df_master, registry_path=reg_path3
                )
            self.assertEqual(dist_ver_fail["status"], "FAILED")
            self.assertEqual(len(dist_ver_fail["verification_failures"]), 1)
            self.assertIn("Missing required worksheet", dist_ver_fail["verification_failures"][0]["error"])
