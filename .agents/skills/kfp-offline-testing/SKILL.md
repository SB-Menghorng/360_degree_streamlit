---
name: kfp-offline-testing
description: Author and run fast, deterministic, 100% offline unittest, fake Google Sheets, Notebook 02, and Streamlit AppTest suites without touching live Google services or real PII directories.
---

# KFP Offline Testing

## Purpose
Keep every change verified offline using deterministic fakes, temporary directories, and PowerShell-compatible test commands.

## When to Use
- Before and after every bug fix, feature change, or refactoring across `src/`, `app.py`, or `notebooks/`.

## Strict Testing Rules
1. **100% Offline Only**: Never authenticate or hit live Google Sheets/Drive. Mock `get_authenticated_gspread_client`, `gspread.service_account` / `gspread.oauth`, or pass fake `gc` objects whose `.open_by_key(...)` and `.http_client.request(...)` are stubbed.
2. **Synthetic Data Only**: Never read real files from `data/`, `reports/`, `secrets/`, `.env`, or `.streamlit/secrets.toml` in tests. Use `tempfile.TemporaryDirectory()` and anonymized IDs (`KFP1-001`, `E001`, `SUP01`).
3. **Exact CSV String Semantics**: Remember `dtype=str, keep_default_na=False` and test leading-zero preservation (`"00123"`).

## Established Test Patterns
- **Sheets HTTP + Worksheet Fakes**:
  - Stub `fake_gc.http_client.request` for `read_worksheet_values_with_retry`, `read_spreadsheet_tabs_with_retry`, and `sheets_client` Quick Action mutators (`values:batchUpdate`, `:batchUpdate` `deleteDimension`, `values:batchClear`, Drive trash).
  - See `_FakeSheetsBackend` (`tests/test_duplicate_roster_resolution.py`), `_FakeEvalSheetsBackend` (`tests/test_missing_year_resolution.py`), and `_FakeMasterWorksheet` (`tests/test_p0_1_hardening.py`).
- **Streamlit `AppTest` Rules**:
  - Pass a named function (`AppTest.from_function(_fn, args=(...))`) — **never** a `lambda` (Streamlit magic compilation raises `SyntaxError`).
  - For `AppTest.from_file("app.py")`, patch `MONITORING_REPORTS_DIR` and `read_dashboard_passwords` so tests remain isolated from local disk.
- **Notebook Offline Execution (`TestR07Notebook02OfflineRuntime`)**:
  - Parse `.ipynb` JSON with `json.loads`, compile/exec code cells in an isolated namespace with patched `CHECKPOINTS_DIR`, `EXPORTS_DIR`, `load_spreadsheet_registry`, and fake `gc`, asserting `O:Z` formulas and `A1:N1` headers stay untouched.
- **Quick Action Regression Minimums**: Every Quick Action requires offline tests for: (a) happy-path preview + apply + verify, (b) stale-preview fingerprint rejection, (c) Viewer `PermissionError`, (d) `_assert_not_protected_system_spreadsheet` rejection, and (e) protected-cell fallback.

## Verification Commands (Windows PowerShell)
```powershell
# Targeted module
.venv\Scripts\python.exe -m unittest tests.test_p0_safety_fixes tests.test_p0_1_hardening -v

# Full offline suite
.venv\Scripts\python.exe -m unittest discover -s tests -v
```
