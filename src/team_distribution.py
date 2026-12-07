"""Team spreadsheet generation, summary publishing, and team evaluation collection."""

from pathlib import Path
import time

import gspread
import pandas as pd
from tqdm import tqdm

from src.config import (
    AUTHORIZED_USER_FILE,
    CREDENTIALS_FILE,
    EVALUATION_COLUMNS,
    REGISTRY_JSON_FILE,
    STANDARDIZED_USER_COLUMNS,
    TARGET_SPREADSHEET_ID,
    TEMPLATE_EXTRA_ROWS,
    TEMPLATE_SPREADSHEET_ID,
)
from src.registry import load_spreadsheet_registry, save_spreadsheet_registry
from src.sheets_client import (
    read_worksheet_values_with_retry,
    resolve_spreadsheet_id,
    update_worksheet_data,
)


def get_or_create_spreadsheet(
    gc: gspread.Client,
    team_name: str,
    file_title: str,
    registry: dict,
    template_spreadsheet_id: str = TARGET_SPREADSHEET_ID,
    registry_path: Path = REGISTRY_JSON_FILE,
) -> gspread.Spreadsheet:
    """Reuse an existing team spreadsheet or copy the template with 2 required tabs."""
    required_sheets = {"user", "master_evaluations"}
    existing = registry.get(team_name)
    spreadsheet = None

    if existing and existing.get("spreadsheet_id"):
        try:
            spreadsheet = gc.open_by_key(existing["spreadsheet_id"])
            print(f"  Reusing existing spreadsheet: {existing['spreadsheet_id']}")
        except gspread.exceptions.SpreadsheetNotFound:
            print("  Saved spreadsheet not found. Creating a replacement.")
            spreadsheet = None

    if spreadsheet is None:
        response = gc.http_client.request(
            "post",
            f"https://www.googleapis.com/drive/v3/files/{template_spreadsheet_id}/copy",
            json={"name": file_title},
        )
        copied_file = response.json()
        if "id" not in copied_file:
            raise RuntimeError(
                f"Google Drive API did not return a spreadsheet ID: {copied_file}"
            )

        spreadsheet = gc.open_by_key(copied_file["id"])
        print(f"  Created spreadsheet: {copied_file['id']}")
        try:
            spreadsheet.share(None, perm_type="anyone", role="writer")
        except Exception as error:
            print(f"  Warning: Could not set public permissions: {error}")

    for worksheet in spreadsheet.worksheets():
        if worksheet.title not in required_sheets:
            spreadsheet.del_worksheet(worksheet)

    existing_titles = {ws.title for ws in spreadsheet.worksheets()}
    if "user" not in existing_titles:
        spreadsheet.add_worksheet(title="user", rows=100, cols=20)
    if "master_evaluations" not in existing_titles:
        spreadsheet.add_worksheet(title="master_evaluations", rows=100, cols=20)

    registry[team_name] = {
        "spreadsheet_id": spreadsheet.id,
        "spreadsheet_title": file_title,
    }
    save_spreadsheet_registry(registry, registry_path)
    return spreadsheet


def split_evaluations_by_team(
    gc: gspread.Client,
    target_teams: list[str],
    df_unique_standardized: pd.DataFrame,
    df_master_relationships: pd.DataFrame,
    registry_path: Path = REGISTRY_JSON_FILE,
    template_spreadsheet_id: str = TARGET_SPREADSHEET_ID,
) -> tuple[list[str], list[str]]:
    """Split evaluation data into 2-tab ('user', 'master_evaluations') team sheets."""
    valid_teams = [
        t for t in target_teams if t and str(t).strip().lower() != "nan"
    ]
    if not valid_teams:
        print("No valid teams found.")
        return [], []

    registry = load_spreadsheet_registry(registry_path)
    df_std = df_unique_standardized.copy()
    df_std.columns = df_std.columns.str.strip()

    successful_teams: list[str] = []
    failed_teams: list[str] = []

    for team_name in valid_teams:
        file_title = f"KFP_Team_Evaluations_{team_name}"
        df_team_users = df_std[
            df_std["team"].astype(str).str.strip() == str(team_name).strip()
        ].reset_index(drop=True)
        team_user_ids = set(df_team_users["user_id"].astype(str).str.strip())
        df_team_evals = df_master_relationships[
            df_master_relationships["employee_user_id"]
            .astype(str)
            .str.strip()
            .isin(team_user_ids)
        ].copy()

        success = False
        reauthenticated = False
        max_attempts = 5

        for attempt in range(1, max_attempts + 1):
            try:
                new_sheet = get_or_create_spreadsheet(
                    gc,
                    team_name,
                    file_title,
                    registry,
                    template_spreadsheet_id=template_spreadsheet_id,
                    registry_path=registry_path,
                )
                update_worksheet_data(new_sheet.worksheet("user"), df_team_users)
                update_worksheet_data(
                    new_sheet.worksheet("master_evaluations"), df_team_evals
                )

                extra_sheets = [
                    ws
                    for ws in new_sheet.worksheets()
                    if ws.title not in {"user", "master_evaluations"}
                ]
                if extra_sheets:
                    new_sheet.batch_update({
                        "requests": [
                            {"deleteSheet": {"sheetId": ws.id}}
                            for ws in extra_sheets
                        ]
                    })

                success = True
                successful_teams.append(team_name)
                break
            except Exception as error:
                error_message = str(error)
                response = getattr(error, "response", None)
                status_code = getattr(response, "status_code", None)

                if "invalid_grant" in error_message.lower() and not reauthenticated:
                    try:
                        gc = gspread.oauth(
                            credentials_filename=str(CREDENTIALS_FILE),
                            authorized_user_filename=str(AUTHORIZED_USER_FILE),
                        )
                        reauthenticated = True
                        time.sleep(2)
                        continue
                    except Exception:
                        break

                if status_code == 429 or "[429]" in error_message:
                    if attempt < max_attempts:
                        wait_seconds = min(65 * (2 ** (attempt - 1)), 300)
                        time.sleep(wait_seconds)
                        continue

                print(f"Error processing team '{team_name}': {error_message}")
                break

        if not success:
            failed_teams.append(team_name)
        time.sleep(2)

    return successful_teams, failed_teams


def build_team_member_formula_rows(
    df_team_members: pd.DataFrame,
    extra_rows: int = TEMPLATE_EXTRA_ROWS,
) -> list[list[str]]:
    """Build 'team_member' sheet rows (header + XLOOKUP formulas + blank padding)."""
    padded = pd.concat(
        [
            df_team_members,
            pd.DataFrame(
                None,
                index=range(extra_rows),
                columns=df_team_members.columns,
            ),
        ],
        ignore_index=True,
    ).fillna("")

    rows = []
    for idx, row in padded.reset_index(drop=True).iterrows():
        excel_row = idx + 2
        u_id = "" if pd.isna(row.get("user_id")) else str(row.get("user_id")).strip()

        lookup_formula_user1 = (
            f'=IF(A{excel_row}="", "", '
            f"XLOOKUP(A{excel_row}, user!A2:A, "
            f"CHOOSECOLS(user!A2:J, 2, 3, 4)))"
        )
        lookup_formula_user2 = (
            f'=IF(A{excel_row}="", "", '
            f"XLOOKUP(A{excel_row}, user!A2:A, "
            f"CHOOSECOLS(user!A2:J, 6, 7, 8, 9, 10), "
            f'"Invalid ID"))'
        )
        lookup_formula_user3 = (
            f'=IF(D{excel_row}="", "", '
            f"XLOOKUP(D{excel_row}, user!A2:A, "
            f'user!B2:B, "Invalid ID"))'
        )

        rows.append([
            u_id,
            lookup_formula_user1,
            "",
            "",
            lookup_formula_user3,
            lookup_formula_user2,
            "",
            "",
            "",
            "",
        ])

    return [STANDARDIZED_USER_COLUMNS] + rows


def build_evaluation_formula_rows(
    df_team_evals: pd.DataFrame,
    extra_rows: int = TEMPLATE_EXTRA_ROWS,
) -> list[list[str]]:
    """Build 'master_evaluations' sheet rows (header + XLOOKUP/LET formulas + padding)."""
    padded = pd.concat(
        [
            df_team_evals,
            pd.DataFrame(
                None,
                index=range(extra_rows),
                columns=df_team_evals.columns,
            ),
        ],
        ignore_index=True,
    ).fillna("")

    rows = []
    for idx, row in padded.reset_index(drop=True).iterrows():
        excel_row = idx + 2
        employee_formula = (
            f'=IF(A{excel_row}="", "", '
            f"XLOOKUP(A{excel_row}, team_member!A2:A, "
            f"CHOOSECOLS(team_member!A2:J, 3, 7, 8), "
            f'"Invalid ID"))'
        )
        evaluator_formula = (
            f"=LET(ids, E{excel_row}, "
            f"users, user!A2:A, "
            f'IF(ids="", "", '
            f"XLOOKUP(ids, users, "
            f"CHOOSECOLS(user!A2:J, 3, 7, 8), "
            f'"Invalid ID")))'
        )

        rows.append([
            "" if pd.isna(row["employee_user_id"]) else row["employee_user_id"],
            employee_formula,
            "",
            "",
            "" if pd.isna(row["evaluator_user_id"]) else row["evaluator_user_id"],
            evaluator_formula,
            "",
            "",
            "" if pd.isna(row["relationship_type"]) else row["relationship_type"],
            "" if pd.isna(row["strength"]) else row["strength"],
            "" if pd.isna(row["status"]) else row["status"],
            "" if pd.isna(row["year"]) else row["year"],
        ])

    return [EVALUATION_COLUMNS] + rows


def split_evaluations_by_team_template(
    teams: list[str],
    gc: gspread.Client,
    df_unique_standardized: pd.DataFrame,
    df_master_relationships: pd.DataFrame,
    template_spreadsheet_id: str = TEMPLATE_SPREADSHEET_ID,
    registry_path: Path = REGISTRY_JSON_FILE,
    reuse_existing: bool = False,
    extra_rows: int = TEMPLATE_EXTRA_ROWS,
    return_failures: bool = False,
) -> list[str] | tuple[list[str], list[dict[str, str]]]:
    """Create/update 3-tab template spreadsheets with live XLOOKUP formulas per team."""
    df_std_sorted = df_unique_standardized[STANDARDIZED_USER_COLUMNS].copy()
    registry = load_spreadsheet_registry(registry_path)
    successful_teams: list[str] = []
    failed_teams: list[dict[str, str]] = []
    required_sheets = {"team_member", "master_evaluations", "user"}

    teams_to_process = [
        str(team).strip()
        for team in teams
        if team and str(team).strip().lower() != "nan"
    ]

    with tqdm(
        total=len(teams_to_process),
        desc="Preparing teams",
        unit="team",
        dynamic_ncols=True,
    ) as progress:
        for team_name in teams_to_process:
            progress.set_description(f"Team: {team_name}")
            file_title = f"KFP_Team_Evaluations2_{team_name}"

            df_team_members = df_std_sorted[
                df_std_sorted["team"].astype(str).str.strip() == team_name
            ].copy()
            team_member_ids = set(
                df_team_members["user_id"].astype(str).str.strip()
            )
            df_team_evals = df_master_relationships[
                df_master_relationships["employee_user_id"]
                .astype(str)
                .str.strip()
                .isin(team_member_ids)
            ].copy()

            spreadsheet = None
            try:
                if reuse_existing and team_name in registry:
                    existing_id = registry[team_name].get("spreadsheet_id")
                    if existing_id:
                        try:
                            spreadsheet = gc.open_by_key(existing_id)
                        except gspread.exceptions.SpreadsheetNotFound:
                            spreadsheet = None

                if spreadsheet is None:
                    response = gc.http_client.request(
                        "post",
                        f"https://www.googleapis.com/drive/v3/files/{template_spreadsheet_id}/copy",
                        json={"name": file_title},
                    )
                    response.raise_for_status()
                    copied_file = response.json()
                    if "id" not in copied_file:
                        raise RuntimeError(
                            f"Failed to copy template for {team_name}: {copied_file}"
                        )
                    spreadsheet = gc.open_by_key(copied_file["id"])
                    try:
                        spreadsheet.share(None, perm_type="anyone", role="writer")
                    except Exception as error:
                        tqdm.write(f"Warning: Could not set permissions: {error}")

                existing_titles = {ws.title for ws in spreadsheet.worksheets()}
                for sheet_name in required_sheets:
                    if sheet_name not in existing_titles:
                        spreadsheet.add_worksheet(title=sheet_name, rows=100, cols=20)

                ws_team_member = spreadsheet.worksheet("team_member")
                ws_team_member.clear()
                ws_team_member.update(
                    values=build_team_member_formula_rows(df_team_members, extra_rows),
                    range_name="A1",
                    value_input_option="USER_ENTERED",
                )

                ws_eval = spreadsheet.worksheet("master_evaluations")
                ws_eval.clear()
                ws_eval.update(
                    values=build_evaluation_formula_rows(df_team_evals, extra_rows),
                    range_name="A1",
                    value_input_option="USER_ENTERED",
                )

                ws_user = spreadsheet.worksheet("user")
                update_worksheet_data(ws_user, df_std_sorted)

                extra_sheets = [
                    ws
                    for ws in spreadsheet.worksheets()
                    if ws.title not in required_sheets
                ]
                if extra_sheets:
                    spreadsheet.batch_update({
                        "requests": [
                            {"deleteSheet": {"sheetId": ws.id}} for ws in extra_sheets
                        ]
                    })

                registry[team_name] = {
                    "spreadsheet_id": spreadsheet.id,
                    "spreadsheet_title": file_title,
                }
                save_spreadsheet_registry(registry, registry_path)
                successful_teams.append(team_name)

                progress.set_postfix(
                    members=len(df_team_members),
                    evaluations=len(df_team_evals),
                    status="Completed",
                )
            except Exception as error:
                if not return_failures:
                    raise
                tqdm.write(f"Error processing team '{team_name}': {error}")
                failed_teams.append({"team_name": team_name, "error": str(error)})
                progress.set_postfix(status="Failed")
            progress.update(1)

    if return_failures:
        return successful_teams, failed_teams
    return successful_teams


def build_project_summary(
    df_unique_standardized: pd.DataFrame,
    registry: dict,
    project_name: str = "360 degree",
) -> pd.DataFrame:
    """Build a summary DataFrame linking each registered team to its club, unit, and URL."""
    df_std = df_unique_standardized.copy()
    df_std.columns = df_std.columns.str.strip()

    team_metadata = (
        df_std.groupby("team")
        .agg({
            "club": lambda x: ", ".join(sorted(x.dropna().astype(str).unique())),
            "unit": lambda x: ", ".join(sorted(x.dropna().astype(str).unique())),
        })
        .to_dict("index")
    )

    summary_rows = []
    for team_name, info in registry.items():
        spreadsheet_id = info.get("spreadsheet_id")
        spreadsheet_title = info.get(
            "spreadsheet_title", f"KFP_Team_Evaluations_{team_name}"
        )
        meta = team_metadata.get(team_name, {})
        summary_rows.append({
            "project_name": project_name,
            "team_name": team_name,
            "club": meta.get("club", "Not applicable"),
            "unit": meta.get("unit", "Not applicable"),
            "spreadsheet_title": spreadsheet_title,
            "google_sheet_link": f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}",
        })

    return pd.DataFrame(summary_rows)


def collect_team_evaluations(
    gc: gspread.Client,
    df_summary: pd.DataFrame,
    registry: dict,
    tab_name: str = "master_evaluations",
    delay_seconds: float = 1.2,
) -> pd.DataFrame:
    """Read and concatenate evaluation tabs across all teams listed in df_summary."""
    team_dfs: dict[str, pd.DataFrame] = {}

    for _, row in df_summary.iterrows():
        team_name = str(row.get("team_name", "")).strip()
        if not team_name or team_name in team_dfs:
            continue

        try:
            sh_id = resolve_spreadsheet_id(row, gc=gc, registry=registry)
            if not sh_id:
                raise ValueError("Could not resolve spreadsheet ID")
            df_ws = read_worksheet_values_with_retry(gc, sh_id, tab_name)
            df_ws["team_name"] = team_name
            team_dfs[team_name] = df_ws
            time.sleep(delay_seconds)
        except Exception as error:
            print(f"Could not read '{tab_name}' for team '{team_name}': {error}")

    if not team_dfs:
        return pd.DataFrame()
    return pd.concat(team_dfs.values(), ignore_index=True)
