"""JSON 설정 로드와 **엄격한** 오프라인 검증. AWS/kubectl 을 전혀 호출하지 않는다.

엄격함의 이유: 오타 난 키가 조용히 기본값으로 떨어지면 운영자가 '설정했다고 믿는 값' 과
실제 적용값이 갈라진다. 그래서 모르는 키는 기본값이 아니라 거부다.
"""
from __future__ import annotations

import json

from . import identity as ident
from .errors import ConfigError

FIELDS = ("enabled", "cluster_name", "nodegroup_name", "region", "account_id",
          "min_nodes", "desired_nodes", "max_nodes", "image_tag", "namespace")

MIN_NODES_FLOOR = 3
MAX_NODES_CEILING = 100

FLOATING_TAGS = ("latest", "stable", "main", "master", "edge", "dev", "nightly")


def load(path: str) -> dict:
    """파일 → 검증된 dict. 경로/인코딩/문법 오류는 전부 config_invalid 다."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except FileNotFoundError:
        raise ConfigError("config file not found: {0}".format(path)) from None
    except OSError as exc:
        raise ConfigError("config file unreadable: {0}".format(exc.strerror or "os error")) from None
    except UnicodeDecodeError:
        raise ConfigError("config file is not valid UTF-8") from None
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ConfigError("config is not valid JSON: {0}".format(exc)) from None
    return validate(body)


def _require_bool(body: dict, key: str) -> bool:
    value = body[key]
    # JSON 에서 true/false 가 아닌 값은 받지 않는다. bool 이 아닌 0/1/"true" 는 거부다.
    if type(value) is not bool:
        raise ConfigError("{0} must be a JSON boolean, got {1}".format(key, type(value).__name__))
    return value


def _require_int(body: dict, key: str) -> int:
    value = body[key]
    # bool 은 int 의 서브클래스다 — 명시적으로 배제한다.
    if type(value) is not int:
        raise ConfigError("{0} must be a JSON integer, got {1}".format(key, type(value).__name__))
    return value


def _require_str(body: dict, key: str) -> str:
    value = body[key]
    if not isinstance(value, str):
        raise ConfigError("{0} must be a string, got {1}".format(key, type(value).__name__))
    return value


def validate(body) -> dict:
    """계약 위반이면 ConfigError, 통과하면 정규화된 dict 를 돌려준다."""
    if not isinstance(body, dict):
        raise ConfigError("config must be a JSON object")
    unknown = sorted(set(body) - set(FIELDS))
    if unknown:
        raise ConfigError("unknown config keys are rejected rather than ignored: "
                          + ", ".join(unknown))
    missing = [key for key in FIELDS if key not in body]
    if missing:
        raise ConfigError("missing required config keys: " + ", ".join(missing))

    enabled = _require_bool(body, "enabled")

    cluster_name = _require_str(body, "cluster_name").strip()
    if not ident.CLUSTER_NAME_RE.fullmatch(cluster_name):
        raise ConfigError("cluster_name is not a valid EKS cluster name")

    nodegroup_name = _require_str(body, "nodegroup_name").strip()
    if not ident.NODEGROUP_NAME_RE.fullmatch(nodegroup_name):
        raise ConfigError("nodegroup_name is not a valid EKS nodegroup name")

    region = _require_str(body, "region").strip()
    if not ident.REGION_RE.fullmatch(region):
        raise ConfigError("region is not a valid AWS region code")

    account_id = _require_str(body, "account_id").strip()
    # 빈 값은 '라이브 단계에서 STS 로 확인' 을 의미한다. 오프라인에서는 공백만 허용한다.
    if account_id and not ident.ACCOUNT_ID_RE.fullmatch(account_id):
        raise ConfigError("account_id must be empty or a 12-digit AWS account id")

    min_nodes = _require_int(body, "min_nodes")
    desired_nodes = _require_int(body, "desired_nodes")
    max_nodes = _require_int(body, "max_nodes")
    if min_nodes < MIN_NODES_FLOOR:
        raise ConfigError("min_nodes must be at least {0}".format(MIN_NODES_FLOOR))
    if not (min_nodes <= desired_nodes <= max_nodes):
        raise ConfigError("min_nodes <= desired_nodes <= max_nodes is required, got "
                          "{0}/{1}/{2}".format(min_nodes, desired_nodes, max_nodes))
    if max_nodes > MAX_NODES_CEILING:
        raise ConfigError("max_nodes must not exceed {0}".format(MAX_NODES_CEILING))

    image_tag = _require_str(body, "image_tag").strip()
    if image_tag.lower() in FLOATING_TAGS:
        raise ConfigError("image_tag must be pinned, not the floating tag "
                          "{0!r}".format(image_tag))
    if not ident.IMAGE_TAG_RE.fullmatch(image_tag):
        raise ConfigError("image_tag must be exactly v<major>.<minor>.<patch>, "
                          "got {0!r}".format(image_tag))

    namespace = _require_str(body, "namespace").strip()
    if not ident.DNS1123_LABEL.fullmatch(namespace):
        raise ConfigError("namespace must be a DNS-1123 label")

    return {"enabled": enabled, "cluster_name": cluster_name,
            "nodegroup_name": nodegroup_name, "region": region,
            "account_id": account_id, "min_nodes": min_nodes,
            "desired_nodes": desired_nodes, "max_nodes": max_nodes,
            "image_tag": image_tag, "namespace": namespace}
