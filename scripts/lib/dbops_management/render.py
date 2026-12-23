"""RENDER_* 토큰 치환기. 기존 deploy-daily.sh 렌더러와 같은 규칙을 따른다.

규칙(이유: 값에 YAML·셸 메타문자가 섞여도 주입이 되지 않게):
  - 문자열 '전체' 가 토큰과 정확히 일치할 때만 치환한다(부분 치환 없음)
  - 치환 후 RENDER_ 로 시작하는 문자열이 하나라도 남으면 실패한다
  - envsubst/sed/셸 확장을 쓰지 않는다
"""
import json

from .errors import DeployError

PREFIX = "RENDER_"


def _health_value(value):
    """플랫폼 상태 화면 전용 값. 자리표시자(DEFERRED)는 빈 문자열로 내린다.

    기존 RENDER_REGION/RENDER_AMP_WORKSPACE_ID 는 설치 경로의 자리표시자 검증 대상이라
    그대로 두고, health env 에만 별도 토큰을 쓴다. 빈 값이면 콘솔은 --health-* 없이
    기동하고 UI 는 상태를 unavailable 로 표시한다(추측한 리전/워크스페이스/클러스터로
    조회하는 쪽이 더 위험하다).
    """
    from .config import DEFERRED

    text = str(value or "").strip()
    return "" if text == DEFERRED else text


def health_workspace_id(config):
    """상태 화면이 쓸 워크스페이스 ID. 진단이 eks 를 고르면 비운다.

    상태 조회와 진단이 서로 다른 저장소를 보면 같은 화면의 두 숫자가 다른 출처가 된다.
    선택은 하나만 둔다(둘 다 지정하면 콘솔이 기동을 멈춘다 — server.py 가 거부).
    """
    if config.metrics_backend == "eks":
        return ""
    return config["amp_workspace_id"]


def _amp_token(config, field):
    """AMP 토큰. eks 선택에서는 비운다 — 쓰지 않는 주소를 매니페스트에 심지 않는다."""
    if config.metrics_backend == "eks":
        return ""
    return config.amp_query_url if field == "query_url" else config["amp_workspace_id"]


def _health_prometheus(config, field):
    """상태 화면용 클러스터 내 Prometheus 값. managed 선택이면 빈 문자열이다."""
    prometheus = config.prometheus
    if prometheus is None:
        return ""
    return str(prometheus[field])


def substitute(node, mapping):
    if isinstance(node, dict):
        return {key: substitute(value, mapping) for key, value in node.items()}
    if isinstance(node, list):
        return [substitute(item, mapping) for item in node]
    if isinstance(node, str) and node.startswith(PREFIX):
        if node not in mapping:
            raise DeployError("unknown_token", "매니페스트에 알 수 없는 토큰이 있습니다: " + node, "render.tokens() 에 값을 추가하거나 매니페스트를 고치세요.")
        return mapping[node]
    return node


def assert_no_tokens(node, where):
    if isinstance(node, dict):
        for value in node.values():
            assert_no_tokens(value, where)
    elif isinstance(node, list):
        for item in node:
            assert_no_tokens(item, where)
    elif isinstance(node, str) and node.startswith(PREFIX):
        raise DeployError("token_left", where + " 에 치환되지 않은 토큰이 남았습니다: " + node, "배포를 중단했습니다. 설정값 누락을 확인하세요.")


def tokens(config, image, bundle_hash, config_hash, diagnosis_json, deploy_metadata_json):
    """매니페스트 토큰 값. 모두 검증된 설정에서만 나온다."""
    return {
        "RENDER_NAMESPACE": config["namespace"],
        "RENDER_SERVICE_ACCOUNT": config["service_account"],
        "RENDER_ROLE_ARN": config["role_arn"],
        "RENDER_IMAGE": image,
        "RENDER_STORAGE_CLASS": config["storage_class"],
        "RENDER_STATE_STORAGE": config["state_storage"],
        "RENDER_CONFIG_HASH": config_hash,
        "RENDER_BUNDLE_HASH": bundle_hash,
        "RENDER_AMP_QUERY_URL": _amp_token(config, "query_url"),
        "RENDER_AMP_WORKSPACE_ID": _amp_token(config, "workspace_id"),
        "RENDER_REGION": config["region"],
        "RENDER_MODEL_ID": str(config["manual_ai"].get("model_id") or ""),
        "RENDER_MANUAL_AI_ENABLED": "true" if config.manual_ai_enabled else "false",
        "RENDER_ENVIRONMENT": config.ownership_tags["dbops.aws/environment"],
        "RENDER_COMPONENT": config.ownership_tags["dbops.aws/component"],
        "RENDER_EXECUTION_REGION": config.execution_region if config.execution_history_enabled else "",
        "RENDER_APPROVAL_TABLE": config.approval_table if config.execution_history_enabled else "",
        "RENDER_JOURNAL_LOG_GROUP": config.journal_log_group if config.execution_history_enabled else "",
        "RENDER_HEALTH_REGION": _health_value(config["region"]),
        "RENDER_HEALTH_WORKSPACE_ID": _health_value(health_workspace_id(config)),
        "RENDER_HEALTH_CLUSTER_NAME": _health_value(config["eks_cluster_name"]),
        "RENDER_HEALTH_PROMETHEUS_NAMESPACE": _health_prometheus(config, "namespace"),
        "RENDER_HEALTH_PROMETHEUS_SERVICE": _health_prometheus(config, "service"),
        "RENDER_HEALTH_PROMETHEUS_PORT": _health_prometheus(config, "port"),
        "RENDER_DIAGNOSIS_JSON": diagnosis_json,
        "RENDER_DEPLOY_METADATA": deploy_metadata_json,
    }


def render_documents(documents, mapping, where):
    rendered = [substitute(document, mapping) for document in documents if document is not None]
    for document in rendered:
        assert_no_tokens(document, where)
    return rendered


def diagnosis_document(config):
    """/state/diagnosis.json 내용. 진단 백엔드 계약에 맞춘 'flat 키 전용' 문서다.

    필수: account_id, region, amp_workspace_id, model_id, targets(id/engine/labels)
    대상별 선택: cloudwatch_db_instance_identifier(명시된 경우만 전달)
    선택 블록: fleet.inventory [{id, engine}] (검증 후 그대로 전달, 설치기가 만들지 않음)
    선택: schema_version(1), label_allowlist, config.DIAGNOSIS_OPTIONAL 의 노브
    백엔드가 그 외 키를 전부 거부하므로 managed_by·manual_ai_enabled·중첩 amp/model 을 넣지 않는다.
    (배포 도구의 메타데이터는 ConfigMap 의 별도 키 deploy-metadata.json 에 둔다.)

    label_allowlist 는 사용자가 적지 않으면 targets 에서 자동 생성한다 — 백엔드는
    targets 의 모든 레이블 이름·값이 allowlist 에 있어야만 기동한다.
    freshness_seconds/verify_account 는 기본값을 명시적으로 기록한다(백엔드 기본값과 동일).
    """
    from .config import DIAGNOSIS_APPLIED_DEFAULTS, DIAGNOSIS_OPTIONAL, diagnosis_label_allowlist
    from .errors import DeployError

    if not config.manual_ai_enabled:
        raise DeployError(
            "diagnosis_disabled",
            "manual_ai.enabled=false 이므로 diagnosis.json 을 만들지 않습니다.",
            "모델을 지정하면 진단 설정이 생성됩니다. 의도적 비활성이면 --allow-no-model 로 'UI 만 배포' 를 명시하세요.",
        )
    source = dict(config["diagnosis"])
    targets = []
    for target in source.get("targets") or []:
        entry = {"id": target["id"], "engine": target["engine"], "labels": dict(target["labels"])}
        # CloudWatch 차원은 '명시된 경우에만' 전달한다 — 없으면 백엔드에서 unknown 으로 남는다
        # (AMP 라벨 db_instance 를 RDS DBInstanceIdentifier 로 가정하지 않는다).
        identifier = target.get("cloudwatch_db_instance_identifier")
        if identifier:
            entry["cloudwatch_db_instance_identifier"] = identifier
        targets.append(entry)
    document = {
        "schema_version": 1,
        "account_id": config["account_id"],
        "region": config["region"],
        "model_id": config["manual_ai"]["model_id"],
        "targets": targets,
        "label_allowlist": diagnosis_label_allowlist(source),
    }
    # 지표(증거) 백엔드. managed 면 기존과 똑같이 amp_workspace_id 만 싣고 metrics_backend 는
    # 쓰지 않는다(기존 설치의 diagnosis.json 바이트가 바뀌지 않는다). eks 면 워크스페이스 ID
    # 대신 클러스터 내 Prometheus 주소 조각을 싣는다 — 백엔드가 두 키의 공존을 거부한다.
    prometheus = config.prometheus
    if prometheus is None:
        document["amp_workspace_id"] = config["amp_workspace_id"]
    else:
        document["metrics_backend"] = "eks"
        document["prometheus_namespace"] = prometheus["namespace"]
        document["prometheus_service"] = prometheus["service"]
        document["prometheus_port"] = prometheus["port"]
    for key, value in DIAGNOSIS_APPLIED_DEFAULTS.items():
        document[key] = source.get(key, value)
    for key in DIAGNOSIS_OPTIONAL:
        if key in source and key not in document:
            document[key] = source[key]
    return document


def diagnosis_json(config):
    return json.dumps(diagnosis_document(config), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def deploy_metadata_json(config, bundle, image):
    """status 가 읽는 배포 메타데이터. '무엇이 빠졌는지' 를 클러스터에 남긴다."""
    from .bundle import DIAGNOSIS_REL

    document = {
        "managed_by": "dbops-management-deploy",
        "edition": config["edition"],
        "bundle_hash": bundle.hash,
        "bundle_file_count": len(bundle.entries),
        "diagnosis_backend_present": bundle.has(DIAGNOSIS_REL),
        "diagnosis_backend_path": DIAGNOSIS_REL,
        "image": image,
        "manual_ai_enabled": config.manual_ai_enabled,
        "manual_ai_disabled_reason": config["manual_ai"].get("disabled_reason") if not config.manual_ai_enabled else None,
        "execution_history_enabled": config.execution_history_enabled,
        "execution_region": config.execution_region if config.execution_history_enabled else "",
        "journal_log_group": config.journal_log_group if config.execution_history_enabled else "",
        "eks_cluster_name": config["eks_cluster_name"],
    }
    # managed 는 기존 바이트를 유지하고(키 집합 동일), eks 는 AMP 필드를 싣지 않는다 —
    # status 가 '쓰지 않는 워크스페이스' 를 배포 사실로 보고하지 않게 한다.
    if config.metrics_backend == "eks":
        document["metrics_backend"] = "eks"
        document["prometheus_endpoint"] = config.diagnosis_query_endpoint
    else:
        document["amp_workspace_id"] = config["amp_workspace_id"]
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
