---
name: kfp-sheets-quick-actions
description: Safely read, preview, mutate, verify, and rescan live Google Sheets team workbooks through Admin Quick Actions without corrupting formula columns, system spreadsheets, or stale data.
---

# KFP Sheets Quick Actions

## Purpose
Standardize the safety contract for every Quick Action operating on team spreadsheets (`team_member` and `master_evaluations`).

## When to Use
- Adding or modifying a Quick Action finder (`find_*`) or mutator in `src/sheets_client.py` (or extracted remediation helpers).
- Modifying Quick Action UI panels or orchestrators in `src/ui/tab_monitor.py`.
- Debugging stale-preview `ValueError`s, Google Sheets 400 protected-range errors, or `429` retry handling.

## Mandatory Safety Rules
1. **Admin RBAC**: Gate UI panels with `is_admin_role(role)` and orchestrators with `require_admin(role, action_label)` (`src/ui/components.py`).
2. **Protected System Spreadsheet Guard**: Every mutator MUST call `_assert_not_protected_system_spreadsheet(spreadsheet_id)` immediately after checking `spreadsheet_id` non-emptiness.
3. **Stale-Preview SHA-256 Validation**: `find_*` returns `fingerprint = compute_roster_preview_fingerprint(...)`. Every mutator requires `expected_fingerprint`, re-runs `find_*` live, and raises `ValueError("Stale preview detected...")` on mismatch.
4. **Protected Formula Column Fallback**: Team workbooks protect formula columns (`team_member` `B:J`, `master_evaluations` `B:D, F:H`). When deleting rows:
   - Sort `delete_row_numbers` descending (`sorted(rows, reverse=True)`).
   - Wrap `deleteDimension` with `_is_protected_cell_error(err)` fallback to `values:batchClear` on editable key cells (e.g., `user_id` or `employee_user_id` / `evaluator_user_id`).
5. **Bounded Retries**: Use `max_retries=5, retry_forever=False` for interactive Quick Actions (never hang Streamlit threads indefinitely).
6. **Zero Duplicate Definitions**: Check `src/sheets_client.py` before adding helpers (`F811` / AST duplicate check is enforced in `tests/test_p0_safety_fixes.py`).

## Implementation Steps
1. Implement `find_<issue>_rows(gc, spreadsheet_id, ...)` returning `spreadsheet_id`, `rows`, `headers`, and `fingerprint`.
2. Implement `<mutate>_<issue>_rows(gc, spreadsheet_id, ..., expected_fingerprint)`:
   - Validate non-empty `spreadsheet_id` and `expected_fingerprint`.
   - Call `_assert_not_protected_system_spreadsheet(spreadsheet_id)`.
   - Re-run `find_<issue>_rows` and verify `current["fingerprint"] == expected_fingerprint`.
   - Apply batched Sheets v4 `values:batchUpdate`, `:batchUpdate` (`deleteDimension`), or `values:batchClear` with protected-cell fallback.
3. Wire orchestrator (`load_<issue>_preview`, `execute_<issue>_resolution`) calling `rescan_single_team_into_snapshot()` on success and handling `SnapshotPersistenceError` vs `TeamRescanError` distinctly.
4. On UI apply, invalidate snapshot cache and set `st.session_state["_select_latest_snapshot"] = True`.

## Common Mistakes to Avoid
- Deleting rows in ascending order (shifts subsequent row indices).
- Forgetting `_assert_not_protected_system_spreadsheet()` on a new mutator.
- Mutating without `expected_fingerprint` re-check.

## Required Tests & References
- Write offline tests covering: happy path, stale fingerprint rejection, Viewer `PermissionError`, protected-system-sheet rejection (`FINAL_MASTER_SPREADSHEET_ID`, `REPORT_SPREADSHEET_ID`), and protected-cell fallback.
- Key files: `src/sheets_client.py`, `src/ui/tab_monitor.py`, `tests/test_duplicate_roster_resolution.py`, `tests/test_missing_year_resolution.py`, `tests/test_p0_safety_fixes.py`, `docs/architecture/BUSINESS_LOGIC.md`.
