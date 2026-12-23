"""
Human-In-The-Loop (HITL) 승인 도구.

승인이 필요한 액션을 요청하고, 승인/거부 상태를 관리합니다.
승인 요청은 SNS 또는 Slack으로 알림을 보내고,
DynamoDB에 상태를 저장합니다.
"""

from __future__ import annotations

from security.action_guard import params_hash
import os
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class ApprovalLookupError(Exception):
    """[FullScan3x B5-34] 승인 레코드 '조회 자체'의 실패(DynamoDB 스로틀/권한/네트워크).
    '승인 기록 없음(not_found)'과 구분하기 위한 예외 — 조회 실패를 not_found 로 오보고하면
    운영자가 승인을 중복 발급하거나 잘못된 결론을 낼 수 있다."""


def _loads_params(value):
    """[FullScan3x B5-16] 저장 시 JSON 직렬화된 action_params 를 복원. 이미 dict/list 면 그대로."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value

import boto3
import structlog
from strands import tool

logger = structlog.get_logger(__name__)


# ─────────────────────────────────────────────────────────────────────
# Approval Status
# ─────────────────────────────────────────────────────────────────────


class ApprovalStatus(str, Enum):
    """승인 상태."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    # [FullScan3x B5-03] 알림 발송 실패 — 운영자가 승인 요청을 못 받은 상태. action_guard 의
    #   status != "APPROVED" 검사로 조치가 자동 차단된다(PENDING 으로 오보고하지 않음).
    NOTIFY_FAILED = "notify_failed"


@dataclass
class ApprovalRequest:
    """승인 요청 구조체."""

    request_id: str
    instance: str
    engine: str
    action_name: str
    action_params: dict[str, Any]
    reason: str
    risk_level: str  # "medium" | "high"
    evidence_summary: str
    status: ApprovalStatus = ApprovalStatus.PENDING
    requested_at: str = ""
    responded_at: str | None = None
    responder: str | None = None
    ttl_seconds: int = 600  # 10분 기본 TTL
    params_hash: str = ""   # AUDIT S02: 대상·액션·파라미터(SQL) 결속 해시 (action_guard 가 검증)
    # [FullScan3x B5-03] 알림 발송 결과(응답에 노출, 운영자 미수신 식별용). 저장 레코드엔 status 로 반영.
    notified: bool = True
    notify_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """딕셔너리 변환."""
        return {
            "request_id": self.request_id,
            "instance": self.instance,
            "engine": self.engine,
            "action_name": self.action_name,
            "action_params": self.action_params,
            "reason": self.reason,
            "risk_level": self.risk_level,
            "evidence_summary": self.evidence_summary,
            "status": self.status.value,
            "requested_at": self.requested_at,
            "responded_at": self.responded_at,
            "responder": self.responder,
            "ttl_seconds": self.ttl_seconds,
            "params_hash": self.params_hash,
        }


# ─────────────────────────────────────────────────────────────────────
# Approval Manager
# ─────────────────────────────────────────────────────────────────────


class ApprovalManager:
    """승인 요청 관리자.

    DynamoDB에 상태를 저장하고 SNS로 알림을 보냅니다.
    """

    def __init__(
        self,
        table_name: str = "aiops-approvals",
        sns_topic_arn: str | None = None,
        region: str = os.getenv("AWS_REGION", "ap-northeast-2"),
    ):
        """
        Args:
            table_name: DynamoDB 테이블 이름.
            sns_topic_arn: SNS 토픽 ARN (알림용).
            region: AWS 리전.
        """
        self.table_name = table_name
        self.sns_topic_arn = sns_topic_arn
        self.region = region
        self._dynamodb = boto3.resource("dynamodb", region_name=region)
        self._sns = boto3.client("sns", region_name=region) if sns_topic_arn else None

    def request_approval(
        self,
        instance: str,
        engine: str,
        action_name: str,
        action_params: dict[str, Any],
        reason: str,
        risk_level: str = "medium",
        evidence_summary: str = "",
        ttl_seconds: int = 600,
    ) -> ApprovalRequest:
        """승인 요청을 생성합니다.

        Args:
            instance: DB 인스턴스 식별자.
            engine: DB 엔진.
            action_name: 실행할 액션 이름.
            action_params: 액션 파라미터.
            reason: 요청 사유.
            risk_level: 위험 수준 ("medium", "high").
            evidence_summary: 증거 요약 문자열.
            ttl_seconds: 승인 만료 시간 (초, 기본 10분).

        Returns:
            생성된 ApprovalRequest 객체.
        """
        request = ApprovalRequest(
            request_id=str(uuid.uuid4()),
            instance=instance,
            engine=engine,
            action_name=action_name,
            action_params=action_params,
            reason=reason,
            risk_level=risk_level,
            evidence_summary=evidence_summary,
            status=ApprovalStatus.PENDING,
            requested_at=datetime.now(timezone.utc).isoformat(),
            ttl_seconds=ttl_seconds,
            params_hash=params_hash(action_name, instance, action_params),
        )

        # DynamoDB에 저장
        self._save_request(request)

        # SNS 알림 전송 — [FullScan3x B5-03] 발송 실패 시 PENDING 이 아니라 NOTIFY_FAILED 로 기록해
        #   action_guard 의 status != "APPROVED" 검사로 조치가 자동 차단되게 한다(무통지 영구 대기 방지).
        notified, notify_detail = self._send_notification(request)
        if not notified:
            request.status = ApprovalStatus.NOTIFY_FAILED
            try:
                self._update_status(request.request_id, ApprovalStatus.NOTIFY_FAILED)
            except Exception as e:
                logger.warning("notify_failed_status_update_error", error=str(e))
        request.notified = notified
        request.notify_error = None if notified else notify_detail

        logger.info(
            "approval_requested",
            request_id=request.request_id,
            action=action_name,
            instance=instance,
            risk_level=risk_level,
            notified=notified,
        )

        return request

    def check_approval(self, request_id: str) -> ApprovalRequest | None:
        """승인 상태를 확인합니다.

        Args:
            request_id: 승인 요청 ID.

        Returns:
            ApprovalRequest 또는 None (만료/없음).
        """
        table = self._dynamodb.Table(self.table_name)

        try:
            # [FullScan3x B5-34] 조회 '자체'의 실패(스로틀/권한/네트워크)는 ApprovalLookupError 로 올려
            #   '승인 기록 없음(not_found)'과 구분한다(조용한 None → not_found 오보고 방지).
            try:
                response = table.get_item(Key={"request_id": request_id})
            except Exception as _ge:
                raise ApprovalLookupError(str(_ge)) from _ge
            item = response.get("Item")

            if not item:
                return None

            request = ApprovalRequest(
                request_id=item["request_id"],
                instance=item["instance"],
                engine=item["engine"],
                action_name=item["action_name"],
                action_params=_loads_params(item.get("action_params", {})),
                reason=item["reason"],
                risk_level=item.get("risk_level", "medium"),
                evidence_summary=item.get("evidence_summary", ""),
                # [FullScan3x B5-04] 상태 enum 대소문자 비관용 교정. 운영자가 APPROVED(대문자)로 승인해도
                #   (공용 런북·action_guard 는 .upper() 관용) 소문자 enum 변환 실패로 영구 not_found 가 되던 문제.
                status=ApprovalStatus(str(item["status"]).strip().lower()),
                requested_at=item["requested_at"],
                responded_at=item.get("responded_at"),
                responder=item.get("responder"),
                ttl_seconds=item.get("ttl_seconds", 600),
            )

            # TTL 만료 확인
            if request.status == ApprovalStatus.PENDING:
                # [FullScan3x B5-04] 'Z' 접미/naive 타임스탬프 안전 파싱(fromisoformat 실패→조용한 EXPIRED 방지).
                _ts = str(request.requested_at).replace("Z", "+00:00")
                requested_time = datetime.fromisoformat(_ts)
                if requested_time.tzinfo is None:
                    requested_time = requested_time.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - requested_time).total_seconds()
                if elapsed > request.ttl_seconds:
                    request.status = ApprovalStatus.EXPIRED
                    self._update_status(request_id, ApprovalStatus.EXPIRED)

            return request

        except (ValueError, KeyError) as e:
            # [FullScan3x B5-04] 레코드 해석 실패(상태값/타임스탬프/필수키)는 조회 실패와 구분해 BAD_RECORD
            #   로 명시 로깅한다. 상태값은 위에서 .lower() 정규화했고 타임스탬프는 Z/naive 보정했으므로
            #   정상 레코드가 여기 빠질 일은 없다. (조용한 not_found 로 승인을 EXPIRED 처리하던 문제 방지)
            logger.error("approval_bad_record", request_id=request_id, error=str(e))
            return None
        except ApprovalLookupError:
            # 조회 실패는 호출부(check_approval_status)에서 error 로 구분 보고하도록 전파.
            raise
        except Exception as e:
            logger.error("approval_check_error", request_id=request_id, error=str(e))
            return None

    def wait_for_approval(
        self,
        request_id: str,
        timeout_seconds: int = 600,
        poll_interval: int = 10,
    ) -> ApprovalStatus:
        """승인 결과를 대기합니다 (동기 폴링).

        ⚠️ Lambda 환경 주의 (아키텍처 권고):
        이 함수는 동기 blocking 폴링이므로 Lambda(최대 15분 timeout)에서
        timeout_seconds가 크면 Lambda가 먼저 죽어 비용/신뢰성 문제가 생깁니다.
        Lambda 기반 배포에서는 다음 비동기 패턴을 권장합니다:
          - Step Functions + Callback(Task Token) 패턴으로 승인 대기를 외부화, 또는
          - 짧은 TTL DynamoDB 항목 + DynamoDB Streams/EventBridge로 승인 이벤트 구동
        컨테이너/상시 프로세스(EKS 등) 환경에서는 현재 동기 폴링을 그대로 사용해도 무방합니다.

        Args:
            request_id: 승인 요청 ID.
            timeout_seconds: 최대 대기 시간 (초). Lambda에서는 함수 timeout보다 작게 설정할 것.
            poll_interval: 폴링 간격 (초).

        Returns:
            최종 ApprovalStatus.
        """
        start = time.time()

        while time.time() - start < timeout_seconds:
            request = self.check_approval(request_id)
            if request is None:
                return ApprovalStatus.EXPIRED

            if request.status != ApprovalStatus.PENDING:
                return request.status

            time.sleep(poll_interval)

        # 타임아웃
        self._update_status(request_id, ApprovalStatus.EXPIRED)
        return ApprovalStatus.EXPIRED

    def _save_request(self, request: ApprovalRequest) -> None:
        """DynamoDB에 요청 저장."""
        table = self._dynamodb.Table(self.table_name)
        item = request.to_dict()
        # [FullScan3x B5-16] action_params 를 원시 dict 그대로 put_item 하면 float 포함 시
        #   boto3 resource 인터페이스가 'Float types are not supported. Use Decimal' 로 거부해
        #   승인 생성 자체가 실패하고(저장이 SNS 보다 먼저라) 알림도 못 간다. JSON 직렬화로 회피
        #   (복원은 check_approval 에서 json.loads). WORKSHOP 과 동일 처리.
        if isinstance(item.get("action_params"), (dict, list)):
            item["action_params"] = json.dumps(item["action_params"], ensure_ascii=False, default=str)
        # DynamoDB TTL (Unix timestamp)
        item["ttl_expire"] = int(
            datetime.now(timezone.utc).timestamp() + request.ttl_seconds
        )
        table.put_item(Item=item)

    def _update_status(self, request_id: str, status: ApprovalStatus) -> None:
        """상태 업데이트."""
        table = self._dynamodb.Table(self.table_name)
        table.update_item(
            Key={"request_id": request_id},
            UpdateExpression="SET #s = :status, responded_at = :time",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":status": status.value,
                ":time": datetime.now(timezone.utc).isoformat(),
            },
        )

    def _send_notification(self, request: ApprovalRequest) -> tuple[bool, str]:
        """SNS 알림 전송. 반환: (성공여부, 상세).
        [FullScan3x B5-03] 과거엔 토픽 미설정 시 무음 return, publish 예외는 WARN 후 삼켜
        request_approval 이 늘 PENDING(정상 접수)로 보고 → 운영자 미수신인데 조치가 영구 대기했다."""
        if not self._sns or not self.sns_topic_arn:
            logger.warning("sns_notification_skipped", reason="no_topic_or_client")
            return (False, "SNS 토픽/클라이언트 미설정")

        message = (
            f"🔔 AIOps 승인 요청\n\n"
            f"인스턴스: {request.instance}\n"
            f"엔진: {request.engine}\n"
            f"액션: {request.action_name}\n"
            f"위험도: {request.risk_level}\n"
            f"사유: {request.reason}\n\n"
            f"증거 요약:\n{request.evidence_summary}\n\n"
            f"요청 ID: {request.request_id}\n"
            f"파라미터 해시: {request.params_hash} (승인은 이 대상·액션·파라미터에만 1회 유효)\n"
            f"만료: {request.ttl_seconds}초"
        )

        try:
            self._sns.publish(
                TopicArn=self.sns_topic_arn,
                Subject=f"[AIOps] 승인 요청: {request.action_name} on {request.instance}",
                Message=message,
            )
            return (True, "sent")
        except Exception as e:
            logger.warning("sns_notification_error", error=str(e))
            return (False, f"{type(e).__name__}: {e}")



# ─────────────────────────────────────────────────────────────────────
# [AGT-002/003] Agent 가 호출하는 @tool 래퍼 (ApprovalManager 를 그대로 사용).
#   프롬프트가 광고하는 request_approval / check_approval_status 를 실제 등록한다.
#   미등록 시 승인 게이트 액션이 fail-closed 로 전부 막혔다.
# ─────────────────────────────────────────────────────────────────────

def _get_approval_manager() -> "ApprovalManager":
    """env 기반 ApprovalManager 생성. 테이블명은 AIOPS_APPROVAL_TABLE 단일 소스."""
    table = os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approvals")
    sns = os.environ.get("AIOPS_APPROVAL_SNS_TOPIC_ARN") or os.environ.get("ALERT_SNS_TOPIC_ARN")
    region = os.getenv("AWS_REGION", "ap-northeast-2")
    return ApprovalManager(table_name=table, sns_topic_arn=sns, region=region)


@tool
def request_approval(
    instance: str,
    engine: str,
    action_name: str,
    action_params: dict,
    reason: str,
    risk_level: str = "medium",
    evidence_summary: str = "",
) -> dict:
    """위험 조치(및 EXPLAIN ANALYZE)에 대한 사람 승인을 요청한다.

    승인 요청을 DynamoDB(AIOPS_APPROVAL_TABLE)에 저장하고 SNS 로 알린다.
    반환된 request_id 로 check_approval_status 를 폴링해 승인 여부를 확인한다.
    승인은 대상·액션·파라미터(params_hash)에 1회만 유효하다.

    Args:
        instance: 대상 DB 인스턴스 식별자
        engine: DB 엔진 (postgresql/mysql/sqlserver/oracle/redis)
        action_name: 실행할 액션 이름 (예: kill_session, VACUUM, OPTIMIZE_TABLE)
        action_params: 액션 파라미터 (SQL/식별자 등 — params_hash 결속 대상)
        reason: 요청 사유
        risk_level: 위험 수준 ("medium"|"high")
        evidence_summary: 진단 근거 요약
    Returns:
        승인 요청 상태 dict (request_id, status, params_hash 등)
    """
    mgr = _get_approval_manager()
    req = mgr.request_approval(
        instance=instance, engine=engine, action_name=action_name,
        action_params=action_params or {}, reason=reason,
        risk_level=risk_level, evidence_summary=evidence_summary,
    )
    return req.to_dict()


@tool
def check_approval_status(request_id: str) -> dict:
    """승인 요청의 현재 상태를 조회한다.

    Args:
        request_id: request_approval 가 반환한 요청 ID
    Returns:
        현재 상태 dict. 요청이 없으면 {"status": "not_found", "request_id": ...}
    """
    mgr = _get_approval_manager()
    # [FullScan3x B5-34] 조회 실패(ApprovalLookupError)는 not_found 와 구분해 error 로 보고.
    try:
        req = mgr.check_approval(request_id)
    except ApprovalLookupError as e:
        return {"status": "error", "request_id": request_id, "error": str(e),
                "note": "승인 레코드 조회 실패(일시 장애/권한). 승인 기록 없음과 다르며, 재조회 필요."}
    if req is None:
        return {"status": "not_found", "request_id": request_id}
    return req.to_dict()
