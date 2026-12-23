"""retirement marker 문서 — 생성/파싱/검증. 순수 함수이며 K8s 접근은 kube.py 가 한다.

marker 는 **ConfigMap 하나**이고 모든 값은 문자열이다(ConfigMap 에 타입이 없다).
삭제보다 **먼저** 기록되는 tombstone 이므로, 중간에 죽어도 다음 실행이 같은 결론에 도달한다.
"""
from __future__ import annotations

import json

from . import identity as ident
from .errors import RetirementError

REQUIRED_KEYS = ("schema_version", "state", "source", "namespace", "deployment",
                 "deployment_uid", "engine", "db_identity", "requested_by", "requested_at",
                 "reason", "coordination")
OPTIONAL_KEYS = ("target_id", "target_key", "account_id", "region",
                 "probe_notfound_first_at", "probe_notfound_second_at", "retired_at",
                 "deleted_resources", "delete_attempts", "cleanup_inventory")
ALL_KEYS = REQUIRED_KEYS + OPTIONAL_KEYS


def build(*, source: str, state: str, namespace: str, deployment: str, deployment_uid: str,
          engine: str, db_identity: str, requested_by: str, requested_at: str, reason: str,
          coordination: str, target_id: str = "", target_key: str = "", account_id: str = "",
          region: str = "", probe_notfound_first_at: str = "",
          probe_notfound_second_at: str = "", retired_at: str = "",
          deleted_resources: list | None = None, delete_attempts: int = 0,
          cleanup_inventory: dict | None = None) -> dict:
    """marker data 를 만든다. 값 검증은 여기서 끝낸다(쓰기 경로가 또 믿지 않는다)."""
    if source not in ident.SOURCES:
        raise RetirementError("invalid_marker", f"unknown source {source!r}")
    if state not in ident.MARKER_STATES:
        raise RetirementError("invalid_marker", f"unknown state {state!r}")
    if coordination not in ident.COORDINATIONS:
        raise RetirementError("invalid_marker", f"unknown coordination {coordination!r}")
    if not ident.DNS1123_LABEL.fullmatch(namespace or ""):
        raise RetirementError("invalid_marker", "namespace must be a DNS-1123 label")
    if not ident.DNS1123_SUBDOMAIN.fullmatch(deployment or ""):
        raise RetirementError("invalid_marker", "deployment must be a DNS-1123 subdomain")
    if not ident.UID_RE.fullmatch(deployment_uid or ""):
        raise RetirementError("invalid_marker", "deployment_uid must be a Kubernetes UID")
    if not ident.RFC3339_RE.fullmatch(requested_at or ""):
        raise RetirementError("invalid_marker", "requested_at must be RFC3339 UTC (…Z)")
    if source == ident.SOURCE_AWS:
        if not ident.ACCOUNT_ID_RE.fullmatch(account_id or ""):
            raise RetirementError("invalid_marker", "aws_discovery markers need a 12-digit account_id")
        if not ident.REGION_RE.fullmatch(region or ""):
            raise RetirementError("invalid_marker", "aws_discovery markers need an AWS region")
    if state == ident.STATE_RETIRED and not ident.RFC3339_RE.fullmatch(retired_at or ""):
        raise RetirementError("invalid_marker", "retired markers need retired_at")
    data = {
        "schema_version": ident.SCHEMA_VERSION,
        "state": state,
        "source": source,
        "target_id": target_id or "",
        "target_key": target_key or "",
        "namespace": namespace,
        "deployment": deployment,
        "deployment_uid": deployment_uid,
        "engine": engine or "",
        "db_identity": db_identity or "",
        "account_id": account_id or "",
        "region": region or "",
        "requested_by": requested_by or "",
        "requested_at": requested_at,
        "reason": reason or "",
        "coordination": coordination,
        "probe_notfound_first_at": probe_notfound_first_at or "",
        "probe_notfound_second_at": probe_notfound_second_at or "",
        "retired_at": retired_at or "",
        "deleted_resources": json.dumps(sorted(
            [{"kind": item["kind"], "name": item["name"]} for item in (deleted_resources or [])],
            key=lambda row: (row["kind"], row["name"])), ensure_ascii=False, sort_keys=True),
        "delete_attempts": str(int(delete_attempts)),
        "cleanup_inventory": json.dumps(cleanup_inventory or {}, sort_keys=True),
    }
    return data


def manifest(data: dict) -> dict:
    """marker ConfigMap 매니페스트. 이름은 identity 에서만 계산한다."""
    name = ident.marker_name(data["namespace"], data["deployment"])
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": name, "namespace": data["namespace"],
                         "labels": ident.marker_labels(source=data["source"], state=data["state"],
                                                       target_id=data.get("target_id") or "")},
            "data": dict(data)}


def parse(configmap: dict) -> dict:
    """살아있는 ConfigMap → 검증된 marker. 알 수 없는 형태는 fail closed 로 거부한다."""
    if not isinstance(configmap, dict):
        raise RetirementError("invalid_marker", "the marker object is not a JSON object")
    meta = configmap.get("metadata") or {}
    data = configmap.get("data") or {}
    if not isinstance(data, dict):
        raise RetirementError("invalid_marker", "marker data is not a map")
    name = meta.get("name") or ""
    if not ident.is_marker_name(name):
        raise RetirementError("invalid_marker", f"{name!r} is not a retirement marker name")
    missing = [key for key in REQUIRED_KEYS if not str(data.get(key) or "").strip()]
    if missing:
        raise RetirementError("invalid_marker", "marker is missing required keys: "
                                                + ",".join(sorted(missing)))
    if data["schema_version"] != ident.SCHEMA_VERSION:
        raise RetirementError("invalid_marker", f"unsupported schema_version {data['schema_version']!r}")
    if data["state"] not in ident.MARKER_STATES:
        raise RetirementError("invalid_marker", f"unknown state {data['state']!r}")
    if data["source"] not in ident.SOURCES:
        raise RetirementError("invalid_marker", f"unknown source {data['source']!r}")
    # coordination 은 '이 쓰기가 공유 리스를 들고 있었다' 는 주장이다. 모르는 값이 통과하면
    # 바로 그 안전 주장이 fail-open 이 된다 → build() 와 같은 멤버십 검사를 여기서도 한다.
    if data["coordination"] not in ident.COORDINATIONS:
        raise RetirementError("invalid_marker",
                              f"unknown coordination {data['coordination']!r}")
    # 손으로 쓴 marker 가 'deployment_uid: n/a' 같은 값으로 통과하면 UID 선행조건이 무의미해진다.
    # build() 의 형식 검사를 읽기 경로에서도 **다시** 적용한다(위조/수기 수정 방어).
    if not ident.UID_RE.fullmatch(str(data.get("deployment_uid") or "")):
        raise RetirementError("invalid_marker", "deployment_uid is not a Kubernetes UID")
    if not ident.RFC3339_RE.fullmatch(str(data.get("requested_at") or "")):
        raise RetirementError("invalid_marker", "requested_at is not RFC3339 UTC")
    if data["source"] == ident.SOURCE_AWS:
        if not ident.ACCOUNT_ID_RE.fullmatch(str(data.get("account_id") or "")):
            raise RetirementError("invalid_marker", "aws marker has no 12-digit account_id")
        if not ident.REGION_RE.fullmatch(str(data.get("region") or "")):
            raise RetirementError("invalid_marker", "aws marker has no usable region")
    if data["state"] == ident.STATE_RETIRED and \
            not ident.RFC3339_RE.fullmatch(str(data.get("retired_at") or "")):
        raise RetirementError("invalid_marker", "a retired marker needs a valid retired_at")
    # 이름 해시 충돌/오배치 탐지: 이름은 namespace/deployment 로부터 결정적이다.
    expected = ident.marker_name(data["namespace"], data["deployment"])
    if expected != name:
        raise RetirementError("invalid_marker",
                              "marker name does not match its own namespace/deployment")
    if meta.get("namespace") and meta["namespace"] != data["namespace"]:
        raise RetirementError("invalid_marker", "marker namespace disagrees with data.namespace")
    parsed = {key: str(data.get(key) or "") for key in ALL_KEYS}
    parsed["marker_name"] = name
    parsed["resource_version"] = str(meta.get("resourceVersion") or "")
    parsed["uid"] = str(meta.get("uid") or "")
    try:
        parsed["deleted_resources_list"] = json.loads(parsed["deleted_resources"] or "[]")
    except ValueError:
        raise RetirementError("invalid_marker", "deleted_resources is not valid JSON") from None
    if not isinstance(parsed["deleted_resources_list"], list):
        raise RetirementError("invalid_marker", "deleted_resources is not a JSON array")
    for entry in parsed["deleted_resources_list"]:
        # 항목 모양까지 검증한다. 문자열 원소가 통과하면 뒤에서 entry["kind"] 가 TypeError 로
        # 터지고, 그 예외는 '정리 실패' 가 아니라 '배선 버그' 로 보이게 된다.
        if not isinstance(entry, dict) or not isinstance(entry.get("kind"), str) \
                or not isinstance(entry.get("name"), str) \
                or entry["kind"] not in ident.DELETABLE_KINDS:
            raise RetirementError("invalid_marker",
                                  "deleted_resources entries must be {kind,name} with a "
                                  "known kind")
    try:
        parsed["delete_attempts_int"] = int(parsed["delete_attempts"] or "0")
    except ValueError:
        raise RetirementError("invalid_marker", "delete_attempts is not an integer") from None
    parsed["cleanup_inventory_object"] = parse_inventory(parsed["cleanup_inventory"], parsed)
    return parsed


def summary(parsed: dict | None) -> dict | None:
    if parsed is None:
        return None
    return {"name": parsed["marker_name"], "state": parsed["state"], "source": parsed["source"],
            "requested_by": parsed["requested_by"], "requested_at": parsed["requested_at"],
            "retired_at": parsed["retired_at"], "coordination": parsed["coordination"],
            "deployment_uid": parsed["deployment_uid"],
            "probe_notfound_first_at": parsed["probe_notfound_first_at"],
            "probe_notfound_second_at": parsed["probe_notfound_second_at"],
            "delete_attempts": parsed["delete_attempts_int"]}


def parse_inventory(raw, marker):
    """Persist only resource metadata/identity, never Pod specs or credentials."""
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        raise RetirementError("invalid_marker", "invalid cleanup inventory JSON")
    if value == {}:
        return {}
    if not isinstance(value, dict) or value.get("version") != 1:
        raise RetirementError("invalid_marker", "unsupported cleanup inventory")
    resolved = value.get("resolved")
    rows = value.get("resources")
    if not isinstance(resolved, dict) or not isinstance(rows, list) or len(rows) > 500:
        raise RetirementError("invalid_marker", "invalid cleanup inventory shape")
    for key in ("namespace", "deployment", "deployment_uid", "engine", "db_identity", "account_id", "region"):
        if resolved.get(key) != marker.get(key):
            raise RetirementError("invalid_marker", "inventory identity mismatch: " + key)
    for key in ("pod_labels", "labels"):
        if not isinstance(resolved.get(key), dict) or any(not isinstance(k,str) or not isinstance(v,str) for k,v in resolved[key].items()):
            raise RetirementError("invalid_marker", "inventory label map invalid")
    if resolved.get("resource_kind", "") not in ("", "rds_cluster", "rds_instance", "elasticache_replication_group", "elasticache_cluster", "dynamodb_table"):
        raise RetirementError("invalid_marker", "inventory resource kind invalid")
    seen=set()
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") not in ident.DELETABLE_KINDS or not ident.DNS1123_SUBDOMAIN.fullmatch(str(row.get("name") or "")):
            raise RetirementError("invalid_marker", "invalid inventory resource")
        for field in ("kind", "name", "uid", "resource_version", "detail", "outcome"):
            if not isinstance(row.get(field), str):
                raise RetirementError("invalid_marker", "inventory resource field invalid: " + field)
        if row["outcome"] not in ("planned", "already_absent", "preserved", "deleted", "failed", "replaced", "deleting", "deferred"):
            raise RetirementError("invalid_marker", "inventory resource outcome invalid")
        if row["kind"] == "deployments" and (row["name"] != marker["deployment"] or row["uid"] != marker["deployment_uid"]):
            raise RetirementError("invalid_marker", "inventory Deployment generation mismatch")
        key=(row["kind"],row["name"])
        if key in seen:
            raise RetirementError("invalid_marker", "duplicate inventory resource")
        seen.add(key)
        if row.get("action") not in ("delete", "preserve"):
            raise RetirementError("invalid_marker", "invalid inventory action")
        if row["action"] == "delete" and (not ident.UID_RE.fullmatch(str(row.get("uid") or "")) or not str(row.get("resource_version") or "").isdigit()):
            raise RetirementError("invalid_marker", "inventory deletion preconditions missing")
    if ("deployments", marker["deployment"]) not in seen:
        raise RetirementError("invalid_marker", "inventory omits its exporter")
    return value
