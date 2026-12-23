"""
Policy Engine 구현

LLM이 추천한 액션을 정책에 기반하여 검증합니다.
정책 파일(action_policy.yaml)을 참조하여 자동 실행, 승인 필요, 차단을 결정합니다.

핵심 원칙:
- LLM은 "추천"만 하고, Policy Engine이 "허가"를 결정
- 모든 결정은 감사 로그에 기록
- CRITICAL 액션은 절대 자동 실행하지 않음
"""

import json
import logging
import os
import boto3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import yaml

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# 정책 로드
# ─────────────────────────────────────────────────────────────────────────────

_POLICY_PATH = Path(__file__).parent / "action_policy.yaml"
_policy_cache: Optional[dict] = None


def _load_policy() -> dict:
    """정책 파일을 로드합니다 (캐싱)."""
    global _policy_cache
    if _policy_cache is None:
        with open(_POLICY_PATH, "r", encoding="utf-8") as f:
            _policy_cache = yaml.safe_load(f)
    return _policy_cache


def _get_risk_level_map() -> dict[str, str]:
    """액션 → risk_level 매핑을 생성합니다."""
    policy = _load_policy()
    mapping = {}
    for level, actions in policy.get("risk_levels", {}).items():
        for action in actions:
            mapping[action] = level
    return mapping


# ─────────────────────────────────────────────────────────────────────────────
# 공개 함수
# ─────────────────────────────────────────────────────────────────────────────


def classify_risk(action_type: str) -> str:
    """
    액션의 위험 수준을 판정합니다.

    Args:
        action_type: 액션 유형 (예: "CREATE_INDEX_CONCURRENTLY", "VACUUM_FULL")

    Returns:
        위험 수준: "LOW" | "MEDIUM" | "HIGH" | "CRITICAL" | "UNKNOWN"
    """
    risk_map = _get_risk_level_map()
    return risk_map.get(action_type.upper(), "UNKNOWN")


def _grade_rule(policy: dict, grade: Optional[str]) -> Optional[dict]:
    """A4: grade_policy에서 등급 규칙 반환. 비활성/미정의면 None."""
    gp = policy.get("grade_policy", {})
    if not gp or not gp.get("enabled", False):
        return None
    name = grade or gp.get("default_grade", "silver")
    grades = gp.get("grades", {}) or {}
    # [AI-05] grade=none(명시) 또는 미정의 등급은 "등급 미지정"이며 가장 보수적 등급으로
    #   fail-closed 한다. default_grade(silver)는 upgrade_auto_to_approval=false 라 auto 격상
    #   보호를 못 받아, gold 에서 승인인 조치가 none 에서 auto 로 실행될 수 있다. 따라서
    #   auto→approval 격상이 켜진 가장 보수적 등급을 골라 적용한다.
    if name == "none" or name not in grades:
        conservative = next((g for g in ("gold", "silver", "bronze")
                             if isinstance(grades.get(g), dict)
                             and grades[g].get("upgrade_auto_to_approval")), None)
        name = conservative or name
    rule = grades.get(name)
    if rule is None:
        return None
    rule = dict(rule)
    rule["_name"] = name
    return rule


def should_auto_execute(action: str, context: Optional[dict] = None) -> dict:
    """
    액션의 자동 실행 여부를 결정합니다.

    정책 파일의 execution_policy와 conditional_auto_execute를 참조하여
    자동 실행, 승인 필요, 차단 중 하나를 결정합니다.

    Args:
        action: 액션 유형 (예: "CREATE_INDEX_CONCURRENTLY")
        context: 액션 실행 컨텍스트 (선택)
            {
                "table_size_gb": 50,
                "index_size_gb": 10,
                "dead_tuple_ratio": 0.3
            }

    Returns:
        결정 결과:
        {
            "decision": "AUTO" | "APPROVAL_REQUIRED" | "BLOCKED",
            "risk_level": "MEDIUM",
            "reason": "...",
            "conditions_met": [...],
            "conditions_failed": [...]
        }
    """
    policy = _load_policy()
    context = context or {}

    action_upper = action.upper()
    risk_level = classify_risk(action_upper)

    # UNKNOWN 액션은 차단
    if risk_level == "UNKNOWN":
        return {
            "decision": "BLOCKED",
            "risk_level": "UNKNOWN",
            "reason": f"Action '{action}' is not defined in policy. Blocked by default.",
            "conditions_met": [],
            "conditions_failed": ["action_not_in_policy"],
        }

    # time_restrictions 확인 (시간대 기반 제한)
    time_restrictions = policy.get("time_restrictions", {})
    if risk_level in time_restrictions:
        # [AGT-045] never_auto: true 면 시간대와 무관하게 자동실행을 금지한다(항상 승인 필요).
        #   이전에는 action_policy.yaml 의 never_auto 를 엔진이 전혀 읽지 않아, CRITICAL 을
        #   수동으로 유지한다는 설정이 실제로는 무력했다.
        if time_restrictions[risk_level].get("never_auto", False):
            return {
                "decision": "APPROVAL_REQUIRED",
                "risk_level": risk_level,
                "reason": f"never_auto: {risk_level} actions must never auto-execute",
                "action_type": action_upper,
                "db_identifier": context.get("db_identifier", ""),
                "conditions_met": [],
                "conditions_failed": ["never_auto"],
            }
        allowed_hours = time_restrictions[risk_level].get("allowed_hours", [])
        current_hour = datetime.now(timezone.utc).hour
        if allowed_hours and current_hour not in allowed_hours:
            return {
                "decision": "APPROVAL_REQUIRED",
                "risk_level": risk_level,
                "reason": f"Time restriction: {risk_level} actions only allowed during UTC hours {allowed_hours}. Current UTC hour: {current_hour}",
                "action_type": action_upper,
                "db_identifier": context.get("db_identifier", ""),
                "conditions_met": [],
                "conditions_failed": ["time_restriction"],
            }

    # execution_policy 확인
    exec_policy = policy.get("execution_policy", {})
    auto_levels = exec_policy.get("auto_execute", [])
    approval_levels = exec_policy.get("requires_approval", [])
    blocked_levels = exec_policy.get("blocked", [])

    # A4: 서버 등급(grade)별 차등 규칙 로드
    grade_rule = _grade_rule(policy, context.get("grade"))

    if risk_level in blocked_levels:
        return {
            "decision": "BLOCKED",
            "risk_level": risk_level,
            "reason": f"Action '{action}' (risk={risk_level}) is permanently blocked by policy.",
            "conditions_met": [],
            "conditions_failed": ["risk_level_blocked"],
        }

    if risk_level in approval_levels:
        # A4: bronze 등급이면 저위험 유지보수 액션을 auto 로 완화
        if grade_rule and action_upper in grade_rule.get("downgrade_to_auto", []):
            # [FullScan3x B6-H5] 완화 분기도 조건부 검증(_check_conditional_rules)을 반드시 통과해야 AUTO.
            #   이전에는 완화 대상이면 즉시 AUTO 를 반환해 업무시간·대상크기 등 조건 검증을 건너뛰었다(PROD 는 완화 경로에서도 조건 검증).
            conditions_result = _check_conditional_rules(action_upper, context, policy)
            if conditions_result["all_passed"]:
                return {
                    "decision": "AUTO",
                    "risk_level": risk_level,
                    "reason": f"Action '{action}' (risk={risk_level}) auto-approved by grade policy (grade={grade_rule.get('_name')}).",
                    "conditions_met": ["grade_downgrade"] + conditions_result["passed"],
                    "conditions_failed": [],
                }
            return {
                "decision": "APPROVAL_REQUIRED",
                "risk_level": risk_level,
                "reason": (f"Action '{action}' (risk={risk_level}) would be grade-downgraded to auto "
                           f"(grade={grade_rule.get('_name')}), but failed conditional checks: {conditions_result['failed']}"),
                "conditions_met": conditions_result["passed"],
                "conditions_failed": conditions_result["failed"],
            }
        return {
            "decision": "APPROVAL_REQUIRED",
            "risk_level": risk_level,
            "reason": f"Action '{action}' (risk={risk_level}) requires human approval.",
            "conditions_met": [],
            "conditions_failed": ["risk_level_requires_approval"],
        }

    # AUTO 수준이라도 조건부 검증 수행
    if risk_level in auto_levels:
        # A4: gold 등급이면 auto 액션도 approval 로 격상 (조회성 접두사는 예외)
        if grade_rule and grade_rule.get("upgrade_auto_to_approval"):
            keep = tuple(grade_rule.get("auto_keep_prefixes", []))
            if not (keep and action_upper.startswith(keep)):
                return {
                    "decision": "APPROVAL_REQUIRED",
                    "risk_level": risk_level,
                    "reason": f"Action '{action}' (risk={risk_level}) upgraded to approval by grade policy (grade={grade_rule.get('_name')}).",
                    "conditions_met": [],
                    "conditions_failed": ["grade_upgrade"],
                }
        conditions_result = _check_conditional_rules(action_upper, context, policy)
        if conditions_result["all_passed"]:
            return {
                "decision": "AUTO",
                "risk_level": risk_level,
                "reason": f"Action '{action}' (risk={risk_level}) auto-approved by policy.",
                "conditions_met": conditions_result["passed"],
                "conditions_failed": [],
            }
        else:
            return {
                "decision": "APPROVAL_REQUIRED",
                "risk_level": risk_level,
                "reason": (
                    f"Action '{action}' (risk={risk_level}) would be auto-approved, "
                    f"but failed conditional checks: {conditions_result['failed']}"
                ),
                "conditions_met": conditions_result["passed"],
                "conditions_failed": conditions_result["failed"],
            }

    # Fallback: 승인 필요
    return {
        "decision": "APPROVAL_REQUIRED",
        "risk_level": risk_level,
        "reason": f"Action '{action}' (risk={risk_level}) - no explicit auto-execute rule found.",
        "conditions_met": [],
        "conditions_failed": ["no_matching_policy"],
    }


def validate_recommendation(llm_recommendation: dict) -> dict:
    """
    LLM 추천을 정책에 따라 검증합니다.

    Agent가 추천한 액션을 정책 엔진에 통과시켜
    실제 실행 가능 여부를 확인합니다.

    Args:
        llm_recommendation: LLM이 추천한 액션
            {
                "action": "CREATE_INDEX_CONCURRENTLY",
                "target": "public.orders",
                "params": {"columns": ["customer_id"], "index_name": "idx_orders_cust"},
                "reason": "Full table scan detected on orders table"
            }

    Returns:
        검증 결과:
        {
            "original_recommendation": {...},
            "policy_decision": "AUTO" | "APPROVAL_REQUIRED" | "BLOCKED",
            "risk_level": "MEDIUM",
            "reason": "...",
            "proceed": true | false,
            "next_step": "execute" | "request_approval" | "suggest_alternative"
        }
    """
    action = llm_recommendation.get("action", "UNKNOWN")
    context = llm_recommendation.get("context", {})

    # 정책 검증
    decision = should_auto_execute(action, context)

    proceed = decision["decision"] == "AUTO"

    # 다음 단계 결정
    if decision["decision"] == "AUTO":
        next_step = "execute"
    elif decision["decision"] == "APPROVAL_REQUIRED":
        next_step = "request_approval"
    else:
        next_step = "suggest_alternative"

    result = {
        "original_recommendation": llm_recommendation,
        "policy_decision": decision["decision"],
        "risk_level": decision["risk_level"],
        "reason": decision["reason"],
        "proceed": proceed,
        "next_step": next_step,
    }

    # 감사 로그 기록
    log_decision(
        action=action,
        decision=decision["decision"],
        reason=decision["reason"],
    )

    return result


def log_decision(action: str, decision: str, reason: str) -> None:
    """
    정책 결정을 감사 로그에 기록합니다.

    Args:
        action: 액션 유형
        decision: 결정 ("AUTO", "APPROVAL_REQUIRED", "BLOCKED")
        reason: 결정 사유
    """
    log_entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "decision": decision,
        "reason": reason,
        "risk_level": classify_risk(action),
    }

    # CloudWatch Logs에 기록 (실행 환경에서)
    try:
        logs_client = boto3.client("logs", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))
        log_group = "/aiops/policy-decisions"

        # 스트림이 없으면 생성
        stream_name = datetime.now(timezone.utc).strftime("%Y/%m/%d")
        try:
            logs_client.create_log_stream(
                logGroupName=log_group,
                logStreamName=stream_name,
            )
        except logs_client.exceptions.ResourceAlreadyExistsException:
            pass

        logs_client.put_log_events(
            logGroupName=log_group,
            logStreamName=stream_name,
            logEvents=[
                {
                    "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
                    "message": json.dumps(log_entry, ensure_ascii=False),
                }
            ],
        )
    except Exception as e:
        # 로깅 실패는 무시 (Agent 동작에 영향 없음)
        logger.warning(f"Failed to log policy decision: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# 내부 함수
# ─────────────────────────────────────────────────────────────────────────────


def _check_conditional_rules(
    action: str, context: dict, policy: dict
) -> dict:
    """조건부 자동 실행 규칙을 검증합니다."""
    conditional_rules = policy.get("conditional_auto_execute", {})
    rules = conditional_rules.get(action)

    # 규칙이 없으면 무조건 통과
    if not rules:
        return {"all_passed": True, "passed": ["no_conditions"], "failed": []}

    passed = []
    failed = []

    # 테이블 크기 제한
    if "max_table_size_gb" in rules:
        table_size = context.get("table_size_gb")   # R3: 누락값을 0 으로 통과시키지 않음
        if table_size is not None and table_size <= rules["max_table_size_gb"]:
            passed.append(f"table_size({table_size}GB) <= {rules['max_table_size_gb']}GB")
        else:
            failed.append(f"table_size({table_size}GB) > {rules['max_table_size_gb']}GB")

    # 인덱스 크기 제한
    if "max_index_size_gb" in rules:
        index_size = context.get("index_size_gb")
        if index_size is not None and index_size <= rules["max_index_size_gb"]:
            passed.append(f"index_size({index_size}GB) <= {rules['max_index_size_gb']}GB")
        else:
            failed.append(f"index_size({index_size}GB) > {rules['max_index_size_gb']}GB")

    # Dead tuple ratio 제한
    if "max_dead_tuple_ratio" in rules:
        ratio = context.get("dead_tuple_ratio", 0)
        if ratio <= rules["max_dead_tuple_ratio"]:
            passed.append(f"dead_tuple_ratio({ratio}) <= {rules['max_dead_tuple_ratio']}")
        else:
            failed.append(f"dead_tuple_ratio({ratio}) > {rules['max_dead_tuple_ratio']}")

    # 필수 검증 통과 여부
    # [AGT-012] 검증 정보가 없으면 통과시키지 않고 fail-closed 한다.
    #   (이전에는 "deferred to tool"로 통과 처리했으나, 그 verifier 가 실제로는 없어
    #    조건부 자동실행이 미검증 상태로 허용됐다. context 에 {check}_verified=True 가
    #    명시적으로 있을 때만 통과로 인정한다.)
    required_checks = rules.get("required_checks", [])
    for check in required_checks:
        if context.get(f"{check}_verified", False):
            passed.append(check)
        else:
            failed.append(f"{check} (unverified — context '{check}_verified' 없음)")

    return {
        "all_passed": len(failed) == 0,
        "passed": passed,
        "failed": failed,
    }
