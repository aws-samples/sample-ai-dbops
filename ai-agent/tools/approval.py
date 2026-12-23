"""
Human-in-the-Loop (HITL) 승인 도구

위험한 작업에 대해 인간 승인을 요청하고 상태를 확인합니다.
SNS를 통해 알림을 보내고, DynamoDB에서 승인 상태를 폴링합니다.

액션 분류:
- AUTO_ALLOWED: 자동 실행 가능 (EXPLAIN, ANALYZE, VACUUM ANALYZE 등)
- REQUIRES_APPROVAL: 승인 필요 (VACUUM FULL, KILL_SESSION, EXPLAIN ANALYZE 등)
"""

import json
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

import boto3
import yaml
from strands import tool

from security.action_guard import current_target, params_hash

# ─────────────────────────────────────────────────────────────────────────────
# AWS 계정/리전 동적 조회 (모듈 로드 시 1회)
# ─────────────────────────────────────────────────────────────────────────────

_account_id: str = ""

def _get_account_id() -> str:
    """Lazy-load AWS account ID (avoids cold start failure if STS unavailable at import time)."""
    global _account_id
    if not _account_id:
        _account_id = boto3.client("sts").get_caller_identity()["Account"]
    return _account_id
_region = os.getenv("AWS_REGION", "ap-northeast-2")


def _table_name() -> str:
    """[FullScan3x B5-05] 승인 테이블명 단일 소스. action_guard 의 승인 소비·조치 잠금과 동일하게
    AIOPS_APPROVAL_TABLE 환경변수를 읽는다(과거엔 리터럴 'aiops-approval-requests' 하드코딩이라
    PROJECT_NAME/스테이지 접두사가 바뀌면 기록 테이블과 검증 테이블이 갈려 승인이 영구 NOT_FOUND)."""
    return os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approval-requests")
# ─────────────────────────────────────────────────────────────────────────────
# 액션 분류 정의
# ─────────────────────────────────────────────────────────────────────────────

AUTO_ALLOWED = [
    "EXPLAIN",
    "ANALYZE",
    "VACUUM_ANALYZE",
    "CREATE_INDEX_CONCURRENTLY",
    "REINDEX_CONCURRENTLY",
    "GET_PG_STAT_STATEMENTS",
    "GET_PG_STAT_ACTIVITY",
    "GET_LOCKS",
    "GET_TABLE_BLOAT",
    "GET_INDEX_BLOAT",
    "GET_UNUSED_INDEXES",
    "GET_RELATION_STATISTICS",
    "GET_AUTOVACUUM_STATUS",
    "GET_REPLICATION_STATUS",
    "GET_TRANSACTION_ID_AGE",
    "GET_WAL_STATUS",
]

REQUIRES_APPROVAL = [
    "VACUUM_FULL",
    "KILL_SESSION",
    "EXPLAIN_ANALYZE",
    "REINDEX",  # non-concurrent
    "DROP_INDEX",
    "ALTER_TABLE",
]


def _load_config() -> dict:
    """설정 파일을 로드합니다."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "db_config.yaml"), "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


@tool
def request_approval(
    action: str,
    target: str,
    reason: str,
    context: Optional[dict] = None,
    db_identifier: str = "",
    params: Optional[dict] = None,
) -> dict:
    """
    위험한 작업에 대해 인간 승인을 요청합니다.

    SNS 토픽으로 승인 요청을 발행하고, DynamoDB에 요청을 기록합니다.
    운영자가 승인/거부할 때까지 대기합니다.

    Args:
        action: 수행할 액션 (예: "KILL_SESSION", "VACUUM_FULL")
        target: 대상 (예: "pid=12345", "public.orders")
        reason: 승인 요청 사유
            (예: "Session blocking 15 other queries for 300+ seconds")
        context: 추가 컨텍스트 정보 (선택)
            {
                "blocking_pid": 12345,
                "blocked_count": 15,
                "duration_seconds": 300,
                "evidence_chain_id": "ec-20250115103000"
            }

    Returns:
        승인 요청 결과:
        {
            "request_id": "apr-xxxxxxxx",
            "status": "PENDING",
            "action": "KILL_SESSION",
            "target": "pid=12345",
            "sns_message_id": "...",
            "instructions": "Call check_approval_status(request_id) to poll for approval."
        }
    """
    request_id = f"apr-{uuid.uuid4().hex[:8]}"
    timestamp = datetime.now(timezone.utc).isoformat()
    # AUDIT S02: 승인은 대상 DB·액션·실행 파라미터(SQL)에 결속된다 (action_guard 가 실행 직전 검증·1회 소비)
    _tgt = db_identifier or (current_target() or {}).get("db_identifier", "")
    # [FullScan3x B5-25] 대상이 비면(빈 식별자) params_hash 가 실제 실행 대상과 달라져 승인을 받아도
    #   APPROVAL_PARAMS_MISMATCH 로 영구 사용 불가. 즉시 ERROR 로 반환해 bind_investigation_target 선행을 요구.
    if not _tgt or not str(_tgt).strip():
        return {
            "request_id": request_id, "status": "ERROR", "error": "NO_TARGET",
            "action": action, "target": target,
            "instructions": ("조사 대상(db_identifier)이 바인딩되지 않았습니다. bind_investigation_target 으로 "
                             "대상을 먼저 결속한 뒤 승인을 요청하세요. (빈 식별자로는 승인이 실행 시점과 불일치해 영구 차단됩니다.)"),
        }
    _phash = params_hash(action, _tgt, params or {})

    # DynamoDB에 요청 기록
    try:
        dynamodb = boto3.resource("dynamodb", region_name=_region)
        table = dynamodb.Table(_table_name())  # [FullScan3x B5-05] env 단일 소스

        item = {
            "request_id": request_id,
            "action": action,
            "target": target,
            "reason": reason,
            "context": json.dumps(context or {}),
            "status": "PENDING",
            "requested_at": timestamp,
            "instance": _tgt,
            "action_name": action.upper(),
            "action_params": json.dumps(params or {}, ensure_ascii=False, default=str),
            "params_hash": _phash,
            "ttl_seconds": 600,
            "ttl_expire": int(datetime.now(timezone.utc).timestamp()) + 600,
        }
        table.put_item(Item=item)
    except Exception as e:
        # [ACT-02] 승인 레코드 저장이 실패하면 승인/거부를 기록·조회할 수 없다(check_approval_status 는
        #   DynamoDB 를 읽는다). 그런데 SNS 를 보내고 PENDING 을 반환하면 '정상 접수'로 오인된다.
        #   저장 실패는 ERROR 로 즉시 반환하고 SNS 발행·PENDING 반환을 하지 않는다(승인 기능이 실제로
        #   동작할 수 없는 요청을 접수처럼 보이지 않게). 조치는 승인 미획득으로 차단된다.
        return {
            "request_id": request_id,
            "status": "ERROR",
            "error": f"approval record store failed: {type(e).__name__}: {e}",
            "action": action, "target": target, "db_identifier": _tgt, "params_hash": _phash,
            "instructions": "승인 레코드 저장 실패 — 승인 요청이 접수되지 않았습니다. DynamoDB 테이블/권한 확인 후 재시도하세요. 조치는 승인 없이는 실행되지 않습니다.",
        }

    # SNS로 승인 요청 알림 발행
    sns_message_id = None
    # [FullScan3x B5-03] 발송 성공 여부를 추적한다. 과거엔 publish 실패를 sns_message_id="ERROR:..." 문자열로만
    #   담고 status="PENDING"(정상 접수)로 반환 → 운영자 미수신인데 조치가 영구 대기했다.
    _notified = False
    _notify_error = None
    # 토픽 ARN 은 env(AIOPS_APPROVAL_SNS_TOPIC_ARN / ALERT_SNS_TOPIC_ARN) 우선, 없으면 관례적 이름으로 폴백.
    _topic_arn = (os.environ.get("AIOPS_APPROVAL_SNS_TOPIC_ARN")
                  or os.environ.get("ALERT_SNS_TOPIC_ARN")
                  or f"arn:aws:sns:{_region}:{_get_account_id()}:aiops-approval-requests")
    try:
        sns_client = boto3.client("sns", region_name=_region)

        message = {
            "request_id": request_id,
            "action": action,
            "target": target,
            "reason": reason,
            "context": context or {},
            "timestamp": timestamp,
            "instructions": (
                f"Approve or deny this action.\n"
                f"Action: {action}\n"
                f"Target: {target}\n"
                f"Reason: {reason}\n"
                f"DB: {_tgt} | params_hash: {_phash} (이 대상·액션·파라미터에만 1회 유효, 10분)\n\n"
                f"To approve: Update DynamoDB item request_id={request_id} status=APPROVED\n"
                f"To deny: Update DynamoDB item request_id={request_id} status=DENIED"
            ),
        }

        response = sns_client.publish(
            TopicArn=_topic_arn,
            Subject=f"[APPROVAL REQUIRED] {action} on {target}",
            Message=json.dumps(message, indent=2, default=str),
        )
        sns_message_id = response.get("MessageId")
        _notified = True
    except Exception as e:
        sns_message_id = f"ERROR: {str(e)}"
        _notify_error = f"{type(e).__name__}: {e}"

    # [FullScan3x B5-03] 발송 실패 시 PENDING 이 아니라 NOTIFY_FAILED 로 반환하고 저장 레코드도 갱신한다
    #   (check_approval_status 는 DynamoDB 를 읽고, action_guard 는 status != APPROVED 를 차단한다).
    if not _notified:
        try:
            table.update_item(
                Key={"request_id": request_id},
                UpdateExpression="SET #s = :s",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":s": "NOTIFY_FAILED"},
            )
        except Exception as _ue:
            sns_message_id = f"{sns_message_id} | status_update_error: {type(_ue).__name__}"
        return {
            "request_id": request_id,
            "status": "NOTIFY_FAILED",
            "action": action, "target": target, "reason": reason,
            "sns_message_id": sns_message_id, "notify_error": _notify_error,
            "timestamp": timestamp, "db_identifier": _tgt, "params_hash": _phash,
            "instructions": ("승인 알림(SNS) 발송 실패 — 운영자가 요청을 받지 못했습니다. 수동 통보가 필요하며, "
                             "조치는 승인 없이는 실행되지 않습니다. SNS 토픽/권한(또는 AIOPS_APPROVAL_SNS_TOPIC_ARN) 확인 후 재시도하세요."),
        }

    return {
        "request_id": request_id,
        "status": "PENDING",
        "action": action,
        "target": target,
        "reason": reason,
        "sns_message_id": sns_message_id,
        "timestamp": timestamp,
        "db_identifier": _tgt,
        "params_hash": _phash,
        "instructions": (
            f"Approval request sent. "
            f"Call check_approval_status(request_id='{request_id}') to poll for approval."
        ),
    }


@tool
def check_approval_status(request_id: str) -> dict:
    """
    승인 요청의 현재 상태를 확인합니다.

    DynamoDB에서 승인/거부 상태를 폴링합니다.
    운영자가 승인하면 Agent가 해당 작업을 수행합니다.

    Args:
        request_id: request_approval()에서 반환된 요청 ID
            (예: "apr-a1b2c3d4")

    Returns:
        승인 상태:
        {
            "request_id": "apr-a1b2c3d4",
            "status": "PENDING" | "APPROVED" | "DENIED" | "EXPIRED",
            "action": "KILL_SESSION",
            "approved_by": "admin@example.com",  # APPROVED인 경우
            "approved_at": "2025-01-15T10:35:00Z"
        }
    """
    try:
        dynamodb = boto3.resource("dynamodb", region_name=_region)
        table = dynamodb.Table(_table_name())  # [FullScan3x B5-05] env 단일 소스

        response = table.get_item(Key={"request_id": request_id})
        item = response.get("Item")

        if not item:
            return {
                "request_id": request_id,
                "status": "NOT_FOUND",
                "message": f"No approval request found with ID '{request_id}'",
            }

        result = {
            "request_id": request_id,
            "status": item.get("status", "UNKNOWN"),
            "action": item.get("action"),
            "target": item.get("target"),
            "reason": item.get("reason"),
            "requested_at": item.get("requested_at"),
        }

        # 승인된 경우 추가 정보
        if item.get("status") == "APPROVED":
            result["approved_by"] = item.get("approved_by", "unknown")
            result["approved_at"] = item.get("approved_at", "unknown")
            result["instructions"] = "Approval granted. Proceed with the action."

        elif item.get("status") == "DENIED":
            result["denied_by"] = item.get("denied_by", "unknown")
            result["denied_at"] = item.get("denied_at", "unknown")
            result["deny_reason"] = item.get("deny_reason", "No reason provided")
            result["instructions"] = "Action denied. Do NOT proceed. Suggest alternatives."

        elif item.get("status") == "PENDING":
            result["instructions"] = (
                "Still waiting for approval. "
                "Poll again in 30 seconds or suggest the operator to check SNS notification."
            )

        return result

    except Exception as e:
        return {
            "request_id": request_id,
            "status": "ERROR",
            "error": str(e),
            "instructions": "Failed to check approval status. Retry or escalate.",
        }
