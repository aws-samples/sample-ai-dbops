#!/usr/bin/env python3
"""
build-pg-queries.py — PostgreSQL 커스텀 쿼리 단일 로딩 경로 생성 (AUDIT C03/C07)

postgres_exporter --extend.query-path 는 파일 1개(단일 YAML 문서)만 읽는다.
기존(legacy) 2개 파일과 신규 3-tier 파일을 하나로 합치고, tier 주기를 cache_seconds 로 주입한다.

  legacy : custom-metrics/postgresql-nonaws-custom-queries.yaml, postgresql-custom-queries.yaml (캐시 없음 = 매 scrape)
  tier   : custom-metrics/postgresql/{realtime,standard,deep}.yaml
           realtime → cache 미설정(매 scrape), standard → 60s, deep → 3600s
           (쿼리에 cache_seconds 가 이미 있으면 그 값을 유지)

규칙: 쿼리 키(메트릭 접두어) 중복 시 실패 — 같은 이름이 두 번 정의되면 exporter 가 덮어써 지표가 사라진다.
사용: python3 scripts/build-pg-queries.py <출력경로>   (deploy.sh / deploy-all.sh / central-sync.sh 가 호출)
주기 변경: monitoring-config.yaml tiers.*.interval 또는 환경변수 PG_STANDARD_CACHE_SEC / PG_DEEP_CACHE_SEC
등급별 범위(GRADE-SPLIT): --tiers realtime,standard  → 지정 tier 만 포함 (빈 값 = legacy 기본 쿼리만)
  gold=realtime,standard,deep / silver=realtime,standard / bronze=realtime / none=""
  사용: python3 scripts/build-pg-queries.py <출력경로> --tiers realtime,standard

버전 게이트(R8-COMPAT, 2026-10-15 — fail-safe 기본값):
  쿼리에 `min_pg_version` / `max_pg_version`(메이저 정수) 메타키를 달 수 있다.
    - --pg-version 16 (또는 PG_SERVER_VERSION=16 / PG_SERVER_VERSION_NUM=160003) 을 주면 범위 비교.
    - **대상 버전을 모르면 게이트가 달린 쿼리는 포함하지 않는다(기본 제외).** 버전 정보가 없는데
      버전 의존 SQL 을 로드하면 PG16 이전 대상에서 "relation ... does not exist" 가 매 scrape 발생해
      해당 쿼리의 지표가 통째로 사라지기 때문이다. 억지로 포함하려면 --allow-unknown-version 을 쓴다.
  기본 수집(legacy + tier) 쿼리는 이 게이트에 의존하지 않도록 런타임 가드(to_regclass/to_jsonb +
  query_to_xml)로 작성돼 있어, 버전 정보가 없어도 전량 로드된다. 게이트는 opt-in 쿼리처럼
  직접 SQL 참조가 남은 경우의 안전망이다.
  메타키는 exporter 가 모르는 키이므로 출력 YAML 에서 항상 제거한다.
  * exporter v0.16.0 의 `runonserver` 필드는 YAML 로 파싱만 되고 server.runonserver 에 대입되지
    않는 죽은 필드라(cmd/postgres_exporter/{queries.go,namespace.go}) 버전 분기 수단으로 쓸 수 없다.

opt-in 쿼리(매트릭스 Custom 열 D, 기본 OFF):
  custom-metrics/postgresql/optional-*.yaml 는 어떤 tier 에도 속하지 않아 기본 빌드에 들어가지 않는다.
  명시적으로 켤 때만 포함한다:
    python3 scripts/build-pg-queries.py <출력경로> --optional pg-buffercache,pg-visibility
    PG_OPTIONAL_QUERIES=pg-buffercache python3 scripts/build-pg-queries.py <출력경로>
  목록 확인: python3 scripts/build-pg-queries.py --list-optional
  cache_seconds 가 파일에 없으면 OPTIONAL_CACHE_SEC(기본 300s)을 주입한다.
  이름은 custom-metrics/postgresql/optional-*.yaml 실제 파일 목록(allowlist)과 정확히 일치해야 한다.
  경로 구분자/상위 참조('/', '\\', '..')가 섞인 값은 파일 존재 여부와 무관하게 거부한다(경로 탈출 차단).
  * 배포 주의(등급 ConfigMap 공유): deploy.sh build_pg_grade_cms / scripts/central-sync.sh 는 등급별
    ConfigMap(gold/silver/bronze/none) 1벌을 같은 등급의 모든 PG 타겟이 공유하도록 만든다. 따라서
    PG_OPTIONAL_QUERIES / PG_SERVER_VERSION 환경변수는 '그 ConfigMap을 공유하는 모든 대상'에 일괄 적용된다.
    - 전역 --pg-version 강제는 여러 메이저가 섞인 등급에서 위험하므로 쓰지 않는다. 기본 수집 쿼리는
      런타임 가드(to_regclass/to_jsonb + query_to_xml)로 버전 무관 안전하게 로드되는 것이 기본값이다.
    - opt-in(optional-*) 은 해당 ConfigMap을 공유하는 모든 대상이 전제 조건(메이저 버전, contrib 확장 설치)을
      충족할 때만 env 로 켠다.
"""
import glob
import os
import sys
import yaml

BUILD_ENV = globals().get("BUILD_ENV", os.environ)


def _load_publish_guard():
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", "pg_publish_guard.py")
    spec = importlib.util.spec_from_file_location("_pg_publish_guard_%x" % (hash(path) & 0xffffffff), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_assignments():
    # sys.path 를 바꾸지 않고 파일 경로로 적재한다(콘솔이 이 스크립트를 in-process 로 읽을 때도 안전).
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", "dbops_assignments.py")
    spec = importlib.util.spec_from_file_location("_dbops_assignments_%x" % (hash(path) & 0xffffffff), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dbops_assignments = _load_assignments()
pg_publish_guard = _load_publish_guard()

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "custom-metrics")
LEGACY = ["postgresql-nonaws-custom-queries.yaml", "postgresql-custom-queries.yaml"]
META_KEYS = ("min_pg_version", "max_pg_version")   # exporter 가 모르는 빌드 전용 키
OPTIONAL_PREFIX = "optional-"


def _positive_sec(raw, label, default=None):
    """cache/주기 값 검증: 정수여야 하고 음수/0 은 허용하지 않는다(음수 cache_seconds 는 exporter 에서
    캐시 무효화처럼 동작해 매 scrape 실행 = 의도치 않은 부하가 된다)."""
    if raw is None or str(raw).strip() == "":
        if default is None:
            raise SystemExit(f"ERROR: {label} 값이 필요하다")
        return default
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        raise SystemExit(f"ERROR: {label} 는 정수여야 한다 (받은 값: {raw!r})")
    if n <= 0:
        raise SystemExit(f"ERROR: {label} 는 1 이상이어야 한다 (받은 값: {n})")
    return n


TIER_DEFAULT_SEC = {"realtime": 10, "standard": 60, "deep": 3600}   # monitoring-config.yaml 기본값과 같다


def _cfg_path():
    return BUILD_ENV.get("DBOPS_INTERVAL_CONFIG") or os.path.join(ROOT, "monitoring-config.yaml")


_UNIT_SEC = {"seconds": 1, "minutes": 60, "hours": 3600}
_TIER_RANGE = {"realtime": (1, 60, "seconds"), "standard": (1, 60, "minutes"), "deep": (1, 24, "hours")}


def _cfg_int(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().lstrip("-").isdigit():
        raise ValueError("%s 는 정수여야 한다 (받은 값: %r)" % (label, value))
    return int(str(value).strip())


def _cfg_sec(tier, default):
    """콘솔/set-interval 이 바꾼 tier 주기(초). engine_tiers.postgresql.<tier> 덮어쓰기를 우선한다.
    설정 파일이 없을 때만 default. 파일이 있으면 dbops_intervals(required) 와 같게 엄격하다:
    단위 허용값, 정수, 설정 min/max 범위(없으면 realtime 1-60초·standard 1-60분·deep 1-24시간),
    0/음수/잘못된 단위/범위 밖 덮어쓰기는 폴백 없이 실패한다."""
    path = _cfg_path()
    if not os.path.exists(path):
        return default
    lo0, hi0, unit0 = _TIER_RANGE[tier]
    try:
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        node = (cfg.get("tiers") or {}).get(tier)
        if not isinstance(node, dict) or "interval" not in node:
            raise ValueError("tiers.%s.interval 가 없다" % tier)
        unit = node.get("unit", unit0)
        if unit != unit0:
            raise ValueError("tiers.%s.unit 은 %s 여야 한다 (받은 값: %r)" % (tier, unit0, unit))
        lo = _cfg_int(node["min"], "min") if node.get("min") is not None else lo0
        hi = _cfg_int(node["max"], "max") if node.get("max") is not None else hi0
        lo, hi = max(lo, lo0), min(hi, hi0)
        value = _cfg_int(node["interval"], "tiers.%s.interval" % tier)
        label = "tiers.%s.interval" % tier
        block = cfg.get("engine_tiers")
        if block is not None:
            if not isinstance(block, dict):
                raise ValueError("engine_tiers 는 매핑이어야 한다")
            pg = block.get("postgresql")
            if pg is not None:
                if not isinstance(pg, dict):
                    raise ValueError("engine_tiers.postgresql 은 매핑이어야 한다")
                if pg.get(tier) is not None:
                    value = _cfg_int(pg[tier], "engine_tiers.postgresql.%s" % tier)
                    label = "engine_tiers.postgresql.%s" % tier
        if value < lo or value > hi:
            raise ValueError("%s=%d 가 허용 범위 [%d-%d] %s 를 벗어났다" % (label, value, lo, hi, unit0))
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(f"ERROR: 수집 주기 설정이 잘못됐다 ({path}, tier={tier}): {exc}")
    return value * _UNIT_SEC[unit0]


def _tier_sec(tier):
    """(캐시 초, 운영자가 기본값에서 바꿨는지). realtime 은 기본값(10s)이면 캐시 없음(기존 동작)."""
    env = BUILD_ENV.get("PG_%s_CACHE_SEC" % tier.upper())
    default = TIER_DEFAULT_SEC[tier]
    if env is not None and str(env).strip() != "":
        sec = _positive_sec(env, "PG_%s_CACHE_SEC" % tier.upper())
    else:
        sec = _cfg_sec(tier, default)
    return sec, sec != default


_TIER_SEC = {t: _tier_sec(t) for t in ("realtime", "standard", "deep")}
# 값이 기본값과 다르면(= 콘솔 등에서 주기를 바꿨으면) 파일에 적힌 cache_seconds 보다 큰 쪽을 쓴다.
TIER_OVERRIDDEN = {t: v[1] for t, v in _TIER_SEC.items()}
TIERS = {"realtime": (_TIER_SEC["realtime"][0] if _TIER_SEC["realtime"][1] else None),
         "standard": _TIER_SEC["standard"][0],
         "deep": _TIER_SEC["deep"][0]}
OPTIONAL_CACHE_SEC = _positive_sec(BUILD_ENV.get("PG_OPTIONAL_CACHE_SEC"), "PG_OPTIONAL_CACHE_SEC", 300)


def _load(path):
    out = {}
    with open(path, encoding="utf-8") as f:
        for d in yaml.safe_load_all(f):
            if isinstance(d, dict):
                out.update(d)
    return out


def list_optional():
    """사용 가능한 opt-in 쿼리 파일 이름(접두어/확장자 제거)."""
    paths = sorted(glob.glob(os.path.join(ROOT, "postgresql", OPTIONAL_PREFIX + "*.yaml")))
    return [os.path.basename(p)[len(OPTIONAL_PREFIX):-len(".yaml")] for p in paths]


def validate_optional(names):
    """opt-in 이름 allowlist 검증. 파일 경로로 쓰이는 값이므로 경로 탈출을 먼저 차단한다.
    build() 에서도 호출하므로 라이브러리로 import 해 쓰는 경우에도 우회되지 않는다."""
    allowed = list_optional()
    clean = []
    for raw in (names or []):
        name = str(raw).strip()
        if not name:
            continue
        if name != os.path.basename(name) or any(c in name for c in ("/", "\\")) or ".." in name:
            raise SystemExit(f"ERROR: opt-in 쿼리 이름에 경로를 쓸 수 없다 {name!r} (사용 가능: {allowed})")
        if name not in allowed:
            raise SystemExit(f"ERROR: 알 수 없는 opt-in 쿼리 {name!r} (사용 가능: {allowed})")
        if name not in clean:
            clean.append(name)
    return clean


def _check_cache(spec, name, src):
    """쿼리 파일에 적힌 cache_seconds 자체도 검증(음수/비정수 금지)."""
    if "cache_seconds" in spec:
        _positive_sec(spec["cache_seconds"], f"{src}:{name} cache_seconds")


def _parse_pg_version(raw):
    """'16' / '16.3' / '160003'(server_version_num) → 메이저 정수. 빈 값이면 None."""
    if raw is None or str(raw).strip() == "":
        return None
    s = str(raw).strip()
    n = int(s.split(".")[0])
    return n // 10000 if n >= 10000 else n


def _version_ok(spec, pg_version, allow_unknown=False):
    """(포함 여부, 버전 게이트 보유 여부). 대상 버전 미지정 + 게이트 보유 → 기본 제외(fail-safe)."""
    lo, hi = spec.get("min_pg_version"), spec.get("max_pg_version")
    gated = lo is not None or hi is not None
    if pg_version is None:
        return (True if (not gated or allow_unknown) else False), gated
    if lo is not None and pg_version < int(lo):
        return False, True
    if hi is not None and pg_version > int(hi):
        return False, True
    return True, gated


def _strip_meta(spec):
    return {k: v for k, v in spec.items() if k not in META_KEYS}


def build(tiers=None, optional=None, pg_version=None, allow_unknown_version=False):
    merged, origin, skipped, forced = {}, {}, [], []
    # [REL-018 / refix] 같은 SQL 을 이름만 바꿔 중복 수집하는 것 방지(REL-017 로 SQL 동일해진 쌍).
    #   정규화 SQL 해시로 추적하되, 아래 두 가지를 지켜 "소비자 계약 이름" 을 깨지 않는다.
    #   (1) tier(realtime/standard/deep) 를 LEGACY 보다 먼저 등록 → 동일 SQL 이면 올바른 cache 를
    #       가진 tier 이름(pg_rt_*/pg_std_*/pg_deep_*)이 남고 cache 없는 legacy 사본이 스킵된다.
    #       경보/스모크/대시보드가 참조하는 이름이 tier 쪽이므로 계약이 보존된다.
    #   (2) DEDUP_KEEP_BOTH 에 든 쌍은 테스트/소비자가 두 이름을 모두 요구하므로 dedup 면제(둘 다 유지).
    import hashlib, re as _re
    _sql_seen = {}
    dup_sql = []
    # 테스트(pg_version_compat_test)가 legacy·tier 두 이름을 모두 요구하는 쌍 — dedup 면제.
    DEDUP_KEEP_BOTH = {"pg_top_sql_by_time", "pg_std_top_sql_by_time"}
    optional = validate_optional(optional)
    try:
        verified_sources = pg_publish_guard.check_sources(ROOT, _check_cache)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise SystemExit("ERROR: PG 게시 사전 검증: %s" % exc)
    # script-assignments: tier 이동/제외를 반영한다. 제외된 tier 블록과 SQL 이 같은 legacy/optional
    #   사본이 대신 들어오면 "꺼짐" 이 거짓이 되므로 그 정규화 SQL 을 미리 '본 것' 으로 등록한다.
    try:
        assigned = {t: dbops_assignments.pg_blocks(ROOT, t, blocks=verified_sources) for t in TIERS}
    except dbops_assignments.AssignmentError as exc:
        raise SystemExit("ERROR: script-assignments: %s" % exc)

    def _sql_hash(q):
        _norm = _re.sub(r"--[^\n]*", "", q)
        _norm = _re.sub(r"\s+", " ", _norm).strip().lower()
        return hashlib.sha1(_norm.encode(), usedforsecurity=False).hexdigest()

    for _spec in assigned["realtime"][1]:
        if isinstance(_spec, dict) and _spec.get("query"):
            _sql_seen.setdefault(_sql_hash(_spec["query"]), "script-assignments 로 제외된 tier 블록")

    def add(name, spec, src, cache=None, bump=False):
        if name in merged:
            raise SystemExit(f"ERROR: PG 쿼리 키 중복 '{name}' ({origin[name]} / {src})")
        _check_cache(spec, name, src)
        ok, gated = _version_ok(spec, pg_version, allow_unknown_version)
        if not ok:
            reason = ("대상 버전 미지정" if pg_version is None else f"PG{pg_version} 미지원")
            skipped.append(f"{name}({src}, min={spec.get('min_pg_version')}, "
                           f"max={spec.get('max_pg_version')}, 이유={reason})")
            return
        if gated and pg_version is None and allow_unknown_version:
            forced.append(f"{name}({src})")
        spec = _strip_meta(spec)
        if cache and "cache_seconds" not in spec:
            spec = dict(spec)
            spec["cache_seconds"] = cache
        elif cache and bump and int(spec["cache_seconds"]) < cache:
            spec = dict(spec)
            spec["cache_seconds"] = cache   # 주기를 늘렸는데 더 짧은 파일값이 남으면 화면과 다른 거짓 주기가 된다
        # [REL-018] 정규화 SQL 중복 검사: 동일 SQL 이 다른 이름으로 이미 등록됐으면 중복 수집이므로 스킵.
        _q = spec.get("query", "")
        if _q and name not in DEDUP_KEEP_BOTH:
            _h = _sql_hash(_q)                               # 주석 제거 + 공백 정규화
            if _h in _sql_seen:
                dup_sql.append(f"{name}({src}) == {_sql_seen[_h]}")
                return
            _sql_seen[_h] = f"{name}({src})"
        merged[name], origin[name] = spec, src

    # [REL-018 refix] tier 를 LEGACY 보다 먼저 등록 → 동일 SQL 중복 시 cache 를 가진 tier 이름이 남는다.
    for tier, cache in TIERS.items():
        if tiers is not None and tier not in tiers:
            continue   # GRADE-SPLIT: 등급에 포함되지 않은 tier 제외
        for k, v, src in assigned[tier][0]:
            add(k, v, src, cache, TIER_OVERRIDDEN[tier])
    for f in LEGACY:
        p = os.path.join(ROOT, f)
        if os.path.exists(p):
            for k, v in verified_sources[f].items():
                add(k, v, f)
    for name in optional:                  # 기본 OFF — validate_optional 통과한 것만
        p = os.path.join(ROOT, "postgresql", f"{OPTIONAL_PREFIX}{name}.yaml")
        if not os.path.exists(p):
            raise SystemExit(f"ERROR: opt-in 쿼리 파일 없음 '{name}' (사용 가능: {list_optional()})")
        for k, v in verified_sources[f"postgresql/{OPTIONAL_PREFIX}{name}.yaml"].items():
            add(k, v, f"postgresql/{OPTIONAL_PREFIX}{name}.yaml", OPTIONAL_CACHE_SEC)

    if skipped:
        sys.stderr.write(f"pg queries: 버전 게이트로 제외 {len(skipped)}건: {', '.join(skipped)}\n")
        if pg_version is None:
            sys.stderr.write("pg queries: 대상 PostgreSQL 버전을 --pg-version 으로 주면 지원 버전에서는 "
                             "위 쿼리들이 포함된다(버전 미지정 시 기본 제외 = fail-safe).\n")
    if forced:
        sys.stderr.write("pg queries: 경고 — --allow-unknown-version 으로 버전 미확인 상태에서 버전 게이트 "
                         f"쿼리를 강제 포함했다(미지원 버전 대상이면 매 scrape 실패 가능): {', '.join(forced)}\n")
    if dup_sql:
        sys.stderr.write(f"pg queries: 동일 SQL 중복으로 제외 {len(dup_sql)}건(이름만 다름): {', '.join(dup_sql)}\n")
    return merged


def _parse_args(argv):
    rest, tiers = list(argv), None
    allow_unknown = False
    optional = validate_optional((BUILD_ENV.get("PG_OPTIONAL_QUERIES") or "").split(","))
    pg_version = _parse_pg_version(BUILD_ENV.get("PG_SERVER_VERSION")
                                   or BUILD_ENV.get("PG_SERVER_VERSION_NUM"))
    if "--list-optional" in rest:
        print("\n".join(list_optional()))
        raise SystemExit(0)
    if "--tiers" in rest:
        i = rest.index("--tiers")
        raw = rest[i + 1] if i + 1 < len(rest) else ""
        tiers = [x.strip() for x in raw.split(",") if x.strip()]
        bad = [x for x in tiers if x not in TIERS]
        if bad:
            raise SystemExit(f"ERROR: 알 수 없는 tier {bad} (허용: {list(TIERS)})")
        del rest[i:i + 2]
    if "--optional" in rest:
        i = rest.index("--optional")
        raw = rest[i + 1] if i + 1 < len(rest) else ""
        optional = validate_optional(raw.split(","))
        del rest[i:i + 2]
    if "--allow-unknown-version" in rest:
        allow_unknown = True
        rest.remove("--allow-unknown-version")
    if "--pg-version" in rest:
        i = rest.index("--pg-version")
        raw = rest[i + 1] if i + 1 < len(rest) else ""
        pg_version = _parse_pg_version(raw)
        if pg_version is None:
            raise SystemExit("ERROR: --pg-version 값이 필요하다 (예: --pg-version 16)")
        del rest[i:i + 2]
    return (rest[0] if rest else "-"), tiers, optional, pg_version, allow_unknown


def render_text(q):
    """출력 파일 바이트(텍스트). 콘솔이 게시본과 같은 내용을 기대값으로 재현할 때도 이 함수를 쓴다."""
    return ("# 자동 생성 (scripts/build-pg-queries.py) — 직접 수정 금지\n"
            + yaml.safe_dump(q, sort_keys=False, allow_unicode=True, width=200))


if __name__ == "__main__":
    out, tiers, optional, pg_version, allow_unknown = _parse_args(sys.argv[1:])
    q = build(tiers, optional, pg_version, allow_unknown)
    txt = render_text(q)
    if out == "-":
        sys.stdout.write(txt)
    else:
        with open(out, "w", encoding="utf-8", newline="\n") as f:
            f.write(txt)
    sys.stderr.write(f"pg queries: {len(q)} (legacy+tier, tiers={tiers if tiers is not None else 'all'}, "
                     f"optional={optional or '-'}, pg_version={pg_version or '미지정'})\n")
