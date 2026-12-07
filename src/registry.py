"""Local JSON registry persistence for generated team spreadsheets."""

import json
from pathlib import Path

from src.config import REGISTRY_JSON_FILE


def load_spreadsheet_registry(registry_path: Path = REGISTRY_JSON_FILE) -> dict:
    """Load previously generated team spreadsheet IDs from JSON."""
    if not registry_path.exists():
        return {}

    try:
        with registry_path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except (json.JSONDecodeError, OSError) as error:
        raise RuntimeError(f"Could not load {registry_path}: {error}") from error


def save_spreadsheet_registry(
    registry: dict, registry_path: Path = REGISTRY_JSON_FILE
) -> None:
    """Persist team spreadsheet IDs so future runs can reuse them."""
    with registry_path.open("w", encoding="utf-8") as file:
        json.dump(registry, file, indent=4, ensure_ascii=False)
