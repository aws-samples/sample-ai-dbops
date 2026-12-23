"""
Policy Engine

LLM 추천과 실행 권한을 분리하는 정책 엔진입니다.
Agent가 추천한 액션이 정책에 부합하는지 검증하고,
자동 실행/승인 필요/차단 여부를 결정합니다.

risk_levels:
  LOW: 읽기 전용 또는 무해한 작업 (EXPLAIN, ANALYZE)
  MEDIUM: 비차단 쓰기 작업 (CREATE INDEX CONCURRENTLY)
  HIGH: 잠재적 서비스 영향 (VACUUM FULL, KILL_SESSION)
  CRITICAL: 데이터 손실 가능 (DROP, TRUNCATE) → 항상 차단
"""

from policy.policy_engine import (
    classify_risk,
    log_decision,
    should_auto_execute,
    validate_recommendation,
)

__all__ = [
    "validate_recommendation",
    "classify_risk",
    "should_auto_execute",
    "log_decision",
]
