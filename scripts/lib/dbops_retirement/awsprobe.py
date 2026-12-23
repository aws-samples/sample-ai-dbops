"""AWS 확인 — (1) 호출 주체의 **정확한 계정/리전** 재확인, (2) API 별 존재/NotFound 판정.

핵심 안전 규칙
- ``NotFound`` 는 **그 API 가 NotFound 계열 오류를 돌려준 경우만** 이다. 권한/스로틀/통신/파싱
  오류는 전부 ``unknown`` 이고, unknown 은 삭제 근거가 되지 않으며 유예 표시를 **초기화**한다.
- 조회 계정이 라벨상 계정과 다르면 조회 자체를 하지 않는다. 엉뚱한 계정에서 describe 하면
  존재하는 DB 가 NotFound 로 보이기 때문이다(오삭제의 1순위 원인).
- boto3 를 쓰지 않는다(이미지에 없다). AWS CLI v2 만 호출한다.
"""
from __future__ import annotations

import json
import re
import subprocess

from . import identity as ident
from .errors import ApiError

EXISTS = "exists"
NOTFOUND = "notfound"
UNKNOWN = "unknown"

# 각 API 가 '그 자원이 없다' 고 말할 때만 쓰는 오류 코드. 포괄 패턴(NotFound 전체)을 쓰지 않고
# 엔진/자원 종류별로 좁힌다 — 다른 자원의 NotFound 를 우리 대상의 NotFound 로 오인하지 않는다.
NOTFOUND_CODES = {
    "rds_cluster": ("DBClusterNotFoundFault",),
    "rds_instance": ("DBInstanceNotFound", "DBInstanceNotFoundFault"),
    "elasticache_cluster": ("CacheClusterNotFound", "CacheClusterNotFoundFault"),
    "elasticache_replication_group": ("ReplicationGroupNotFound", "ReplicationGroupNotFoundFault"),
    "dynamodb_table": ("ResourceNotFoundException",),
}

# 엔진 → 조회 순서. 각 항목은 (probe_kind, argv 템플릿).
ENGINE_PROBES = {
    "mysql": ("rds_cluster", "rds_instance"),
    "aurora-mysql": ("rds_cluster", "rds_instance"),
    "postgresql": ("rds_cluster", "rds_instance"),
    "aurora-postgresql": ("rds_cluster", "rds_instance"),
    "sqlserver": ("rds_instance",),
    "oracle": ("rds_instance",),
    "redis": ("elasticache_replication_group", "elasticache_cluster"),
    "valkey": ("elasticache_replication_group", "elasticache_cluster"),
    "dynamodb": ("dynamodb_table",),
}

_ERROR_CODE_RE = re.compile(r"^An error occurred \(([A-Za-z0-9_.]+)\) when calling the ([A-Za-z0-9]+) operation:", re.MULTILINE)
_OPERATIONS = {"rds_cluster": "DescribeDBClusters", "rds_instance": "DescribeDBInstances",
               "elasticache_cluster": "DescribeCacheClusters", "elasticache_replication_group": "DescribeReplicationGroups",
               "dynamodb_table": "DescribeTable"}


def default_runner(argv: list, *, stdin: str | None = None, timeout: int = 60):
    run_args = [argv]  # the single positional argument: the caller's exec-form argv list (shell=False)
    try:
        completed = subprocess.run(*run_args, input=stdin, capture_output=True, text=True,
                                   timeout=timeout, check=False)
    except FileNotFoundError:
        raise ApiError("api_error", f"{argv[0]} is not on PATH") from None
    except subprocess.TimeoutExpired:
        raise ApiError("api_error", "aws CLI call timed out") from None
    return completed.returncode, completed.stdout, completed.stderr


class AwsProbe:
    def __init__(self, *, runner=None, aws: str = "aws", timeout: int = 60,
                 role_arn_for_account=None):
        self._runner = runner or default_runner
        self._aws = aws
        self._timeout = timeout
        # 크로스 계정: 계정 ID → role ARN. 매핑이 없으면 그 계정은 **조회하지 않는다**.
        self._role_for = role_arn_for_account or (lambda account_id: None)
        self._identity = None
        self.calls = 0

    # ------------------------------------------------------------------ 계정/리전 재확인
    def caller_identity(self) -> dict:
        """``sts get-caller-identity`` 로 실제 계정을 확인한다. 실패는 unknown 이 아니라 오류다."""
        if self._identity is not None:
            return self._identity
        rc, out, err = self._call(["sts", "get-caller-identity", "--output", "json", "--no-cli-pager"])
        if rc != 0:
            raise ApiError("identity_unresolved", f"sts get-caller-identity failed: "
                                                  f"{err.strip()[:200]}")
        try:
            body = json.loads(out)
        except ValueError:
            raise ApiError("identity_unresolved", "sts returned a non-JSON body") from None
        if not isinstance(body, dict):
            raise ApiError("identity_unresolved", "sts returned an unexpected JSON shape")
        account = str(body.get("Account") or "")
        if not ident.ACCOUNT_ID_RE.fullmatch(account):
            raise ApiError("identity_unresolved", "sts returned no usable Account")
        self._identity = {"account_id": account, "arn": str(body.get("Arn") or "")}
        return self._identity

    def account_region_verdict(self, *, label_account: str, label_region: str,
                               assumable: bool | None = None) -> dict:
        """라벨상 계정/리전으로 **조회가 유효한지** 판정한다.

        반환 ``ok`` 가 False 면 probe 를 아예 하지 않는다 — unknown 보다 더 강한 '판정 불가' 다.
        """
        notes = []
        if not ident.ACCOUNT_ID_RE.fullmatch(label_account or ""):
            return {"ok": False, "reason": "account_region_mismatch",
                    "detail": "the exporter carries no usable 12-digit account-id label",
                    "notes": notes}
        if not ident.REGION_RE.fullmatch(label_region or ""):
            return {"ok": False, "reason": "account_region_mismatch",
                    "detail": "the exporter carries no usable region label", "notes": notes}
        caller = self.caller_identity()
        if caller["account_id"] == label_account:
            return {"ok": True, "reason": "ok", "detail": "the caller is in the target account",
                    "caller_account_id": caller["account_id"], "mode": "same_account",
                    "notes": notes}
        # A configured role name is not proof that calls use that role. Until an independently
        # verified per-account session is supplied, never probe remote targets with hub credentials.
        return {"ok": False, "reason": "account_region_mismatch",
                "detail": "cross-account exporter preserved: use a separately verified target-account session",
                "caller_account_id": caller["account_id"], "notes": notes}

    # ------------------------------------------------------------------ 존재 판정
    def probe(self, *, engine: str, db_identity: str, region: str,
              role_arn: str | None = None, resource_kind: str = "") -> dict:
        """엔진별 API 로 존재 여부를 판정한다. 반환 state ∈ {exists, notfound, unknown}."""
        if role_arn:
            return {"state": UNKNOWN, "detail": "unverified role session is forbidden", "probes": []}
        if not isinstance(db_identity, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", db_identity):
            return {"state": UNKNOWN, "detail": "invalid AWS resource identifier", "probes": []}
        kinds = ENGINE_PROBES.get((engine or "").lower())
        if resource_kind:
            if resource_kind not in (kinds or ()):
                return {"state": UNKNOWN, "detail": "resource kind is invalid for this engine", "probes": []}
            kinds = (resource_kind,)
        if not kinds:
            return {"state": UNKNOWN, "detail": f"engine {engine!r} has no declared probe",
                    "probes": []}
        if not ident.REGION_RE.fullmatch(region or ""):
            return {"state": UNKNOWN, "detail": "no usable region for the probe", "probes": []}
        results = []
        for kind in kinds:
            outcome = self._probe_one(kind, db_identity, region, role_arn)
            results.append({"api": kind, "state": outcome["state"],
                            "error_code": outcome.get("error_code", "")})
            if outcome["state"] == EXISTS:
                return {"state": EXISTS, "detail": f"{kind} reports the resource exists",
                        "probes": results}
            if outcome["state"] == UNKNOWN:
                # 하나라도 판단 불가면 전체가 판단 불가다. NotFound 2회 연속 근거가 될 수 없다.
                return {"state": UNKNOWN,
                        "detail": f"{kind} could not be evaluated ({outcome.get('error_code') or 'error'})",
                        "probes": results}
        return {"state": NOTFOUND, "detail": "every declared API reports NotFound",
                "probes": results}

    def _probe_one(self, kind: str, db_identity: str, region: str,
                   role_arn: str | None) -> dict:
        argv = _probe_argv(kind, db_identity, region)
        if argv is None:
            return {"state": UNKNOWN, "error_code": "unsupported_probe"}
        try:
            rc, out, err = self._call(argv, role_arn=role_arn)
        except ApiError:
            return {"state": UNKNOWN, "error_code": "transport_error"}
        if rc == 0:
            try:
                body = json.loads(out)
            except (ValueError, TypeError):
                return {"state": UNKNOWN, "error_code": "malformed_response"}
            if not isinstance(body, dict):
                return {"state": UNKNOWN, "error_code": "malformed_response"}
            # Any successful describe is deliberately retained, including unusual empty arrays.
            return {"state": EXISTS}
        match = _ERROR_CODE_RE.search(err.strip())
        code = match.group(1) if match else ""
        if match and match.group(2) == _OPERATIONS[kind] and code in NOTFOUND_CODES[kind]:
            return {"state": NOTFOUND, "error_code": code}
        return {"state": UNKNOWN, "error_code": code or "unclassified_error"}

    # ------------------------------------------------------------------ 호출
    def _call(self, args: list, *, role_arn: str | None = None):
        if role_arn:
            raise ApiError("identity_unresolved", "role mapping without verified session is forbidden")
        self.calls += 1
        argv = [self._aws, "--cli-connect-timeout", str(self._timeout),
                "--cli-read-timeout", str(self._timeout)] + list(args)
        return self._runner(argv, timeout=self._timeout)



def _probe_argv(kind: str, db_identity: str, region: str) -> list | None:
    if kind == "rds_cluster":
        return ["rds", "describe-db-clusters", "--db-cluster-identifier", db_identity,
                "--region", region, "--output", "json", "--no-cli-pager"]
    if kind == "rds_instance":
        return ["rds", "describe-db-instances", "--db-instance-identifier", db_identity,
                "--region", region, "--output", "json", "--no-cli-pager"]
    if kind == "elasticache_replication_group":
        return ["elasticache", "describe-replication-groups", "--replication-group-id", db_identity,
                "--region", region, "--output", "json", "--no-cli-pager"]
    if kind == "elasticache_cluster":
        return ["elasticache", "describe-cache-clusters", "--cache-cluster-id", db_identity,
                "--region", region, "--output", "json", "--no-cli-pager"]
    if kind == "dynamodb_table":
        return ["dynamodb", "describe-table", "--table-name", db_identity,
                "--region", region, "--output", "json", "--no-cli-pager"]
    return None
