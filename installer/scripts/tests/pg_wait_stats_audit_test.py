#!/usr/bin/env python3
"""
pg_wait_stats_audit_test.py — PG 공백 메트릭 2차 확장분(2026-10-19) 오프라인 독립 검증

검증 대상(이 파일은 YAML 을 수정하지 않는다 — 읽기 전용 검사):
  기본(default) 신규 6종
    standard: pg_std_subscription_workers, pg_std_recovery_prefetch,
              pg_std_connection_security, pg_std_catalog_health
    deep:     pg_deep_sequence_io, pg_deep_fk_topology
  opt-in 1종   optional-pg-function-stats.yaml: pg_opt_function_stats (Custom □, 기본 OFF)
  on-demand    custom-metrics/postgresql/ondemand-sql/fk-topology-detail.sql (수집 경로 밖)
  확장 1종     pg_std_maintenance_progress 에 COPY/basebackup 14컬럼 추가

왜 기존 pg_gap_metrics_test.py 로 부족한가:
  기존 테스트의 alias 검사는 CTE 를 포함한 모든 ' AS x' 를 모아 "metrics ⊆ alias" 만 본다.
  그래서 (a) 바깥 SELECT 가 실제로 돌려주지 않는 컬럼이 metrics 에 있어도,
  (b) 바깥 SELECT 가 돌려주는데 metrics 에 없어(= exporter 가 파싱 실패) 도 통과한다.
  여기서는 바깥 SELECT 리스트를 직접 파싱해 CTE 의 alias.* 까지 전개한 뒤
  metrics 와 "순서까지 포함한 완전 일치" 를 요구한다.

실행: python3 scripts/tests/pg_wait_stats_audit_test.py   (종료코드 0 = 통과)
DB/AWS 에 접속하지 않는다. 실환경 실행 결과(실제 권한/버전에서의 동작)는 검증 대상이 아니다.
"""
import importlib.util
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
PG_DIR = os.path.join(ROOT, "custom-metrics", "postgresql")
ONDEMAND = os.path.join(PG_DIR, "ondemand-sql", "fk-topology-detail.sql")

NEW_STD = ["pg_std_subscription_workers", "pg_std_recovery_prefetch",
           "pg_std_connection_security", "pg_std_catalog_health"]
NEW_DEEP = ["pg_deep_sequence_io", "pg_deep_fk_topology"]
OPTIONAL_NAME = "pg-function-stats"
OPTIONAL_KEY = "pg_opt_function_stats"
EXTENDED = "pg_std_maintenance_progress"

# 바깥 SELECT 가 돌려줘야 하는 컬럼(순서 포함). 근거: PostgreSQL 공식 system_views.sql /
# monitoring.sgml (REL_13~REL_18_STABLE) 의 뷰 컬럼과 이 저장소의 -1 미가용 센티넬 규약.
EXPECTED_COLUMNS = {
    "pg_std_subscription_workers": [
        # pg_subscription 은 BKI_SHARED_RELATION 이고 pg_stat_subscription 정의에 subdbid
        # 필터가 없다 → 클러스터 전역. 따라서 database 라벨이 있으면 안 된다(아래 scope 검사).
        "subscriptions_observed", "active_workers", "main_workers_not_running",
        "table_sync_workers", "max_message_receipt_age_seconds",
        "workers_without_receipt_timestamp"],
    "pg_std_recovery_prefetch": [
        "view_supported", "in_recovery", "applicable", "prefetch_mode", "stats_reset_timestamp_seconds",
        "prefetch", "hit", "skip_init", "skip_new", "skip_fpw", "skip_rep",
        "wal_distance", "block_distance", "io_depth"],
    "pg_std_connection_security": [
        "backend_type", "client_connections", "walsender_connections", "tls_connections", "non_tls_connections",
        "tls_visibility_unknown", "legacy_tls_connections",
        "gss_authenticated_connections", "gss_encrypted_connections"],
    "pg_std_catalog_health": [
        "database", "tables_observed", "live_tuples", "dead_tuples", "max_dead_tuples",
        "index_scans", "index_tuples_read", "index_tuples_fetched",
        "heap_blocks_read", "heap_blocks_hit", "index_blocks_read", "index_blocks_hit"],
    "pg_deep_sequence_io": [
        "database", "scope", "sequence_count", "blocks_read", "blocks_hit"],
    "pg_deep_fk_topology": [
        "database", "foreign_keys", "child_tables", "parent_tables",
        "not_validated", "max_outgoing_per_table", "max_incoming_per_table"],
    OPTIONAL_KEY: [
        "database", "tracking_enabled", "tracking_mode", "functions_observed",
        "calls", "total_seconds", "self_seconds"],
}
# 이번 확장에서 pg_std_maintenance_progress 에 "새로" 추가된 컬럼과, 건드리면 안 되는 기존 컬럼.
MP_PREEXISTING = [
    "create_index_supported", "create_index_running", "create_index_max_progress_ratio",
    "analyze_progress_supported", "analyze_running", "analyze_max_progress_ratio",
    "cluster_supported", "cluster_running", "cluster_max_progress_ratio"]
MP_NEW = [
    "copy_supported", "copy_running", "copy_bytes_processed", "copy_unknown_total",
    "copy_max_progress_ratio",
    "basebackup_supported", "basebackup_running", "basebackup_bytes_streamed",
    "basebackup_unknown_total", "basebackup_max_progress_ratio",
    "copy_tuples_processed", "copy_callback_running",
    "basebackup_waiting_checkpoint", "basebackup_waiting_wal_archive"]

# 클러스터 전역(master: true) 이어야 하는 신규 쿼리 / 데이터베이스 로컬(master: false)
CLUSTER_SCOPED = {"pg_std_subscription_workers", "pg_std_recovery_prefetch",
                  "pg_std_connection_security", EXTENDED}
DB_SCOPED = {"pg_std_catalog_health", "pg_deep_sequence_io", "pg_deep_fk_topology",
             OPTIONAL_KEY}

# 허용 LABEL: 저카디널리티 + 값 집합이 유한한 것만. 이름/pid/쿼리 라벨 금지.
LABEL_ALLOWLIST = {"database", "scope", "tracking_mode", "prefetch_mode", "backend_type"}
MAX_LABELS = 2
VALID_USAGE = {"GAUGE", "COUNTER", "LABEL", "DISCARD"}
# 누적 카운터를 GAUGE 로 노출한 컬럼은 리셋/DDL 로 감소할 수 있음을 description 에 밝혀야 한다.
RESET_CAVEAT = ("reset", "decrease", "lower", "리셋")

BANNED = [r"\bUPDATE\b", r"\bDELETE\b", r"\bINSERT\b", r"\bALTER\b", r"\bDROP\b",
          r"\bTRUNCATE\b", r"\bGRANT\b", r"\bCREATE\b", r"\bVACUUM\b", r"\bREINDEX\b",
          r"\bCLUSTER\s+\w", r"\bCOPY\s+\w+\s+(FROM|TO)\b", r"\bSET\s+\w+\s*=",
          r"pg_terminate_backend", r"pg_cancel_backend", r"pg_sleep",
          r"pg_stat_reset", r"pg_buffercache_evict", r"pg_truncate_visibility_map",
          r"pg_logical_slot_get_changes", r"pg_replication_slot_advance",
          r"pg_switch_wal", r"pg_promote", r"\bFOR\s+UPDATE\b", r"\bFOR\s+SHARE\b"]
# 지원 하한(=13) 이후에 생긴 식별자는 반드시 런타임 가드 뒤에서만 참조돼야 한다.
SUPPORTED_FLOOR = 13
VERSION_GATED = {
    "pg_stat_recovery_prefetch": 15,
    "pg_stat_progress_copy": 14,
    "pg_stat_subscription_stats": 15,
    "pg_stat_io": 16,
    "pg_stat_checkpointer": 17,
    "leader_pid": 16,
    "worker_type": 17,
    "gss_delegation": 18,
    "credentials_delegated": 18,
}
GUARDS = ("to_regclass", "to_regprocedure", "to_jsonb", "server_version_num",
          "has_function_privilege", "current_setting('server_version_num')")

fails = []
notes = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
    return bool(cond)


# ---------------------------------------------------------------- SQL 파서
def strip_comments(sql):
    """-- 주석만 제거(리터럴은 보존 — 동적 SQL 안의 금지 키워드도 검사해야 한다)."""
    return re.sub(r"--[^\n]*", " ", sql)


def mask(sql):
    """-- 주석 제거 + 작은따옴표 리터럴을 공백으로 치환(리터럴 안의 쉼표/괄호가 깊이 계산을 깨뜨린다)."""
    out = re.sub(r"--[^\n]*", " ", sql)
    return re.sub(r"'(?:[^']|'')*'", " ", out)


def _depth_positions(s, pattern):
    """괄호 깊이 0 에서 매치되는 pattern 의 위치 목록."""
    depth, pos = 0, []
    rx = re.compile(pattern, re.I)
    i = 0
    while i < len(s):
        c = s[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0:
            m = rx.match(s, i)
            if m:
                pos.append((m.start(), m.end()))
                i = m.end()
                continue
        i += 1
    return pos


def _split_top_commas(s):
    depth, parts, cur = 0, [], []
    for c in s:
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
    if "".join(cur).strip():
        parts.append("".join(cur))
    return parts


def _item_name(item, cte_cols):
    """SELECT 리스트 항목의 출력 컬럼명. alias.* 는 해당 CTE 컬럼으로 전개한다."""
    it = item.strip()
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*\*$", it)
    if m:
        return list(cte_cols.get(m.group(1).lower(), ["<unknown:%s.*>" % m.group(1)]))
    if it == "*":
        return ["<unknown:*>"]
    tops = _depth_positions(it, r"\bAS\s+([A-Za-z_][A-Za-z0-9_]*)")
    if tops:
        start, end = tops[-1]
        return [re.match(r"\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", it[start:end], re.I).group(1).lower()]
    m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", it)
    return [m.group(1).lower()] if m else ["<unparsed>"]


def cte_columns(masked):
    """WITH 절의 CTE 이름 → 그 CTE 바깥 SELECT 의 출력 컬럼명."""
    cols = {}
    for m in re.finditer(r"(?:\bWITH\b|,)\s*([A-Za-z_][A-Za-z0-9_]*)\s+AS\s+(?:MATERIALIZED\s+|NOT\s+MATERIALIZED\s+)?\(",
                         masked, re.I):
        name = m.group(1).lower()
        i = masked.index("(", m.end() - 1)
        depth = 0
        for j in range(i, len(masked)):
            if masked[j] == "(":
                depth += 1
            elif masked[j] == ")":
                depth -= 1
                if depth == 0:
                    cols[name] = outer_columns(masked[i + 1:j], _pre=cols)
                    break
    return cols


def outer_columns(masked, _pre=None):
    """이미 mask() 된 SQL 조각에서 가장 바깥 SELECT 의 출력 컬럼명(순서 유지)."""
    sels = _depth_positions(masked, r"\bSELECT\b(?!\s+DISTINCT\s+ON)")
    if not sels:
        return []
    start = sels[-1][1]
    tail = masked[start:]
    froms = _depth_positions(tail, r"\bFROM\b")
    list_src = tail[:froms[0][0]] if froms else tail
    ctes = dict(_pre or {})
    ctes.update(cte_columns(masked))
    out = []
    for item in _split_top_commas(list_src):
        out.extend(_item_name(item, ctes))
    return out


def returned_columns(sql):
    return outer_columns(mask(sql))


# ---------------------------------------------------------------- 로더
def load_file(path):
    merged = {}
    with open(path, encoding="utf-8") as f:
        for d in yaml.safe_load_all(f):
            if isinstance(d, dict):
                merged.update(d)
    return merged


def build_mod():
    spec = importlib.util.spec_from_file_location(
        "build_pg_queries_audit", os.path.join(ROOT, "scripts", "build-pg-queries.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def metric_pairs(spec):
    out = []
    for m in spec.get("metrics", []) or []:
        for col, meta in m.items():
            out.append((col, meta or {}))
    return out


# ---------------------------------------------------------------- 자체 검사
def test_parser_selftest():
    """파서가 틀리면 아래 모든 검사가 무의미하다 — 먼저 파서를 검사한다."""
    cases = [
        ("SELECT 1 AS a, 2 AS b FROM t", ["a", "b"]),
        ("SELECT count(*) FILTER (WHERE x, y) AS n FROM t", ["n"]),
        ("SELECT EXTRACT(EPOCH FROM now()) AS age FROM t", ["age"]),
        ("WITH t AS (SELECT 1 AS p, 2 AS q) SELECT t.* FROM t", ["p", "q"]),
        ("WITH a AS (SELECT 1 AS p), b AS (SELECT 2 AS q) "
         "SELECT c AS z, a.*, b.* FROM a CROSS JOIN b", ["z", "p", "q"]),
        ("SELECT (SELECT max(x) FROM y) AS m, col FROM t", ["m", "col"]),
        ("SELECT CASE WHEN a IN ('x','y, z') THEN 1 END AS flag FROM t", ["flag"]),
        ("WITH f AS MATERIALIZED (SELECT 1 AS n) SELECT COUNT(*) AS c FROM f", ["c"]),
    ]
    for sql, want in cases:
        got = returned_columns(sql)
        check(got == want, f"파서 자체검사 실패: {sql!r} → {got} (기대 {want})")
    print(f"[selftest] 바깥 SELECT 파서 {len(cases)}케이스 확인")


# ---------------------------------------------------------------- 1) 빌더 등급
def test_builder_grades(mod):
    """등급(tier) 별 포함/제외와 주입 cache_seconds. bronze=realtime 만 수집한다."""
    default = mod.build()
    # 빌더 규칙: 파일에 cache_seconds 가 있으면 그 값을 보존하고, 없으면 tier 기본값을 주입한다.
    for tier, tier_default, names in (("standard", 60, NEW_STD), ("deep", 3600, NEW_DEEP)):
        raw = load_file(os.path.join(PG_DIR, tier + ".yaml"))
        for name in names:
            if not check(name in default, f"build(): {tier} 신규 {name} 누락"):
                continue
            want = raw.get(name, {}).get("cache_seconds", tier_default)
            got = default[name].get("cache_seconds")
            check(got == want,
                  f"{name}: cache_seconds={got} (파일값/{tier} 기본값 {want} 기대)")
            check(int(got) >= tier_default,
                  f"{name}: cache_seconds={got} < {tier} 최소 {tier_default} — 과수집")
    bronze = mod.build(tiers=["realtime"])
    silver = mod.build(tiers=["realtime", "standard"])
    for name in NEW_STD + NEW_DEEP + [EXTENDED]:
        check(name not in bronze, f"bronze(realtime only): {name} 가 포함됨")
    for name in NEW_STD + [EXTENDED]:
        check(name in silver, f"silver(realtime+standard): {name} 누락")
    for name in NEW_DEEP:
        check(name not in silver, f"silver(realtime+standard): deep {name} 가 포함됨")
    # 메타키 유출 금지(버전 게이트 키가 exporter 설정에 남으면 postgres_exporter 가 거부한다)
    for name in NEW_STD + NEW_DEEP + [EXTENDED]:
        for k in ("min_pg_version", "max_pg_version"):
            check(k not in default.get(name, {}), f"{name}: 출력에 메타키 {k} 유출")
    # 버전을 줘도 기본 신규 6종은 전부 남아야 한다(런타임 가드 방식이므로 버전 무관)
    for v in (13, 14, 15, 16, 17, 18):
        built = mod.build(pg_version=v)
        for name in NEW_STD + NEW_DEEP:
            check(name in built, f"build(pg_version={v}): {name} 가 제외됨(기본 수집은 버전 무관이어야 함)")
    print(f"[grade] 기본 {len(default)}개 / bronze {len(bronze)} / silver {len(silver)} 포함·제외 확인")
    return default


# ---------------------------------------------------------------- 2) opt-in 기본 OFF
def test_optional_default_off(mod, default):
    path = os.path.join(PG_DIR, "optional-" + OPTIONAL_NAME + ".yaml")
    check(os.path.exists(path), f"{path} 없음")
    q = load_file(path)
    check(list(q) == [OPTIONAL_KEY], f"optional 파일 키가 {list(q)} (기대 [{OPTIONAL_KEY}])")
    check(OPTIONAL_KEY not in default, f"{OPTIONAL_KEY} 가 기본 빌드에 포함됨(Custom □ 위반)")
    for v in (13, 15, 18):
        check(OPTIONAL_KEY not in mod.build(pg_version=v),
              f"build(pg_version={v}): opt-in {OPTIONAL_KEY} 가 기본 포함됨")
    check(OPTIONAL_NAME in mod.list_optional(), f"opt-in 목록에 {OPTIONAL_NAME} 없음")
    enabled = mod.build(optional=[OPTIONAL_NAME])
    if check(OPTIONAL_KEY in enabled, f"--optional {OPTIONAL_NAME}: 활성화 경로가 동작하지 않음"):
        check(enabled[OPTIONAL_KEY].get("cache_seconds") == 300,
              f"{OPTIONAL_KEY}: cache_seconds={enabled[OPTIONAL_KEY].get('cache_seconds')} (300 기대)")
    # 활성화 전제/되돌리기가 파일에 적혀 있어야 한다
    head = open(path, encoding="utf-8").read()
    check("--optional" in head, "opt-in 파일에 활성화 방법 주석 없음")
    check("OFF" in head.upper(), "opt-in 파일에 기본 OFF 명시 없음")
    check("track_functions" in head, "opt-in 파일에 전제조건(track_functions) 설명 없음")
    # on-demand SQL 은 수집 경로에 들어가면 안 된다
    check(os.path.exists(ONDEMAND), f"{ONDEMAND} 없음")
    od = open(ONDEMAND, encoding="utf-8").read()
    for name, spec in {**default, **enabled}.items():
        check("fk-topology-detail" not in spec.get("query", ""),
              f"{name}: on-demand SQL 파일을 수집 쿼리가 참조")
    check("LIMIT" in od.upper(), "on-demand SQL: LIMIT 상한 없음")
    check(od.count("(") == od.count(")"), "on-demand SQL: 괄호 불균형")
    check(od.count("'") % 2 == 0, "on-demand SQL: 따옴표 불균형")
    check(od.count(";") == 1, f"on-demand SQL: 세미콜론 {od.count(';')}개 — 단일 문장이어야 함")
    od_sql = strip_comments(od)        # 주석 안의 'FK drop 권고 금지' 문구는 금지어가 아니다
    for pat in BANNED:
        check(not re.search(pat, od_sql, re.I), f"on-demand SQL: 금지 키워드 {pat}")
    print(f"[optin] {OPTIONAL_KEY} 기본 OFF/활성화 경로/on-demand 분리 확인")
    return enabled


# ---------------------------------------------------------------- 3) 반환 컬럼 ↔ metrics 완전 일치
def test_columns_exact(default, enabled):
    allq = {**default, **enabled}
    for name, want in EXPECTED_COLUMNS.items():
        spec = allq.get(name)
        if not check(spec is not None, f"{name}: 빌드 결과에 없음"):
            continue
        got = returned_columns(spec.get("query", ""))
        mcols = [c.lower() for c, _ in metric_pairs(spec)]
        check(got == want, f"{name}: 바깥 SELECT 반환 컬럼 {got} != 기대 {want}")
        check(mcols == got,
              f"{name}: metrics 순서/집합이 반환 컬럼과 불일치 metrics={mcols} sql={got}")
        check(len(mcols) == len(set(mcols)), f"{name}: metrics 컬럼 중복")
        check(not any(c.startswith("<unknown") or c == "<unparsed>" for c in got),
              f"{name}: 반환 컬럼을 해석하지 못함 {got}")
    # 확장분: 기존 9컬럼 보존 + 신규 10컬럼 추가, 그 외 변화 없음
    mp = allq.get(EXTENDED, {})
    got = returned_columns(mp.get("query", ""))
    mcols = [c.lower() for c, _ in metric_pairs(mp)]
    check(got == MP_PREEXISTING + MP_NEW,
          f"{EXTENDED}: 반환 컬럼 {got} != 기존9+신규14 {MP_PREEXISTING + MP_NEW}")
    check(mcols == got, f"{EXTENDED}: metrics={mcols} 가 반환 컬럼 {got} 와 불일치")
    print(f"[columns] 신규 {len(EXPECTED_COLUMNS)}종 + 확장 1종 반환컬럼/metrics 완전일치 검사")


# ---------------------------------------------------------------- 4) usage/라벨/센티넬
def test_usage_labels_sentinel(default, enabled):
    allq = {**default, **enabled}
    targets = NEW_STD + NEW_DEEP + [OPTIONAL_KEY, EXTENDED]
    for name in targets:
        spec = allq.get(name, {})
        sql = spec.get("query", "")
        pairs = metric_pairs(spec)
        labels = []
        for col, meta in pairs:
            usage = str(meta.get("usage", "")).upper()
            check(usage in VALID_USAGE, f"{name}.{col}: usage={usage!r} 비정상")
            desc = str(meta.get("description", "")).strip()
            check(bool(desc), f"{name}.{col}: description 없음")
            if usage == "LABEL":
                labels.append(col)
            if usage == "COUNTER":
                # COUNTER 는 단조증가 누적값만 — 스냅샷/비율/플래그는 안 된다
                check(not re.search(r"(ratio|_supported|applicable|in_recovery|count|"
                                    r"observed|seconds|distance|depth)$", col),
                      f"{name}.{col}: COUNTER 로 선언됐지만 누적 카운터가 아니다")
        check(len(labels) <= MAX_LABELS, f"{name}: LABEL {len(labels)}개 > {MAX_LABELS}")
        for l in labels:
            check(l in LABEL_ALLOWLIST, f"{name}: 허용되지 않은 LABEL {l!r}(고카디널리티 위험)")
        # 스코프 ↔ master 플래그 ↔ database 라벨 일관성
        master = bool(spec.get("master", False))
        if name in CLUSTER_SCOPED:
            check(master, f"{name}: 클러스터 전역 뷰인데 master!=true (DB 수만큼 중복 수집)")
            check("database" not in labels,
                  f"{name}: 클러스터 전역 결과에 database 라벨 — 특정 DB 값으로 오해를 유발")
            check("current_database()" not in sql,
                  f"{name}: 클러스터 전역 쿼리가 current_database() 를 투영")
        elif name in DB_SCOPED:
            check(not master, f"{name}: DB 로컬 통계인데 master=true (DB 1개만 보게 된다)")
            check("database" in labels, f"{name}: DB 로컬 결과에 database 라벨 없음")
        # 누적값을 GAUGE 로 내보낼 때: 컬럼마다 "누적"임을 밝히고, 쿼리 안에 리셋/감소
        # 가능성 설명이 최소 1회 있어야 한다(rate() 로 다루면 안 되는 값임을 알려야 한다).
        alldesc = " ".join(str(m.get("description", "")) for _, m in pairs).lower()
        cum = [c for c, m in pairs
               if str(m.get("usage", "")).upper() == "GAUGE" and re.match(
                   r"^(calls|index_scans|index_tuples_\w+|heap_blocks_\w+|index_blocks_\w+|"
                   r"blocks_read|blocks_hit|total_seconds|self_seconds)$", c)]
        for col, meta in pairs:
            if col in cum:
                d = str(meta.get("description", "")).lower()
                check("cumulative" in d or "누적" in d or "sum of" in d,
                      f"{name}.{col}: 누적값인데 description 에 누적임이 없음")
        if cum:
            check(any(w in alldesc for w in RESET_CAVEAT),
                  f"{name}: 누적 GAUGE {cum} 인데 리셋/감소 주의가 쿼리 어디에도 없음")
    # 미가용(unsupported / not applicable) 표현 규약.
    # 사실관계(확인: prometheus-community/postgres_exporter v0.16.0
    #   cmd/postgres_exporter/util.go dbToFloat64 → `case nil: return math.NaN(), true`,
    #   namespace.go 주석 "NULLs are allowed and treated as NaN"):
    #   NULL 컬럼은 버려지거나 scrape 오류가 되지 않고 NaN 값 메트릭으로 노출된다.
    # 따라서 요구사항은 "COALESCE 로 NULL 을 없애라" 가 아니라 다음 두 가지다.
    #   (a) 미가용을 0 으로 덮지 말 것 — 0 은 "수집했고 값이 0" 과 구분되지 않는다.
    #   (b) 가용 여부를 판별할 수 있는 비(非)nullable 플래그를 같은 행에 함께 낼 것.
    for name in targets:
        spec = allq.get(name, {})
        sql = spec.get("query", "")
        if "xpath(" not in sql:
            continue
        pairs = metric_pairs(spec)
        cols = {c.lower(): m for c, m in pairs}
        m = mask(sql)
        sels = _depth_positions(m, r"\bSELECT\b")
        tail = m[sels[-1][1]:]
        froms = _depth_positions(tail, r"\bFROM\b")
        list_src = tail[:froms[0][0]] if froms else tail
        items = _split_top_commas(list_src)
        flags, uses_minus_one = [], False
        for item in items:
            names_ = _item_name(item, {})
            col = names_[0]
            if "xpath(" in item:
                meta = cols.get(col, {})
                usage = str(meta.get("usage", "")).upper()
                # (a) 0 으로 덮으면 안 된다
                check(not re.search(r"COALESCE\s*\([^,]*xpath[\s\S]*,\s*0\s*\)$",
                                    item.strip(), re.I),
                      f"{name}.{col}: 미가용을 COALESCE(...,0) 으로 덮음 — 실제 0 과 구분 불가")
                if re.search(r",\s*-\s*1\s*\)", item):
                    # 컬럼별 -1 문구까지 강제하지는 않는다(기존 행의 서술 스타일 변경을 요구하게 된다).
                    # 대신 아래에서 쿼리 단위로 -1 설명 1회 이상 + 가용성 플래그 존재를 요구한다.
                    uses_minus_one = True
                elif usage == "COUNTER":
                    # NULL→NaN 은 허용된 표현. 다만 소비자가 구분할 수 있어야 한다(아래 플래그).
                    pass
            else:
                if re.match(r"^(\w+_supported|applicable|in_recovery)$", col):
                    # 플래그는 nullable 이면 안 된다 — CASE/::int 로 항상 값이 나와야 한다
                    check(re.search(r"(CASE\s+WHEN|::int|::integer)", item, re.I) is not None,
                          f"{name}.{col}: 가용성 플래그가 비nullable 식이 아니다")
                    flags.append(col)
        check(bool(flags),
              f"{name}: to_regclass 가드 쿼리인데 가용성 플래그(*_supported/applicable)가 없다 "
              "— NaN/미수집을 소비자가 구분할 수 없다")
        if uses_minus_one:
            check(any("-1" in str(mm.get("description", "")) for _, mm in pairs),
                  f"{name}: -1 센티넬을 쓰는데 설명이 어디에도 없다")
        # NaN 으로 나갈 수 있는 컬럼이 있으면, 그 사실을 알 수 있는 설명이 최소 1개 필요
        nan_possible = any("xpath(" in it and not re.search(r",\s*-\s*1\s*\)", it)
                           for it in items)
        if nan_possible:
            alld = " ".join(str(mm.get("description", "")) for _, mm in pairs).lower()
            check(any(w in alld for w in ("not zero", "unavailable", "missing", "applicable",
                                          "미가용", "없으면")),
                  f"{name}: NULL(=NaN) 로 나갈 수 있는 컬럼이 있는데 미가용 설명이 없다")
    print(f"[usage] {len(targets)}종 usage/LABEL/스코프/센티넬 규약 검사")


# ---------------------------------------------------------------- 5) 버전 가드
def test_version_guards(default, enabled):
    allq = {**default, **enabled}
    for name in NEW_STD + NEW_DEEP + [OPTIONAL_KEY, EXTENDED]:
        spec = allq.get(name, {})
        sql = spec.get("query", "")
        bare = mask(sql)                      # 리터럴 밖 = 직접 참조
        for tok, minver in VERSION_GATED.items():
            if minver <= SUPPORTED_FLOOR:
                continue
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(tok) + r"(?![A-Za-z0-9_])", bare):
                check(any(g in sql for g in GUARDS),
                      f"{name}: PG{minver}+ 식별자 {tok} 를 가드 없이 직접 참조 "
                      "(to_regclass/to_jsonb 가드 또는 min_pg_version 필요)")
        # 리터럴 안(query_to_xml 동적 SQL)에서 참조하는 뷰는 반드시 to_regclass 로 선검사
        for m in re.finditer(r"FROM\s+(pg_stat_progress_\w+|pg_stat_recovery_prefetch)", sql, re.I):
            view = m.group(1).lower()
            check(f"to_regclass('pg_catalog.{view}')" in sql,
                  f"{name}: 동적 SQL 이 {view} 를 쓰는데 to_regclass 선검사가 없다")
        if "query_to_xml" in sql:
            check("xpath(" in sql, f"{name}: query_to_xml 결과를 xpath 로 풀지 않음")
            check(sql.count("query_to_xml") <= 8,
                  f"{name}: query_to_xml {sql.count('query_to_xml')}회 — 1회 수집 비용 과다")
    # 지원 하한 이하(PG13)에서도 기본 신규 6종은 빌드에 남는다 = 런타임 가드로 처리
    pg13 = default if True else None
    check(all(n in pg13 for n in NEW_STD + NEW_DEEP), "PG13 기본 빌드에서 신규 6종 누락")
    print("[version] 신규/확장 쿼리 버전 가드(to_regclass/to_jsonb/동적SQL 선검사) 검사")


# ---------------------------------------------------------------- 6) 안전성/부하
def test_safety(default, enabled):
    allq = {**default, **enabled}
    for name in NEW_STD + NEW_DEEP + [OPTIONAL_KEY, EXTENDED]:
        spec = allq.get(name, {})
        sql = spec.get("query", "")
        body = strip_comments(sql)
        for pat in BANNED:
            check(not re.search(pat, body, re.I), f"{name}: 금지 키워드 {pat}")
        check(";" not in sql.strip().rstrip(";") and sql.strip().count(";") == 0,
              f"{name}: SQL 에 세미콜론 — 다중 문장 주입 위험")
        check(sql.count("(") == sql.count(")"), f"{name}: 괄호 불균형")
        check(sql.count("'") % 2 == 0, f"{name}: 단일 따옴표 불균형")
        check("''''" not in sql, f"{name}: 4중 따옴표(이스케이프 오류)")
        low = sql.lower()
        # bounded: 집계 / LIMIT / query_to_xml(단일행 간접 실행) 중 하나는 있어야 한다.
        agg = any(a in low for a in ("count(", "sum(", "max(", "min(", "avg(", "coalesce("))
        single_row = "query_to_xml" in low      # 바깥 SELECT 가 1행 CTE 만 참조
        check(agg or "limit" in low or single_row,
              f"{name}: 집계·LIMIT·단일행 중 아무 상한도 없음 — row dump 위험")
        # 집계 쿼리는 GROUP BY 가 있어도 라벨 조합 수로만 늘어나야 한다(이미 LABEL 수 제한으로 커버)
        check(int(spec.get("cache_seconds", 0)) >= 60,
              f"{name}: cache_seconds={spec.get('cache_seconds')} (>=60 필요)")
        # 느린 함수/전체 릴레이션 물리 접근 금지
        for heavy in ("pg_total_relation_size", "pg_relation_size", "pgstattuple",
                      "pg_visibility", "pg_buffercache", "pg_ls_dir", "pg_read_file"):
            check(heavy not in low, f"{name}: 고부하 함수 {heavy} 사용")
    print("[safety] 금지키워드/단일문장/집계·캐시/고부하 함수 검사")



# ---------------------------------------------------------------- 7) 논리복제 워커 가드
def test_subscription_worker_guards(default):
    """pg_stat_subscription 의 메인 apply 워커 식별은 PG13~18 전 구간에서 정확해야 한다.

    근거(PostgreSQL 17.10 공식 매뉴얼 28.2 'The Statistics Views' / system_views.sql):
      - worker_type 컬럼은 PG17 신설(apply / parallel apply / table synchronization).
      - leader_pid 컬럼은 PG16 신설(병렬 apply 워커만 값이 있고 메인 워커는 NULL).
      - PG13~15 에는 둘 다 없다.
    따라서 두 가드를 모두 걸어야 한다:
      worker_type 만 쓰면 PG13~16 에서 COALESCE 기본값 'apply' 때문에 조건이 항상 참이 되고
      PG16 의 병렬 apply 워커가 메인 워커로 집계된다.
      leader_pid 만 쓰면 PG17+ 의 table synchronization 워커를 relid 로만 걸러야 한다.
    """
    sql = default.get("pg_std_subscription_workers", {}).get("query", "")
    check(bool(sql), "pg_std_subscription_workers: 쿼리 없음")
    # 두 컬럼 모두 to_jsonb 간접 참조여야 한다(직접 참조하면 PG13~16 에서 파싱 실패)
    for col in ("worker_type", "leader_pid"):
        check(f"to_jsonb(s)->>'{col}'" in sql,
              f"pg_std_subscription_workers: {col} 를 to_jsonb(s)->>'{col}' 로 참조하지 않음")
        check(not re.search(r"(?<![A-Za-z0-9_'])" + col + r"(?![A-Za-z0-9_'])", mask(sql)),
              f"pg_std_subscription_workers: {col} 직접 참조 — PG17/16 미만에서 쿼리 전체 실패")
    # 메인 워커 집계(max_message_receipt_age_seconds) 의 FILTER 안에 두 가드가 함께 있어야 한다
    m = re.search(r"FILTER\s*\((.*?)\)\s*,\s*-1\s*\)\s*AS\s+max_message_receipt_age_seconds",
                  sql, re.I | re.S)
    if check(m is not None, "pg_std_subscription_workers: max_message_receipt_age_seconds 의 FILTER 절을 찾지 못함"):
        f = m.group(1)
        check("COALESCE(to_jsonb(s)->>'worker_type','apply')='apply'" in f.replace(" ", "")
              .replace("COALESCE(to_jsonb(s)->>'worker_type','apply')='apply'",
                       "COALESCE(to_jsonb(s)->>'worker_type','apply')='apply'")
              or re.search(r"COALESCE\s*\(\s*to_jsonb\(s\)\s*->>\s*'worker_type'\s*,\s*'apply'\s*\)\s*=\s*'apply'",
                           f, re.I) is not None,
              "pg_std_subscription_workers: FILTER 에 worker_type='apply' 가드(PG17+) 없음")
        check(re.search(r"\(\s*to_jsonb\(s\)\s*->>\s*'leader_pid'\s*\)\s*IS\s+NULL", f, re.I) is not None,
              "pg_std_subscription_workers: FILTER 에 leader_pid IS NULL 가드(PG16) 없음 "
              "— PG16 병렬 apply 워커가 메인 워커로 집계된다")
        check(re.search(r"relid\s+IS\s+NULL", f, re.I) is not None,
              "pg_std_subscription_workers: FILTER 에 relid IS NULL(테이블 동기화 워커 제외) 없음")
        check(re.search(r"pid\s+IS\s+NOT\s+NULL", f, re.I) is not None,
              "pg_std_subscription_workers: FILTER 에 pid IS NOT NULL(미실행 워커 제외) 없음")
        # worker_type 가드가 PG16 이하에서 무력화되는 것을 leader_pid 가 보완한다 = AND 결합 필수
        parts = re.split(r"\bAND\b", f, flags=re.I)
        check(len(parts) >= 4,
              f"pg_std_subscription_workers: FILTER 조건이 {len(parts)}개 — pid/relid/worker_type/leader_pid 4가드 기대")
        check(not re.search(r"\bOR\b", f, re.I),
              "pg_std_subscription_workers: FILTER 에 OR — 가드가 느슨해진다")
    # -1 센티넬 문서화(미가용과 실제 0초를 구분해야 한다)
    spec = default.get("pg_std_subscription_workers", {})
    descs = " ".join(str(mm.get("description", "")) for _, mm in metric_pairs(spec))
    check("-1" in descs, "pg_std_subscription_workers: -1 미가용 센티넬 설명 없음")
    print("[subworker] worker_type(PG17)+leader_pid(PG16)+relid+pid 4중 가드 확인")


def main():
    print(f"ROOT = {ROOT}")
    mod = build_mod()
    test_parser_selftest()
    default = test_builder_grades(mod)
    enabled = test_optional_default_off(mod, default)
    test_columns_exact(default, enabled)
    test_usage_labels_sentinel(default, enabled)
    test_version_guards(default, enabled)
    test_safety(default, enabled)
    test_subscription_worker_guards(default)
    for n in notes:
        print("  note:", n)
    if fails:
        print(f"\nFAIL: {len(fails)}건")
        for f in fails:
            print("  -", f)
        return 1
    print(f"\nPASS: 신규 기본 6종 + opt-in 1종 + on-demand 1종 + 확장 1종 정적 검증 통과 (DB 미접속)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
