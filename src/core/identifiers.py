"""Zero-I/O employee ID, employment status, relationship, and template-row primitives."""

from dataclasses import dataclass
import math
import re
from typing import Any

_VALID_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_EXCEL_ERROR_TOKENS = {
    "#N/A",
    "#VALUE!",
    "#REF!",
    "#DIV/0!",
    "#NAME?",
    "#NUM!",
    "#NULL!",
    "#GETTING_DATA",
}

_CANONICAL_REL_TYPES = {"Peer", "Supervisor", "Subordinate"}
_REL_NORMALIZATION_MAP = {
    "peer": "Peer",
    "Peer": "Peer",
    "supervisor": "Supervisor",
    "Supervisor": "Supervisor",
    "Suppervisor": "Supervisor",
    "suppervisor": "Supervisor",
    "subordinate": "Subordinate",
    "Subordinate": "Subordinate",
    "Sabodinate": "Subordinate",
    "sabodinate": "Subordinate",
}

_TEMPLATE_PLACEHOLDER_MARKERS = {"example", "sample", "template"}

NON_WORKING_STATUS_VALUES: set[str] = {
    "resigned",
    "not working",
    "not_working",
    "not-working",
    "inactive",
    "terminated",
    "left",
}


@dataclass(frozen=True)
class _ParsedCell:
    value: str
    is_formula_no_cache: bool = False
    is_ambiguous_numeric: bool = False
    is_error_cell: bool = False


def validate_employee_id(
    raw_value: str | _ParsedCell | None,
) -> tuple[str | None, str | None]:
    """Validate and normalize an employee ID without guessing malformed/ambiguous values."""
    if isinstance(raw_value, _ParsedCell):
        if raw_value.is_formula_no_cache:
            return None, "FORMULA_NO_CACHE"
        if raw_value.is_error_cell:
            return None, "MALFORMED_EMPLOYEE_ID"
        if raw_value.is_ambiguous_numeric:
            return None, "AMBIGUOUS_NUMERIC_ID"
        text = raw_value.value
    else:
        text = "" if raw_value is None else str(raw_value)

    cleaned = text.strip()
    if not cleaned:
        return None, "BLANK"

    upper = cleaned.upper()
    if upper in _EXCEL_ERROR_TOKENS or upper in {"NAN", "NONE", "NULL", "INVALID ID"}:
        return None, "MALFORMED_EMPLOYEE_ID"

    if "e" in cleaned.lower() and re.fullmatch(r"[+-]?\d+(?:\.\d+)?[eE][+-]?\d+", cleaned):
        return None, "AMBIGUOUS_NUMERIC_ID"

    if "." in cleaned:
        return None, "AMBIGUOUS_NUMERIC_ID"

    if not _VALID_ID_PATTERN.fullmatch(upper):
        return None, "MALFORMED_EMPLOYEE_ID"

    return upper, None


def classify_employment_status(
    employee_id: str | _ParsedCell | None,
    working_ids: set[str],
) -> str:
    """Classify an employee ID as WORKING, NOT_WORKING, or UNKNOWN."""
    normalized_id, issue_code = validate_employee_id(employee_id)
    if issue_code is not None or normalized_id is None:
        return "UNKNOWN"
    return "WORKING" if normalized_id in working_ids else "NOT_WORKING"


def normalize_relationship_type(raw_value: object) -> tuple[str | None, bool, str]:
    """Normalize known relationship_type spelling variants while preserving original text."""
    is_nan = isinstance(raw_value, float) and math.isnan(raw_value)
    original = "" if raw_value is None or is_nan else str(raw_value).strip()
    if not original:
        return None, False, ""
    if original in _CANONICAL_REL_TYPES:
        return original, False, original
    if original in _REL_NORMALIZATION_MAP:
        return _REL_NORMALIZATION_MAP[original], True, original
    return None, False, original


def is_template_or_empty_evaluation_row(row: Any) -> bool:
    """Return True if a row is blank padding, a repeated header, or a placeholder."""
    emp_id = str(row.get("employee_user_id", "")).strip()
    eval_id = str(row.get("evaluator_user_id", "")).strip()

    if not emp_id and not eval_id:
        return True
    if emp_id.lower() == "employee_user_id" or eval_id.lower() == "evaluator_user_id":
        return True
    if (
        emp_id.lower() in _TEMPLATE_PLACEHOLDER_MARKERS
        or eval_id.lower() in _TEMPLATE_PLACEHOLDER_MARKERS
    ):
        return True
    return False
