"""
Security Module

SQL 안전성 검증, Action 분류, 승인 관리를 담당합니다.

- sql_validator: SQL Identifier 검증 및 Injection 방지
- allowed_actions.yaml: Action 분류 (자동/승인/차단)
"""

from security.sql_validator import (
    validate_single_read_query,
    build_safe_sql,
    check_injection_patterns,
    check_sql_injection,
    validate_identifier,
    validate_select_only,
)

__all__ = [
    "validate_single_read_query",
    "validate_identifier",
    "build_safe_sql",
    "check_sql_injection",
    "check_injection_patterns",
    "validate_select_only",
]
