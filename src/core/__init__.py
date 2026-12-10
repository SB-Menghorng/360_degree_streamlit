"""Zero-I/O shared domain, authorization, and utility primitives for KFP 360-degree."""

from src.core.auth import assert_admin_role
from src.core.identifiers import (
    NON_WORKING_STATUS_VALUES,
    classify_employment_status,
    is_broken_formula_text,
    is_template_or_empty_evaluation_row,
    normalize_person_name,
    normalize_relationship_type,
    validate_employee_id,
    validate_name_against_roster,
)
from src.core.sheets_utils import (
    assert_not_protected_system_spreadsheet,
    col_index_to_letter,
    safe_non_overwriting_path,
)

__all__ = [
    "NON_WORKING_STATUS_VALUES",
    "assert_admin_role",
    "assert_not_protected_system_spreadsheet",
    "classify_employment_status",
    "col_index_to_letter",
    "is_broken_formula_text",
    "is_template_or_empty_evaluation_row",
    "normalize_person_name",
    "normalize_relationship_type",
    "safe_non_overwriting_path",
    "validate_employee_id",
    "validate_name_against_roster",
]
