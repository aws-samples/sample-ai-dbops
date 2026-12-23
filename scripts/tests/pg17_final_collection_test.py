#!/usr/bin/env python3
"""
pg17_final_collection_test.py — PostgreSQL standard.yaml 보완분 오프라인 정적 검증 (DB 접속 없음)

검증 대상 (custom-metrics/postgresql/standard.yaml, 보완 5개 네임스페이스):
  pg_std_lock_counts            — waitstart 를 to_jsonb 경유로 읽는 PG13 안전성 + 대기나이 미확인 분리
  pg_std_slot_retention_summary — failover/synced 컬럼의 PG17 가드, synced 는 standby 전용(primary=NULL)
  pg_std_recovery_prefetch      — recovery_prefetch=off 제외, OS/Aurora no-op 주의, 승격 후 누적 이력,
                                  통계 리셋 시점
  pg_std_connection_security    — client backend/walsender 고정 2행, unknown 의 LEFT JOIN 가드,
                                  모니터 자기 세션 제외
  pg_std_maintenance_progress   — COPY tuples/CALLBACK, basebackup checkpoint/WAL archive 대기 phase

검증 방식
  1) 쿼리 최상위 SELECT 의 출력 컬럼 ↔ metrics 항목 **양방향** 일치
  2) 기존 metric 이름 전수 고정(freeze) — 이름 변경/삭제 감지
  3) master / cache_seconds 선언 검증
  4) 보완분의 가드 문구를 소스 텍스트에서 직접 확인
  5) **뮤테이션 검출** — 가드를 제거한 변형본을 메모리에서 만들어 해당 검사가 실제로 실패하는지 확인
     (검사가 공허하지 않음을 증명한다)

한계 — 솔직히 명시
  * 실제 PostgreSQL 인스턴스에 접속하지 않는다. 쿼리 실행/플랜/권한/버전별 동작은 **미검증**이다.
  * 따라서 "PG13/PG17 에서 이렇게 동작한다"가 아니라 "소스가 그 분기 가드를 갖고 있다"만 검증한다.
  * 소스를 수정하지 않는다(읽기 전용). 변형본은 메모리 문자열에만 적용한다.

실행: python3 scripts/tests/pg17_final_collection_test.py
종료코드 0 = 전체 통과.
"""
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
PG_STANDARD = os.path.join(ROOT, "custom-metrics", "postgresql", "standard.yaml")

TARGETS = [
    "pg_std_lock_counts",
    "pg_std_slot_retention_summary",
    "pg_std_recovery_prefetch",
    "pg_std_connection_security",
    "pg_std_maintenance_progress",
]

# 기존 metric 이름 고정(freeze). 순서까지 고정하지 않고 집합으로 비교하되, 개수는 함께 고정한다.
FROZEN = {
    "pg_std_lock_counts": [
        "lock_mode", "lock_type", "count", "granted_count", "waiting_count",
        "waitstart_supported", "waiting_age_unknown_count", "max_wait_seconds",
    ],
    "pg_std_slot_retention_summary": [
        "wal_status_supported", "invalidation_supported", "slot_count", "inactive_slots",
        "inactive_with_lag_slots", "at_risk_slots", "lost_slots", "invalidated_slots",
        "conflicting_slots", "safe_wal_known_slots", "safe_wal_bytes_min_known",
        "restart_lag_bytes_max", "xmin_age_max", "catalog_xmin_age_max", "inactive_seconds_max",
        "failover_columns_supported", "in_recovery", "failover_enabled_slots",
        "synced_standby_slots", "synced_standby_usable_slots",
    ],
    "pg_std_recovery_prefetch": [
        "view_supported", "in_recovery", "applicable", "prefetch_mode",
        "stats_reset_timestamp_seconds", "prefetch", "hit", "skip_init", "skip_new",
        "skip_fpw", "skip_rep", "wal_distance", "block_distance", "io_depth",
    ],
    "pg_std_connection_security": [
        "backend_type", "client_connections", "walsender_connections", "tls_connections",
        "non_tls_connections", "tls_visibility_unknown", "legacy_tls_connections",
        "gss_authenticated_connections", "gss_encrypted_connections",
    ],
    "pg_std_maintenance_progress": [
        "create_index_supported", "create_index_running", "create_index_max_progress_ratio",
        "analyze_progress_supported", "analyze_running", "analyze_max_progress_ratio",
        "cluster_supported", "cluster_running", "cluster_max_progress_ratio",
        "copy_supported", "copy_running", "copy_bytes_processed", "copy_unknown_total",
        "copy_max_progress_ratio", "basebackup_supported", "basebackup_running",
        "basebackup_bytes_streamed", "basebackup_unknown_total",
        "basebackup_max_progress_ratio", "copy_tuples_processed", "copy_callback_running",
        "basebackup_waiting_checkpoint", "basebackup_waiting_wal_archive",
    ],
}

# master / cache_seconds 기대값. None = 키가 없어야 한다(= standard 기본 주기를 따른다).
EXPECT_MASTER = {ns: True for ns in TARGETS}
EXPECT_CACHE = {
    "pg_std_lock_counts": None,
    "pg_std_slot_retention_summary": None,
    "pg_std_recovery_prefetch": 60,
    "pg_std_connection_security": 300,
    "pg_std_maintenance_progress": None,
}

ALLOWED_USAGE = {"LABEL", "GAUGE", "COUNTER"}
EXPECT_LABELS = {
    "pg_std_lock_counts": {"lock_mode", "lock_type"},
    "pg_std_slot_retention_summary": set(),
    "pg_std_recovery_prefetch": {"prefetch_mode"},
    "pg_std_connection_security": {"backend_type"},
    "pg_std_maintenance_progress": set(),
}


# ─────────────────────────────────────────────────────────────────────────────
# SQL 최상위 SELECT 출력 컬럼 추출
# ─────────────────────────────────────────────────────────────────────────────
def strip_comments_and_literals(sql):
    """'-- 주석'과 작은따옴표 문자열을 제거한다.

    주석 안에 작은따옴표가 들어 있고(한국어 주석), 문자열 안에 '' 이스케이프가
    들어 있으므로 한 번의 순차 스캔으로 둘을 함께 처리한다.
    query_to_xml 로 넘기는 내부 쿼리는 문자열 리터럴이므로 함께 제거되어
    최상위 SELECT 파싱을 오염시키지 않는다.
    """
    out = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if c == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append("''")
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _depth_zero_positions(sql, word):
    pos, depth = [], 0
    for m in re.finditer(r"\(|\)|\b%s\b" % word, sql, re.IGNORECASE):
        t = m.group(0)
        if t == "(":
            depth += 1
        elif t == ")":
            depth -= 1
        elif depth == 0:
            pos.append(m.start())
    return pos


def _split_depth_zero_commas(s):
    items, depth, cur = [], 0, []
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            items.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    if "".join(cur).strip():
        items.append("".join(cur))
    return items


def _alias_of(item):
    item = item.strip()
    depth, last_as = 0, None
    for m in re.finditer(r"\(|\)|\bAS\b", item, re.IGNORECASE):
        t = m.group(0)
        if t == "(":
            depth += 1
        elif t == ")":
            depth -= 1
        elif depth == 0:
            last_as = m.end()
    tail = item[last_as:] if last_as is not None else item
    m = re.search(r"([A-Za-z_][A-Za-z_0-9]*)\s*$", tail)
    if not m:
        return None
    return m.group(1)


def select_output_columns(sql):
    s = strip_comments_and_literals(sql)
    sel = _depth_zero_positions(s, "SELECT")
    if not sel:
        return []
    start = sel[-1]
    froms = [p for p in _depth_zero_positions(s, "FROM") if p > start]
    end = froms[0] if froms else len(s)
    body = s[start + len("SELECT"):end]
    cols = []
    for item in _split_depth_zero_commas(body):
        a = _alias_of(item)
        if a:
            cols.append(a)
    return cols


# ─────────────────────────────────────────────────────────────────────────────
# 네임스페이스 블록 텍스트 조작(뮤테이션용) — 파일은 수정하지 않는다
# ─────────────────────────────────────────────────────────────────────────────
def block_bounds(text, ns):
    lines = text.split("\n")
    starts = [(i, m.group(1)) for i, l in enumerate(lines) if (m := re.match(r"^([A-Za-z_][A-Za-z_0-9]*):", l))]
    for k, (i, name) in enumerate(starts):
        if name == ns:
            end = starts[k + 1][0] if k + 1 < len(starts) else len(lines)
            return i, end
    return None


def mutate_in_block(text, ns, old, new):
    """ns 블록 안에서만 치환한다. (치환 횟수, 새 텍스트) 반환."""
    b = block_bounds(text, ns)
    if b is None:
        return 0, text
    lines = text.split("\n")
    i, end = b
    seg = "\n".join(lines[i:end])
    cnt = seg.count(old)
    if cnt == 0:
        return 0, text
    seg = seg.replace(old, new)
    return cnt, "\n".join(lines[:i] + seg.split("\n") + lines[end:])


# ─────────────────────────────────────────────────────────────────────────────
# 공통 검사
# ─────────────────────────────────────────────────────────────────────────────
def metric_entries(block):
    out = []
    for m in block.get("metrics", []) or []:
        for k, v in m.items():
            out.append((k, v or {}))
    return out


def chk_structure(ns, block):
    f = []
    q = block.get("query")
    if not q:
        f.append(f"{ns}: query 없음")
        return f
    names = [k for k, _ in metric_entries(block)]
    if len(names) != len(set(names)):
        f.append(f"{ns}: metric 이름 중복")
    frozen = FROZEN[ns]
    if set(names) != set(frozen):
        miss = sorted(set(frozen) - set(names))
        extra = sorted(set(names) - set(frozen))
        f.append(f"{ns}: 고정 metric 이름 불일치 (누락 {miss} / 추가 {extra})")
    if len(names) != len(frozen):
        f.append(f"{ns}: metric 개수 {len(names)} != 고정 {len(frozen)}")
    cols = select_output_columns(q)
    if not cols:
        f.append(f"{ns}: 최상위 SELECT 출력 컬럼을 추출하지 못했다(파서 또는 쿼리 구조 변경)")
    else:
        if len(cols) != len(set(cols)):
            f.append(f"{ns}: SELECT 출력 컬럼 별칭 중복 {sorted({c for c in cols if cols.count(c) > 1})}")
        only_sql = sorted(set(cols) - set(names))
        only_metric = sorted(set(names) - set(cols))
        if only_sql:
            f.append(f"{ns}: 쿼리가 반환하지만 metrics 에 없는 컬럼 {only_sql}")
        if only_metric:
            f.append(f"{ns}: metrics 에 있으나 쿼리가 반환하지 않는 컬럼 {only_metric}")
    for k, v in metric_entries(block):
        u = v.get("usage")
        if u not in ALLOWED_USAGE:
            f.append(f"{ns}.{k}: usage 값 비정상 ({u!r})")
        if not str(v.get("description", "")).strip():
            f.append(f"{ns}.{k}: description 비어 있음")
    labels = {k for k, v in metric_entries(block) if v.get("usage") == "LABEL"}
    if labels != EXPECT_LABELS[ns]:
        f.append(f"{ns}: LABEL 집합 변경 {sorted(labels)} != {sorted(EXPECT_LABELS[ns])}")
    return f


def chk_master_cache(ns, block):
    f = []
    if block.get("master") is not EXPECT_MASTER[ns]:
        f.append(f"{ns}: master 기대 {EXPECT_MASTER[ns]!r} != 실제 {block.get('master')!r}")
    exp = EXPECT_CACHE[ns]
    if exp is None:
        if "cache_seconds" in block:
            f.append(f"{ns}: cache_seconds 가 없어야 하는데 {block['cache_seconds']!r} 선언됨")
    else:
        if block.get("cache_seconds") != exp:
            f.append(f"{ns}: cache_seconds 기대 {exp} != 실제 {block.get('cache_seconds')!r}")
    return f


def desc(block, name):
    for k, v in metric_entries(block):
        if k == name:
            return str(v.get("description", ""))
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# 네임스페이스별 가드 검사
# ─────────────────────────────────────────────────────────────────────────────
def chk_lock_counts(ns, block):
    f = []
    q = block["query"]
    if "to_jsonb(l)->>'waitstart'" not in q.replace(" ->> ", "->>"):
        f.append(f"{ns}: waitstart 를 to_jsonb 경유로 읽지 않는다(PG13 컬럼 부재 시 쿼리 실패 위험)")
    if re.search(r"\bl\.waitstart\b", q):
        f.append(f"{ns}: pg_locks.waitstart 직접 참조 — PG13 에서 전체 쿼리가 실패한다")
    if "server_version_num" not in q or "140000" not in q:
        f.append(f"{ns}: waitstart 지원 여부(>=140000) 판정이 없다")
    if not re.search(r"NOT granted AND \(to_jsonb\(l\)\s*->>\s*'waitstart'\) IS NULL", q):
        f.append(f"{ns}: waiting_age_unknown_count 의 'waitstart IS NULL' 필터가 없다")
    if not re.search(r"NOT granted AND \(to_jsonb\(l\)\s*->>\s*'waitstart'\) IS NOT NULL", q):
        f.append(f"{ns}: max_wait_seconds 의 'waitstart IS NOT NULL' 필터가 없다 — 미확인 대기를 0 으로 섞는다")
    if "GREATEST(" not in q:
        f.append(f"{ns}: 음수 대기시간 방지 GREATEST 가드가 없다")
    if "statement_timestamp()" not in q:
        f.append(f"{ns}: 대기시간 기준시각이 statement_timestamp() 가 아니다")
    if "pg_locks" not in q:
        f.append(f"{ns}: pg_locks 를 읽지 않는다")
    d = desc(block, "waiting_age_unknown_count")
    if "zero" not in d.lower():
        f.append(f"{ns}.waiting_age_unknown_count: '0초 대기가 아니다' 해석 주의 문구가 없다")
    d2 = desc(block, "max_wait_seconds")
    if "NaN" not in d2:
        f.append(f"{ns}.max_wait_seconds: 알려진 대기가 없을 때 NaN 임을 명시하지 않았다")
    return f


def chk_slot_retention(ns, block):
    f = []
    q = block["query"]
    nq = re.sub(r"\s+", " ", q)
    if "to_jsonb(r)" not in nq:
        f.append(f"{ns}: to_jsonb(r) 경유 컬럼 접근이 없다(구버전 컬럼 부재 시 실패 위험)")
    for col in ("failover", "synced", "invalidation_reason", "wal_status", "safe_wal_size"):
        if re.search(r"\br\.%s\b" % col, nq):
            f.append(f"{ns}: r.{col} 직접 참조 — 해당 컬럼이 없는 버전에서 쿼리 전체가 실패한다")
    if "failover_columns_supported" not in nq or "170000" not in nq:
        f.append(f"{ns}: failover/synced 컬럼 지원 여부(PG17+) 판정이 없다")
    m = re.search(r"CASE WHEN current_setting\('server_version_num'\)::int >= 170000\s*"
                  r"THEN COUNT\(\*\) FILTER \(WHERE slot_type='logical' AND \(j->>'failover'\)::boolean\) END "
                  r"AS failover_enabled_slots", nq)
    if not m:
        f.append(f"{ns}: failover_enabled_slots 가 PG17 가드 + logical 한정 형태가 아니다")
    for col in ("synced_standby_slots", "synced_standby_usable_slots"):
        m2 = re.search(r"CASE WHEN current_setting\('server_version_num'\)::int >= 170000 "
                       r"AND pg_is_in_recovery\(\)(.*?)AS %s" % col, nq)
        if not m2:
            f.append(f"{ns}.{col}: 'PG17+ AND pg_is_in_recovery()' standby 전용 가드가 없다"
                     f" — primary 에서 NULL(NaN) 이 되지 않는다")
    if not re.search(r"AND NOT temporary AND \(j->>'invalidation_reason'\) IS NULL\) END "
                     r"AS synced_standby_usable_slots", nq):
        f.append(f"{ns}.synced_standby_usable_slots: temporary 제외/무효화 제외 조건이 없다")
    if "pg_is_in_recovery()::int AS in_recovery" not in nq:
        f.append(f"{ns}: in_recovery 노출이 없다 — synced 계열 NULL 해석 근거가 사라진다")
    if "pg_last_wal_receive_lsn()" not in nq or "pg_current_wal_lsn()" not in nq:
        f.append(f"{ns}: standby/primary 현재 LSN 분기가 없다")
    for name, kw in (("synced_standby_slots", "NaN"), ("synced_standby_usable_slots", "NaN"),
                     ("failover_enabled_slots", "NaN")):
        if kw not in desc(block, name):
            f.append(f"{ns}.{name}: 미지원/primary 시 {kw} 라는 설명이 없다")
    if "readiness" not in desc(block, "failover_enabled_slots"):
        f.append(f"{ns}.failover_enabled_slots: standby 준비 완료의 증거가 아니라는 문구가 없다")
    return f


def chk_recovery_prefetch(ns, block):
    f = []
    q = block["query"]
    nq = re.sub(r"\s+", " ", q)
    if "to_regclass('pg_catalog.pg_stat_recovery_prefetch')" not in nq:
        f.append(f"{ns}: 뷰 존재 여부 to_regclass 가드가 없다(PG15 미만에서 실패)")
    if "current_setting('recovery_prefetch',true)" not in nq.replace(", true", ",true"):
        f.append(f"{ns}: current_setting 의 missing_ok=true 가 없다 — 파라미터 부재 시 실패한다")
    if re.search(r"current_setting\('recovery_prefetch'\)", nq):
        f.append(f"{ns}: current_setting('recovery_prefetch') 단일 인자 호출 — missing_ok 없음")
    if not re.search(r"d IS NOT NULL\s+AND pg_is_in_recovery\(\)", nq):
        f.append(f"{ns}.applicable: pg_is_in_recovery() 조건이 없다 — 승격 후에도 적용 가능으로 보고된다")
    if "<> 'off'" not in nq:
        f.append(f"{ns}.applicable: recovery_prefetch='off' 제외 조건이 없다")
    if "stats_reset" not in nq or "stats_reset_timestamp_seconds" not in nq:
        f.append(f"{ns}: 통계 리셋 시점(stats_reset) 노출이 없다 — 누적 카운터 기준점을 알 수 없다")
    d = desc(block, "applicable")
    low = d.lower()
    if "try" not in low or ("os" not in low and "no-op" not in low):
        f.append(f"{ns}.applicable: try/OS 레벨 no-op 주의 문구가 없다")
    if "aurora" not in low:
        f.append(f"{ns}.applicable: Aurora replay 의미 차이 주의 문구가 없다")
    if "not health" not in low and "health" not in low:
        f.append(f"{ns}.applicable: '건강 상태가 아니다(eligibility only)' 문구가 없다")
    if "promotion" not in desc(block, "stats_reset_timestamp_seconds").lower():
        f.append(f"{ns}.stats_reset_timestamp_seconds: 승격 후에도 보존된다는 설명이 없다")
    counters = {k for k, v in metric_entries(block) if v.get("usage") == "COUNTER"}
    expected_counters = {"prefetch", "hit", "skip_init", "skip_new", "skip_fpw", "skip_rep"}
    if counters != expected_counters:
        f.append(f"{ns}: COUNTER 집합 변경 {sorted(counters)} != {sorted(expected_counters)}")
    for c in sorted(expected_counters):
        if "promotion" not in desc(block, c).lower():
            f.append(f"{ns}.{c}: 승격/비활성 후 누적 이력이 남는다는 설명이 없다")
    if desc(block, "prefetch_mode") and "no setting is changed" not in desc(block, "prefetch_mode"):
        f.append(f"{ns}.prefetch_mode: 설정을 변경하지 않는다는 명시가 없다")
    return f


def chk_connection_security(ns, block):
    f = []
    q = block["query"]
    nq = re.sub(r"\s+", " ", q)
    if not re.search(r"VALUES \('client backend'::text\), \('walsender'::text\)", nq):
        f.append(f"{ns}: client backend/walsender 고정 2행 VALUES 가 없다 — 활동이 없으면 행이 사라진다")
    if nq.count("LEFT JOIN") < 3:
        f.append(f"{ns}: LEFT JOIN 3개(activity/ssl/gssapi)가 아니다 — 고정 2행이 보장되지 않는다")
    if re.search(r"(?<!LEFT )\bJOIN pg_stat_(activity|ssl|gssapi)\b", nq):
        f.append(f"{ns}: pg_stat_* 에 INNER JOIN 사용 — 고정 행이 사라진다")
    if not re.search(r"a\.pid\s*<>\s*pg_backend_pid\(\)", nq):
        f.append(f"{ns}: 모니터 자기 세션 제외(pg_backend_pid) 가 없다")
    if not re.search(r"a\.pid IS NOT NULL AND s\.ssl IS NULL", nq):
        f.append(f"{ns}.tls_visibility_unknown: 'a.pid IS NOT NULL' LEFT JOIN 가드가 없다"
                 f" — 세션 0 인 고정 행이 unknown 으로 집계된다")
    if "GROUP BY k.backend_type" not in nq:
        f.append(f"{ns}: GROUP BY k.backend_type 가 없다")
    if not re.search(r"a\.backend_type=k\.backend_type", nq):
        f.append(f"{ns}: activity 를 고정 종류(k.backend_type)로 결합하지 않는다")
    d = desc(block, "tls_visibility_unknown")
    if "plaintext" not in d.lower():
        f.append(f"{ns}.tls_visibility_unknown: '평문으로 간주하지 말 것' 문구가 없다")
    if "monitor" not in desc(block, "client_connections").lower():
        f.append(f"{ns}.client_connections: 모니터 자기 세션 제외 설명이 없다")
    if "not automatically insecure" not in desc(block, "non_tls_connections").lower():
        f.append(f"{ns}.non_tls_connections: 로컬소켓/GSS 가능성(자동으로 취약 아님) 설명이 없다")
    return f


def chk_maintenance_progress(ns, block):
    f = []
    q = block["query"]
    nq = re.sub(r"\s+", " ", q)
    for view in ("pg_stat_progress_copy", "pg_stat_progress_basebackup"):
        if "to_regclass('pg_catalog.%s')" % view not in nq:
            f.append(f"{ns}: {view} 의 to_regclass 존재 가드가 없다")
    if "SUM(tuples_processed)" not in nq or "xpath('/row/tuples/text()',cp)" not in nq.replace(" ", ""):
        f.append(f"{ns}: COPY tuples_processed 수집/추출이 없다")
    if "copy_tuples_processed" not in nq:
        f.append(f"{ns}: copy_tuples_processed 출력이 없다")
    if "FILTER (WHERE type = ''CALLBACK'')" not in nq:
        f.append(f"{ns}: COPY type=CALLBACK 필터가 없다 — 논리복제 tablesync 를 구분할 수 없다")
    if "copy_callback_running" not in nq:
        f.append(f"{ns}: copy_callback_running 출력이 없다")
    if "FILTER (WHERE phase = ''waiting for checkpoint to finish'')" not in nq:
        f.append(f"{ns}: basebackup checkpoint 대기 phase 정확 문자열 필터가 없다")
    if "FILTER (WHERE phase = ''waiting for wal archiving to finish'')" not in nq:
        f.append(f"{ns}: basebackup WAL archiving 대기 phase 정확 문자열 필터가 없다")
    for col in ("copy_unknown_total", "basebackup_unknown_total"):
        if col not in nq:
            f.append(f"{ns}: {col} (총량 미확인 집계) 가 없다")
    if nq.count("NULLIF(bytes_total,0)") < 1 or nq.count("NULLIF(backup_total,0)") < 1:
        f.append(f"{ns}: 비율 계산의 0 분모 NULLIF 가드가 없다")
    for col in ("copy_running", "copy_bytes_processed", "copy_tuples_processed",
                "copy_callback_running", "basebackup_running", "basebackup_waiting_checkpoint",
                "basebackup_waiting_wal_archive"):
        if not re.search(r"-1\) AS %s\b" % col, nq):
            f.append(f"{ns}.{col}: 미지원 시 -1 로 구분하는 COALESCE 가 없다")
    if "not cumulative" not in desc(block, "copy_tuples_processed").lower():
        f.append(f"{ns}.copy_tuples_processed: 스냅샷(누적 아님) 설명이 없다")
    if "subset" not in desc(block, "copy_callback_running").lower():
        f.append(f"{ns}.copy_callback_running: copy_running 의 부분집합이라는 설명이 없다")
    if "not completion" not in desc(block, "basebackup_waiting_wal_archive").lower():
        f.append(f"{ns}.basebackup_waiting_wal_archive: 'ratio 1 이 완료가 아니다' 설명이 없다")
    dbr = desc(block, "basebackup_max_progress_ratio").lower()
    if "does not mean complete" not in dbr or "estimate can grow" not in dbr:
        f.append(f"{ns}.basebackup_max_progress_ratio: 추정 총량 증가/완료 아님 설명이 없다")
    return f


GUARD_CHECKS = {
    "pg_std_lock_counts": chk_lock_counts,
    "pg_std_slot_retention_summary": chk_slot_retention,
    "pg_std_recovery_prefetch": chk_recovery_prefetch,
    "pg_std_connection_security": chk_connection_security,
    "pg_std_maintenance_progress": chk_maintenance_progress,
}


def run_all_checks(doc, ns):
    block = doc.get(ns)
    if not isinstance(block, dict):
        return [f"{ns}: 네임스페이스가 없다"]
    out = []
    out += chk_structure(ns, block)
    out += chk_master_cache(ns, block)
    out += GUARD_CHECKS[ns](ns, block)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 뮤테이션 — 가드를 제거하면 검사가 실제로 실패하는지 확인
# ─────────────────────────────────────────────────────────────────────────────
MUTATIONS = [
    ("lock: waitstart 직접 참조", "pg_std_lock_counts",
     "(to_jsonb(l)->>'waitstart')", "(l.waitstart)"),
    ("lock: 미확인 대기 분리 제거", "pg_std_lock_counts",
     "NOT granted AND (to_jsonb(l)->>'waitstart') IS NULL", "NOT granted"),
    ("lock: 미확인 대기를 0 으로 섞음", "pg_std_lock_counts",
     "FILTER (WHERE NOT granted AND (to_jsonb(l)->>'waitstart') IS NOT NULL)", ""),
    ("lock: metric 이름 변경", "pg_std_lock_counts",
     "  - waitstart_supported:", "  - waitstart_ok:"),
    ("slot: synced 의 standby 전용 가드 제거", "pg_std_slot_retention_summary",
     ">= 170000 AND pg_is_in_recovery()", ">= 170000"),
    ("slot: usable 의 temporary/무효화 제외 제거", "pg_std_slot_retention_summary",
     " AND NOT temporary AND (j->>'invalidation_reason') IS NULL", ""),
    ("slot: failover 직접 컬럼 참조", "pg_std_slot_retention_summary",
     "(j->>'failover')::boolean", "r.failover"),
    ("prefetch: off 제외 조건 제거", "pg_std_recovery_prefetch",
     " AND COALESCE(current_setting('recovery_prefetch',true),'off') <> 'off'", ""),
    ("prefetch: in_recovery 조건 제거", "pg_std_recovery_prefetch",
     "d IS NOT NULL AND pg_is_in_recovery()", "d IS NOT NULL"),
    ("prefetch: missing_ok 제거", "pg_std_recovery_prefetch",
     "current_setting('recovery_prefetch',true)", "current_setting('recovery_prefetch')"),
    ("prefetch: stats_reset 제거", "pg_std_recovery_prefetch",
     "stats_reset", "stats_resetX"),
    ("prefetch: cache_seconds 변경", "pg_std_recovery_prefetch",
     "cache_seconds: 60", "cache_seconds: 5"),
    ("conn: LEFT JOIN 을 INNER JOIN 으로", "pg_std_connection_security",
     "LEFT JOIN pg_stat_ssl", "JOIN pg_stat_ssl"),
    ("conn: 자기 세션 제외 제거", "pg_std_connection_security",
     " AND a.pid<>pg_backend_pid()", ""),
    ("conn: unknown 의 LEFT JOIN 가드 제거", "pg_std_connection_security",
     "a.pid IS NOT NULL AND s.ssl IS NULL", "s.ssl IS NULL"),
    ("conn: 고정 2행 VALUES 제거", "pg_std_connection_security",
     "WITH kinds(backend_type) AS (VALUES ('client backend'::text), ('walsender'::text))",
     "WITH kinds(backend_type) AS (SELECT DISTINCT backend_type FROM pg_stat_activity)"),
    ("conn: master 제거", "pg_std_connection_security",
     "  master: true\n", ""),
    ("maint: CALLBACK 필터 제거", "pg_std_maintenance_progress",
     "COUNT(*) FILTER (WHERE type = ''CALLBACK'') AS callback_jobs,", "0 AS callback_jobs,"),
    ("maint: checkpoint phase 문자열 변경", "pg_std_maintenance_progress",
     "''waiting for checkpoint to finish''", "''waiting for checkpoint''"),
    ("maint: WAL archive phase 문자열 변경", "pg_std_maintenance_progress",
     "''waiting for wal archiving to finish''", "''waiting for archiving''"),
    ("maint: tuples 수집 제거", "pg_std_maintenance_progress",
     "COALESCE(SUM(tuples_processed),0) AS tuples,", ""),
    ("maint: to_regclass 가드 제거", "pg_std_maintenance_progress",
     "to_regclass('pg_catalog.pg_stat_progress_basebackup') IS NOT NULL", "true"),
]

fails = []
notes = []


def main():
    print(f"ROOT = {ROOT}")
    print(f"대상 = {os.path.relpath(PG_STANDARD, ROOT)}")
    if not os.path.exists(PG_STANDARD):
        print(f"FAIL: 파일 없음 {PG_STANDARD}")
        return 1
    raw = open(PG_STANDARD, encoding="utf-8").read()
    doc = yaml.safe_load(raw)

    print("\n[1] 구조/양방향/freeze/master/cache + 가드 검사")
    for ns in TARGETS:
        errs = run_all_checks(doc, ns)
        block = doc.get(ns) or {}
        ncols = len(select_output_columns(block.get("query", "")))
        nmet = len(metric_entries(block))
        print(f"  {'OK  ' if not errs else 'FAIL'} {ns}: SELECT 컬럼 {ncols} / metrics {nmet}")
        fails.extend(errs)

    print("\n[2] 뮤테이션 검출 (가드 제거본이 실제로 FAIL 하는지)")
    for label, ns, old, new in MUTATIONS:
        cnt, mutated = mutate_in_block(raw, ns, old, new)
        if cnt == 0:
            fails.append(f"뮤테이션 '{label}': 대상 문자열을 찾지 못했다 — 소스가 변경되어 이 검사가 공허하다")
            print(f"  FAIL {label}: 대상 미발견")
            continue
        try:
            mdoc = yaml.safe_load(mutated)
        except Exception as e:  # 변형본이 YAML 로 깨지는 것도 '검출'로 본다
            print(f"  OK   {label}: 변형본 YAML 파싱 실패로 검출 ({type(e).__name__})")
            continue
        errs = run_all_checks(mdoc, ns)
        if errs:
            print(f"  OK   {label}: {len(errs)}건 검출 (예: {errs[0][:90]})")
        else:
            fails.append(f"뮤테이션 '{label}'(치환 {cnt}건)을 어떤 검사도 잡지 못했다 — 가드 검증이 공허하다")
            print(f"  FAIL {label}: 미검출")

    print("\n[3] 한계 고지")
    for n in [
        "실제 PostgreSQL 인스턴스 미접속 — 쿼리 실행/권한/버전별 동작은 미검증(정적 검사만).",
        "PG13/PG17 분기는 '가드 존재'만 확인했고 해당 버전에서의 실행 결과는 확인하지 않았다.",
        "Aurora/RDS 에서의 뷰 가시성·파라미터 가용성은 확인하지 않았다.",
        "소스는 읽기만 했다 — 뮤테이션은 메모리 문자열에만 적용되며 파일을 수정하지 않는다.",
    ]:
        print("  * " + n)
        notes.append(n)

    if fails:
        print(f"\nFAIL: {len(fails)}건")
        for x in fails:
            print("  -", x)
        return 1
    total_met = sum(len(metric_entries(doc[ns])) for ns in TARGETS)
    print(f"\nPASS: 보완 {len(TARGETS)} 네임스페이스 / metrics {total_met}개 양방향 일치, "
          f"뮤테이션 {len(MUTATIONS)}건 전부 검출 (DB 미접속 정적 검증)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
