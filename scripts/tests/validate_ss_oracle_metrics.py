#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""validate_ss_oracle_metrics.py — SQL Server/Oracle 커스텀 메트릭 확장(GAP-EXPANSION)의
오프라인 정적 검증. AWS 호출·kubectl·DB 접속을 하지 않고 소스 YAML 만 검사한다.

실행: python3 scripts/tests/validate_ss_oracle_metrics.py
종료코드 0 = 전원 통과.
"""
import os
import re
import functools
import subprocess
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
CM = os.path.join(ROOT, "custom-metrics")
SS = os.path.join(CM, "sqlserver")
ORA_OFFICIAL = os.path.join(CM, "oracle", "official")

PASS, FAIL = [0], [0]

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def ok(msg):
    PASS[0] += 1
    print("  PASS  %s" % msg)


def bad(msg, detail=""):
    FAIL[0] += 1
    print("  FAIL  %s" % msg)
    if detail:
        print("        %s" % detail)


def section(t):
    print("\n== %s" % t)


def load(p):
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f)


def text(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


# 신규(GAP-EXPANSION) 식별자 — 구현과 테스트가 함께 틀리지 않도록 명시적으로 고정한다.
NEW_SS_QUERIES = {
    "realtime.yaml": ["sqlserver_rt_blocking_chain", "sqlserver_rt_tempdb_contention",
                      "sqlserver_rt_version_store_age"],
    "standard.yaml": ["sqlserver_std_file_growth_config", "sqlserver_std_tempdb_file_config"],
    "deep.yaml": ["sqlserver_deep_plan_cache_bloat", "sqlserver_deep_plan_recompile_pressure"],
}
NEW_SS_METRIC_PREFIXES = [
    "sqlserver_rt_blocking_chain_", "sqlserver_rt_tempdb_contention_",
    "sqlserver_rt_version_store_age_", "sqlserver_std_log_reuse_wait_",
    "sqlserver_std_file_growth_config_", "sqlserver_std_tempdb_file_config_",
    "sqlserver_deep_plan_cache_bloat_", "sqlserver_deep_plan_recompile_pressure_",
]
NEW_ORA_CONTEXTS = {
    "realtime.yaml": ["sup_blocking_chain", "sup_wait_events_focus"],
    "standard.yaml": ["sup_undo_risk", "sup_redo_group_state", "sup_latch_contention",
                      "sup_parallel_downgrade"],
}
SS_LABEL_ALLOWLIST = {"database_name", "file_type", "logical_name", "log_reuse_wait"}
# [REL-046] 구성 인벤토리 쿼리: 행 수가 DB 파일 수로 유계이고 각 파일 설정을 라벨로 노출해야
#   의미가 있어 집계/TOP N 이 부적절하다. 카디널리티 체크에서 면제(파일 수는 유계 — row dump 아님).
SS_CARDINALITY_EXEMPT = {"sqlserver_std_file_growth_config"}
ORA_LABEL_ALLOWLIST = {"event_name", "latch_name", "stat_name"}

# read-only 계약: 상태를 바꾸는 토큰은 신규 SQL 어디에도 없어야 한다.
FORBIDDEN = re.compile(
    r"\b(KILL|ALTER|UPDATE|DELETE|INSERT|MERGE|TRUNCATE|DROP|CREATE|GRANT|REVOKE|"
    r"DBCC|EXEC|EXECUTE|SHRINKFILE|REBUILD|REORGANIZE|VACUUM|ANALYZE|DBMS_STATS|"
    r"COMMIT|ROLLBACK|LOCK\s+TABLE|FOR\s+UPDATE|SET\s+GLOBAL)\b", re.I)
# Diagnostics/Tuning Pack 종속 객체 (기본 수집 파일에서 금지)
PACK_ONLY = re.compile(
    r"(V\$ACTIVE_SESSION_HISTORY|GV\$ACTIVE_SESSION_HISTORY|X\$ASH|"
    r"DBMS_WORKLOAD_REPOSITORY|DBMS_ADDM|DBMS_SQLTUNE|"
    r"DBA_HIST_(?!SNAPSHOT\b|DATABASE_INSTANCE\b|SNAP_ERROR\b|SEG_STAT\b|SEG_STAT_OBJ\b|UNDOSTAT\b)\w+)", re.I)
AGG = re.compile(r"\b(COUNT|SUM|MAX|MIN|AVG|STDEV)\s*\(", re.I)


def ss_new_queries(doc, fn):
    out = {}
    for q in doc.get("queries") or []:
        if q.get("query_name") in NEW_SS_QUERIES[fn]:
            out[q["query_name"]] = q["query"]
    return out


def ss_new_metrics(doc):
    return [m for m in doc.get("metrics") or []
            if any(m.get("metric_name", "").startswith(p) for p in NEW_SS_METRIC_PREFIXES)]


def has_noncomment_reference(content, name):
    """Ignore full-line comments, not executable strings or inline code.

    This conservative static guard detects references, not runtime reachability.
    """
    return any(name in line for line in content.splitlines()
               if not line.lstrip().startswith("#"))


def main():
    section("T0 opt-in reference scanner regression")
    sample = "optional-diagnostics-pack.yaml"
    assert not has_noncomment_reference("  # 설명: " + sample, sample)
    assert has_noncomment_reference("file: " + sample, sample)
    assert has_noncomment_reference('cat "' + sample + '" # enabled', sample)
    ok("설명 주석은 제외하고 실제 설정/스크립트 참조는 검출")
    section("T1 YAML 파싱 및 신규 식별자 존재")
    ss_docs = {}
    for fn, names in NEW_SS_QUERIES.items():
        p = os.path.join(SS, fn)
        try:
            ss_docs[fn] = load(p)
        except Exception as e:
            bad("YAML 파싱 실패 sqlserver/%s" % fn, str(e))
            continue
        got = set(ss_new_queries(ss_docs[fn], fn))
        if got == set(names):
            ok("sqlserver/%s 신규 query %d종" % (fn, len(names)))
        else:
            bad("sqlserver/%s 신규 query 불일치" % fn, "missing=%s" % (set(names) - got))
    ora_docs = {}
    for fn, names in NEW_ORA_CONTEXTS.items():
        p = os.path.join(ORA_OFFICIAL, fn)
        try:
            ora_docs[fn] = load(p)
        except Exception as e:
            bad("YAML 파싱 실패 oracle/official/%s" % fn, str(e))
            continue
        got = {m.get("context") for m in ora_docs[fn].get("metrics") or []}
        if set(names) <= got:
            ok("oracle/official/%s 신규 context %d종" % (fn, len(names)))
        else:
            bad("oracle/official/%s 신규 context 누락" % fn, "missing=%s" % (set(names) - got))

    section("T2 sql_exporter 0.14.3 계약 (values 1개 / query_ref 존재 / 중복 메트릭명 없음)")
    for fn, doc in ss_docs.items():
        qnames = {q.get("query_name") for q in doc.get("queries") or []}
        allnames = [m.get("metric_name") for m in doc.get("metrics") or []]
        if len(allnames) == len(set(allnames)):
            ok("sqlserver/%s 메트릭명 유일" % fn)
        else:
            dup = [n for n in set(allnames) if allnames.count(n) > 1]
            bad("sqlserver/%s 메트릭명 중복" % fn, str(dup))
        prob = []
        for m in ss_new_metrics(doc):
            if len(m.get("values") or []) != 1 and not m.get("value_label"):
                prob.append("%s: values>1 인데 value_label 없음" % m["metric_name"])
            ref = m.get("query_ref")
            if ref and ref not in qnames:
                prob.append("%s: query_ref 미정의(%s)" % (m["metric_name"], ref))
            if not ref and not m.get("query"):
                prob.append("%s: query/query_ref 둘 다 없음" % m["metric_name"])
        if prob:
            bad("sqlserver/%s 계약 위반" % fn, "; ".join(prob))
        else:
            ok("sqlserver/%s 신규 메트릭 계약 준수(%d종)" % (fn, len(ss_new_metrics(doc))))

    section("T3 read-only 계약 (상태 변경 토큰 0건)")
    for fn, doc in ss_docs.items():
        sqls = list(ss_new_queries(doc, fn).values())
        sqls += [m["query"] for m in ss_new_metrics(doc) if m.get("query")]
        hit = [m.group(0) for s in sqls for m in [FORBIDDEN.search(s)] if m]
        if hit:
            bad("sqlserver/%s 금지 토큰" % fn, str(hit))
        else:
            ok("sqlserver/%s 신규 SQL %d건 read-only" % (fn, len(sqls)))
    for fn, doc in ora_docs.items():
        sqls = [m["request"] for m in doc.get("metrics") or []
                if m.get("context") in NEW_ORA_CONTEXTS[fn]]
        hit = [m.group(0) for s in sqls for m in [FORBIDDEN.search(s)] if m]
        if hit:
            bad("oracle/official/%s 금지 토큰" % fn, str(hit))
        else:
            ok("oracle/official/%s 신규 SQL %d건 read-only" % (fn, len(sqls)))

    section("T4 저카디널리티 (라벨 allowlist / 집계 또는 고정 IN-list 만)")
    for fn, doc in ss_docs.items():
        bads = []
        for m in ss_new_metrics(doc):
            for lb in m.get("key_labels") or []:
                if lb not in SS_LABEL_ALLOWLIST:
                    bads.append("%s: 허용 외 라벨 %s" % (m["metric_name"], lb))
        checked = dict(ss_new_queries(doc, fn))
        checked.update({m["metric_name"]: m["query"] for m in ss_new_metrics(doc) if m.get("query")})
        for name, sql in checked.items():
            if name in SS_CARDINALITY_EXEMPT:
                continue  # [REL-046] 구성 인벤토리(파일 수로 유계) — 집계/TOP N 면제
            if not AGG.search(sql) and not re.search(r"\bTOP\s+\d+", sql, re.I):
                bads.append("%s: 집계/TOP N 없음(row dump 위험)" % name)
        if bads:
            bad("sqlserver/%s 카디널리티" % fn, "; ".join(bads))
        else:
            ok("sqlserver/%s 라벨 allowlist·집계 전용" % fn)
    for fn, doc in ora_docs.items():
        bads = []
        for m in doc.get("metrics") or []:
            if m.get("context") not in NEW_ORA_CONTEXTS[fn]:
                continue
            for lb in m.get("labels") or []:
                if lb not in ORA_LABEL_ALLOWLIST:
                    bads.append("%s: 허용 외 라벨 %s" % (m["context"], lb))
            sql = m["request"]
            bounded = AGG.search(sql) or re.search(r"ROWNUM\s*<?=\s*\d+", sql, re.I) \
                or re.search(r"\bIN\s*\(", sql)
            if not bounded:
                bads.append("%s: 집계/ROWNUM/IN-list 없음(row dump 위험)" % m["context"])
        if bads:
            bad("oracle/official/%s 카디널리티" % fn, "; ".join(bads))
        else:
            ok("oracle/official/%s 라벨 allowlist·유계 결과" % fn)

    section("T5 쿼리 타임아웃·실행 가드")
    for fn, doc in ora_docs.items():
        miss = [m.get("context") for m in doc.get("metrics") or []
                if m.get("context") in NEW_ORA_CONTEXTS[fn]
                and not (m.get("querytimeout") and m.get("scrapeinterval"))]
        if miss:
            bad("oracle/official/%s querytimeout/scrapeinterval 누락" % fn, str(miss))
        else:
            ok("oracle/official/%s 전 신규 context querytimeout+scrapeinterval 보유" % fn)
    for fn, doc in ss_docs.items():
        sqls = dict(ss_new_queries(doc, fn))
        sqls.update({m["metric_name"]: m["query"] for m in ss_new_metrics(doc) if m.get("query")})
        miss = [k for k, v in sqls.items() if "MAXDOP 1" not in v]
        if miss:
            bad("sqlserver/%s MAXDOP 1 가드 누락" % fn, str(miss))
        else:
            ok("sqlserver/%s 신규 SQL 전건 MAXDOP 1 가드" % fn)
    rt = ss_docs.get("realtime.yaml") or {}
    chain = ss_new_queries(rt, "realtime.yaml").get("sqlserver_rt_blocking_chain", "")
    if re.search(r"depth\s*<\s*\d+", chain):
        ok("블로킹 체인 재귀 깊이 가드 존재(사이클에서도 종료)")
    else:
        bad("블로킹 체인 재귀 깊이 가드 없음")
    orart = ora_docs.get("realtime.yaml") or {}
    ochain = [m["request"] for m in orart.get("metrics") or [] if m.get("context") == "sup_blocking_chain"]
    if ochain and "NOCYCLE" in ochain[0]:
        ok("Oracle CONNECT BY NOCYCLE 사이클 가드 존재")
    else:
        bad("Oracle CONNECT BY NOCYCLE 가드 없음")
    if "min_interval" in text(os.path.join(SS, "realtime.yaml")):
        ok("sqlserver realtime collector min_interval 유지(scrape 마다 실행 아님)")
    else:
        bad("sqlserver realtime min_interval 사라짐")

    section("T6 Oracle 라이선스 경계 (기본 수집 파일에 Pack 종속 객체 0건)")
    for fn in list(NEW_ORA_CONTEXTS) + ["deep.yaml"]:
        t = text(os.path.join(ORA_OFFICIAL, fn))
        hit = PACK_ONLY.findall(t)
        if hit:
            bad("oracle/official/%s Pack 종속 객체 사용" % fn, str(set(h if isinstance(h, str) else h[0] for h in hit)))
        else:
            ok("oracle/official/%s Pack 종속 객체 없음" % fn)

    section("T7 opt-in 파일은 기본 배포 경로에서 참조되지 않음 (기본 off)")
    optin = [os.path.join(SS, "optional-alwayson.yaml"),
             os.path.join(CM, "oracle", "optional-diagnostics-pack.yaml")]
    for p in optin:
        if not os.path.exists(p):
            bad("opt-in 파일 없음: %s" % p)
            continue
        try:
            load(p)
            ok("opt-in YAML 파싱: %s" % os.path.basename(p))
        except Exception as e:
            bad("opt-in YAML 파싱 실패: %s" % os.path.basename(p), str(e))
    base = [os.path.basename(p) for p in optin]
    refs = []
    for dirpath, _dirs, files in os.walk(ROOT):
        if os.sep + ".git" in dirpath:
            continue
        if dirpath.startswith(HERE):   # 검증 스크립트 자신의 디렉터리는 제외(자기참조)
            continue
        for f in files:
            if not f.endswith((".sh", ".py", ".yaml", ".yml")):
                continue
            fp = os.path.join(dirpath, f)
            if os.path.basename(fp) in base:
                continue
            try:
                t = text(fp)
            except Exception:
                continue
            for b in base:
                if has_noncomment_reference(t, b):
                    refs.append("%s -> %s" % (os.path.relpath(fp, ROOT), b))
    if refs:
        bad("opt-in 파일이 배포/스크립트에서 참조됨(기본 off 위반)", "; ".join(refs))
    else:
        ok("opt-in 파일 2종 모두 배포 경로 미참조")
    pack_in_optin = PACK_ONLY.search(text(optin[1]))
    if pack_in_optin:
        ok("Pack 종속 쿼리는 opt-in 파일에만 존재(라이선스 전제 명시 대상)")
    else:
        bad("opt-in 파일에 Pack 종속 예시가 없음(분리 의도 확인 불가)")
    if "Diagnostics Pack" in text(optin[1]):
        ok("opt-in 파일에 라이선스 전제조건 문구 존재")
    else:
        bad("opt-in 파일에 라이선스 전제조건 문구 없음")

    section("T8 기존 메트릭과의 이름 충돌 없음 (중복 생성 금지)")
    pre = {
        "sqlserver_rt_blocking_sessions_blocked_count", "sqlserver_rt_blocking_sessions_blocking_count",
        "sqlserver_rt_blocking_sessions_max_wait_time_ms", "sqlserver_deep_tempdb_usage_version_store_pages",
        "sqlserver_deep_database_file_sizes_size_mb",
    }
    newnames = set()
    for doc in ss_docs.values():
        newnames |= {m["metric_name"] for m in ss_new_metrics(doc)}
    if newnames & pre:
        bad("기존 메트릭명 재사용", str(newnames & pre))
    else:
        ok("신규 메트릭명 %d종이 기존 이름과 충돌하지 않음" % len(newnames))

    section("T9 render-tier-intervals.py 라운드트립 후에도 유효")
    rnd = os.path.join(ROOT, "scripts", "render-tier-intervals.py")
    if not os.path.exists(rnd):
        bad("render-tier-intervals.py 없음", rnd)
    else:
        for eng, d, files in (("sqlserver", SS, ["realtime.yaml", "standard.yaml", "deep.yaml"]),
                              ("oracle", ORA_OFFICIAL, ["realtime.yaml", "standard.yaml"])):
            for fn in files:
                tier = fn.replace(".yaml", "")
                r = _run([sys.executable, rnd, eng, tier, os.path.join(d, fn)],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    bad("render 실패 %s/%s" % (eng, fn), r.stderr.strip()[:200])
                    continue
                try:
                    doc = yaml.safe_load(r.stdout)
                except Exception as e:
                    bad("render 산출물 YAML 파싱 실패 %s/%s" % (eng, fn), str(e))
                    continue
                if eng == "sqlserver":
                    names = {m.get("metric_name") for m in doc.get("metrics") or []}
                    need = [n for n in names if any(n.startswith(p) for p in NEW_SS_METRIC_PREFIXES)]
                    okish = bool(need)
                else:
                    ctx = {m.get("context") for m in doc.get("metrics") or []}
                    okish = set(NEW_ORA_CONTEXTS[fn]) <= ctx
                if okish:
                    ok("render 후 신규 항목 유지: %s/%s" % (eng, fn))
                else:
                    bad("render 후 신규 항목 소실: %s/%s" % (eng, fn))

    print("\n----- 결과: PASS=%d FAIL=%d -----" % (PASS[0], FAIL[0]))
    return 1 if FAIL[0] else 0


if __name__ == "__main__":
    sys.exit(main())
