#!/usr/bin/env python3
"""
pg_version_compat_test.py — PostgreSQL 수집 쿼리의 버전 호환/기본 OFF 가드 오프라인 검증 (DB 접속 없음)

왜 필요한가:
  postgres_exporter 는 쿼리 1건이 실패하면 그 namespace 의 지표 전부를 잃는다. 버전별로 없는
  뷰/컬럼을 SQL 에 직접 쓰면(예: PG13 에서 pg_stat_wal, PG16 에서 shared_blk_read_time)
  파싱 단계에서 실패해 해당 행이 통째로 사라진다. 이 테스트는
    (1) 기본 빌드에 들어가는 쿼리는 버전 게이트(SQL 내 분기 또는 min/max_pg_version)를 반드시 갖고,
    (2) opt-in 쿼리(매트릭스 Custom 열 D)는 기본 빌드에 절대 포함되지 않으며 명시 지정 시에만 들어가고,
    (3) opt-in 쿼리에 부하 가드(cache_seconds, LIMIT/단일행, 라벨 수 제한)가 있는지
  를 정적으로 확인한다. 실환경 동작(실제 DB 실행 결과)은 검증하지 않는다.

실행: python3 scripts/tests/pg_version_compat_test.py   (종료코드 0 = 통과)
"""
import importlib.util
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
CM = os.path.join(ROOT, "custom-metrics")
PG_DIR = os.path.join(CM, "postgresql")
LEGACY = ["postgresql-nonaws-custom-queries.yaml", "postgresql-custom-queries.yaml"]
TIERS = ["realtime", "standard", "deep"]

# 저장소가 지원을 선언한 최저 메이저 버전(standard.yaml 주석 기준: wal_bytes/PG13+ 등).
# 이 버전 이하에서만 없는 식별자는 "지원 범위 밖"이므로 가드를 요구하지 않는다.
SUPPORTED_FLOOR = 13
# 버전에 따라 없을 수 있는 식별자 → 최소 메이저 버전(근거는 PostgreSQL 공식 문서/릴리스 노트)
VERSION_GATED = {
    "pg_stat_slru": 13,                 # PG13 신설 = 지원 하한과 동일 → 가드 불요(floor 규칙)
    "pg_stat_wal": 14,                  # PG14 신설
    "pg_stat_io": 16,                   # PG16 신설
    "pg_stat_checkpointer": 17,         # PG17 신설
    "pg_stat_subscription_stats": 15,   # PG15 신설
    "pg_stat_replication_slots": 14,    # PG14 신설
    "pg_stat_progress_analyze": 13,     # PG13 신설
    "pg_stat_progress_create_index": 12,
    "pg_stat_progress_cluster": 12,
    "pg_buffercache_summary": 16,       # pgbuffercache 1.4 / PG16
    "pg_buffercache_usage_counts": 16,
    "shared_blk_read_time": 17,         # pg_stat_statements 1.11 / PG17 (이전엔 blk_read_time)
    "shared_blk_write_time": 17,
    "local_blk_read_time": 17,
    "local_blk_write_time": 17,
    "wal_write_time": 17,               # PG18 에서 제거 — 상한 쪽 위험
    "wal_sync_time": 17,
    "jit_functions": 15,                # pg_stat_statements 1.10 / PG15
    "invalidation_reason": 17,
}
# 위 식별자를 "안전하게" 다루는 가드 표현
GUARDS = ("to_regclass", "to_regprocedure", "server_version_num", "to_jsonb",
          "query_to_xml", "pg_attribute", "has_function_privilege")
# 기본 빌드 쿼리가 반드시 피해야 하는 자동조치/쓰기 키워드(opt-in 포함 공통)
BANNED = [r"\bUPDATE\b", r"\bDELETE\b", r"\bINSERT\b", r"\bALTER\b", r"\bDROP\b",
          r"\bTRUNCATE\b", r"\bGRANT\b", r"pg_terminate_backend", r"pg_cancel_backend",
          r"pg_buffercache_evict", r"pg_truncate_visibility_map", r"pg_stat_reset"]
# opt-in 행의 라벨 상한. legacy pg_stat_io 와 라벨을 맞춰야 하는 pg_opt_io_fsync 가 3개
# (backend_type/object/context)이므로 3 으로 둔다. 행 수는 뷰 자체가 조합 수로 제한된다.
MAX_LABELS = 3
AGG = ("count(", "sum(", "max(", "min(", "avg(", "coalesce(", "round(", "greatest(", "least(")

fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
    return cond


def load_file(path):
    merged = {}
    with open(path, encoding="utf-8") as f:
        for d in yaml.safe_load_all(f):
            if isinstance(d, dict):
                merged.update(d)
    return merged


def build_mod():
    spec = importlib.util.spec_from_file_location(
        "build_pg_queries", os.path.join(ROOT, "scripts", "build-pg-queries.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def bare_sql(sql):
    """작은따옴표 리터럴과 -- 주석을 제거한 SQL.

    query_to_xml('...') 안의 동적 SQL 은 to_regclass/to_regprocedure/has_function_privilege 가드가
    통과한 뒤에만 실행되므로 '직접 참조'가 아니다. 가드 없이 쿼리문에 박힌 식별자만 골라내려면
    리터럴을 걷어낸 본문을 봐야 한다."""
    out = re.sub(r"--[^\n]*", " ", sql)
    return re.sub(r"'(?:[^']|'')*'", " ", out)


def gated_tokens(sql, include_floor=False):
    """가드가 필요한(지원 하한보다 늦게 생긴) 버전 의존 식별자 목록."""
    bare = bare_sql(sql)
    return [t for t, minver in VERSION_GATED.items()
            if (include_floor or minver > SUPPORTED_FLOOR)
            and re.search(r"(?<![A-Za-z0-9_])" + t + r"(?![A-Za-z0-9_])", bare)]


def test_default_queries_are_version_safe():
    """기본 빌드 대상(legacy + tier) 쿼리: 버전 게이트 식별자는 SQL 가드 또는 min/max_pg_version 필수."""
    files = [os.path.join(CM, f) for f in LEGACY] + [os.path.join(PG_DIR, t + ".yaml") for t in TIERS]
    total = 0
    for path in files:
        if not os.path.exists(path):
            continue
        for name, spec in load_file(path).items():
            total += 1
            sql = spec.get("query", "")
            toks = gated_tokens(sql)
            if not toks:
                continue
            has_sql_guard = any(g in sql for g in GUARDS)
            has_meta_gate = any(k in spec for k in ("min_pg_version", "max_pg_version"))
            check(has_sql_guard or has_meta_gate,
                  f"{os.path.basename(path)}:{name}: 버전 의존 식별자 {toks} 를 가드 없이 직접 참조"
                  " (SQL 가드 또는 min_pg_version 필요)")
            for pat in BANNED:
                check(not re.search(pat, sql, re.I), f"{name}: 금지 키워드 {pat}")
    # 동적 SQL(query_to_xml) 은 문자열 조립이라 괄호/따옴표가 깨지기 쉽다 — 전체 쿼리에 균형 검사.
    for path in files:
        if not os.path.exists(path):
            continue
        for name, spec in load_file(path).items():
            sql = spec.get("query", "")
            check(sql.count("(") == sql.count(")"), f"{name}: 괄호 불균형")
            check(sql.count("'") % 2 == 0, f"{name}: 단일 따옴표 불균형")
            check("''''" not in sql, f"{name}: 4중 따옴표(이스케이프 오류)")
            if "query_to_xml" in sql:
                check("xpath(" in sql or "xmltable(" in sql.lower(),
                      f"{name}: query_to_xml 결과를 xpath/XMLTABLE로 풀지 않음")
                if "xmltable(" in sql.lower():
                    for metric in spec.get("metrics", []):
                        for column in metric:
                            # A mapped XML column can also be projected under an alias.
                            projection = re.split(r"\bFROM\s+XMLTABLE", sql, maxsplit=1, flags=re.I)[0]
                            alias = re.search(rf"\b([a-z_]+)\s+AS\s+{re.escape(column)}\b", projection, re.I)
                            mapped_alias = bool(alias and f"PATH '{alias.group(1)}'" in sql)
                            check(f"PATH '{column}'" in sql or mapped_alias,
                                  f"{name}: XMLTABLE에 {column} 출력 매핑이 없음")
    print(f"[default] 검사한 쿼리 {total}개 (금지키워드/버전가드/괄호·따옴표 균형)")


def test_meta_keys_not_leaked():
    """min/max_pg_version 은 빌드 전용 메타키 — exporter 설정 출력에 남으면 안 된다."""
    mod = build_mod()
    merged = mod.build()
    for name, spec in merged.items():
        for k in ("min_pg_version", "max_pg_version"):
            check(k not in spec, f"build: {name} 출력에 메타키 {k} 가 남아 있음")
    print(f"[build] 기본 빌드 {len(merged)}개 쿼리에 메타키 유출 없음")
    return mod, merged


def test_version_gate_failsafe(mod, merged):
    """대상 버전을 모르면 버전 게이트 쿼리는 기본 제외(fail-safe)되고, 버전을 주면 범위대로 동작한다."""
    # (1) 기본 수집 쿼리는 런타임 가드로 작성돼 버전 게이트 없이도 전량 로드돼야 한다
    pg13 = mod.build(pg_version=13)
    pg16 = mod.build(pg_version=16)
    check(len(pg13) == len(merged) == len(pg16),
          f"기본 수집 쿼리 수가 버전에 따라 달라짐(unknown={len(merged)}, PG13={len(pg13)}, PG16={len(pg16)})"
          " — 기본 경로에 버전 게이트가 남아 있다")
    for key in ("pg_stat_io", "pg_stat_wal", "pg_stat_slru"):
        check(key in pg13, f"build(pg_version=13): {key} 가 빠짐(런타임 가드라 포함돼야 한다)")
    # (2) 직접 SQL 이 남은 opt-in 은 버전 미지정 시 제외, 버전 지정 시 포함
    unknown = mod.build(optional=["pg16-io-fsync"])
    check("pg_opt_io_fsync" not in unknown,
          "--optional pg16-io-fsync + 버전 미지정: 직접 pg_stat_io SQL 이 포함됨(fail-safe 위반)")
    forced = mod.build(optional=["pg16-io-fsync"], allow_unknown_version=True)
    check("pg_opt_io_fsync" in forced, "--allow-unknown-version 에서도 제외됨(명시 우회가 동작하지 않음)")
    ok16 = mod.build(optional=["pg16-io-fsync"], pg_version=16)
    check("pg_opt_io_fsync" in ok16, "build(pg_version=16): PG16 전용 opt-in 이 빠짐")
    old15 = mod.build(optional=["pg16-io-fsync"], pg_version=15)
    check("pg_opt_io_fsync" not in old15, "build(pg_version=15): PG16 전용 opt-in 이 포함됨")
    check(mod._parse_pg_version("160003") == 16, "_parse_pg_version(server_version_num) 파싱 오류")
    check(mod._parse_pg_version("16.3") == 16, "_parse_pg_version('16.3') 파싱 오류")
    check(mod._parse_pg_version(None) is None, "_parse_pg_version(None) 은 None 이어야 함")
    print(f"[gate] 기본 {len(merged)}개(버전 무관) / opt-in 버전게이트 fail-safe 확인")


def test_optional_default_off(mod, merged):
    """opt-in(D) 파일: 기본 빌드 제외 + 명시 지정 시 포함 + 부하 가드 보유."""
    names = mod.list_optional()
    check(len(names) >= 4, f"opt-in 파일이 {len(names)}개 — 4개 이상 기대(fsync/pgstattuple/buffercache/visibility)")
    for n in ("pg16-io-fsync", "pgstattuple-bloat", "pg-buffercache", "pg-visibility"):
        check(n in names, f"opt-in 목록에 {n} 없음")
    for n in names:
        path = os.path.join(PG_DIR, "optional-" + n + ".yaml")
        q = load_file(path)
        check(bool(q), f"optional-{n}.yaml: 쿼리 없음")
        for key, spec in q.items():
            # (1) 기본 빌드에 절대 없어야 한다 = D(기본 OFF)
            check(key not in merged, f"optional-{n}.yaml: {key} 가 기본 빌드에 포함됨(D 위반)")
            # (2) 명시 지정 시 포함된다 = 활성화 경로 동작
            # 버전 게이트가 달린 opt-in 은 대상 버전을 함께 줘야 포함된다(fail-safe 기본값).
            enabled = mod.build(optional=[n], pg_version=18)
            check(key in enabled,
                  f"--optional {n} --pg-version 18: {key} 가 포함되지 않음(활성화 경로 고장)")
            # (3) 부하 가드
            check(int(spec.get("cache_seconds", 0)) >= 60,
                  f"optional-{n}.yaml: {key} cache_seconds={spec.get('cache_seconds')} (>=60 필요)")
            sql = spec.get("query", "")
            low = sql.lower()
            # A global aggregate has one output row even without WHERE/LIMIT.
            # This bounds output cardinality, NOT the number of scanned functions.
            # Function tracking overhead is separately opt-in with a 300s cache.
            global_function_aggregate = (
                key == "pg_opt_function_stats"
                and re.search(r"\bcount\s*\(\s*\*\s*\)", low) is not None
                and "from pg_stat_user_functions" in low
                and not re.search(r"\bgroup\s+by\b|\bunion\b|\bover\s*\(", low)
            )
            bounded = ("query_to_xml" in sql          # 단일행/집계 간접 실행
                       or "limit" in low              # 대상 건수 상한
                       or "where" in low              # 기존 필터 가드
                       or global_function_aggregate) # 함수별 라벨 없는 전체 집계
            check(bounded, f"optional-{n}.yaml: {key} 에 건수 상한 가드(LIMIT/단일행/WHERE) 없음")
            labels = [c for m in spec.get("metrics", [])
                      for c, meta in m.items() if str(meta.get("usage", "")).upper() == "LABEL"]
            check(len(labels) <= MAX_LABELS,
                  f"optional-{n}.yaml: {key} LABEL {len(labels)}개 > {MAX_LABELS}")
            for pat in BANNED:
                check(not re.search(pat, sql, re.I), f"optional-{n}.yaml: {key} 금지 키워드 {pat}")
            # LIMIT 으로 건수가 묶여 있으면 집계는 요구하지 않는다(테이블별 실측 행이 목적인 경우).
            check("limit" in low or any(a in low for a in AGG),
                  f"optional-{n}.yaml: {key} LIMIT 도 집계도 없음 — row dump 의심")
            # (4) 전제조건/활성화 방법이 문서화돼 있어야 한다
            head = open(path, encoding="utf-8").read()
            check("--optional" in head, f"optional-{n}.yaml: 활성화(enable) 방법 주석 없음")
            check("기본" in head and "OFF" in head.upper(),
                  f"optional-{n}.yaml: 기본 OFF 명시 없음")
    print(f"[optional] {len(names)}개 opt-in 파일 기본 OFF/활성화 경로/가드 확인")


def test_optional_input_hardening(mod):
    """opt-in 이름 allowlist(경로 탈출 차단) + cache/주기 값 검증."""
    def rejects(fn, label):
        try:
            fn()
        except SystemExit:
            return True
        except Exception as exc:                      # 예상 외 예외도 실패로 본다
            check(False, f"{label}: SystemExit 대신 {type(exc).__name__}")
            return True
        check(False, f"{label}: 거부되지 않음")
        return False

    for bad in ("../../etc/passwd", "pg-buffercache/../x", "..", "postgresql/optional-pg-visibility",
                "pg-buffercache\\x", "nope"):
        rejects(lambda b=bad: mod.build(optional=[b]), f"build(optional={bad!r})")
        rejects(lambda b=bad: mod.validate_optional([b]), f"validate_optional({bad!r})")
    # 정상 이름은 통과하고 공백/중복은 정리된다
    names = mod.list_optional()
    check(mod.validate_optional([names[0], " " + names[0] + " ", ""]) == [names[0]],
          "validate_optional: 공백/중복 정리 실패")
    for bad in ("-5", "0", "abc", ""):
        rejects(lambda b=bad: mod._positive_sec(b, "TEST"), f"_positive_sec({bad!r})")
    check(mod._positive_sec("", "TEST", 300) == 300, "_positive_sec: 빈 값 + 기본값 처리 실패")
    check(mod._positive_sec("60", "TEST") == 60, "_positive_sec: 정상 값 거부")
    # 파일에 적힌 cache_seconds 도 build 단계에서 검증된다
    check(hasattr(mod, "_check_cache"), "_check_cache 가드 없음")
    rejects(lambda: mod._check_cache({"cache_seconds": -1}, "q", "x.yaml"), "_check_cache(-1)")
    print(f"[hardening] opt-in allowlist/경로탈출/cache 값 검증 확인 (allow={names})")


def test_new_rows_present(merged):
    """이번 보완에서 추가한 기본 수집 행 + plan time 컬럼."""
    for name in ("pg_std_maintenance_progress", "pg_std_checkpoint_control"):
        check(name in merged, f"신규 standard 쿼리 누락 {name}")
        if name in merged:
            check(merged[name].get("cache_seconds") == 60,
                  f"{name}: cache_seconds={merged[name].get('cache_seconds')} (60 기대)")
    top = merged.get("pg_std_top_sql_by_time", {})
    cols = [c for m in top.get("metrics", []) for c in m]
    for c in ("plans", "total_plan_seconds", "avg_plan_seconds"):
        check(c in cols, f"pg_std_top_sql_by_time: plan time 컬럼 {c} 없음(PG-013)")
    sql = top.get("query", "")
    check("to_jsonb(s)->>'blk_read_time'" in sql,
          "pg_std_top_sql_by_time: 1.11 이전 blk_read_time 폴백 없음")
    check("shared_blk_read_time" not in bare_sql(sql),
          "pg_std_top_sql_by_time: shared_blk_read_time 하드 참조 잔존(1.11 미만 환경에서 실패)")
    wal = merged.get("pg_std_wal_stats", {})
    wcols = [c for m in wal.get("metrics", []) for c in m]
    check("wal_stats_supported" in wcols, "pg_std_wal_stats: wal_stats_supported 플래그 없음")
    check("pg_stat_wal" not in bare_sql(wal.get("query", "")),
          "pg_std_wal_stats: pg_stat_wal 직접 참조 잔존(PG13 에서 실패)")
    # legacy/nonaws 쪽 동일 결함도 회귀 방지 대상
    for key in ("pg_stat_wal", "pg_stat_io", "pg_stat_slru", "pg_wal_stats", "pg_top_sql_by_time"):
        q = merged.get(key, {}).get("query", "")
        check(bool(q), f"legacy 쿼리 {key} 가 기본 빌드에 없음")
        check(not gated_tokens(q),
              f"{key}: 버전 의존 식별자 {gated_tokens(q)} 직접 참조(런타임 가드로 감싸야 함)")
    print("[new] 신규/수정 행 확인 완료")


def main():
    print(f"ROOT = {ROOT}")
    test_default_queries_are_version_safe()
    mod, merged = test_meta_keys_not_leaked()
    test_version_gate_failsafe(mod, merged)
    test_optional_default_off(mod, merged)
    test_optional_input_hardening(mod)
    test_new_rows_present(merged)
    if fails:
        print(f"\nFAIL: {len(fails)}건")
        for f in fails:
            print("  -", f)
        return 1
    print("\nPASS: 버전 호환/기본 OFF 가드 정적 검증 통과 (DB 미접속)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
