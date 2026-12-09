"""Offline regression tests for P0.1 residual risk hardening (R-05, R-06, R-07)."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class TestR05MonitoringMetadataPersistence(unittest.TestCase):
    def _build_two_team_fixture(self):
        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS

        working_ids = {"KFP1-001", "KFP1-200", "KFP1-011", "KFP1-012", "KFP1-013"}
        df_tm_a = pd.DataFrame(
            [{c: "" for c in STANDARDIZED_USER_COLUMNS} | {"user_id": "KFP1-001", "user_name": "Mgr", "user_team": "Team A"}],
            columns=STANDARDIZED_USER_COLUMNS,
        )
        me_a_rows = [
            {
                **{c: "" for c in EVALUATION_COLUMNS},
                "employee_user_id": "KFP1-001",
                "evaluator_user_id": f"KFP1-01{i}",
                "relationship_type": "Peer",
                "status": "ACTIVE",
                "year": "2026",
            }
            for i in range(1, 4)
        ] + [
            {
                **{c: "" for c in EVALUATION_COLUMNS},
                "employee_user_id": "KFP1-001",
                "evaluator_user_id": "KFP1-200",
                "relationship_type": "Subordinate",
                "status": "ACTIVE",
                "year": "2026",
            }
        ]
        df_me_a = pd.DataFrame(me_a_rows, columns=EVALUATION_COLUMNS)
        df_me_a["evaluation_round"] = "2"

        # Team B holds KFP1-200 whose user_supervisor_id points to KFP1-001 in Team A
        df_tm_b = pd.DataFrame(
            [
                {c: "" for c in STANDARDIZED_USER_COLUMNS}
                | {"user_id": "KFP1-200", "user_name": "Sub", "user_team": "Team B", "user_supervisor_id": "KFP1-001"}
            ],
            columns=STANDARDIZED_USER_COLUMNS,
        )
        df_me_b = pd.DataFrame(columns=EVALUATION_COLUMNS)

        teams_data = [
            {
                "team_name": "Team A",
                "spreadsheet_id": "sid_a",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid_a",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": df_tm_a,
                "df_master_evaluations": df_me_a,
                "error_message": "",
            },
            {
                "team_name": "Team B",
                "spreadsheet_id": "sid_b",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid_b",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": df_tm_b,
                "df_master_evaluations": df_me_b,
                "error_message": "",
            },
        ]
        cycles = {
            "sid_a": {"evaluation_round": 2, "verified": True},
            "sid_b": {"evaluation_round": 2, "verified": True},
        }
        return teams_data, working_ids, cycles, df_tm_a, df_me_a

    def test_save_and_reload_and_rescan_after_restart_preserves_bug06_metadata(self):
        from src.collection_monitoring import run_collection_monitoring, save_monitoring_reports_locally
        from src.monitoring_dashboard import load_monitoring_snapshot, rescan_single_team_into_snapshot

        teams_data, working_ids, cycles, df_tm_a, df_me_a = self._build_two_team_fixture()
        mon_res = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            spreadsheet_cycles=cycles,
            evaluation_year="2026",
            evaluation_round=2,
            min_peer_count=5,
            min_peer_count_one_subordinate=3,
            min_peer_count_multi_subordinate=1,
            exact_supervisor_count=1,
            min_subordinate_count_if_manager=1,
            auto_derive_subordinates=True,
            no_supervisor_teams=["Team A"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            paths = save_monitoring_reports_locally(mon_res, reports_dir=rdir)
            self.assertEqual(list(rdir.glob("*.tmp")), [])
            summary_json = json.loads(paths["summary"].read_text(encoding="utf-8"))
            self.assertIn("monitoring_metadata", summary_json)
            self.assertEqual(summary_json["monitoring_metadata"]["version"], 1)

            # Simulated fresh app restart: reload snapshot solely from disk
            reloaded = load_monitoring_snapshot(reports_dir=rdir)
            self.assertIsNotNone(reloaded)
            self.assertEqual(reloaded["metadata_status"], "complete")
            self.assertEqual(reloaded["metadata_warnings"], [])
            self.assertEqual(reloaded["global_direct_reports"], {"KFP1-001": ["KFP1-200"]})
            self.assertEqual(reloaded["scan_params"]["min_peer_count_one_subordinate"], 3)
            self.assertEqual(reloaded["scan_params"]["no_supervisor_teams"], ["Team A"])

            # Single-team rescan of Team A after restart preserves cross-team direct report & custom thresholds
            with (
                patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": working_ids, "source_file": "x"}),
                patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"Team A": {"spreadsheet_id": "sid_a"}, "Team B": {"spreadsheet_id": "sid_b"}}),
                patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value=cycles),
                patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", return_value=(["team_member", "master_evaluations"], {"team_member": df_tm_a, "master_evaluations": df_me_a})),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            ):
                rescan_out = rescan_single_team_into_snapshot(
                    reloaded,
                    "Team A",
                    "sid_a",
                    gc=MagicMock(),
                    reports_dir=rdir,
                    require_metadata=True,
                )

            self.assertEqual(rescan_out["metadata_status"], "complete")
            self.assertFalse(rescan_out["used_default_thresholds"])
            issues_df = rescan_out["snapshot"]["reports"]["issue_details"]
            self.assertFalse((issues_df["Issue Type"] == "INSUFFICIENT_PEERS").any())
            self.assertFalse((issues_df["Issue Type"] == "MISSING_SUPERVISOR").any())

            # Reloading the newly saved snapshot after rescan still carries complete metadata
            reloaded_after = load_monitoring_snapshot(
                summary_path=rescan_out["snapshot"]["summary_path"],
                reports_dir=rdir,
            )
            self.assertEqual(reloaded_after["metadata_status"], "complete")
            self.assertEqual(reloaded_after["global_direct_reports"], {"KFP1-001": ["KFP1-200"]})
            self.assertEqual(reloaded_after["scan_params"]["min_peer_count_one_subordinate"], 3)

    def test_legacy_snapshot_without_metadata_and_no_fabricated_persistence(self):
        from src.collection_monitoring import run_collection_monitoring, save_monitoring_reports_locally
        from src.monitoring_dashboard import (
            TeamRescanError,
            load_monitoring_snapshot,
            rescan_single_team_into_snapshot,
        )

        teams_data, working_ids, cycles, df_tm_a, df_me_a = self._build_two_team_fixture()
        mon_res = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            spreadsheet_cycles=cycles,
            evaluation_year="2026",
            evaluation_round=2,
        )
        # Strip metadata before saving to simulate an older snapshot created prior to R-05
        mon_res.pop("global_direct_reports", None)
        mon_res.pop("scan_params", None)

        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            paths = save_monitoring_reports_locally(mon_res, reports_dir=rdir)
            raw_summary = json.loads(paths["summary"].read_text(encoding="utf-8"))
            self.assertNotIn("monitoring_metadata", raw_summary)

            reloaded = load_monitoring_snapshot(summary_path=paths["summary"], reports_dir=rdir)
            self.assertEqual(reloaded["metadata_status"], "legacy_missing")
            self.assertIsNone(reloaded["scan_params"])
            self.assertIsNone(reloaded["global_direct_reports"])

            with self.assertRaises(TeamRescanError):
                rescan_single_team_into_snapshot(
                    reloaded, "Team A", "sid_a", gc=MagicMock(), reports_dir=rdir, require_metadata=True
                )

            with (
                patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": working_ids, "source_file": "x"}),
                patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"Team A": {"spreadsheet_id": "sid_a"}}),
                patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value=cycles),
                patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", return_value=(["team_member", "master_evaluations"], {"team_member": df_tm_a, "master_evaluations": df_me_a})),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            ):
                rescan_out = rescan_single_team_into_snapshot(
                    reloaded, "Team A", "sid_a", gc=MagicMock(), reports_dir=rdir
                )

            self.assertTrue(rescan_out["used_default_thresholds"])
            self.assertEqual(rescan_out["metadata_status"], "legacy_missing")
            self.assertGreaterEqual(len(rescan_out["metadata_warnings"]), 2)
            saved_after = json.loads(rescan_out["snapshot"]["summary_path"].read_text(encoding="utf-8"))
            self.assertNotIn("monitoring_metadata", saved_after)

    def test_malformed_and_partial_metadata_rejected_explicitly(self):
        from src.collection_monitoring import run_collection_monitoring, save_monitoring_reports_locally
        from src.monitoring_dashboard import (
            TeamRescanError,
            load_monitoring_snapshot,
            parse_monitoring_metadata,
            rescan_single_team_into_snapshot,
        )

        # Validate malformed variants directly via parse_monitoring_metadata
        for bad_payload in (
            {"monitoring_metadata": "not_a_dict"},
            {"monitoring_metadata": {"version": 99, "scan_params": {}}},
            {"monitoring_metadata": {"version": 1, "scan_params": {"min_peer_count": True}}},
            {"monitoring_metadata": {"version": 1, "global_direct_reports": {"KFP1-001": "KFP1-200"}}},
        ):
            parsed = parse_monitoring_metadata(bad_payload)
            self.assertEqual(parsed["metadata_status"], "malformed")
            self.assertTrue(parsed["metadata_warnings"])

        # Partial metadata (scan_params present without global_direct_reports)
        partial = parse_monitoring_metadata(
            {
                "monitoring_metadata": {
                    "version": 1,
                    "scan_params": {
                        "min_peer_count": 5,
                        "min_peer_count_one_subordinate": 3,
                        "min_peer_count_multi_subordinate": 1,
                        "exact_supervisor_count": 1,
                        "min_subordinate_count_if_manager": 2,
                        "auto_derive_subordinates": True,
                        "no_supervisor_teams": None,
                    },
                }
            }
        )
        self.assertEqual(partial["metadata_status"], "partial")
        self.assertIsNotNone(partial["scan_params"])
        self.assertIsNone(partial["global_direct_reports"])

        # Corrupted on-disk summary blocks silent rescan
        teams_data, working_ids, cycles, _, _ = self._build_two_team_fixture()
        mon_res = run_collection_monitoring(teams_data=teams_data, working_ids=working_ids, spreadsheet_cycles=cycles)
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            paths = save_monitoring_reports_locally(mon_res, reports_dir=rdir)
            payload = json.loads(paths["summary"].read_text(encoding="utf-8"))
            payload["monitoring_metadata"]["scan_params"]["min_peer_count"] = -5
            paths["summary"].write_text(json.dumps(payload), encoding="utf-8")

            reloaded = load_monitoring_snapshot(summary_path=paths["summary"], reports_dir=rdir)
            self.assertEqual(reloaded["metadata_status"], "malformed")
            with self.assertRaises(TeamRescanError):
                rescan_single_team_into_snapshot(reloaded, "Team A", "sid_a", gc=MagicMock(), reports_dir=rdir)

    def test_remove_team_preserves_persisted_metadata_across_reload(self):
        from src.collection_monitoring import run_collection_monitoring, save_monitoring_reports_locally
        from src.monitoring_dashboard import load_monitoring_snapshot, remove_team_from_registry_and_snapshot

        teams_data, working_ids, cycles, _, _ = self._build_two_team_fixture()
        mon_res = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            spreadsheet_cycles=cycles,
            min_peer_count_one_subordinate=3,
            no_supervisor_teams=["Team A"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "reports"
            reg_file = Path(tmp) / "reg.json"
            reg_file.write_text(json.dumps({"Team B": {"spreadsheet_id": "sid_b"}}), encoding="utf-8")
            paths = save_monitoring_reports_locally(mon_res, reports_dir=rdir)
            reloaded = load_monitoring_snapshot(summary_path=paths["summary"], reports_dir=rdir)

            rem = remove_team_from_registry_and_snapshot(
                snapshot=reloaded,
                team_name="Team B",
                spreadsheet_id="sid_b",
                registry_path=reg_file,
                reports_dir=rdir,
            )
            reloaded_after = load_monitoring_snapshot(
                summary_path=rem["snapshot"]["summary_path"],
                reports_dir=rdir,
            )
            self.assertEqual(reloaded_after["metadata_status"], "complete")
            self.assertEqual(reloaded_after["scan_params"]["min_peer_count_one_subordinate"], 3)
            self.assertEqual(reloaded_after["global_direct_reports"], {"KFP1-001": ["KFP1-200"]})


class TestR06LegacySessionSnapshotCleanup(unittest.TestCase):
    def _seed_legacy_and_scoped(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        (root / "meta.json").write_text(json.dumps({"nav_active_section": "Home"}), encoding="utf-8")
        (root / "tab2_df_users.csv").write_text("user_id,user_eng_name\nA-001,Alice Secret\n", encoding="utf-8")
        (root / "tab2_df_master_baseline.csv").write_text("employee_user_id,evaluator_user_id\nA-001,B-002\n", encoding="utf-8")
        (root / "tab2_df_collected.csv").write_text("employee_user_id,evaluator_user_id\nA-001,B-002\n", encoding="utf-8")
        (root / "unrelated_notes.txt").write_text("keep me", encoding="utf-8")
        scoped_dir = root / "sessions" / "admin_sess123456"
        scoped_dir.mkdir(parents=True, exist_ok=True)
        (scoped_dir / "meta.json").write_text(json.dumps({"owner_role": "admin", "session_id": "sess123456"}), encoding="utf-8")
        (scoped_dir / "tab2_df_users.csv").write_text("user_id\nA-999\n", encoding="utf-8")

    def test_cleanup_rbac_dry_run_confirm_and_scoped_preservation(self):
        from src.workflow_state import (
            cleanup_legacy_session_snapshot_files,
            inspect_legacy_session_snapshot_files,
            restore_local_session_snapshot,
            save_local_session_snapshot,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".session_snapshot"
            self._seed_legacy_and_scoped(root)

            # Viewer and blank roles blocked on inspect & cleanup, and cannot restore legacy Admin PII
            for bad_role in ("viewer", "", None):
                with self.assertRaises(PermissionError):
                    inspect_legacy_session_snapshot_files(root, role=bad_role)
                with self.assertRaises(PermissionError):
                    cleanup_legacy_session_snapshot_files(root, role=bad_role, confirm=True)

            viewer_state = {"auth_role": "viewer"}
            self.assertFalse(restore_local_session_snapshot(snapshot_dir=root, state=viewer_state, role="viewer"))
            self.assertNotIn("tab2_df_users", viewer_state)

            # Normal scoped Admin save/restore does not auto-delete legacy root files
            admin_state = {"auth_role": "admin", "tab2_df_users": pd.DataFrame([{"user_id": "X-001"}])}
            self.assertTrue(save_local_session_snapshot(snapshot_dir=root, state=admin_state, role="admin", session_id="sess999999"))
            self.assertTrue((root / "tab2_df_users.csv").exists())

            # Inspect shows 4 legacy files without exposing PII content
            info = inspect_legacy_session_snapshot_files(root, role="admin")
            self.assertEqual(info["legacy_file_count"], 4)
            self.assertEqual(info["scoped_sessions_count"], 2)
            self.assertNotIn("Alice Secret", json.dumps(info))

            # Explicit confirm=True required unless dry_run=True
            with self.assertRaises(ValueError):
                cleanup_legacy_session_snapshot_files(root, role="admin", confirm=False)

            dry = cleanup_legacy_session_snapshot_files(root, role="admin", dry_run=True)
            self.assertEqual(dry["status"], "dry_run")
            self.assertEqual(len(dry["would_remove_files"]), 4)
            self.assertTrue((root / "tab2_df_users.csv").exists())

            # Confirmed cleanup deletes ONLY the 4 allowlisted legacy root files
            cleaned = cleanup_legacy_session_snapshot_files(root, role="admin", confirm=True)
            self.assertEqual(cleaned["status"], "cleaned")
            self.assertEqual(len(cleaned["removed_files"]), 4)
            self.assertEqual(cleaned["preserved_scoped_sessions"], 2)
            self.assertFalse((root / "meta.json").exists())
            self.assertFalse((root / "tab2_df_users.csv").exists())
            self.assertTrue((root / "unrelated_notes.txt").exists())
            self.assertTrue((root / "sessions" / "admin_sess123456" / "meta.json").exists())
            self.assertTrue((root / "sessions" / "admin_sess999999" / "meta.json").exists())

            nothing = cleanup_legacy_session_snapshot_files(root, role="admin", confirm=True)
            self.assertEqual(nothing["status"], "nothing_to_clean")

    def test_symlink_root_and_symlink_legacy_files_rejected(self):
        from src.workflow_state import (
            cleanup_legacy_session_snapshot_files,
            inspect_legacy_session_snapshot_files,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".session_snapshot"
            root.mkdir()
            (root / "meta.json").write_text("{}", encoding="utf-8")

            # Mock symlink root rejection
            with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p == root):
                with self.assertRaises(ValueError):
                    inspect_legacy_session_snapshot_files(root, role="admin")
                with self.assertRaises(ValueError):
                    cleanup_legacy_session_snapshot_files(root, role="admin", confirm=True)

            # Mock child symlink skipped without unlinking
            meta_child = root / "meta.json"
            with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p == meta_child):
                dry = cleanup_legacy_session_snapshot_files(root, role="admin", dry_run=True)
                self.assertEqual(dry["skipped_symlinks"], ["meta.json"])
                self.assertEqual(dry["would_remove_files"], [])
            self.assertTrue(meta_child.exists())


class _FakeMasterWorksheet:
    def __init__(self, headers_a_to_n: list[str]) -> None:
        from src.config import FINAL_MASTER_WORKSHEET_GID

        self.id = FINAL_MASTER_WORKSHEET_GID
        self.title = "list Name 360-Degree"
        self.row_count = 6
        self.col_count = 26
        # Rows 1..6 across A..Z (O:Z contain protected formulas/headers)
        self.grid: list[list[str]] = [
            list(headers_a_to_n) + [f"FormulaCol_{c}" for c in range(15, 27)],
            [""] * 14 + ['=IF(B2="","",1)' for _ in range(14, 26)],
            [""] * 14 + ['=IF(B3="","",2)' for _ in range(14, 26)],
            [""] * 14 + [""] * 12,
            [""] * 14 + [""] * 12,
            [""] * 14 + [""] * 12,
        ]
        self.batch_clear_calls: list[list[str]] = []
        self.update_calls: list[tuple[str, int]] = []

    def get(self, range_name: str, value_render_option: str | None = None):
        if range_name == "A1:Z5":
            return [row[:26] for row in self.grid[:5]]
        if range_name == "A1:N1":
            return [list(self.grid[0][:14])]
        raise AssertionError(f"Unexpected worksheet.get range: {range_name}")

    def add_rows(self, count: int) -> None:
        self.row_count += count
        for _ in range(count):
            self.grid.append([""] * 26)

    def batch_clear(self, ranges: list[str]) -> None:
        self.batch_clear_calls.append(list(ranges))
        for rng in ranges:
            if not rng.startswith("A2:N"):
                raise AssertionError(f"Forbidden clear outside A2:N: {rng}")
            end_row = int(rng.split("A2:N", 1)[1])
            for r_idx in range(1, min(end_row, len(self.grid))):
                for c_idx in range(14):
                    self.grid[r_idx][c_idx] = ""

    def update(self, values: list[list[str]], range_name: str, value_input_option: str | None = None):
        self.update_calls.append((range_name, len(values)))
        start_part, end_part = range_name.split(":")
        if not start_part.startswith("A") or not end_part.startswith("N"):
            raise AssertionError(f"Forbidden update outside A:N: {range_name}")
        start_row = int(start_part[1:])
        if start_row < 2:
            raise AssertionError(f"Must never overwrite header row A1:N1: {range_name}")
        for offset, row_vals in enumerate(values):
            r_idx = start_row - 1 + offset
            for c_idx in range(14):
                self.grid[r_idx][c_idx] = row_vals[c_idx]


class TestR07Notebook02OfflineRuntime(unittest.TestCase):
    def _build_offline_notebook_harness(self, master_headers: list[str], tmp_dir: Path):
        from src.config import (
            EVALUATION_COLUMNS,
            FINAL_MASTER_SPREADSHEET_ID,
            STANDARDIZED_USER_COLUMNS,
        )

        cp_dir = tmp_dir / "checkpoints"
        exp_dir = tmp_dir / "exports"
        cp_dir.mkdir(parents=True, exist_ok=True)
        exp_dir.mkdir(parents=True, exist_ok=True)

        df_users = pd.DataFrame(
            [
                {
                    **{c: "" for c in STANDARDIZED_USER_COLUMNS},
                    "user_id": "KFP1-001",
                    "user_eng_name": "Sok",
                    "role": "Staff",
                    "unit": "Unit 1",
                    "club": "Club A",
                    "team": "Team Alpha",
                    "user_supervisor_id": "KFP1-003",
                    "supervisor_name": "Boss",
                    "status": "working",
                },
                {
                    **{c: "" for c in STANDARDIZED_USER_COLUMNS},
                    "user_id": "KFP1-002",
                    "user_eng_name": "Dara",
                    "role": "Staff",
                    "unit": "Unit 1",
                    "club": "Club A",
                    "team": "Team Alpha",
                    "user_supervisor_id": "KFP1-003",
                    "supervisor_name": "Boss",
                    "status": "working",
                },
                {
                    **{c: "" for c in STANDARDIZED_USER_COLUMNS},
                    "user_id": "KFP1-003",
                    "user_eng_name": "Boss",
                    "role": "Lead",
                    "unit": "Unit 1",
                    "club": "Club A",
                    "team": "Team Alpha",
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
                    "strength": "1",
                    "status": "ACTIVE",
                },
                {
                    **{c: "" for c in EVALUATION_COLUMNS},
                    "employee_user_id": "KFP1-001",
                    "evaluator_user_id": "KFP1-003",
                    "relationship_type": "Supervisor",
                    "strength": "1",
                    "status": "ACTIVE",
                },
            ],
            columns=EVALUATION_COLUMNS,
        )
        df_users.to_csv(cp_dir / "standardized_users.csv", index=False, encoding="utf-8-sig")
        df_base.to_csv(cp_dir / "master_relationships.csv", index=False, encoding="utf-8-sig")

        team_rows = [
            EVALUATION_COLUMNS,
            [
                "KFP1-001", "Sok", "Club A", "Team Alpha",
                "KFP1-002", "Dara", "Club A", "Team Alpha",
                "Peer", "1", "ACTIVE", "2026",
            ],
            [
                "KFP1-001", "Sok", "Club A", "Team Alpha",
                "KFP1-003", "Boss", "Club A", "Team Alpha",
                "Supervisor", "1", "ACTIVE", "2026",
            ],
        ]
        master_ws = _FakeMasterWorksheet(master_headers)
        team_ws = MagicMock()
        team_ws.get_all_values.return_value = team_rows

        team_sh = MagicMock()
        team_sh.worksheet.return_value = team_ws
        master_sh = MagicMock()
        master_sh.title = "360 Master Workbook"
        master_sh.get_worksheet_by_id.return_value = master_ws

        fake_gc = MagicMock()

        def _http_request(method: str, url: str, **_kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if method.lower() == "get" and "sid_team_alpha" in url and "master_evaluations" in url:
                resp.json.return_value = {"values": team_rows}
            else:
                raise AssertionError(f"Unexpected HTTP request in offline test: {method} {url}")
            return resp

        fake_gc.http_client.request.side_effect = _http_request

        def _open_by_key(sid: str):
            if sid == FINAL_MASTER_SPREADSHEET_ID:
                return master_sh
            if sid == "sid_team_alpha":
                return team_sh
            raise AssertionError(f"Unexpected spreadsheet_id opened: {sid}")

        fake_gc.open_by_key.side_effect = _open_by_key
        registry = {"Team Alpha": {"spreadsheet_id": "sid_team_alpha"}}
        return fake_gc, master_ws, registry, cp_dir, exp_dir

    def test_notebook_02_cells_offline_guard_and_a_to_n_only_upload(self):
        from contextlib import redirect_stdout
        import io

        from src.config import FINAL_MASTER_EXPORT_COLUMNS

        nb_path = PROJECT_ROOT / "notebooks" / "02_collect_and_update_master.ipynb"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        code_cells = [c for c in nb.get("cells", []) if c.get("cell_type") == "code"]
        cell_sources = ["".join(c.get("source", [])) for c in code_cells]

        # Ensure cells 0..7 match the expected pipeline up to Cell 16 (code cell index 7)
        self.assertIn("APPROVE_FINAL_MASTER_UPLOAD = False", cell_sources[0])
        self.assertIn("upload_master_export_a_to_n", cell_sources[7])

        # 1. Default unapproved run: backup written, Master sheet receives zero writes, O:Z intact
        with tempfile.TemporaryDirectory() as tmp1:
            fake_gc, master_ws, registry, cp_dir, exp_dir = self._build_offline_notebook_harness(
                list(FINAL_MASTER_EXPORT_COLUMNS), Path(tmp1)
            )
            oz_before = [row[14:] for row in master_ws.grid]
            ns = {"display": lambda *a, **k: None}
            with (
                redirect_stdout(io.StringIO()),
                patch("gspread.service_account", side_effect=AssertionError("Live gspread auth forbidden")),
                patch("gspread.oauth", side_effect=AssertionError("Live gspread auth forbidden")),
                patch("src.sheets_client.get_authenticated_gspread_client", return_value=fake_gc),
                patch("src.registry.load_spreadsheet_registry", return_value=registry),
                patch("src.config.CHECKPOINTS_DIR", cp_dir),
                patch("src.config.EXPORTS_DIR", exp_dir),
                patch("src.export_builder.EXPORTS_DIR", exp_dir),
                patch("time.sleep", return_value=None),
            ):
                for src in cell_sources[:8]:
                    exec(compile(src, "nb02_cell", "exec"), ns)

            self.assertFalse(ns["APPROVE_FINAL_MASTER_UPLOAD"])
            self.assertGreater(len(ns["df_final_export"]), 0)
            self.assertEqual(master_ws.batch_clear_calls, [])
            self.assertEqual(master_ws.update_calls, [])
            self.assertEqual([row[14:] for row in master_ws.grid], oz_before)
            self.assertTrue(Path(ns["backup_path"]).exists())

            # 2. Explicit opt-in approval uploads ONLY A2:N and preserves A1:N1 + O:Z formulas
            ns["APPROVE_FINAL_MASTER_UPLOAD"] = True
            with redirect_stdout(io.StringIO()), patch("time.sleep", return_value=None):
                exec(compile(cell_sources[7], "nb02_cell16_approved", "exec"), ns)

            self.assertEqual(master_ws.batch_clear_calls, [[f"A2:N{master_ws.row_count}"]])
            self.assertEqual(len(master_ws.update_calls), 1)
            self.assertTrue(master_ws.update_calls[0][0].startswith("A2:N"))
            self.assertEqual(master_ws.grid[0][:14], FINAL_MASTER_EXPORT_COLUMNS)
            self.assertEqual(master_ws.grid[1][1], "KFP1-001")
            self.assertEqual([row[14:] for row in master_ws.grid], oz_before)

        # 3. Header drift / contract mismatch before Cell 16 aborts before any batch_clear or update
        with tempfile.TemporaryDirectory() as tmp2:
            fake_gc, master_ws, registry, cp_dir, exp_dir = self._build_offline_notebook_harness(
                list(FINAL_MASTER_EXPORT_COLUMNS), Path(tmp2)
            )
            ns = {"display": lambda *a, **k: None}
            with (
                redirect_stdout(io.StringIO()),
                patch("gspread.service_account", side_effect=AssertionError("Live gspread auth forbidden")),
                patch("src.sheets_client.get_authenticated_gspread_client", return_value=fake_gc),
                patch("src.registry.load_spreadsheet_registry", return_value=registry),
                patch("src.config.CHECKPOINTS_DIR", cp_dir),
                patch("src.config.EXPORTS_DIR", exp_dir),
                patch("src.export_builder.EXPORTS_DIR", exp_dir),
                patch("time.sleep", return_value=None),
            ):
                for src in cell_sources[:7]:
                    exec(compile(src, "nb02_cell", "exec"), ns)
                # Simulate Master A1:N1 header mismatch detected at upload time (missing U+200B)
                master_ws.grid[0][12] = "Club of Peer"
                ns["APPROVE_FINAL_MASTER_UPLOAD"] = True
                with self.assertRaises(ValueError):
                    exec(compile(cell_sources[7], "nb02_cell16_bad_header", "exec"), ns)

            self.assertEqual(master_ws.batch_clear_calls, [])
            self.assertEqual(master_ws.update_calls, [])


class TestArchitectureContracts(unittest.TestCase):
    def test_zero_circular_imports_across_src_modules(self):
        import ast

        mods: dict[str, set[str]] = {}
        for py_path in sorted((PROJECT_ROOT / "src").rglob("*.py")):
            rel = ".".join(py_path.relative_to(PROJECT_ROOT).with_suffix("").parts)
            if rel.endswith(".__init__"):
                rel = rel[: -len(".__init__")]
            tree = ast.parse(py_path.read_text(encoding="utf-8"))
            deps: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("src"):
                            deps.add(alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src"):
                    deps.add(node.module)
            mods[rel] = deps

        cycles = [
            (a, b)
            for a, deps in mods.items()
            for b in deps
            if b in mods and a in mods[b] and a < b
        ]
        self.assertEqual(cycles, [], f"Circular imports detected: {cycles}")

    def test_core_package_has_no_heavy_external_dependencies_and_facades_work(self):
        import ast

        forbidden_roots = {"gspread", "google", "pandas", "streamlit"}
        for py_path in sorted((PROJECT_ROOT / "src" / "core").glob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], forbidden_roots)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], forbidden_roots)

        # Verify backward-compatible facade re-exports remain wired
        from src import (
            account_data,
            collection_monitoring,
            configure_dashboard,
            formalize_dashboard,
            team_collection,
        )
        from src.ui import components, tab_monitor

        self.assertEqual(account_data.validate_employee_id("00123"), ("00123", None))
        self.assertEqual(account_data.classify_employment_status("00123", {"00123"}), "WORKING")
        self.assertEqual(collection_monitoring.normalize_relationship_type("Suppervisor"), ("Supervisor", True, "Suppervisor"))
        self.assertTrue(team_collection.is_template_or_empty_evaluation_row({}))
        with self.assertRaises(PermissionError):
            configure_dashboard.assert_admin_role("viewer", "op")
        with self.assertRaises(PermissionError):
            formalize_dashboard.assert_admin_role("viewer", "op")
        with self.assertRaises(PermissionError):
            components.require_admin("viewer", "op")
        self.assertTrue(callable(tab_monitor.load_duplicate_roster_preview))
        self.assertTrue(callable(tab_monitor.execute_missing_year_resolution))


if __name__ == "__main__":
    unittest.main()
