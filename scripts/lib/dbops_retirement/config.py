"""환경변수 → 설정. import 시점이 아니라 ``load()`` 에서 읽고 fail closed 로 검증한다.

기본값은 **보고 전용**이다. 삭제는 ``DBOPS_RETIREMENT_ENABLED=true`` 와 ``--apply`` 가 모두
있어야 하고, 그때도 공유 DynamoDB 리스를 실제로 잡아야 한다.
"""
from __future__ import annotations

import os

from . import identity as ident
from .errors import RetirementError

MIN_PYTHON = (3, 7)

NUMERIC = {
    # (default, low, high)
    "DBOPS_RETIREMENT_GRACE_SECONDS": (3600, 900, 86400),
    "DBOPS_RETIREMENT_DELETE_RETRIES": (3, 1, 10),
    "DBOPS_RETIREMENT_LEASE_SECONDS": (900, 300, 3600),
}

TRUE_VALUES = ("true", "1", "yes", "on")


class Config(object):
    __slots__ = ("enabled", "namespace", "grace_seconds", "delete_retries", "lease_seconds",
                 "operator", "coordination", "state_table", "lease_region", "runtime_path",
                 "notes")

    def as_dict(self) -> dict:
        return dict((name, getattr(self, name)) for name in self.__slots__)


def _int(env: dict, name: str) -> int:
    default, low, high = NUMERIC[name]
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise RetirementError("coordination_unconfigured", f"{name} must be an integer") from None
    if not (low <= value <= high):
        raise RetirementError("coordination_unconfigured",
                              f"{name} must be within {low}..{high}")
    return value


def load(env: dict = None) -> Config:
    env = dict(os.environ if env is None else env)
    config = Config()
    config.notes = []
    config.enabled = str(env.get("DBOPS_RETIREMENT_ENABLED") or "").strip().lower() in TRUE_VALUES
    namespace = str(env.get("DBOPS_RETIREMENT_NAMESPACE")
                    or env.get("NAMESPACE") or "db-monitoring").strip()
    if not ident.DNS1123_LABEL.fullmatch(namespace) or namespace in ident.DENIED_NAMESPACES:
        raise RetirementError("coordination_unconfigured",
                              "DBOPS_RETIREMENT_NAMESPACE must be a dedicated monitoring namespace")
    config.namespace = namespace
    config.grace_seconds = _int(env, "DBOPS_RETIREMENT_GRACE_SECONDS")
    config.delete_retries = _int(env, "DBOPS_RETIREMENT_DELETE_RETRIES")
    config.lease_seconds = _int(env, "DBOPS_RETIREMENT_LEASE_SECONDS")
    config.operator = str(env.get("DBOPS_RETIREMENT_OPERATOR")
                          or "auto-discovery-cronjob").strip() or "auto-discovery-cronjob"
    config.runtime_path = str(env.get("DBOPS_RETIREMENT_RUNTIME")
                              or "/opt/dbops-retirement/retirement-runtime.pyz").strip()

    coordination = str(env.get("DBOPS_RECOVERY_COORDINATION") or "").strip().lower()
    config.coordination = coordination
    config.state_table = str(env.get("DBOPS_RECOVERY_STATE_TABLE") or "").strip()
    config.lease_region = str(env.get("DBOPS_RECOVERY_REGION") or "").strip()
    return config


def require_write_coordination(config: Config) -> None:
    """쓰기(마커 기록/삭제) 전에 호출한다. 공유 리스 구성이 없으면 **아무것도 쓰지 않는다**.

    '복구가 배포돼 있지 않다' 는 선언만으로 우회하는 경로는 없다. 선언은 증명이 아니고,
    나중에 복구를 켜면 그 선언이 조용히 거짓이 되기 때문이다.
    """
    if config.coordination != ident.COORDINATION_DDB:
        raise RetirementError(
            "coordination_unconfigured",
            "DBOPS_RECOVERY_COORDINATION must be 'dynamodb' and point at the same state table as "
            "platform-resilience; there is no bypass value. Report-only reads still work.")
    if not config.state_table:
        raise RetirementError("coordination_unconfigured",
                              "DBOPS_RECOVERY_STATE_TABLE is required (same table as the "
                              "platform-resilience STATE_TABLE)")
    if not ident.REGION_RE.fullmatch(config.lease_region):
        raise RetirementError("coordination_unconfigured",
                              "DBOPS_RECOVERY_REGION must be the AWS region of that table")
