"""Central console configuration domain: apply plan builder.

This module builds an explicit, whitelisted command plan and runs it through a
caller supplied runner. It never imports subprocess, never provides a default
runner and never talks to AWS, kubectl or helm by itself: tests inject a mocked
runner, and the console worker injects the real one.

Allowed argv forms (coordinated with the worker whitelist):
  bash scripts/central-sync.sh publish <engine> --version console-<32 hex>   (6 tokens, 유일한 적용 명령)
  bash scripts/central-sync.sh status <engine>                               (4 tokens, 읽기 전용)
  bash scripts/deploy-custom-metrics.sh update --tier <tier> --engine <engine>
  bash scripts/deploy-custom-metrics.sh status
  kubectl -n <namespace> get configmap <중앙 CM 고정 이름> -o json
  kubectl -n <namespace> get configmap prometheus-server -o jsonpath={.data.prometheus\\.yml}

Anything outside those forms is rejected by _guard() before execution, so a bad
plan fails locally instead of running an unreviewed command. publish 는 --version
없이 호출할 수 없다(버전 없는 게시는 승인 대조가 불가능하다).

"저장 != 배포": plan() only reads the repository. Nothing runs until
execute(plan, runner, confirm=True), which first re-checks every pinned source
hash and refuses on drift. 중앙 게시가 정확히 확인돼도 exporter 반영은 CronJob
비동기 작업이므로 scripts 섹션의 최종 상태는 published_pending 이고 verified 가
아니다. 나머지 섹션은 좁은 적용 명령이 없어 requires_redeploy 로만 보고한다.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from .collection import (CONFIG_REL, ConfigError, TIERS, prom_duration, read as read_intervals,
                         read_text, repo_root, safe_repo_path, safe_yaml, sha256_text)
from .custom_scripts import ENGINES, catalog as script_catalog
from .settings import SAVED_NOT_DEPLOYED, variant

SECTIONS = ("intervals", "scripts", "settings", "daily")
NAMESPACE = {"production": "db-monitoring", "workshop": "observability"}
PROM_JSONPATH = "jsonpath={.data.prometheus\\.yml}"
APPLY_TIMEOUT = 600
READBACK_TIMEOUT = 120

REDEPLOY_NOTE = ("이 변경은 부분 적용을 지원하지 않습니다. 사람의 승인을 받은 기본 배포 재실행으로만 반영되며 "
                 "콘솔은 절차만 제시하고 실행하지 않습니다.")


VERSION_RE = re.compile(r"console-[0-9a-f]{32}")
#: central-sync.sh status 출력에서 중앙 게시 버전을 담는 줄의 접두사(L184).
CENTRAL_VERSION_PREFIX = "중앙 게시 버전: "
#: status 는 엔진마다 "# <engine>  (중앙 게시 버전: <X>)" 한 줄만 낸다(central-sync.sh L184).
#: X 는 그 엔진 {engine}-exporter-params ConfigMap 의 SYNC_VERSION 이다. 출력에는 다른 엔진 줄과
#: deployment 표가 함께 오므로, 부분 문자열 포함이 아니라 해당 엔진 줄을 특정해 값을 정확 비교한다.
CENTRAL_VERSION_RE = re.compile(
    r"^#\s*(?P<engine>[A-Za-z0-9_-]+)\s*\(" + re.escape(CENTRAL_VERSION_PREFIX)
    + r"(?P<version>[^)]*)\)$")


def central_version(stdout, engine):
    """SYNC_VERSION that `central-sync.sh status` reports for exactly `engine`.

    Returns None when that engine has no version line at all (then nothing is proven).
    """
    for line in str(stdout).splitlines():
        found = CENTRAL_VERSION_RE.match(line.strip())
        if found and found.group("engine") == engine:
            return found.group("version").strip()
    return None

#: publish <engine> 가 소비하는 소스. 엔진 선택 하나가 그 엔진의 전 tier 를 다시 게시하므로
#: (interval-wiring.sh dbops_publish_tier_cms), 관련 소스 전체를 해시로 묶어야 무관한 파일 변경이
#: 같은 승인에 섞여 배포되는 일을 막을 수 있다.
SHARED_SOURCES = (CONFIG_REL, "scripts/central-sync.sh", "scripts/lib/interval-wiring.sh",
                  "scripts/dbops-intervals.py",
                  "scripts/render-tier-intervals.py", "scripts/lib/dbops_intervals/__init__.py",
                  "scripts/lib/dbops_intervals/config.py", "scripts/lib/dbops_intervals/render.py",
                  "scripts/lib/dbops_intervals/cli.py")

#: publish 가 실행 중 **덮어쓰는** 생성물. 소스가 아니라 산출물이므로 바인딩에서 제외한다.
#: 묶으면 publish 자체가 파일을 다시 써서 승인 후 재검증이 자기 자신 때문에 드리프트로 보인다.
#: (convert-mysql-collectors.py 가 custom-metrics/mysql/{tier}.yaml 을 읽어 sql-exporter/ 아래를
#:  "자동 생성" 헤더와 함께 다시 쓴다. SSOT 는 mysql/{tier}.yaml 과 변환 스크립트 두 개다.)
GENERATED_OUTPUTS = tuple("custom-metrics/mysql/sql-exporter/%s.yaml" % tier for tier in TIERS)

#: 엔진별로 publish 가 일으키는 추가 부수효과/바인딩 한계. 플랜 노트로 그대로 노출한다.
ENGINE_PUBLISH_NOTES = {
    "mysql": [
        "로컬 쓰기 부수효과: publish 중 convert-mysql-collectors.py 가 custom-metrics/mysql/"
        "sql-exporter/{realtime,standard,deep}.yaml 을 다시 생성해 **작업 디렉터리 파일을 덮어쓴다**. "
        "이 파일들은 산출물이므로 source_bindings 에서 제외했다(묶으면 publish 자신이 해시를 바꿔 "
        "게시 후 재검증이 가짜 드리프트로 실패한다). 바인딩된 SSOT 는 custom-metrics/mysql/"
        "{tier}.yaml 과 변환 스크립트다. 게시 후 git 작업트리에 생성 파일 변경이 남을 수 있다.",
    ],
    "postgresql": [
        "바인딩 한계: build-pg-queries.py 는 custom-metrics/postgresql/optional-*.yaml 중 어떤 것을 "
        "포함할지 환경변수(PG_OPTIONAL_QUERIES)로 고르고 캐시 초도 환경변수로 받는다. 존재하는 "
        "optional-*.yaml 전부를 해시로 묶어 승인 후 파일 변경은 막지만, 환경변수 선택값 자체는 "
        "해시로 고정되지 않는다 — 워커가 실행 환경에서 PG_* 플래그를 제거해 결정 경로에서 뺀다.",
    ],
}

#: 배치 오버레이(script-assignments.yaml)와 그 조합기는 redis 를 뺀 네 엔진의 게시 입력이다.
#: 오버레이 파일은 선택 사항이라 없을 때는 바인딩에서 빠지고, 변경안이 처음 만들 때만 proposed 로 들어온다.
ASSIGNMENT_SOURCES = ("custom-metrics/script-assignments.yaml", "scripts/lib/dbops_assignments.py")
OPTIONAL_SOURCES = ("custom-metrics/script-assignments.yaml",)

ENGINE_SOURCES = {
    "mysql": ("custom-metrics/mysql/{tier}.yaml", "scripts/convert-mysql-collectors.py"),
    # optional-*.yaml 은 build-pg-queries.py 가 glob 으로 집어오는 선택 질의 묶음이다.
    # 실제로 어느 파일이 들어가는지는 PG_OPTIONAL_QUERIES 환경변수가 고르므로 해시만으로는
    # 고정되지 않는다 — 존재하는 파일 전부를 묶어 "승인 후 변경"은 막고, 선택 자체는 워커가
    # 환경을 정리(PG_* 플래그 제거)해 결정 경로에서 빼는 것으로 처리한다.
    "postgresql": ("custom-metrics/postgresql/{tier}.yaml",
                   "custom-metrics/postgresql/optional-*.yaml", "custom-metrics/postgresql/publish-contract.json",
                   "scripts/build-pg-queries.py", "scripts/lib/pg_publish_guard.py",
                   "scripts/lib/pg_registered_sql.py"),
    "sqlserver": ("custom-metrics/sqlserver/{tier}.yaml",),
    "oracle": ("custom-metrics/oracle/{tier}.yaml", "custom-metrics/oracle/official/{tier}.yaml"),
    # F2: redis-custom-lua 는 원본 Lua + 콘솔 레지스트리를 렌더러(scripts/render-redis-lua.py → lib)로 합성한 바이트다.
    #     셋 중 하나만 바뀌어도 승인 해시가 달라져야 한다(안 묶으면 승인 뒤 레지스트리 변경이 무검증으로 게시된다).
    "redis": ("custom-metrics/redis/{tier}.yaml", "custom-metrics/redis/redis-custom-metrics.lua",
              "custom-metrics/redis/console-scripts.yaml", "scripts/render-redis-lua.py",
              "scripts/lib/dbops_redis_scripts.py"),
}
for _engine in ("mysql", "postgresql", "sqlserver", "oracle"):
    ENGINE_SOURCES[_engine] = ENGINE_SOURCES[_engine] + ASSIGNMENT_SOURCES


#: deploy-custom-metrics.sh load_config() 가 네임스페이스를 읽는 설정 키(동 스크립트 L183).
NAMESPACE_KEY = ("deployment", "namespace")


def expected_namespace(repo, kind):
    """The namespace the scripts will really use, verified fail-closed.

    deploy-custom-metrics.sh load_config() 는 주입된 NAMESPACE 환경변수를 **무조건 덮어쓴다**
    (NAMESPACE=$(yaml_get monitoring-config.yaml .deployment.namespace), L183). 따라서 환경변수를
    믿으면 플랜에 적힌 네임스페이스와 실제 적용 대상이 갈릴 수 있다. 콘솔은 환경변수를 신뢰하지
    않고 그 설정 파일 값을 직접 읽어, variant 기대값과 **정확히 같을 때만** 플랜을 만든다.
    다르거나 비어 있으면 플랜 자체를 거부한다(fail closed) — 추측해서 배포하지 않는다.
    """
    wanted = NAMESPACE[kind]
    document = safe_yaml(read_text(safe_repo_path(repo, CONFIG_REL)), CONFIG_REL)
    node = document if isinstance(document, dict) else {}
    for key in NAMESPACE_KEY:
        node = node.get(key) if isinstance(node, dict) else None
    if not isinstance(node, str) or not node.strip():
        raise ConfigError("%s 에 %s 가 없다 — 적용 대상 네임스페이스를 확정할 수 없어 플랜을 "
                          "거부한다(환경변수 NAMESPACE 는 배포 스크립트가 덮어쓰므로 근거가 "
                          "되지 못한다)." % (CONFIG_REL, ".".join(NAMESPACE_KEY)))
    if node.strip() != wanted:
        raise ConfigError("네임스페이스 불일치: %s 는 %r 인데 %s variant 기대값은 %r 이다. "
                          "배포 스크립트는 설정 파일 값을 쓰므로 환경변수로 교정되지 않는다 — "
                          "플랜을 거부한다." % (CONFIG_REL, node.strip(), kind, wanted))
    return wanted


def _central_sync(command, engine, version=None):
    argv = ["bash", "scripts/central-sync.sh", command, engine]
    if version:
        argv += ["--version", version]
    return argv


def _custom_metrics_update(tier, engine):
    return ["bash", "scripts/deploy-custom-metrics.sh", "update", "--tier", tier,
            "--engine", engine]


def _custom_metrics_status():
    return ["bash", "scripts/deploy-custom-metrics.sh", "status"]


#: 워커가 json 조회를 허용한 중앙 ConfigMap 이름(고정 집합).
CENTRAL_CM_NAMES = frozenset(
    ["%s-custom-queries-%s" % (engine, tier) for engine in ENGINES for tier in TIERS]
    + ["postgresql-custom-queries-%s" % grade for grade in ("gold", "silver", "bronze", "none")]
    + ["mysql-collectors", "mssql-collectors", "redis-custom-lua", "oracle-custom-metrics"]
    + ["%s-exporter-params" % engine for engine in ENGINES]
    + ["prometheus-server"])


def _configmap_readback(namespace, name):
    return ["kubectl", "-n", namespace, "get", "configmap", name, "-o", "json"]


def _prometheus_readback(namespace):
    return ["kubectl", "-n", namespace, "get", "configmap", "prometheus-server",
            "-o", PROM_JSONPATH]


def _guard(argv):
    """Reject any argv outside the coordinated whitelist."""
    if not isinstance(argv, list) or not all(isinstance(part, str) and part for part in argv):
        raise ConfigError("plan step argv must be a non-empty list of strings")
    if argv[:2] == ["bash", "scripts/central-sync.sh"]:
        # status 는 4토큰 읽기 전용, publish 는 --version 을 포함한 6토큰만 허용한다.
        if len(argv) == 4 and argv[2] == "status" and argv[3] in ENGINES:
            return
        if (len(argv) == 6 and argv[2] == "publish" and argv[3] in ENGINES
                and argv[4] == "--version" and VERSION_RE.fullmatch(argv[5])):
            return
    elif argv[:2] == ["bash", "scripts/deploy-custom-metrics.sh"]:
        if argv[2:] == ["status"]:
            return
        if (len(argv) == 7 and argv[2] == "update" and argv[3] == "--tier" and argv[4] in TIERS
                and argv[5] == "--engine" and argv[6] in ENGINES):
            return
    elif argv[0] == "kubectl":
        if (len(argv) == 8 and argv[1] == "-n" and argv[3:5] == ["get", "configmap"]
                and argv[5] in CENTRAL_CM_NAMES and argv[6] == "-o"
                and (argv[7] == "json"
                     or (argv[7] == PROM_JSONPATH and argv[5] == "prometheus-server"))):
            return
    raise ConfigError("plan step is outside the allowed command whitelist: %s" % " ".join(argv[:4]))


#: readback 단계가 낼 수 있는 증거 강도.
#:   exact   — 기대값을 해당 객체에서 유일하게 특정해 대조했다. 이것만 verified 로 집계한다.
#:   partial — 명령 출력 안에 기대 문자열이 있는지만 봤다. 어느 job/객체인지 특정하지 못한다.
#:   none    — 반환코드만 봤다. 내용 증거가 아니다.
EVIDENCE = ("exact", "partial", "none")


def _step(ident, kind, purpose, argv, cwd, timeout, expect=None):
    _guard(argv)
    if expect and expect.get("verifies") not in (None,) + EVIDENCE:
        raise ConfigError("unknown evidence level")
    return {"id": ident, "kind": kind, "purpose": purpose, "argv": list(argv), "cwd": cwd,
            "timeout": timeout, "expect": expect or {"returncode": 0}}


def _scope(payload, key, allowed, default):
    if not isinstance(payload, dict):
        return list(default)
    raw = payload.get(key)
    if raw is None:
        return list(default)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ConfigError("%s must be a list" % key)
    picked = [item for item in raw if item in allowed]
    unknown = [str(item)[:40] for item in raw if item not in allowed]
    if unknown:
        raise ConfigError("unsupported %s: %s" % (key, ", ".join(unknown[:5])))
    return picked or list(default)



#: 왜 어떤 섹션도 원격 적용 명령을 실행하지 않는가(검증 가능성 기준).
#:   - central-sync.sh publish 는 버전 문자열을 스크립트가 직접 UTC 타임스탬프로 만들고, 실제 반영은
#:     CronJob 이 다음 주기에 수행한다(central-sync.sh L163, L171). 콘솔이 미리 계산해 대조할 수 있는
#:     내용 해시가 없다.
#:   - deploy-custom-metrics.sh status 는 사람이 읽는 표를 출력한다. 반환코드 0 은 "명령이 돌았다"는
#:     뜻일 뿐, 중앙 ConfigMap 내용이 저장본과 같다는 증거가 아니다.
#:   - Prometheus DB job 의 scrape_interval 은 deploy.sh 의 helm upgrade
#:     (extraScrapeConfigs)만 렌더링한다. 좁은 적용 명령 자체가 존재하지 않는다.
#: 따라서 plan() 은 apply 단계를 만들지 않고(live_supported=False, requires_redeploy=True),
#: 읽기 전용 readback 만 만든다. readback 은 정확한 기대값이 있을 때만 "verified" 를 낼 수 있다.
NO_EXACT_VERIFIER = ("정확한 기대값 대조가 불가능한 원격 적용은 콘솔에서 실행하지 않는다. "
                     "반환코드나 상태 표 출력만으로 '반영됨'이라고 판정하지 않는다.")


def _requested_paths(payload):
    """Accept {"path":...}, {"paths":[...]} or a list of either shape."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("paths")
    if raw is None and payload.get("path") is not None:
        raw = [payload["path"]]
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ConfigError("paths must be a list")
    out = []
    for item in raw:
        if isinstance(item, dict):
            item = item.get("path")
        out.append(item)
    return out


def _script_targets(repo, payload):
    """Map requested catalog paths to their (engine, tier) pairs."""
    paths = _requested_paths(payload)
    if paths is None:
        return [], []
    index = {row["path"]: row for row in script_catalog(repo)}
    pairs, unknown = [], []
    for item in paths:
        row = index.get(item) if isinstance(item, str) else None
        if row is None:
            unknown.append(str(item)[:60])
            continue
        pair = (row["engine"], row["tier"])
        if pair not in pairs:
            pairs.append(pair)
    if unknown:
        raise ConfigError("unknown script paths: %s" % ", ".join(unknown[:5]))
    return pairs, paths


def _intervals_plan(repo, kind, namespace, cwd, payload):
    saved = read_intervals(repo)
    proposed = {}
    for tier in TIERS:
        raw = (payload or {}).get(tier, saved.get(tier))
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ConfigError("%s interval must be an integer" % tier)
        proposed[tier] = raw
    expected = prom_duration("realtime", proposed["realtime"])
    steps = [
        _step("prometheus-readback", "readback",
              "Prometheus DB job scrape_interval 이 realtime 주기(%s)와 일치하는지 확인" % expected,
              _prometheus_readback(namespace), cwd, READBACK_TIMEOUT,
              {"returncode": 0, "contains": "scrape_interval: %s" % expected,
               "verifies": "partial"}),
    ]
    notes = [SAVED_NOT_DEPLOYED,
             "realtime 주기는 Prometheus DB job 의 scrape_interval 과 같은 값이다(기대값 %s). 그 값은 "
             "deploy.sh 의 helm upgrade 만 렌더링하므로 재배포(사람 승인)로만 반영된다."
             % expected,
             "readback 은 prometheus-server ConfigMap 출력 안에 'scrape_interval: %s' 가 있는지만 "
             "본다(증거 강도 partial). 같은 문자열이 DB job 이 아닌 다른 job 에도 있을 수 있어 어느 job "
             "인지 특정하지 못한다. 그래서 이 섹션은 결코 verified 로 집계하지 않는다." % expected,
             "standard/deep 주기와 일일 수집 정책은 화이트리스트 안에 읽기 검증 명령이 아예 없다 "
             "(ConfigMap 조회 대상이 prometheus-server 로 한정). 미검증 상태로 남는다.",
             NO_EXACT_VERIFIER]
    return steps, False, notes, True


_RENDER_CACHE = {}


def _renderer(repo):
    """Load scripts/lib/dbops_intervals in-process so the console can reproduce the exact
    content that dbops_publish_tier_cms publishes (no subprocess, no cloud call)."""
    root = str(repo_root(repo))
    if root not in _RENDER_CACHE:
        import importlib.util
        package = safe_repo_path(repo, "scripts/lib/dbops_intervals/__init__.py")
        alias = "dbops_console_intervals_%s" % sha256_text(root)[:12]
        spec = importlib.util.spec_from_file_location(
            alias, package, submodule_search_locations=[str(package.parent)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[alias] = module
        spec.loader.exec_module(module)
        _RENDER_CACHE[root] = module
    return _RENDER_CACHE[root]


#: redis-custom-lua 합성 입력(F2). central-sync.sh·interval-wiring.sh·deploy.sh 가 부르는 렌더러 CLI 와 같은 lib.render 를 쓴다.
REDIS_LUA_BASE_REL = "custom-metrics/redis/redis-custom-metrics.lua"
REDIS_LUA_REGISTRY_REL = "custom-metrics/redis/console-scripts.yaml"
REDIS_LUA_LIB_REL = "scripts/lib/dbops_redis_scripts.py"


def rendered_redis_lua(repo, proposed=None):
    """The exact redis-custom-metrics.lua text that publish puts into ConfigMap redis-custom-lua.

    렌더러 lib 를 경로로 직접 적재해(표준 라이브러리만 씀) CLI 와 같은 render(base, registry) 를 호출한다.
    레지스트리 파일이 없으면 0건으로 낮추지 않고 ConfigError(CLI 의 --registry-optional 미사용과 같은 정책).
    """
    import importlib.util
    root = str(repo_root(repo))
    package = safe_repo_path(repo, REDIS_LUA_LIB_REL)
    alias = "dbops_console_redis_lua_%s" % sha256_text(root)[:12]
    spec = importlib.util.spec_from_file_location(alias, package)
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    try:
        spec.loader.exec_module(module)
        base = safe_repo_path(repo, REDIS_LUA_BASE_REL).read_bytes()
        override = (proposed or {}).get(REDIS_LUA_REGISTRY_REL)
        registry = (override.encode("utf-8") if override is not None
                    else safe_repo_path(repo, REDIS_LUA_REGISTRY_REL).read_bytes())
        return module.render(base, registry).decode("utf-8")
    except Exception as exc:  # 렌더러 자체 예외·파일 부재를 콘솔 오류로 환산한다(실패 폐쇄).
        raise ConfigError("redis lua render failed: %s" % str(exc)[:160])
    finally:
        sys.modules.pop(alias, None)


def rendered_tier(repo, engine, tier, proposed=None):
    """The exact ConfigMap payload for <engine>-custom-queries-<tier> / <tier>.yaml."""
    relative = "custom-metrics/%s/%s.yaml" % (engine, tier)
    text = (proposed or {}).get(relative)
    if text is None:
        text = read_text(safe_repo_path(repo, relative))
    config = str(safe_repo_path(repo, CONFIG_REL))
    from . import script_assignments  # 게시 렌더 훅(render_file→compose_file)과 같은 배치 반영
    text = script_assignments.compose_for(repo, engine, tier, relative, text, proposed)
    try:
        return _renderer(repo).render(engine, tier, text, config_path=config)
    except Exception as exc:  # 렌더러의 자체 예외 타입을 콘솔 오류로 환산한다.
        raise ConfigError("tier render failed (%s/%s): %s" % (engine, tier, str(exc)[:160]))


#: 등급 → 그 등급 ConfigMap 이 담는 tier(central-sync.sh build_query_cms 와 같아야 한다).
PG_GRADE_TIERS = {"gold": ("realtime", "standard", "deep"), "silver": ("realtime", "standard"),
                  "bronze": ("realtime",), "none": ()}


def rendered_pg_grade(repo, grade, proposed=None):
    """postgresql-custom-queries-<grade> / queries.yaml 의 정확한 게시 내용.

    postgres_exporter 가 실제로 마운트해 읽는 것은 tier CM 이 아니라 이 등급 합본이다.
    저장 전 변경안(proposed)을 임시 사본에 덮어 build-pg-queries.py 를 같은 코드로 돌려 얻는다
    (subprocess·클러스터 접근 없음). 환경변수(PG_*, DBOPS_INTERVAL_CONFIG)는 게시 경로와 같게 비운다.
    """
    if grade not in PG_GRADE_TIERS:
        raise ConfigError("unsupported PG grade: %s" % str(grade)[:20])
    import importlib.util
    root = repo_root(repo)
    builder = safe_repo_path(repo, "scripts/build-pg-queries.py")
    with tempfile.TemporaryDirectory(prefix="pg-grade-") as scratch:
        for rel in ("custom-metrics", "scripts/lib/dbops_assignments.py", "scripts/lib/pg_publish_guard.py", "scripts/lib/pg_registered_sql.py", "scripts/lib/dbops_intervals"):
            source = safe_repo_path(repo, rel)
            target = os.path.join(scratch, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if source.is_dir():
                shutil.copytree(str(source), target, ignore=shutil.ignore_patterns("__pycache__"))
            elif source.is_file():
                shutil.copyfile(str(source), target)
        for rel, text in (proposed or {}).items():
            if rel.startswith("custom-metrics/") or rel == "scripts/lib/dbops_assignments.py":
                safe_repo_path(repo, rel)  # 경로 탈출 검사
                target = os.path.join(scratch, *rel.split("/"))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8", newline="") as fh:
                    fh.write(text)
        script = os.path.join(scratch, "scripts", "build-pg-queries.py")
        shutil.copyfile(str(builder), script)
        alias = "_console_pg_grade_%s" % sha256_text(scratch)[:12]
        try:
            spec = importlib.util.spec_from_file_location(alias, script)
            module = importlib.util.module_from_spec(spec)
            module.BUILD_ENV = {k: v for k, v in os.environ.items()
                                if not k.startswith("PG_") and k != "DBOPS_INTERVAL_CONFIG"}
            sys.modules[alias] = module
            try:
                spec.loader.exec_module(module)
                return module.render_text(module.build(list(PG_GRADE_TIERS[grade])))
            except SystemExit as exc:
                raise ConfigError("PG grade render failed (%s): %s" % (grade, str(exc)[:160]))
            except ConfigError:
                raise
            except Exception as exc:
                raise ConfigError("PG grade render failed (%s): %s" % (grade, str(exc)[:160]))
        finally:
            sys.modules.pop(alias, None)



def _expand_template(repo, template):
    """One source template -> concrete repo-relative candidates, in stable order."""
    if "{tier}" in template:
        return [template.format(tier=tier) for tier in TIERS]
    if "*" in template:
        parent, _, pattern = template.rpartition("/")
        base = safe_repo_path(repo, parent) if parent else repo_root(repo)
        if not base.is_dir():
            return []
        return sorted("%s/%s" % (parent, found.name) if parent else found.name
                      for found in base.glob(pattern) if found.is_file())
    return [template]


def _engine_source_paths(repo, engine):
    """Every repo file that `central-sync.sh publish <engine>` reads, in stable order.

    Generated outputs that publish rewrites are excluded on purpose (GENERATED_OUTPUTS).
    """
    paths = []
    for template in SHARED_SOURCES + ENGINE_SOURCES[engine]:
        for candidate in _expand_template(repo, template):
            if candidate in paths or candidate in GENERATED_OUTPUTS:
                continue
            if safe_repo_path(repo, candidate).is_file():
                paths.append(candidate)
    return paths


def source_bindings(repo, engine, proposed=None):
    """{repo_relative_path: sha256(utf8 normalised text)} for one engine's publish inputs.

    `proposed` ({path: content}) substitutes the not-yet-saved editor content, so the
    bindings of a plan built before saving equal the bindings recomputed after saving.
    Any other file drifting between approval and deploy changes the map and is refused.
    """
    proposed = proposed or {}
    bindings = {}
    for relative in _engine_source_paths(repo, engine):
        if relative in proposed:
            bindings[relative] = sha256_text(proposed[relative])
        else:
            bindings[relative] = sha256_text(read_text(safe_repo_path(repo, relative)))
    optional = [path for path in OPTIONAL_SOURCES if path in ENGINE_SOURCES[engine]]
    for relative in sorted(proposed):
        if relative not in bindings and relative in optional:
            bindings[relative] = sha256_text(proposed[relative])
        if relative not in bindings:
            raise ConfigError("proposed file is not an input of engine %s: %s"
                              % (engine, relative[:80]))
    return bindings


def plan_version(bindings) -> str:
    """Deterministic console version token bound to the exact approved sources."""
    digest = sha256_text("\n".join("%s %s" % (path, bindings[path]) for path in sorted(bindings)))
    return "console-" + digest[:32]


def _selected_engine(repo, payload, pairs):
    engines = sorted({engine for engine, _ in pairs})
    chosen = (payload or {}).get("engine")
    if chosen is not None:
        if chosen not in ENGINES:
            raise ConfigError("unsupported engine: %s" % str(chosen)[:40])
        if engines and engines != [chosen]:
            raise ConfigError("engine %s does not match the requested paths (%s)"
                              % (chosen, ", ".join(engines)))
        return chosen
    if len(engines) == 1:
        return engines[0]
    if len(engines) > 1:
        # 엔진 하나를 게시하면 그 엔진 전체가 다시 게시된다. 여러 엔진을 한 승인에 묶지 않는다.
        raise ConfigError("select one engine per plan (requested: %s)" % ", ".join(engines))
    return None


def _proposed_map(payload):
    raw = (payload or {}).get("proposed")
    if raw is None:
        single = (payload or {}).get("path")
        content = (payload or {}).get("content")
        if isinstance(single, str) and isinstance(content, str):
            return {single: content}
        return {}
    if not isinstance(raw, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in raw.items()):
        raise ConfigError("proposed must map repo paths to text")
    return raw


def _scripts_plan(repo, kind, namespace, cwd, payload):
    pairs, _ = _script_targets(repo, payload)
    engine = _selected_engine(repo, payload, pairs)
    notes = [SAVED_NOT_DEPLOYED,
             "어휘 검증은 UDF/프로시저 내부의 부수효과를 증명하지 못한다. 읽기 전용 DB 계정과 "
             "statement timeout 은 여전히 필수 전제다."]
    if engine is None:
        notes.append("엔진이 선택되지 않았다(payload.engine 또는 paths 필요). 적용 단계를 만들지 "
                     "않는다 — 전체 엔진으로 넓히지 않는다.")
        return [], False, notes, True, [], {}, None
    bindings = source_bindings(repo, engine, _proposed_map(payload))
    version = plan_version(bindings)
    tiers = [tier for tier in TIERS
             if safe_repo_path(repo, "custom-metrics/%s/%s.yaml" % (engine, tier)).is_file()]
    steps = [
        _step("publish-%s" % engine, "apply",
              "%s 엔진 중앙본 전체(tier %s + exporter 입력 ConfigMap)를 version=%s 로 게시"
              % (engine, "/".join(tiers) or "-", version),
              _central_sync("publish", engine, version), cwd, APPLY_TIMEOUT),
        _step("central-version-%s" % engine, "readback",
              "중앙 게시 버전이 승인된 %s 와 정확히 일치하는지 확인" % version,
              _central_sync("status", engine), cwd, READBACK_TIMEOUT,
              {"returncode": 0, "verifies": "exact",
               "central_version": {"engine": engine, "version": version}}),
    ]
    proposed = _proposed_map(payload)
    for tier in tiers:
        name = "%s-custom-queries-%s" % (engine, tier)
        expected = rendered_tier(repo, engine, tier, proposed)
        steps.append(_step("content-%s-%s" % (engine, tier), "readback",
                           "%s 의 %s.yaml 내용이 승인된 저장본 렌더 결과와 바이트 단위로 같은지 확인"
                           % (name, tier),
                           _configmap_readback(namespace, name), cwd, READBACK_TIMEOUT,
                           {"returncode": 0, "verifies": "exact",
                            "configmap_data": {"name": name, "namespace": namespace,
                                               "key": "%s.yaml" % tier,
                                               "sha256": sha256_text(expected)}}))
    if engine == "redis":
        # F2: redis-custom-lua 도 tier CM 과 같은 방식으로 승인된 저장본의 렌더 결과와 바이트 비교한다.
        expected_lua = rendered_redis_lua(repo, proposed)
        steps.append(_step("content-redis-lua", "readback",
                           "redis-custom-lua 의 redis-custom-metrics.lua 내용이 승인된 저장본(원본 Lua + 콘솔 레지스트리) "
                           "렌더 결과와 바이트 단위로 같은지 확인",
                           _configmap_readback(namespace, "redis-custom-lua"), cwd, READBACK_TIMEOUT,
                           {"returncode": 0, "verifies": "exact",
                            "configmap_data": {"name": "redis-custom-lua", "namespace": namespace,
                                               "key": "redis-custom-metrics.lua",
                                               "sha256": sha256_text(expected_lua)}}))
        try:
            params = _renderer(repo).engine_scrape_params("redis", path=str(safe_repo_path(repo, CONFIG_REL)), required=True)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        steps.append(_step("scrape-params-redis", "readback",
                           "중앙 Redis scrape 설정 확인(실제 target 주기는 미검증)",
                           _configmap_readback(namespace, "redis-exporter-params"), cwd, READBACK_TIMEOUT,
                           {"returncode": 0, "verifies": "partial",
                            "configmap_data": {"name": "redis-exporter-params", "namespace": namespace,
                                               "values": {key: params.get(key) for key in ("SCRAPE_INTERVAL", "SCRAPE_TIMEOUT")}}}))
        notes.append("Redis scrape 설정의 중앙 CM만 확인합니다. 새 Prometheus relabel 및 propagate 설치·target annotation 반영은 별도이며 실제 수집 주기는 미검증입니다.")
    if engine == "postgresql":
        # exporter 가 실제로 읽는 것은 등급 합본이다. tier CM 만 확인하면 주기/스크립트가 exporter 까지
        # 갔다는 증거가 못 된다 → 등급 4벌의 queries.yaml 을 같은 생성기 결과와 바이트 단위로 대조한다.
        for grade in PG_GRADE_TIERS:
            name = "postgresql-custom-queries-%s" % grade
            expected = rendered_pg_grade(repo, grade, proposed)
            steps.append(_step("content-postgresql-grade-%s" % grade, "readback",
                               "%s 의 queries.yaml(exporter 소비본)이 승인된 저장본 병합 결과와 바이트 단위로 같은지 확인"
                               % name,
                               _configmap_readback(namespace, name), cwd, READBACK_TIMEOUT,
                               {"returncode": 0, "verifies": "exact",
                                "configmap_data": {"name": name, "namespace": namespace,
                                                   "key": "queries.yaml",
                                                   "sha256": sha256_text(expected)}}))
    notes[1:1] = [
        "범위 경고: 운영 반영은 개별 주기가 아니라 **엔진 단위**입니다. %s 를 게시하면 해당 엔진의 "
        "초·분·시간 설정과 수집기 입력 전체를 현재 저장된 구성으로 다시 게시합니다. 선택한 파일만 바뀌는 것이 아닙니다." % engine,
        "이 변경안은 해당 엔진의 게시 원본 %d개를 함께 확인합니다. 승인 뒤 하나라도 바뀌면 운영 반영 전에 "
        "중단해 승인하지 않은 변경의 동반 배포를 막습니다." % len(bindings),
        "게시 버전은 승인된 원본으로 결정한 %s 입니다. 게시 후 해당 엔진의 버전과 게시된 설정 내용을 "
        "정확히 대조합니다. 이것만으로 수집기 적용은 확인되지 않습니다." % version,
        "수집기 적용은 클러스터의 예약 작업이 나중에 수행합니다. 게시 내용이 일치해도 실제 수집 확인 전에는 "
        "게시됨 · 수집 확인 안 됨으로 표시합니다. 등급별 수집기 재시작은 별도의 승인된 절차를 사람이 실행합니다.",
    ] + ENGINE_PUBLISH_NOTES.get(engine, [])
    manual = [{"engine": engine, "tier": tier,
               "update": _custom_metrics_update(tier, engine)} for engine, tier in pairs]
    return steps, True, notes, True, manual, bindings, version


def _settings_plan(repo, kind, namespace, cwd, payload):
    all_groups = ("grades", "ai_trigger", "platform")
    values = (payload or {}).get("values")
    if isinstance(values, dict) and values:
        groups = []
        for key in values:
            key = str(key)
            group = ("grades" if key.startswith("grades.")
                     else "ai_trigger" if key.startswith("ai_trigger.") else "platform")
            if group not in groups:
                groups.append(group)
    else:
        groups = _scope(payload, "groups", all_groups, all_groups)
    notes = [SAVED_NOT_DEPLOYED]
    manual = []
    if "grades" in groups:
        pairs, _ = _script_targets(repo, payload)
        for engine, tier in pairs:
            manual.append({"engine": engine, "tier": tier,
                           "update": _custom_metrics_update(tier, engine)})
        notes.append("등급별 tier 집합은 deploy-custom-metrics.sh update 로 반영된다. 적용 결과를 "
                     "내용 단위로 대조할 수 있는 읽기 명령이 없어 콘솔은 실행하지 않는다.")
    if "ai_trigger" in groups:
        notes.append("ai_trigger 설정은 AI 에이전트 재시작이 필요하다. 좁은 적용 명령이 없다.")
    if "platform" in groups:
        notes.append(REDEPLOY_NOTE if kind == "production" else
                     "Workshop 환경변수는 워크숍 배포 스크립트(deploy-all.sh)가 시작 시 읽는다. "
                     "그 스크립트가 없는 트리에서는 저장된 값이 배포에 반영되지 않는다.")
    notes.append(NO_EXACT_VERIFIER)
    return [], False, notes, True, manual


def _daily_plan(repo, kind, namespace, cwd, payload):
    state = read_intervals(repo)
    notes = [SAVED_NOT_DEPLOYED,
             "일일 수집 정책은 배포 스크립트가 자동 반영하지 않는다. 사람이 별도로 "
             "python3 scripts/daily-collection.py apply --config custom-metrics/monitoring-config.yaml "
             "--approve 를 실행해야 클러스터에 반영된다. 이 CLI 는 콘솔 워커 화이트리스트에 없으므로 "
             "콘솔은 플랜만 제시한다(사람 실행).",
             NO_EXACT_VERIFIER]
    if not state.get("daily_ready"):
        notes.append("현재 일일 수집은 활성 조건을 만족하지 않는다: %s"
                     % "; ".join(str(item)[:120] for item in state.get("daily_blockers") or []))
    return [], False, notes, True


def plan(repo, section, payload=None) -> dict:
    """Build the apply plan for one configuration section. Reads only; runs nothing.

    Only the `scripts` section can emit an executable apply step, and only when one
    engine is explicitly selected. That step is
    `central-sync.sh publish <engine> --version console-<32hex>`, whose scope is the
    WHOLE engine (every tier ConfigMap plus the engine's exporter input ConfigMaps), not
    the single edited file. The plan therefore pins `source_bindings`
    ({repo_relative_path: sha256}) for every file that publish reads, and execute()
    refuses to run if any of them drifted after approval.

    intervals / settings / daily stay plan-only (requires_redeploy=True): their
    reflection path is deploy.sh or a CronJob outside the whitelist.
    """
    if section not in SECTIONS:
        raise ConfigError("unknown section: %s" % str(section)[:40])
    root = repo_root(repo)
    kind = variant(root)
    namespace = expected_namespace(root, kind)
    cwd = str(root)
    manual, bindings, version, engine = [], {}, None, None
    if section == "intervals":
        steps, live, notes, requires_redeploy = _intervals_plan(root, kind, namespace, cwd, payload)
    elif section == "scripts":
        (steps, live, notes, requires_redeploy, manual,
         bindings, version) = _scripts_plan(root, kind, namespace, cwd, payload)
        engine = (payload or {}).get("engine") or (manual[0]["engine"] if manual else None)
    elif section == "settings":
        steps, live, notes, requires_redeploy, manual = _settings_plan(root, kind, namespace,
                                                                       cwd, payload)
    else:
        steps, live, notes, requires_redeploy = _daily_plan(root, kind, namespace, cwd, payload)
    applies = [step for step in steps if step["kind"] == "apply"]
    return {"section": section, "variant": kind, "namespace": namespace, "repo": cwd,
            "engine": engine, "version": version, "source_bindings": bindings,
            "live_supported": live, "requires_redeploy": requires_redeploy,
            "steps": steps, "manual_commands": manual,
            "limits": {"apply_timeout": APPLY_TIMEOUT, "readback_timeout": READBACK_TIMEOUT,
                       "max_steps": len(steps), "confirm_required": True,
                       "executes_apply_steps": bool(applies),
                       "engine_wide_scope": bool(applies),
                       "bound_sources": len(bindings)},
            "notes": notes}


def _run(runner, step):
    _guard(step["argv"])
    result = runner(list(step["argv"]), cwd=step["cwd"], timeout=step["timeout"])
    if not isinstance(result, dict) or "returncode" not in result:
        raise ConfigError("runner must return a dict with returncode/stdout/stderr")
    code = result.get("returncode")
    if not isinstance(code, int):
        raise ConfigError("runner returncode must be an integer")
    stdout = str(result.get("stdout") or "")
    stderr = str(result.get("stderr") or "")
    expect = step["expect"]
    ok = code == expect.get("returncode", 0)
    evidence = expect.get("verifies") or (
        "exact" if expect.get("configmap_data") or expect.get("central_version")
        else "partial" if expect.get("contains") else "none")
    detail = None
    if ok and expect.get("central_version"):
        wanted = expect["central_version"]
        live = central_version(stdout, wanted["engine"])
        if live is None:
            ok, detail = False, "status 출력에 %s 엔진의 중앙 게시 버전 줄이 없다" % wanted["engine"]
        else:
            ok = live == wanted["version"]
            detail = ("중앙 게시 버전 일치: %s" % live[:40] if ok else
                      "중앙 게시 버전 불일치 live=%s approved=%s"
                      % (live[:40] or "-", wanted["version"][:40]))
    elif ok and expect.get("configmap_data"):
        wanted = expect["configmap_data"]
        try:
            document = json.loads(stdout) if stdout.strip() else {}
        except ValueError:
            document, ok, detail = {}, False, "ConfigMap json 파싱 실패"
        if ok:
            meta = document.get("metadata") if isinstance(document, dict) else None
            meta = meta if isinstance(meta, dict) else {}
            for field in ("name", "namespace"):
                if field in wanted and meta.get(field) != wanted[field]:
                    ok, detail = False, ("조회된 ConfigMap 의 %s 가 다르다 live=%s expected=%s"
                                         % (field, str(meta.get(field))[:40], wanted[field][:40]))
                    break
        if ok:
            data = document.get("data") if isinstance(document, dict) else None
            if "values" in wanted:
                if not isinstance(wanted["values"], dict) or set(wanted["values"]) != {"SCRAPE_INTERVAL", "SCRAPE_TIMEOUT"}:
                    ok, detail = False, "Redis scrape readback 형식 오류"
                if ok:
                    ok = isinstance(data, dict) and all(
                        key not in data if expected is None else data.get(key) == expected
                        for key, expected in wanted["values"].items())
                detail = ("중앙 CM 설정 일치 — 실제 target 수집 주기는 미검증(부분 증거)."
                          if ok else "중앙 CM scrape 설정 불일치")
            else:
                actual = data.get(wanted["key"]) if isinstance(data, dict) else None
                if not isinstance(actual, str):
                    ok, detail = False, "ConfigMap 에 %s 키가 없다" % wanted["key"][:40]
                else:
                    digest = sha256_text(actual)
                    ok = digest == wanted["sha256"]
                    detail = ("내용 해시 일치: %s" % digest[:16] if ok else
                              "내용 해시 불일치 live=%s approved=%s"
                              % (digest[:16], wanted["sha256"][:16]))
    elif ok and expect.get("contains"):
        ok = expect["contains"] in stdout
        if not ok:
            detail = "expected %r in output" % expect["contains"][:80]
        elif evidence == "partial":
            detail = "기대 문자열은 있으나 어느 job/객체인지 특정하지 못했다 — 부분 증거."
    elif ok:
        detail = "반환코드만 확인했다 — 내용 동일성 증거가 아니다."
    return {"id": step["id"], "kind": step["kind"], "argv": list(step["argv"]),
            "returncode": code, "ok": ok, "evidence": evidence,
            "exact_match": evidence == "exact", "detail": detail,
            "stdout_tail": stdout[-2000:], "stderr_tail": stderr[-2000:]}


def _check_plan(plan_doc):
    if not isinstance(plan_doc, dict) or plan_doc.get("section") not in SECTIONS:
        raise ConfigError("invalid plan")
    steps = plan_doc.get("steps")
    if not isinstance(steps, list):
        raise ConfigError("invalid plan steps")
    bindings = plan_doc.get("source_bindings") or {}
    for step in steps:
        if not isinstance(step, dict) or step.get("kind") not in ("apply", "readback"):
            raise ConfigError("invalid plan step")
        if step["kind"] == "apply":
            if plan_doc.get("section") != "scripts":
                raise ConfigError("only the scripts section may carry an apply step")
            if not bindings or not VERSION_RE.fullmatch(str(plan_doc.get("version") or "")):
                raise ConfigError("an apply step needs source_bindings and a console version")
            argv = step.get("argv") or []
            if "--version" not in argv or argv[argv.index("--version") + 1] != plan_doc["version"]:
                raise ConfigError("apply step version does not match the approved plan version")
        _guard(step.get("argv"))
    return steps


def _check_bindings(plan_doc):
    """Recompute the pinned source hashes and refuse on any drift before running."""
    bindings = plan_doc.get("source_bindings") or {}
    if not bindings:
        return []
    engine, repo = plan_doc.get("engine"), plan_doc.get("repo")
    if engine not in ENGINES or not repo:
        raise ConfigError("plan is missing the engine or repo needed to re-check sources")
    current = source_bindings(repo, engine)
    drifted = sorted(set(bindings) ^ set(current))
    drifted += sorted(path for path in set(bindings) & set(current)
                      if bindings[path] != current[path])
    if drifted:
        raise ConfigError("approved sources changed — refusing to publish: %s"
                          % ", ".join(path[:60] for path in sorted(set(drifted))[:5]))
    if plan_doc.get("version") != plan_version(current):
        raise ConfigError("plan version does not match its source bindings")
    return sorted(current)


def _evidence_summary(readback):
    return {level: sum(1 for item in readback if item["evidence"] == level) for level in EVIDENCE}


def _aggregate(readback, empty_status):
    """Aggregate a readback result set. Only all-exact-and-ok yields "verified"."""
    if not readback:
        return empty_status
    if not all(item["ok"] for item in readback):
        return "failed"
    if all(item["evidence"] == "exact" for item in readback):
        return "verified"
    if any(item["evidence"] == "partial" for item in readback):
        return "partial"
    return "requires_redeploy"


def _readback(steps, runner):
    return [_run(runner, step) for step in steps if step["kind"] == "readback"]


def execute(plan, runner, *, confirm=False) -> dict:
    """Run the plan: source-binding re-check, then apply steps, then readback.

    confirm=False calls the runner zero times. Drift in any pinned source raises before
    the first command. A successful publish whose central version and ConfigMap content
    hashes match exactly still returns "published_pending", never "verified": exporter
    propagation is done asynchronously by the CronJob and the console cannot prove it.
    """
    steps = _check_plan(plan)
    notes = list(plan.get("notes") or [])
    if not confirm:
        return {"status": "not_executed", "steps": [], "readback": [],
                "notes": notes + ["confirm=True 없이는 어떤 명령도 실행하지 않는다."]}
    if not callable(runner):
        raise ConfigError("runner must be callable")
    bound = _check_bindings(plan)
    applies = [step for step in steps if step["kind"] == "apply"]
    applied = []
    for step in applies:
        result = _run(runner, step)
        applied.append(result)
        if not result["ok"]:
            return {"status": "failed", "steps": applied, "readback": [],
                    "bound_sources": bound,
                    "notes": notes + ["게시 단계 실패로 중단했다. readback 을 실행하지 않았다."]}
    readback = _readback(steps, runner)
    if applied:
        status = "published_pending" if all(item["ok"] for item in readback) else "failed"
        notes = notes + [
            "중앙 게시는 실행했습니다. 중앙 버전과 게시 내용이 정확히 일치해도 수집기 적용은 "
            "예약 작업이 담당하므로 아직 확인할 수 없습니다 — 상태는 published_pending 입니다.",
            NO_EXACT_VERIFIER]
    else:
        status = _aggregate(readback, "requires_redeploy")
        notes = notes + [REDEPLOY_NOTE, NO_EXACT_VERIFIER]
    return {"status": status, "steps": applied, "readback": readback,
            "bound_sources": bound, "evidence": _evidence_summary(readback), "notes": notes}


def verify(plan, runner) -> dict:
    """Run only the readback steps of a plan (read-only, never applies)."""
    steps = _check_plan(plan)
    if not callable(runner):
        raise ConfigError("runner must be callable")
    readback = _readback(steps, runner)
    status = _aggregate(readback, "not_executed")
    notes = list(plan.get("notes") or []) + [SAVED_NOT_DEPLOYED]
    if status == "verified" and any(step["kind"] == "apply" for step in steps):
        # 중앙본이 정확히 일치해도 exporter 반영(CronJob 비동기)은 증명되지 않았다.
        status = "published_pending"
        notes.append("중앙본은 승인된 내용과 정확히 일치합니다. 다만 수집기 적용은 예약 작업이 수행하므로 "
                     "아직 확인할 수 없어 게시됨 · 수집 확인 안 됨으로 표시합니다.")
    return {"status": status, "steps": [], "readback": readback,
            "evidence": _evidence_summary(readback), "notes": notes}
