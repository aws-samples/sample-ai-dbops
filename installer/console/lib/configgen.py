"""설치 마법사 입력(draft) → deploy.sh가 읽는 config.yaml.

기준은 저장소의 config.example.yaml이다. 마법사가 다루는 키만 덮어쓰고 나머지(prometheus 리소스, alerting 임계치 등)는
예시 값을 그대로 둔다. deploy.sh가 실제로 읽는 키와 검증 규칙(deploy.sh load_config/validate_config)을 따른다.
"""
import copy
from pathlib import Path
import re

import yaml

# 마법사의 엔진 → config.yaml databases 키
ENGINE_KEYS = {
    "aurora-mysql": "aurora_mysql",
    "aurora-postgresql": "aurora_postgresql",
    "sqlserver": "rds_sqlserver",
    "oracle": "rds_oracle",
    "redis": "elasticache_redis",
}
DEFAULT_PORTS = {"aurora-mysql": 3306, "aurora-postgresql": 5432, "sqlserver": 1433, "oracle": 1521, "redis": 6379}
GRADES = ("gold", "silver", "bronze", "none")
CW_MODES = ("off", "exclusive", "essential", "full")
CW_SCOPES = ("declared", "account")
# k8s 오브젝트 이름에 들어간다(deploy.sh: exporter Deployment/Service 이름)
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")
PROJECT_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")
ACCOUNT_RE = re.compile(r"^\d{12}$")
SECRET_ARN_RE = re.compile(r"^arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:\d{12}:secret:[A-Za-z0-9/_+=.@-]+$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# deploy.sh가 DSN·YAML에 그대로 넣는 값이라 형식을 좁힌다
USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
SERVICE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,63}$")
SQLSERVER_DATABASE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
ADDON_KEYS = {"auto-discovery", "daily-reporting"}
# 중앙 콘솔 바인딩 검사와 deploy.sh load_config 가 받는 유일한 형식: 이 계정·리전 ECR <프로젝트>/daily-reporting 의 digest
DAILY_IMAGE_FORMAT = "{account}.dkr.ecr.{region}.amazonaws.com/{project}/daily-reporting@sha256:"
# deploy.sh 의 ${SCRIPT_DIR}/../ai-agent: installer 폴더 옆 저장소 루트 ai-agent/ (통합 릴리스에만 있다)
DAILY_AGENT_DIR = Path(__file__).resolve().parents[2].parent / "ai-agent"
DAILY_TOOLS = ("setup/daily-reporting-install.py", "setup/render-daily-reporting.py")


def daily_reporting_missing_tools(agent_dir=None):
    """deploy.sh 가 일일 보고 수집기를 배포할 때 쓰는 도구 중 없는 것."""
    agent_dir = Path(agent_dir) if agent_dir else DAILY_AGENT_DIR
    return ["ai-agent/" + rel for rel in DAILY_TOOLS if not (agent_dir / rel).is_file()]


def daily_reporting_unavailable(agent_dir=None):
    missing = daily_reporting_missing_tools(agent_dir)
    if not missing:
        return ""
    return ("일일 보고 수집기는 installer/ 옆에 저장소 루트 ai-agent/ 가 있는 통합 릴리스 전용입니다. "
            f"이 릴리스에는 {', '.join(missing)} 이(가) 없어 켤 수 없습니다. 끈 채로 두세요")


def default_draft():
    """마법사 첫 화면 값."""
    return {
        "project_name": "db-monitoring",
        # 지표 백엔드: eks(기본, EKS 위 Prometheus·Alertmanager·Grafana) | managed(AMP·AMG)
        # amp_mirror: eks 의 지표를 AMP 로도 보낸다 — AI 장애 대응이 지표를 AMP 에서 읽는다. 새 설치는 켜 둔다.
        "backend": {"type": "eks", "retention": "15d", "prometheus_storage": "100Gi", "amp_mirror": True},
        "aws_region": "",
        "aws_account_id": "",
        "eks": {"mode": "create", "cluster_name": "db-monitoring-eks", "version": "",
                "node_instance_type": "", "node_count": 3, "node_min": 2, "node_max": 5,
                "vpc_id": "", "subnet_ids": []},
        "databases": [],          # [{engine, name, endpoint, port, username, secret_arn, grade, tls, service_name}]
        "dynamodb": False,        # 계정·리전의 DynamoDB 전체 (CloudWatch 경로)
        "monitoring": {"exporter_ha": True, "default_replicas": 2, "default_grade": "gold",
                       "cloudwatch_mode": "off", "cloudwatch_scope": "declared"},
        "network": {"db_security_group_ids": [], "create_vpc_peering": False, "db_vpc_ids": []},
        "alerting": {"enabled": True, "email_endpoints": []},
        "grafana": {"admin_groups": [], "editor_groups": [], "viewer_groups": []},
    }


def shape_errors(draft):
    """Reject malformed API values while allowing an incomplete wizard draft."""
    errs = []

    def err(field, msg):
        errs.append({"field": field, "message": msg})

    if not isinstance(draft, dict):
        return [{"field": "draft", "message": "설정은 객체여야 합니다"}]
    # Validate shapes before using string/list operations. A malformed request must
    # produce field errors, not corrupt a saved draft or break the overview.
    defaults = default_draft()
    for key, default in defaults.items():
        if key not in draft:
            continue
        value = draft[key]
        if isinstance(default, dict):
            if not isinstance(value, dict):
                err(key, "객체여야 합니다")
                continue
            for nested, expected in default.items():
                if nested not in value:
                    continue
                item = value[nested]
                field = f"{key}.{nested}"
                if isinstance(expected, bool) and not isinstance(item, bool):
                    err(field, "true 또는 false여야 합니다")
                elif isinstance(expected, list) and (
                    not isinstance(item, list) or any(not isinstance(x, str) for x in item)
                ):
                    err(field, "문자열 목록이어야 합니다")
                elif isinstance(expected, str) and not isinstance(item, str):
                    err(field, "문자열이어야 합니다")
        elif isinstance(default, bool) and not isinstance(value, bool):
            err(key, "true 또는 false여야 합니다")
        elif isinstance(default, str) and not isinstance(value, str):
            err(key, "문자열이어야 합니다")
    mon = draft.get("monitoring")
    if isinstance(mon, dict) and mon.get("cloudwatch_scope", "declared") not in CW_SCOPES:
        err("monitoring.cloudwatch_scope", "declared 또는 account")
    db_values = draft.get("databases", [])
    if not isinstance(db_values, list) or any(not isinstance(db, dict) for db in db_values):
        err("databases", "DB 객체 목록이어야 합니다")
    else:
        for i, db in enumerate(db_values):
            for key in ("engine", "name", "endpoint", "username", "secret_arn", "grade", "service_name"):
                if key in db and db[key] is not None and not isinstance(db[key], str):
                    err(f"databases[{i}].{key}", "문자열이어야 합니다")
            if "database" in db and not isinstance(db["database"], str):
                err(f"databases[{i}].database", "문자열이어야 합니다")
            if "tls" in db and not isinstance(db["tls"], bool):
                err(f"databases[{i}].tls", "true 또는 false여야 합니다")
    ad = draft.get("addons", {})
    known = isinstance(ad, dict) and set(ad) <= ADDON_KEYS
    if not known:
        err("addons", "지원하지 않는 애드온 설정입니다")
    daily = ad.get("daily-reporting") if known else None
    if known and "daily-reporting" in ad and (
            not isinstance(daily, dict) or set(daily) - {"enabled", "image"}
            or not isinstance(daily.get("enabled"), bool) or not isinstance(daily.get("image", ""), str)):
        err("addons.daily-reporting", "enabled는 true/false, image는 문자열이어야 합니다")
    if known and "auto-discovery" in ad:
        discovery = ad["auto-discovery"]
        if not isinstance(discovery, dict) or not isinstance(discovery.get("enabled"), bool) \
                or not isinstance(discovery.get("image", ""), str):
            err("addons.auto-discovery", "enabled는 true/false, image는 문자열이어야 합니다")
        elif "accounts" in discovery:
            accounts = discovery["accounts"]
            if not isinstance(accounts, list) or len(accounts) > 20:
                err("addons.auto-discovery.accounts", "최대 20개의 계정 목록이어야 합니다")
            else:
                for account in accounts:
                    if not isinstance(account, dict) or not isinstance(account.get("account_id"), str) or not ACCOUNT_RE.fullmatch(account["account_id"]):
                        err("addons.auto-discovery.accounts", "계정 ID는 12자리 문자열이어야 합니다")
                        continue
                    role = account.get("role_arn", "")
                    if not isinstance(role, str) or (role and not re.fullmatch(
                            rf"arn:aws[a-z-]*:iam::{account['account_id']}:role/[A-Za-z0-9+=,.@_/-]+", role)):
                        err("addons.auto-discovery.accounts", "대상 계정과 일치하는 IAM 역할 ARN을 입력하세요")
                    if account["account_id"] != draft.get("aws_account_id") and not role:
                        err("addons.auto-discovery.accounts", "다른 계정에는 IAM 역할 ARN이 필요합니다")
                    if role and isinstance(role, str) and not role.endswith(":role/DBMonitoringTargetRole"):
                        err("addons.auto-discovery.accounts", "대상 템플릿의 기본 역할 이름 DBMonitoringTargetRole을 사용하세요")
                    regions = account.get("regions")
                    if not isinstance(regions, list) or not regions or any(
                            not isinstance(r, str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d", r) for r in regions):
                        err("addons.auto-discovery.accounts", "리전 문자열 목록을 입력하세요")
                    external = account.get("external_id")
                    if external is not None and (not isinstance(external, str) or not re.fullmatch(r"[\w+=,.@:/-]{2,1224}", external)):
                        err("addons.auto-discovery.accounts", "ExternalId 형식을 확인하세요")
                    excluded = account.get("excluded_identifiers", [])
                    if not isinstance(excluded, list) or any(
                            not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", name)
                            for name in excluded):
                        err("addons.auto-discovery.accounts", "excluded_identifiers에는 제외할 DB 식별자 문자열 목록을 입력하세요")
        if isinstance(discovery, dict) and not isinstance(discovery.get("auto_cleanup", True), bool):
            err("addons.auto-discovery.auto_cleanup", "지워진 DB의 수집기 자동 정리는 true/false여야 합니다")
        if isinstance(discovery, dict) and "enabled_engines" in discovery:
            engines = discovery["enabled_engines"]
            if (not isinstance(engines, list) or any(
                    not isinstance(e, str) or e not in {"mysql", "postgresql", "sqlserver", "redis", "dynamodb"} for e in engines)
                    or len(engines) != len(set(engines))):
                err("addons.auto-discovery.enabled_engines", "중복 없는 지원 DB 엔진 목록을 선택하세요 (빈 목록은 전체 OFF)")
    return errs


def validate(draft):
    """deploy.sh validation plus field errors that the wizard can display."""
    errs = shape_errors(draft)
    if errs:
        return errs

    def err(field, msg):
        errs.append({"field": field, "message": msg})

    if not PROJECT_RE.match(draft.get("project_name") or ""):
        err("project_name", "소문자·숫자·하이픈 2~32자 (IAM 역할 이름 앞부분으로 쓰임)")
    if not draft.get("aws_region"):
        err("aws_region", "리전을 고르세요")
    if not ACCOUNT_RE.match(draft.get("aws_account_id") or ""):
        err("aws_account_id", "12자리 계정 ID")
    eks = draft.get("eks") or {}
    if not NAME_RE.match(eks.get("cluster_name") or ""):
        err("eks.cluster_name", "소문자·숫자·하이픈")
    if eks.get("mode", "create") not in ("create", "existing"):
        err("eks.mode", "create 또는 existing")
    # deploy.sh는 기존 클러스터(--skip-eks)여도 vpc_id·subnet_ids를 요구한다. existing이면 콘솔이 클러스터 설정에서 채운다
    if not (eks.get("vpc_id") or "").startswith("vpc-"):
        err("eks.vpc_id", "기존 VPC를 고르세요 (deploy.sh는 VPC를 만들지 않습니다)")
    subnets = eks.get("subnet_ids") or []
    if len(set(subnets)) < 2 or len(subnets) != len(set(subnets)):
        err("eks.subnet_ids", "중복 없이 프라이빗 서브넷을 2개 이상 고르세요 (인터넷 출구 필요)")
    node_sizes = {}
    if eks.get("mode", "create") == "create":
        if not re.fullmatch(r"\d+\.\d+", eks.get("version") or ""):
            err("eks.version", "목록에서 쿠버네티스 버전을 고르세요")
        if not re.fullmatch(r"[a-z][a-z0-9-]*\.[a-z0-9]+", eks.get("node_instance_type") or ""):
            err("eks.node_instance_type", "목록에서 노드 인스턴스 타입을 고르세요")
        for key in ("node_count", "node_min", "node_max"):
            value = eks.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, str)) or not re.fullmatch(r"[0-9]+", str(value)) or int(value) < 1:
                err(f"eks.{key}", "1 이상의 정수를 입력하세요 (소수는 사용할 수 없습니다)")
            else:
                node_sizes[key] = int(value)
        if len(node_sizes) == 3 and not (node_sizes["node_min"] <= node_sizes["node_count"] <= node_sizes["node_max"]):
            err("eks.node_count", "최소 ≤ 기본 ≤ 최대 순서로 노드 수를 입력하세요")
    be = draft.get("backend") or {}
    if be.get("type", "eks") not in ("eks", "managed"):
        err("backend.type", "eks 또는 managed")
    if be.get("type") == "managed":
        groups = draft.get("grafana") or {}
        if not groups.get("admin_groups"):
            err("grafana.admin_groups", "AMG에 로그인할 사용자가 속한 관리자 그룹을 하나 이상 선택하세요")
        selected = [group for role in ("admin_groups", "editor_groups", "viewer_groups")
                    for group in groups.get(role, [])]
        if len(selected) != len(set(selected)):
            err("grafana", "같은 그룹에는 관리자·편집자·뷰어 중 하나의 역할만 지정하세요")
    if be.get("type", "eks") == "eks":
        if not re.fullmatch(r"[1-9]\d{0,3}[dhw]", str(be.get("retention", "15d"))):
            err("backend.retention", "예: 15d, 30d, 720h")
        if not re.fullmatch(r"[1-9]\d{0,4}Gi", str(be.get("prometheus_storage", "100Gi"))):
            err("backend.prometheus_storage", "예: 100Gi")
        if not isinstance(be.get("amp_mirror", False), bool):
            err("backend.amp_mirror", "켜기 또는 끄기")
    mon = draft.get("monitoring") or {}
    if mon.get("default_grade", "gold") not in GRADES:
        err("monitoring.default_grade", "gold/silver/bronze/none")
    if mon.get("cloudwatch_mode", "off") not in CW_MODES:
        err("monitoring.cloudwatch_mode", "off/exclusive/essential/full")
    try:
        replicas = int(mon.get("default_replicas", 2))
        if isinstance(mon.get("default_replicas"), bool) or str(replicas) != str(mon.get("default_replicas", 2)) or replicas < 1:
            raise ValueError
    except (TypeError, ValueError):
        replicas = 2
        err("monitoring.default_replicas", "1 이상의 정수")
    if mon.get("exporter_ha", True) and replicas < 2:
        err("monitoring.default_replicas", "HA를 켜면 2 이상")
    if mon.get("exporter_ha", True) and node_sizes.get("node_count", replicas + 1) < replicas + 1:
        # exporter 2개는 서로 다른 노드에만 뜬다(required anti-affinity). 노드가 replicas 수뿐이면 롤링 업데이트 때
        # 새 Pod가 들어갈 노드가 없어 배포가 멈춘다 (2026-11-04 실측: 노드 2개에서 Pending)
        err("eks.node_count", f"Exporter HA에서는 노드가 replicas+1({replicas + 1}) 이상이어야 다시 배포할 수 있습니다")
    dbs = draft.get("databases") or []
    if not dbs and not draft.get("dynamodb"):
        err("databases", "모니터링할 DB를 1개 이상 고르세요")
    if draft.get("dynamodb") and mon.get("cloudwatch_mode", "off") == "off":
        err("monitoring.cloudwatch_mode", "DynamoDB는 CloudWatch 경로라 off가 아니어야 합니다")
    discovery = (draft.get("addons") or {}).get("auto-discovery") or {}
    if discovery.get("enabled") and not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9./_:-]+@sha256:[0-9a-f]{64}", discovery.get("image", "")
    ):
        err("addons.auto-discovery.image", "자동 발견에는 registry/repo@sha256:64자리 해시 형식의 이미지가 필요합니다")
    daily = (draft.get("addons") or {}).get("daily-reporting") or {}
    if daily.get("enabled"):
        project, account, region = draft.get("project_name") or "", draft.get("aws_account_id") or "", draft.get("aws_region") or ""
        prefix = DAILY_IMAGE_FORMAT.format(account=account, region=region, project=project)
        image = daily.get("image", "")
        if not isinstance(image, str) or not re.fullmatch(re.escape(prefix) + r"[0-9a-f]{64}", image):
            err("addons.daily-reporting.image", f"일일 보고 수집기 이미지는 {prefix}<64자리 해시> 형식이어야 합니다. "
                "'이미지 준비'가 기록한 값이나 같은 ECR 저장소에 직접 올린 digest만 쓸 수 있습니다 (중앙 콘솔이 다른 이미지를 거부합니다)")
        unavailable = daily_reporting_unavailable()
        if unavailable:
            err("addons.daily-reporting", unavailable)
        if len(f"{project}-daily-{account}-{region}") > 63:
            err("addons.daily-reporting", "일일 보고 S3 버킷 이름(<프로젝트>-daily-<계정>-<리전>)이 63자를 넘습니다. 프로젝트 이름을 줄이세요")
        if len(f"{project}-{eks.get('cluster_name') or ''}-daily-reporting-role") > 64:
            err("addons.daily-reporting", "일일 보고 IAM 역할 이름(<프로젝트>-<클러스터>-daily-reporting-role)이 64자를 넘습니다. 프로젝트나 클러스터 이름을 줄이세요")
    seen = set()
    for i, db in enumerate(dbs):
        f = f"databases[{i}]"
        eng = db.get("engine")
        if eng not in ENGINE_KEYS:
            err(f + ".engine", "지원하지 않는 엔진")
            continue
        name = db.get("name") or ""
        if not NAME_RE.match(name):
            err(f + ".name", "소문자·숫자·하이픈 (쿠버네티스 이름으로 쓰임)")
        if (eng, name) in seen:
            err(f + ".name", "같은 엔진에 같은 이름이 있습니다")
        seen.add((eng, name))
        if not HOST_RE.match(str(db.get("endpoint") or "")):
            err(f + ".endpoint", "호스트 이름 형식의 엔드포인트")
        if db.get("port") not in (None, ""):
            try:
                if not 1 <= int(db["port"]) <= 65535:
                    raise ValueError
            except (TypeError, ValueError):
                err(f + ".port", "1~65535")
        if "database" in db:
            if eng != "sqlserver":
                err(f + ".database", "대상 DB는 SQL Server에만 지정할 수 있습니다")
            elif db["database"] and not SQLSERVER_DATABASE_RE.fullmatch(db["database"]):
                err(f + ".database", "영문·숫자·_ . - 만, 첫 글자는 영문·숫자·_, 128자 이내")
        if eng == "oracle" and db.get("service_name") and not SERVICE_RE.match(db["service_name"]):
            err(f + ".service_name", "Oracle 서비스 이름 형식")
        if eng == "redis":
            if db.get("secret_arn") and not SECRET_ARN_RE.match(db["secret_arn"]):
                err(f + ".secret_arn", "Secrets Manager ARN 형식")
        else:
            if not USER_RE.match(db.get("username") or ""):
                err(f + ".username", "모니터링 계정 이름 (영문·숫자·밑줄)")
            if not SECRET_ARN_RE.match(db.get("secret_arn") or ""):
                err(f + ".secret_arn", "암호가 든 Secrets Manager ARN (값은 평문 암호)")
        if db.get("grade") and db["grade"] not in GRADES:
            err(f + ".grade", "gold/silver/bronze/none")
    for i, e in enumerate((draft.get("alerting") or {}).get("email_endpoints") or []):
        if not EMAIL_RE.match(e):
            err(f"alerting.email_endpoints[{i}]", "이메일 형식")
    return errs


def build(draft, example):
    """draft + config.example.yaml(dict) → config dict. validate()를 통과한 draft를 넣는다."""
    cfg = copy.deepcopy(example)
    cfg["project_name"] = draft["project_name"]
    cfg["aws_region"] = draft["aws_region"]
    cfg["aws_account_id"] = draft["aws_account_id"]
    eks = draft["eks"]
    cfg["eks"].update({k: eks[k] for k in ("cluster_name", "version") if eks.get(k)})
    if eks.get("mode", "create") == "create":
        cfg["eks"]["node_instance_type"] = eks["node_instance_type"]
        for k in ("node_count", "node_min", "node_max"):
            cfg["eks"][k] = int(eks[k])
    else:
        # --skip-eks keeps the current nodes. Hidden, unused creation values
        # must neither break conversion nor be recorded as applied settings.
        for k in ("node_instance_type", "node_count", "node_min", "node_max"):
            cfg["eks"].pop(k, None)
    cfg["eks"]["vpc_id"] = eks.get("vpc_id") or ""
    cfg["eks"]["subnet_ids"] = list(eks.get("subnet_ids") or [])
    be = draft.get("backend") or {}
    eks_backend = (cfg.get("backend") or {}).get("eks", {})
    # 키가 없는 초안(이 옵션이 생기기 전에 저장한 설치)은 끔으로 읽는다 — 다시 배포만으로 AMP 요금이 생기지 않게.
    mirror = be.get("type", "eks") == "eks" and be.get("amp_mirror") is True
    cfg["backend"] = {"type": be.get("type", "eks"),
                      "eks": {**eks_backend, "retention": be.get("retention", "15d"),
                              "prometheus_storage": be.get("prometheus_storage", "100Gi"),
                              "amp_mirror": {**(eks_backend.get("amp_mirror") or {}), "enabled": mirror}}}
    cfg["amp"]["workspace_name"] = draft["project_name"]
    cfg["grafana"]["workspace_name"] = draft["project_name"]
    for g in ("admin_groups", "editor_groups", "viewer_groups"):
        cfg["grafana"][g] = list((draft.get("grafana") or {}).get(g) or [])
    mon = draft["monitoring"]
    m = cfg.setdefault("monitoring", {})
    m["exporter_ha"] = bool(mon.get("exporter_ha", True))
    m["default_replicas"] = int(mon.get("default_replicas") or 2)
    m["default_grade"] = mon.get("default_grade", "gold")
    m["cloudwatch"] = {"mode": mon.get("cloudwatch_mode", "off"), "scope": mon.get("cloudwatch_scope", "declared"), "scrape_interval_seconds": 300,
                       "namespaces": {"rds": True, "elasticache": True, "dynamodb": bool(draft.get("dynamodb"))}}
    dbs = {k: [] for k in ENGINE_KEYS.values()}
    for db in draft.get("databases") or []:
        eng = db["engine"]
        port = int(db.get("port") or DEFAULT_PORTS[eng])
        if eng == "redis":
            e = {"name": db["name"], "endpoint": db["endpoint"], "port": port, "tls_enabled": bool(db.get("tls"))}
            if db.get("secret_arn"):
                e["auth_token_secret_arn"] = db["secret_arn"]
        else:
            e = {"name": db["name"], "endpoint": db["endpoint"], "port": port, "username": db["username"],
                 "password_secret_arn": db["secret_arn"]}
            if eng == "oracle":
                e["service_name"] = db.get("service_name") or "ORCL"
            if eng == "sqlserver" and db.get("database"):
                e["database"] = db["database"]
        if db.get("grade"):
            e["grade"] = db["grade"]
        dbs[ENGINE_KEYS[eng]].append(e)
    dbs["dynamodb"] = [{"table_name": "*"}] if draft.get("dynamodb") else []   # deploy.sh는 개수만 본다
    cfg["databases"] = dbs
    net = draft.get("network") or {}
    cfg["network"]["db_security_group_ids"] = list(net.get("db_security_group_ids") or [])
    cfg["network"]["create_vpc_peering"] = bool(net.get("create_vpc_peering"))
    cfg["network"]["db_vpc_ids"] = list(net.get("db_vpc_ids") or [])
    al = draft.get("alerting") or {}
    cfg["alerting"]["enabled"] = bool(al.get("enabled", True))
    cfg["alerting"]["sns_topic_name"] = f"{draft['project_name']}-alerts"
    cfg["alerting"]["email_endpoints"] = list(al.get("email_endpoints") or [])
    return cfg


def to_yaml(cfg):
    head = ("# Generated by the installer console (console/). Edit in the console, or edit this file and redeploy.\n"
            "# 설치 콘솔이 만든 파일입니다. 콘솔에서 고치거나, 이 파일을 고친 뒤 다시 배포하세요.\n")
    return head + yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, default_flow_style=False)
