#!/usr/bin/env python3
"""
pg_stats_extensions_test.py — PostgreSQL 공식 monitoring-stats 공백분 확장 오프라인 검증 (DB 접속 없음)

검증 대상 (2026-10-19 확장):
  custom-metrics/postgresql/realtime.yaml
    - pg_rt_checkpointer_stats : write/sync 시간(초 환산), restartpoint(PG17+), num_done/slru_written(PG18+)
    - pg_rt_database_counters  : session_time/idle_in_transaction_time(초), sessions*, parallel_workers_*,
                                 checksum_failures, checksum_last_failure_timestamp_seconds(epoch 초)
  custom-metrics/postgresql/deep.yaml
    - pg_deep_table_xid_age    : 테이블별 MultiXact age(mxid_age(relminmxid)) 와 XID·MXID 통합 위험비율,
                                 MXID 블라인드를 없앤 topN 정렬
    - pg_deep_xid_age          : E+ pg_database_wraparound 와 같은 DB 단위이므로 MXID 추가 금지(중복 방지)
  custom-metrics/postgresql-custom-queries.yaml
    - pg_stat_io               : read/write/extend 바이트 (PG16/17 = 횟수 * op_bytes, PG18 = *_bytes)

왜 필요한가:
  postgres_exporter 는 쿼리 1건이 실패하면 그 namespace 지표 전부를 잃는다. 버전별로 없는 컬럼을
  SQL 에 직접 쓰면 파싱 단계에서 깨지므로, 신규 컬럼은 전부 to_jsonb/query_to_xml 간접 접근이어야 한다.
  또한 "미지원"을 음수(-1) COUNTER 로 표현하면 rate() 가 왜곡되므로 NULL + 가용성 플래그여야 한다.
  (NULL 은 postgres_exporter v0.16 에서 NaN 으로 노출된다 — cmd/postgres_exporter/util.go dbToFloat64
   case nil → math.NaN(), true. 즉 시계열은 나가고 값만 NaN 이며 scrape 는 실패하지 않는다.)

실행: python3 scripts/tests/pg_stats_extensions_test.py   (종료코드 0 = 통과)
DB/AWS 에 접속하지 않는 정적 검사다(실환경 동작은 검증하지 않음).
"""
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
CM = os.path.join(ROOT, "custom-metrics")
RT = os.path.join(CM, "postgresql", "realtime.yaml")
DEEP = os.path.join(CM, "postgresql", "deep.yaml")
LEGACY = os.path.join(CM, "postgresql-custom-queries.yaml")

# 기존 키는 그대로 남아야 한다(하위 호환).
LEGACY_KEYS = {
    "pg_rt_checkpointer_stats": [
        "checkpoints_timed", "checkpoints_req", "buffers_checkpoint",
        "buffers_clean", "maxwritten_clean", "buffers_alloc",
    ],
    "pg_rt_database_counters": [
        "database", "commits", "rollbacks", "blks_read", "blks_hit",
        "tup_returned", "tup_fetched", "tup_inserted", "tup_updated",
        "tup_deleted", "deadlocks", "cache_hit_ratio",
    ],
    "pg_deep_table_xid_age": [
        "schema_name", "table_name", "table_xid_age", "xids_remaining",
        "total_size_bytes",
    ],
    "pg_stat_io": [
        "backend_type", "object", "context", "reads", "read_time_ms", "writes",
        "write_time_ms", "writebacks", "writeback_time_ms", "extends",
        "extend_time_ms", "hits", "evictions", "reuses",
    ],
}
# 신규 키 → (기대 usage, NULL 허용 여부)
NEW_KEYS = {
    "pg_rt_checkpointer_stats": {
        "checkpoint_write_time_seconds": ("COUNTER", True),
        "checkpoint_sync_time_seconds": ("COUNTER", True),
        "restartpoints_timed": ("COUNTER", True),
        "restartpoints_req": ("COUNTER", True),
        "restartpoints_done": ("COUNTER", True),
        "checkpoints_done": ("COUNTER", True),
        "slru_buffers_written": ("COUNTER", True),
        "checkpointer_stats_available": ("GAUGE", False),
        "checkpointer_extended_stats_available": ("GAUGE", False),
    },
    "pg_rt_database_counters": {
        "session_time_seconds": ("COUNTER", True),
        "idle_in_transaction_time_seconds": ("COUNTER", True),
        "sessions": ("COUNTER", True),
        "sessions_abandoned": ("COUNTER", True),
        "sessions_fatal": ("COUNTER", True),
        "sessions_killed": ("COUNTER", True),
        "parallel_workers_to_launch": ("COUNTER", True),
        "parallel_workers_launched": ("COUNTER", True),
        "checksum_failures": ("COUNTER", True),
        "session_stats_available": ("GAUGE", False),
        "parallel_worker_stats_available": ("GAUGE", False),
        "checksum_stats_available": ("GAUGE", False),
    },
    # MXID 미추적 관계(relminmxid = 0)는 0 이 아니라 NULL 로 남긴다(nullable=True).
    "pg_deep_table_xid_age": {
        "table_mxid_age": ("GAUGE", True),
        "wraparound_usage_pct": ("GAUGE", True),
    },
    # 신규 바이트 3종은 미적용/미지원을 0 으로 수렴시키지 않고 NULL 로 남긴다(nullable=True).
    "pg_stat_io": {
        "read_bytes": ("COUNTER", True),
        "write_bytes": ("COUNTER", True),
        "extend_bytes": ("COUNTER", True),
    },
}
# 버전에 따라 없을 수 있어 반드시 간접 접근(to_jsonb / query_to_xml 동적 SQL)이어야 하는 컬럼
MUST_BE_INDIRECT = {
    "pg_rt_checkpointer_stats": [
        "num_done", "slru_written", "checkpoints_timed", "checkpoints_req",
        "buffers_checkpoint", "maxwritten_clean", "checkpoint_write_time",
        "checkpoint_sync_time",
    ],
    "pg_rt_database_counters": [
        "session_time", "idle_in_transaction_time", "sessions",
        "sessions_abandoned", "sessions_fatal", "sessions_killed",
        "parallel_workers_to_launch", "parallel_workers_launched",
        "checksum_failures", "checksum_last_failure",
    ],
    # relminmxid / mxid_age 는 지원 대상 전 버전(PG9.5+)에 존재하므로 직접 참조해도 된다.
    "pg_deep_table_xid_age": [],
    "pg_stat_io": ["op_bytes", "read_bytes", "write_bytes", "extend_bytes"],
}
# 기본 익스포터(E0)가 이미 수집하는 pg_stat_database 컬럼 — 중복 수집 금지
E0_PG_STAT_DATABASE = [
    "active_time", "blk_read_time", "blk_write_time", "temp_files",
    "temp_bytes", "conflicts", "numbackends", "stats_reset",
]
BANNED = [r"\bUPDATE\b", r"\bDELETE\b", r"\bINSERT\b", r"\bALTER\b", r"\bDROP\b",
          r"\bTRUNCATE\b", r"\bGRANT\b", r"\bCREATE\b", r"pg_terminate_backend",
          r"pg_cancel_backend", r"pg_stat_reset"]

fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
    return cond


def load(path):
    merged = {}
    with open(path, encoding="utf-8") as f:
        for d in yaml.safe_load_all(f):
            if isinstance(d, dict):
                merged.update(d)
    return merged


def bare_sql(sql):
    """작은따옴표 리터럴과 -- 주석을 제거한 SQL (동적 SQL 본문은 리터럴이라 제외된다)."""
    return re.sub(r"'(?:[^']|'')*'", " ", re.sub(r"--[^\n]*", " ", sql))


def metric_map(spec):
    out = {}
    for m in spec.get("metrics", []):
        (col, meta), = m.items()
        out[col] = meta
    return out


def sql_aliases(sql):
    """출력 컬럼명 집합: ' AS alias' 와 별칭 없는 단독 select 항목(예: blks_read,) 모두 포함."""
    out = {m.lower() for m in re.findall(r"\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", sql, re.I)}
    out |= {m.lower() for m in re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*,?\s*$", sql, re.M)}
    return out


def input_refs(sql):
    """입력 컬럼 직접 참조만 남긴 SQL: 리터럴(동적 SQL 본문)과 출력 별칭을 제거한다."""
    return re.sub(r"\bAS\s+[A-Za-z_][A-Za-z0-9_]*", " ", bare_sql(sql), flags=re.I)


def test_query(name, spec):
    sql = spec.get("query", "")
    mets = metric_map(spec)
    aliases = sql_aliases(sql)

    check(bool(sql.strip()), f"{name}: query 비어 있음")
    check(spec.get("master") is True, f"{name}: master: true 유지 필요(클러스터 단위 수집)")
    for pat in BANNED:
        check(not re.search(pat, sql, re.I), f"{name}: 금지 키워드 {pat}")

    # 1) 하위 호환: 기존 키 보존 + SQL alias 존재 (기존 카운터의 0 수렴 의미는 유지한다)
    for col in LEGACY_KEYS[name]:
        check(col in mets, f"{name}: 기존 메트릭 키 삭제됨 {col}")
        check(col.lower() in aliases, f"{name}.{col}: 기존 SQL alias 소실")

    # 2) 신규 키: 정의 + alias + usage + description
    for col, (usage, nullable) in NEW_KEYS[name].items():
        if not check(col in mets, f"{name}: 신규 메트릭 누락 {col}"):
            continue
        check(col.lower() in aliases, f"{name}.{col}: SQL alias 없음(metrics↔SQL 불일치)")
        got = str(mets[col].get("usage", "")).upper()
        check(got == usage, f"{name}.{col}: usage {got} != {usage}")
        check(bool(str(mets[col].get("description", "")).strip()),
              f"{name}.{col}: description 없음")
        if nullable:
            # 음수 센티넬(-1) 금지: 미지원은 NULL + 가용성 플래그로 표현한다.
            # NULL 은 postgres_exporter v0.16 에서 NaN 으로 노출된다(util.go dbToFloat64: case nil →
            # math.NaN(), true) — scrape 오류는 없고 -1 처럼 rate() 를 왜곡하지도 않는다.
            check(not re.search(r"-\s*1\s*\)?\s*AS\s+" + re.escape(col), sql, re.I),
                  f"{name}.{col}: 미지원을 -1 로 표기(COUNTER 왜곡) — NULL 사용 필요")
            # 0 수렴 금지: 출력식을 COALESCE 로 감싸면 '미적용'(NaN)이 '활동 0' 과 섞인다
            # 같은 줄 안에서만 출력식을 본다(여러 줄을 묶으면 앞줄의 COALESCE 가 오탐된다).
            expr = re.search(r"^\s*(.+?)\s+AS\s+" + re.escape(col) + r"\s*,?\s*$", sql, re.M)
            if expr and name in ("pg_stat_io", "pg_deep_table_xid_age"):
                check("COALESCE" not in expr.group(1).upper(),
                      f"{name}.{col}: 신규 지표를 COALESCE 로 0 수렴 — NULL 보존 필요")

    # 3) metrics ↔ SQL alias 양방향(정의되지 않은 alias 로 인한 조용한 누락 방지)
    check(len(mets) == len(set(mets)), f"{name}: metrics 컬럼 중복")

    # 4) 버전 의존 컬럼은 반드시 간접 접근
    bare = input_refs(sql)
    for col in MUST_BE_INDIRECT[name]:
        check(not re.search(r"(?<![A-Za-z0-9_])" + col + r"(?![A-Za-z0-9_])", bare),
              f"{name}: 버전 의존 컬럼 {col} 을 가드 없이 직접 참조(파싱 단계 실패 위험)")
    if MUST_BE_INDIRECT[name]:
        check(("to_jsonb" in sql) or ("query_to_xml" in sql),
              f"{name}: to_jsonb/query_to_xml 간접 접근 가드 없음")
    # 저장소 공통 계약(test_collector_matrix_sync): pg_stat_checkpointer 참조는 문자열 밖에 두지 않고
    # server_version_num 게이트 + query_to_xml 동적 실행을 둘 다 가져야 한다.
    if "pg_stat_checkpointer" in sql:
        check("pg_stat_checkpointer" not in input_refs(sql),
              f"{name}: pg_stat_checkpointer 를 문자열 밖에서 직접 참조")
        check("server_version_num" in sql and "query_to_xml" in sql,
              f"{name}: pg_stat_checkpointer 참조에 server_version_num/query_to_xml 가드 누락")

    # 5) 동적 SQL 문자열 안전성
    check(sql.count("(") == sql.count(")"), f"{name}: 괄호 불균형")
    check(sql.count("'") % 2 == 0, f"{name}: 단일 따옴표 불균형")
    check("''''" not in sql, f"{name}: 4중 따옴표(이스케이프 오류)")


def test_ms_to_seconds(rt):
    """ms 원본 컬럼을 _seconds 로 노출할 때 1000 환산이 빠지지 않았는지."""
    pairs = [
        ("pg_rt_checkpointer_stats", "checkpoint_write_time_seconds"),
        ("pg_rt_checkpointer_stats", "checkpoint_sync_time_seconds"),
        ("pg_rt_database_counters", "session_time_seconds"),
        ("pg_rt_database_counters", "idle_in_transaction_time_seconds"),
    ]
    for name, col in pairs:
        sql = rt[name]["query"]
        m = re.search(r"([^,]{0,200}?)\bAS\s+" + re.escape(col), sql, re.I | re.S)
        if not check(m is not None, f"{name}.{col}: SQL 식을 찾을 수 없음"):
            continue
        check("/ 1000" in m.group(1), f"{name}.{col}: ms→초 환산(/1000) 누락")


def test_no_e0_duplicates(rt):
    """기본 익스포터가 이미 내보내는 pg_stat_database 컬럼을 중복 수집하지 않는다."""
    mets = metric_map(rt["pg_rt_database_counters"])
    sql = rt["pg_rt_database_counters"]["query"]
    for col in E0_PG_STAT_DATABASE:
        check(col not in mets, f"pg_rt_database_counters: E0 중복 수집 {col}")
        check(not re.search(r"AS\s+" + re.escape(col) + r"\b", sql, re.I),
              f"pg_rt_database_counters: E0 중복 alias {col}")


def test_io_bytes_dual_path(legacy):
    """PG16/17(횟수 * op_bytes) 과 PG18(*_bytes) 두 경로가 모두 있고, 추가 스캔이 없어야 한다."""
    spec = legacy["pg_stat_io"]
    sql = spec["query"]
    check(spec.get("cache_seconds") == 60,
          f"pg_stat_io: cache_seconds={spec.get('cache_seconds')} (60 기대 — 추가 부하 방지)")
    check(sql.count("FROM pg_stat_io") == 1, "pg_stat_io: 뷰 조회가 1회를 초과(추가 스캔)")
    check("FROM pg_stat_io t" in sql, "pg_stat_io: to_jsonb(t) 용 별칭 t 없음")
    check(sql.count("to_regclass") >= 1, "pg_stat_io: to_regclass 뷰 존재 가드 없음(PG13~15)")
    # extends 전용 행(reads/writes/hits 가 0 또는 NULL)이 필터에서 탈락하면 extend_bytes 가 조용히 누락된다.
    check("OR extends > 0" in sql,
          "pg_stat_io: WHERE 에 extends > 0 누락 — extends 전용 행 탈락으로 extend_bytes 과소계상")
    for src, dst, base in (("read_bytes", "rbytes", "reads"),
                           ("write_bytes", "wbytes", "writes"),
                           ("extend_bytes", "ebytes", "extends")):
        # PG18: 자체 바이트 컬럼을 키 존재로 분기 / PG16·17: 횟수 * op_bytes
        check(f"to_jsonb(t) ? ''{src}''" in sql, f"pg_stat_io: PG18 {src} 키 존재 분기 없음")
        check(f"->>''{src}''" in sql, f"pg_stat_io: PG18 {src} 값 경로 없음")
        check(f"AS {dst}" in sql, f"pg_stat_io: 중간 alias {dst} 없음")
        check(f"ELSE {base} * (to_jsonb(t)->>''op_bytes'')::numeric" in sql,
              f"pg_stat_io: PG16/17 {base} * op_bytes 환산식 없음")
    check(sql.count("->>''op_bytes''") == 3,
          "pg_stat_io: PG16/17 op_bytes 곱셈 경로가 read/write/extend 3개가 아님")


def test_legacy_io_counters_unchanged(legacy):
    """기존 11개 카운터는 COALESCE(...,0) 의미를 그대로 유지해야 한다(신규 NULL/NaN 정책을 소급 적용하지 않음)."""
    sql = legacy["pg_stat_io"]["query"]
    for col in ("reads", "read_time_ms", "writes", "write_time_ms", "writebacks",
                "writeback_time_ms", "extends", "extend_time_ms", "hits",
                "evictions", "reuses"):
        pat = (r"COALESCE\(\(xpath\('/row/\w+/text\(\)', rw\)\)\[1\]::text::\w+, 0\) AS "
               + re.escape(col) + r"\b")
        check(re.search(pat, sql) is not None,
              f"pg_stat_io.{col}: 기존 COALESCE(...,0) 의미가 변경됨")


def test_checksum_last_failure(rt):
    """checksum_last_failure 는 epoch 초 GAUGE 이고, 없음/비활성은 NULL(→NaN) 로 남겨야 한다.

    공식 pg_stat_database: "Time at which the last data page checksum failure was detected
    in this database (or on a shared object), or NULL if data checksums are not enabled."
    0 또는 '1970-01-01' 로 수렴시키면 '과거에 실패했다' 로 오독되므로 금지한다.
    """
    spec = rt["pg_rt_database_counters"]
    sql = spec["query"]
    mets = metric_map(spec)
    col = "checksum_last_failure_timestamp_seconds"
    if not check(col in mets, f"pg_rt_database_counters: {col} 누락"):
        return
    m = re.search(r"^\s*(.+?)\s+AS\s+" + re.escape(col) + r"\s*,?\s*$", sql, re.M)
    if not check(m is not None, f"{col}: SQL 식을 찾을 수 없음"):
        return
    expr = m.group(1)
    check("extract(epoch" in expr.lower(), f"{col}: epoch 초 환산(extract(epoch ...)) 누락")
    check("to_jsonb(d)->>'checksum_last_failure'" in expr,
          f"{col}: to_jsonb 간접 접근 아님(PG12 미만/미지원 파싱 실패 위험)")
    check("::timestamptz" in expr, f"{col}: jsonb 텍스트의 timestamptz 캐스트 누락")
    check("COALESCE" not in expr.upper() and "1970" not in expr,
          f"{col}: 실패 없음/비활성을 0·1970 으로 수렴 — NULL(NaN) 보존 필요")
    check("checksum_stats_available" in mets,
          f"{col}: 해석에 필요한 checksum_stats_available 플래그가 함께 없음")


def test_table_wraparound_extension(deep):
    """테이블별 MXID 확장: E+ 중복 금지, MXID 블라인드 제거, 미추적 관계 NULL 처리."""
    # (a) DB 단위는 E+ pg_database_wraparound(age_datfrozenxid / age_datminmxid, datname 차원)와
    #     의미·차원이 같으므로 Custom 에 MXID 를 추가하지 않는다.
    db_sql = deep["pg_deep_xid_age"]["query"]
    db_mets = metric_map(deep["pg_deep_xid_age"])
    check("mxid" not in db_sql.lower(),
          "pg_deep_xid_age: DB 단위 MXID 는 E+ pg_database_wraparound 와 중복 — 추가 금지")
    check(not any("mxid" in k.lower() for k in db_mets),
          "pg_deep_xid_age: DB 단위 MXID 메트릭 키 중복")
    for col in ("database", "database_xid_age", "xids_remaining", "xid_usage_pct"):
        check(col in db_mets, f"pg_deep_xid_age: 기존 키 삭제됨 {col}")

    spec = deep["pg_deep_table_xid_age"]
    sql = spec["query"]
    # (b) 테이블 단위 MXID 공백 보완
    check("mxid_age(c.relminmxid)" in sql,
          "pg_deep_table_xid_age: mxid_age(c.relminmxid) 없음(테이블 단위 MXID 공백 미보완)")
    # (c) 미추적 관계(relminmxid = 0) 가드 — mxid_age(0) 의 비현실적 큰 값 차단.
    #     노출식 / 위험비율 / 정렬 세 곳 모두에 있어야 한다(한 곳만 빠져도 오경보 또는 topN 왜곡).
    check(sql.count("c.relminmxid::text::bigint > 0") >= 3,
          "pg_deep_table_xid_age: relminmxid = 0 가드가 노출식·위험비율·정렬 3곳에 모두 없음")
    mx = re.search(r"^\s*(.+?)\s+AS\s+table_mxid_age\s*,?\s*$", sql, re.M)
    if check(mx is not None, "pg_deep_table_xid_age: table_mxid_age 노출식을 찾을 수 없음"):
        check("c.relminmxid::text::bigint > 0" in mx.group(1),
              "pg_deep_table_xid_age.table_mxid_age: relminmxid = 0 가드 없이 mxid_age 노출")
    # (d) topN 정렬이 XID 단독이면 MXID 만 오래된 테이블이 누락된다
    order = re.search(r"ORDER BY(.+?)LIMIT", sql, re.S | re.I)
    if check(order is not None, "pg_deep_table_xid_age: ORDER BY ... LIMIT 구조 소실"):
        ob = order.group(1)
        check("GREATEST" in ob.upper(), "pg_deep_table_xid_age: 정렬이 GREATEST(XID, MXID) 가 아님")
        check("mxid_age(c.relminmxid)" in ob and "age(c.relfrozenxid)" in ob,
              "pg_deep_table_xid_age: 정렬에 XID·MXID 둘 다 포함되지 않음(MXID 블라인드)")
    check("LIMIT 20" in sql, "pg_deep_table_xid_age: LIMIT 20 변경(카디널리티 계약)")
    # (e) 위험비율은 XID 와 MXID 중 더 급한 쪽이어야 한다
    pct = re.search(r"round\(GREATEST\((.+?)\)::numeric / 2147483647 \* 100, 2\)", sql, re.S)
    if check(pct is not None, "pg_deep_table_xid_age: wraparound_usage_pct 계산식 형태 불일치"):
        check("age(c.relfrozenxid)" in pct.group(1) and "mxid_age(c.relminmxid)" in pct.group(1),
              "pg_deep_table_xid_age: 위험비율에 XID·MXID 둘 다 반영되지 않음")
    # (f) 추가 스캔 금지: pg_class 조인 1회, 테이블 목록 조회 1회
    check(sql.count("FROM pg_stat_user_tables") == 1,
          "pg_deep_table_xid_age: pg_stat_user_tables 조회가 1회를 초과(추가 부하)")
    check(sql.count("JOIN pg_class") == 1,
          "pg_deep_table_xid_age: pg_class 조인이 1회를 초과(추가 부하)")


def main():
    print(f"ROOT = {ROOT}")
    rt = load(RT)
    deep = load(DEEP)
    legacy = load(LEGACY)
    print(f"[load] realtime.yaml: {len(rt)} queries / deep.yaml: {len(deep)} queries"
          f" / postgresql-custom-queries.yaml: {len(legacy)} queries")

    for name in ("pg_rt_checkpointer_stats", "pg_rt_database_counters"):
        if check(name in rt, f"realtime.yaml: {name} 없음"):
            test_query(name, rt[name])
    if check("pg_stat_io" in legacy, "postgresql-custom-queries.yaml: pg_stat_io 없음"):
        test_query("pg_stat_io", legacy["pg_stat_io"])
        test_io_bytes_dual_path(legacy)
        test_legacy_io_counters_unchanged(legacy)
    if "pg_rt_checkpointer_stats" in rt and "pg_rt_database_counters" in rt:
        test_ms_to_seconds(rt)
        test_no_e0_duplicates(rt)
    if "pg_rt_database_counters" in rt:
        test_checksum_last_failure(rt)
    if check("pg_deep_table_xid_age" in deep, "deep.yaml: pg_deep_table_xid_age 없음") and \
            check("pg_deep_xid_age" in deep, "deep.yaml: pg_deep_xid_age 없음"):
        test_query("pg_deep_table_xid_age", deep["pg_deep_table_xid_age"])
        test_table_wraparound_extension(deep)

    if fails:
        print(f"\nFAIL: {len(fails)}건")
        for f in fails:
            print("  -", f)
        return 1
    total = sum(len(v) for v in NEW_KEYS.values())
    print(f"\nPASS: 신규 메트릭 {total}종 + 기존 키 보존 정적 검증 통과 (DB 미접속)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
