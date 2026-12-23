"""dbops_console.script_assignments — 커스텀 스크립트(수집 블록)의 엔진별 tier 배치/사용 여부.

원본 tier 파일은 건드리지 않고 custom-metrics/script-assignments.yaml(오버레이)만 바꾼다.
그 파일을 실제 exporter 입력 생성기가 읽는다(scripts/lib/dbops_assignments.py 단일 구현):
  mysql      convert-mysql-collectors.py → mysql/sql-exporter/{tier}.yaml → mysql-collectors
  postgresql build-pg-queries.py --tiers → postgresql-custom-queries-<grade>
  sqlserver  render-tier-intervals.py / dbops_intervals render_file → mssql-collectors
  oracle     render-tier-intervals.py / dbops_intervals render_file (oracle/official) → oracle-custom-metrics
  redis      미지원(Lua 안전성 판정 불가, tier yaml 은 exporter 미소비)

변경안은 조합 결과(이동해 온 블록 포함)를 custom_scripts 의 엔진별 스키마·읽기 전용 SQL 검증으로
다시 통과시켜야 만들어진다. source_hash(설정+원본 tier 파일+생성기 해시)가 읽은 시점과 다르면 거부한다.
"""
from __future__ import annotations

from . import custom_scripts as CS
from .collection import (ConfigError, file_change, load_repo_module, read_text, safe_repo_path,
                         safe_yaml, safe_yaml_all, sha256_text)

CONFIG_REL = "custom-metrics/script-assignments.yaml"
GENERATOR_REL = "scripts/lib/dbops_assignments.py"
CONVERT_REL = "scripts/convert-mysql-collectors.py"
MYSQL_GENERATED = "custom-metrics/mysql/sql-exporter/%s.yaml"
TIERS = ("realtime", "standard", "deep")
MAX_ITEMS = 1000
ITEM_KEYS = {"engine", "script_id", "tier", "enabled"}
#: UI 가 read() 행을 그대로 돌려보낼 때 함께 오는 표시 전용 필드(값은 무시하고 서버가 다시 계산).
DISPLAY_KEYS = {"label", "source_tier", "path", "supported", "reason"}
TIER_RANK = {"realtime": 0, "standard": 1, "deep": 2}
REDIS_LUA = "custom-metrics/redis/redis-custom-metrics.lua"


def _gen(repo):
    return load_repo_module(repo, GENERATOR_REL, "assignments")


def _converter(repo):
    return load_repo_module(repo, CONVERT_REL, "convert_mysql")


def _text(repo, relative, proposed=None):
    if proposed and relative in proposed:
        return proposed[relative]
    path = safe_repo_path(repo, relative)
    return read_text(path, limit=CS.MAX_SCRIPT_BYTES * 4) if path.is_file() else None


def _config(repo, gen, text=None):
    if text is None:
        text = _text(repo, CONFIG_REL)
    try:
        return gen.parse_config(text, CONFIG_REL)
    except gen.AssignmentError as exc:
        raise ConfigError(str(exc))


def _sources(repo, gen, engine, proposed=None, variant="official"):
    """{tier: (relative, fmt, text)} — 배치 단위를 뽑는 원본 tier 파일."""
    out = {}
    for tier in TIERS:
        relative, fmt = gen.tier_source(engine, tier, variant)
        out[tier] = (relative, fmt, _text(repo, relative, proposed))
    return out


def _units(gen, sources):
    rows = {}
    for tier, (relative, fmt, text) in sources.items():
        if text is None:
            continue
        try:
            rows[tier] = gen.units(fmt, text, relative)
        except gen.AssignmentError as exc:
            raise ConfigError(str(exc))
    return rows


def _bindings(repo, gen):
    paths = [CONFIG_REL, GENERATOR_REL, CONVERT_REL]
    for engine in gen.ENGINES:
        for tier in TIERS:
            paths.append(gen.tier_source(engine, tier)[0])
            if engine == "oracle":
                paths.append(gen.tier_source(engine, tier, "community")[0])
    out = {}
    for relative in paths:
        text = _text(repo, relative)
        out[relative] = sha256_text(text) if text is not None else None
    return out


def _hash(bindings):
    return sha256_text("\n".join("%s %s" % (p, bindings[p] or "-") for p in sorted(bindings)))


def _redis_row():
    return {"engine": "redis", "script_id": "lua/redis-custom-metrics", "label": "redis-custom-metrics.lua",
            "source_tier": None, "tier": None, "enabled": True, "path": REDIS_LUA, "supported": False,
            "reason": "Redis/Valkey Lua 는 읽기 전용·금지 명령을 판정할 문법 경계가 없어 배치를 지원하지 않습니다. "
                      "redis/{tier}.yaml 지표 목록은 redis_exporter 가 읽지 않아 선택해도 수집이 바뀌지 않습니다. "
                      "Lua 는 exporter 의 매 scrape 마다 1회 실행되며 변경은 리포지토리 리뷰 경로로만 합니다."}


def _items(repo, gen, assignments):
    items = []
    for engine in gen.ENGINES:
        sources = _sources(repo, gen, engine)
        rows = _units(gen, sources)
        known = set()
        for source_tier in TIERS:
            for name, _ in rows.get(source_tier, []):
                script_id = "%s/%s" % (source_tier, name)
                known.add(script_id)
                spec = (assignments.get(engine) or {}).get(script_id) or {}
                items.append({"engine": engine, "script_id": script_id, "label": name,
                              "source_tier": source_tier, "tier": spec.get("tier", source_tier),
                              "enabled": spec.get("enabled", True), "path": sources[source_tier][0],
                              "supported": True, "reason": ""})
        for script_id in sorted(set(assignments.get(engine) or {}) - known):
            source_tier = script_id.split("/", 1)[0]
            items.append({"engine": engine, "script_id": script_id, "label": script_id.split("/", 1)[1],
                          "source_tier": source_tier, "tier": assignments[engine][script_id]["tier"],
                          "enabled": assignments[engine][script_id]["enabled"],
                          "path": gen.tier_source(engine, source_tier)[0], "supported": False,
                          "reason": "원본 tier 파일에 이 블록이 없습니다(이름 변경/삭제). 생성기가 fail-closed 로 "
                                    "거부하므로 이 엔진을 다시 저장하면 정리됩니다."})
    items.append(_redis_row())
    return items


NOTES = [
    "저장은 custom-metrics/script-assignments.yaml(+MySQL 생성물 재생성) 로컬 변경안이며 배포가 아닙니다 — "
    "반영은 엔진별 중앙 게시(central-sync publish) 또는 재배포가 필요합니다.",
    "tier 는 '그 블록을 어느 수집 주기·등급 묶음으로 실행할지' 입니다. 등급(grade)이 포함하지 않는 tier 로 "
    "옮기면 그 등급 대상에서는 수집되지 않습니다.",
    "배치 대상은 원본 tier 파일(realtime/standard/deep) 블록뿐입니다. optional-*/legacy/nonaws 파일과 "
    "on-demand SQL 은 대상이 아니며, DynamoDB 는 SQL 커스텀 스크립트가 없어 항목이 없습니다.",
    "PostgreSQL: 제외한 tier 블록과 SQL 이 같은 legacy/optional 사본도 함께 빠집니다(꺼짐이 우회되지 않도록).",
    "Oracle: 공식 exporter 형식(oracle/official) context 기준이며 community 사본(oracle/{tier}.yaml)에도 같은 "
    "context 가 있으면 함께 적용됩니다.",
]


def read(repo) -> dict:
    gen = _gen(repo)
    bindings = _bindings(repo, gen)
    result = {"config_path": CONFIG_REL, "source_bindings": bindings, "source_hash": _hash(bindings),
              "notes": list(NOTES), "tiers": list(TIERS), "supported_engines": list(gen.ENGINES),
              "unsupported_engines": dict(gen.UNSUPPORTED_ENGINES)}
    try:
        assignments = _config(repo, gen)
    except ConfigError as exc:
        items = _items(repo, gen, {})
        for item in items:
            item["supported"] = False
            item["reason"] = "script-assignments.yaml 이 유효하지 않아 편집할 수 없습니다: %s" % str(exc)[:200]
        result.update(items=items, config_error=str(exc)[:300], engines=_engine_rows(gen, items))
        return result
    result["items"] = _items(repo, gen, assignments)
    result["engines"] = _engine_rows(gen, result["items"])
    return result


def _engine_rows(gen, items):
    """소스 엔진 6개 전부(지원 4 + 미지원 redis/dynamodb)를 항목 수와 함께 표기한다."""
    rows = []
    for engine in tuple(gen.ENGINES) + tuple(gen.UNSUPPORTED_ENGINES):
        mine = [item for item in items if item["engine"] == engine]
        supported = engine in gen.ENGINES
        rows.append({"engine": engine, "supported": supported,
                     "item_count": len(mine),
                     "enabled_count": sum(1 for item in mine if item["supported"] and item["enabled"]),
                     "reason": "" if supported else gen.UNSUPPORTED_ENGINES[engine]})
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# 조합 + 검증 (생성기와 같은 구현)
# ─────────────────────────────────────────────────────────────────────────────
def _validate_composed(engine, tier, fmt, text, original_text, relative, warnings):
    label = "%s(%s 배치 적용본)" % (relative, tier)
    if fmt == "mysqld_exporter":
        docs = [d for d in safe_yaml_all(text, label) if d]
        if docs:
            CS._validate_query_map(docs, engine, fmt, warnings)
    elif fmt == "postgres_exporter":
        doc = safe_yaml(text, label)
        if doc:
            CS._validate_query_map([doc], engine, fmt, warnings)
    elif fmt == "sql_exporter":
        CS._validate_sql_exporter(safe_yaml(text, label), engine, safe_yaml(original_text, relative), warnings)
    else:
        CS._validate_oracle(safe_yaml(text, label), engine, warnings)


def composed(repo, engine, assignments, proposed=None, variant="official", strict=True):
    """{tier: text} — 생성기가 그 tier 에 넣을 원본 입력(배치 반영). 영향 없는 tier 는 원문."""
    gen = _gen(repo)
    sources = _sources(repo, gen, engine, proposed, variant)
    texts = {tier: sources[tier][2] for tier in TIERS}
    fmt = sources["realtime"][1]
    out = {}
    for tier in TIERS:
        try:
            out[tier] = gen.compose_text(engine, tier, texts, assignments, fmt,
                                         sources={t: sources[t][0] for t in TIERS}, strict=strict)
        except gen.AssignmentError as exc:
            raise ConfigError(str(exc))
    return out, sources


def compose_for(repo, engine, tier, relative, text, proposed=None):
    """apply_config.rendered_tier 용 — publish 렌더 훅(compose_file)과 같은 결과."""
    gen = _gen(repo)
    if engine not in gen.ENGINES:
        return text
    variant = None
    for candidate in ("official", "community"):
        if gen.tier_source(engine, tier, candidate)[0] == relative:
            variant = candidate
            break
    if variant is None:
        return text
    assignments = _config(repo, gen, (proposed or {}).get(CONFIG_REL))
    if not assignments.get(engine):
        return text
    merged = dict(proposed or {})
    merged[relative] = text
    community = engine == "oracle" and variant == "community"
    return composed(repo, engine, assignments, merged, variant, strict=not community)[0][tier]


def _mysql_generated(repo, assignments, texts):
    module = _converter(repo)
    out = {}
    for tier in TIERS:
        try:
            out[MYSQL_GENERATED % tier] = module.render_collector(tier, assignments, texts)[0]
        except SystemExit as exc:
            raise ConfigError(str(exc.code if exc.code is not None else exc)[:300])
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 변경안
# ─────────────────────────────────────────────────────────────────────────────
def _payload_items(payload):
    if not isinstance(payload, dict):
        raise ConfigError("scripts payload must be an object")
    unknown = set(payload) - {"kind", "engine", "items", "source_hash"}
    if unknown:
        raise ConfigError("unknown scripts payload fields: %s" % ", ".join(sorted(map(str, unknown))))
    if payload.get("kind", "assignments") != "assignments":
        raise ConfigError("scripts payload.kind 는 assignments 여야 합니다")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ConfigError("items 는 비어 있지 않은 목록이어야 합니다")
    if len(items) > MAX_ITEMS:
        raise ConfigError("items 가 너무 많습니다(최대 %d)" % MAX_ITEMS)
    return items


def plan(repo, payload):
    """-> (file_changes, previous_payload, plan_meta). 파일은 쓰지 않는다."""
    items = _payload_items(payload)
    gen = _gen(repo)
    bindings = _bindings(repo, gen)
    current_hash = _hash(bindings)
    wanted = payload.get("source_hash")
    if not isinstance(wanted, str) or not wanted:
        raise ConfigError("source_hash 가 필요합니다(read() 결과를 그대로 돌려주세요) — 동시 변경 방어")
    if wanted != current_hash:
        raise ConfigError("source_hash 불일치: 읽은 뒤 배치 설정/원본 tier 파일/생성기가 바뀌었습니다. 다시 읽고 저장하세요.")
    current = _config(repo, gen)
    previous = {"kind": "assignments", "source_hash": current_hash,
                "items": [i for i in _items(repo, gen, current) if i["supported"]]}
    scope = payload.get("engine")
    if scope is not None and scope not in gen.ENGINES:
        raise ConfigError("배치를 지원하지 않는 엔진: %s — %s"
                          % (str(scope)[:20], gen.UNSUPPORTED_ENGINES.get(scope, "")))

    known = {}
    for engine in gen.ENGINES:
        rows = _units(gen, _sources(repo, gen, engine))
        known[engine] = {"%s/%s" % (t, name) for t, units in rows.items() for name, _ in units}

    after = {engine: dict(entries) for engine, entries in current.items()}
    touched, seen = [], set()
    for raw in items:
        if not isinstance(raw, dict):
            raise ConfigError("items entries must be objects")
        extra = set(raw) - ITEM_KEYS - DISPLAY_KEYS
        if extra:
            raise ConfigError("unknown item fields: %s" % ", ".join(sorted(map(str, extra))))
        engine, script_id = raw.get("engine"), raw.get("script_id")
        if engine not in gen.ENGINES:
            reason = gen.UNSUPPORTED_ENGINES.get(engine, "지원하지 않는 엔진")
            raise ConfigError("%s 배치는 지원하지 않습니다 — %s" % (str(engine)[:20], reason))
        if scope is not None and engine != scope:
            raise ConfigError("item engine %s 이 payload.engine %s 와 다릅니다" % (engine, scope))
        if not isinstance(script_id, str) or script_id not in known[engine]:
            raise ConfigError("%s: 원본에 없는 script_id %r" % (engine, str(script_id)[:80]))
        if (engine, script_id) in seen:
            raise ConfigError("중복 item: %s/%s" % (engine, script_id))
        seen.add((engine, script_id))
        tier, enabled = raw.get("tier"), raw.get("enabled")
        if tier not in TIERS:
            raise ConfigError("%s/%s: tier 는 %s 중 하나" % (engine, script_id, "|".join(TIERS)))
        if not isinstance(enabled, bool):
            raise ConfigError("%s/%s: enabled 는 true/false" % (engine, script_id))
        source_tier = script_id.split("/", 1)[0]
        entries = after.setdefault(engine, {})
        if tier == source_tier and enabled:
            entries.pop(script_id, None)
        else:
            entries[script_id] = {"tier": tier, "enabled": enabled}
        if engine not in touched:
            touched.append(engine)
    stale = []
    for engine in touched:
        for script_id in sorted(set(after.get(engine) or {}) - known[engine]):
            after[engine].pop(script_id)
            stale.append("%s/%s" % (engine, script_id))

    new_text = gen.dump_config(after)
    reparsed = _config(repo, gen, new_text)
    if reparsed != {e: v for e, v in after.items() if v}:
        raise ConfigError("rewrite verification failed for script-assignments.yaml")

    warnings, affected, moved, disabled = [], [], [], []
    generated = {}
    for engine in touched:
        outputs, sources = composed(repo, engine, reparsed)
        for tier in TIERS:
            relative, fmt, original = sources[tier]
            if outputs[tier] is None:
                continue
            if outputs[tier] != original:
                _validate_composed(engine, tier, fmt, outputs[tier], original, relative, warnings)
                affected.append(relative)
        if engine == "oracle":
            community, _ = composed(repo, engine, reparsed, variant="community", strict=False)
            for tier in TIERS:
                relative, fmt = gen.tier_source(engine, tier, "community")
                original = _text(repo, relative)
                if community[tier] is not None and community[tier] != original:
                    _validate_composed(engine, tier, fmt, community[tier], original, relative, warnings)
                    affected.append(relative)
        if engine == "mysql":
            generated.update(_mysql_generated(repo, reparsed, {t: sources[t][2] for t in TIERS}))
        for script_id, spec in sorted((reparsed.get(engine) or {}).items()):
            source_tier = script_id.split("/", 1)[0]
            if not spec["enabled"]:
                disabled.append("%s/%s" % (engine, script_id))
            elif spec["tier"] != source_tier:
                moved.append("%s/%s → %s" % (engine, script_id, spec["tier"]))
                if TIER_RANK[spec["tier"]] < TIER_RANK[source_tier]:
                    warnings.append("%s/%s 를 더 짧은 주기(%s)로 옮깁니다 — DB 실행 빈도/부하가 늘어납니다."
                                    % (engine, script_id, spec["tier"]))

    changes = []
    # 배치가 그대로면 설정 파일도 그대로 둔다 — 파일이 아직 없을 때 빈 설정을 "변경"으로 만들지 않는다.
    same = reparsed == {e: v for e, v in current.items() if v}
    change = None if same else file_change(repo, CONFIG_REL, new_text)
    if change:
        changes.append(change)
    for relative in sorted(generated):
        change = file_change(repo, relative, generated[relative])
        if change:
            change["generated"] = True
            changes.append(change)

    after_bindings = dict(bindings)
    after_bindings[CONFIG_REL] = sha256_text(new_text)
    notes = list(NOTES)
    if stale:
        notes.append("원본에 없는 배치 항목을 정리했습니다: %s" % ", ".join(stale[:10]))
    if generated:
        notes.append("MySQL 생성물(mysql/sql-exporter/{tier}.yaml)을 현재 원본+배치로 다시 생성했습니다 — "
                     "deploy.sh 는 이 파일을 직접 렌더하고 publish 는 같은 바이트를 다시 만듭니다.")
    meta = {"notes": notes, "warnings": warnings, "engines": touched, "moved": moved, "disabled": disabled,
            "affected_sources": sorted(set(affected)),
            "generated_outputs": sorted(c["path"] for c in changes if c.get("generated")),
            "source_bindings": bindings, "source_hash": current_hash,
            "after_source_bindings": after_bindings, "after_source_hash": _hash(after_bindings),
            "requires_publish": ["bash scripts/central-sync.sh publish %s --version <plan>" % e for e in touched],
            "requires_redeploy": True, "live_supported": False}
    return changes, previous, meta
