"""Action Policy Engine — 액션 실행 가능 여부 판정.

action_policy.yaml 기반으로 액션의 실행 가능 여부를 판정합니다.
엔진 파라미터를 받아 엔진별 정책을 적용합니다.
조건부 정책(업무 시간, 테이블 크기)도 지원합니다.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

import structlog
import yaml
from zoneinfo import ZoneInfo

logger = structlog.get_logger(__name__)

POLICY_FILE = Path(__file__).parent / "action_policy.yaml"

# [FullScan3x B6-H2] 엔진 무관 전역 차단 액션 — 프롬프트가 'NEVER' 로 선언하나 어느 엔진 blocked 목록에도
#   없던 파괴적/구성변경 액션들. evaluate 가 엔진 정책보다 먼저 평가해 정책 공백·엔진 매핑 실수와 무관하게
#   fail-closed 로 차단한다. (모두 정규화된 대문자 기준.)
_GLOBAL_BLOCKED_ACTIONS = frozenset({
    "DELETE", "UPDATE", "INSERT", "MERGE", "UPSERT",
    "DROP_TABLE", "DROP_INDEX", "DROP_DATABASE", "TRUNCATE", "TRUNCATE_TABLE",
    "ALTER_DATABASE", "FLUSH_TABLES_WITH_READ_LOCK", "FLUSHALL", "FLUSHDB", "SHUTDOWN",
    "DBCC_TRACEON", "DBCC_TRACEOFF", "SP_CONFIGURE",
    "DELETETABLE", "DELETEBACKUP", "BATCHWRITEITEM", "PUTITEM", "DELETEITEM", "UPDATEITEM",
})


# ─────────────────────────────────────────────────────────────────────
# Policy Decision
# ─────────────────────────────────────────────────────────────────────


class PolicyDecision(str, Enum):
    """정책 판정 결과."""

    AUTO = "auto"                   # 자동 실행 가능
    APPROVAL_REQUIRED = "approval"  # Human 승인 필요
    BLOCKED = "blocked"             # 실행 불가


# ─────────────────────────────────────────────────────────────────────
# Policy Engine
# ─────────────────────────────────────────────────────────────────────


class PolicyEngine:
    """엔진별 액션 정책 엔진.

    action_policy.yaml을 로드하여 액션의 실행 가능 여부를 판정합니다.

    사용법:
        engine = PolicyEngine()
        decision = engine.evaluate(
            engine="aurora-postgresql",
            action="CREATE_INDEX_CONCURRENTLY",
            target="public.orders",
        )
    """

    def __init__(self, policy_path: Path | None = None):
        """
        Args:
            policy_path: 정책 YAML 파일 경로 (기본: policy/action_policy.yaml).
        """
        self._policy_path = policy_path or POLICY_FILE
        self._policy = self._load_policy()

    def _load_policy(self) -> dict[str, Any]:
        """정책 파일 로드."""
        if not self._policy_path.exists():
            logger.warning("policy_file_not_found", path=str(self._policy_path))
            return {}

        with open(self._policy_path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}

    def reload(self) -> None:
        """정책 파일 재로드 (런타임 변경 반영)."""
        self._policy = self._load_policy()
        logger.info("policy_reloaded", path=str(self._policy_path))

    def evaluate(
        self,
        engine: str,
        action: str,
        target: str = "",
        params: dict[str, Any] | None = None,
        grade: str | None = None,
    ) -> PolicyDecision:
        """액션의 실행 가능 여부를 판정합니다.

        Args:
            engine: DB 엔진 (aurora-postgresql, aurora-mysql, sqlserver, redis).
            action: 액션 이름 (대문자, 예: CREATE_INDEX_CONCURRENTLY).
            target: 대상 객체 (예: "public.orders").
            params: 추가 파라미터 (테이블 크기 등).
            grade: 서버 중요도 등급 (gold/silver/bronze). None이면 grade_policy.default_grade 적용.
                   A4: 등급에 따라 auto→approval 격상(gold) 또는 approval→auto 완화(bronze).

        Returns:
            PolicyDecision (AUTO, APPROVAL_REQUIRED, BLOCKED).
        """
        # [FullScan3x B6-H2] 액션명을 대문자로 정규화한다(과거엔 'drop_table' 소문자가 blocked 비교를 빗나가
        #   approval 로 처리됐다). params_hash 는 이미 action.upper() 로 결속하므로 승인 흐름과도 일관.
        action = (action or "").strip().upper()
        # [FullScan3x B6-H2] 엔진 무관 전역 차단 액션을 '가장 먼저' 평가(프롬프트가 'NEVER' 로 선언하나 어느
        #   엔진 blocked 목록에도 없던 파괴적 액션들). 정책 공백·엔진 매핑 실수와 무관하게 fail-closed.
        if action in _GLOBAL_BLOCKED_ACTIONS:
            logger.info("policy_global_blocked", engine=engine, action=action, target=target)
            return PolicyDecision.BLOCKED
        # 엔진 이름 정규화 (aurora-postgresql → postgresql)
        engine_key = self._normalize_engine(engine)
        engine_policy = self._policy.get(engine_key, {})

        if not engine_policy:
            # [FullScan3x B6-H2] 미등록 엔진은 BLOCKED(fail-closed). 과거 APPROVAL_REQUIRED 는 차단 액션도
            #   승인 1건으로 실행 경로가 열려 위험했다. 엔진 추가 시 정책을 먼저 등록하도록 강제.
            logger.warning("no_policy_for_engine", engine=engine, engine_key=engine_key)
            return PolicyDecision.BLOCKED

        # 참고: 시간대 기반 제한은 아래 _check_conditions()의 conditions.business_hours로 처리함.
        # (이전의 time_restrictions 블록은 action_policy.yaml에 대응 키가 없어 항상 미동작하는
        #  dead code였으므로 제거함 — business_hours와 역할 중복. 기술검토 N-2)

        # 기본 분류 확인
        auto_actions = engine_policy.get("auto", [])
        approval_actions = engine_policy.get("approval", [])
        blocked_actions = engine_policy.get("blocked", [])

        if action in blocked_actions:
            logger.info("policy_blocked", engine=engine, action=action, target=target)
            return PolicyDecision.BLOCKED

        # A4: 서버 등급(grade)에 따른 auto/approval 차등 결정
        gp = self._grade_rule(grade)

        if action in approval_actions:
            # bronze 등급이면 저위험 approval 액션을 auto 로 완화
            if gp and action in gp.get("downgrade_approval_to_auto", []):
                cond = self._check_conditions(action, params)
                if cond:
                    return cond
                logger.info("policy_auto_by_grade", engine=engine, action=action,
                            target=target, grade=gp.get("_name"))
                return PolicyDecision.AUTO
            logger.info("policy_approval", engine=engine, action=action, target=target)
            return PolicyDecision.APPROVAL_REQUIRED

        if action in auto_actions:
            # gold 등급이면 auto 액션도 approval 로 격상 (조회성 예외 제외)
            if gp and gp.get("upgrade_auto_to_approval") \
                    and action not in gp.get("auto_allowed_exceptions", []):
                logger.info("policy_approval_by_grade", engine=engine, action=action,
                            target=target, grade=gp.get("_name"))
                return PolicyDecision.APPROVAL_REQUIRED

            # 조건부 정책 확인 (업무 시간, 대규모 테이블)
            conditional_decision = self._check_conditions(action, params)
            if conditional_decision:
                return conditional_decision

            logger.info("policy_auto", engine=engine, action=action, target=target)
            return PolicyDecision.AUTO

        # [FullScan3x B6-H2] 미등록 액션은 BLOCKED(fail-closed). 단 조회성(GET_*/EXPLAIN/SHOW/DESCRIBE)만
        #   화이트리스트 예외로 APPROVAL_REQUIRED 를 유지한다(읽기 전용이라 승인 흐름 허용이 안전). 과거엔 모든
        #   미등록 액션이 APPROVAL 이라, 정책에 없는 파괴적 액션도 승인 1건으로 실행 경로가 열렸다.
        _readonly_prefix = ("GET_", "EXPLAIN", "SHOW", "DESCRIBE", "LIST_")
        if action.startswith(_readonly_prefix):
            logger.warning("policy_unknown_readonly_action", engine=engine, action=action, target=target)
            return PolicyDecision.APPROVAL_REQUIRED
        logger.warning("policy_unknown_action_blocked", engine=engine, action=action, target=target)
        return PolicyDecision.BLOCKED

    def _normalize_engine(self, engine: str) -> str:
        """엔진 이름을 정책 키로 변환."""
        # [FullScan3x B6-H2] 입력을 소문자로 정규화하고 elasticache 계열·dynamodb 를 매핑한다.
        #   (과거엔 valkey→redis 만 보정해 elasticache/elasticache-valkey/dynamodb 는 no_policy_for_engine →
        #    전 액션 APPROVAL_REQUIRED 로 FLUSHALL/SHUTDOWN 등 차단이 조용히 사라졌다. 도구/엔진 추가 시 위험.)
        engine = (engine or "").strip().lower()
        mapping = {
            "aurora-postgresql": "postgresql",
            "aurora-mysql": "mysql",
            "sqlserver": "sqlserver",
            "redis": "redis",
            "valkey": "redis",   # MINOR-3: Valkey는 redis 정책 재사용
            "elasticache": "redis",
            "elasticache-redis": "redis",
            "elasticache-valkey": "redis",
            # Oracle: harness에 oracle_system_prompt.md와 진단 tool이 있으므로
            # Policy Engine도 oracle 정책을 평가해야 함 (없으면 항상 APPROVAL_REQUIRED)
            "oracle": "oracle",
            "rds-oracle": "oracle",
            "oracle-se2": "oracle",
            "oracle-ee": "oracle",
            "dynamodb": "dynamodb",
        }
        return mapping.get(engine, engine)

    def _grade_rule(self, grade: str | None) -> dict[str, Any] | None:
        """A4: grade_policy에서 해당 등급 규칙을 반환. 비활성/미정의면 None."""
        gp = self._policy.get("grade_policy", {})
        if not gp or not gp.get("enabled", False):
            return None
        name = grade or gp.get("default_grade", "silver")
        grades = gp.get("grades", {}) or {}
        # [AI-05] grade=none(명시) 또는 grades 에 미정의된 등급은 "등급 미지정"이며,
        #   가장 보수적인 등급으로 fail-closed 한다. default_grade(silver)로 떨어지면
        #   upgrade_auto_to_approval=false 라 auto 격상 보호를 받지 못해, gold 에서 승인인
        #   조치가 none 에서 auto 로 실행될 수 있다. 따라서 가장 보수적인(auto→approval 격상이
        #   켜진) 등급을 골라 적용한다. 없으면 None(격상 없음)이 아니라 보수 등급을 유지.
        if name == "none" or name not in grades:
            conservative = next((g for g in ("gold", "silver", "bronze")
                                 if isinstance(grades.get(g), dict)
                                 and grades[g].get("upgrade_auto_to_approval")), None)
            name = conservative or name
        rule = grades.get(name)
        if rule is None:
            return None
        # 등급 이름을 로그용으로 첨부
        rule = dict(rule)
        rule["_name"] = name
        return rule

    def _check_conditions(
        self, action: str, params: dict[str, Any] | None = None
    ) -> PolicyDecision | None:
        """조건부 정책 확인.

        Returns:
            None이면 조건 미해당 (기본 분류 유지).
            PolicyDecision이면 조건에 의해 분류 변경.
        """
        conditions = self._policy.get("conditions", {})

        # 업무 시간 조건
        biz_hours = conditions.get("business_hours", {})
        if biz_hours and action in biz_hours.get("upgrade_to_approval", []):
            tz = ZoneInfo(biz_hours.get("timezone", "Asia/Seoul"))
            now = datetime.now(tz)
            start_h = biz_hours.get("start_hour", 9)
            end_h = biz_hours.get("end_hour", 18)

            if start_h <= now.hour < end_h and now.weekday() < 5:
                logger.info(
                    "policy_conditional_upgrade",
                    action=action,
                    reason="business_hours",
                    current_hour=now.hour,
                )
                return PolicyDecision.APPROVAL_REQUIRED

        # 대규모 테이블 조건
        large_table = conditions.get("large_table", {})
        if large_table and action in large_table.get("upgrade_to_approval", []):
            # R3: 크기 값이 없으면 0 으로 간주해 통과시키지 않고 승인으로 격상
            table_size_gb = (params or {}).get("table_size_gb")
            if table_size_gb is None:
                logger.info("policy_conditional_upgrade", action=action, reason="table_size_unknown")
                return PolicyDecision.APPROVAL_REQUIRED
            threshold = large_table.get("threshold_gb", 50)

            if table_size_gb > threshold:
                logger.info(
                    "policy_conditional_upgrade",
                    action=action,
                    reason="large_table",
                    table_size_gb=table_size_gb,
                    threshold_gb=threshold,
                )
                return PolicyDecision.APPROVAL_REQUIRED

        return None

    def get_allowed_actions(self, engine: str) -> dict[str, list[str]]:
        """엔진별 허용된 액션 목록 반환.

        Args:
            engine: DB 엔진.

        Returns:
            {"auto": [...], "approval": [...], "blocked": [...]}.
        """
        engine_key = self._normalize_engine(engine)
        engine_policy = self._policy.get(engine_key, {})

        return {
            "auto": engine_policy.get("auto", []),
            "approval": engine_policy.get("approval", []),
            "blocked": engine_policy.get("blocked", []),
        }
