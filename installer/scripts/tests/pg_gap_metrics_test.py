#!/usr/bin/env python3
"""
pg_gap_metrics_test.py — PostgreSQL 공백/보완 메트릭 확장분 오프라인 검증 (DB 접속 없음)

검증 대상: custom-metrics/postgresql/{standard,deep}.yaml 에 추가된 신규 쿼리 11종.
실행: python3 scripts/tests/pg_gap_metrics_test.py
종료코드 0 = 전체 통과. DB/AWS 에 접속하지 않는 정적 검사다(실환경 동작은 검증하지 않음).
"""
import os
import re
import sys
import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
PG_DIR = os.path.join(ROOT, "custom-metrics", "postgresql")

import yaml

NEW_STANDARD = [
    "pg_std_slot_wal_status",
    "pg_std_slot_retention_summary",
    "pg_std_autovacuum_worker_queue",
    "pg_std_toast_dead_tuples",
    "pg_std_logical_replication_errors",
    "pg_std_logical_decoding_stats",
    "pg_std_jit_overhead",
    "pg_std_archiver_state",
    # 2026-10-15 보완: 유지보수 진행률(PG-072/073/074), 컨트롤파일 체크포인트(PG-031)
    "pg_std_maintenance_progress",
    "pg_std_checkpoint_control",
]
NEW_DEEP = [
    "pg_deep_index_drop_safety",
    "pg_deep_index_drop_scope",
    "pg_deep_extended_stats_staleness",
]
# 신규 쿼리에서 허용하는 LABEL 컬럼(저카디널리티 전용). slot_name/pid/index_name/query 등 금지.
LABEL_ALLOWLIST = {"wal_status", "slot_type", "drop_verdict"}
MAX_LABELS = 2
# read-only 강제: 쓰기/자동조치/무거운 연산 키워드 금지
BANNED = [
    r"\bUPDATE\b", r"\bDELETE\b", r"\bINSERT\b", r"\bALTER\b", r"\bDROP\b",
    r"\bTRUNCATE\b", r"\bGRANT\b", r"\bCREATE\b", r"\bVACUUM\b", r"\bANALYZE\b",
    r"\bSET\s+", r"pg_terminate_backend", r"pg_cancel_backend",
    r"pgstattuple", r"pgrowlocks", r"pageinspect", r"pg_ls_waldir",
]
AGG = ("count(", "sum(", "max(", "min(", "avg(", "coalesce(", "greatest(", "least(", "bool_or(", "bool_and(")

fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
    return cond


def load_tier(tier):
    path = os.path.join(PG_DIR, tier + ".yaml")
    with open(path, encoding="utf-8") as f:
        docs = [d for d in yaml.safe_load_all(f) if isinstance(d, dict)]
    merged = {}
    for d in docs:
        merged.update(d)
    return path, merged


def sql_aliases(sql):
    """SELECT 리스트의 ' AS alias' 를 수집(하위 CTE 포함 — 상위집합이어도 누락 탐지에 충분)."""
    return {m.lower() for m in re.findall(r"\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", sql, re.I)}


def test_tier(tier, expected):
    path, q = load_tier(tier)
    print(f"[tier] {tier}: {len(q)} queries ({path})")
    for name in expected:
        if not check(name in q, f"{tier}: 신규 쿼리 누락 {name}"):
            continue
        spec = q[name]
        sql = spec.get("query", "")
        mets = spec.get("metrics", [])
        check(bool(sql.strip()), f"{name}: query 비어 있음")
        check(bool(mets), f"{name}: metrics 정의 없음")

        # 1) read-only / 자동조치 금지
        for pat in BANNED:
            check(not re.search(pat, sql, re.I), f"{name}: 금지 키워드 매치 {pat}")

        # 2) 메트릭 컬럼 ↔ SQL alias 양방향 일치
        aliases = sql_aliases(sql)
        cols, labels = [], []
        for m in mets:
            (col, meta), = m.items()
            cols.append(col)
            if str(meta.get("usage", "")).upper() == "LABEL":
                labels.append(col)
            check(bool(str(meta.get("description", "")).strip()), f"{name}.{col}: description 없음")
            check(col.lower() in aliases, f"{name}.{col}: SQL alias 없음(metrics↔SQL 불일치)")
        check(len(cols) == len(set(cols)), f"{name}: metrics 컬럼 중복")

        # 3) 라벨 카디널리티 가드
        check(len(labels) <= MAX_LABELS, f"{name}: LABEL {len(labels)}개 > {MAX_LABELS}")
        for l in labels:
            check(l in LABEL_ALLOWLIST, f"{name}: 허용되지 않은 LABEL '{l}' (고카디널리티 금지)")

        # 4) 집계 형태(전체 row dump 금지): 집계함수 또는 GROUP BY 가 있어야 한다
        low = sql.lower()
        check(any(a in low for a in AGG) or "group by" in low,
              f"{name}: 집계(count/sum/max/...) 또는 GROUP BY 없음 — row dump 의심")

        # 5) 괄호/따옴표 균형
        check(sql.count("(") == sql.count(")"), f"{name}: 괄호 불균형")
        check(sql.count("'") % 2 == 0, f"{name}: 단일 따옴표 불균형")
        check("''''" not in sql, f"{name}: 4중 따옴표(이스케이프 오류) 발견")
    return q


def test_build():
    """build-pg-queries.py 머지 성공 + cache_seconds 주입 확인(키 중복 시 SystemExit)."""
    spec = importlib.util.spec_from_file_location(
        "build_pg_queries", os.path.join(ROOT, "scripts", "build-pg-queries.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    merged = mod.build()
    print(f"[build] merged queries: {len(merged)}")
    for name in NEW_STANDARD:
        check(name in merged, f"build: standard 신규 {name} 미포함")
        if name in merged:
            check(merged[name].get("cache_seconds") == 60,
                  f"build: {name} cache_seconds={merged[name].get('cache_seconds')} (60 기대)")
    for name in NEW_DEEP:
        check(name in merged, f"build: deep 신규 {name} 미포함")
        if name in merged:
            check(merged[name].get("cache_seconds") == 3600,
                  f"build: {name} cache_seconds={merged[name].get('cache_seconds')} (3600 기대)")
    # 등급 분리: bronze(realtime only) 는 신규 쿼리를 포함하지 않는다
    bronze = mod.build(tiers=["realtime"])
    for name in NEW_STANDARD + NEW_DEEP:
        check(name not in bronze, f"build(--tiers realtime): {name} 가 포함됨")


def main():
    print(f"ROOT = {ROOT}")
    test_tier("realtime", [])
    test_tier("standard", NEW_STANDARD)
    test_tier("deep", NEW_DEEP)
    test_build()
    if fails:
        print(f"\nFAIL: {len(fails)}건")
        for f in fails:
            print("  -", f)
        return 1
    print(f"\nPASS: 신규 {len(NEW_STANDARD) + len(NEW_DEEP)}종 정적 검증 통과 (DB 미접속)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
