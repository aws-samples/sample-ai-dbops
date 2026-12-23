"""Explicit create/update contract. Save locally, publish only the approved artifacts."""
from copy import deepcopy
from . import targets

FIELDS = {"id", "engine", "host", "port", "database", "service_name", "username", "grade",
          "secret", "secret_name", "tls", "namespace", "labels", "topology_key", "reason"}
# Valkey 시크릿 JSON 에서 auth_token 값을 읽어 올 필드 이름(자격 증명 값이 아니다).
_VALKEY_AUTH_JSON_FIELD = "password"


def catalog(repo):
    value = targets.catalog(repo)
    return {key: value[key] for key in ("engines", "grades", "namespace", "registry_relpath",
            "custom_metrics", "notes", "tls_prerequisites")}


def plan(repo, payload):
    if not isinstance(payload, dict) or set(payload) != {"operation", "target"}:
        raise ValueError("등록 방식과 대상 설정만 지정하세요.")
    operation = payload["operation"]
    if operation not in ("create", "update"):
        raise ValueError("신규 등록 또는 기존 대상 변경을 선택하세요.")
    target = payload["target"]
    if not isinstance(target, dict) or set(target) - FIELDS:
        raise ValueError("허용되지 않은 대상 필드입니다. 비밀번호 대신 기존 Secret 참조만 사용하세요.")
    if not isinstance(target.get("id"), str):
        raise ValueError("대상 ID가 필요합니다.")
    for field, allowed in (("secret", {"name", "keys", "absent_ack"}), ("tls", {"mode", "insecure_ack", "enforced_by"})):
        value=target.get(field)
        if value is not None and not isinstance(value, dict):
            raise ValueError("Secret/TLS는 참조와 설정 객체로 입력하세요.")
        if isinstance(value, dict) and set(value)-allowed:
            raise ValueError("허용되지 않은 Secret/TLS 필드입니다.")
    namespace_default=catalog(repo)["namespace"]
    if target.get("namespace", namespace_default) != namespace_default:
        raise ValueError("등록은 이 저장소의 모니터링 네임스페이스만 지원합니다.")
    identifier = target["id"]
    if identifier != identifier.strip():
        raise ValueError("대상 ID 앞뒤에 공백을 넣을 수 없습니다.")
    existing = next((r for r in targets.list_targets(repo) if r["id"] == identifier), None)
    if operation == "create" and existing:
        raise ValueError("이미 등록된 ID입니다. 기존 대상 변경을 사용하세요.")
    if operation == "update" and not existing:
        raise ValueError("변경할 수동 등록 대상이 없습니다. 목록을 새로 읽어 주세요.")
    before = targets.rollback_payload(repo, identifier)["target"] if existing else None
    if before:
        if target.get("engine") != before["engine"]:
            raise ValueError("기존 대상의 엔진은 변경할 수 없습니다. 다른 ID로 등록하세요.")
        namespace = targets.validate_target(repo, before)["namespace"]
        if target.get("namespace", namespace) != namespace:
            raise ValueError("기존 대상의 네임스페이스를 변경할 수 없습니다.")
        # Preserve advanced options not exposed by the simple form.
        submitted=deepcopy(target)
        target = {**deepcopy(before), **submitted}
        for field in ("secret", "tls"):
            patch=submitted.get(field)
            if isinstance(patch, dict):
                merged={**deepcopy(before.get(field, {})), **patch}
                if field=="secret" and isinstance(patch.get("keys"),dict):
                    merged["keys"]={**before.get("secret",{}).get("keys",{}), **patch["keys"]}
                if field=="tls" and patch.get("mode", before.get("tls",{}).get("mode")) != before.get("tls",{}).get("mode"):
                    # Acknowledgement of a different transport must never carry forward silently.
                    merged["insecure_ack"]=patch.get("insecure_ack", "")
                    if "enforced_by" not in patch:merged.pop("enforced_by",None)
                target[field]=merged
        if "secret_name" in payload["target"]:
            target["secret"] = {**target.get("secret", {}), "name": target.pop("secret_name")}
    if operation == "create" and target.get("engine") == "valkey":
        target = deepcopy(target)
        secret = dict(target.get("secret") or {})
        secret["keys"] = {"auth_token": _VALKEY_AUTH_JSON_FIELD, **(secret.get("keys") or {})}
        target["secret"] = secret
    raw = targets.plan_register(repo, target)
    if not raw.get("applyable"):
        messages = [r.get("message", "검증 실패") for r in raw.get("refusals", [])]
        raise ValueError("등록 검증 거부: " + "; ".join(messages)[:800])
    normalized = raw["target"]
    if normalized["engine"] in ("redis", "valkey"):
        if not normalized["secret"].get("name"):
            raise ValueError("Redis/Valkey는 noauth도 기존 Secret 참조가 필요합니다. Secret 값은 입력하지 마세요.")
        if normalized["tls"]["mode"] == "plaintext":
            raise ValueError("콘솔 Redis/Valkey 등록에는 TLS가 필요합니다.")
    files = targets.file_plans(raw)
    warnings = [c["detail"] for c in raw["checks"] if not c["ok"] and c["severity"] == "warning"]
    warnings.insert(0, "기본 Exporter만 등록합니다. 수동 대상의 커스텀 SQL 등급·일일 수집은 현재 자동 연결되지 않습니다.")
    meta = {"operation": operation, "target_id": identifier, "engine": raw["engine"],
            "namespace": raw["namespace"], "live_supported": False, "requires_redeploy": True,
            "warnings": warnings, "checks": raw["checks"], "tls": raw.get("tls"),
            "resources": raw.get("resources", []),
            "notes": ["콘솔은 기존 Secret 참조만 저장합니다. 배포 CLI는 Secret 계약을 내부 검사하며 값은 출력하지 않습니다. 서비스 DB는 변경하지 않습니다.",
                      "설정 저장 후 운영 반영으로 Exporter와 스크레이프 설정을 게시합니다. 실제 up·TLS 확인은 별도입니다.",
                      "같은 대상의 감시 제외 설정은 등록 변경으로 해제되지 않습니다."]}
    previous = {"operation": "update", "target": before} if before else None
    from . import target_publication
    return files, previous, target_publication.attach(repo, payload, files, meta, raw)
