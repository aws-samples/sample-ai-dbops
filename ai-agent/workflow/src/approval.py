"""
승인 Lambda (FR-APR). 콘솔이 호출하는 유일한 승인 경로이며, Step Functions task token 을 쓸 수 있는
유일한 IAM 주체다 (states:SendTaskSuccess/Failure 는 이 함수 역할에만 있다).

입력: {"incident_id", "decisions": {"S1": "approve" | "reject", ...}, "comment": "",
       "identity_proof": "<presigned URL>"  (로컬 콘솔)  또는  "identity_token": "<Cognito ID 토큰>"  (웹 콘솔)}
  - 로컬 콘솔: 승인자는 identity_proof(콘솔 자격 증명으로 서명한 sts:GetCallerIdentity URL)를 STS 에 보내 확인한 ARN 이다.
  - 웹 콘솔: 승인자는 identity_token 을 이 함수가 직접 검증한 Cognito 사용자다 (cognito_jwt.py).
    COGNITO_USER_POOL_ID 가 설정된 경우에만 받고, COGNITO_APPROVER_GROUP 그룹 사용자만 승인할 수 있다.
  - 입력의 approver 문자열은 쓰지 않는다. 확인에 실패하면 아무것도 바꾸지 않고 거부한다.
  - DENIED_APPROVER_PREFIXES(웹 콘솔 EC2 역할 등)로 시작하는 STS 주체는 승인할 수 없다.
    웹 콘솔 서버가 자기 역할로 identity_proof 를 만들어 스스로 승인하는 경로를 막는다.
  - 결정이 없는 단계는 거절로 처리한다.
  - 승인 레코드는 PENDING → APPROVED/REJECTED 로 한 번만 바뀐다 (조건부 갱신).
  - Executor 는 실행 직전에 같은 레코드를 대상·액션·params_hash 로 다시 검증하고 소비한다.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from common import journal_update, now_iso, table
from cognito_jwt import CognitoVerifier, TokenError, principal
from identity import IdentityError, parse_prefixes, verify

logger = logging.getLogger()
logger.setLevel(logging.INFO)

APPROVAL_TABLE = os.environ["APPROVAL_TABLE"]
ACCOUNT_ID = os.environ["ACCOUNT_ID"]
# 비어 있으면 이 계정의 확인된 주체는 모두 승인 가능 (Workshop). Production 은 운영자 역할 ARN 접두사로 제한
ALLOWED_APPROVER_PREFIXES = parse_prefixes(os.environ.get("ALLOWED_APPROVER_PREFIXES", ""))
DENIED_APPROVER_PREFIXES = parse_prefixes(os.environ.get("DENIED_APPROVER_PREFIXES", ""))
# 웹 콘솔 (비어 있으면 identity_token 을 받지 않는다)
COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "")
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "")
COGNITO_APPROVER_GROUP = os.environ.get("COGNITO_APPROVER_GROUP", "") or "dbops-approver"
_cognito = (CognitoVerifier(os.environ.get("AWS_REGION", "us-east-1"), COGNITO_USER_POOL_ID, COGNITO_CLIENT_ID)
            if COGNITO_USER_POOL_ID and COGNITO_CLIENT_ID else None)
_ddb = boto3.resource("dynamodb")
_sfn = boto3.client("stepfunctions")
_INC_RE = re.compile(r"^INC-\d{8}T\d{6}Z-[0-9a-f]{8}$")


def _plain(obj):
    """DynamoDB Decimal → int/float (PID 같은 정수 인자가 문자열로 바뀌지 않도록)."""
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    return obj


def _approver(event: dict) -> str:
    """검증된 승인자 표기. 실패하면 IdentityError."""
    if event.get("identity_token") is not None:
        if _cognito is None:
            raise IdentityError("웹 콘솔 승인이 설정되지 않았습니다")
        try:
            return principal(_cognito.verify(event["identity_token"], required_group=COGNITO_APPROVER_GROUP))
        except TokenError as e:
            raise IdentityError(str(e)) from None
    arn = verify(event.get("identity_proof", ""), ACCOUNT_ID, ALLOWED_APPROVER_PREFIXES)
    if any(arn.startswith(p) for p in DENIED_APPROVER_PREFIXES):
        raise IdentityError(f"승인할 수 없는 주체입니다: {arn}")
    return arn


def lambda_handler(event: dict, context) -> dict:
    incident_id = str(event.get("incident_id", ""))
    if not _INC_RE.match(incident_id):
        return {"ok": False, "error": "invalid incident_id"}
    decisions = event.get("decisions") or {}
    if not isinstance(decisions, dict):
        return {"ok": False, "error": "invalid decisions"}
    try:
        approver = _approver(event)
    except IdentityError as e:
        logger.warning(json.dumps({"incident_id": incident_id, "identity_rejected": str(e)}, ensure_ascii=False))
        return {"ok": False, "error": f"승인자 확인 실패: {e}"}
    comment = str(event.get("comment", ""))[:1000]

    item = table().get_item(Key={"pk": incident_id, "sk": "APPROVAL"}, ConsistentRead=True).get("Item")
    if not item or item.get("state") != "WAITING":
        return {"ok": False, "error": f"승인 대기 상태가 아닙니다 ({(item or {}).get('state')})"}
    if datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") > item["expires_at"]:
        return {"ok": False, "error": "승인 시간이 지났습니다"}

    # 중복 제출 방지: WAITING → DECIDING 을 먼저 선점
    try:
        table().update_item(Key={"pk": incident_id, "sk": "APPROVAL"}, UpdateExpression="SET #s = :d",
                            ConditionExpression="#s = :w", ExpressionAttributeNames={"#s": "state"},
                            ExpressionAttributeValues={":d": "DECIDING", ":w": "WAITING"})
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return {"ok": False, "error": "이미 처리 중이거나 처리된 승인입니다"}
        raise

    plan = table().get_item(Key={"pk": incident_id, "sk": "PLAN"}, ConsistentRead=True).get("Item") or {}
    steps = {s["step_id"]: s for s in plan.get("executable_steps", [])}
    approved, rejected = [], []
    approvals = _ddb.Table(APPROVAL_TABLE)
    for sid, step in steps.items():
        decision = "APPROVED" if str(decisions.get(sid, "")).lower() == "approve" else "REJECTED"
        approvals.update_item(
            Key={"request_id": step["approval_id"]},
            UpdateExpression="SET #s = :d, approver = :a, decided_at = :t, approver_comment = :c",
            ConditionExpression="#s = :p", ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":d": decision, ":a": approver, ":t": datetime.now(timezone.utc).isoformat(),
                                       ":c": comment, ":p": "PENDING"})
        (approved if decision == "APPROVED" else rejected).append(sid)

    output = {"approved": [_plain(steps[s]) for s in approved], "rejected": rejected,
              "approver": approver}
    journal_update(incident_id, "APPROVAL", state="DECIDED", decided_at=now_iso(), approver=approver,
                   approved=approved, rejected=rejected, comment=comment)
    _sfn.send_task_success(taskToken=item["task_token"], output=json.dumps(output, ensure_ascii=False, default=str))
    logger.info(json.dumps({"incident_id": incident_id, "approver": approver, "approved": approved, "rejected": rejected}))
    return {"ok": True, "approved": approved, "rejected": rejected}
