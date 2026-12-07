"""Administrative Google Drive cleanup utilities (kept separate from pipeline runs)."""

from pathlib import Path
from urllib.parse import quote

import gspread

from src.config import REGISTRY_JSON_FILE
from src.registry import load_spreadsheet_registry, save_spreadsheet_registry


def delete_files_by_prefix(
    gc: gspread.Client,
    name_prefix: str = "KFP_Team_Evaluations2_",
) -> list[dict]:
    """Search for non-trashed Drive files matching prefix and move them to trash."""
    print(f"Searching for files starting with '{name_prefix}'...")
    query = f"name contains '{name_prefix}' and trashed = false"
    encoded_query = quote(query)
    url = f"https://www.googleapis.com/drive/v3/files?q={encoded_query}&fields=files(id, name)"

    try:
        response = gc.http_client.request("get", url)
        if not response.ok:
            print(f"Failed to search files: {response.text}")
            return []

        files = response.json().get("files", [])
        if not files:
            print(f"No files found starting with '{name_prefix}'.")
            return []

        deleted_count = 0
        for file_info in files:
            file_id = file_info["id"]
            file_name = file_info["name"]
            trash_url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
            trash_response = gc.http_client.request(
                "patch", trash_url, json={"trashed": True}
            )
            if trash_response.ok or trash_response.status_code == 200:
                print(f"  Trashed: '{file_name}' (ID: {file_id})")
                deleted_count += 1
            else:
                print(
                    f"  Failed to trash: '{file_name}' "
                    f"(Status: {trash_response.status_code})"
                )

        print(f"Successfully moved {deleted_count} file(s) to Google Drive trash.")
        return files
    except Exception as error:
        print(f"An error occurred during cleanup: {error}")
        return []


def cleanup_kfp_team_spreadsheets(
    gc: gspread.Client,
    dry_run: bool = True,
    registry_path: Path = REGISTRY_JSON_FILE,
) -> list[dict]:
    """Preview or move registered team spreadsheets to Google Drive trash."""
    registry = load_spreadsheet_registry(registry_path)
    if not registry:
        print("No registered team spreadsheets to clean up.")
        return []

    target_files = []
    for team_name, info in registry.items():
        spreadsheet_id = info.get("spreadsheet_id")
        if not spreadsheet_id:
            print(f"Missing spreadsheet ID for team: {team_name}")
            continue
        target_files.append({
            "team": team_name,
            "id": spreadsheet_id,
            "name": info.get(
                "spreadsheet_title", f"KFP_Team_Evaluations_{team_name}"
            ),
        })

    if dry_run:
        return target_files

    confirmation = input(
        "\nType DELETE to move these spreadsheets to trash: "
    ).strip()
    if confirmation != "DELETE":
        print("Cleanup cancelled. Nothing was deleted.")
        return []

    deleted_files = []
    for file_info in target_files:
        team_name = file_info["team"]
        spreadsheet_id = file_info["id"]
        try:
            url = (
                "https://www.googleapis.com/drive/v3/files/"
                f"{quote(spreadsheet_id, safe='')}"
            )
            gc.http_client.request("patch", url, json={"trashed": True})
            registry.pop(team_name, None)
            deleted_files.append(file_info)
            save_spreadsheet_registry(registry, registry_path)
        except Exception as error:
            print(f"Failed to trash '{file_info['name']}': {error}")

    return deleted_files
