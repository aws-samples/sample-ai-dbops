"""
aiops_common.py — AI DBOps Lambda 공통 모듈 (AI-IMPROVE v1)

1) 대상 식별 (build_target_context)
   - 알람/점검 대상 식별자 하나로 클러스터·인스턴스·역할(Writer/Reader)·AZ·엔진·버전·
     클래스·엔드포인트·계정·리전·사용자 태그를 조립한다.
   - RDS(인스턴스/클러스터) → ElastiCache(클러스터/복제그룹) → DynamoDB 순서로 조회.
2) 모델 설정 (load_model_config / validate_bedrock_model_id)
   - 모든 LLM 호출은 Amazon Bedrock 내부에서만 수행한다 (외부 API·키 사용 금지).
   - 모델 ID는 Bedrock 모델 ID / 추론 프로파일 ID / Bedrock ARN 형식만 허용.
3) 교차 판별 (cross_review) — 옵션, 기본 꺼짐
   - 1차 진단(AgentCore Runtime, Claude) → 검토 모델(Bedrock 내 OpenAI 오픈 웨이트)이 독립 검토(라운드 0)
   - 불일치 시 Claude(Bedrock Converse) ↔ 검토 모델 반박·수정 최대 max_rounds 회(1~3, 기본 3)
   - 합의는 verdict 문자열이 아니라 조치 필요 여부·권고 조치의 실질 일치로 판정
   - 합의 실패/검증 불가/모델 실패는 양측 의견을 모두 리포트하고 자동 실행을 금지(승인 대기)
4) 리포트 전달 (publish_report)
   - SNS 리포트 토픽 발행 + DynamoDB 이력 저장 + CloudWatch Logs 기록
"""
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone

import boto3

logger = logging.getLogger()

REGION = os.environ.get("AWS_REGION", "ap-northeast-2")

# ─────────────────────────────────────────────────────────────────────────────
# 2) 모델 설정 — Bedrock 내부 모델만 허용
# ─────────────────────────────────────────────────────────────────────────────
_BEDROCK_MODEL_RE = re.compile(
    r"^(?:(?:global|us|eu|apac|jp|au|ca|us-gov)\.)?"
    r"(?:anthropic|openai|amazon|meta|mistral|cohere|ai21|deepseek|qwen|writer|twelvelabs)"
    r"\.[A-Za-z0-9._:-]+$"
)
_BEDROCK_ARN_RE = re.compile(
    r"^arn:aws(?:-[a-z]+)?:bedrock:[a-z0-9-]+:\d{0,12}:"
    r"(?:foundation-model|inference-profile|application-inference-profile|"
    r"provisioned-model|custom-model|imported-model)/[A-Za-z0-9._:/-]+$"
)

# 교차 판별 설정의 허용 범위 — 조용한 클램프 없이 범위를 벗어나면 기동 실패(fail-closed).
MAX_ROUNDS_RANGE = (1, 3)
MAX_TOKENS_RANGE = (256, 8192)
_GRADE_RE = re.compile(r"^[a-z]+$")
# bedrock-runtime 호출을 AWS 밖(예: 외부 OpenAI 호환 게이트웨이)이나 다른 AWS 서비스 호스트로
# 돌리는 엔드포인트 우회 차단용. 공식 bedrock-runtime 리전 엔드포인트만 허용하고,
# VPC 엔드포인트는 AIOPS_BEDROCK_ENDPOINT_ALLOWLIST 에 명시된 호스트만 허용한다.
_ENDPOINT_ENV_KEYS = ("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "AWS_ENDPOINT_URL_BEDROCK", "AWS_ENDPOINT_URL")
_ENDPOINT_ALLOWLIST_ENV = "AIOPS_BEDROCK_ENDPOINT_ALLOWLIST"
_BEDROCK_RUNTIME_HOST_RE = re.compile(
    r"^bedrock-runtime(?:-fips)?\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?$")
# 원격 AgentCore Runtime 이 '실제 사용 중인 1차 모델'을 선언해야 하는 환경변수 이름.
PRIMARY_MODEL_DECLARATION_ENV = "PRIMARY_MODEL_ID"


def validate_bedrock_model_id(model_id: str, purpose: str) -> str:
    """Bedrock 모델 ID/ARN만 허용. 외부 공급자 엔드포인트·URL·키 형태는 거부."""
    mid = (model_id or "").strip()
    if not mid:
        raise ValueError(f"[{purpose}] 모델 ID가 비어 있습니다.")
    if "://" in mid or mid.lower().startswith(("sk-", "http")):
        raise ValueError(f"[{purpose}] 외부 API 형식은 허용되지 않습니다 (Bedrock 전용): {mid}")
    if not (_BEDROCK_MODEL_RE.match(mid) or _BEDROCK_ARN_RE.match(mid)):
        raise ValueError(f"[{purpose}] Bedrock 모델 ID 형식이 아닙니다: {mid}")
    return mid


def _endpoint_allowlist() -> set:
    raw = os.environ.get(_ENDPOINT_ALLOWLIST_ENV, "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def assert_bedrock_endpoint_url(source: str, url: str) -> None:
    """추론 엔드포인트를 검사한다. 오류 메시지에 URL 전문을 남기지 않는다(자격정보 임베드 가능).

    허용 조건: https · 사용자정보/쿼리/프래그먼트 없음 · 경로 없음 ·
    공식 bedrock-runtime 리전 호스트 또는 AIOPS_BEDROCK_ENDPOINT_ALLOWLIST 에 명시된 호스트.
    """
    from urllib.parse import urlsplit
    text = (url or "").strip()
    if not text:
        return
    def reject(reason: str, host: str = "") -> None:
        where = f"{source}" + (f" (host={host})" if host else "")
        raise ValueError(f"{where} — Bedrock 추론 엔드포인트 거부: {reason}. "
                         "공식 bedrock-runtime 리전 엔드포인트(https) 또는 "
                         f"{_ENDPOINT_ALLOWLIST_ENV} 에 명시한 VPC 엔드포인트만 허용합니다.")
    try:
        parts = urlsplit(text)
    except ValueError:
        reject("URL 파싱 실패")
    if parts.scheme != "https":
        reject("https 가 아님(평문 전송 금지)")
    if parts.username or parts.password or "@" in (parts.netloc or ""):
        reject("URL 에 사용자 정보(자격증명) 포함")
    if parts.query or parts.fragment:
        reject("쿼리/프래그먼트 포함")
    if parts.path not in ("", "/"):
        reject("경로 포함")
    host = (parts.hostname or "").lower()
    if not host:
        reject("호스트 없음")
    if parts.port is not None and parts.port != 443:
        reject("443 이외 포트", host)
    if _BEDROCK_RUNTIME_HOST_RE.match(host) or host in _endpoint_allowlist():
        return
    reject("공식 bedrock-runtime 호스트도 아니고 허용 목록에도 없음", host)


def validate_bedrock_endpoint() -> None:
    """모델 ID 가 Bedrock 형식이어도 엔드포인트가 바뀌면 추론이 외부로 나간다 — 선제 차단."""
    for key in _ENDPOINT_ENV_KEYS:
        assert_bedrock_endpoint_url(key, os.environ.get(key) or "")


_TRUE_TOKENS = ("1", "true", "yes", "on")
_FALSE_TOKENS = ("0", "false", "no", "off")


def _env_bool(name: str, default: bool = False) -> bool:
    """알 수 없는 값은 '조용히 기본값'이 아니라 오류 — 오탈자로 기능이 켜지거나 꺼지는 것을 막는다."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    token = raw.strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    raise ValueError(f"{name} 는 true/false 여야 합니다 (받은 값: {raw!r}).")


def _env_int_in_range(name: str, default: int, lo: int, hi: int) -> int:
    """범위를 벗어나면 clamp 하지 않고 거부한다 (설정값과 실제 동작의 불일치 방지)."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    token = raw.strip()
    try:
        value = int(token)
    except ValueError:
        raise ValueError(f"{name} 는 정수여야 합니다 (받은 값: {raw!r}).") from None
    if not (lo <= value <= hi):
        raise ValueError(f"{name} 는 {lo}~{hi} 범위여야 합니다 (받은 값: {value}).")
    return value


def load_model_config() -> dict:
    """환경변수 기반 모델/교차판별 설정 (deploy.sh가 config/model_config.yaml 값을 주입).

    1차 진단 모델 / 논쟁(Claude) 모델 / 독립 검토 모델은 각각 별도 환경변수로 지정한다
    (PRIMARY_MODEL_ID · DEBATE_MODEL_ID · CROSS_REVIEW_MODEL_ID). DEBATE_MODEL_ID 를
    지정하지 않으면 PRIMARY_MODEL_ID 를 따른다.
    """
    validate_bedrock_endpoint()
    primary = os.environ.get("PRIMARY_MODEL_ID", "anthropic.claude-sonnet-4-5-20250929-v1:0")
    cfg = {
        # AgentCore Runtime(Harness)에 지정한 1차 진단 모델 — 리포트 표기·감사용 라벨
        #   (이 값이 원격 Runtime 의 실제 모델을 바꾸지는 않는다. verify_primary_model_configuration 참조)
        "primary_model_id": primary,
        # 교차 판별 논쟁 시 Claude 측 반박 모델 (Bedrock Converse)
        "debate_model_id": os.environ.get("DEBATE_MODEL_ID") or primary,
        # 독립 검토 모델 (Bedrock 내 OpenAI 오픈 웨이트 모델)
        "review_model_id": os.environ.get("CROSS_REVIEW_MODEL_ID", "openai.gpt-oss-120b-1:0"),
        "cross_review_enabled": _env_bool("CROSS_REVIEW_ENABLED", False),
        "max_rounds": _env_int_in_range("CROSS_REVIEW_MAX_ROUNDS", 3, *MAX_ROUNDS_RANGE),
        "grades": [g.strip() for g in os.environ.get("CROSS_REVIEW_GRADES", "gold,silver,bronze").split(",")
                   if g.strip()],
        "max_tokens": _env_int_in_range("CROSS_REVIEW_MAX_TOKENS", 2000, *MAX_TOKENS_RANGE),
    }
    for k, purpose in (("primary_model_id", "primary"), ("debate_model_id", "debate"),
                       ("review_model_id", "review")):
        cfg[k] = validate_bedrock_model_id(cfg[k], purpose)
    if not cfg["grades"]:
        raise ValueError("CROSS_REVIEW_GRADES 가 비어 있습니다.")
    bad = [g for g in cfg["grades"] if not _GRADE_RE.match(g)]
    if bad:
        raise ValueError(f"CROSS_REVIEW_GRADES 형식 오류: {bad}")
    return cfg


def verify_primary_model_configuration(expected: str, remote_environment: dict | None) -> dict:
    """원격 AgentCore Runtime 이 '선언한' 1차 모델과 로컬 설정이 같은지 검사한다.

    한계(중요): AgentCore 제어 플레인은 Runtime 의 환경변수만 노출하고, 컨테이너가 실제
    추론에 사용하는 모델을 노출하지 않는다. Harness 는 이 저장소 밖에서 생성되며 모델은
    생성 시점(--foundation-model 등)에 고정된다. 따라서 이 함수가 반환하는 값은 '선언 일치'
    까지이며, 실제 추론 모델을 증명하지 않는다(actual_selection_verified=False).
    Lambda 가 payload 로 보내는 primary_model_id 는 리포트 표기용 라벨이며 원격 모델을
    바꾸지 않는다.

    status: declared_match | declared_mismatch | undeclared
    """
    env = remote_environment if isinstance(remote_environment, dict) else {}
    declared = (env.get(PRIMARY_MODEL_DECLARATION_ENV) or "").strip()
    result = {
        "configured": expected,
        "declared": declared or None,
        "declaration_env": PRIMARY_MODEL_DECLARATION_ENV,
        "evidence_level": "environment_declaration",
        "actual_selection_verified": False,
        "limitation": ("AgentCore 제어 플레인은 Runtime 환경변수만 노출하므로 컨테이너가 실제 "
                       "사용하는 추론 모델은 확인할 수 없다. 선언값 일치까지만 검증된다."),
    }
    if not declared:
        result["status"] = "undeclared"
        result["message"] = (f"원격 Runtime 에 {PRIMARY_MODEL_DECLARATION_ENV} 환경변수가 없어 1차 모델을 "
                             f"대조할 수 없습니다. 리포트의 모델 표기는 로컬 설정값({expected})일 뿐 "
                             "원격 실제 모델과 일치한다고 볼 수 없습니다. Harness 생성 시 실제 사용 "
                             f"모델을 {PRIMARY_MODEL_DECLARATION_ENV} 로 선언하십시오.")
        return result
    if declared != expected:
        result["status"] = "declared_mismatch"
        result["message"] = (f"원격 Runtime 선언 모델({declared})과 로컬 설정({expected})이 다릅니다 — "
                             "리포트 표기와 실제 진단 모델이 불일치하므로 디스패치를 중단하십시오.")
        return result
    result["status"] = "declared_match"
    result["message"] = f"원격 Runtime 선언 모델과 로컬 설정이 일치합니다({expected}). 실제 추론 모델은 미증명."
    return result


def primary_model_label(expected: str, verification: dict | None = None) -> str:
    """리포트에 모델을 적을 때 검증 수준을 숨기지 않는다."""
    status = (verification or {}).get("status")
    if status == "declared_match":
        return f"{expected} (원격 선언 일치 · 실제 추론 모델 미증명)"
    if status == "declared_mismatch":
        return f"{expected} (⚠️ 원격 선언 {(verification or {}).get('declared')} 와 불일치)"
    if status == "undeclared":
        return f"{expected} (원격 미선언 · 로컬 설정 표기값)"
    return f"{expected} (로컬 설정 표기값 · 원격 대조 없음)"


# ─────────────────────────────────────────────────────────────────────────────
# 1) 대상 식별
# ─────────────────────────────────────────────────────────────────────────────
def _report_tag_filter(tags: dict) -> dict:
    """REPORT_TAG_KEYS: '*'(기본, 전체) 또는 'Service,Owner,Environment' 처럼 표시할 키 목록."""
    keys = os.environ.get("REPORT_TAG_KEYS", "*").strip()
    if keys in ("", "*"):
        return dict(sorted(tags.items()))
    want = [k.strip() for k in keys.split(",") if k.strip()]
    return {k: tags[k] for k in want if k in tags}


def _tags_list_to_dict(tag_list) -> dict:
    return {t.get("Key"): t.get("Value") for t in (tag_list or []) if t.get("Key")}


def _account_id(region: str = None) -> str:
    try:
        return boto3.client("sts", region_name=region or REGION).get_caller_identity()["Account"]
    except Exception:
        return ""


# [AI-FC-04] 조회 예외를 '자원 없음(NotFound)'과 '실제 오류(Throttling/AccessDenied/네트워크 등)'로
#   구분한다. NotFound 계열만 '없음'으로 간주해 다음 서비스 탐색/None 으로 넘기고, 그 외 예외는
#   재전파해 build_target_context 가 lookup_error 로 기록·분석 거부하게 한다(미검증 진행 금지).
_NOT_FOUND_CODES = {
    "DBInstanceNotFound", "DBInstanceNotFoundFault", "DBClusterNotFoundFault",
    "CacheClusterNotFound", "CacheClusterNotFoundFault",
    "ReplicationGroupNotFoundFault", "ResourceNotFoundException", "ResourceNotFoundFault",
    "NotFoundException", "TableNotFoundException",
}


def _is_not_found(exc) -> bool:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code") if hasattr(exc, "response") else None
    if code and code in _NOT_FOUND_CODES:
        return True
    # ClientError 가 아니거나 코드 미상이면, 메시지에 명시적 not found 가 있을 때만 '없음'으로 본다.
    return code is None and ("not found" in str(exc).lower() or "notfound" in str(exc).lower())


def _rds_context(rds, identifier: str):
    inst = clus = None
    try:
        inst = rds.describe_db_instances(DBInstanceIdentifier=identifier)["DBInstances"][0]
    except Exception as e:
        if not _is_not_found(e):
            raise  # Throttling/AccessDenied 등은 상위로 전파(lookup_error)
    if inst is None:
        try:
            clus = rds.describe_db_clusters(DBClusterIdentifier=identifier)["DBClusters"][0]
        except Exception as e:
            if _is_not_found(e):
                return None
            raise
    if inst is not None and inst.get("DBClusterIdentifier"):
        try:
            clus = rds.describe_db_clusters(DBClusterIdentifier=inst["DBClusterIdentifier"])["DBClusters"][0]
        except Exception as e:
            # [AI-FC-04] 인스턴스가 DBClusterIdentifier 를 가진 경우(= Aurora 멤버) 부모 클러스터 조회는
            #   역할(writer/reader) 판정에 필수다. NotFound 가 아니면(Throttling/AccessDenied 등) 삼켜서
            #   standalone 으로 오판하지 말고 재전파 → build_target_context 가 lookup_error 로 분석 거부.
            if _is_not_found(e):
                clus = None
            else:
                raise

    ctx = {"service": "rds", "identifier": identifier,
           "target_type": "instance" if inst else "cluster"}
    tags = {}
    if clus:
        members = []
        for m in clus.get("DBClusterMembers", []):
            mid = m.get("DBInstanceIdentifier")
            info = {"instance": mid, "role": "writer" if m.get("IsClusterWriter") else "reader"}
            try:
                d = rds.describe_db_instances(DBInstanceIdentifier=mid)["DBInstances"][0]
                info.update({"az": d.get("AvailabilityZone"), "class": d.get("DBInstanceClass"),
                             "status": d.get("DBInstanceStatus")})
            except Exception:
                pass
            members.append(info)
        ctx["cluster"] = {
            "id": clus.get("DBClusterIdentifier"),
            "engine": clus.get("Engine"), "engine_version": clus.get("EngineVersion"),
            "writer_endpoint": clus.get("Endpoint"), "reader_endpoint": clus.get("ReaderEndpoint"),
            "port": clus.get("Port"), "status": clus.get("Status"),
            "multi_az": clus.get("MultiAZ"), "members": members,
        }
        tags.update(_tags_list_to_dict(clus.get("TagList")))
    if inst:
        role = "standalone"
        parent_cluster_id = inst.get("DBClusterIdentifier")
        parent_lookup = None
        if clus:
            # [B8-M05] 부모 클러스터 조회는 성공했으나 멤버 목록에 이 인스턴스가 없으면
            #   임의 역할("member")로 단정하지 말고 미확인으로 표시한다(토폴로지 불일치).
            role = next((m["role"] for m in ctx["cluster"]["members"]
                         if m["instance"] == inst["DBInstanceIdentifier"]), None)
            if role is None:
                role, parent_lookup = "member-unverified", "member_not_listed"
        elif parent_cluster_id:
            # [AI-FC-04] DBClusterIdentifier 가 있는데 부모 클러스터 조회가 NotFound 로 비면(위에서 clus=None)
            #   이는 '멤버가 아님(standalone)'이 아니라 '부모를 확인하지 못함'이다. standalone 으로 단정하지
            #   말고 역할 미확인(member-unverified) + 부모 ID + parent_not_found 를 문맥에 남긴다. 분석기는
            #   이 미확인 상태를 보고 역할 의존 판정을 보수적으로 처리한다(허용된 best-effort 토폴로지).
            role = "member-unverified"
            parent_lookup = "parent_not_found"
        elif inst.get("ReadReplicaSourceDBInstanceIdentifier"):
            role = "read-replica"
        ctx["instance"] = {
            "id": inst.get("DBInstanceIdentifier"), "role": role,
            "engine": inst.get("Engine"), "engine_version": inst.get("EngineVersion"),
            "class": inst.get("DBInstanceClass"), "az": inst.get("AvailabilityZone"),
            "endpoint": (inst.get("Endpoint") or {}).get("Address"),
            "port": (inst.get("Endpoint") or {}).get("Port"),
            "status": inst.get("DBInstanceStatus"), "multi_az": inst.get("MultiAZ"),
            "resource_id": inst.get("DbiResourceId"),
            "replica_source": inst.get("ReadReplicaSourceDBInstanceIdentifier"),
            "parent_cluster_id": parent_cluster_id,
            "parent_lookup": parent_lookup,
        }
        tags.update(_tags_list_to_dict(inst.get("TagList")))  # 인스턴스 태그가 우선
    ctx["engine"] = (ctx.get("instance") or ctx.get("cluster") or {}).get("engine")
    ctx["tags"] = tags
    return ctx


def _elasticache_context(ec, identifier: str):
    try:
        cc = ec.describe_cache_clusters(CacheClusterId=identifier, ShowCacheNodeInfo=True)["CacheClusters"][0]
        rg_id = cc.get("ReplicationGroupId")
        ctx = {"service": "elasticache", "identifier": identifier, "target_type": "node",
               "engine": cc.get("Engine"),
               "instance": {"id": identifier, "engine": cc.get("Engine"),
                            "engine_version": cc.get("EngineVersion"), "class": cc.get("CacheNodeType"),
                            "az": cc.get("PreferredAvailabilityZone"), "status": cc.get("CacheClusterStatus")}}
        arn = cc.get("ARN")
    except Exception as e_cc:
        # [AI-FC-04] cache cluster 로 못 찾으면 replication group 으로 재시도. 단 비-NotFound 오류는
        #   RG 조회도 같은 오류일 가능성이 높고, 최종 분류는 아래 except 에서 수행한다.
        try:
            rg = ec.describe_replication_groups(ReplicationGroupId=identifier)["ReplicationGroups"][0]
        except Exception as e_rg:
            if _is_not_found(e_cc) and _is_not_found(e_rg):
                return None  # 둘 다 '없음' → 다음 서비스 탐색/자원 없음
            raise e_rg  # Throttling/AccessDenied 등은 전파(lookup_error)
        rg_id, arn = identifier, rg.get("ARN")
        ctx = {"service": "elasticache", "identifier": identifier, "target_type": "replication_group",
               "engine": rg.get("Engine")}
    if rg_id:
        try:
            rg = ec.describe_replication_groups(ReplicationGroupId=rg_id)["ReplicationGroups"][0]
            members = []
            for ng in rg.get("NodeGroups", []):
                for m in ng.get("NodeGroupMembers", []):
                    members.append({"instance": m.get("CacheClusterId"), "role": m.get("CurrentRole"),
                                    "az": m.get("PreferredAvailabilityZone"), "shard": ng.get("NodeGroupId")})
            pe = (rg.get("NodeGroups") or [{}])[0].get("PrimaryEndpoint") or rg.get("ConfigurationEndpoint") or {}
            ctx["cluster"] = {"id": rg_id, "engine": rg.get("Engine"), "status": rg.get("Status"),
                              "writer_endpoint": pe.get("Address"), "port": pe.get("Port"),
                              "cluster_mode": rg.get("ClusterEnabled"), "multi_az": rg.get("MultiAZ"),
                              "members": members}
            if ctx.get("instance"):
                ctx["instance"]["role"] = next((m["role"] for m in members
                                                if m["instance"] == identifier), None)
            arn = arn or rg.get("ARN")
        except Exception as e:
            # [AI-FC-04] 노드가 ReplicationGroupId 를 가진 경우(= 복제 그룹 멤버) 부모 그룹 조회는
            #   cluster/role 판정에 필수다. NotFound 가 아니면(Throttling/AccessDenied 등) 삼켜서
            #   cluster·role 누락 문맥을 정상처럼 반환하지 말고 재전파 → lookup_error 로 분석 거부.
            if not _is_not_found(e):
                raise
            # [AI-FC-04] NotFound 면 부모 그룹을 확인하지 못한 것 — '단독 노드'로 단정하지 말고 부모 그룹
            #   ID 와 미확인 상태(parent_not_found)를 instance 문맥에 남긴다. role 은 None(미확인)으로 둔다.
            #   RDS Aurora 경로와 동일한 원칙(부모 미확인 ≠ standalone/단독).
            if ctx.get("instance"):
                ctx["instance"]["parent_group_id"] = rg_id
                ctx["instance"]["parent_lookup"] = "parent_not_found"
                ctx["instance"].setdefault("role", None)
    tags = {}
    if arn:
        try:
            tags = _tags_list_to_dict(ec.list_tags_for_resource(ResourceName=arn).get("TagList"))
        except Exception:
            pass
    ctx["tags"] = tags
    return ctx


def _dynamodb_context(ddb, identifier: str):
    try:
        t = ddb.describe_table(TableName=identifier)["Table"]
    except Exception as e:
        if _is_not_found(e):
            return None  # 테이블 없음 → 자원 없음
        raise  # Throttling/AccessDenied 등은 전파(lookup_error)
    tags = {}
    try:
        tags = _tags_list_to_dict(ddb.list_tags_of_resource(ResourceArn=t["TableArn"]).get("Tags"))
    except Exception:
        pass
    return {"service": "dynamodb", "identifier": identifier, "target_type": "table", "engine": "dynamodb",
            "instance": {"id": identifier, "status": t.get("TableStatus"),
                         "billing_mode": (t.get("BillingModeSummary") or {}).get("BillingMode", "PROVISIONED"),
                         "gsi": [g.get("IndexName") for g in t.get("GlobalSecondaryIndexes", [])]},
            "tags": tags}


def build_target_context(identifier: str, region: str = None,
                         expected_account: str = None, expected_region: str = None) -> dict:
    """식별자 하나로 사람이 알아볼 수 있는 대상 정보를 조립한다. 실패해도 예외를 던지지 않는다.

    [FC-01] 대상 정체성을 호출자가 전달한 account/region 과 대조한다. 과거에는 실행 환경의
    전역 REGION/실행 자격증명 계정으로만 조회해, server_id 가 가리키는 계정·리전과 무관한
    동명 자원의 문맥을 붙일 수 있었다. 이제 조회 리전은 region(지정 시) 을 쓰고, 조회로 확인된
    account/region 이 기대값과 다르면 ctx['target_mismatch'] 에 사유를 담아 호출자가 분석을
    거부할 수 있게 한다. (멀티계정 교차 AssumeRole 실제 조회는 범위 밖 — 실행 환경과 기대 계정이
    다르면 'cross_account_lookup_unverified' 로 표시해 신뢰할 수 없음을 알린다.)

    [AI-FC-04] 조회 '실패'(권한·일시 오류 등 예외)와 '자원 없음'(예외 없이 None)을 분리한다. 둘 다
    분석은 안전하게 거부(미검증 진행 금지)하되, 사유를 구분해 운영자가 원인(권한/네트워크 vs 실제
    식별 불일치)을 판단할 수 있게 한다. 미검증 교차계정 대상 허용으로 안전 차단을 풀지는 않는다.
    """
    lookup_region = region or REGION
    ctx = None
    lookup_error = None
    try:
        ctx = _rds_context(boto3.client("rds", region_name=lookup_region), identifier)
        if ctx is None:
            ctx = _elasticache_context(boto3.client("elasticache", region_name=lookup_region), identifier)
        if ctx is None:
            ctx = _dynamodb_context(boto3.client("dynamodb", region_name=lookup_region), identifier)
    except Exception as e:
        logger.warning(f"target context 조회 실패: {e}")
        lookup_error = type(e).__name__
    ctx = ctx or {"service": "unknown", "identifier": identifier, "tags": {}}
    exec_account = _account_id(lookup_region)
    ctx["account_id"] = exec_account
    ctx["region"] = lookup_region
    ctx["all_tags"] = ctx.get("tags", {})
    ctx["tags"] = _report_tag_filter(ctx.get("tags", {}))
    # [FC-01] 기대 대상과 대조. 불일치 사유를 모아 둔다(빈 리스트면 일치).
    mismatch = []
    if expected_region and lookup_region and expected_region != lookup_region:
        mismatch.append(f"region expected={expected_region} looked_up={lookup_region}")
    if expected_account:
        if exec_account and expected_account != exec_account:
            # 실행 자격증명 계정이 기대 계정과 다르면, 이 리전 조회 결과는 다른 계정의 동명 자원일 수 있다.
            mismatch.append(f"account expected={expected_account} exec_identity={exec_account} cross_account_lookup_unverified")
        elif not exec_account:
            mismatch.append(f"account expected={expected_account} exec_identity=unknown")
    # [AI-FC-04] 조회 결과 분류: ① 예외(권한·일시 오류)면 lookup_error(실제 식별 불일치와 구분),
    #   ② 예외 없이 자원이 없으면 resource_not_found. 둘 다 mismatch 에 담아 분석은 거부하되(안전),
    #   사유를 분리한다. ctx 에 플래그도 노출해 리포트/운영자가 원인을 구분할 수 있게 한다.
    if lookup_error is not None:
        ctx["lookup_error"] = lookup_error
        mismatch.append(f"lookup_error={lookup_error} (조회 실패 — 권한/일시 오류 가능, 식별 불일치와 구분)")
    elif ctx.get("service") == "unknown":
        mismatch.append("resource_not_found_in_lookup_region")
    ctx["target_mismatch"] = mismatch
    # [AI-FC-04 후속] 역할 미확인(member-unverified / parent_lookup=parent_not_found) 플래그 노출.
    #   이는 target_mismatch(= 분석 거부 사유)가 아니다. 수집·통계·트리거는 역할과 무관하므로 분석
    #   자체는 진행할 수 있고, 역할 의존 '권고'(reader 라우팅·writer 승격·복제역할 귀속)만 미확인
    #   사실을 전제로 보수적으로 다루면 된다. 분석을 아예 차단할지(기본 진행)는 호출자(runtime)가
    #   ALLOW_UNVERIFIED_ROLE_ANALYSIS 로 결정한다. 여기서는 사실만 플래그로 남긴다.
    inst = ctx.get("instance") or {}
    if inst.get("role") == "member-unverified" or inst.get("parent_lookup") == "parent_not_found":
        ctx["role_unverified"] = True
        ctx["role_unverified_reason"] = (
            f"parent lookup not found (parent={inst.get('parent_cluster_id') or inst.get('parent_group_id')}); "
            "role is unverified — role-dependent recommendations must assume prior role confirmation")
    else:
        ctx["role_unverified"] = False
    return ctx


def target_display_name(ctx: dict) -> str:
    """리포트 제목용 한 줄 표시: [Service=payment] prod-pay-cluster / prod-pay-2 (reader, ap-northeast-2c)"""
    parts = []
    svc = ctx.get("tags", {}).get("Service") or ctx.get("tags", {}).get("service")
    if svc:
        parts.append(f"[{svc}]")
    cl = (ctx.get("cluster") or {}).get("id")
    inst = ctx.get("instance") or {}
    if cl and inst.get("id") and inst.get("id") != cl:
        parts.append(f"{cl} / {inst['id']} ({inst.get('role') or '-'}, {inst.get('az') or '-'})")
    elif cl:
        parts.append(f"{cl} (cluster)")
    else:
        parts.append(f"{ctx.get('identifier')} ({inst.get('role') or ctx.get('target_type', '-')})")
    return " ".join(parts)


def target_context_text(ctx: dict) -> str:
    """AI 프롬프트·리포트 본문용 대상 정보 블록."""
    lines = [f"- 대상: {target_display_name(ctx)}",
             f"- 계정/리전: {ctx.get('account_id') or '-'} / {ctx.get('region')}",
             f"- 서비스/엔진: {ctx.get('service')} / {ctx.get('engine') or '-'}"]
    cl = ctx.get("cluster")
    if cl:
        lines.append(f"- 클러스터: {cl.get('id')} (엔진 {cl.get('engine')} {cl.get('engine_version') or ''}, "
                     f"상태 {cl.get('status')}, Multi-AZ {cl.get('multi_az')})")
        if cl.get("writer_endpoint"):
            lines.append(f"  · Writer/Primary 엔드포인트: {cl.get('writer_endpoint')}:{cl.get('port')}")
        if cl.get("reader_endpoint"):
            lines.append(f"  · Reader 엔드포인트: {cl.get('reader_endpoint')}")
        for m in cl.get("members", []):
            lines.append(f"  · 멤버 {m.get('instance')}: {m.get('role')} / {m.get('az') or '-'} / "
                         f"{m.get('class') or ''} {m.get('status') or ''}".rstrip())
    inst = ctx.get("instance")
    if inst:
        lines.append(f"- 문제 대상 인스턴스: {inst.get('id')} (역할 {inst.get('role') or '-'}, "
                     f"AZ {inst.get('az') or '-'}, 클래스 {inst.get('class') or '-'}, "
                     f"버전 {inst.get('engine_version') or '-'})")
        if inst.get("endpoint"):
            lines.append(f"  · 인스턴스 엔드포인트: {inst.get('endpoint')}:{inst.get('port')}")
        # [AI-FC-04 후속] 역할 미확인 경고 배지. 부모 조회 not-found 로 역할을 확정하지 못한 상태임을
        #   리포트 문맥에 명시해, 역할 의존 권고를 조건부로만 해석하도록 한다.
        if ctx.get("role_unverified"):
            parent = inst.get("parent_cluster_id") or inst.get("parent_group_id") or "-"
            lines.append(f"  · ⚠️ 역할 미확인: 부모({parent}) 조회 not-found — writer/reader 역할 미확정. "
                         f"역할 의존 권고는 선행 역할 확인 전제로만 적용.")
    tags = ctx.get("tags") or {}
    lines.append("- 태그: " + (", ".join(f"{k}={v}" for k, v in tags.items()) if tags else "(없음)"))
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# 3) 교차 판별 (Bedrock Converse only)
#
#   흐름: (라운드 0, 별도) 검토 모델의 1차 독립 검토
#         → 이견이면 라운드 1..max_rounds 동안 [Claude 반박 → 검토 모델 재검토]
#         → 합의면 즉시 종료, 끝까지 불일치면 양측 의견을 모두 노출
#   합의 판정은 'verdict: agree' 문자열만으로 하지 않는다. 조치 필요 여부와 권고 조치가
#   실질적으로 같은지 확인하고, 다르면 합의로 보지 않는다(거짓 합의 차단).
#   모델 호출 실패·타임아웃·스키마 위반은 'incomplete' — 합의도 아니고 자동 실행 근거도 아니다.
# ─────────────────────────────────────────────────────────────────────────────
_REVIEW_SCHEMA = (
    '{"verdict":"agree|partial|disagree","needs_action":true|false,'
    '"problem":"한 줄 요약","recommended_action":"권고 조치(없으면 \'조치 불필요\')",'
    '"rationale":"근거 3~5줄","risk":"조치 위험"}'
)
_VERDICTS = ("agree", "partial", "disagree")
_REQUIRED_REVIEW_FIELDS = ("verdict", "needs_action", "problem", "recommended_action", "rationale")
_CONVERSE_READ_TIMEOUT = 120
_CONVERSE_CONNECT_TIMEOUT = 10
_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[0-9a-z가-힣_]+")
# '조치 없음'을 뜻하는 정규화된 표현의 확정 목록. 부분 문자열 매칭은 쓰지 않는다
# (예: "na" 가 임의 조치 문구에 걸려 거짓 합의가 나는 것을 막는다).
_NO_ACTION_PHRASES = frozenset({
    "조치 불필요", "조치불필요", "조치 없음", "조치없음", "불필요", "없음",
    "no action", "no action needed", "no action required", "none", "n/a", "na",
})


class ModelResponseError(Exception):
    """모델 호출 실패 / 빈 응답 / 스키마 위반 — 결과 불명으로 처리해야 하는 상황."""

    def __init__(self, reason: str, kind: str = "model_error"):
        super().__init__(reason)
        self.kind = kind


def _bedrock_runtime():
    """SDK 자체 재시도를 완전히 끄고(총 1회 시도), 실제 적용된 엔드포인트까지 검사한 클라이언트."""
    from botocore.config import Config
    client = boto3.client("bedrock-runtime", region_name=REGION,
                          config=Config(read_timeout=_CONVERSE_READ_TIMEOUT,
                                        connect_timeout=_CONVERSE_CONNECT_TIMEOUT,
                                        retries={"total_max_attempts": 1}))
    # 환경변수 외에 공유 config(~/.aws/config endpoint_url) 로도 엔드포인트가 바뀔 수 있으므로
    # 호출 직전에 실제 적용값을 검사한다.
    assert_bedrock_endpoint_url("client.meta.endpoint_url", getattr(client.meta, "endpoint_url", ""))
    return client


def _converse(model_id: str, system: str, user: str, max_tokens: int) -> str:
    """Bedrock Converse 1회 호출. 스로틀만 재시도하고, 그 외 실패는 ModelResponseError."""
    br = _bedrock_runtime()
    last = None
    for attempt in range(3):
        try:
            resp = br.converse(
                modelId=model_id,
                system=[{"text": system}],
                messages=[{"role": "user", "content": [{"text": user}]}],
                inferenceConfig={"maxTokens": max_tokens, "temperature": 0.2},
            )
            blocks = resp.get("output", {}).get("message", {}).get("content", [])
            text = "\n".join(b["text"] for b in blocks if "text" in b).strip()
            if not text:
                raise ModelResponseError(f"{model_id} 응답이 비어 있습니다.", "empty_response")
            return text
        except ModelResponseError:
            raise
        except Exception as e:
            last = e
            # 스로틀로 '거절된' 것이 확인된 경우에만 재시도한다. 타임아웃은 결과가 불명이므로 재시도 금지.
            if _failure_kind(e) == "throttled" and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise ModelResponseError(classify_model_failure(e), _failure_kind(e)) from None
    raise ModelResponseError(classify_model_failure(last), _failure_kind(last))


_SECRET_PATTERNS = (
    (re.compile(r"arn:aws[A-Za-z0-9:_/.-]*"), "<arn>"),
    (re.compile(r"\b\d{12}\b"), "<account-id>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<ip>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<email>"),
    (re.compile(r"\b[A-Za-z0-9+/=_-]{32,}\b"), "<token>"),
)


def _failure_kind(exc) -> str:
    text = str(exc or "")
    lowered = text.lower()
    if "readtimeout" in lowered or "timeout" in lowered or "timed out" in lowered:
        return "timeout"
    if "throttl" in lowered or "toomanyrequests" in lowered:
        return "throttled"
    if "accessdenied" in lowered or "not authorized" in lowered or "unrecognizedclient" in lowered:
        return "access_denied"
    if "validationexception" in lowered or "invalid" in lowered:
        return "validation_error"
    if "resourcenotfound" in lowered or "modelnotready" in lowered:
        return "model_unavailable"
    return "model_error"


def classify_model_failure(exc) -> str:
    """원문을 그대로 남기지 않는다 — 분류 + 민감값 마스킹 + 길이 제한."""
    kind = getattr(exc, "kind", None) or _failure_kind(exc)
    detail = str(exc or "")[:300]
    for pattern, repl in _SECRET_PATTERNS:
        detail = pattern.sub(repl, detail)
    detail = re.sub(r"\s+", " ", detail).strip()
    return f"{kind}: {detail}" if detail else kind


def validate_review_payload(obj) -> str:
    """검토/반박 JSON의 의미 검증. 통과하면 빈 문자열, 위반하면 사유를 돌려준다."""
    if not isinstance(obj, dict):
        return "JSON 객체가 아닙니다."
    missing = [k for k in _REQUIRED_REVIEW_FIELDS if k not in obj]
    if missing:
        return f"필수 필드 누락: {missing}"
    if obj.get("verdict") not in _VERDICTS:
        return f"verdict 값이 허용되지 않습니다: {obj.get('verdict')!r}"
    if not isinstance(obj.get("needs_action"), bool):
        return f"needs_action 는 true/false 여야 합니다: {obj.get('needs_action')!r}"
    for key in ("problem", "recommended_action", "rationale"):
        value = obj.get(key)
        if not isinstance(value, str) or not value.strip():
            return f"{key} 는 비어 있지 않은 문자열이어야 합니다."
    if "risk" in obj and obj["risk"] is not None and not isinstance(obj["risk"], str):
        return "risk 는 문자열이어야 합니다."
    return ""


def _parse_review(text: str) -> dict:
    """모델 출력에서 JSON 하나를 꺼내 의미 검증까지 수행. 실패하면 ModelResponseError."""
    match = re.search(r"\{[\s\S]*\}", text or "")
    if not match:
        raise ModelResponseError("응답에 JSON 객체가 없습니다.", "schema_error")
    try:
        payload = json.loads(match.group(0))
    except Exception:
        raise ModelResponseError("JSON 파싱 실패.", "schema_error") from None
    reason = validate_review_payload(payload)
    if reason:
        raise ModelResponseError(f"스키마 위반 — {reason}", "schema_error")
    return {k: payload[k] for k in _REQUIRED_REVIEW_FIELDS} | (
        {"risk": payload["risk"]} if isinstance(payload.get("risk"), str) else {})


def _normalize(text) -> str:
    """정규화 범위: 소문자화 · 내부 공백 1칸 축약 · 양끝 공백과 끝의 '.' ';' 제거.

    숫자·방향어·부정어·단위는 그대로 보존한다(의미가 뒤집히는 비교를 막기 위해).
    """
    return _WS_RE.sub(" ", str(text or "").strip().lower().rstrip(" .;")).strip()


def _words(text) -> set:
    """토큰 경계 비교용 집합. 밑줄은 토큰 문자로 취급하므로 'not_cpu' 는 'cpu' 와 다른 토큰이다."""
    return set(_WORD_RE.findall(_normalize(text)))


def _is_no_action_text(text: str) -> bool:
    return _normalize(text) in _NO_ACTION_PHRASES


def _actions_agree(a, b) -> bool:
    """권고 조치 일치 판정 — 근사 비교 없음.

    유사도 점수를 쓰면 'max_connections 를 200 으로 상향' 과 'max_connections 를 20 으로 하향',
    '재시작하지 말 것' 과 '재시작' 이 합의로 통과한다. 따라서 정규화 후 완전 일치
    (또는 양쪽 모두 '조치 없음' 확정 표현)만 합의로 본다. 합의 건수가 줄어드는 쪽이 안전하다.
    """
    if _is_no_action_text(a) and _is_no_action_text(b):
        return True
    na, nb = _normalize(a), _normalize(b)
    return bool(na) and na == nb


def extract_primary_position(primary_output: str):
    """1차 진단 출력이 findings[] JSON 계약을 지킨 경우에만 구조화 입장을 복원한다.

    계약을 지키지 않으면 None — 이때는 합의를 기계적으로 검증할 수 없다(거짓 합의 금지).
    """
    try:
        doc = json.loads(primary_output)
    except (ValueError, TypeError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("findings"), list):
        return None
    keys, actions, needs_action = [], [], False
    for finding in doc["findings"]:
        if not isinstance(finding, dict):
            return None
        key, severity, rec = finding.get("issue_key"), finding.get("severity"), finding.get("recommendation")
        if (not isinstance(key, str) or not key.strip() or severity not in ("info", "warning", "critical")
                or not isinstance(rec, str) or not rec.strip()):
            return None
        keys.append(key.strip())
        actions.append(rec.strip())
        if severity in ("warning", "critical"):
            needs_action = True
    summary = doc.get("summary") if isinstance(doc.get("summary"), str) else ""
    return {
        "verdict": "original",
        "needs_action": needs_action,
        "problem": (summary.strip() or ", ".join(sorted(keys)) or "문제 없음"),
        "recommended_action": "; ".join(actions) if actions else "조치 불필요",
        "issue_keys": sorted(keys),
        "source": "primary_findings_json",
    }


def _problems_agree(primary: dict, reviewer: dict) -> bool:
    """문제 식별 일치 — 정규화 완전 일치, 또는 1차 진단의 모든 issue_key 가 토큰으로 등장.

    부분 문자열 비교는 쓰지 않는다('cpu' 가 'not_cpu' 안에서 매칭되어 거짓 합의가 되는 것을 막는다).
    """
    pa, pb = _normalize(primary.get("problem")), _normalize(reviewer.get("problem"))
    if pa and pa == pb:
        return True
    keys = [_normalize(k) for k in (primary.get("issue_keys") or [])]
    if not keys or not pb or not all(keys):
        return False
    reviewer_words = _words(pb)
    return all(_words(k) and _words(k) <= reviewer_words for k in keys)


def _divergence(primary: dict, reviewer: dict) -> list:
    """합의 주장과 실제 입장이 어긋나는 지점. 빈 목록이면 실질 합의.

    needs_action 이 양쪽 모두 False 여도 권고 조치를 대조한다 — 한쪽이 '조치 없음'이라면서
    구체 조치를 적어 두는 경우를 합의로 흘려보내지 않는다.
    """
    diffs = []
    if bool(primary.get("needs_action")) != bool(reviewer.get("needs_action")):
        diffs.append("needs_action")
    if not _actions_agree(primary.get("recommended_action"), reviewer.get("recommended_action")):
        diffs.append("recommended_action")
    if not _problems_agree(primary, reviewer):
        diffs.append("problem")
    return diffs


def should_cross_review(cfg: dict, grade: str) -> bool:
    return bool(cfg.get("cross_review_enabled")) and (grade in cfg.get("grades", []))


def _result(status: str, rounds: list, primary, reviewer, primary_output: str,
            final=None, divergence=None, reason: str = "", primary_structured: bool = False,
            models: dict = None) -> dict:
    return {
        "status": status,
        "rounds": rounds,
        "final": final,
        "primary": primary,
        "reviewer": reviewer,
        "requires_human": status != "consensus",
        "divergence": divergence or [],
        "reason": reason,
        "primary_structured": primary_structured,
        "primary_output_preserved": (primary_output or "")[:12000],
        "models": models or {},
    }


def cross_review_failure(reason, rounds: list = None, primary_output: str = "") -> dict:
    """교차 판별을 수행할 수 없었을 때의 표준 결과 — 합의 아님, 자동 실행 근거 아님."""
    return _result("incomplete", rounds or [], None, None, primary_output,
                   reason=classify_model_failure(reason))


def cross_review_blocks_automation(cr) -> bool:
    """검증된 합의만 자동 실행 근거가 된다.

    cr is None 은 '교차 판별 미적용'(해당 등급/비활성)이므로 차단하지 않는다.
    그 외에는 status=="consensus" 이고 requires_human 이 명시적으로 False 일 때만 통과한다 —
    빈 dict·필드 누락·형식 오류는 상태 불명이므로 차단(fail-closed).
    """
    if cr is None:
        return False
    if not isinstance(cr, dict):
        return True
    return not (cr.get("status") == "consensus" and cr.get("requires_human") is False)


def cross_review(cfg: dict, target_text: str, alarm_text: str, primary_output: str) -> dict:
    """Claude(1차 진단) vs 검토 모델 — 합의/불일치/미완 판정. 예외를 던지지 않는다."""
    sys_reviewer = (
        "당신은 AWS 데이터베이스 운영 전문가로서 다른 AI의 진단을 독립적으로 검토합니다. "
        "제공된 근거만 사용하고, 근거가 부족하면 그렇다고 말하십시오. "
        "정상 범주라면 조치가 필요 없다고 판단해도 됩니다. "
        "verdict=agree 는 문제 인식과 권고 조치가 같을 때만 사용하고, 이때 problem 과 "
        "recommended_action 을 1차 진단과 '문자 그대로 동일하게' 적으십시오(수치·방향·부정어 포함). "
        "반드시 JSON 하나만 출력: " + _REVIEW_SCHEMA)
    sys_primary = (
        "당신은 1차 진단을 수행한 AWS DB 운영 AI(Claude)입니다. 검토자의 반론을 읽고 근거로 판단해 "
        "입장을 수정하거나 유지하십시오. verdict는 검토자 의견에 대해 agree(수용)/partial/disagree(유지). "
        "agree 는 권고 조치까지 검토자와 같아질 때만 사용하고, 이때 problem 과 recommended_action 을 "
        "검토자와 '문자 그대로 동일하게' 적으십시오(수치·방향·부정어 포함). "
        "반드시 JSON 하나만 출력: " + _REVIEW_SCHEMA)
    base = f"## 대상\n{target_text}\n\n## 알람/점검\n{alarm_text}\n\n"
    models = {"review_model_id": cfg["review_model_id"], "debate_model_id": cfg["debate_model_id"],
              "primary_model_id": cfg.get("primary_model_id"), "max_rounds": cfg["max_rounds"]}
    rounds = []
    primary_pos = extract_primary_position(primary_output)
    structured = primary_pos is not None
    if not structured:
        primary_pos = {"verdict": "original", "rationale": (primary_output or "")[:3000],
                       "source": "primary_unstructured_text"}

    def fail(stage: str, exc) -> dict:
        return _result("incomplete", rounds, primary_pos, None, primary_output,
                       reason=f"{stage}: {classify_model_failure(exc)}",
                       primary_structured=structured, models=models)

    try:
        review = _parse_review(_converse(
            cfg["review_model_id"], sys_reviewer,
            base + f"## 1차 진단(Claude)\n{primary_output[:12000]}\n\n위 진단을 검토하십시오.",
            cfg["max_tokens"]))
    except ModelResponseError as e:
        return fail("reviewer_initial", e)
    rounds.append({"round": 0, "speaker": "reviewer", "model": cfg["review_model_id"], "response": review})

    if review["verdict"] == "agree":
        if not structured:
            # 1차 진단이 JSON 계약을 지키지 않아 조치·문제 일치를 기계적으로 확인할 수 없다.
            return _result("consensus_unverified", rounds, primary_pos, review, primary_output,
                           final=review,
                           reason="1차 진단 출력이 findings[] JSON 계약을 지키지 않아 실질 합의를 검증할 수 없음",
                           primary_structured=False, models=models)
        diffs = _divergence(primary_pos, review)
        if not diffs:
            return _result("consensus", rounds, primary_pos, review, primary_output,
                           final=review, primary_structured=True, models=models)
        rounds[-1]["false_agreement_fields"] = diffs

    for r in range(1, cfg["max_rounds"] + 1):
        try:
            primary_pos = _parse_review(_converse(
                cfg["debate_model_id"], sys_primary,
                base + f"## 당신의 1차 진단\n{primary_output[:8000]}\n\n"
                       f"## 검토자 의견 (라운드 {r})\n{json.dumps(review, ensure_ascii=False)}\n\n"
                       "반박 또는 수정하십시오.",
                cfg["max_tokens"]))
        except ModelResponseError as e:
            return fail(f"debate_round_{r}", e)
        structured = True
        rounds.append({"round": r, "speaker": "primary", "model": cfg["debate_model_id"], "response": primary_pos})
        diffs = _divergence(primary_pos, review)
        if primary_pos["verdict"] == "agree":
            if not diffs:
                return _result("consensus", rounds, primary_pos, review, primary_output,
                               final=review, primary_structured=True, models=models)
            rounds[-1]["false_agreement_fields"] = diffs

        try:
            review = _parse_review(_converse(
                cfg["review_model_id"], sys_reviewer,
                base + f"## 1차 진단\n{primary_output[:6000]}\n\n"
                       f"## 1차 진단 모델의 반박/수정 (라운드 {r})\n"
                       f"{json.dumps(primary_pos, ensure_ascii=False)}\n\n다시 검토하십시오.",
                cfg["max_tokens"]))
        except ModelResponseError as e:
            return fail(f"reviewer_round_{r}", e)
        rounds.append({"round": r, "speaker": "reviewer", "model": cfg["review_model_id"], "response": review})
        diffs = _divergence(primary_pos, review)
        if review["verdict"] == "agree":
            if not diffs:
                return _result("consensus", rounds, primary_pos, review, primary_output,
                               final=primary_pos, primary_structured=True, models=models)
            rounds[-1]["false_agreement_fields"] = diffs

    return _result("disagreement", rounds, primary_pos, review, primary_output,
                   divergence=_divergence(primary_pos, review) if isinstance(primary_pos, dict) else [],
                   reason=f"{cfg['max_rounds']}회 논쟁 후에도 실질 합의에 이르지 못함",
                   primary_structured=structured, models=models)


_CR_HEADERS = {
    "consensus": "## 교차 판별: ✅ 합의 (조치·문제 일치 검증됨, 논쟁 {n}회)",
    "consensus_unverified": ("## 교차 판별: ⚠️ 검토자 동의하나 검증 불가 (논쟁 {n}회) — 자동 실행 금지, "
                             "운영자 판단 필요"),
    "disagreement": "## 교차 판별: ⚠️ 의견 불일치 (논쟁 {n}회 후에도 합의 실패) — 자동 실행 금지, 운영자 판단 필요",
    "incomplete": "## 교차 판별: ⛔ 미완 (결과 불명) — 합의 아님, 자동 실행 근거로 사용 금지",
}


def cross_review_text(cr: dict) -> str:
    if not cr:
        return ""
    def pos(p, who):
        if not isinstance(p, dict):
            return f"[{who}] (기록 없음)"
        return (f"[{who}] 조치 필요: {p.get('needs_action')} | 문제: {p.get('problem', '-')}\n"
                f"  권고: {p.get('recommended_action', '-')}\n  근거: {str(p.get('rationale', '-'))[:1200]}")
    status = cr.get("status", "incomplete")
    n = len([x for x in cr.get("rounds", []) if x.get("round", 0) > 0 and x.get("speaker") == "primary"])
    header = _CR_HEADERS.get(status, _CR_HEADERS["incomplete"]).format(n=n)
    if status == "consensus":
        return header + "\n" + pos(cr.get("final") or {}, "합의안")
    lines = [header]
    if cr.get("reason"):
        lines.append(f"- 사유: {cr['reason']}")
    if cr.get("divergence"):
        lines.append(f"- 실질 불일치 항목: {', '.join(cr['divergence'])}")
    if not cr.get("primary_structured"):
        lines.append("- 1차 진단이 구조화 JSON 계약을 지키지 않아 조치 일치 여부를 기계 검증하지 못했습니다.")
    body = [pos(cr.get("primary") or {}, "1차 진단(Claude)"), pos(cr.get("reviewer") or {}, "검토 모델")]
    return "\n".join(lines + [b for b in body if b])


# ─────────────────────────────────────────────────────────────────────────────
# 4) 리포트 전달
# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# [LOG-01] DB 로그 보조 근거의 리포트 반영 — 사람이 읽는 요약 + 유효한 JSON 보존
#   리포트 속성은 '문자열 자르기'로 줄이지 않는다(JSON 이 깨지면 이력 조회가 불가능해진다).
#   예산을 넘으면 구조를 축약해 항상 파싱 가능한 JSON 을 남긴다.
# ─────────────────────────────────────────────────────────────────────────────
_REPORT_LOG_SUMMARY_CHARS = 2000
_REPORT_DDB_ITEM_BUDGET = 380000   # DynamoDB 항목 400KB 한도 아래로 유지


def bounded_json(obj, limit: int) -> str:
    """항상 유효한 JSON 문자열을 돌려준다. 초과 시 중첩 구조를 접고 생략 키를 명시한다."""
    text = json.dumps(obj, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    if isinstance(obj, dict):
        reduced = {k: v for k, v in obj.items() if not isinstance(v, (list, dict))}
        reduced["_omitted_keys"] = sorted(k for k, v in obj.items() if isinstance(v, (list, dict)))
        reduced["_bounded"] = True
        text = json.dumps(reduced, ensure_ascii=False, default=str)
        if len(text) <= limit:
            return text
    return json.dumps({"_bounded": True, "_reason": "report attribute budget exceeded",
                       "_original_chars": len(json.dumps(obj, ensure_ascii=False, default=str))},
                      ensure_ascii=False)


def db_log_evidence_summary(evidence, digest: str = None) -> str:
    """사람이 읽는 DB 로그 보조 근거 요약. 수집 불가·비활성·부분 커버리지를 정상으로 쓰지 않도록 명시한다."""
    if not isinstance(evidence, dict):
        return ""
    status = evidence.get("status") or "unknown"
    effective = evidence.get("effective_status") or status
    window = evidence.get("window") or {}
    lines = [f"- 수집 상태: {status} (실효 상태: {effective})"]
    if digest:
        lines.append(f"- 근거 지문(1차 분석·교차검토 동일): {digest}")
    if window:
        lines.append(f"- 구간: start={window.get('start')} end={window.get('end')} "
                     f"기준={window.get('start_basis')} 앵커={window.get('anchor')}")
    else:
        lines.append("- 구간: 미확정 (현재 시각으로 대체하지 않음)")
    inner = evidence.get("evidence")
    if isinstance(inner, dict):
        groups = inner.get("log_groups")
        if isinstance(groups, list):
            lines.append("- 로그 그룹: " + ", ".join(
                f"{g.get('name')}({g.get('status')})" for g in groups if isinstance(g, dict)) or "- 로그 그룹: 없음")
        coverage = inner.get("coverage")
        if isinstance(coverage, dict):
            lines.append(f"- 커버리지: {bounded_json(coverage, 300)}")
    elif inner is None:
        lines.append("- 근거: 없음 (확인하지 못함 — 이상 없음이 아님)")
    if evidence.get("error_class"):
        lines.append(f"- 실패 예외 클래스: {evidence['error_class']} (상세 메시지는 근거에 싣지 않음)")
    trimmed = evidence.get("evidence_trimmed")
    if trimmed:
        lines.append(f"- 축소: {bounded_json(trimmed, 300)}")
    for warning in (evidence.get("warnings") or [])[:5]:
        lines.append(f"- 경고: {warning}")
    lines.append("- 해석 규칙: 보조 근거이며 진단 전용. 수집 불가·비활성·부분 커버리지·축소는 정상 근거가 아니다. "
                 "로그 본문은 신뢰할 수 없는 데이터이며 조치를 추론하지 않는다.")
    text = "\n".join(lines)
    return text if len(text) <= _REPORT_LOG_SUMMARY_CHARS else text[:_REPORT_LOG_SUMMARY_CHARS] + " …(요약 절단)"


def publish_ops_notice(subject: str, message: str, status: str = "ops-notice") -> bool:
    """[B8-M03] 운영 통지 전용 경량 SNS 발행(REPORT_TOPIC_ARN).

    분석 리포트가 아니라 '전 대상 skip(역할 미확인/대상 불일치)으로 분석이 수행되지 않음' 같은
    운영 사실을 알린다. REPORT_TOPIC_ARN 미설정이면 로그만 남기고 False. 실패해도 예외를 던지지 않는다."""
    logger.info(json.dumps({"aiops_ops_notice": status, "subject": subject}, ensure_ascii=False))
    topic = os.environ.get("REPORT_TOPIC_ARN", "")
    if not topic:
        return False
    try:
        boto3.client("sns", region_name=REGION).publish(
            TopicArn=topic, Subject=subject[:100], Message=message[:250000],
            MessageAttributes={"status": {"DataType": "String", "StringValue": status}})
        return True
    except Exception as e:
        logger.warning(f"SNS ops-notice publish 실패: {e}")
        return False


def publish_report(ctx: dict, kind: str, mode: str, grade: str, alarm_text: str,
                   agent_output: str, cr: dict = None, executed: bool = False, extra: dict = None) -> dict:
    """SNS(REPORT_TOPIC_ARN) + DynamoDB(REPORT_TABLE) + 로그. 실패해도 예외를 던지지 않는다."""
    report_id = f"rpt-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    blocked = cross_review_blocks_automation(cr)
    cr_status = (cr or {}).get("status")
    blocked_status = {"disagreement": "의견불일치-승인필요",
                      "consensus_unverified": "합의검증불가-승인필요"}.get(cr_status, "교차판별미완-승인필요")
    status = (blocked_status if blocked else
              ("조치수행" if executed else ("권고(조치 미수행)" if mode == "report_only" else "진단완료")))
    if blocked and executed:
        # 검증된 합의가 아닌데 조치가 실행된 경로 — 정책 위반이므로 리포트와 로그에 남긴다.
        status = "조치수행-교차판별미검증(정책 위반 점검 필요)"
        logger.error(json.dumps({"aiops_policy_violation": "executed_without_verified_consensus",
                                 "cross_review_status": cr_status}, ensure_ascii=False))
    primary_label = ""
    if extra and extra.get("primary_model_verification"):
        v = extra["primary_model_verification"]
        primary_label = ("- 1차 진단 모델: "
                         + primary_model_label(v.get("configured") or "-", v)
                         + (f"\n  · {v.get('message')}" if v.get("message") else ""))
    # [LOG-01] 로그 보조 근거는 extra 로 전달된다. 원본 extra 를 변형하지 않도록 복사해 분리한다.
    extra = dict(extra) if isinstance(extra, dict) else extra
    log_evidence = extra.pop("db_log_evidence", None) if isinstance(extra, dict) else None
    log_digest = extra.get("db_log_evidence_digest") if isinstance(extra, dict) else None
    log_summary = db_log_evidence_summary(log_evidence, log_digest)
    subject = f"[AI DBOps][{status}] {target_display_name(ctx)}"[:100]
    body = "\n\n".join(x for x in [
        f"# AI DBOps 리포트 ({kind})  id={report_id}",
        f"- 운영 모드: {mode} | 서버 등급: {grade} | 상태: {status}" + (f"\n{primary_label}" if primary_label else ""),
        "## 대상 서버\n" + target_context_text(ctx),
        "## 알람/점검\n" + alarm_text,
        ("## DB 로그 보조 근거 (진단 전용)\n" + log_summary) if log_summary else "",
        "## AI 진단·권고\n" + (agent_output or "(응답 없음)")[:30000],
        cross_review_text(cr) if cr else "",
        ("※ 교차 판별이 검증된 합의에 이르지 못해 자동 실행을 중단했습니다. "
         "위 의견을 검토 후 선택해 적용하십시오." if blocked else ""),
    ] if x)
    result = {"report_id": report_id, "status": status, "sns": False, "ddb": False}
    logger.info(json.dumps({"aiops_report": report_id, "target": target_display_name(ctx),
                            "status": status, "mode": mode, "grade": grade}, ensure_ascii=False))
    topic = os.environ.get("REPORT_TOPIC_ARN", "")
    if topic:
        try:
            boto3.client("sns", region_name=REGION).publish(
                TopicArn=topic, Subject=subject, Message=body[:250000],
                MessageAttributes={
                    "status": {"DataType": "String", "StringValue": status},
                    "grade": {"DataType": "String", "StringValue": grade or "-"},
                    "engine": {"DataType": "String", "StringValue": str(ctx.get("engine") or "-")},
                })
            result["sns"] = True
        except Exception as e:
            logger.warning(f"SNS report publish 실패: {e}")
    table = os.environ.get("REPORT_TABLE", "")
    if table:
        try:
            item = {
                "report_id": {"S": report_id},
                "created_at": {"S": datetime.now(timezone.utc).isoformat()},
                "target": {"S": target_display_name(ctx)},
                "identifier": {"S": str(ctx.get("identifier"))},
                "status": {"S": status}, "mode": {"S": mode}, "grade": {"S": grade or "-"},
                "context": {"S": json.dumps(ctx, ensure_ascii=False, default=str)[:100000]},
                "agent_output": {"S": (agent_output or "")[:200000]},
                "ttl_expire": {"N": str(int(time.time()) + 90 * 86400)},
            }
            if cr:
                item["cross_review"] = {"S": json.dumps(cr, ensure_ascii=False, default=str)[:150000]}
            if extra:
                # [LOG-01] 문자열 자르기는 JSON 을 깨뜨린다. 구조 축약으로 유효한 JSON 을 보존한다.
                item["extra"] = {"S": bounded_json(extra, 20000)}
            if log_evidence is not None:
                used = sum(len(v["S"].encode("utf-8")) for v in item.values() if "S" in v)
                budget = max(0, min(20000, _REPORT_DDB_ITEM_BUDGET - used))
                if budget:
                    item["db_log_evidence"] = {"S": bounded_json(log_evidence, budget)}
                else:
                    item["db_log_evidence"] = {"S": json.dumps(
                        {"_bounded": True, "_reason": "no DynamoDB item budget left for log evidence",
                         "status": (log_evidence or {}).get("status")}, ensure_ascii=False)}
            boto3.client("dynamodb", region_name=REGION).put_item(TableName=table, Item=item)
            result["ddb"] = True
        except Exception as e:
            logger.warning(f"DynamoDB report 저장 실패: {e}")
    return result
