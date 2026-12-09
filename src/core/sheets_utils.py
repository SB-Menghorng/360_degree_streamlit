"""Shared Google Sheets A1 helpers, system-spreadsheet guards, and safe path utilities."""

from pathlib import Path


def col_index_to_letter(zero_based_idx: int) -> str:
    """Convert 0-based column index to A1 column letters (0 -> A, 25 -> Z, 26 -> AA)."""
    idx = int(zero_based_idx)
    if idx < 0:
        raise ValueError(f"Column index must be non-negative, got {idx}.")
    letters: list[str] = []
    while True:
        idx, rem = divmod(idx, 26)
        letters.append(chr(ord("A") + rem))
        if idx == 0:
            break
        idx -= 1
    return "".join(reversed(letters))


def assert_not_protected_system_spreadsheet(spreadsheet_id: str) -> None:
    """Prevent destructive team-level actions from ever targeting core system spreadsheets."""
    from src.config import (
        ACCOUNT_SPREADSHEET_ID,
        CHECKPOINT_SPREADSHEET_ID,
        COLLECTED_CACHE_SPREADSHEET_ID,
        EXPORT_TARGET_SPREADSHEET_ID,
        FINAL_MASTER_SPREADSHEET_ID,
        REPORT_SPREADSHEET_ID,
        SOURCE_SPREADSHEET_ID,
        TARGET_SPREADSHEET_ID,
        TEMPLATE_SPREADSHEET_ID,
    )

    sid = str(spreadsheet_id or "").strip()
    protected = {
        str(x).strip()
        for x in (
            FINAL_MASTER_SPREADSHEET_ID,
            TARGET_SPREADSHEET_ID,
            EXPORT_TARGET_SPREADSHEET_ID,
            CHECKPOINT_SPREADSHEET_ID,
            REPORT_SPREADSHEET_ID,
            ACCOUNT_SPREADSHEET_ID,
            COLLECTED_CACHE_SPREADSHEET_ID,
            SOURCE_SPREADSHEET_ID,
            TEMPLATE_SPREADSHEET_ID,
        )
        if str(x or "").strip()
    }
    if sid and sid in protected:
        raise PermissionError(
            f"Refusing team-level mutation on protected system spreadsheet '{sid}'."
        )


def safe_non_overwriting_path(
    directory: Path,
    stem: str,
    suffix: str,
    run_id: str,
) -> Path:
    """Return a non-overwriting path inside directory, appending a short run_id/counter if needed."""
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
