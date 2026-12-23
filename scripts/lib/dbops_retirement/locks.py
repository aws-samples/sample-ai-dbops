"""공유 리스 — 자가복구(repair)와 동일한 DynamoDB 테이블/아이템 모양을 쓴다.

왜 Deployment 키 하나만 잡는가: repair 의 기존 키는 ``LOCK#<ns>/<db_identity>`` 이고
``db_identity`` 는 기준선에서 **운영자가 덮어쓸 수 있는 임의 문자열**(baseline.py:167)이다.
기준선을 읽지 않는 이 엔진은 그 값을 계산할 수 없으므로, 양측이 같은 두 문자열
(namespace, deployment)로부터 **같은 키**를 계산하는 전용 락을 쓴다.
retire 는 이 키 **하나만** 잡는다 → 락 순서 사이클이 구조적으로 불가능하다.

boto3 를 쓰지 않는다(이미지에 없다). AWS CLI v2 만 호출한다.
"""
from __future__ import annotations

import json
import subprocess
import time

from .errors import ApiError, PreconditionFailed

LOCK_SK = "LOCK"
DEPLOYMENT_LOCK_PREFIX = "LOCK#DEPLOYMENT#"
ACTION_RETIRE = "retire"
STAGE_RETIRE = "retire"

CONDITIONAL_FAILED = "ConditionalCheckFailedException"


def deployment_lock_key(namespace: str, deployment: str) -> str:
    """리터럴 키. 해시/절단 없음 — repair 측과 글자 단위로 같아야 한다."""
    if not namespace or not deployment:
        raise ApiError("api_error", "namespace and deployment are both required for the lock key")
    return DEPLOYMENT_LOCK_PREFIX + namespace + "/" + deployment


def default_runner(argv: list, *, stdin: str | None = None, timeout: int = 60):
    run_args = [argv]  # the single positional argument: the caller's exec-form argv list (shell=False)
    try:
        completed = subprocess.run(*run_args, input=stdin, capture_output=True, text=True,
                                   timeout=timeout, check=False)
    except FileNotFoundError:
        raise ApiError("api_error", f"{argv[0]} is not on PATH") from None
    except subprocess.TimeoutExpired:
        raise ApiError("api_error", "aws dynamodb call timed out") from None
    return completed.returncode, completed.stdout, completed.stderr


class DeploymentLease:
    """조건부 PutItem 으로 획득하고, 소유자 조건부 DeleteItem 으로만 반납한다.

    미만료 락은 **같은 소유자에게도** 거부된다(state.py:150 과 같은 조건식). 강제 탈취 경로는
    이 클래스에 없다 — 남은 회수 수단은 TTL 만료뿐이다.
    """

    def __init__(self, table_name: str, region: str, *, runner=None, aws: str = "aws",
                 clock=time.time, timeout: int = 60):
        if not table_name or not region:
            raise ApiError("coordination_unconfigured",
                           "the shared lease needs both a table name and a region")
        self.table_name = table_name
        self.region = region
        self._runner = runner or default_runner
        self._aws = aws
        self._clock = clock
        self._timeout = timeout
        self.calls = 0

    # ------------------------------------------------------------------ 호출
    def _call(self, args: list):
        self.calls += 1
        argv = [self._aws, "dynamodb"] + list(args) + [
            "--table-name", self.table_name, "--region", self.region, "--output", "json"]
        rc, out, err = self._runner(argv, timeout=self._timeout)
        if rc == 0:
            if not out.strip():
                return {}
            try:
                return json.loads(out)
            except ValueError:
                raise ApiError("api_error", "dynamodb returned a non-JSON body") from None
        blob = f"{out}\n{err}"
        if CONDITIONAL_FAILED in blob:
            raise PreconditionFailed("lock_held", "another holder owns an unexpired lease")
        raise ApiError("lock_unavailable", f"dynamodb rc={rc}: {err.strip()[:200]}")

    # ------------------------------------------------------------------ 리스
    def acquire(self, lock_key: str, *, owner: str, target_key: str, ttl_seconds: int,
                action: str = ACTION_RETIRE) -> dict:
        now = int(self._clock())
        item = {"pk": {"S": lock_key}, "sk": {"S": LOCK_SK}, "owner": {"S": owner},
                "target_key": {"S": target_key}, "action": {"S": action},
                "acquired_ts": {"N": str(now)}, "ttl": {"N": str(now + int(ttl_seconds))},
                "stage": {"S": STAGE_RETIRE}}
        self._call(["put-item", "--item", json.dumps(item),
                    "--condition-expression", "attribute_not_exists(pk) OR #ttl < :now",
                    "--expression-attribute-names", json.dumps({"#ttl": "ttl"}),
                    "--expression-attribute-values", json.dumps({":now": {"N": str(now)}})])
        return {"lock_key": lock_key, "owner": owner, "acquired_ts": now,
                "ttl": now + int(ttl_seconds)}

    def verify(self, lock_key: str, *, owner: str, margin_seconds: int = 60) -> dict:
        """파괴적 변경 **직전**에 리스를 재확인한다. 만료 임박/타 소유면 변경하지 않는다."""
        body = self._call(["get-item", "--key", json.dumps({"pk": {"S": lock_key},
                                                            "sk": {"S": LOCK_SK}}),
                           "--consistent-read"])
        item = body.get("Item") or {}
        if not item:
            raise PreconditionFailed("lock_held", "the lease row vanished before the mutation")
        if (item.get("owner") or {}).get("S") != owner:
            raise PreconditionFailed("lock_held", "the lease is owned by someone else")
        try:
            expires = int((item.get("ttl") or {}).get("N") or "0")
        except ValueError:
            raise PreconditionFailed("lock_held", "the lease has an unreadable ttl") from None
        if expires - int(self._clock()) < margin_seconds:
            raise PreconditionFailed("lock_held",
                                     "the lease has less than the required margin left")
        return {"lock_key": lock_key, "owner": owner, "ttl": expires}

    def release(self, lock_key: str, *, owner: str) -> None:
        """소유자 조건부 반납. 이미 남의 것/만료면 조용히 둔다(강제 해제하지 않는다)."""
        try:
            self._call(["delete-item", "--key", json.dumps({"pk": {"S": lock_key},
                                                            "sk": {"S": LOCK_SK}}),
                        "--condition-expression", "#owner = :run",
                        "--expression-attribute-names", json.dumps({"#owner": "owner"}),
                        "--expression-attribute-values", json.dumps({":run": {"S": owner}})])
        except PreconditionFailed:
            return
