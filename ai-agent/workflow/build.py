"""
워크플로 빌드: 단계 Lambda 패키지 + 상태 머신 정의(ASL).

산출물 (ai-agent/workflow/build/):
  - dbops-steps.zip       : 단계 Lambda (순수 Python, 외부 의존성 없음)
  - statemachine.asl.json : Investigator system prompt 를 포함한 정의
패키지 config/ 에는 Workshop 대상 목록(AWS 조회, 서버 등급 포함), 등급별 임계값, 케이스 카탈로그를 넣는다.

실행: python3 build.py   (AWS_PROFILE, AWS_REGION 필요)
환경변수: INFRA_PREFIX(기본 integrated-db-monitoring)
          ENV_NAME(기본 dbops-agent): 기반 스택(<ENV_NAME>-bootstrap)이 켠 엔진의 DB 만 대상에 넣는다.
          WORKSHOP_GRADE(기본 gold): 태그·이름 규칙으로 등급을 못 정한 대상의 등급.
            Workshop exporter 배포(scripts/db-discovery.sh)의 WORKSHOP_GRADE 기본값과 같아야 한다.
          APP_SIGNALS_ENVIRONMENT(선택, 예: eks:<cluster>/shop): Application Signals 환경 이름.
            주면 app_services.json 의 서비스가 대상(svc-<service>)으로 추가되고 상태 머신에 애플리케이션 분기가 붙는다.
            주지 않으면 대상 목록과 상태 머신 정의가 이 기능이 없을 때와 같다 (다시 빌드·배포하면 분기가 빠진다).
"""

import fnmatch
import json
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path

import boto3
import yaml

import statemachine

DIR = Path(__file__).resolve().parent
AGENT_DIR = DIR.parent
BUILD_DIR = DIR / "build"
PKG_DIR = BUILD_DIR / "package"
INFRA_PREFIX = os.environ.get("INFRA_PREFIX", "integrated-db-monitoring")
ENV_NAME = os.environ.get("ENV_NAME", "dbops-agent")
#: 엔진 → 기반 스택 Export 이름의 가운데 부분 (<ENV_NAME>-<값>ReadonlySecretArn)
ENGINE_EXPORT_KEY = {"postgresql": "Pg", "mysql": "Mysql", "sqlserver": "SqlServer"}
CATALOG_DIR = AGENT_DIR / "harness-project" / "catalog"
PROMPT = AGENT_DIR / "harness-project" / "prompts" / "investigator.md"
PLANNER = AGENT_DIR / "harness-project" / "prompts" / "planner.md"
MONITORING_CONFIG = AGENT_DIR.parent / "custom-metrics" / "monitoring-config.yaml"
GRADE_THRESHOLDS = DIR / "grade_thresholds.json"
GRADES = ("gold", "silver", "bronze", "none")
APP_SERVICES = DIR / "app_services.json"      # 조사 대상 애플리케이션 서비스 목록. 배포본의 기본값은 빈 목록이다
APP_ENVIRONMENT_RE = re.compile(r"^eks:[A-Za-z0-9_-]{1,100}/[a-z0-9-]{1,63}$")
TARGET_ID_RE = re.compile(r"[A-Za-z0-9-]{1,63}")     # intake.handler 가 받는 대상 ID 형식


def grade_rules() -> dict:
    """서버 등급 규칙 (custom-metrics/monitoring-config.yaml 과 같은 우선순위)."""
    cfg = yaml.safe_load(MONITORING_CONFIG.read_text(encoding="utf-8")) if MONITORING_CONFIG.exists() else {}
    return {"tags": cfg.get("tag_mapping") or {}, "instances": cfg.get("instances") or []}


def resolve_grade(identifier: str, tags: dict, rules: dict) -> tuple[str, str]:
    """→ (등급, 근거). monitoring:grade 태그 → Environment 태그 → 이름 패턴(마지막 '*' 제외) → WORKSHOP_GRADE.

    이름 패턴의 마지막 '*' → none 은 쓰지 않는다. Workshop 대상은 이름이 prod-/stg- 규칙에 맞지 않지만
    실제 exporter 는 WORKSHOP_GRADE(기본 gold)로 배포되므로, none 으로 두면 수집 중인 지표를 '수집 안 함'으로 오판한다.
    """
    tm = rules["tags"]
    v = tags.get(tm.get("tag_key", "monitoring:grade"), "").lower()
    if v in (tm.get("values") or {}):
        return tm["values"][v], f"tag {tm.get('tag_key')}={v}"
    v = tags.get(tm.get("fallback_tag_key", "Environment"), "").lower()
    if v in (tm.get("fallback_values") or {}):
        return tm["fallback_values"][v], f"tag {tm.get('fallback_tag_key')}={v}"
    for rule in rules["instances"]:
        if rule.get("pattern") != "*" and fnmatch.fnmatch(identifier, rule.get("pattern", "")):
            return rule["grade"], f"pattern {rule['pattern']}"
    default = os.environ.get("WORKSHOP_GRADE", "gold")
    if default not in GRADES:
        sys.exit(f"WORKSHOP_GRADE 는 {GRADES} 중 하나여야 합니다: {default}")
    return default, f"WORKSHOP_GRADE={default}"


def check_grade_thresholds(checks: dict) -> dict:
    """grade_thresholds.json 검증: 등급·점검 ID·판정 형식이 맞지 않으면 빌드 실패."""
    data = json.loads(GRADE_THRESHOLDS.read_text(encoding="utf-8"))
    ids = {c["id"] for cs in checks.values() for c in cs}
    for grade, overrides in data.get("grades", {}).items():
        if grade not in GRADES:
            sys.exit(f"grade_thresholds.json: 알 수 없는 등급 {grade}")
        for cid, o in overrides.items():
            if cid not in ids:
                sys.exit(f"grade_thresholds.json: {grade}.{cid} 는 없는 점검 ID 입니다")
            if set(o) - {"abnormal", "ratio"}:
                sys.exit(f"grade_thresholds.json: {grade}.{cid} 는 abnormal/ratio 만 바꿀 수 있습니다")
            ab, ra = o.get("abnormal"), o.get("ratio")
            if ab is not None and not (len(ab) == 2 and ab[0] in (">=", "<") and isinstance(ab[1], (int, float))):
                sys.exit(f"grade_thresholds.json: {grade}.{cid}.abnormal 은 ['>=' 또는 '<', 숫자] 입니다")
            if ra is not None and not (len(ra) == 2 and all(isinstance(x, (int, float)) and x > 0 for x in ra)):
                sys.exit(f"grade_thresholds.json: {grade}.{cid}.ratio 는 [배수, 하한] 양수입니다")
    return data


def enabled_engines(session) -> set:
    """기반 스택(<ENV_NAME>-bootstrap)이 켠 엔진: 그 엔진의 읽기 전용 계정 시크릿 Export 가 있는 엔진.

    꺼 둔 엔진의 DB 는 에이전트 계정이 없으므로 접두사가 같아도 대상에 넣지 않는다. 세 Export 가 하나도 없으면
    (기반 스택을 찾지 못한 경우) 엔진을 가리지 않는다.
    """
    names = {f"{ENV_NAME}-{key}ReadonlySecretArn": engine for engine, key in ENGINE_EXPORT_KEY.items()}
    found = set()
    for page in session.client("cloudformation").get_paginator("list_exports").paginate():
        found.update(names[e["Name"]] for e in page["Exports"] if e["Name"] in names)
    return found or set(names.values())


def discover_targets() -> dict:
    """Workshop 대상 목록. amp_label 은 exporter 가 붙이는 db_instance 라벨 값."""
    if os.environ.get("TARGET_SOURCE", "prefix") == "monitoring":
        # DB · 캐시 대상은 Lambda 가 실행 중에 읽는 목록에서 온다 (콘솔이 모니터링 대상으로 만든 파일, common.load_targets).
        # 꾸러미에는 넣지 않는다: 모니터링 대상이 늘어도 다시 빌드하지 않는다.
        return {}
    session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"),
                            region_name=os.environ.get("AWS_REGION"))
    rds, ec = session.client("rds"), session.client("elasticache")
    enabled = enabled_engines(session)
    rules = grade_rules()
    targets = {}

    def tags_of(tag_list: list) -> dict:
        return {t["Key"]: t["Value"] for t in tag_list or []}

    def add(tid: str, spec: dict, tags: dict) -> None:
        grade, basis = resolve_grade(tid, tags, rules)
        targets[tid] = {**spec, "grade": grade, "grade_basis": basis}

    for c in rds.describe_db_clusters()["DBClusters"]:
        cid = c["DBClusterIdentifier"]
        engine = {"aurora-postgresql": "postgresql", "aurora-mysql": "mysql"}.get(c["Engine"])
        if cid.startswith(INFRA_PREFIX) and engine:
            if engine not in enabled:
                continue
            # exporter 는 cluster endpoint 에 접속하고 '<prefix>-<engine>-writer' 라벨을 붙인다 (helm values 기준)
            add(cid, {"kind": "aurora_cluster", "engine": engine,
                      "amp_label": cid.removesuffix("-cluster") + "-writer"}, tags_of(c.get("TagList")))
    for d in rds.describe_db_instances()["DBInstances"]:
        iid = d["DBInstanceIdentifier"]
        if iid.startswith(INFRA_PREFIX) and d["Engine"].startswith("sqlserver"):
            if "sqlserver" not in enabled:
                continue
            add(iid, {"kind": "rds_instance", "engine": "sqlserver", "amp_label": iid}, tags_of(d.get("TagList")))
        plain = None if d.get("DBClusterIdentifier") else {"mysql": "mysql", "postgres": "postgresql"}.get(d["Engine"])
        if iid.startswith(INFRA_PREFIX) and plain and plain in enabled:
            # 클러스터가 아닌 RDS for MySQL / PostgreSQL 인스턴스 (수집기는 인스턴스 식별자를 라벨로 붙인다)
            add(iid, {"kind": "rds_instance", "engine": plain, "amp_label": iid}, tags_of(d.get("TagList")))
    for rg in ec.describe_replication_groups()["ReplicationGroups"]:
        if rg["ReplicationGroupId"].startswith(INFRA_PREFIX):
            tags = tags_of(ec.list_tags_for_resource(ResourceName=rg["ARN"]).get("TagList"))
            add(rg["ReplicationGroupId"], {"kind": "replication_group", "engine": "valkey", "amp_label": ""}, tags)
    return targets


def app_targets() -> dict:
    """애플리케이션 서비스 대상 (kind=app_service). APP_SIGNALS_ENVIRONMENT 가 없으면 빈 dict.

    AWS 를 조회하지 않는다: 서비스 목록은 app_services.json, 환경 이름은 환경변수에서만 온다.
    """
    environment = os.environ.get("APP_SIGNALS_ENVIRONMENT", "").strip()
    if not environment:
        return {}
    if not APP_ENVIRONMENT_RE.fullmatch(environment):
        sys.exit(f"APP_SIGNALS_ENVIRONMENT 는 eks:<cluster>/<namespace> 형식이어야 합니다: {environment}")
    data = json.loads(APP_SERVICES.read_text(encoding="utf-8"))
    namespace, prefix = data["namespace"], data["target_prefix"]
    if not data["services"]:
        # 빈 목록으로 빌드하면 애플리케이션 분기가 조용히 빠진다 → 멈춘다
        sys.exit(f"APP_SIGNALS_ENVIRONMENT 를 지정했지만 {APP_SERVICES.name} 에 서비스가 없습니다. "
                 "namespace 와 services 를 채운 뒤 다시 빌드하세요 (형식: ai-agent/workflow/ENTRYPOINTS.md 5절).")
    if environment.split("/", 1)[1] != namespace:
        sys.exit(f"APP_SIGNALS_ENVIRONMENT 의 네임스페이스가 app_services.json 의 namespace({namespace}) 와 다릅니다: "
                 f"{environment}")
    targets = {}
    for svc in data["services"]:
        tid = prefix + svc["name"]
        if not svc["name"] or not TARGET_ID_RE.fullmatch(tid):
            sys.exit(f"app_services.json: 대상 ID '{tid}' 는 접두사 뒤에 서비스 이름이 있고 영문·숫자·하이픈 1~63자여야 합니다")
        if tid in targets:
            sys.exit(f"app_services.json: 서비스 이름이 겹칩니다: {svc['name']}")
        targets[tid] = {"kind": "app_service", "engine": "application", "service": svc["name"],
                        "environment": environment, "namespace": namespace,
                        "depends_on": list(svc.get("depends_on") or []), "stores": list(svc.get("stores") or []),
                        "amp_label": "", "grade": "gold", "grade_basis": APP_SERVICES.name}
    return targets


def zip_dir(src: Path, out: Path) -> None:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(src.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                # 빌드마다 해시가 바뀌지 않도록 타임스탬프 고정
                info = zipfile.ZipInfo(str(f.relative_to(src)), date_time=(2020, 1, 1, 0, 0, 0))
                info.external_attr = 0o644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, f.read_bytes())


def main() -> None:
    if PKG_DIR.exists():
        shutil.rmtree(PKG_DIR)
    (PKG_DIR / "config").mkdir(parents=True)
    for f in (DIR / "src").glob("*.py"):
        shutil.copy2(f, PKG_DIR / f.name)
    # 실행 중에 읽는 대상 목록의 읽기 모듈 (진단 꾸러미와 같은 파일을 쓴다)
    shutil.copy2(AGENT_DIR / "security" / "target_registry.py", PKG_DIR / "target_registry.py")
    targets = discover_targets()
    apps = app_targets()
    if set(apps) & set(targets):
        sys.exit(f"애플리케이션 서비스 대상 ID 가 DB 대상과 겹칩니다: {sorted(set(apps) & set(targets))}")
    if apps:
        # 분기를 붙이려면 application 프롬프트가 있어야 한다. zip 을 쓰기 전에 확인한다: 뒤에서 실패하면 build/ 에
        # svc-* 대상이 든 새 zip 과 분기 없는 이전 상태 머신 정의가 함께 남는다 (같이 배포하면 안 되는 조합)
        missing = [f"application/{name}.md" for name in statemachine.APP_PROMPT_NAMES
                   if not (PROMPT.parent / "application" / f"{name}.md").is_file()]
        if missing:
            sys.exit(f"APP_SIGNALS_ENVIRONMENT 를 주면 {PROMPT.parent} 아래에 {missing} 가 있어야 합니다")
    targets.update(apps)
    (PKG_DIR / "config" / "targets.json").write_text(json.dumps({"targets": targets}, indent=1), encoding="utf-8")
    if os.environ.get("TARGET_SOURCE", "prefix") == "monitoring":
        # 조치 계정을 만든 DB (ACTION_TARGETS = <엔진>:<종류>:<식별자>,…). 계획 게이트는 이 목록의 대상에만 실행 단계를
        # 만든다 (common.action_enabled). 조사 대상은 실행 중에 늘 수 있지만 조치 계정은 배포할 때만 생긴다.
        parts = [part for part in os.environ.get("ACTION_TARGETS", "").split(",") if part]
        bad = [part for part in parts if not re.fullmatch(r"(postgresql|mysql|sqlserver):(aurora_cluster|rds_instance):[A-Za-z][A-Za-z0-9-]{0,62}", part)]
        if bad:
            sys.exit(f"ACTION_TARGETS 형식이 올바르지 않습니다: {bad}")
        (PKG_DIR / "config" / "action_targets.json").write_text(
            json.dumps({"targets": sorted(part.split(":", 2)[2] for part in parts)}, indent=1), encoding="utf-8")
    sys.path.insert(0, str(DIR / "src"))
    from checks import CHECKS  # noqa: E402  (빌드 시 점검 ID 대조용)
    thresholds = check_grade_thresholds(CHECKS)
    (PKG_DIR / "config" / "grade_thresholds.json").write_text(json.dumps(thresholds, indent=1), encoding="utf-8")
    for f in CATALOG_DIR.glob("cases_*.json"):
        shutil.copy2(f, PKG_DIR / "config" / f.name)
    zip_dir(PKG_DIR, BUILD_DIR / "dbops-steps.zip")
    statemachine.write(BUILD_DIR / "statemachine.asl.json", PROMPT.parent, app_enabled=bool(apps))
    print(f"targets: {sorted(targets)}")
    print("grades: " + ", ".join(f"{t}={v['grade']} ({v['grade_basis']})" for t, v in sorted(targets.items())))
    print(f"package: dbops-steps.zip ({(BUILD_DIR / 'dbops-steps.zip').stat().st_size // 1024} KiB), asl ok")
    if apps:
        print(f"application branch: on ({os.environ['APP_SIGNALS_ENVIRONMENT'].strip()})")


if __name__ == "__main__":
    main()
