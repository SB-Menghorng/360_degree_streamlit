"""Pure DataFrame cleaning, user harmonization, auditing, and language detection."""

import re
from typing import Iterable

import pandas as pd

from src.config import (
    DEFAULT_USER_STATUS,
    OFFICIAL_EXPECTED_COLUMNS,
    STANDARDIZED_USER_COLUMNS,
)


def clean_and_rename_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Strip whitespace from column names and disambiguate duplicate Club/Team/NO columns."""
    df_clean = df.copy()
    original_cols = [str(col).strip() for col in df_clean.columns]

    new_cols = []
    seen: dict[str, int] = {}

    for col in original_cols:
        if col in seen:
            seen[col] += 1
            if col == "Club":
                new_cols.append("peer_club")
            elif col == "Team":
                new_cols.append("peer_team")
            elif col == "NO":
                new_cols.append("no_2")
            else:
                new_cols.append(f"{col}_{seen[col]}")
        else:
            seen[col] = 0
            if col == "Club":
                new_cols.append("employee_club")
            elif col == "Team":
                new_cols.append("employee_team")
            elif col == "ID":
                new_cols.append("employee_id")
            else:
                new_cols.append(col.lower().replace(" ", "_").replace("'", ""))

    df_clean.columns = new_cols
    return df_clean


def clean_official_users(
    df_raw_official: pd.DataFrame,
    drop_last_row: bool = True,
) -> pd.DataFrame:
    """Validate and rename the 17-column official employee master roster."""
    df_official = df_raw_official.copy()
    if drop_last_row and len(df_official) > 0:
        df_official = df_official.iloc[:-1]

    df_official.columns = [str(col).strip() for col in df_official.columns]
    if len(df_official.columns) != len(OFFICIAL_EXPECTED_COLUMNS):
        raise ValueError(
            f"Expected {len(OFFICIAL_EXPECTED_COLUMNS)} columns, "
            f"but found {len(df_official.columns)}. "
            f"Original columns: {df_official.columns.tolist()}"
        )

    df_official.columns = OFFICIAL_EXPECTED_COLUMNS
    return df_official


def replace_qc_label(
    df: pd.DataFrame,
    columns: Iterable[str],
) -> pd.DataFrame:
    """Replace 'QC' abbreviation with 'Quality Control' in specified columns."""
    df_out = df.copy()
    for col in columns:
        if col in df_out.columns:
            df_out[col] = df_out[col].replace({"QC": "Quality Control"})
    return df_out


def standardize_missing_org_fields(
    df: pd.DataFrame,
    columns: Iterable[str] = ("team", "club", "unit"),
    fill_value: str = "Not applicable",
) -> pd.DataFrame:
    """Normalize empty/NaN organizational fields to a consistent placeholder."""
    df_out = df.copy()
    for col in columns:
        if col in df_out.columns:
            df_out[col] = df_out[col].fillna(fill_value).astype(str).str.strip()
            df_out[col] = df_out[col].replace(
                {"": fill_value, "nan": fill_value, "NaN": fill_value}
            )
    return df_out


def create_unique_standardized_users(
    df_raw: pd.DataFrame,
    df_official: pd.DataFrame,
) -> pd.DataFrame:
    """Merge official master roster and raw evaluation logs into a unique user table."""
    df_r = df_raw.copy()
    df_off = df_official.copy()

    df_r.columns = [str(col).strip().lower() for col in df_r.columns]
    df_off.columns = [str(col).strip().lower() for col in df_off.columns]

    raw_team_metadata: dict[str, dict[str, str]] = {}
    if "employee_team" in df_r.columns:
        for _, row in df_r.iterrows():
            t = str(row.get("employee_team", "")).strip()
            c = str(row.get("employee_club", "")).strip()
            u = str(row.get("unit", "")).strip()
            if t and t != "nan" and t not in raw_team_metadata:
                raw_team_metadata[t] = {
                    "club": c if (c and c != "nan") else "",
                    "unit": u if (u and u != "nan") else "",
                }

    official_id_col = "id" if "id" in df_off.columns else df_off.columns[1]
    official_dict = (
        df_off.drop_duplicates(subset=[official_id_col])
        .set_index(official_id_col)
        .to_dict("index")
    )

    unique_users_dict: dict[str, dict[str, str]] = {}
    for u_id, official_record in official_dict.items():
        u_id_clean = str(u_id).strip()
        if not u_id_clean or u_id_clean == "nan":
            continue
        unique_users_dict[u_id_clean] = {
            "user_id": u_id_clean,
            "user_kh_name": str(official_record.get("name_kh", "")).strip(),
            "user_eng_name": str(official_record.get("name_eng", "")).strip(),
            "user_supervisor_id": "",
            "role": str(official_record.get("position", "")).strip(),
            "club": "",
            "team": "",
            "unit": "",
            "status": DEFAULT_USER_STATUS,
        }

    if "employee_id" in df_r.columns:
        for _, row in df_r.iterrows():
            user_id = str(row.get("employee_id", "")).strip()
            if not user_id or user_id == "nan":
                continue
            if user_id in unique_users_dict:
                raw_team = str(row.get("employee_team", "")).strip()
                raw_club = str(row.get("employee_club", "")).strip()
                raw_unit = str(row.get("unit", "")).strip()
                raw_sup_id = str(row.get("id_supervisor", "")).strip()

                if raw_team and raw_team != "nan":
                    unique_users_dict[user_id]["team"] = raw_team
                if raw_club and raw_club != "nan":
                    unique_users_dict[user_id]["club"] = raw_club
                if raw_unit and raw_unit != "nan":
                    unique_users_dict[user_id]["unit"] = raw_unit
                if raw_sup_id and raw_sup_id != "nan":
                    unique_users_dict[user_id]["user_supervisor_id"] = raw_sup_id

    for u_id, user_data in unique_users_dict.items():
        if not user_data["team"] or user_data["team"] == "nan":
            off_rec = official_dict.get(u_id, {})
            off_team = str(off_rec.get("team", "")).strip()
            user_data["team"] = off_team if off_team != "nan" else ""

            if off_team in raw_team_metadata:
                user_data["club"] = raw_team_metadata[off_team]["club"]
                user_data["unit"] = raw_team_metadata[off_team]["unit"]
            else:
                user_data["club"] = ""
                user_data["unit"] = ""

        if not user_data["user_supervisor_id"]:
            off_rec = official_dict.get(u_id, {})
            if "id_supervisor" in off_rec:
                sup_candidate = str(off_rec.get("id_supervisor", "")).strip()
                if sup_candidate and sup_candidate != "nan":
                    user_data["user_supervisor_id"] = sup_candidate

    for _, user_data in unique_users_dict.items():
        sup_id = user_data["user_supervisor_id"]
        if sup_id and sup_id in official_dict:
            sup_rec = official_dict[sup_id]
            sup_eng = str(sup_rec.get("name_eng", "")).strip()
            sup_kh = str(sup_rec.get("name_kh", "")).strip()
            if sup_eng and sup_kh:
                user_data["supervisor_name"] = f"{sup_eng} ({sup_kh})"
            else:
                user_data["supervisor_name"] = sup_eng or sup_kh
        else:
            user_data["supervisor_name"] = ""

    df_out = pd.DataFrame(list(unique_users_dict.values()))
    if df_out.empty:
        return pd.DataFrame(columns=STANDARDIZED_USER_COLUMNS)
    return df_out[STANDARDIZED_USER_COLUMNS]


def _normalize_official_columns(df_official_user: pd.DataFrame) -> tuple[pd.DataFrame, str]:
    """Lowercase and disambiguate official roster columns, returning (df, id_col)."""
    df_clean = df_official_user.copy()
    df_clean.columns = [str(col).strip().lower() for col in df_clean.columns]

    official_cols = []
    seen: dict[str, int] = {}
    for col in df_clean.columns:
        if col in seen:
            seen[col] += 1
            official_cols.append(f"{col}_{seen[col]}")
        else:
            seen[col] = 0
            official_cols.append(col)
    df_clean.columns = official_cols

    id_col = "id" if "id" in df_clean.columns else df_clean.columns[1]
    return df_clean, id_col


def get_missing_official_users(
    df_official_user: pd.DataFrame,
    df_unique_standardized: pd.DataFrame,
    drop_last_row: bool = False,
) -> pd.DataFrame:
    """Identify official users missing from the standardized user list."""
    df_official_clean, id_col = _normalize_official_columns(df_official_user)
    if drop_last_row and len(df_official_clean) > 0:
        df_official_clean = df_official_clean.iloc[:-1].copy()

    official_ids = set(df_official_clean[id_col].dropna().astype(str).str.strip())
    standardized_ids = set(
        df_unique_standardized["user_id"].dropna().astype(str).str.strip()
    )
    missing_ids = official_ids - standardized_ids

    df_missing = df_official_clean[df_official_clean[id_col].isin(missing_ids)].copy()
    desired_cols = [
        id_col,
        "name_eng",
        "name_kh",
        "sex",
        "position",
        "building",
        "unit",
        "team",
    ]
    display_cols = [c for c in desired_cols if c in df_missing.columns]
    df_missing = df_missing[display_cols]
    return df_missing


def merge_missing_into_standardized(
    df_standardized_users: pd.DataFrame,
    df_official_user: pd.DataFrame,
    drop_last_row: bool = False,
) -> pd.DataFrame:
    """Append missing official users into the standardized user DataFrame."""
    df_official_clean, id_col = _normalize_official_columns(df_official_user)
    if drop_last_row and len(df_official_clean) > 0:
        df_official_clean = df_official_clean.iloc[:-1].copy()

    official_ids = set(df_official_clean[id_col].dropna().astype(str).str.strip())
    standardized_ids = set(
        df_standardized_users["user_id"].dropna().astype(str).str.strip()
    )
    missing_ids = official_ids - standardized_ids

    df_missing_raw = df_official_clean[
        df_official_clean[id_col].isin(missing_ids)
    ].copy()

    mapped_missing = pd.DataFrame({
        "user_id": df_missing_raw.get(id_col, ""),
        "user_kh_name": df_missing_raw.get("name_kh", ""),
        "user_eng_name": df_missing_raw.get("name_eng", ""),
        "user_supervisor_id": "",
        "role": df_missing_raw.get("position", ""),
        "club": df_missing_raw.get("club", ""),
        "team": df_missing_raw.get("team", ""),
        "unit": df_missing_raw.get("unit", ""),
        "status": DEFAULT_USER_STATUS,
    })

    df_combined = pd.concat(
        [df_standardized_users, mapped_missing], ignore_index=True
    )
    return df_combined.drop_duplicates(subset=["user_id"]).reset_index(drop=True)


def detect_language(
    text: str | None,
    non_khmer_label: str = "English",
) -> str:
    """Detect whether text contains Khmer Unicode characters (\\u1780-\\u17FF)."""
    if not text or pd.isna(text):
        return "Unknown"
    khmer_pattern = re.compile(r"[\u1780-\u17FF]")
    if khmer_pattern.search(str(text).strip()):
        return "Khmer"
    return non_khmer_label


def check_team_org_consistency(
    df_standardized: pd.DataFrame,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Return teams that map to multiple clubs or multiple units."""
    team_club = df_standardized.groupby("team")["club"].unique()
    team_unit = df_standardized.groupby("team")["unit"].unique()
    inconsistent_clubs = {
        team: list(clubs) for team, clubs in team_club.items() if len(clubs) > 1
    }
    inconsistent_units = {
        team: list(units) for team, units in team_unit.items() if len(units) > 1
    }
    return inconsistent_clubs, inconsistent_units


def compare_team_sets(
    df_clean_raw: pd.DataFrame,
    df_standardized: pd.DataFrame,
) -> dict[str, list[str]]:
    """Compare unique team names between raw evaluation logs and standardized users."""
    raw_teams = set(
        df_clean_raw["employee_team"].dropna().astype(str).str.strip().unique()
    )
    std_teams = set(
        df_standardized["team"].dropna().astype(str).str.strip().unique()
    )
    return {
        "common": sorted(raw_teams.intersection(std_teams)),
        "only_in_raw": sorted(raw_teams - std_teams),
        "only_in_standardized": sorted(std_teams - raw_teams),
    }


def audit_non_khmer_names(
    df_official_user: pd.DataFrame,
    column: str = "name_kh",
) -> pd.DataFrame:
    """Filter official user records whose specified name column lacks Khmer script."""
    df_check = df_official_user.copy()
    df_check.columns = [str(col).strip().lower() for col in df_check.columns]
    if column not in df_check.columns:
        raise ValueError(
            f"Column '{column}' not found. Available: {df_check.columns.tolist()}"
        )
    df_check["script_type"] = df_check[column].apply(
        lambda val: detect_language(val, non_khmer_label="English/Non-Khmer")
    )
    disp_cols = [
        c
        for c in ["id", "name_kh", "name_eng", "position", "building"]
        if c in df_check.columns
    ]
    return df_check[df_check["script_type"] == "English/Non-Khmer"][disp_cols]

