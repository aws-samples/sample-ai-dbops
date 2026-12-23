"""운영 반영 for 수집 주기 and 수집 스크립트 배치 (environment: schedules / assignments).

Both settings reach a cluster through the same path the `scripts` section already
uses: `scripts/central-sync.sh publish <engine> --version console-<hash>`, which
re-publishes that engine's central ConfigMaps from the saved workspace, followed
by the exact read-back of apply_config. This module only decides which engines a
change concerns and runs those existing plans one engine at a time.

Scope that the operator must know (also written into the plan notes):
  - a publish is per engine and publishes the whole saved configuration of that
    engine, not only the edited row;
  - exporters pick the new ConfigMaps up through the custom-metrics-propagate
    CronJob, so a successful publish is "published_pending", never "verified";
  - the Prometheus scrape interval follows the installer's deployment, not this
    publish.
Only the production layout (a workspace with the deployed config.yaml) publishes.
"""
from . import apply_config
from .collection import ConfigError, read as read_intervals, read_text, safe_repo_path, safe_yaml
from .settings import variant

#: Engines whose tier files carry an interval / placement that publish renders.
ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "redis")
CONFIG_KEYS = {"aurora_mysql": "mysql", "rds_mysql": "mysql", "aurora_postgresql": "postgresql",
               "rds_postgresql": "postgresql", "rds_sqlserver": "sqlserver", "rds_oracle": "oracle",
               "elasticache_redis": "redis"}
KINDS = ("schedules", "assignments")
PREFLIGHT_TIMEOUT = 60

NOTE_SCOPE = ("운영 반영은 엔진 단위입니다. 선택된 엔진의 중앙 ConfigMap 전체를 현재 저장된 구성으로 다시 게시합니다 "
              "(이 변경에서 고친 항목만 바뀌는 것이 아닙니다).")
NOTE_PENDING = ("게시가 확인되어도 수집기 적용은 클러스터의 예약 작업이 다음 주기에 수행합니다. "
                "그래서 결과는 '게시됨 · 수집 확인 안 됨'이며 '검증됨'이 아닙니다.")
NOTE_SCRAPE = ("초 단위 주기를 바꿔도 Prometheus 의 수집(scrape) 주기는 바뀌지 않습니다. 그 값은 설치 마법사의 "
               "배포 설정이며 [설치 · 배포]에서 다시 배포할 때 적용됩니다.")
NOTE_REDEPLOY = ("설치 마법사에서 기본 배포나 '저장된 설정 적용'을 다시 실행하면 중앙 ConfigMap 이 마법사의 기본 내용으로 "
                 "다시 게시됩니다. 그 뒤에는 이 운영 반영을 다시 실행하세요.")
NOTE_SAVED = "저장은 관리 작업공간의 파일만 바꿉니다. 클러스터에는 저장 뒤 '운영 반영'으로 게시합니다."
NOTE_DAILY = "일일 수집 시각은 클러스터에 게시하는 경로가 없습니다. 저장만 됩니다."
NOTE_NO_ENGINE = "배포된 구성에 이 변경이 적용될 DB 엔진이 없어 게시할 대상이 없습니다. 저장만 됩니다."
NOTE_REDIS_LUA = ("Redis 등록 게시는 레지스트리를 렌더러로 적용한 Lua 를 중앙 ConfigMap redis-custom-lua 로 올리고 그 내용 해시를 "
                  "정확 대조합니다. exporter 가 새 Lua 를 적재해 지표를 내보내는지는 이 게시가 증명하지 않습니다(부분 증거/미검증).")
NOTE_REDIS_NOT_DEPLOYED = ("배포된 구성(config.yaml)의 모니터링 대상에 Valkey/Redis(elasticache_redis)가 없습니다. 게시는 중앙 ConfigMap 만 "
                           "갱신하며 이를 읽는 exporter 가 없으면 수집에는 영향이 없습니다.")


def deployed_engines(repo):
    """Engines the deployed configuration monitors, in ENGINES order. All of them if unknown."""
    try:
        document = safe_yaml(read_text(safe_repo_path(repo, "config.yaml")), "config.yaml") or {}
    except (ConfigError, OSError):
        return list(ENGINES)
    found = set()
    databases = document.get("databases") if isinstance(document, dict) else None
    for key, engine in CONFIG_KEYS.items():
        if isinstance(databases, dict) and databases.get(key):
            found.add(engine)
    discovery = ((document.get("monitoring") or {}).get("auto_discovery") or {}) if isinstance(document, dict) else {}
    if isinstance(discovery, dict) and discovery.get("enabled"):
        found.update(engine for engine in discovery.get("enabled_engines") or [] if engine in ENGINES)
    return [engine for engine in ENGINES if engine in found]


def engines_for(repo, payload):
    """(engines to publish, notes) for one environment payload."""
    kind = payload.get("kind")
    if kind == "assignments":
        named = {item.get("engine") for item in payload.get("items") or [] if isinstance(item, dict)}
        scope = payload.get("engine")
        if scope:
            named.add(scope)
        return [engine for engine in ENGINES if engine in named], []
    if kind != "schedules":
        return [], []
    tiers = payload.get("tiers")
    notes = []
    if isinstance(tiers, dict) and tiers.get("realtime") is not None:
        try:
            saved = read_intervals(repo).get("realtime")
        except (ConfigError, OSError):
            saved = None
        # 공통 주기 화면은 세 값을 함께 보낸다 — 초 단위 값이 실제로 달라질 때만 안내한다.
        if payload.get("engine") is not None or tiers["realtime"] != saved:
            notes.append("Valkey / Redis의 실제 scrape 주기는 redis-exporter-params → propagate → pod annotation → Prometheus relabel로 반영됩니다. 새 relabel/propagate가 설치되어야 하며 중앙 CM 확인만으로 실제 주기를 증명하지 않습니다." if payload.get("engine") == "redis" else NOTE_SCRAPE)
    if payload.get("engine") is not None:
        if not isinstance(tiers, dict):
            return [], [NOTE_DAILY]
        return [engine for engine in ENGINES if engine == payload["engine"]], notes
    if "daily" in payload and tiers is None and "engine_tiers" not in payload:
        return [], [NOTE_DAILY]
    engines = deployed_engines(repo)
    per_engine = payload.get("engine_tiers")
    if tiers is None and isinstance(per_engine, dict):
        engines = [engine for engine in ENGINES if engine in per_engine]
    return engines, notes + ([] if engines else [NOTE_NO_ENGINE])


def attach(repo, payload, files, plan):
    """Add the publish part to an environment plan. Deterministic for a given repo state."""
    if not isinstance(payload, dict) or payload.get("kind") not in KINDS or not files:
        return plan
    if variant(repo) != "production":
        return plan
    engines, notes = engines_for(repo, payload)
    namespace = apply_config.NAMESPACE["production"]
    out = dict(plan)
    out["notes"] = list(plan.get("notes") or []) + notes
    if not engines:
        return out
    out["live_supported"] = True
    # "운영 반영은 재배포가 필요하다"는 일반 안내는 이 변경에는 맞지 않는다 — 게시 경로가 있다.
    from .environment import NOTE_DEPLOY
    out["notes"] = [NOTE_SAVED if note == NOTE_DEPLOY else note for note in out["notes"]]
    out["notes"] += [NOTE_SCOPE, NOTE_PENDING, NOTE_REDEPLOY]
    out["publish"] = {
        "engines": engines, "namespace": namespace,
        "commands": ["NAMESPACE=%s bash scripts/central-sync.sh publish %s" % (namespace, engine)
                     for engine in engines],
        "verify": ["NAMESPACE=%s bash scripts/central-sync.sh status %s" % (namespace, engine)
                   for engine in engines]}
    return out


def attach_registration(repo, plan, files):
    """Redis INFO_FIELD 등록 변경안에만 게시 계획을 붙인다.

    조건은 사용자 payload 가 아니라 서버가 만든 plan(kind="script_registration", engine="redis")으로만 판정한다.
    environment 의 attach()/KINDS 는 건드리지 않는다. publish.expect 에 승인된 '저장 후' 기대값을 묶어 두고,
    execute() 가 클러스터에 접근하기 전에 현재 게시 계획과 대조한다(post-save 바인딩)."""
    if (not isinstance(plan, dict) or plan.get("kind") != "script_registration" or plan.get("engine") != "redis"
            or not files):
        return plan
    if variant(repo) != "production":
        return plan
    namespace = apply_config.NAMESPACE["production"]
    out = dict(plan)
    out["live_supported"] = True
    out["notes"] = list(plan.get("notes") or []) + [NOTE_SCOPE, NOTE_PENDING, NOTE_REDEPLOY, NOTE_REDIS_LUA]
    if "redis" not in deployed_engines(repo):
        out["notes"].append(NOTE_REDIS_NOT_DEPLOYED)
    out["publish"] = {
        "engines": ["redis"], "namespace": namespace,
        "commands": ["NAMESPACE=%s bash scripts/central-sync.sh publish redis" % namespace],
        "verify": ["NAMESPACE=%s bash scripts/central-sync.sh status redis" % namespace],
        "expect": {"redis": {"pre_source_hash": plan["source_hash"], "after_source_hash": plan["after_source_hash"],
                             "version": plan["publish_version"],
                             "rendered_sha256": plan["rendered"]["after_sha256"]}}}
    return out


#: SQL 등록(script_registration.py)이 다루는 엔진. Redis(INFO_FIELD)는 attach_registration 이 따로 처리한다.
SQL_REGISTRATION_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
NOTE_SQL_REGISTRATION = ("SQL 등록의 운영 반영은 저장된 원본으로 그 엔진의 중앙 ConfigMap 전체를 다시 게시합니다. 콘솔은 등록한 SQL 을 "
                         "실DB 에서 실행해 보지 않습니다. 게시 뒤 exporter 의 /metrics 와 기존 지표(up)를 확인하고, 문제가 보이면 "
                         "[수집 스크립트 배치]에서 그 항목을 '사용 안 함'으로 바꿔 다시 운영 반영하세요.")
NOTE_SQL_NOT_DEPLOYED = "배포된 구성(config.yaml)에 이 엔진이 없어 게시할 대상이 없습니다. 저장만 됩니다."


def attach_sql_registration(repo, plan, files):
    """SQL 등록(사용 상태로 저장) 변경안에 그 엔진 하나의 게시 계획을 붙인다.

    판정은 서버가 만든 plan(kind="script_registration", engine in SQL 4종, enabled=True)으로만 한다.
    사용 안 함으로 등록하면 수집 결과가 바뀌지 않으므로 게시 계획을 붙이지 않는다(배치 화면에서 사용으로 바꾸면 게시된다).
    publish.expect 에는 '저장 후' 게시 입력으로 계산한 게시 버전을 묶어, 실행 직전 apply_config.plan 의 버전과 정확 대조한다."""
    if (not isinstance(plan, dict) or plan.get("kind") != "script_registration"
            or plan.get("engine") not in SQL_REGISTRATION_ENGINES or plan.get("enabled") is not True or not files):
        return plan
    if variant(repo) != "production":
        return plan
    engine = plan["engine"]
    if engine not in deployed_engines(repo):
        out = dict(plan)
        out["notes"] = list(plan.get("notes") or []) + [NOTE_SQL_NOT_DEPLOYED]
        return out
    current = apply_config.source_bindings(repo, engine)
    optional = {path for path in apply_config.OPTIONAL_SOURCES if path in apply_config.ENGINE_SOURCES[engine]}
    proposed = {change["path"]: change["after_text"] for change in files
                if change["path"] in current or change["path"] in optional}
    if not proposed:
        raise ConfigError("등록 변경안이 %s 게시 입력을 바꾸지 않습니다" % engine)
    version = apply_config.plan_version(apply_config.source_bindings(repo, engine, proposed))
    namespace = apply_config.NAMESPACE["production"]
    out = dict(plan)
    out["live_supported"] = True
    out["notes"] = list(plan.get("notes") or []) + [NOTE_SCOPE, NOTE_PENDING, NOTE_REDEPLOY, NOTE_SQL_REGISTRATION]
    out["publish"] = {
        "engines": [engine], "namespace": namespace,
        "commands": ["NAMESPACE=%s bash scripts/central-sync.sh publish %s" % (namespace, engine)],
        "verify": ["NAMESPACE=%s bash scripts/central-sync.sh status %s" % (namespace, engine)],
        "expect": {engine: {"pre_source_hash": plan["source_hash"], "after_source_hash": plan["after_source_hash"],
                            "version": version}}}
    return out


def _sql_post_save(engine, plan_doc, want):
    """승인된 '저장 후' 게시 버전(want)과 지금 apply_config 가 만든 게시 계획(plan_doc)의 버전을 대조한다(디스크 재조회 없음)."""
    problems = []
    if not want.get("version") or plan_doc.get("version") != want.get("version"):
        problems.append("version: 저장 후 게시 입력(원본 tier 파일·배치·생성기)이 승인된 기대값과 다릅니다")
    return {"engine": engine, "match": not problems, "problems": problems,
            "approved_pre_source_hash": want.get("pre_source_hash"),
            "approved_after_source_hash": want.get("after_source_hash"),
            "approved_version": want.get("version"), "post_save_version": plan_doc.get("version")}


def _post_save_binding(change, engines, plans):
    """등록 변경안(section=script_registration)은 publish.expect 가 필수이고, 있으면 엔진별로 대조한다. 다른 변경은 {}."""
    publish = (change.get("plan") or {}).get("publish") or {}
    expect = publish.get("expect")
    if change.get("section") != "script_registration":
        if expect:
            raise ConfigError("post-save 바인딩은 등록 변경안에만 정의되어 있습니다")
        return {}
    if not isinstance(expect, dict) or set(expect) != set(engines) or len(engines) != 1:
        raise ConfigError("승인된 계획에 post-save 바인딩(expect)이 없거나 게시 엔진과 다릅니다")
    engine = engines[0]
    if engine == "redis":
        from . import redis_registration
        return {"redis": redis_registration.verify_post_save(plans["redis"], expect["redis"])}
    if engine in SQL_REGISTRATION_ENGINES:
        return {engine: _sql_post_save(engine, plans[engine], expect[engine])}
    raise ConfigError("등록 게시를 지원하지 않는 엔진입니다: %s" % str(engine)[:20])


def _tag(engine, items):
    return [dict(item, engine=engine) for item in items]


def _preflight(repo, engine, namespace, runner):
    """Read one central ConfigMap of the engine before anything is written."""
    argv = apply_config._configmap_readback(namespace, "%s-exporter-params" % engine)
    apply_config._guard(argv)
    try:
        result = runner(argv, cwd=str(apply_config.repo_root(repo)), timeout=PREFLIGHT_TIMEOUT)
    except Exception as exc:  # timeout, missing kubectl, refused by the runner
        return {"id": "preflight-%s" % engine, "kind": "preflight", "argv": argv, "returncode": None,
                "ok": False, "detail": "클러스터 조회를 실행하지 못했습니다: %s" % type(exc).__name__}
    code = result.get("returncode") if isinstance(result, dict) else None
    ok = code == 0
    step = {"id": "preflight-%s" % engine, "kind": "preflight", "argv": argv, "returncode": code, "ok": ok,
            "detail": "중앙 ConfigMap 조회 성공" if ok else "중앙 ConfigMap 을 읽지 못했습니다"}
    if not ok:
        step["error_tail"] = _tail(result)
    return step


def _tail(result):
    text = ""
    if isinstance(result, dict):
        text = str(result.get("stderr") or result.get("stderr_tail") or "").strip() \
            or str(result.get("stdout") or result.get("stdout_tail") or "").strip()
    return text[-600:]


def execute(repo, change, runner):
    """Publish every engine of a saved environment change. Stops at the first failure."""
    publish = (change.get("plan") or {}).get("publish") or {}
    engines = [engine for engine in publish.get("engines") or [] if engine in ENGINES]
    steps, readback, published, bound = [], [], [], []
    binding = {}
    notes = [NOTE_SCOPE]
    try:
        if not engines:
            raise ConfigError("이 변경에는 게시할 엔진이 없습니다")
        if variant(repo) != "production":
            raise ConfigError("배포된 구성(config.yaml)이 없는 작업공간에서는 게시하지 않습니다")
        # 게시 계획(소스 해시·네임스페이스 확인)을 모두 만든 뒤에만 클러스터에 접근한다.
        namespace = apply_config.expected_namespace(apply_config.repo_root(repo), "production")
        plans = {engine: apply_config.plan(repo, "scripts", {"engine": engine}) for engine in engines}
        # 등록 변경안: 승인된 '저장 후' 상태와 지금 게시 소스가 같아야만 클러스터에 접근한다.
        binding = _post_save_binding(change, engines, plans)
        if binding and not all(row["match"] for row in binding.values()):
            return {"status": "not_executed", "steps": [], "readback": [], "published_engines": [],
                    "post_save_binding": binding,
                    "notes": notes + ["저장 뒤 게시 소스(레지스트리·렌더러·원본 Lua·게시 스크립트)가 승인된 기대값과 달라 게시하지 않았습니다. "
                                      "클러스터는 바뀌지 않았습니다. 새 변경안으로 다시 진행하세요."]}
    except ConfigError as exc:
        return {"status": "not_executed", "steps": [], "readback": [], "published_engines": [],
                "notes": notes + ["게시 계획을 만들지 못해 시작하지 않았습니다: %s" % str(exc)[:300]]}
    # Nothing is written until every engine's central ConfigMap could be read.
    for engine in engines:
        check = _preflight(repo, engine, namespace, runner)
        steps.append(dict(check, engine=engine))
        if not check["ok"]:
            return {"status": "not_executed", "steps": steps, "readback": [], "published_engines": [],
                    "notes": notes + ["클러스터 %s 네임스페이스의 %s-exporter-params ConfigMap 을 읽지 못해 게시를 "
                                      "시작하지 않았습니다. 클러스터 연결(kubeconfig·권한)과 기본 배포 상태를 확인한 뒤 "
                                      "다시 실행하세요. 클러스터는 바뀌지 않았습니다." % (namespace, engine)]}
    for engine in engines:
        plan = plans[engine]
        result = apply_config.execute(plan, runner, confirm=True)
        for step in result.get("steps", []):
            if not step.get("ok"):
                step["error_tail"] = _tail(step)
        steps += _tag(engine, result.get("steps", []))
        readback += _tag(engine, result.get("readback", []))
        bound.append({"engine": engine, "version": plan.get("version"),
                      "sources": len(result.get("bound_sources") or [])})
        if result.get("status") != "published_pending":
            return {"status": "failed", "steps": steps, "readback": readback, "published_engines": published,
                    "versions": bound, **({"post_save_binding": binding} if binding else {}),
                    "notes": notes + ["%s 게시 또는 게시 후 확인에 실패해 중단했습니다. 이미 게시된 엔진: %s. "
                                      "실제 상태를 확인하기 전에는 자동으로 다시 시도하지 않습니다."
                                      % (engine, ", ".join(published) or "없음")]}
        published.append(engine)
    return {"status": "published_pending", "steps": steps, "readback": readback,
            "published_engines": published, "versions": bound, **({"post_save_binding": binding} if binding else {}),
            "notes": notes + [NOTE_PENDING, NOTE_REDEPLOY]}
