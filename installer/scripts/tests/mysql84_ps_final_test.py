#!/usr/bin/env python3
"""
mysql84_ps_final_test.py — MySQL 8.4 Performance Schema 최종 감사 보완분 오프라인 검증 (DB 접속 없음)

검증 대상:
  custom-metrics/mysql/realtime.yaml  — mysql_rt_active_sessions_total/by_state 수정 2건
  custom-metrics/mysql/standard.yaml  — mysql_std_top_sql_by_time 확장(QUANTILE/LAST_SEEN) +
                                         신규 쿼리 4건(consumer hierarchy, instrument ratio,
                                         error codes, variable drift)
실행: python3 scripts/tests/mysql84_ps_final_test.py
종료코드 0 = 전체 통과. DB/AWS에 접속하지 않는 정적 검사다(실환경 동작은 검증하지 않음).
converter(convert-mysql-collectors.py)는 이 테스트에서 실행하지 않는다 — main이 전체 final 후 별도 실행.
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
MYSQL_DIR = os.path.join(ROOT, "custom-metrics", "mysql")

import yaml

FIXED_REALTIME = ["mysql_rt_active_sessions_total", "mysql_rt_active_sessions_by_state"]
NEW_STANDARD = [
    "mysql_std_ps_consumer_hierarchy",
    "mysql_std_ps_instrument_disabled_ratio",
    "mysql_std_errors_by_code",
    "mysql_std_variable_drift_summary",
]
EXTENDED_STANDARD = ["mysql_std_top_sql_by_time"]

# 신규/확장 쿼리에서 허용하는 LABEL 컬럼(저카디널리티 전용).
LABEL_ALLOWLIST = {
    "sql_digest", "schema_name",                       # top_sql_by_time (기존 허용분)
    "consumer_name", "parent_consumer",                  # consumer hierarchy
    "instrument_category",                               # instrument ratio
    "error_number", "error_name",                        # error codes
    "source",                                            # variable drift
    "wait_state",                                        # realtime active_sessions_by_state
}
MAX_LABELS = 2

# read-only / 보안 금지 키워드
BANNED = [
    r"\bUPDATE\b", r"\bDELETE\b", r"\bINSERT\b", r"\bALTER\b", r"\bDROP\b",
    r"\bTRUNCATE\b", r"\bGRANT\b", r"\bCREATE\b", r"\bSET\s+GLOBAL\b",
    r"\bKILL\b",
]
# variables_info 쿼리에서 절대 노출 금지(보안: SET_USER/HOST/값/경로)
FORBIDDEN_VARINFO_COLUMNS = [
    r"\bSET_USER\b", r"\bSET_HOST\b", r"\bVARIABLE_VALUE\b", r"\bVARIABLE_PATH\b",
]
AGG = ("count(", "sum(", "max(", "min(", "avg(", "round(", "case", "coalesce(")

fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
    return cond


def load_tier(tier):
    path = os.path.join(MYSQL_DIR, tier + ".yaml")
    with open(path, encoding="utf-8") as f:
        docs = [d for d in yaml.safe_load_all(f) if isinstance(d, dict)]
    merged = {}
    for d in docs:
        merged.update(d)
    return path, merged


def sql_aliases(sql):
    return {m.lower() for m in re.findall(r"\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", sql, re.I)}


def common_checks(tier, name, spec):
    sql = spec.get("query", "")
    mets = spec.get("metrics", [])
    check(bool(sql.strip()), f"{tier}.{name}: query 비어 있음")
    check(bool(mets), f"{tier}.{name}: metrics 정의 없음")

    for pat in BANNED:
        check(not re.search(pat, sql, re.I), f"{tier}.{name}: 금지 키워드 매치 {pat}")

    aliases = sql_aliases(sql)
    cols, labels = [], []
    for m in mets:
        (col, meta), = m.items()
        cols.append(col)
        if str(meta.get("usage", "")).upper() == "LABEL":
            labels.append(col)
        check(bool(str(meta.get("description", "")).strip()), f"{tier}.{name}.{col}: description 없음")
        check(col.lower() in aliases, f"{tier}.{name}.{col}: SQL alias 없음(metrics<->SQL 불일치)")
    check(len(cols) == len(set(cols)), f"{tier}.{name}: metrics 컬럼 중복")

    check(len(labels) <= MAX_LABELS, f"{tier}.{name}: LABEL {len(labels)}개 > {MAX_LABELS}")
    for l in labels:
        check(l in LABEL_ALLOWLIST, f"{tier}.{name}: 허용되지 않은 LABEL '{l}' (고카디널리티/신원노출 금지)")

    check(sql.count("(") == sql.count(")"), f"{tier}.{name}: 괄호 불균형")
    check(sql.count("'") % 2 == 0, f"{tier}.{name}: 단일 따옴표 불균형")
    check("''''" not in sql, f"{tier}.{name}: 4중 따옴표(이스케이프 오류) 발견")
    return sql, mets, cols, labels


def test_realtime_fix():
    path, q = load_tier("realtime")
    print(f"[realtime] {len(q)} queries ({path})")
    for name in FIXED_REALTIME:
        if not check(name in q, f"realtime: 수정 대상 누락 {name}"):
            continue
        sql, mets, cols, labels = common_checks("realtime", name, q[name])
        low = sql.lower()
        # self-connection 제외 확인 (Bug 1 재발 방지)
        check("connection_id()" in low, f"{name}: CONNECTION_ID() self-exclusion 없음(Bug1 재발)")
        check("processlist_id != connection_id()" in low.replace("  ", " "),
              f"{name}: PROCESSLIST_ID != CONNECTION_ID() 패턴 없음")
        if name == "mysql_rt_active_sessions_by_state":
            # 'CPU' 라는 잘못된 추정 라벨이 다시 등장하지 않는지(Bug 2 재발 방지)
            check("'cpu' as wait_state" not in low, f"{name}: 'CPU' 추정 라벨 재등장(Bug2 재발)")
            check("active_unclassified" in low, f"{name}: active_unclassified 폴백 없음")
            check("union all" not in low, f"{name}: UNION ALL 분기(과소집계 유발 구조) 재등장")


def test_standard_additions():
    path, q = load_tier("standard")
    print(f"[standard] {len(q)} queries ({path})")

    # 1) 확장된 digest 쿼리: 기존 컬럼 보존 + 신규 컬럼 추가, 별도 scan 생성 아님(단일 쿼리 내 확장)
    for name in EXTENDED_STANDARD:
        if not check(name in q, f"standard: 확장 대상 누락 {name}"):
            continue
        sql, mets, cols, labels = common_checks("standard", name, q[name])
        low = sql.lower()
        for must in ("quantile_95", "quantile_99", "quantile_999", "last_seen"):
            check(must in low, f"{name}: {must} 미포함(확장 누락)")
        check("from performance_schema.events_statements_summary_by_digest" in low,
              f"{name}: 단일 FROM(별도 scan 아님) 확인 실패")
        check(low.count("from performance_schema.events_statements_summary_by_digest") == 1,
              f"{name}: digest 테이블 중복 scan 의심(2회 이상 FROM)")

    # 2) 신규 쿼리 4건: 존재 + 집계/그룹핑(원시 dump 금지) + 보안 가드
    for name in NEW_STANDARD:
        if not check(name in q, f"standard: 신규 쿼리 누락 {name}"):
            continue
        sql, mets, cols, labels = common_checks("standard", name, q[name])
        low = sql.lower()
        # raw dump 금지 규칙: 집계/GROUP BY가 있으면 통과. 없는 경우에도 WHERE 필터 +
        # LIMIT이 함께 있으면(=의미있는 부분집합으로 한정된 진단 리스트) 허용한다
        # (예: errors_by_code 는 에러코드별 1행이 본래 그레인이며 WHERE>0 + LIMIT 30 으로
        #  bounded 되어 있어 raw dump 로 보지 않는다).
        has_agg = any(a in low for a in AGG) or "group by" in low
        has_bounded_list = ("where" in low) and ("limit" in low)
        check(has_agg or has_bounded_list,
              f"{name}: 집계/GROUP BY 도 없고 WHERE+LIMIT bounded 리스트도 아님 — raw dump 의심")

        if name == "mysql_std_variable_drift_summary":
            for pat in FORBIDDEN_VARINFO_COLUMNS:
                check(not re.search(pat, sql, re.I), f"{name}: 금지 컬럼 노출 {pat}(보안 위반)")
            check("variable_source" in low, f"{name}: VARIABLE_SOURCE 필터 없음")
            check("'dynamic'" in low, f"{name}: DYNAMIC 필터 없음(런타임 변경분만 대상이어야 함)")

        if name == "mysql_std_ps_consumer_hierarchy":
            check("parent_consumer" in low, f"{name}: parent_consumer 계층 컬럼 없음")
            check("global_instrumentation" in low and "thread_instrumentation" in low,
                  f"{name}: consumer 계층 최상위 2단계 미반영")

        if name == "mysql_std_errors_by_code":
            check("sum_error_raised > 0" in low, f"{name}: SUM_ERROR_RAISED > 0 가드 없음")
            check("limit 30" in low, f"{name}: LIMIT 30 가드 없음(결과 행수 bounded 가드)")

        if name == "mysql_std_ps_instrument_disabled_ratio":
            check("disabled_ratio" in low, f"{name}: disabled_ratio 컬럼 없음")

    return q


def test_no_alert_wiring_comment():
    """경보 금지 주석이 instrumentation health 쿼리 주변에 실제로 존재하는지(문서화 요건)."""
    path, _ = load_tier("standard")
    with open(path, encoding="utf-8") as f:
        c = f.read()
    check("경보(alert) 금지" in c or "알림" in c and "금지" in c,
          "standard.yaml: instrumentation health 비경보(no-alert) 주석 누락")
    check("freeze" in c.lower() or "정지된" in c, "standard.yaml: freeze/정지 시점 구분 주석 누락")


def main():
    print(f"ROOT = {ROOT}")
    test_realtime_fix()
    test_standard_additions()
    test_no_alert_wiring_comment()
    if fails:
        print(f"\nFAIL: {len(fails)}건")
        for f in fails:
            print("  -", f)
        return 1
    print(f"\nPASS: realtime 수정 {len(FIXED_REALTIME)}건 + standard 확장 {len(EXTENDED_STANDARD)}건 "
          f"+ 신규 {len(NEW_STANDARD)}건 정적 검증 통과 (DB 미접속, converter 미실행)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
