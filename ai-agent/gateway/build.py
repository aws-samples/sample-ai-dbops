"""
Gateway 진단 도구 Lambda 빌드 스크립트.

산출물 (ai-agent/gateway/build/):
  - dbops-diag.zip     : Lambda 패키지 (arm64 / python3.12)
  - schemas/diag.json  : 도구 스키마 (Gateway 타깃 ToolSchema)

스키마는 tools/*.py 함수 시그니처(type hint)와 docstring(Args:)에서 자동 생성합니다.
패키지에는 Workshop 대상 매핑을 넣습니다 (AWS 조회 → config/db_config.yaml, config/allowed_resources.json).
리포의 config/db_config.yaml 원본은 수정하지 않습니다.

실행:
  python build.py schema                  # 스키마만 (AWS 접근 없음)
  python build.py                         # 스키마 + 패키지 (AWS 조회 필요: AWS_PROFILE, AWS_REGION)
환경변수: ENV_NAME(기본 dbops-agent), INFRA_PREFIX(기본 integrated-db-monitoring)
"""

import functools
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import types
import typing
import zipfile
from pathlib import Path

GATEWAY_DIR = Path(__file__).resolve().parent
AGENT_DIR = GATEWAY_DIR.parent
BUILD_DIR = GATEWAY_DIR / "build"
PKG_DIR = BUILD_DIR / "package"

ENV_NAME = os.environ.get("ENV_NAME", "dbops-agent")
INFRA_PREFIX = os.environ.get("INFRA_PREFIX", "integrated-db-monitoring")

# Lambda 런타임 의존성 (boto3 는 런타임 내장 사용)
LAMBDA_DEPS = ["psycopg2-binary==2.9.13", "pymysql==1.2.3", "pyyaml==6.0.3", "requests==2.34.2",
               "structlog==26.1.0", "numpy==2.5.4",
               "pglast==7.20"]  # security/sql_validator 의 EXPLAIN 전 SQL 파싱 (없으면 fail-closed 로 거부)
COPY_DIRS = ["tools", "security", "policy", "config", "promql"]
DESC_MAX = 1500


def _run(argv, **kwargs):
    """argv 를 셸 없이 실행한다 (subprocess.run 과 같은 인자 · 반환값). 목록이 아닌 argv 와 shell=True 는 거부한다."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


# ───────────────────────────── 스키마 생성 ─────────────────────────────

def _json_type(tp) -> dict:
    """Python type hint → JSON Schema(SchemaDefinition) 변환."""
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    # Optional[X] / X | None → X
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        return _json_type(non_none[0]) if non_none else {"type": "string"}
    if origin is typing.Literal:
        return {"type": "string", "enum_hint": [str(a) for a in args]}
    if origin in (list, typing.List):
        return {"type": "array", "items": _json_type(args[0]) if args else {"type": "string"}}
    if origin in (dict, typing.Dict) or tp is dict:
        return {"type": "object"}
    return {
        str: {"type": "string"},
        int: {"type": "integer"},
        float: {"type": "number"},
        bool: {"type": "boolean"},
        list: {"type": "array", "items": {"type": "string"}},
    }.get(tp, {"type": "string"})


def _parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    """docstring 에서 요약(Args: 이전)과 인자 설명을 추출."""
    doc = inspect.cleandoc(doc or "")
    summary = re.split(r"\n\s*(Args|Returns|Raises|Example)s?:\s*\n", doc)[0].strip()
    params: dict[str, str] = {}
    m = re.search(r"\nArgs:\s*\n(.*?)(\n\S[^\n]*:\s*\n|\Z)", "\n" + doc, re.S)
    if m:
        current = None
        for line in m.group(1).splitlines():
            pm = re.match(r"^\s{2,8}(\w+)(\s*\([^)]*\))?:\s*(.*)$", line)
            if pm and (current is None or len(line) - len(line.lstrip()) <= 8):
                current = pm.group(1)
                params[current] = pm.group(3).strip()
            elif current and line.strip():
                params[current] += " " + line.strip()
    return summary, params


def build_tool_schema(exposed: str, spec, func, hidden: tuple[str, ...]) -> dict:
    summary, param_docs = _parse_docstring(func.__doc__)
    hints = typing.get_type_hints(func)
    props, required = {}, []
    if spec.engine:
        # handler 가 꺼내서 대상 결속에 쓰는 인자 (함수 시그니처에는 없음)
        props["db_identifier"] = {
            "type": "string",
            "description": (f"조회할 {spec.engine} 대상의 식별자. Aurora 는 클러스터 식별자 (cluster endpoint = 현재 writer 로 접속, "
                            "클러스터를 구성하는 인스턴스의 식별자는 거부), 클러스터가 아닌 RDS 는 인스턴스 식별자"),
        }
        required.append("db_identifier")
        if spec.engine == "postgresql":
            # handler 가 꺼내서 접속할 데이터베이스로 쓰는 인자 (함수 시그니처에는 없음)
            props["database"] = {
                "type": "string",
                "description": ("접속할 데이터베이스 (기본값: postgres). PostgreSQL 서버 하나에는 데이터베이스가 여럿 있고, 테이블 · 인덱스 통계와 "
                                "실행 계획은 접속한 데이터베이스의 것만 보인다. 조사할 테이블이 있는 데이터베이스를 적는다: Health Check 결과의 "
                                "datname, 증상에 적힌 이름, 또는 get_pg_transaction_id_age 결과의 datname 목록에서 고른다. "
                                "세션 · 잠금 · 복제처럼 서버 전체를 보는 조회에는 필요 없다"),
            }
    for pname, p in inspect.signature(func).parameters.items():
        if pname in hidden:
            continue
        schema = _json_type(hints.get(pname, str))
        desc = param_docs.get(pname, "")
        enum_hint = schema.pop("enum_hint", None)
        if enum_hint:
            desc = f"{desc} (허용값: {', '.join(enum_hint)})".strip()
        if p.default is not inspect.Parameter.empty:
            desc = f"{desc} (기본값: {p.default})".strip()
        else:
            required.append(pname)
        if desc:
            schema["description"] = desc
        props[pname] = schema
    input_schema = {"type": "object", "properties": props}
    if required:
        input_schema["required"] = required
    description = f"{spec.label} {summary}".strip()[:DESC_MAX]
    return {"name": exposed, "description": description, "inputSchema": input_schema}


def generate_schemas() -> None:
    # 패키지와 동일한 import 경로 (strands 스텁 포함)
    sys.path[:0] = [str(GATEWAY_DIR / "src"), str(AGENT_DIR)]
    import importlib

    from tool_registry import TOOLS, hidden_args

    schemas = []
    for exposed, spec in TOOLS.items():
        func = getattr(importlib.import_module(spec.module), spec.func)
        schemas.append(build_tool_schema(exposed, spec, func, hidden_args(exposed)))
    out = BUILD_DIR / "schemas"
    out.mkdir(parents=True, exist_ok=True)
    (out / "diag.json").write_text(json.dumps(schemas, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"schema: diag.json ({len(schemas)} tools)")


# ───────────────────────────── Workshop 대상 매핑 ─────────────────────────────

#: 엔진 → 기반 스택 출력 이름의 앞부분 (<앞부분>ReadonlySecretArn 이 있으면 그 엔진이 켜져 있다)
_OUTPUT_KEY = {"postgresql": "Pg", "mysql": "Mysql", "sqlserver": "SqlServer"}


def _instance_engine(instance: dict) -> str | None:
    """RDS 인스턴스의 엔진 이름을 에이전트의 엔진 이름으로. 세 엔진이 아니면 None."""
    engine = instance.get("Engine") or ""
    if engine == "aurora-postgresql":
        return "postgresql"
    if engine == "aurora-mysql":
        return "mysql"
    return "sqlserver" if engine.startswith("sqlserver") else None


#: 조사 대상을 어디서 정하는가 (template.yaml 의 TargetSource 와 같은 값).
#:   prefix     : 접두사로 찾은 DB 를 꾸러미에 넣는다 (예전 동작).
#:   monitoring : 대상은 Lambda 가 실행 중에 읽는 목록(콘솔이 모니터링 대상으로 만든 파일)에서 온다. 꾸러미에는
#:                에이전트 계정을 만든 DB(ACTION_TARGETS)만 넣는다: 그 DB 는 에이전트 읽기 계정으로 조회한다.
TARGET_SOURCE = os.environ.get("TARGET_SOURCE", "prefix")
_PLAIN_RDS_ENGINE = {"mysql": "mysql", "postgres": "postgresql"}      # 클러스터가 아닌 RDS 인스턴스의 엔진 이름


def action_targets(raw: str | None = None) -> list[dict]:
    """ACTION_TARGETS (쉼표로 이은 <엔진>:<종류>:<식별자>) — 기반 스택이 에이전트 계정을 만든 DB."""
    raw = (os.environ.get("ACTION_TARGETS", "") if raw is None else raw).strip()
    items = []
    for part in [p for p in raw.split(",") if p]:
        pieces = part.split(":")
        if len(pieces) != 3 or pieces[0] not in _OUTPUT_KEY or pieces[1] not in ("aurora_cluster", "rds_instance") \
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,62}", pieces[2]):
            sys.exit("ACTION_TARGETS 의 항목은 <엔진>:<종류>:<식별자> 여야 합니다")
        items.append({"engine": pieces[0], "kind": pieces[1], "id": pieces[2]})
    return items


def account_secrets(items: list[dict], outputs: dict, role: str) -> dict:
    """조치 대상마다 그 DB 의 에이전트 계정 시크릿 → {식별자: ARN}. role: "Readonly" | "Action".

    엔진마다 첫 대상은 기반 스택의 엔진 단위 시크릿(스택 출력)을 쓴다. 같은 엔진의 그 뒤 대상(추가 대상)은 부트스트랩
    Lambda 가 <환경 이름>/db/<식별자>/<readonly|action> 으로 만든 시크릿을 쓴다. 그 시크릿에는 스택 출력이 없으므로
    엔진 단위 시크릿의 ARN 에서 앞부분(파티션 · 리전 · 계정)을 따와 이름으로 가리킨다 (Secrets Manager 는 끝의 임의
    6자를 뺀 ARN 도 받는다. 이름이 `-` 와 6자로 끝나지 않으므로 다른 시크릿과 헷갈리지 않는다).
    기반 스택이 켜지 않은 엔진의 대상은 넣지 않는다.
    """
    found, seen = {}, set()
    for item in items:
        engine = item["engine"]
        base = outputs.get(f"{_OUTPUT_KEY[engine]}{role}SecretArn")
        if not base:
            continue
        if engine not in seen:
            seen.add(engine)
            found[item["id"]] = base
        else:
            found[item["id"]] = f"{base.split(':secret:')[0]}:secret:{ENV_NAME}/db/{item['id']}/{role.lower()}"
    return found


def describe_action_target(rds, item: dict) -> dict:
    """에이전트 계정을 만든 DB 하나 → {"endpoint", "resource_ids"} (RDS 에서 지금 조회)."""
    if item["kind"] == "aurora_cluster":
        cluster = rds.describe_db_clusters(DBClusterIdentifier=item["id"])["DBClusters"][0]
        ids = [item["id"]]
        for member in cluster.get("DBClusterMembers", []):
            instance = rds.describe_db_instances(DBInstanceIdentifier=member["DBInstanceIdentifier"])["DBInstances"][0]
            ids += [instance["DBInstanceIdentifier"], instance["DbiResourceId"]]
        return {"endpoint": cluster["Endpoint"], "resource_ids": ids}
    instance = rds.describe_db_instances(DBInstanceIdentifier=item["id"])["DBInstances"][0]
    return {"endpoint": instance["Endpoint"]["Address"], "resource_ids": [item["id"], instance["DbiResourceId"]]}


def _discover_targets() -> tuple[dict, dict]:
    """AWS 에서 Workshop DB 를 조회해 (db_config targets, allowed_resources) 를 만든다."""
    import boto3

    session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"),
                            region_name=os.environ.get("AWS_REGION"))
    cfn = session.client("cloudformation")
    rds = session.client("rds")
    ec = session.client("elasticache")

    outputs = {o["OutputKey"]: o["OutputValue"] for o in
               cfn.describe_stacks(StackName=f"{ENV_NAME}-bootstrap")["Stacks"][0].get("Outputs", [])}

    targets: dict[str, dict] = {}
    db_targets: dict[str, str] = {}
    resource_ids: set[str] = set()

    if TARGET_SOURCE == "monitoring":
        listed = action_targets()
        secrets = account_secrets(listed, outputs, "Readonly")
        for item in listed:
            if item["engine"] == "sqlserver" or item["id"] not in secrets:
                continue                  # SQL Server 는 직접 조회 도구가 없다. 계정을 만들지 않은 엔진은 넣지 않는다
            found = describe_action_target(rds, item)
            targets[item["id"]] = {"engine": item["engine"], "endpoints": [found["endpoint"]], "aliases": [],
                                   "kind": item["kind"], "readonly": {"secret_arn": secrets[item["id"]]}}
            db_targets[item["id"]] = item["engine"]
            resource_ids.update(found["resource_ids"])
        return targets, {"resource_ids": sorted(resource_ids), "db_targets": db_targets}

    for c in rds.describe_db_clusters()["DBClusters"]:
        cid = c["DBClusterIdentifier"]
        if not cid.startswith(INFRA_PREFIX):
            continue
        engine = {"aurora-postgresql": "postgresql", "aurora-mysql": "mysql"}.get(c["Engine"])
        if not engine:
            continue
        key = "Pg" if engine == "postgresql" else "Mysql"
        if f"{key}ReadonlySecretArn" not in outputs:
            # 기반 스택이 이 엔진을 켜지 않았다 (EnablePostgreSQL / EnableMySQL = false): 에이전트 계정이 없으므로
            # 접두사가 같아도 대상에 넣지 않는다
            print(f"  skip {cid}: {engine} is not enabled in {ENV_NAME}-bootstrap")
            continue
        targets[cid] = {
            "engine": engine,
            "endpoints": [c["Endpoint"]],
            # 인스턴스 별칭은 두지 않는다. cluster endpoint 는 항상 현재 writer 를 가리키지만,
            # 인스턴스 이름(-writer/-reader-N)은 failover 후 실제 역할과 달라진다.
            "aliases": [],
            "readonly": {"secret_arn": outputs[f"{key}ReadonlySecretArn"]},
            # action credential 은 진단 Lambda 에 넣지 않는다 (Executor 전용)
        }
        db_targets[cid] = engine
        resource_ids.add(cid)

    for d in rds.describe_db_instances()["DBInstances"]:
        if not d["DBInstanceIdentifier"].startswith(INFRA_PREFIX):
            continue
        engine = _instance_engine(d)
        if engine and f"{_OUTPUT_KEY[engine]}ReadonlySecretArn" not in outputs:
            continue                      # 꺼 둔 엔진의 인스턴스 (클러스터 멤버 포함) 는 API 도구의 허용 대상에서도 뺀다
        plain = None if d.get("DBClusterIdentifier") else _PLAIN_RDS_ENGINE.get(d.get("Engine") or "")
        if plain:
            # 클러스터가 아닌 RDS for MySQL / PostgreSQL 인스턴스도 직접 조회 대상이다 (주소는 인스턴스 엔드포인트)
            key = f"{_OUTPUT_KEY[plain]}ReadonlySecretArn"
            if key not in outputs:
                continue
            targets[d["DBInstanceIdentifier"]] = {
                "engine": plain, "endpoints": [d["Endpoint"]["Address"]], "aliases": [], "kind": "rds_instance",
                "readonly": {"secret_arn": outputs[key]}}
            db_targets[d["DBInstanceIdentifier"]] = plain
        resource_ids.update([d["DBInstanceIdentifier"], d["DbiResourceId"]])

    for rg in ec.describe_replication_groups()["ReplicationGroups"]:
        if rg["ReplicationGroupId"].startswith(INFRA_PREFIX):
            resource_ids.add(rg["ReplicationGroupId"])
            resource_ids.update(rg.get("MemberClusters", []))

    allowed = {"resource_ids": sorted(resource_ids), "db_targets": db_targets}
    return targets, allowed


def render_config() -> None:
    import yaml

    targets, allowed = _discover_targets()
    src = AGENT_DIR / "config" / "db_config.yaml"
    cfg = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
    cfg["targets"] = targets
    cfg.pop("credentials", None)  # 레거시 단일 대상 credential 은 쓰지 않음 (예시 ARN 제거)
    cfg_dir = PKG_DIR / "config"
    (cfg_dir / "db_config.yaml").write_text(
        "# 빌드 시 생성 (ai-agent/gateway/build.py). 직접 수정하지 마세요.\n"
        + yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (cfg_dir / "allowed_resources.json").write_text(json.dumps(allowed, indent=2), encoding="utf-8")
    print(f"targets: {sorted(targets)}; resource_ids: {len(allowed['resource_ids'])}")


# ───────────────────────────── 패키지 빌드 ─────────────────────────────

def build_package() -> None:
    if PKG_DIR.exists():
        shutil.rmtree(PKG_DIR)
    PKG_DIR.mkdir(parents=True)

    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for item in (GATEWAY_DIR / "src").iterdir():
        dst = PKG_DIR / item.name
        if item.name == "__pycache__":
            continue
        shutil.copytree(item, dst, ignore=ignore) if item.is_dir() else shutil.copy2(item, dst)
    for d in COPY_DIRS:
        shutil.copytree(AGENT_DIR / d, PKG_DIR / d, ignore=ignore)
    render_config()

    # Lambda python3.12 = Amazon Linux 2023 (glibc 2.34) arm64 바이너리 휠
    _run(
        [sys.executable, "-m", "pip", "install", "--quiet", "--target", str(PKG_DIR),
         "--platform", "manylinux2014_aarch64", "--platform", "manylinux_2_28_aarch64",
         "--implementation", "cp", "--python-version", "3.12", "--only-binary=:all:", *LAMBDA_DEPS],
        check=True,
    )

    zip_path = BUILD_DIR / "dbops-diag.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(PKG_DIR.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                # 해시가 빌드마다 바뀌지 않도록 타임스탬프 고정
                info = zipfile.ZipInfo(str(f.relative_to(PKG_DIR)), date_time=(2020, 1, 1, 0, 0, 0))
                info.external_attr = 0o644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, f.read_bytes())
    print(f"package: {zip_path.name} ({zip_path.stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    BUILD_DIR.mkdir(exist_ok=True)
    generate_schemas()
    if (sys.argv[1] if len(sys.argv) > 1 else "") != "schema":
        build_package()
