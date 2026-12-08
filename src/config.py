"""Centralized configuration constants and schemas for the 360-degree evaluation pipeline."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
PHNOM_PENH_TZ = timezone(timedelta(hours=7))


def now_phnom_penh() -> datetime:
    """Return the current wall-clock time in Cambodia (Asia/Phnom_Penh, UTC+7)."""
    return datetime.now(PHNOM_PENH_TZ)


def _load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from a local .env file without overriding existing env vars."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def _resolve_path(env_var: str, default_relative: str) -> Path:
    """Resolve a configured path relative to BASE_DIR when not absolute."""
    raw = os.getenv(env_var, default_relative)
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else BASE_DIR / candidate


_load_dotenv(BASE_DIR / ".env")


def _get_config_str(key: str, default: str = "") -> str:
    """Read config from environment/.env first, then Streamlit secrets if available."""
    env_val = os.getenv(key)
    if env_val is not None and str(env_val).strip():
        return str(env_val).strip()
    try:
        import streamlit as st

        if key in st.secrets:
            sec_val = str(st.secrets[key]).strip()
            if sec_val:
                return sec_val
    except Exception:
        pass
    return default


# Local credential & registry paths
CREDENTIALS_FILE = _resolve_path("GOOGLE_CREDENTIALS_PATH", "secrets/credentials.json")
AUTHORIZED_USER_FILE = _resolve_path("GOOGLE_TOKEN_PATH", "secrets/authorized_user.json")
SERVICE_ACCOUNT_FILE = _resolve_path(
    "GOOGLE_SERVICE_ACCOUNT_PATH", "secrets/service_account.json"
)
REGISTRY_JSON_FILE = _resolve_path("REGISTRY_JSON_PATH", "config/team_spreadsheets.json")
SPREADSHEET_CYCLES_FILE = _resolve_path(
    "SPREADSHEET_CYCLES_PATH", "config/spreadsheet_cycles.json"
)
ACCOUNT_DATA_DIR = BASE_DIR / "data" / "account"
CHECKPOINTS_DIR = BASE_DIR / "data" / "checkpoints"
EXPORTS_DIR = BASE_DIR / "data" / "exports"
REPORTS_DIR = BASE_DIR / "reports"
MONITORING_REPORTS_DIR = REPORTS_DIR / "collection_monitoring"

# Google Spreadsheet IDs (configured via .env or Streamlit Secrets)
SOURCE_SPREADSHEET_ID = _get_config_str("SOURCE_SPREADSHEET_ID")
TARGET_SPREADSHEET_ID = _get_config_str("TARGET_SPREADSHEET_ID")
EXPORT_TARGET_SPREADSHEET_ID = _get_config_str("EXPORT_TARGET_SPREADSHEET_ID") or TARGET_SPREADSHEET_ID
TEMPLATE_SPREADSHEET_ID = _get_config_str("TEMPLATE_SPREADSHEET_ID")
FINAL_MASTER_SPREADSHEET_ID = _get_config_str("FINAL_MASTER_SPREADSHEET_ID")
FINAL_MASTER_WORKSHEET_GID = int(_get_config_str("FINAL_MASTER_WORKSHEET_GID", "0") or "0")
REPORT_SPREADSHEET_ID = _get_config_str("REPORT_SPREADSHEET_ID")
ACCOUNT_SPREADSHEET_ID = _get_config_str("ACCOUNT_SPREADSHEET_ID")
ACCOUNT_WORKSHEET_NAME = _get_config_str("ACCOUNT_WORKSHEET_NAME")
CHECKPOINT_SPREADSHEET_ID = _get_config_str("CHECKPOINT_SPREADSHEET_ID") or TARGET_SPREADSHEET_ID
CHECKPOINT_USERS_TAB = _get_config_str("CHECKPOINT_USERS_TAB", "user")
CHECKPOINT_MASTER_TAB = _get_config_str("CHECKPOINT_MASTER_TAB", "master_evaluations")
COLLECTED_CACHE_SPREADSHEET_ID = _get_config_str("COLLECTED_CACHE_SPREADSHEET_ID") or TARGET_SPREADSHEET_ID
COLLECTED_CACHE_WORKSHEET_NAME = _get_config_str("COLLECTED_CACHE_WORKSHEET_NAME", "collected_team_updates")

# Source worksheet IDs
RAW_DATA_WORKSHEET_ID = 1598350389
OFFICIAL_USERS_WORKSHEET_ID = 1327688526

# Evaluation defaults
DEFAULT_EVALUATION_YEAR = os.getenv("DEFAULT_EVALUATION_YEAR", "2026")
DEFAULT_EVALUATION_ROUND = int(os.getenv("DEFAULT_EVALUATION_ROUND", "2"))
TEAM_SPREADSHEET_PREFIX = "KFP_Team_Evaluations2_"
MIN_PEER_COUNT = int(os.getenv("MIN_PEER_COUNT", "5"))
MIN_PEER_COUNT_ONE_SUBORDINATE = int(os.getenv("MIN_PEER_COUNT_ONE_SUBORDINATE", "4"))
MIN_PEER_COUNT_MULTI_SUBORDINATE = int(os.getenv("MIN_PEER_COUNT_MULTI_SUBORDINATE", "1"))
EXACT_SUPERVISOR_COUNT = 1
NO_SUPERVISOR_TEAMS: tuple[str, ...] = tuple(
    t.strip()
    for t in (_get_config_str("NO_SUPERVISOR_TEAMS", "CEO") or "CEO").split(",")
    if t.strip()
)
MIN_SUBORDINATE_COUNT_IF_MANAGER = int(os.getenv("MIN_SUBORDINATE_COUNT_IF_MANAGER", "2"))
DEFAULT_RELATIONSHIP_STRENGTH = "1"
DEFAULT_RELATIONSHIP_STATUS = "ACTIVE"
DEFAULT_USER_STATUS = "working"
TEMPLATE_EXTRA_ROWS = 50
UPLOAD_BATCH_SIZE = int(os.getenv("UPLOAD_BATCH_SIZE", "2500"))

# Official roster expected 17-column schema (positional)
OFFICIAL_EXPECTED_COLUMNS = [
    "fingerprint_id",
    "id",
    "group",
    "name_kh",
    "name_eng",
    "sex",
    "nationality",
    "dob",
    "age",
    "start_date",
    "resign_date",
    "location",
    "building",
    "extra_building",
    "unit",
    "team",
    "position",
]

# Standardized user column order
STANDARDIZED_USER_COLUMNS = [
    "user_id",
    "user_kh_name",
    "user_eng_name",
    "user_supervisor_id",
    "supervisor_name",
    "role",
    "club",
    "team",
    "unit",
    "status",
]

# Evaluation master columns
EVALUATION_COLUMNS = [
    "employee_user_id",
    "employee_name",
    "employee_club",
    "employee_team",
    "evaluator_user_id",
    "evaluator_name",
    "evaluator_club",
    "evaluator_team",
    "relationship_type",
    "strength",
    "status",
    "year",
]

# Raw 14-column export headers (preserves duplicate 'Club' and 'Team' names)
RAW_EXPORT_COLUMNS = [
    "No",
    "ID",
    "Name ",
    "Position",
    "Unit",
    "Club",
    "Team",
    "ID Supervisor",
    "Supervisor's name ",
    "NO",
    "ID Peer",
    "Name peer (English)",
    "Club",
    "Team",
]

VALID_RELATIONSHIP_TYPES = ("Peer", "Supervisor", "Subordinate")

# Target master worksheet ('list Name 360-Degree', GID 1255188154) exact A:N headers
FINAL_MASTER_EXPORT_COLUMNS = [
    "No",
    "ID",
    "Name",
    "Position",
    "Unit",
    "Club",
    "Team",
    "ID Supervisor",
    "Supervisor's name",
    "No",
    "ID Peer",
    "Name 's Peer",
    "Club\u200b of Peer",
    "Team of Peer",
]

REPORT_WORKSHEET_NAMES = {
    "collection": "Collection_Report",
    "validation": "Validation_Report",
    "reconciliation": "Reconciliation_Report",
    "export": "Export_Report",
    "summary": "Run_Summary",
}

MONITORING_WORKSHEET_NAMES = {
    "project_tracker": "Project_Tracker",
    "member_progress": "Member_Progress",
    "issue_details": "Issue_Details",
    "team_member_sync": "Team_Member_Sync",
    "run_history": "Monitoring_Run_History",
}
