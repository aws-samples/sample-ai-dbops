"""
MySQL 수집 공백 보완 (읽기 전용, 순수 함수 — DB 연결·AWS 호출 없음)

이 모듈은 기본/확장 exporter 와 CloudWatch(Database Insights) 가 제공하지 않는
"판정에 필요한 값"만 조회·정규화한다. 각 함수는 어떤 인벤토리 항목의 공백을
메우는지 docstring 에 명시한다.

- MY-011: 쿼리 응답시간 분포(p50/p95/p99/p99.9). 기존 수집은 digest 평균/합계만
  제공해 꼬리 지연을 판정할 수 없다.
- MY-041: 파티션별 크기(불균형·특정 파티션 비대 판정).
- MY-043: AUTO_INCREMENT 소진 임박(쓰기 전면 실패 전 유일한 선행 지표).
- MY-044/047/048: 복제 적용 지연·워커별 상태·GTID 간극.
- MY-066: 테이블 관계(FK·인덱스) — 조치 영향 범위 판정.

근거(MySQL 8.4 Reference Manual)
--------------------------------
- 29.12.20.3 events_statements_histogram_global / _by_digest:
  BUCKET_QUANTILE 은 "해당 버킷 상한 이하의 비율"이다. 따라서 분위수는
  버킷 상한(BUCKET_TIMER_HIGH)으로만 보고해야 하며 정확한 값이 아니라 상한이다.
- 29.12.11.x replication_applier_status / _by_worker / replication_connection_status.
  ORIGINAL_COMMIT_TIMESTAMP 는 소스 서버 시계 기준이다 — 시계 오차가 지연에
  섞이므로 음수/과대 값이 나올 수 있다.
- 26.3.26 information_schema.PARTITIONS, 26.3.14 KEY_COLUMN_USAGE,
  26.3.33 REFERENTIAL_CONSTRAINTS, 26.3.34 STATISTICS, 26.3.4 COLUMNS.
- 13.1.2/11.1.2 정수 타입 상한(AUTO_INCREMENT 소진 판정 기준).

한계
----
- Aurora MySQL 의 복제 지연은 CloudWatch AuroraReplicaLag 가 1차 소스다. 이
  모듈의 적용 지연은 binlog 복제(외부 소스/Aurora→RDS 등) 판정용이며 Aurora
  스토리지 복제에는 해당하지 않는다.
- information_schema.TABLES / PARTITIONS 의 행 수·길이는 추정값이다(InnoDB).
- 히스토그램은 서버 기동 이후 누적이다. 구간 비교에는 두 번 샘플이 필요하다.
"""

import datetime as dt
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:  # 런타임: ai-agent 가 sys.path 루트
    from tools.mysql_purge_session_evidence import (
        STATUS_ERROR,
        STATUS_NOT_OBSERVED,
        STATUS_NOT_SUPPORTED,
        STATUS_OK,
    )
except ImportError:  # 오프라인 테스트: tools/ 가 직접 sys.path 에 있음
    from mysql_purge_session_evidence import (  # type: ignore[no-redef]
        STATUS_ERROR,
        STATUS_NOT_OBSERVED,
        STATUS_NOT_SUPPORTED,
        STATUS_OK,
    )

STATEMENT_TIMEOUT_MS = 2000
SETUP_ACTORS_ROW_LIMIT = 200  # [lead-counterexample 긴급수정 20261025] 무상한 쿼리 금지
UNINSTRUMENTED_THREAD_ROW_LIMIT = 500  # 상동
# [cycle3 20261025] 상한을 '보고 상한' 으로 쓰고 쿼리는 +1 행을 가져와 **절단 여부를
# 관측**한다. LIMIT 만 걸고 절단 사실을 모르면, 더 구체적인 setup_actors 규칙이
# 잘린 상태에서 계산한 probable_rule 이 틀렸는데도 맞는 것처럼 보고된다
# (기존 파일의 PARTITION/AUTOINC/RELATION 상한과 동일한 fetch=report+1 방식).
SETUP_ACTORS_FETCH_LIMIT = SETUP_ACTORS_ROW_LIMIT + 1
UNINSTRUMENTED_THREAD_FETCH_LIMIT = UNINSTRUMENTED_THREAD_ROW_LIMIT + 1
# 구간(window) 비교 정책 상한. 버킷은 서버 고정 450개까지 나올 수 있어 소비자
# 페이로드를 무상한으로 키우지 않는다. 절단 시 명시 플래그를 함께 반환한다.
WINDOW_BUCKET_REPORT_LIMIT = 64
RELATION_TIMEOUT_MS = 5000
PARTITION_REPORT_LIMIT = 50
PARTITION_FETCH_LIMIT = PARTITION_REPORT_LIMIT + 1
AUTOINC_REPORT_LIMIT = 30
AUTOINC_FETCH_LIMIT = AUTOINC_REPORT_LIMIT + 1
RELATION_REPORT_LIMIT = 100
RELATION_FETCH_LIMIT = RELATION_REPORT_LIMIT + 1

DEFAULT_QUANTILES: Tuple[float, ...] = (0.5, 0.95, 0.99, 0.999)

# 정수 타입 상한. signed AUTO_INCREMENT 도 유효하므로 부호를 구분한다.
_INT_MAX: Dict[str, Dict[str, int]] = {
    "tinyint": {"signed": 127, "unsigned": 255},
    "smallint": {"signed": 32767, "unsigned": 65535},
    "mediumint": {"signed": 8388607, "unsigned": 16777215},
    "int": {"signed": 2147483647, "unsigned": 4294967295},
    "integer": {"signed": 2147483647, "unsigned": 4294967295},
    "bigint": {"signed": 9223372036854775807, "unsigned": 18446744073709551615},
}

# 부분 수집 상태. 공유 상태 집합(mysql_purge_session_evidence)에는 없는 값이라
# 이 모듈에서 정의한다: "조회는 성공했으나 결과의 일부가 해석 불가/불완전" 을
# OK 와 ERROR 중 어느 쪽으로도 접지 않기 위한 코드다.
STATUS_PARTIAL = "PARTIAL"

_PICOSECONDS_PER_SECOND = 1_000_000_000_000


def _render_sql(template: str, **fragments: Any) -> str:
    """고정 SQL 템플릿의 {name} 자리를 모듈 내부 조각으로 채운다.

    채울 수 있는 것은 바인딩(%s)이 불가능한 자리뿐이다: 옵티마이저 힌트
    MAX_EXECUTION_TIME(N)·LIMIT 의 모듈 상수 int, 그리고 _quoted_in_list /
    _account_write_quoted_events 처럼 형식을 검증한 상수 목록·고정 SQL 식(str).
    호출자 입력 값은 여기로 넣지 않고 드라이버 파라미터로 바인딩한다.
    """
    for name, value in fragments.items():
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError("SQL fragment %r must be an int or a validated constant str" % name)
    return template.format(**fragments)
_IDENT_RE = re.compile(r"^[A-Za-z0-9_$]{1,64}$")

# 정수 변환 상한. 드라이버/입력이 보낸 비정상적으로 큰 값이 그대로 int 로 들어와
# 하류 연산(나눗셈/곱셈)에서 OverflowError 를 터뜨리는 것을 막는다. 64bit unsigned
# 상한의 2배를 넘는 값은 '측정값' 이 아니라 손상된 입력으로 본다.
_INT_SANE_ABS_MAX = 2 * 18446744073709551615


def _as_int(value: Any) -> Optional[int]:
    """정수 변환. 손상된 입력을 숫자로 받아들이지 않는다(fail-closed → None).

    거부 대상:
      - bool: True/False 가 1/0 측정값으로 섞이는 것을 막는다.
      - NaN / ±Inf: int(float('nan')) 은 ValueError, int(float('inf')) 은
        OverflowError 를 던진다. 둘 다 None 으로 돌린다(예외 전파 금지).
      - 비정상적으로 큰 값(_INT_SANE_ABS_MAX 초과): 하류 연산 OverflowError 방지.
    """
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return None
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if abs(result) > _INT_SANE_ABS_MAX:
        return None
    return result


def _as_float(value: Any) -> Optional[float]:
    """실수 변환. NaN/±Inf 와 bool 을 거부한다.

    NaN 은 어떤 비교와도 False 가 되어 조용히 '해당 없음' 으로 흐르고, Inf 는
    분위수/비율 계산에서 잘못된 포화(saturation)를 만든다. 측정값으로 취급하지 않는다.
    """
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _picoseconds_to_ms(value: Any) -> Optional[float]:
    raw = _as_int(value)
    if raw is None or raw < 0:
        return None
    return round(raw / _PICOSECONDS_PER_SECOND * 1000.0, 3)


# ─────────────────────────────────────────────────────────────────────────────
# MY-011 응답시간 분포
# ─────────────────────────────────────────────────────────────────────────────

def build_statement_latency_histogram_query() -> str:
    """인스턴스 전체 문장 지연 히스토그램 조회 SQL (파라미터 없음).

    버킷 수는 performance_schema_error_size 가 아니라 서버가 고정한 버킷 수
    (기본 450)로 제한된다. 전량 조회하되 COUNT_BUCKET=0 버킷은 제외해 행 수를 줄인다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    BUCKET_NUMBER AS bucket_number,\n"
        "    BUCKET_TIMER_LOW AS bucket_timer_low_ps,\n"
        "    BUCKET_TIMER_HIGH AS bucket_timer_high_ps,\n"
        "    COUNT_BUCKET AS count_bucket,\n"
        "    COUNT_BUCKET_AND_LOWER AS count_bucket_and_lower,\n"
        "    BUCKET_QUANTILE AS bucket_quantile\n"
        "FROM performance_schema.events_statements_histogram_global\n"
        "WHERE COUNT_BUCKET > 0\n"
        "ORDER BY BUCKET_NUMBER",
        timeout=STATEMENT_TIMEOUT_MS)


def build_digest_latency_histogram_query() -> str:
    """특정 digest 의 지연 히스토그램 조회 SQL.

    파라미터 순서: (schema_name:str, digest:str)
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    BUCKET_NUMBER AS bucket_number,\n"
        "    BUCKET_TIMER_LOW AS bucket_timer_low_ps,\n"
        "    BUCKET_TIMER_HIGH AS bucket_timer_high_ps,\n"
        "    COUNT_BUCKET AS count_bucket,\n"
        "    COUNT_BUCKET_AND_LOWER AS count_bucket_and_lower,\n"
        "    BUCKET_QUANTILE AS bucket_quantile\n"
        "FROM performance_schema.events_statements_histogram_by_digest\n"
        "WHERE SCHEMA_NAME = %s AND DIGEST = %s AND COUNT_BUCKET > 0\n"
        "ORDER BY BUCKET_NUMBER",
        timeout=STATEMENT_TIMEOUT_MS)


def derive_latency_percentiles(
    rows: Optional[Iterable[Dict[str, Any]]],
    quantiles: Iterable[float] = DEFAULT_QUANTILES,
    include_raw_buckets: bool = False,
) -> Dict[str, Any]:
    """히스토그램 행에서 분위수를 유도한다.

    BUCKET_QUANTILE >= q 를 처음 만족하는 버킷의 상한을 보고한다. 결과는
    "이 값 이하"라는 상한이며 정확한 분위수가 아니다(버킷 해상도 한계).
    총 샘플이 0 이면 NOT_OBSERVED 로 반환하고 0ms 로 보고하지 않는다.
    """
    if rows is None:
        return {
            "status": STATUS_ERROR,
            "percentiles": {},
            "total_samples": None,
            "note": "히스토그램 조회 결과 없음(None) — 지연 분포 판정 불가",
        }

    buckets = []
    skipped_rows = 0
    skipped_reasons: Dict[str, int] = {}
    for row in rows:
        number = _as_int(row.get("bucket_number"))
        quantile = _as_float(row.get("bucket_quantile"))
        high = _as_int(row.get("bucket_timer_high_ps"))
        # 손상된 행(NaN/Inf/비정수/음수)은 버리되 **몇 건 버렸는지 노출한다**.
        # 조용히 continue 하면 불완전한 히스토그램이 완전한 것처럼 보고된다.
        reason = None
        if number is None:
            reason = "bucket_number"
        elif quantile is None or not (0.0 <= quantile <= 1.0):
            reason = "bucket_quantile"
        elif high is None or high < 0:
            reason = "bucket_timer_high_ps"
        if reason:
            skipped_rows += 1
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
            continue
        count_bucket = _as_int(row.get("count_bucket"))
        count_and_lower = _as_int(row.get("count_bucket_and_lower"))
        buckets.append(
            {
                "bucket_number": number,
                "quantile": quantile,
                "high_ps": high,
                # 결측 카운트를 0 으로 바꾸지 않는다 — 누락 여부를 따로 들고 간다.
                "count_bucket": count_bucket,
                "count_and_lower": count_and_lower,
                "count_missing": count_bucket is None or count_and_lower is None,
            }
        )
    buckets.sort(key=lambda b: b["bucket_number"])

    counted = [b["count_and_lower"] for b in buckets if b["count_and_lower"] is not None]
    total = max(counted, default=0)
    missing_counts = sum(1 for b in buckets if b["count_missing"])
    if not buckets or total <= 0:
        return {
            "status": STATUS_ERROR if skipped_rows and not buckets else STATUS_NOT_OBSERVED,
            "percentiles": {},
            "total_samples": None if (skipped_rows and not buckets) else total,
            "skipped_rows": skipped_rows,
            "skipped_reasons": skipped_reasons or None,
            "histogram_complete": False,
            "partial": True,
            "note": (
                "히스토그램 행이 전부 손상/해석 불가 — 샘플 0 과 구분해야 한다"
                if (skipped_rows and not buckets)
                else "히스토그램 샘플 0 — '지연 0' 이 아니라 미관측/미계측이다"
            ),
        }

    # 히스토그램이 완전한가: 마지막 버킷의 누적 분위가 1.0 에 도달해야 분포 전체를 덮는다.
    # 도달하지 못했다면(서버 버킷 범위 초과, 행 손상, 조회 절단) 마지막 버킷 상한은
    # 실제 분위수보다 **낮을 수 있다** → 어떤 상한도 주장할 수 없다.
    last = buckets[-1]
    histogram_complete = (skipped_rows == 0 and missing_counts == 0
                          and last["quantile"] >= 1.0)

    percentiles: Dict[str, Any] = {}
    invalid_quantiles: List[Any] = []
    for q in quantiles:
        qf = _as_float(q)
        if qf is None or not (0 < qf < 1):
            invalid_quantiles.append(q)
            continue
        label = "p" + ("{:g}".format(qf * 100)).replace(".", "_")
        hit = next((b for b in buckets if b["quantile"] >= qf), None)
        if hit is None:
            # 어떤 버킷도 q 에 도달하지 못했다. 마지막 버킷 상한은 분위수의 상한이
            # **아니다**(그 아래일 수 있다). 상한을 주장하지 않고 open-ended 로 알린다.
            percentiles[label] = {
                "upper_bound_ms": None,
                "is_upper_bound": False,
                "quantile_determination": "UNKNOWN_OPEN_ENDED",
                "last_bucket_number": last["bucket_number"],
                "last_bucket_quantile": round(last["quantile"], 6),
                "last_bucket_high_ms": _picoseconds_to_ms(last["high_ps"]),
                "saturated_last_bucket": True,
                "note": (
                    "어떤 버킷의 누적 분위도 q 에 도달하지 못했다. 마지막 버킷 상한은 "
                    "참 분위수보다 낮을 수 있으므로 상한으로 보고하지 않는다."
                ),
            }
            continue
        percentiles[label] = {
            "upper_bound_ms": _picoseconds_to_ms(hit["high_ps"]),
            "bucket_number": hit["bucket_number"],
            "bucket_quantile": round(hit["quantile"], 6),
            "is_upper_bound": True,
            "quantile_determination": "BUCKET_UPPER_BOUND",
            "saturated_last_bucket": False,
        }

    unknown = [k for k, v in percentiles.items()
               if v.get("quantile_determination") == "UNKNOWN_OPEN_ENDED"]
    partial = bool(skipped_rows or missing_counts or unknown or not histogram_complete)

    return {
        "status": STATUS_PARTIAL if partial else STATUS_OK,
        "percentiles": percentiles,
        "total_samples": total,
        "skipped_rows": skipped_rows,
        "skipped_reasons": skipped_reasons or None,
        "buckets_missing_counts": missing_counts,
        "histogram_complete": histogram_complete,
        "open_ended_quantiles": unknown,
        "invalid_quantiles_ignored": invalid_quantiles or None,
        "partial": partial,
        "note": (
            "값은 버킷 상한이다(정확한 분위수 아님). 서버 기동 이후 누적이므로 "
            "특정 구간의 악화를 보려면 두 시점 샘플을 비교해야 한다. "
            "histogram_complete=False 이면 분포 전체를 덮지 못한 상태이므로 "
            "open_ended_quantiles 항목은 상한조차 주장하지 않는다."
        ),
            # [overhaul-20261025] opt-in raw bucket passthrough. 이미 조회/파싱된
        # buckets 를 그대로 노출한다(추가 SQL 없음). 구간(두 시점 사이) p99 는
        # 이 percentiles 값을 빼서 만들면 안 된다(서로 다른 분포가 같은 percentiles
        # 를 낼 수 있음, non-injective) — compare_histogram_window() 로 raw bucket
        # 자체를 차분해야 한다.
        "raw_buckets": ([
            {
                "bucket_number": b["bucket_number"],
                "count_bucket": b["count_bucket"],
                "count_and_lower": b["count_and_lower"],
                "high_ps": b["high_ps"],
            } for b in buckets
        ] if include_raw_buckets else None),
    }


# ─────────────────────────────────────────────────────────────────────────────
# [overhaul-20261025] histogram 안전한 bounded-window 비교
#   percentiles 는 서로 다른 raw 분포에서 동일하게 나올 수 있어(non-injective)
#   누적 percentile 두 시점을 빼서 구간(window) percentile 을 만들 수 없다.
#   raw bucket count 자체는 선형이므로(COUNT_BUCKET 은 누적이 아니라 해당 버킷의
#   누적 COUNT_BUCKET_AND_LOWER 증가분) 두 스냅샷의 **버킷별 COUNT_BUCKET_AND_LOWER
#   차분**은 안전하다 — 단, identity(같은 버킷 경계)와 reset(서버 재시작/통계
#   리셋으로 카운터가 줄어듦) 여부를 먼저 확인해야 한다.
# ─────────────────────────────────────────────────────────────────────────────

def build_server_identity_query() -> str:
    """두 히스토그램 스냅샷이 동일 서버·동일 생애(boot) 구간인지 확인하기 위한 조회.

    [lead-counterexample 긴급수정 20261025] Uptime 단독 비교는 불충분하다:
      - Uptime 이 증가했다고 '재시작 없음'이 증명되지 않는다 — 재시작 후에도
        관측 간격이 길면 새 Uptime 이 이전 값을 넘어설 수 있다(놓치는 반례).
      - 다른 서버 인스턴스(다른 endpoint/인스턴스로 라우팅된 경우)도 Uptime
        값만으로는 구분되지 않는다.
    따라서 @@server_uuid(서버 고유 식별자)를 함께 반환해 호출자가
    (a) server_uuid 동일 여부, (b) boot_epoch = observed_epoch - uptime_seconds
    앵커 동일 여부를 모두 확인하게 한다. boot_epoch 는 재시작 시각의 근사치이며
    두 스냅샷에서 같아야 '그 사이 재시작이 없었다'는 뜻이다(Uptime 증가만으로는
    증명되지 않는 사실).
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ "
        "(SELECT VARIABLE_VALUE FROM performance_schema.global_status "
        "WHERE VARIABLE_NAME = 'Uptime') AS uptime_seconds, "
        "@@server_uuid AS server_uuid",
        timeout=STATEMENT_TIMEOUT_MS)


def compare_histogram_window(
    prev_snapshot: Optional[Dict[str, Any]],
    curr_snapshot: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """두 히스토그램 스냅샷 사이 구간(window) 분포를 raw bucket 차분으로 산출한다.

    [lead-counterexample 긴급수정 20261025] 아래 모두를 통과해야만 "안전한 window"로
    인정한다 — 하나라도 실패하면 명시적 reason 과 함께 status=ERROR 로 **fail-closed**
    한다(침묵 스킵/디폴트 금지):
      1) SCOPE_UNKNOWN / SCOPE_MISMATCH   — digest(및 schema_name) 가 두 스냅샷에서
         동일해야 한다. digest 없으면 범위를 알 수 없다.
      2) IDENTITY_UNKNOWN / DIFFERENT_SERVER — server_uuid 가 양쪽에 있어야 하고
         동일해야 한다. Uptime 만으로는 동일 서버를 증명하지 못한다.
      3) MISSING_TIME / TIME_REVERSED     — observed_epoch 가 양쪽에 있어야 하고
         curr > prev 여야 한다(시간이 거꾸로 가면 비교 불가).
      4) RESET_DETECTED (uptime 역전)      — curr_uptime < prev_uptime.
      5) RESET_DETECTED (boot anchor 불일치) — boot_epoch = observed_epoch - uptime 가
         두 스냅샷에서 달라지면(허용오차 밖) 그 사이 재시작이 있었다는 뜻이다 — curr
         uptime 이 prev 보다 커도 이 재시작을 놓칠 수 있으므로 Uptime 단독 비교로는
         이 반례를 못 잡는다(바로 이 점이 이번 수정의 핵심).
      6) MISSING_BUCKETS                   — 버킷 번호 집합이 비어있거나 두 스냅샷에서
         다르면(완전한 동일 버킷 셋이 아니면) 비교를 거부한다.
      7) IDENTITY_MISMATCH                 — 공통 버킷 번호의 상한(high_ps)이 다르면
         버킷 경계가 바뀐 것이다.
      8) MISSING_TOTAL                      — total_samples 가 없으면 0으로 간주하지
         않고 명시적으로 거부한다(이전 버그: `_as_int(None) or 0` 으로 조용히 0 처리됨).
      9) COUNTER_RESET_DETECTED             — curr_total < prev_total.
      10) PARTIAL_BUCKET_RESET              — 개별 버킷의 count_and_lower 가 역전되면
         (전체 total 은 리셋처럼 보이지 않아도) selective TRUNCATE/부분 리셋 가능성을
         배제할 수 없다 — 이전 버그: 해당 버킷만 조용히 건너뛰어 나머지는 '안전한
         window'로 보고했다. 지금은 **하나라도 역전되면 전체를 거부**한다(어느 버킷이
         왜 역전됐는지 카운터만으로는 구분 불가 — 조건부 가정을 명시하지 않고는 안전
         판정을 내릴 수 없다).
      11) TOTAL_BUCKET_INCONSISTENT          — count_and_lower 는 버킷별 독립 개수가
         아니라 "그 버킷 이하 전체의 누적" 이다 — 따라서 total_samples 델타는 버킷
         델타의 합이 아니라 **최상위(가장 큰 bucket_number) 버킷의 count_and_lower
         델타와 같아야 한다**. 다르면 데이터 자체가 신뢰할 수 없다.

    각 snapshot 은 다음을 담고 있어야 한다:
        {"raw_buckets": [...], "total_samples": int, "uptime_seconds": float,
         "observed_epoch": float, "server_uuid": str,
         "schema_name": Optional[str], "digest": Optional[str]}
    """
    if not prev_snapshot or not curr_snapshot:
        return {"status": STATUS_ERROR, "reason": "MISSING_SNAPSHOT",
                "note": "두 스냅샷 중 하나가 없다 — 구간 비교 불가"}

    # 0) shape guard — 아래 검사들이 키 존재를 가정하기 전에 형태를 먼저 거부한다.
    # [cycle3 20261025] 스냅샷은 호출자 보유값(서명된 기원 증명 아님)이므로
    # 형태가 어긋난 입력에서 예외로 터지지 않고 명시 사유로 차단해야 한다.
    for _label, _snap in (("prev", prev_snapshot), ("curr", curr_snapshot)):
        _reason = validate_snapshot_shape(_snap, _label)
        if _reason:
            return {"status": STATUS_ERROR, "reason": "INVALID_SNAPSHOT_SHAPE",
                    "note": "스냅샷 형태 거부 — %s" % _reason}

    # 1) scope identity — digest 없으면 범위를 알 수 없고, 다르면 다른 쿼리를 비교하는 것이다.
    prev_digest = prev_snapshot.get("digest")
    curr_digest = curr_snapshot.get("digest")
    # [cycle3 20261025] 인스턴스 전역(GLOBAL) 히스토그램은 digest 가 **원래 없다**.
    # 그래서 기존 구현으로는 전역 꼬리지연 구간비교가 영구히 SCOPE_UNKNOWN 으로
    # 막혀 있었다. 범위를 명시한 scope 키가 양쪽에 있고 둘 다 'GLOBAL' 일 때만
    # digest 없이 통과시키고(그 외는 종전처럼 fail-closed), scope 가 서로 다르면
    # (GLOBAL vs DIGEST) 거부한다. scope 키가 없는 기존 호출자의 동작은 불변이다.
    prev_scope = prev_snapshot.get("scope")
    curr_scope = curr_snapshot.get("scope")
    if prev_scope != curr_scope:
        return {"status": STATUS_ERROR, "reason": "SCOPE_MISMATCH",
                "note": "scope(%r vs %r)가 서로 다르다 — 전역과 digest 범위를 섞어 "
                        "비교하려 했다" % (prev_scope, curr_scope)}
    global_scope = prev_scope == "GLOBAL" and curr_scope == "GLOBAL"
    if global_scope:
        if prev_digest is not None or curr_digest is not None:
            return {"status": STATUS_ERROR, "reason": "SCOPE_MISMATCH",
                    "note": "scope=GLOBAL 인데 digest 가 채워져 있다 — 범위 표기가 "
                            "모순이어서 거부한다"}
    elif prev_digest is None or curr_digest is None:
        return {"status": STATUS_ERROR, "reason": "SCOPE_UNKNOWN",
                "note": "digest 미확보 — 두 스냅샷이 같은 쿼리/범위인지 알 수 없어 거부한다"}
    if (not global_scope) and (prev_digest != curr_digest
            or prev_snapshot.get("schema_name") != curr_snapshot.get("schema_name")):
        return {"status": STATUS_ERROR, "reason": "SCOPE_MISMATCH",
                "note": "digest 또는 schema_name 이 서로 다르다 — 다른 대상을 비교하려 했다"}

    # 2) server identity — Uptime 만으로는 동일 서버를 증명 못한다. server_uuid 필수.
    prev_uuid = prev_snapshot.get("server_uuid")
    curr_uuid = curr_snapshot.get("server_uuid")
    if not prev_uuid or not curr_uuid:
        return {"status": STATUS_ERROR, "reason": "IDENTITY_UNKNOWN",
                "note": "server_uuid 미확보 — 동일 서버 여부를 알 수 없어 구간 비교를 거부한다"}
    if prev_uuid != curr_uuid:
        return {"status": STATUS_ERROR, "reason": "DIFFERENT_SERVER",
                "note": "server_uuid 가 서로 다르다 — 다른 서버 인스턴스의 스냅샷을 비교하려 했다"}

    # 3) time identity — observed_epoch 필수, 역전 금지.
    prev_epoch = _as_float(prev_snapshot.get("observed_epoch"))
    curr_epoch = _as_float(curr_snapshot.get("observed_epoch"))
    if prev_epoch is None or curr_epoch is None:
        return {"status": STATUS_ERROR, "reason": "MISSING_TIME",
                "note": "observed_epoch 미확보 — 경과 시간을 계산할 수 없어 거부한다"}
    if curr_epoch <= prev_epoch:
        return {"status": STATUS_ERROR, "reason": "TIME_REVERSED",
                "note": "curr observed_epoch(%s) <= prev observed_epoch(%s) — 시간이 "
                        "거꾸로 가거나 동일하다" % (curr_epoch, prev_epoch)}

    # 4) uptime 역전 — 재시작 1차 신호.
    prev_up = _as_float(prev_snapshot.get("uptime_seconds"))
    curr_up = _as_float(curr_snapshot.get("uptime_seconds"))
    if prev_up is None or curr_up is None:
        return {"status": STATUS_ERROR, "reason": "IDENTITY_UNKNOWN",
                "note": "uptime_seconds 미확보 — 서버 재시작 여부를 알 수 없어 구간 비교를 거부한다"}
    if curr_up < prev_up:
        return {"status": STATUS_ERROR, "reason": "RESET_DETECTED",
                "note": ("curr uptime(%s) < prev uptime(%s) — 서버가 재시작되어 "
                         "누적 카운터가 리셋됐다." % (curr_up, prev_up))}

    # 5) boot anchor — uptime 증가만으론 못 잡는 반례(긴 관측 간격 중 재시작+재누적)를 잡는다.
    boot_tolerance_seconds = 2.0
    prev_boot = prev_epoch - prev_up
    curr_boot = curr_epoch - curr_up
    if abs(curr_boot - prev_boot) > boot_tolerance_seconds:
        return {"status": STATUS_ERROR, "reason": "RESET_DETECTED",
                "note": ("boot anchor(observed_epoch - uptime) 가 두 스냅샷에서 "
                         "%.3f초 차이난다(허용오차 %.1f초) — curr uptime 이 prev 보다 "
                         "커도 그 사이 재시작+재누적이 있었을 수 있다(uptime 단독 "
                         "비교로는 이 반례를 놓친다)."
                         % (abs(curr_boot - prev_boot), boot_tolerance_seconds))}

    # 6) bucket set identity — 완전히 같은 버킷 번호 집합이어야 한다.
    prev_buckets = {b["bucket_number"]: b for b in (prev_snapshot.get("raw_buckets") or [])}
    curr_buckets = {b["bucket_number"]: b for b in (curr_snapshot.get("raw_buckets") or [])}
    prev_numbers = set(prev_buckets)
    curr_numbers = set(curr_buckets)
    if not prev_numbers or not curr_numbers or prev_numbers != curr_numbers:
        return {"status": STATUS_ERROR, "reason": "MISSING_BUCKETS",
                "note": "버킷 번호 집합이 비어있거나 두 스냅샷에서 서로 다르다 — "
                        "완전한 동일 버킷 셋이 아니면 구간 차분을 거부한다"}

    # 7) bucket boundary identity.
    mismatched = [
        n for n in prev_numbers
        if prev_buckets[n].get("high_ps") != curr_buckets[n].get("high_ps")
    ]
    if mismatched:
        return {"status": STATUS_ERROR, "reason": "IDENTITY_MISMATCH",
                "note": "공통 버킷 번호의 상한(high_ps)이 서로 다르다(%d건) — 버킷 경계가 "
                        "바뀌었을 수 있어(서버 버전/옵션 변경) 구간 차분을 거부한다"
                        % len(mismatched)}

    # 8) total 필수 — None 을 0 으로 묵인하지 않는다(이전 버그).
    prev_total_raw = prev_snapshot.get("total_samples")
    curr_total_raw = curr_snapshot.get("total_samples")
    prev_total = _as_int(prev_total_raw)
    curr_total = _as_int(curr_total_raw)
    if prev_total is None or curr_total is None:
        return {"status": STATUS_ERROR, "reason": "MISSING_TOTAL",
                "note": "total_samples 미확보 — 0 으로 간주하지 않고 명시적으로 거부한다"}

    # 9) total 역전.
    if curr_total < prev_total:
        return {"status": STATUS_ERROR, "reason": "COUNTER_RESET_DETECTED",
                "note": ("curr total_samples(%s) < prev total_samples(%s) — "
                         "SOURCE_RESET/통계 리셋(FLUSH STATUS 등) 의심, 구간 차분 거부."
                         % (curr_total, prev_total))}

    # 10) per-bucket 역전 — 하나라도 있으면 전체를 거부한다(조건부 가정 없이는 안전 보장 불가).
    window_buckets = []
    for number in sorted(curr_numbers):
        curr_b = curr_buckets[number]
        prev_and_lower = prev_buckets[number].get("count_and_lower")
        curr_and_lower = curr_b.get("count_and_lower")
        if prev_and_lower is None or curr_and_lower is None:
            return {"status": STATUS_ERROR, "reason": "MISSING_BUCKETS",
                    "note": "버킷 번호 %s 의 count_and_lower 가 한쪽에 없다 — 거부한다" % number}
        delta = curr_and_lower - prev_and_lower
        if delta < 0:
            return {"status": STATUS_ERROR, "reason": "PARTIAL_BUCKET_RESET",
                    "note": ("버킷 번호 %s 의 count_and_lower 가 역전됐다(curr=%s < prev=%s) — "
                             "전체 total 은 리셋처럼 보이지 않아도 selective TRUNCATE/부분 "
                             "리셋 가능성을 배제할 수 없어(카운터만으로는 원인을 구분할 수 "
                             "없음) 전체 window 를 거부한다. 조건부 가정 없이 '안전한 window'를 "
                             "주장하지 않는다." % (number, curr_and_lower, prev_and_lower))}
        window_buckets.append({"bucket_number": number, "high_ps": curr_b.get("high_ps"),
                               "count_and_lower_delta": delta})

    # 11) count_and_lower 는 누적값이므로 total 델타는 최상위 버킷의 델타와 같아야 한다
    # (버킷 델타의 합이 아니다 — 합을 쓰면 이중 집계되어 항상 불일치로 오판한다).
    window_total = curr_total - prev_total
    top_number = max(curr_numbers)
    top_delta = window_buckets[-1]["count_and_lower_delta"]
    assert window_buckets[-1]["bucket_number"] == top_number
    if top_delta != window_total:
        return {"status": STATUS_ERROR, "reason": "TOTAL_BUCKET_INCONSISTENT",
                "note": ("최상위 버킷(bucket_number=%s)의 count_and_lower 델타(%s)와 "
                         "total_samples 델타(%s)가 일치하지 않는다 — 정수 불일치, "
                         "데이터를 신뢰할 수 없어 거부한다" % (top_number, top_delta, window_total))}

    return {
        "status": STATUS_OK,
        "window_total_samples": window_total,
        "window_buckets": window_buckets,
        "window_seconds": round(curr_epoch - prev_epoch, 3),
        "server_uuid": curr_uuid,
        "digest": curr_digest,
        "schema_name": curr_snapshot.get("schema_name"),
        "note": ("count_and_lower 의 버킷별 차분이다(percentile 차분 아님). 버킷 해상도 "
                "한계는 그대로 남는다. server_uuid·boot anchor·scope·시간순서·버킷셋 "
                "완전성·개별 버킷 역전·총합 일치를 모두 통과한 경우에만 OK 를 반환한다."),
    }


def derive_window_percentiles(
    window: Optional[Dict[str, Any]],
    quantiles: Iterable[float] = DEFAULT_QUANTILES,
) -> Dict[str, Any]:
    """compare_histogram_window() 결과에서 **그 구간만의** 분위수를 유도한다.

    왜 이것이 안전한가: COUNT_BUCKET_AND_LOWER 는 "그 버킷 이하 누적" 이므로 두
    시점의 버킷별 차분은 그 자체가 **구간 분포의 누적 카운트**다. 따라서
    delta_cumulative(b)/window_total >= q 를 처음 만족하는 버킷의 상한이 구간
    분위수의 상한이 된다. 반대로 누적 percentiles 두 개를 빼는 것은 안전하지
    않다(서로 다른 분포가 같은 percentiles 를 낼 수 있어 비injective).

    거부 조건(fail-closed):
      - window 가 없거나 status != OK  → 그대로 전달(판정 불가)
      - window_total_samples <= 0      → NOT_OBSERVED ('0ms' 로 보고하지 않음)
      - 누적 델타가 bucket_number 순서로 단조증가하지 않음 → NON_MONOTONIC_WINDOW
      - 최상위 누적 델타 != window_total → TOTAL_BUCKET_INCONSISTENT
    """
    if not window:
        return {"status": STATUS_ERROR, "reason": "MISSING_WINDOW",
                "percentiles": {},
                "note": "구간 비교 결과 없음 — 구간 분위수 판정 불가"}
    if window.get("status") != STATUS_OK:
        return {"status": window.get("status", STATUS_ERROR),
                "reason": window.get("reason"), "percentiles": {},
                "note": "구간 비교가 거부된 입력으로는 구간 분위수를 만들지 않는다: %s"
                        % window.get("note")}
    total = _as_int(window.get("window_total_samples"))
    if total is None:
        return {"status": STATUS_ERROR, "reason": "MISSING_TOTAL", "percentiles": {},
                "note": "window_total_samples 미확보 — 0 으로 간주하지 않고 거부한다"}
    buckets = sorted(window.get("window_buckets") or [],
                     key=lambda b: b.get("bucket_number"))
    if total <= 0:
        return {"status": STATUS_NOT_OBSERVED, "percentiles": {},
                "window_total_samples": total,
                "window_seconds": window.get("window_seconds"),
                "note": ("이 구간에 새 샘플이 없다 — '지연 0' 이 아니라 미관측이다"
                         "(트래픽 없음/계측 off 를 구분하지 못한다)")}
    if not buckets:
        return {"status": STATUS_ERROR, "reason": "MISSING_BUCKETS", "percentiles": {},
                "note": "구간 버킷이 비어있는데 총계가 0 이 아니다 — 입력 불일치"}

    prev_cum = -1
    for b in buckets:
        cum = _as_int(b.get("count_and_lower_delta"))
        if cum is None:
            return {"status": STATUS_ERROR, "reason": "MISSING_BUCKETS",
                    "percentiles": {},
                    "note": "버킷 %s 의 구간 델타가 없다 — 거부한다" % b.get("bucket_number")}
        if cum < prev_cum:
            return {"status": STATUS_ERROR, "reason": "NON_MONOTONIC_WINDOW",
                    "percentiles": {},
                    "note": ("구간 누적 델타가 버킷 순서로 감소했다(버킷 %s) — "
                             "누적값 가정이 깨졌으므로 구간 분위수를 만들지 않는다"
                             % b.get("bucket_number"))}
        prev_cum = cum
    if prev_cum != total:
        return {"status": STATUS_ERROR, "reason": "TOTAL_BUCKET_INCONSISTENT",
                "percentiles": {},
                "note": ("최상위 구간 누적 델타(%s)와 window_total_samples(%s)가 "
                         "다르다 — 입력을 신뢰할 수 없다" % (prev_cum, total))}

    percentiles: Dict[str, Any] = {}
    invalid: List[Any] = []
    for q in quantiles:
        qf = _as_float(q)
        if qf is None or not (0 < qf < 1):
            invalid.append(q)
            continue
        label = "p" + ("{:g}".format(qf * 100)).replace(".", "_")
        need = qf * total
        hit = next((b for b in buckets
                    if _as_int(b.get("count_and_lower_delta")) >= need), None)
        if hit is None:
            percentiles[label] = {
                "upper_bound_ms": None,
                "is_upper_bound": False,
                "quantile_determination": "UNKNOWN_OPEN_ENDED",
                "note": ("이 구간의 누적 델타가 q 에 도달하는 버킷이 없다 — 상한을 "
                         "주장하지 않는다"),
            }
            continue
        percentiles[label] = {
            "upper_bound_ms": _picoseconds_to_ms(hit.get("high_ps")),
            "bucket_number": hit.get("bucket_number"),
            "is_upper_bound": True,
            "quantile_determination": "WINDOW_BUCKET_UPPER_BOUND",
        }
    open_ended = [k for k, v in percentiles.items()
                  if v.get("quantile_determination") == "UNKNOWN_OPEN_ENDED"]
    reported = [b for b in buckets
                if _as_int(b.get("count_and_lower_delta")) is not None][:WINDOW_BUCKET_REPORT_LIMIT]
    return {
        "status": STATUS_PARTIAL if open_ended else STATUS_OK,
        "percentiles": percentiles,
        "window_total_samples": total,
        "window_seconds": window.get("window_seconds"),
        "window_rate_per_second": (round(total / window["window_seconds"], 3)
                                   if _as_float(window.get("window_seconds"))
                                   else None),
        "server_uuid": window.get("server_uuid"),
        "scope": window.get("scope") or ("DIGEST" if window.get("digest") else None),
        "digest": window.get("digest"),
        "schema_name": window.get("schema_name"),
        "bucket_count": len(buckets),
        "buckets_truncated": len(buckets) > WINDOW_BUCKET_REPORT_LIMIT,
        "bucket_report_limit": WINDOW_BUCKET_REPORT_LIMIT,
        "window_buckets": reported,
        "open_ended_quantiles": open_ended,
        "invalid_quantiles_ignored": invalid or None,
        "note": ("누적 히스토그램의 버킷별 차분(=구간 누적 분포)에서 유도한 **구간** "
                 "분위수 상한이다. 누적 percentiles 두 개를 빼서 만든 값이 아니다. "
                 "값은 버킷 상한이며 정확한 분위수가 아니다(서버 버킷 해상도 한계). "
                 "버킷 목록은 정책 상한으로 절단될 수 있고 그때 buckets_truncated=True "
                 "다(분위수 계산 자체는 전체 버킷으로 수행한다)."),
    }


def validate_snapshot_shape(snapshot: Any, label: str) -> Optional[str]:
    """[cycle3 20261025] 스냅샷 자체의 형태를 먼저 검증한다(shape guard).

    스냅샷은 신뢰된 호출자가 **보유만** 한 값이고 서명된 기원 증명이 아니다 —
    즉 조작·오구성 가능성을 배제할 수 없다. 기존 구현은 raw_buckets 원소에
    bucket_number 키가 반드시 있다고 가정해(b["bucket_number"]) 형태가 어긋난
    입력에서 KeyError/TypeError 로 터졌다. 터지는 것과 '거부' 는 다르므로
    명시적 사유 문자열로 fail-closed 한다. 문제 없으면 None.
    """
    if not isinstance(snapshot, dict):
        return "%s: 스냅샷이 dict 가 아니다" % label
    buckets = snapshot.get("raw_buckets")
    if not isinstance(buckets, list):
        return "%s: raw_buckets 가 list 가 아니다(opt-in 미사용 스냅샷은 비교 불가)" % label
    seen = set()
    for entry in buckets:
        if not isinstance(entry, dict):
            return "%s: raw_buckets 원소가 dict 가 아니다" % label
        number = entry.get("bucket_number")
        if not isinstance(number, int) or isinstance(number, bool):
            return "%s: bucket_number 가 정수가 아니다" % label
        if number in seen:
            return "%s: bucket_number %d 가 중복된다" % (label, number)
        seen.add(number)
        high = entry.get("high_ps")
        if high is not None and (not isinstance(high, int) or isinstance(high, bool)
                                 or high < 0):
            return "%s: 버킷 %d 의 high_ps 가 음이 아닌 정수가 아니다" % (label, number)
        delta_src = entry.get("count_and_lower")
        if delta_src is not None and (not isinstance(delta_src, int)
                                      or isinstance(delta_src, bool) or delta_src < 0):
            return "%s: 버킷 %d 의 count_and_lower 가 음이 아닌 정수가 아니다" % (label, number)
    return None


def summarize_latency_window_from_snapshots(
    prev_snapshot: Optional[Dict[str, Any]],
    curr_snapshot: Optional[Dict[str, Any]],
    quantiles: Iterable[float] = DEFAULT_QUANTILES,
) -> Dict[str, Any]:
    """신뢰된 호출자가 **이미 보유한** 두 raw 스냅샷만으로 구간 분포를 요약한다.

    [cycle3 20261025 리드 지시 반영] 이 경로는 다음을 하지 않는다:
      - 추가 조회(기본값 0건), 대기/슬립, 스냅샷 저장·영속화
      - 스냅샷 기원(origin) 증명. 입력은 호출자 보유값이며 서명된 증거가 아니다.
    따라서 결과는 **report-only** 다: 자동 조치의 근거로 승격하면 안 된다
    (auto_action_eligible=False 로 명시). 검증(서버 identity/재시작/시간창/버킷
    형태·경계·총합)에 하나라도 실패하면 요약을 만들지 않고 차단한다.
    """
    for label, snap in (("prev", prev_snapshot), ("curr", curr_snapshot)):
        if snap is None:
            continue
        reason = validate_snapshot_shape(snap, label)
        if reason:
            return {
                "status": STATUS_ERROR,
                "reason": "INVALID_SNAPSHOT_SHAPE",
                "percentiles": {},
                "report_only": True,
                "auto_action_eligible": False,
                "provenance": "caller_held_snapshot_not_signed",
                "note": "스냅샷 형태 거부 — %s" % reason,
            }
    window = compare_histogram_window(prev_snapshot, curr_snapshot)
    result = derive_window_percentiles(window, quantiles=quantiles)
    result["window_rejected_reason"] = (None if window.get("status") == STATUS_OK
                                        else window.get("reason"))
    result["report_only"] = True
    result["auto_action_eligible"] = False
    result["provenance"] = "caller_held_snapshot_not_signed"
    result["guards_applied"] = [
        "snapshot_shape", "scope(GLOBAL/DIGEST)", "server_uuid",
        "boot_anchor_restart", "time_order", "uptime_regression",
        "bucket_set_identity", "bucket_boundary_identity", "total_present",
        "total_regression", "per_bucket_regression", "top_bucket_total_consistency",
        "window_monotonicity",
    ]
    result["consumer_contract"] = (
        "읽기 전용 요약. 호출자 보유 스냅샷의 기원을 증명하지 않으므로 보고용으로만 "
        "쓰고 자동 조치 판단 근거로 쓰지 않는다. 검증 실패 시 요약 없이 차단된다."
    )
    return result


# ─────────────────────────────────────────────────────────────────────────────
# [overhaul-20261025] performance_schema.setup_actors 기반 미계측 원인 판별
#   setup_actors 는 "새로 연결되는" foreground thread 의 INSTRUMENTED/HISTORY
#   초기값만 결정한다(29.12.5, 29.12.5.3). 이미 연결된 스레드의 현재 값은
#   threads.INSTRUMENTED 를 직접 읽어야 한다 — actor 규칙으로 과거를 재구성할 수 없다.
#   우선순위(공식 문서, ROLE 미사용): literal user + literal host >
#   literal user + '%' > '%' + literal host > '%' + '%'.
#
#   [lead-counterexample 긴급수정 20261025] 공식 문서(docs.oracle.com/cd/E17952_01/
#   mysql-8.0-en/performance-schema-setup-actors-table.html) 확인: 연결 시
#   **일치하는 규칙이 없으면 INSTRUMENTED 와 HISTORY 모두 NO** 다(미계측). 이전
#   구현/주석의 "일치 규칙 없음=기본 전체 계측"은 틀렸다 — 그 가정은 초기 설치시
#   기본으로 들어있는 '%'/'%' 규칙(ENABLED=YES, HISTORY=YES)이 그대로 남아있는
#   경우에만 참이고, 그 규칙이 삭제/변경된 환경에는 적용되지 않는다(바로 이 환경을
#   조사하려는 것이 이 도구의 목적이다 — 기본값을 가정하면 안 된다).
#   또한 host/user 값이 비어있거나(None) 알 수 없는 경우를 '%' 와일드카드로
#   매칭시키면 안 된다 — 미확인(UNKNOWN)과 '%'에 의도적으로 일치하는 것은 서로
#   다른 사실이다.
# ─────────────────────────────────────────────────────────────────────────────

def build_setup_actors_query() -> str:
    """setup_actors 규칙 전체 조회 SQL (파라미터 없음, 통상 수~수십 행).

    [lead-counterexample 긴급수정 20261025] 행 수가 통상 적다는 가정 자체가 무상한
    쿼리를 정당화하지 않는다 — 명시적 LIMIT 를 건다(설정 테이블이 비정상적으로
    커진 경우에도 이 쿼리가 무제한으로 커지지 않도록).
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ "
        "HOST AS host, USER AS user, ENABLED AS enabled, HISTORY AS history "
        "FROM performance_schema.setup_actors "
        "LIMIT {row_limit}",
        timeout=STATEMENT_TIMEOUT_MS, row_limit=SETUP_ACTORS_FETCH_LIMIT)


def build_uninstrumented_thread_detail_query() -> str:
    """현재 INSTRUMENTED='NO' 인 foreground 스레드만 상세 조회 SQL (파라미터 없음).

    WHERE 로 미계측 스레드만 걸러 행 수를 줄이지만, 그 자체가 상한을 보장하지는
    않는다(대량 미계측 연결이 몰릴 수 있는 바로 그 상황이 이 도구가 조사해야 할
    상황이다) — [lead-counterexample 긴급수정 20261025] 명시적 LIMIT 를 추가한다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ "
        "PROCESSLIST_ID AS connection_id, PROCESSLIST_USER AS user, "
        "PROCESSLIST_HOST AS host, INSTRUMENTED AS instrumented, HISTORY AS history "
        "FROM performance_schema.threads "
        "WHERE PROCESSLIST_ID IS NOT NULL AND INSTRUMENTED = 'NO' "
        "LIMIT {row_limit}",
        timeout=STATEMENT_TIMEOUT_MS,
        row_limit=UNINSTRUMENTED_THREAD_FETCH_LIMIT)


def _actor_match_rank(actor_host: Any, actor_user: Any, conn_host: Any, conn_user: Any) -> Optional[int]:
    """낮을수록 우선순위가 높다. 일치하지 않으면(또는 conn 값이 미확인이면) None.

    [lead-counterexample 긴급수정 20261025] conn_host/conn_user 가 None(미확인)이면
    '%' 와일드카드와 '매칭됐다'고 판정하지 않는다 — 미확인과 와일드카드 일치는
    서로 다른 사실이다.
    """
    if conn_host is None or conn_user is None:
        return None
    h_literal = actor_host != "%"
    u_literal = actor_user != "%"
    host_ok = (actor_host == conn_host) if h_literal else True
    user_ok = (actor_user == conn_user) if u_literal else True
    if not (host_ok and user_ok):
        return None
    if h_literal and u_literal:
        return 0  # literal+literal
    if u_literal and not h_literal:
        return 1  # literal user + '%'
    if h_literal and not u_literal:
        return 2  # '%' + literal host
    return 3  # '%' + '%'


def match_setup_actor_rule(
    actors: Iterable[Dict[str, Any]], user: Any, host: Any
) -> Optional[Dict[str, Any]]:
    """연결의 user/host 에 대해 공식 우선순위로 가장 구체적인 setup_actors 규칙을 찾는다.

    ROLE 은 매칭에 쓰지 않는다(공식 문서, 현재 미사용 컬럼).

    [lead-counterexample 긴급수정 20261025] 반환값 None 의 의미를 정정한다:
    공식 문서(performance-schema-setup-actors-table.html) 에 따르면 **일치하는
    규칙이 없으면 INSTRUMENTED/HISTORY 모두 NO(미계측)** 이다. 이전 주석은 이를
    "MySQL 기본 동작(모든 신규 연결 계측)"이라고 틀리게 설명했다 — 그 가정은
    초기 설치 시 기본으로 들어있는 '%'/'%' 규칙이 삭제되지 않고 남아있는 경우에만
    참이다. 호출자는 None 을 "이 연결은 어떤 규칙에도 매칭되지 않았다 → 공식
    동작상 미계측(ENABLED=NO, HISTORY=NO)"으로 해석해야 하며, "규칙 없음=계측됨"
    으로 해석하면 안 된다. user/host 가 None(미확인)인 경우도 별도로 구분된다
    (_actor_match_rank 에서 처리).
    """
    best = None
    best_rank = None
    for actor in actors:
        rank = _actor_match_rank(actor.get("host"), actor.get("user"), host, user)
        if rank is None:
            continue
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = actor
    if best is None:
        return None
    return {
        "matched_rule": {"host": best.get("host"), "user": best.get("user")},
        "rank": best_rank,
        "enabled": best.get("enabled"),
        "history": best.get("history"),
    }


def explain_uninstrumented_threads(
    actor_rows: Optional[Iterable[Dict[str, Any]]],
    uninstrumented_thread_rows: Optional[Iterable[Dict[str, Any]]],
) -> Dict[str, Any]:
    """현재 미계측 스레드마다 '어떤 setup_actors 규칙이 가장 근접한 설명인지' 를 라벨링한다.

    이것은 **현재 규칙으로 추정한 probable 설명**이며, 그 스레드가 실제로 연결될 때
    규칙이 지금과 같았다는 증거는 아니다(규칙은 이후 바뀔 수 있고 서버는 연결 시점의
    규칙 적용 이력을 보존하지 않는다) — residual_limit 로 항상 같이 보고해야 한다.

    [lead-counterexample 긴급수정 20261025] match=None 인 경우의 해석을 명시한다:
    공식 문서 기준 "일치하는 규칙 없음" = INSTRUMENTED/HISTORY 모두 NO(미계측) 이며,
    "모든 신규 연결이 기본 계측됨"이 아니다. 또한 thread 의 user/host 가 None(서버가
    아직 식별하지 못함)인 경우는 '%' 와일드카드에 '유효하게 매칭됐다'와 구분해
    explicit_unknown=True 로 별도 표시한다.
    """
    if actor_rows is None or uninstrumented_thread_rows is None:
        return {
            "status": STATUS_ERROR,
            "explained": [],
            "note": "actor_rows 또는 uninstrumented_thread_rows 없음(None) — 설명 불가",
        }
    actors_fetched = list(actor_rows)
    threads_fetched = list(uninstrumented_thread_rows)
    # [cycle3 20261025] 절단 관측. fetch=report+1 로 가져왔으므로 보고 상한을 넘으면
    # 서버에 더 많은 행이 있다는 뜻이다. 규칙 집합이 절단된 상태의 매칭 결과는
    # "가장 구체적인 규칙" 이라는 전제를 만족하지 못하므로 신뢰할 수 없다고 표시한다.
    actors_truncated = len(actors_fetched) > SETUP_ACTORS_ROW_LIMIT
    threads_truncated = len(threads_fetched) > UNINSTRUMENTED_THREAD_ROW_LIMIT
    actors = actors_fetched[:SETUP_ACTORS_ROW_LIMIT]
    threads = threads_fetched[:UNINSTRUMENTED_THREAD_ROW_LIMIT]

    explained = []
    verdict_counts: Dict[str, int] = {}
    for thread in threads:
        user = thread.get("user")
        host = thread.get("host")
        identity_unknown = user is None or host is None
        match = None if identity_unknown else match_setup_actor_rule(actors, user, host)
        enabled = _yes_no(match.get("enabled")) if match else None
        if identity_unknown:
            verdict = "IDENTITY_UNKNOWN"
            explains = None
            no_match_interpretation = ("user/host 미확인 — '%' 와일드카드 일치 여부를 "
                                       "판단할 수 없다(UNKNOWN, 와일드카드 매칭과 다름)")
        elif match is None:
            verdict = "NO_MATCHING_RULE_NOT_INSTRUMENTED"
            explains = True
            no_match_interpretation = ("공식 문서 기준: 일치 규칙 없음 → INSTRUMENTED=NO, "
                                       "HISTORY=NO(미계측). '기본 전체 계측'이 아니다.")
        elif enabled is False:
            verdict = "RULE_DISABLES_INSTRUMENTATION"
            explains = True
            no_match_interpretation = None
        elif enabled is True:
            # 규칙은 계측을 켜라고 하는데 스레드는 INSTRUMENTED=NO 다. 이 규칙은 배제를
            # **설명하지 못한다** — 연결 이후 규칙 변경, 스레드 단위 수동 비활성
            # (sys.ps_setup_disable_thread / setup_threads), 또는 다른 원인이다.
            # 이전 구현은 이 경우에도 probable_rule 을 그대로 반환해 소비자가 "이 규칙
            # 때문에 배제됐다"고 읽을 수 있었다.
            verdict = "RULE_ENABLES_BUT_THREAD_NOT_INSTRUMENTED"
            explains = False
            no_match_interpretation = ("매칭 규칙은 ENABLED=YES 인데 스레드는 "
                                       "INSTRUMENTED=NO — 이 규칙으로는 배제를 설명할 수 "
                                       "없다(연결 후 규칙 변경 또는 스레드 단위 비활성 등 "
                                       "다른 원인). setup_actors 를 원인으로 지목하면 안 된다.")
        else:
            verdict = "RULE_MATCH_ENABLED_UNKNOWN"
            explains = None
            no_match_interpretation = ("매칭 규칙의 ENABLED 값이 YES/NO 로 해석되지 "
                                       "않는다 — 원인 판정 보류")
        if actors_truncated:
            # 규칙 집합 절단 시에는 매칭 자체가 불완전한 입력 위에서 계산됐다.
            explains = None
        thread_history = _yes_no(thread.get("history"))
        rule_history = _yes_no(match.get("history")) if match else None
        explained.append({
            "connection_id": thread.get("connection_id"),
            "user": user,
            "host": host,
            "probable_rule": match,
            "identity_unknown": identity_unknown,
            "exclusion_verdict": verdict,
            "explains_current_state": explains,
            "rule_match_trust": ("UNRELIABLE_RULESET_TRUNCATED" if actors_truncated
                                 else "COMPLETE_RULESET"),
            "history_mismatch": (rule_history is True and thread_history is False),
            "no_match_interpretation": no_match_interpretation,
            "residual_limit": ("current-rule-based probable explanation only — "
                               "not proof of the rule in effect at connect time"),
        })
        verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1

    truncated = actors_truncated or threads_truncated
    return {
        "status": STATUS_PARTIAL if truncated else STATUS_OK,
        "explained": explained,
        "actor_rule_count": len(actors),
        "actor_rules_truncated": actors_truncated,
        "actor_rule_report_limit": SETUP_ACTORS_ROW_LIMIT,
        "uninstrumented_threads_reported": len(explained),
        "uninstrumented_threads_truncated": threads_truncated,
        "uninstrumented_thread_report_limit": UNINSTRUMENTED_THREAD_ROW_LIMIT,
        "verdict_counts": verdict_counts,
        "note": ("ROLE 컬럼은 매칭에 사용하지 않는다(공식 문서 기준 미사용). "
                "일치 규칙 없음은 미계측(NO/NO)을 뜻한다(공식 문서 확인, 20261025 교정). "
                "exclusion_verdict 는 '현재 규칙이 현재 상태를 설명하는지' 만 말한다 — "
                "ENABLED=YES 매칭에 INSTRUMENTED=NO 인 스레드는 setup_actors 로 설명되지 "
                "않는다. 규칙 집합이 절단되면(actor_rules_truncated) 매칭 자체가 불완전한 "
                "입력 위의 계산이므로 explains_current_state 를 주장하지 않는다."),
    }


def _yes_no(value: Any) -> Optional[bool]:
    """performance_schema 의 'YES'/'NO' ENUM 을 bool 로 정규화한다.

    해석 불가한 값(None/오타/다른 문자열)은 False 로 접지 않고 None 을 돌려
    "확인되지 않음" 과 "NO" 를 구분한다.
    """
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper()
    if normalized == "YES":
        return True
    if normalized == "NO":
        return False
    return None


# ─────────────────────────────────────────────────────────────────────────────
# MY-044/047/048 복제
# ─────────────────────────────────────────────────────────────────────────────

def build_replication_worker_query() -> str:
    """채널·워커별 적용 상태 조회 SQL (파라미터 없음)."""
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    CHANNEL_NAME AS channel_name,\n"
        "    WORKER_ID AS worker_id,\n"
        "    SERVICE_STATE AS service_state,\n"
        "    LAST_ERROR_NUMBER AS last_error_number,\n"
        "    LAST_ERROR_TIMESTAMP AS last_error_timestamp,\n"
        "    APPLYING_TRANSACTION AS applying_transaction,\n"
        "    UNIX_TIMESTAMP(APPLYING_TRANSACTION_ORIGINAL_COMMIT_TIMESTAMP) AS applying_original_commit_epoch,\n"
        "    UNIX_TIMESTAMP(APPLYING_TRANSACTION_START_APPLY_TIMESTAMP) AS applying_start_apply_epoch,\n"
        "    UNIX_TIMESTAMP(LAST_APPLIED_TRANSACTION_ORIGINAL_COMMIT_TIMESTAMP) AS last_applied_original_commit_epoch,\n"
        "    UNIX_TIMESTAMP(LAST_APPLIED_TRANSACTION_END_APPLY_TIMESTAMP) AS last_applied_end_apply_epoch,\n"
        "    UNIX_TIMESTAMP(NOW(6)) AS observed_epoch\n"
        "FROM performance_schema.replication_applier_status_by_worker\n"
        "ORDER BY CHANNEL_NAME, WORKER_ID",
        timeout=STATEMENT_TIMEOUT_MS)


def build_replication_applier_query() -> str:
    """채널별 적용기 상태(지연 설정 잔여 + 설정된 지연 포함) 조회 SQL (파라미터 없음).

    [overhaul-20261025] DESIRED_DELAY 추가: performance_schema.replication_applier_configuration
    (MySQL 8.0 Reference Manual 29.12.11.3 The replication_applier_configuration Table)
    이 SOURCE_DELAY/MASTER_DELAY 설정값에 대응한다(공식 문서 확인,
    docs.oracle.com performance-schema-replication-applier-configuration-table.html).
    REMAINING_DELAY(현재 대기 잔여초, NULL 이면 대기 아님)와 DESIRED_DELAY(설정값,
    항상 존재, 0 이면 지연 복제 미설정)는 서로 다른 의미이며 혼용하지 않는다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    a.CHANNEL_NAME AS channel_name,\n"
        "    a.SERVICE_STATE AS applier_service_state,\n"
        "    a.REMAINING_DELAY AS remaining_delay_seconds,\n"
        "    a.COUNT_TRANSACTIONS_RETRIES AS transaction_retries,\n"
        "    d.DESIRED_DELAY AS desired_delay_seconds,\n"
        "    c.SERVICE_STATE AS receiver_service_state,\n"
        "    UNIX_TIMESTAMP(c.LAST_HEARTBEAT_TIMESTAMP) AS last_heartbeat_epoch,\n"
        "    c.COUNT_RECEIVED_HEARTBEATS AS received_heartbeats,\n"
        "    c.LAST_ERROR_NUMBER AS receiver_last_error_number,\n"
        "    UNIX_TIMESTAMP(NOW(6)) AS observed_epoch\n"
        "FROM performance_schema.replication_applier_status a\n"
        "LEFT JOIN performance_schema.replication_connection_status c\n"
        "    ON c.CHANNEL_NAME = a.CHANNEL_NAME\n"
        "LEFT JOIN performance_schema.replication_applier_configuration d\n"
        "    ON d.CHANNEL_NAME = a.CHANNEL_NAME",
        timeout=STATEMENT_TIMEOUT_MS)


def build_gtid_query() -> str:
    """GTID 집합 조회 SQL (파라미터 없음). GTID 미사용이면 빈 문자열이 온다."""
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ VARIABLE_NAME AS name, "
        "VARIABLE_VALUE AS value "
        "FROM performance_schema.global_variables "
        "WHERE VARIABLE_NAME IN ('gtid_executed','gtid_mode','gtid_purged','server_uuid')",
        timeout=STATEMENT_TIMEOUT_MS)


def _gtid_interval_count(gtid_set: str) -> int:
    """GTID 집합의 구간(interval) 개수. 간극이 많을수록 커진다."""
    intervals = 0
    for uuid_set in gtid_set.split(","):
        parts = uuid_set.strip().split(":")
        intervals += max(len(parts) - 1, 0)
    return intervals


STATUS_NOT_REQUESTED = "NOT_REQUESTED"


def normalize_replication(
    worker_rows: Optional[Iterable[Dict[str, Any]]],
    applier_rows: Optional[Iterable[Dict[str, Any]]] = None,
    gtid_rows: Optional[Iterable[Dict[str, Any]]] = None,
    applier_requested: bool = False,
    worker_error: Optional[Exception] = None,
) -> Dict[str, Any]:
    """복제 상태를 채널 단위로 정규화한다.

    지연(lag)과 '마지막 적용 이후 경과(age)'를 **분리한다**:
      - apply_lag_seconds: 적용 중 트랜잭션이 있을 때만 계산한다
        (관측 시각 − 적용 중 트랜잭션의 원본 커밋 시각). 적용 중 트랜잭션이 없으면
        None 이며 lag_basis="NO_APPLYING_TRANSACTION" 이다. idle 레플리카의 age 를
        lag 으로 올리면 쓰기가 없는 건강한 레플리카의 지연이 영원히 커진다.
      - last_applied_transaction_age_seconds: 관측 시각 − 마지막 적용 트랜잭션의
        원본 커밋 시각. 이것은 '적용 지연' 이 아니라 '유입 없음' 과 구분되지 않는다.
      - last_applied_commit_to_apply_seconds: 마지막 트랜잭션의 커밋→적용 소요.
        두 시계(소스 커밋 / 레플리카 적용)가 섞이므로 음수는 0 으로 뭉개지 않고
        clock_skew_suspected 로 표시한다.
    applier_rows 가 None(조회 실패)인 것과 빈 목록(행 없음)을 구분해 applier_status
    로 노출한다. 워커 행이 없어도 applier 행만으로 채널 토폴로지를 유지한다.
    """
    if worker_rows is None and applier_rows is None and gtid_rows is None:
        # [overhaul-20261025] 세 조회가 전부 None 일 때만 완전 실패로 처리한다.
        # 하나라도 값이 있으면 아래 일반 경로로 흘러가 채널/GTID 부분 근거를 보존한다
        # (worker 실패가 더 이상 applier/GTID 독립 근거를 가려버리지 않는다).
        return {
            "status": STATUS_ERROR,
            "channels": [],
            "gtid": {},
            "worker_status": STATUS_ERROR,
            "applier_status": (STATUS_ERROR if (applier_requested and applier_rows is None)
                               else STATUS_NOT_REQUESTED if applier_rows is None
                               else STATUS_OK),
            "worker_error_isolated": worker_error is not None,
            "note": "워커·적용기·GTID 조회 모두 실패(None) — 복제 지연 판정 불가",
        }

    worker_status = (
        (STATUS_ERROR if worker_error is not None else STATUS_NOT_OBSERVED)
        if worker_rows is None else STATUS_OK
    )
    # applier 는 3상태다: 조회 요청 후 실패(ERROR) / 미요청(NOT_REQUESTED) / 성공(OK).
    # 실패를 '행 없음' 과 같은 모양으로 접으면 '적용기 정상' 으로 오독된다.
    if applier_rows is None:
        applier_status = STATUS_ERROR if applier_requested else STATUS_NOT_REQUESTED
    else:
        applier_status = STATUS_OK
    worker_rows = list(worker_rows or [])
    applier_index: Dict[Any, Dict[str, Any]] = {}
    for row in list(applier_rows or []):
        applier_index[row.get("channel_name")] = row

    def _new_entry(channel: Any) -> Dict[str, Any]:
        return {
            "channel_name": channel,
            "workers": [],
            "worker_count": 0,
            "stopped_workers": 0,
            "errored_workers": 0,
            "apply_lag_seconds": None,
            "lag_basis": "NOT_OBSERVED",
            "applying_workers": 0,
            "last_applied_transaction_age_seconds": None,
            "last_applied_commit_to_apply_seconds": None,
            "clock_skew_suspected": False,
        }

    channels: Dict[Any, Dict[str, Any]] = {}
    # 워커 행이 하나도 없어도(단일 스레드 적용/워커 테이블 미노출) applier 행이 있으면
    # 채널은 존재한다 — 토폴로지를 잃지 않도록 먼저 채널을 만든다.
    for channel in applier_index:
        channels[channel] = _new_entry(channel)

    for row in worker_rows:
        channel = row.get("channel_name")
        entry = channels.setdefault(channel, _new_entry(channel))
        observed = _as_float(row.get("observed_epoch"))
        applying_commit = _as_float(row.get("applying_original_commit_epoch"))
        last_commit = _as_float(row.get("last_applied_original_commit_epoch"))
        last_apply_end = _as_float(row.get("last_applied_end_apply_epoch"))
        applying_raw = row.get("applying_transaction")
        applying = bool(str(applying_raw or "").strip())

        # lag: 적용 중 트랜잭션이 있을 때만. 없으면 '지연 없음' 이 아니라 '측정 불가'.
        lag = None
        if applying and observed is not None and applying_commit:
            lag = observed - applying_commit
            basis = "APPLYING_TRANSACTION"
        elif applying:
            basis = "APPLYING_TRANSACTION_TIMESTAMP_MISSING"
        else:
            basis = "NO_APPLYING_TRANSACTION"

        last_age = (observed - last_commit
                    if observed is not None and last_commit else None)
        commit_to_apply = (last_apply_end - last_commit
                           if last_apply_end and last_commit else None)

        state = str(row.get("service_state") or "").upper()
        worker = {
            "worker_id": _as_int(row.get("worker_id")),
            "service_state": row.get("service_state"),
            "last_error_number": _as_int(row.get("last_error_number")),
            "last_error_timestamp": row.get("last_error_timestamp"),
            "applying_transaction": applying,
            "apply_lag_seconds": None if lag is None else round(lag, 3),
            "lag_basis": basis,
            "last_applied_transaction_age_seconds":
                None if last_age is None else round(last_age, 3),
            "last_applied_commit_to_apply_seconds":
                None if commit_to_apply is None else round(commit_to_apply, 3),
            "age_semantics": ("last_applied_transaction_age_seconds 는 유입이 없을 때도 "
                              "계속 증가한다 — 적용 지연의 근거로 쓰지 말 것"),
        }
        entry["workers"].append(worker)
        entry["worker_count"] += 1
        if applying:
            entry["applying_workers"] += 1
        if state and state != "ON":
            entry["stopped_workers"] += 1
        if (worker["last_error_number"] or 0) != 0:
            entry["errored_workers"] += 1
        for value, key in ((lag, "apply_lag_seconds"),
                           (last_age, "last_applied_transaction_age_seconds"),
                           (commit_to_apply, "last_applied_commit_to_apply_seconds")):
            if value is None:
                continue
            if value < 0:
                entry["clock_skew_suspected"] = True
            current = entry[key]
            if current is None or value > current:
                entry[key] = round(value, 3)
        if lag is not None and entry["lag_basis"] != "APPLYING_TRANSACTION":
            entry["lag_basis"] = "APPLYING_TRANSACTION"

    for channel, entry in channels.items():
        if entry["worker_count"] == 0:
            entry["worker_status"] = (
                STATUS_ERROR if worker_status == STATUS_ERROR else STATUS_NOT_OBSERVED)
        else:
            entry["worker_status"] = STATUS_OK
        if entry["apply_lag_seconds"] is None:
            # 지연을 측정하지 못한 이유를 하나의 NOT_OBSERVED 로 뭉개지 않는다.
            if entry["worker_count"] == 0:
                entry["lag_basis"] = "NO_WORKER_ROWS"
            elif entry["applying_workers"] > 0:
                entry["lag_basis"] = "APPLYING_TRANSACTION_TIMESTAMP_MISSING"
            else:
                entry["lag_basis"] = "NO_APPLYING_TRANSACTION"
        applier = applier_index.get(channel, {})
        entry["applier_status"] = (
            applier_status if applier else
            (STATUS_ERROR if applier_status == STATUS_ERROR else STATUS_NOT_OBSERVED))
        entry["applier_service_state"] = applier.get("applier_service_state")
        entry["receiver_service_state"] = applier.get("receiver_service_state")
        # [overhaul-20261025] 이미 SELECT 되는 값인데 정규화 과정에서 버려지던 필드들.
        # receiver_last_error_number: receiver_service_state=OFF 여도 어떤 오류로
        # 멈췄는지 구분해야 조치가 달라진다(권한/네트워크/GTID 불일치 등).
        entry["receiver_last_error_number"] = _as_int(applier.get("receiver_last_error_number"))
        # desired_delay_seconds: SOURCE_DELAY/MASTER_DELAY 설정값(항상 존재, 0=미설정).
        # configured_remaining_delay_seconds(REMAINING_DELAY, 대기 중일때만 값)과 다른 의미이므로
        # 별개 필드로 둔다 — 하나를 0 으로 바꿔 합치면 두 가지 다른 "정상"이 뒤섞인다.
        entry["configured_desired_delay_seconds"] = _as_int(applier.get("desired_delay_seconds"))
        # REMAINING_DELAY 는 지연 대기 중이 아닐 때 NULL 이다. 0 으로 바꾸면
        # '지연 설정 없음' 과 '대기 아님' 과 '알 수 없음' 이 한 값으로 합쳐진다.
        remaining = _as_int(applier.get("remaining_delay_seconds"))
        entry["configured_remaining_delay_seconds"] = remaining
        entry["delayed_replication_waiting"] = (
            None if not applier else (remaining is not None and remaining > 0))
        entry["transaction_retries"] = _as_int(applier.get("transaction_retries"))
        observed = _as_float(applier.get("observed_epoch"))
        heartbeat = _as_float(applier.get("last_heartbeat_epoch"))
        entry["seconds_since_last_heartbeat"] = (
            None if observed is None or not heartbeat else round(observed - heartbeat, 3)
        )
        entry["received_heartbeats"] = _as_int(applier.get("received_heartbeats"))
        entry["note"] = (
            "apply_lag_seconds 는 적용 중 트랜잭션이 있을 때만 값이 있다(없으면 None, "
            "lag_basis 로 이유를 구분한다). last_applied_* 는 소스/레플리카 시계가 섞인 "
            "값이며 유입이 없을 때도 증가하므로 지연 근거가 아니다. "
            "configured_remaining_delay_seconds 가 NULL 이면 '지연 대기 아님' 이고 "
            "0 으로 바꾸지 않는다 — >0 이면 의도된 지연 복제이며 장애가 아니다."
        )

    gtid: Dict[str, Any] = {}
    for row in list(gtid_rows or []):
        gtid[row.get("name")] = row.get("value")
    gtid_summary: Dict[str, Any] = {
        "gtid_mode": gtid.get("gtid_mode"),
        "server_uuid": gtid.get("server_uuid"),
    }
    executed = gtid.get("gtid_executed")
    if executed:
        gtid_summary["executed_interval_count"] = _gtid_interval_count(executed)
        gtid_summary["executed_source_count"] = len([p for p in executed.split(",") if p.strip()])
        gtid_summary["note"] = (
            "interval 개수는 간극의 신호지만, 간극 자체가 트랜잭션 유실 증거는 아니다. "
            "소스의 gtid_executed 와 비교해야 누락을 확정할 수 있다(이 조회로는 불가)."
        )
    else:
        gtid_summary["executed_interval_count"] = None
        gtid_summary["note"] = "gtid_executed 없음 — GTID 미사용 또는 미관측"

    if not channels:
        return {
            "status": (STATUS_PARTIAL
                       if STATUS_ERROR in (worker_status, applier_status)
                       else STATUS_NOT_OBSERVED),
            "channels": [],
            "gtid": gtid_summary,
            "worker_status": worker_status,
            "applier_status": applier_status,
            "note": (
                "복제 채널 행 없음 — 복제 미구성이거나 한쪽 조회가 실패했다"
                "(worker_status/applier_status 확인). "
                "Aurora 스토리지 복제 지연은 이 경로로 관측되지 않는다(CloudWatch AuroraReplicaLag)."
            ),
        }

    return {
        "status": (STATUS_PARTIAL if STATUS_ERROR in (worker_status, applier_status)
                   else STATUS_OK),
        "channels": sorted(channels.values(), key=lambda c: str(c["channel_name"])),
        "gtid": gtid_summary,
        "worker_status": worker_status,
        "applier_status": applier_status,
        "note": ("binlog 복제 적용 지연 기준이다. Aurora 스토리지 복제에는 해당하지 않는다. "
                 "한쪽 조회 실패는 status=PARTIAL 과 worker_status/applier_status 로 "
                 "노출되며 '지연 없음' 으로 바뀌지 않는다."),
    }


# ─────────────────────────────────────────────────────────────────────────────
# MY-043 AUTO_INCREMENT 소진
# ─────────────────────────────────────────────────────────────────────────────

# 타입 상한을 SQL 안에서도 계산한다. 정렬 기준을 '원시 next value' 로 두면 bigint
# 테이블이 상위를 차지하고 소진 임박 tinyint 가 Top-N 밖으로 밀려난다(S-MY-AUTOINC-BOUNDS).
# 이 식은 _INT_MAX 테이블과 같은 값을 쓴다 — 양쪽이 어긋나면 테스트가 실패한다.
AUTOINC_TYPE_MAX_SQL = (
    "CASE LOWER(c.DATA_TYPE)\n"
    "         WHEN 'tinyint'   THEN IF(c.COLUMN_TYPE LIKE '%%unsigned%%', 255, 127)\n"
    "         WHEN 'smallint'  THEN IF(c.COLUMN_TYPE LIKE '%%unsigned%%', 65535, 32767)\n"
    "         WHEN 'mediumint' THEN IF(c.COLUMN_TYPE LIKE '%%unsigned%%', 16777215, 8388607)\n"
    "         WHEN 'int'       THEN IF(c.COLUMN_TYPE LIKE '%%unsigned%%', 4294967295, 2147483647)\n"
    "         WHEN 'integer'   THEN IF(c.COLUMN_TYPE LIKE '%%unsigned%%', 4294967295, 2147483647)\n"
    "         WHEN 'bigint'    THEN IF(c.COLUMN_TYPE LIKE '%%unsigned%%',\n"
    "                                  18446744073709551615, 9223372036854775807)\n"
    "         ELSE NULL\n"
    "       END"
)

AUTOINC_USAGE_RATIO_SQL = (
    "t.AUTO_INCREMENT / NULLIF(" + AUTOINC_TYPE_MAX_SQL + ", 0)"
)


def build_autoinc_exhaustion_query() -> str:
    """AUTO_INCREMENT 컬럼의 현재 값/타입 조회 SQL.

    파라미터 순서: (fetch_limit:int)
    information_schema.TABLES.AUTO_INCREMENT 는 '다음 발급 예정 값'이며 InnoDB
    에서는 추정/캐시 영향이 있다. 소진 판정의 하한으로만 사용한다.

    정렬: 타입 상한을 모르는 행(usage_ratio IS NULL)을 **먼저** 돌려준 뒤 소진율
    내림차순이다. 상한 미정 행을 뒤로 밀면 LIMIT 에서 잘려 "0% 로 읽지 말라" 고
    경고한 바로 그 행들이 결과에서 사라진다(S-MY-AUTOINC-NULLTYPE).
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    c.TABLE_SCHEMA AS schema_name,\n"
        "    c.TABLE_NAME AS table_name,\n"
        "    c.COLUMN_NAME AS column_name,\n"
        "    c.DATA_TYPE AS data_type,\n"
        "    c.COLUMN_TYPE AS column_type,\n"
        "    t.AUTO_INCREMENT AS next_auto_increment,\n"
        "    t.TABLE_ROWS AS approx_rows\n"
        "FROM information_schema.COLUMNS c\n"
        "JOIN information_schema.TABLES t\n"
        "    ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME\n"
        "WHERE c.EXTRA LIKE '%%auto_increment%%'\n"
        "  AND c.TABLE_SCHEMA NOT IN ('mysql','performance_schema','information_schema','sys')\n"
        "  AND t.TABLE_TYPE = 'BASE TABLE'\n"
        "  AND t.AUTO_INCREMENT IS NOT NULL\n"
        "ORDER BY ({usage}) IS NOT NULL,\n"
        "         ({usage}) DESC,\n"
        "         c.TABLE_SCHEMA, c.TABLE_NAME\n"
        "LIMIT %s",
        timeout=RELATION_TIMEOUT_MS, usage=AUTOINC_USAGE_RATIO_SQL)


def normalize_autoinc_exhaustion(
    rows: Optional[Iterable[Dict[str, Any]]],
    report_limit: int = AUTOINC_REPORT_LIMIT,
    warn_pct: float = 70.0,
) -> Dict[str, Any]:
    """AUTO_INCREMENT 소진율을 계산한다.

    타입 상한을 모르면(예: DECIMAL AUTO_INCREMENT) 0% 로 보고하지 않고
    NOT_SUPPORTED 로 분리한다. 비율은 '다음 발급 값' 기준이므로 실제 최대값보다
    크거나 같다 — 즉 소진율의 상한 추정이다.
    """
    if rows is None:
        return {
            "status": STATUS_ERROR,
            "columns": [],
            "returned": 0,
            "truncated": False,
            "at_risk": 0,
            "note": "AUTO_INCREMENT 조회 결과 없음(None) — 소진 판정 불가",
        }

    rows = list(rows)
    truncated = len(rows) > report_limit
    out: List[Dict[str, Any]] = []
    at_risk = 0
    for row in rows[:report_limit]:
        data_type = str(row.get("data_type") or "").lower()
        column_type = str(row.get("column_type") or "").lower()
        unsigned = "unsigned" in column_type
        limits = _INT_MAX.get(data_type)
        next_value = _as_int(row.get("next_auto_increment"))
        if limits is None or next_value is None:
            out.append(
                {
                    "schema_name": row.get("schema_name"),
                    "table_name": row.get("table_name"),
                    "column_name": row.get("column_name"),
                    "data_type": row.get("data_type"),
                    "unsigned": unsigned,
                    "next_auto_increment": next_value,
                    "type_max": None if limits is None else limits["unsigned" if unsigned else "signed"],
                    "usage_pct": None,
                    "status": STATUS_NOT_SUPPORTED if limits is None else STATUS_NOT_OBSERVED,
                    "note": (
                        f"타입 상한 미정({data_type or 'unknown'}) — 0% 로 보고하지 않는다"
                        if limits is None
                        else "AUTO_INCREMENT 값 미관측"
                    ),
                }
            )
            continue
        type_max = limits["unsigned" if unsigned else "signed"]
        usage = round(next_value * 100.0 / type_max, 6)
        risky = usage >= warn_pct
        if risky:
            at_risk += 1
        out.append(
            {
                "schema_name": row.get("schema_name"),
                "table_name": row.get("table_name"),
                "column_name": row.get("column_name"),
                "data_type": row.get("data_type"),
                "unsigned": unsigned,
                "next_auto_increment": next_value,
                "type_max": type_max,
                "remaining_values": type_max - next_value,
                "usage_pct": usage,
                "status": STATUS_OK,
                "at_risk": risky,
                "note": "소진 시 신규 INSERT 가 전면 실패한다(ERROR 1467). 값은 상한 추정이다.",
            }
        )

    return {
        "status": STATUS_OK if out else STATUS_NOT_OBSERVED,
        "columns": out,
        "returned": len(out),
        "truncated": truncated,
        "at_risk": at_risk,
        "warn_pct": warn_pct,
        "note": (
            "AUTO_INCREMENT 는 재사용되지 않으므로 행 삭제로 회수되지 않는다. "
            "행 수(approx_rows)가 적어도 소진될 수 있다. "
            "information_schema.TABLES 의 AUTO_INCREMENT/TABLE_ROWS 는 "
            "information_schema_stats_expiry 캐시(기본 86400초) 영향을 받을 수 있어 "
            "최신 값이 아닐 수 있다 — 소진 임박 판정은 이 값의 지연 가능성을 전제로 "
            "읽어야 한다(값을 신선하게 보려면 해당 변수를 0 으로 둔 세션에서 조회)."
        ),
        "stats_cache_caveat": "information_schema_stats_expiry",
    }


# ─────────────────────────────────────────────────────────────────────────────
# MY-041 파티션 / MY-066 관계
# ─────────────────────────────────────────────────────────────────────────────

def validate_scope_identifier(value: Any, field: str) -> str:
    """스키마/테이블 이름을 검증한다. 보간하지 않더라도 과대 조회를 막는다."""
    if not isinstance(value, str) or not _IDENT_RE.match(value):
        raise ValueError(f"{field} must match ^[A-Za-z0-9_$]{{1,64}}$ (got {value!r})")
    return value


def build_partition_size_query() -> str:
    """스키마(옵션: 테이블) 범위의 파티션 크기 조회 SQL.

    파라미터 순서: (schema_name:str, table_name:str|None, table_name:str|None, fetch_limit:int)
    table_name 이 None 이면 스키마 전체를 본다.
    InnoDB 의 DATA_LENGTH/TABLE_ROWS 는 추정값이다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    TABLE_SCHEMA AS schema_name,\n"
        "    TABLE_NAME AS table_name,\n"
        "    PARTITION_NAME AS partition_name,\n"
        "    SUBPARTITION_NAME AS subpartition_name,\n"
        "    PARTITION_METHOD AS partition_method,\n"
        "    PARTITION_ORDINAL_POSITION AS partition_position,\n"
        "    PARTITION_DESCRIPTION AS partition_description,\n"
        "    TABLE_ROWS AS approx_rows,\n"
        "    DATA_LENGTH AS data_length_bytes,\n"
        "    INDEX_LENGTH AS index_length_bytes,\n"
        "    DATA_FREE AS data_free_bytes\n"
        "FROM information_schema.PARTITIONS\n"
        "WHERE TABLE_SCHEMA = %s\n"
        "  AND (%s IS NULL OR TABLE_NAME = %s)\n"
        "  AND PARTITION_NAME IS NOT NULL\n"
        "ORDER BY DATA_LENGTH DESC\n"
        "LIMIT %s",
        timeout=RELATION_TIMEOUT_MS)


def normalize_partitions(
    rows: Optional[Iterable[Dict[str, Any]]],
    report_limit: int = PARTITION_REPORT_LIMIT,
) -> Dict[str, Any]:
    """파티션 크기를 정규화하고 불균형 신호를 계산한다."""
    if rows is None:
        return {
            "status": STATUS_ERROR,
            "partitions": [],
            "returned": 0,
            "truncated": False,
            "note": "파티션 조회 결과 없음(None) — 불균형 판정 불가",
        }

    rows = list(rows)
    truncated = len(rows) > report_limit
    partitions: List[Dict[str, Any]] = []
    for row in rows[:report_limit]:
        # 결측 길이를 0 으로 바꾸지 않는다 — '측정값 0 바이트' 와 '미측정' 은 다르다.
        data_len = _as_int(row.get("data_length_bytes"))
        index_len = _as_int(row.get("index_length_bytes"))
        measured = data_len is not None and index_len is not None
        partitions.append(
            {
                "schema_name": row.get("schema_name"),
                "table_name": row.get("table_name"),
                "partition_name": row.get("partition_name"),
                "subpartition_name": row.get("subpartition_name"),
                "partition_method": row.get("partition_method"),
                "partition_position": _as_int(row.get("partition_position")),
                "partition_description": row.get("partition_description"),
                "approx_rows": _as_int(row.get("approx_rows")),
                "data_length_bytes": data_len,
                "index_length_bytes": index_len,
                "total_bytes": (data_len + index_len) if measured else None,
                "storage_measured": measured,
                "data_free_bytes": _as_int(row.get("data_free_bytes")),
            }
        )

    # 불균형은 **같은 테이블의 파티션 집합 안에서만** 의미가 있다. 스키마 전체를 한 덩어리로
    # 비교하면 서로 무관한 파티션 집합(작은 테이블 vs 큰 테이블)을 섞어 가짜 불균형을 만든다.
    by_table: Dict[Any, List[Dict[str, Any]]] = {}
    for part in partitions:
        by_table.setdefault((part["schema_name"], part["table_name"]), []).append(part)

    table_skew: List[Dict[str, Any]] = []
    for (schema, table), parts in sorted(by_table.items(), key=lambda kv: tuple(map(str, kv[0]))):
        # 0 바이트 파티션도 분모에 포함한다(빈 파티션을 빼면 불균형이 과소/과대 평가된다).
        measured_totals = [p["total_bytes"] for p in parts if p["storage_measured"]]
        positions = [p["partition_position"] for p in parts if p["partition_position"] is not None]
        expected = max(positions) if positions else None
        # 서버가 알려준 최대 ordinal position 까지 전부 보였는지로 집합 완전성을 판정한다.
        set_complete = bool(
            expected is not None
            and len(parts) == expected
            and sorted(positions) == list(range(1, expected + 1))
            and len(measured_totals) == len(parts)
            and not truncated
        )
        ratio = None
        if set_complete and len(measured_totals) >= 2:
            avg = sum(measured_totals) / len(measured_totals)
            if avg > 0:
                ratio = round(max(measured_totals) / avg, 3)
        table_skew.append({
            "schema_name": schema,
            "table_name": table,
            "partitions_seen": len(parts),
            "partitions_expected": expected,
            "partition_set_complete": set_complete,
            "unmeasured_partitions": len(parts) - len(measured_totals),
            "max_to_avg_ratio": ratio,
            "ratio_status": (STATUS_OK if ratio is not None
                             else STATUS_NOT_SUPPORTED if set_complete
                             else STATUS_PARTIAL),
            "note": ("파티션 집합이 불완전하다(Top-N 절단/ordinal 누락/미측정) — "
                     "불균형 비율을 계산하지 않는다"
                     if not set_complete else
                     "같은 테이블의 파티션만 비교했고 0 바이트 파티션도 분모에 포함했다"),
        })

    incomplete_tables = [t for t in table_skew if not t["partition_set_complete"]]
    unmeasured = sum(1 for p in partitions if not p["storage_measured"])
    partial = bool(truncated or incomplete_tables or unmeasured)

    return {
        "status": (STATUS_NOT_OBSERVED if not partitions
                   else STATUS_PARTIAL if partial else STATUS_OK),
        "partitions": partitions,
        "returned": len(partitions),
        "truncated": truncated,
        "unmeasured_partitions": unmeasured,
        "tables": table_skew,
        "incomplete_tables": len(incomplete_tables),
        "partial": partial,
        "sample_only": True,
        "note": (
            "InnoDB 의 TABLE_ROWS/DATA_LENGTH 는 추정값이다. 이 결과는 DATA_LENGTH 상위 "
            "Top-N 표본이므로(sample_only=True) 스키마 전체 분포가 아니다. 불균형 비율은 "
            "(schema, table) 단위로만 계산하고, 파티션 집합이 불완전하면 계산 자체를 "
            "하지 않는다 — 신호이며 파티션 키 설계 오류의 확정 증거가 아니다. "
            "파티션 없는 테이블은 행이 없다."
        ),
    }


def build_table_relations_query() -> str:
    """조치 영향 범위 판정용 FK 관계 조회 SQL (양방향).

    파라미터 순서: (schema_name, table_name, schema_name, table_name, fetch_limit)
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    k.CONSTRAINT_NAME AS constraint_name,\n"
        "    k.TABLE_SCHEMA AS child_schema,\n"
        "    k.TABLE_NAME AS child_table,\n"
        "    k.COLUMN_NAME AS child_column,\n"
        "    k.REFERENCED_TABLE_SCHEMA AS parent_schema,\n"
        "    k.REFERENCED_TABLE_NAME AS parent_table,\n"
        "    k.REFERENCED_COLUMN_NAME AS parent_column,\n"
        "    r.UPDATE_RULE AS update_rule,\n"
        "    r.DELETE_RULE AS delete_rule,\n"
        "    CASE WHEN k.TABLE_SCHEMA = %s AND k.TABLE_NAME = %s\n"
        "         THEN 'OUTGOING' ELSE 'INCOMING' END AS direction\n"
        "FROM information_schema.KEY_COLUMN_USAGE k\n"
        "JOIN information_schema.REFERENTIAL_CONSTRAINTS r\n"
        "    ON r.CONSTRAINT_SCHEMA = k.CONSTRAINT_SCHEMA\n"
        "   AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME\n"
        "WHERE k.REFERENCED_TABLE_NAME IS NOT NULL\n"
        "  AND ((k.TABLE_SCHEMA = %s AND k.TABLE_NAME = %s)\n"
        "       OR (k.REFERENCED_TABLE_SCHEMA = %s AND k.REFERENCED_TABLE_NAME = %s))\n"
        "ORDER BY direction, constraint_name, k.ORDINAL_POSITION\n"
        "LIMIT %s",
        timeout=RELATION_TIMEOUT_MS)


def build_table_index_query() -> str:
    """대상 테이블의 인덱스 구성 조회 SQL.

    파라미터 순서: (schema_name, table_name, fetch_limit)
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    INDEX_NAME AS index_name,\n"
        "    NON_UNIQUE AS non_unique,\n"
        "    SEQ_IN_INDEX AS seq_in_index,\n"
        "    COLUMN_NAME AS column_name,\n"
        "    INDEX_TYPE AS index_type,\n"
        "    CARDINALITY AS cardinality,\n"
        "    NULLABLE AS nullable\n"
        "FROM information_schema.STATISTICS\n"
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s\n"
        "ORDER BY INDEX_NAME, SEQ_IN_INDEX\n"
        "LIMIT %s",
        timeout=RELATION_TIMEOUT_MS)


def normalize_table_relations(
    fk_rows: Optional[Iterable[Dict[str, Any]]],
    index_rows: Optional[Iterable[Dict[str, Any]]] = None,
    report_limit: int = RELATION_REPORT_LIMIT,
) -> Dict[str, Any]:
    """FK·인덱스 관계를 조치 영향 범위 형태로 정규화한다.

    CASCADE 규칙이 있으면 '해당 테이블만 건드리는 조치'가 성립하지 않는다는 점을
    명시한다. 반대로 FK 가 없다는 것이 '영향 없음'을 뜻하지는 않는다
    (애플리케이션 레벨 참조는 여기서 보이지 않는다).
    """
    if fk_rows is None:
        return {
            "status": STATUS_ERROR,
            "foreign_keys": [],
            "indexes": [],
            "note": "관계 조회 결과 없음(None) — 영향 범위 판정 불가",
        }

    fk_rows = list(fk_rows)
    truncated = len(fk_rows) > report_limit
    fks: List[Dict[str, Any]] = []
    cascade = 0
    for row in fk_rows[:report_limit]:
        delete_rule = str(row.get("delete_rule") or "").upper()
        update_rule = str(row.get("update_rule") or "").upper()
        if "CASCADE" in (delete_rule, update_rule) or "SET NULL" in (delete_rule, update_rule):
            cascade += 1
        fks.append(
            {
                "constraint_name": row.get("constraint_name"),
                "direction": row.get("direction"),
                "child": f"{row.get('child_schema')}.{row.get('child_table')}.{row.get('child_column')}",
                "parent": f"{row.get('parent_schema')}.{row.get('parent_table')}.{row.get('parent_column')}",
                "update_rule": row.get("update_rule"),
                "delete_rule": row.get("delete_rule"),
            }
        )

    indexes: Dict[str, Dict[str, Any]] = {}
    for row in list(index_rows or []):
        name = row.get("index_name")
        entry = indexes.setdefault(
            name,
            {
                "index_name": name,
                "unique": str(row.get("non_unique")) == "0",
                "index_type": row.get("index_type"),
                "columns": [],
                "cardinality": _as_int(row.get("cardinality")),
            },
        )
        entry["columns"].append(row.get("column_name"))

    return {
        "status": STATUS_OK if fks or indexes else STATUS_NOT_OBSERVED,
        "foreign_keys": fks,
        "foreign_key_count": len(fks),
        "cascading_constraints": cascade,
        "indexes": list(indexes.values()),
        "truncated": truncated,
        "note": (
            "CASCADE/SET NULL 이 있으면 단일 테이블 조치가 다른 테이블을 변경한다. "
            "FK 0 건은 '영향 없음'이 아니다 — 애플리케이션 레벨 참조는 관측되지 않는다."
        ),
    }
# ─────────────────────────────────────────────────────────────────────────────
# [approved-diagnostics-20261025] 승인형 대상한정(target-scoped) 정밀 진단 — 순수 로직
#   상시 수집/기본 온디맨드 TopN 으로 닫히지 않는 공백만 다룬다.
#   TopN 재사용 가능성 반증(소스 근거): get_mysql_diagnostic_tools.get_top_queries 는
#   SUM_SORT_MERGE_PASSES / SUM_CREATED_TMP_DISK_TABLES / SUM_NO_INDEX_USED /
#   QUANTILE_95·99·999 를 이미 반환하고 상위 3건에 합성 EXPLAIN 까지 붙인다.
#   따라서 "정렬/임시테이블 컬럼이 없어서" 가 아니라 **상위 N 밖의 알려진 digest 를
#   지목해 조회할 수 없다**는 점이 남은 공백이다(digest 파라미터 부재, ORDER BY 고정).
#   SUM_SORT_SCAN/SUM_SORT_RANGE/SUM_SORT_ROWS 와 SUM_CREATED_TMP_TABLES(메모리)
#   역시 TopN 응답에 없다 — 정렬 원인과 결과집합 크기 원인을 분리하려면 필요하다.
#   세션 축도 동일하다: get_mysql_session_activity 는 상위 N 세션 샘플이고
#   (THREAD_ID, PROCESSLIST_ID) 합성 identity 로 특정 세션을 지목해 트랜잭션
#   보유량·autocommit 까지 묶어 보지 못한다.
# ─────────────────────────────────────────────────────────────────────────────

TARGET_TIMEOUT_MS = 2000
TARGET_LOCK_WAIT_REPORT_LIMIT = 20
TARGET_LOCK_WAIT_FETCH_LIMIT = TARGET_LOCK_WAIT_REPORT_LIMIT + 1
INSTRUMENT_PREFIX_REPORT_LIMIT = 40
INSTRUMENT_PREFIX_FETCH_LIMIT = INSTRUMENT_PREFIX_REPORT_LIMIT + 1
CONSUMER_REPORT_LIMIT = 40
CONSUMER_FETCH_LIMIT = CONSUMER_REPORT_LIMIT + 1
SESSION_VARIABLE_REPORT_LIMIT = 10

# data_locks/data_lock_waits, events_statements_histogram_by_digest,
# variables_by_thread 는 모두 MySQL 8.0 이상에만 존재한다. 미지원 서버에서
# 예외를 삼키고 빈 결과를 돌리면 "경합 없음"으로 오독되므로 버전으로 선차단한다.
MIN_SUPPORTED_VERSION = (8, 0)

# 세션 단위 변수 화이트리스트. 자유 입력을 받지 않는다(임의 변수 열람 금지).
SESSION_VARIABLE_WHITELIST: Tuple[str, ...] = (
    "autocommit",
    "transaction_isolation",
    "innodb_lock_wait_timeout",
    "max_execution_time",
    "sql_mode",
)

# 전역 진단 변수 화이트리스트. "0 인가 미수집인가"를 가르는 데 필요한 값만 둔다.
DIAGNOSTIC_VARIABLE_WHITELIST: Tuple[str, ...] = (
    "slow_query_log",
    "long_query_time",
    "log_output",
    "max_connections",
    "performance_schema",
    "innodb_adaptive_hash_index",
    "innodb_redo_log_capacity",
    "innodb_buffer_pool_size",
    "version",
    "version_comment",
)

_DIGEST_RE = re.compile(r"^[0-9a-f]{32,64}$")


def _quoted_in_list(values: Iterable[str]) -> str:
    """고정 상수 화이트리스트만 SQL IN 목록으로 만든다.

    호출자 입력을 받지 않는다. 상수 외의 문자가 섞이면 쿼리를 만들지 않고 거부해
    "값은 상수" 라는 가정이 코드 변경으로 깨지는 경로를 막는다.
    """
    out = []
    for value in values:
        text = str(value)
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", text):
            raise ValueError("NON_CONSTANT_VARIABLE_NAME")
        out.append("'%s'" % text)
    if not out:
        raise ValueError("EMPTY_VARIABLE_WHITELIST")
    return ", ".join(out)


def parse_server_version(raw: Any) -> Dict[str, Any]:
    """VERSION() 문자열에서 (major, minor) 를 뽑고 지원 여부를 판정한다.

    해석 실패를 "지원함"으로 접지 않는다(fail-closed → supported=False,
    status=NOT_SUPPORTED). Aurora 처럼 접미사가 붙은 문자열도 앞의 숫자만 본다.
    """
    text = "" if raw is None else str(raw)
    match = re.match(r"^(\d{1,2})\.(\d{1,2})", text)
    if not match:
        return {"status": STATUS_NOT_SUPPORTED, "raw": text or None,
                "major": None, "minor": None, "supported": False,
                "note": "서버 버전 문자열을 해석할 수 없어 8.0+ 전용 뷰 조회를 차단한다"}
    major, minor = int(match.group(1)), int(match.group(2))
    supported = (major, minor) >= MIN_SUPPORTED_VERSION
    return {"status": STATUS_OK if supported else STATUS_NOT_SUPPORTED,
            "raw": text, "major": major, "minor": minor, "supported": supported,
            "note": ("8.0+ — data_locks/variables_by_thread/histogram_by_digest 사용 가능"
                     if supported else
                     "8.0 미만 — 대상한정 진단에 필요한 performance_schema 뷰가 없다")}


def validate_target_digest(value: Any) -> str:
    """digest(해시 문자열) 형식 검증. 임의 문자열을 쿼리에 싣지 않는다."""
    text = "" if value is None else str(value)
    if not _DIGEST_RE.fullmatch(text):
        raise ValueError("INVALID_DIGEST")
    return text


def validate_identity_int(value: Any, field: str) -> int:
    """THREAD_ID/PROCESSLIST_ID 검증. 0·음수·bool·거대값을 거부한다."""
    if isinstance(value, bool):
        raise ValueError("INVALID_%s" % field.upper())
    number = _as_int(value)
    if number is None or number <= 0 or number > 2**63 - 1:
        raise ValueError("INVALID_%s" % field.upper())
    return number


_IDENTITY_ATTR_RE = re.compile(r"^[A-Za-z0-9_$.:%-]{1,255}$")


def validate_identity_attribute(value: Any, field: str) -> str:
    """expected_user / expected_host 검증.

    호스트는 점·콜론(IPv6)·'%' 와일드카드를 포함하므로 스키마 식별자 규칙
    (validate_scope_identifier)을 그대로 쓰면 정상 IP/호스트가 거부된다.
    그렇다고 임의 문자열을 받지는 않는다 — 허용 문자 집합을 고정한다.
    이 값은 SQL 에 싣지 않고 조회 결과와의 대조에만 쓴다.
    """
    text = "" if value is None else str(value)
    if not _IDENTITY_ATTR_RE.fullmatch(text):
        raise ValueError("INVALID_%s" % field.upper())
    return text


def build_target_session_identity_query() -> str:
    """지정 세션의 합성 identity 와 현재 상태 조회 SQL.

    파라미터 순서: (thread_id:int, processlist_id:int)
    SQL 원문(SQL_TEXT)은 선택하지 않는다 — 원문 추가 보존 금지 정책. 현재 문장은
    DIGEST(해시)로만 식별하고 원문이 필요하면 기존 세션 도구 경로를 쓴다.

    [F5] events_statements_current 는 스레드별 "문장 스택" 을 담는다(중첩 문장마다
    1행, NESTING_EVENT_ID/NESTING_EVENT_LEVEL 보유). THREAD_ID 만으로 조인하면
    프로시저/트리거 실행 중인 세션은 2행 이상이 되어 identity 가 거짓으로 모호해지고
    트랜잭션·락 근거까지 전량 폐기된다. 그래서 최상위 문장(NESTING_EVENT_LEVEL = 0)
    1건으로 한정하고, 깊이 정책을 결과에 명시한다. 중첩 하위 문장은 이 도구의 축이
    아니다(필요하면 기존 문장 경로를 쓴다).
    MySQL 8.4 공식 매뉴얼에서 최상위 문장의 NESTING_EVENT_ID 는 부모
    트랜잭션 ID일 수 있다. NULL parent 판정은 그 문장을 누락하므로 사용하지 않는다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    t.THREAD_ID AS thread_id,\n"
        "    t.PROCESSLIST_ID AS processlist_id,\n"
        "    t.PROCESSLIST_USER AS user,\n"
        "    t.PROCESSLIST_HOST AS host,\n"
        "    t.PROCESSLIST_DB AS db,\n"
        "    t.PROCESSLIST_COMMAND AS command,\n"
        "    t.PROCESSLIST_TIME AS seconds_in_state,\n"
        "    t.PROCESSLIST_STATE AS state,\n"
        "    t.INSTRUMENTED AS instrumented,\n"
        "    t.TYPE AS thread_type,\n"
        "    c.EVENT_ID AS current_statement_event_id,\n"
        "    c.END_EVENT_ID AS current_statement_end_event_id,\n"
        "    c.DIGEST AS current_statement_digest,\n"
        "    c.CURRENT_SCHEMA AS current_schema,\n"
        "    c.TIMER_WAIT AS current_timer_wait_ps,\n"
        "    c.NESTING_EVENT_LEVEL AS current_statement_nesting_level,\n"
        "    NOW(6) AS observed_at\n"
        "FROM performance_schema.threads t\n"
        "LEFT JOIN performance_schema.events_statements_current c\n"
        "    ON c.THREAD_ID = t.THREAD_ID AND c.NESTING_EVENT_LEVEL = 0\n"
        "WHERE t.THREAD_ID = %s AND t.PROCESSLIST_ID = %s\n"
        "LIMIT 2",
        timeout=TARGET_TIMEOUT_MS)


def build_target_session_transaction_query() -> str:
    """지정 세션이 보유한 트랜잭션의 보유량·경과 조회 SQL.

    파라미터 순서: (processlist_id:int)
    trx_query(실행 중 원문)는 선택하지 않는다. 롤백 비용 추정에 필요한 행 수·경과
    시간·락 구조 수만 가져온다.

    [F8] 경과값만 주면 어느 시각 기준인지·어느 시간대인지 알 수 없고 identity 축
    (NOW(6) 보유)과 표본 정렬도 불가하다. 그래서 trx_started 원시값과 함께 이 질의의
    NOW(6) 및 세션/전역 time_zone 을 동반 반환한다. identity 질의와는 별 호출이므로
    두 축의 observed_at 은 같은 시점이 아니다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    trx_id AS trx_id,\n"
        "    trx_state AS trx_state,\n"
        "    trx_started AS trx_started,\n"
        "    TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS trx_elapsed_seconds,\n"
        "    trx_rows_modified AS trx_rows_modified,\n"
        "    trx_rows_locked AS trx_rows_locked,\n"
        "    trx_tables_locked AS trx_tables_locked,\n"
        "    trx_lock_structs AS trx_lock_structs,\n"
        "    trx_weight AS trx_weight,\n"
        "    trx_isolation_level AS trx_isolation_level,\n"
        "    trx_mysql_thread_id AS processlist_id,\n"
        "    NOW(6) AS observed_at,\n"
        "    @@session.time_zone AS session_time_zone,\n"
        "    @@global.time_zone AS global_time_zone\n"
        "FROM information_schema.innodb_trx\n"
        "WHERE trx_mysql_thread_id = %s\n"
        "LIMIT 2",
        timeout=TARGET_TIMEOUT_MS)


def build_target_session_variable_query() -> str:
    """지정 스레드의 화이트리스트 세션 변수 조회 SQL.

    파라미터 순서: (thread_id:int). 변수명은 모듈 상수 화이트리스트로 고정된다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    VARIABLE_NAME AS variable_name,\n"
        "    VARIABLE_VALUE AS variable_value\n"
        "FROM performance_schema.variables_by_thread\n"
        "WHERE THREAD_ID = %s AND VARIABLE_NAME IN ({names})\n"
        "LIMIT {limit}",
        timeout=TARGET_TIMEOUT_MS,
        names=_quoted_in_list(SESSION_VARIABLE_WHITELIST),
        limit=SESSION_VARIABLE_REPORT_LIMIT)


def build_target_session_lock_wait_query() -> str:
    """지정 세션이 대기 중이거나 차단 중인 락 쌍 조회 SQL(대상 한정).

    파라미터 순서: (processlist_id:int, processlist_id:int)
    전건 data_locks 스캔을 하지 않고 해당 trx 가 등장하는 쌍만 본다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    w.REQUESTING_ENGINE_TRANSACTION_ID AS waiting_trx_id,\n"
        "    w.BLOCKING_ENGINE_TRANSACTION_ID AS blocking_trx_id,\n"
        "    rl.OBJECT_SCHEMA AS object_schema,\n"
        "    rl.OBJECT_NAME AS object_name,\n"
        "    rl.INDEX_NAME AS index_name,\n"
        "    rl.LOCK_TYPE AS waiting_lock_type,\n"
        "    rl.LOCK_MODE AS waiting_lock_mode,\n"
        "    bl.LOCK_MODE AS blocking_lock_mode\n"
        "FROM performance_schema.data_lock_waits w\n"
        "JOIN performance_schema.data_locks rl\n"
        "    ON rl.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID\n"
        "JOIN performance_schema.data_locks bl\n"
        "    ON bl.ENGINE_LOCK_ID = w.BLOCKING_ENGINE_LOCK_ID\n"
        "WHERE w.REQUESTING_ENGINE_TRANSACTION_ID IN\n"
        "        (SELECT trx_id FROM information_schema.innodb_trx WHERE trx_mysql_thread_id = %s)\n"
        "   OR w.BLOCKING_ENGINE_TRANSACTION_ID IN\n"
        "        (SELECT trx_id FROM information_schema.innodb_trx WHERE trx_mysql_thread_id = %s)\n"
        "LIMIT {limit}",
        timeout=TARGET_TIMEOUT_MS, limit=TARGET_LOCK_WAIT_FETCH_LIMIT)


def _identity_verdict(rows: List[Dict[str, Any]], thread_id: int, processlist_id: int,
                      expected_user: str, expected_host: str) -> Dict[str, Any]:
    """합성 identity 판정. 한 축만 맞는 경우를 '확인됨' 으로 접지 않는다."""
    if len(rows) > 1:
        return {"identity_state": "IDENTITY_AMBIGUOUS_MULTIPLE_ROWS", "confirmed": False,
                "note": ("같은 (THREAD_ID, PROCESSLIST_ID) 로 2행 이상 — 조회 신뢰 불가. "
                         "현재 문장은 최상위(NESTING_EVENT_LEVEL = 0)로 한정한다. "
                         "관측 행이 여러 개면 어느 행도 선택하지 않으며 "
                         "threads/문장 조인 결과의 모호성으로 남긴다")}
    if not rows:
        return {"identity_state": "IDENTITY_NOT_FOUND_OR_REUSED", "confirmed": False,
                "note": ("합성 identity 일치 행이 없다. 세션 종료 또는 PROCESSLIST_ID "
                         "재사용(다른 THREAD_ID 에 같은 번호 재배정) 모두 가능하며 "
                         "어느 쪽인지 이 스냅샷으로는 구분되지 않는다")}
    row = rows[0]
    if _as_int(row.get("thread_id")) != thread_id or _as_int(row.get("processlist_id")) != processlist_id:
        return {"identity_state": "IDENTITY_COMPOSITE_MISMATCH", "confirmed": False,
                "note": "서버가 돌려준 identity 가 요청값과 다르다 — 결과를 쓰지 않는다"}
    for field, expected in (("user", expected_user), ("host", expected_host)):
        if not expected:
            continue
        actual = row.get(field)
        if actual is None:
            return {"identity_state": "IDENTITY_ATTRIBUTE_UNKNOWN", "confirmed": False,
                    "note": "%s 가 서버에서 NULL — 기대값과 대조할 수 없다(미계측/백그라운드 스레드)" % field}
        if str(actual) != str(expected):
            return {"identity_state": "IDENTITY_ATTRIBUTE_MISMATCH", "confirmed": False,
                    "note": "%s 불일치 — 번호 재사용된 다른 세션일 수 있어 결과를 쓰지 않는다" % field}
    return {"identity_state": "IDENTITY_CONFIRMED_COMPOSITE", "confirmed": True,
            "note": ("(THREAD_ID, PROCESSLIST_ID) 동시 일치. THREAD_ID 는 서버 생애 내에서 "
                     "재사용되지 않지만, 이 확인은 조회 시점 한 순간에 대한 것이며 이후 "
                     "세션 종료·재사용을 막지 않는다")}


_SOURCE_OK_STATES = (STATUS_OK, STATUS_NOT_REQUESTED)


def source_axis_failed(source_status: Any) -> bool:
    """축별 수집 실패 판정 — 실패를 '정상 0건' 으로 접지 않기 위한 단일 기준."""
    return str(source_status or "").upper() not in _SOURCE_OK_STATES


def normalize_target_session_evidence(
    identity_rows: Optional[Iterable[Dict[str, Any]]],
    transaction_rows: Optional[Iterable[Dict[str, Any]]],
    variable_rows: Optional[Iterable[Dict[str, Any]]],
    lock_rows: Optional[Iterable[Dict[str, Any]]],
    thread_id: int,
    processlist_id: int,
    expected_user: str = "",
    expected_host: str = "",
    lock_waits_requested: bool = False,
    variables_source_status: str = STATUS_OK,
    lock_waits_source_status: str = STATUS_OK,
    variables_error_type: str = "",
    lock_waits_error_type: str = "",
) -> Dict[str, Any]:
    """지정 세션 증거를 합성 identity 판정과 함께 정규화한다.

    닫는 공백: MY-TS-002-A01/A02(가해 트랜잭션 보유량·경과), MY-TS-006-A02
    (세션 autocommit), MY-TS-002-A03 부분(대상 한정 락 쌍·INDEX_NAME).
    조치 근거가 아니다 — 세션 종료 여부는 사람이 결정한다.
    """
    variables_failed = source_axis_failed(variables_source_status)
    locks_failed = source_axis_failed(lock_waits_source_status)
    source_axes = {
        "session_variables_source_status": str(variables_source_status or STATUS_OK).upper(),
        "session_variables_unavailable": variables_failed,
        "session_variables_error_type": str(variables_error_type or ""),
        "lock_waits_source_status": str(lock_waits_source_status or STATUS_OK).upper(),
        "lock_waits_unavailable": locks_failed,
        "lock_waits_error_type": str(lock_waits_error_type or ""),
    }

    rows = [r for r in list(identity_rows or []) if isinstance(r, dict)]
    identity = _identity_verdict(rows, thread_id, processlist_id, expected_user, expected_host)
    if not identity["confirmed"]:
        early = {"status": STATUS_NOT_OBSERVED, "identity": identity, "session": None,
                 "transaction": None, "session_variables": {}, "lock_waits": [],
                 "lock_waits_requested": bool(lock_waits_requested),
                 "rollback_cost_estimate": None, "auto_action_eligible": False,
                 "note": "identity 미확인 — 어떤 세션 지목도 하지 않는다"}
        early.update(source_axes)
        return early

    row = rows[0]
    event_id = row.get("current_statement_event_id")
    end_id = row.get("current_statement_end_event_id")
    valid_event = isinstance(event_id, int) and not isinstance(event_id, bool) and event_id > 0
    valid_end = isinstance(end_id, int) and not isinstance(end_id, bool) and end_id >= event_id if valid_event else False
    if valid_event and "current_statement_end_event_id" in row and end_id is None:
        statement_phase = "IN_PROGRESS"
    elif valid_event and valid_end:
        statement_phase = "LAST_COMPLETED"
    elif event_id is None and row.get("current_statement_digest") is None:
        statement_phase = "NOT_OBSERVED"
    else:
        statement_phase = "UNKNOWN"
    in_progress = statement_phase == "IN_PROGRESS"
    session = {
        "thread_id": _as_int(row.get("thread_id")),
        "processlist_id": _as_int(row.get("processlist_id")),
        "user": row.get("user"), "host": row.get("host"), "db": row.get("db"),
        "command": row.get("command"), "state": row.get("state"),
        "seconds_in_state": _as_int(row.get("seconds_in_state")),
        "instrumented": row.get("instrumented"),
        "thread_type": row.get("thread_type"),
        "current_statement_digest": row.get("current_statement_digest") if in_progress else None,
        "current_schema": row.get("current_schema") if in_progress else None,
        "current_statement_elapsed_ms": _picoseconds_to_ms(row.get("current_timer_wait_ps")) if in_progress else None,
        "statement_phase": statement_phase,
        "statement_event_id": event_id if valid_event else None,
        "statement_end_event_id": end_id if valid_end else None,
        "observed_statement_digest": row.get("current_statement_digest"),
        "observed_statement_schema": row.get("current_schema"),
        "observed_statement_duration_ms": _picoseconds_to_ms(row.get("current_timer_wait_ps")),
        "statement_phase_note": ("events_statements_current retains the latest completed event. "
                                 "Only an observed EVENT_ID with a collected NULL END_EVENT_ID "
                                 "is in-progress; missing phase fields never imply current execution. "
                                 "This is a point-in-time observation, not transaction attribution."),
        "current_statement_nesting_level": _as_int(row.get("current_statement_nesting_level")),
        "current_statement_depth_policy": "TOP_LEVEL_ONLY",
        "current_statement_depth_note": ("현재 문장 축은 최상위 문장 1건만 본다. 프로시저/"
                                         "트리거 내부의 중첩 하위 문장은 여기에 나타나지 "
                                         "않으며, 그 부재가 '실행 중 문장 없음' 은 아니다"),
        "observed_at": row.get("observed_at"),
        "sql_text_included": False,
    }

    trx_rows = [r for r in list(transaction_rows or []) if isinstance(r, dict)]
    transaction = None
    rollback = None
    if len(trx_rows) > 1:
        transaction = {"status": STATUS_PARTIAL,
                       "note": "같은 세션에 trx 행이 2건 이상 — 해석하지 않는다"}
    elif trx_rows:
        t = trx_rows[0]
        transaction = {
            "status": STATUS_OK,
            "trx_id": t.get("trx_id"), "trx_state": t.get("trx_state"),
            "trx_started": t.get("trx_started"),
            "elapsed_seconds": _as_int(t.get("trx_elapsed_seconds")),
            "rows_modified": _as_int(t.get("trx_rows_modified")),
            "rows_locked": _as_int(t.get("trx_rows_locked")),
            "tables_locked": _as_int(t.get("trx_tables_locked")),
            "lock_structs": _as_int(t.get("trx_lock_structs")),
            "weight": _as_int(t.get("trx_weight")),
            "isolation_level": t.get("trx_isolation_level"),
            "observed_at": t.get("observed_at"),
            "session_time_zone": t.get("session_time_zone"),
            "global_time_zone": t.get("global_time_zone"),
            "elapsed_basis": ("TIMESTAMPDIFF(SECOND, trx_started, NOW()) — 이 질의의 "
                              "observed_at 기준이고 서버 세션 time_zone 해석을 따른다. "
                              "identity 축과는 별 호출이므로 두 observed_at 으로 표본을 "
                              "정렬해야 한다"),
            "query_text_included": False,
        }
        rollback = {
            "rows_modified": transaction["rows_modified"],
            "elapsed_seconds": transaction["elapsed_seconds"],
            "measured_at": t.get("observed_at"),
            "basis": "innodb_trx.trx_rows_modified + 경과 시간 — 되돌릴 행 수의 관측값",
            "limitation": ("롤백 소요 시간은 행 수에 선형이 아니다(undo 체인·인덱스 수·"
                           "버퍼풀 적중률에 좌우). 이 값은 비용의 하한 근거이며 소요 시간 "
                           "예측이 아니다. 업무상 중단 가능 여부는 관측되지 않는다"),
            "auto_action_eligible": False,
        }
    else:
        transaction = {"status": STATUS_NOT_OBSERVED,
                       "note": ("innodb_trx 에 행이 없다 = '활성 InnoDB 트랜잭션 없음' "
                                "이며 '세션이 유휴' 라는 뜻은 아니다")}

    variables: Dict[str, Any] = {}
    for item in list(variable_rows or []):
        if isinstance(item, dict) and item.get("variable_name"):
            variables[str(item["variable_name"])] = item.get("variable_value")
    missing_vars = [name for name in SESSION_VARIABLE_WHITELIST if name not in variables]
    autocommit = variables.get("autocommit")

    locks = [r for r in list(lock_rows or []) if isinstance(r, dict)]
    lock_truncated = len(locks) > TARGET_LOCK_WAIT_REPORT_LIMIT
    locks = locks[:TARGET_LOCK_WAIT_REPORT_LIMIT]

    if variables_failed:
        autocommit_note = ("variables_by_thread 조회 자체가 실패했다(%s) — autocommit 결측은 "
                           "미수집이며 'autocommit=ON' 이 아니다"
                           % source_axes["session_variables_source_status"])
        missing_reason = "QUERY_FAILED"
    elif autocommit is None:
        autocommit_note = ("autocommit 결측은 variables_by_thread 권한/계측 미비이며 "
                           "'autocommit=ON' 이 아니다")
        missing_reason = "ROW_ABSENT"
    else:
        autocommit_note = "세션 autocommit 관측값 — 애플리케이션 드라이버 설정의 결과다"
        missing_reason = "ROW_ABSENT" if missing_vars else ""

    if locks_failed:
        lock_note = ("락 쌍 조회가 실패했다(%s) — lock_waits 의 빈 목록은 '락 0건' 이 아니라 "
                     "미수집이며 대기 없음으로 읽으면 안 된다"
                     % source_axes["lock_waits_source_status"])
    elif not lock_waits_requested:
        lock_note = ("include_lock_waits=False — 조회하지 않았다. 빈 목록은 '락 0건' 이 "
                     "아니다")
    elif locks:
        lock_note = "대상 세션이 등장한 락 대기 쌍 관측값"
    else:
        lock_note = ("조회 성공·행 0건 — 이 시점에 해당 세션의 락 대기 쌍이 관측되지 "
                     "않았다")

    status = STATUS_OK
    if (missing_vars or transaction.get("status") in (STATUS_PARTIAL, STATUS_NOT_OBSERVED)
            or lock_truncated or variables_failed or locks_failed):
        status = STATUS_PARTIAL
    result = {
        "status": status,
        "identity": identity,
        "session": session,
        "transaction": transaction,
        "session_variables": variables,
        "session_variables_missing": missing_vars,
        "session_variables_missing_reason": missing_reason,
        "autocommit": autocommit,
        "autocommit_note": autocommit_note,
        "lock_waits": locks,
        "lock_waits_requested": bool(lock_waits_requested),
        "lock_waits_truncated": lock_truncated,
        "lock_waits_report_limit": TARGET_LOCK_WAIT_REPORT_LIMIT,
        "lock_waits_note": lock_note,
        "rollback_cost_estimate": rollback,
        "sample_alignment": {
            "identity_observed_at": session.get("observed_at"),
            "transaction_observed_at": (transaction.get("observed_at")
                                        if isinstance(transaction, dict) else None),
            "session_time_zone": (transaction.get("session_time_zone")
                                  if isinstance(transaction, dict) else None),
            "global_time_zone": (transaction.get("global_time_zone")
                                 if isinstance(transaction, dict) else None),
            "note": ("축마다 별 질의이므로 동일 시점이 아니다. 경과·보유량 비교는 각 축의 "
                     "observed_at 으로 정렬한 뒤 해석해야 하며, 시간대 문자열이 SYSTEM 이면 "
                     "서버 호스트 설정에 의존한다"),
        },
        "sql_text_included": False,
        "auto_action_eligible": False,
        "note": ("한 시점 스냅샷이다. 이 세션이 '원인' 이라는 증명이 아니고, 종료·커밋 "
                 "유도는 별도 조치 승인이 필요하다"),
    }
    result.update(source_axes)
    return result


# [F6] SCHEMA_NAME IS NULL(기본 스키마 없이 실행된 문장) 을 "명시 입력" 으로 지목하는
# 예약 토큰. 승인 인자에 그대로 기록되므로 의도가 문자열로 드러난다. 빈 문자열은
# "미지정" 으로 남겨 거부한다 — 생략과 NULL 지정이 같은 값이면 승인 범위가 모호해진다.
# 이 토큰은 validate_scope_identifier 의 ^[A-Za-z0-9_$]{1,64}$ 를 통과할 수 없어
# 실제 스키마 이름과 충돌하지 않는다.
_NULL_SCHEMA_MARKER = "(NULL)"
NULL_SCHEMA_TOKEN = _NULL_SCHEMA_MARKER


def build_target_statement_digest_query() -> str:
    """알려진 (schema, digest) 한 건의 실행특성 전체 조회 SQL.

    파라미터 순서: (schema_name:str, schema_name:str, schema_name:str, digest:str)
    DIGEST_TEXT(정규화 원문)는 선택하지 않는다 — 원문 축은 기존 TopN/슬로우로그
    경로를 재사용하고 이 도구는 원문을 추가로 수집·보존하지 않는다.

    [F6] 기본 스키마 없이 실행된 문장의 digest 는 SCHEMA_NAME IS NULL 이고 "=" 비교로는
    절대 매칭되지 않는다(SQL NULL 의미론). 그 상태를 "그 digest 없음" 으로 보고하면
    0 과 미수집을 섞는 것이므로, 예약 토큰 NULL_SCHEMA_TOKEN 을 명시 입력으로 받아
    실제로 주소지정한다. 두 분기는 SQL 에서 상호배타이며(토큰일 때만 IS NULL, 아닐
    때만 이름 비교) 토큰과 같은 이름의 스키마가 있어도 섞이지 않는다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    SCHEMA_NAME AS schema_name,\n"
        "    DIGEST AS digest,\n"
        "    COUNT_STAR AS exec_count,\n"
        "    SUM_TIMER_WAIT AS sum_timer_wait_ps,\n"
        "    MAX_TIMER_WAIT AS max_timer_wait_ps,\n"
        "    SUM_ROWS_SENT AS rows_sent,\n"
        "    SUM_ROWS_EXAMINED AS rows_examined,\n"
        "    SUM_ROWS_AFFECTED AS rows_affected,\n"
        "    SUM_SORT_SCAN AS sort_scan,\n"
        "    SUM_SORT_RANGE AS sort_range,\n"
        "    SUM_SORT_ROWS AS sort_rows,\n"
        "    SUM_SORT_MERGE_PASSES AS sort_merge_passes,\n"
        "    SUM_CREATED_TMP_TABLES AS tmp_tables,\n"
        "    SUM_CREATED_TMP_DISK_TABLES AS tmp_disk_tables,\n"
        "    SUM_SELECT_SCAN AS select_scan,\n"
        "    SUM_SELECT_FULL_JOIN AS select_full_join,\n"
        "    SUM_SELECT_RANGE AS select_range,\n"
        "    SUM_NO_INDEX_USED AS no_index_used,\n"
        "    SUM_NO_GOOD_INDEX_USED AS no_good_index_used,\n"
        "    SUM_LOCK_TIME AS sum_lock_time_ps,\n"
        "    SUM_ERRORS AS errors,\n"
        "    SUM_WARNINGS AS warnings,\n"
        "    FIRST_SEEN AS first_seen,\n"
        "    LAST_SEEN AS last_seen,\n"
        "    NOW(6) AS observed_at\n"
        "FROM performance_schema.events_statements_summary_by_digest\n"
        "WHERE ((%s = '{null_token}' AND SCHEMA_NAME IS NULL)\n"
        "       OR (%s <> '{null_token}' AND SCHEMA_NAME = %s))\n"
        "  AND DIGEST = %s\n"
        "LIMIT 2",
        timeout=TARGET_TIMEOUT_MS, null_token=NULL_SCHEMA_TOKEN)


def normalize_target_statement_evidence(
    rows: Optional[Iterable[Dict[str, Any]]],
    schema_name: str,
    digest: str,
    histogram: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """알려진 digest 한 건의 실행특성을 정규화하고 정렬/결과집합 원인을 분리한다.

    닫는 공백: MY-TS-024-A01(정렬 vs 결과집합 크기), MY-TS-011-A02 보조.
    TopN 재사용 반증은 모듈 상단 주석 참조 — 여기서 추가되는 축은 "상위 N 밖의
    지정 digest 지목" 과 SUM_SORT_SCAN/RANGE/ROWS, SUM_CREATED_TMP_TABLES 다.
    """
    data = [r for r in list(rows or []) if isinstance(r, dict)]
    null_schema_requested = (schema_name == NULL_SCHEMA_TOKEN)
    scope = {
        "schema_scope": "NULL_SCHEMA_EXPLICIT" if null_schema_requested else "NAMED_SCHEMA",
        "requested_schema_name": schema_name,
        "null_schema_addressing": ("schema_name=%r 만 SCHEMA_NAME IS NULL(기본 스키마 없이 "
                                   "실행된 문장)을 지목한다. 미지정(빈 문자열)은 거부되며, "
                                   "'=' 비교로 매칭되지 않는 행을 '없음' 으로 접지 않기 "
                                   "위한 명시 입력 규약이다" % NULL_SCHEMA_TOKEN),
    }
    if len(data) > 1:
        out = {"status": STATUS_ERROR, "digest_identity": "AMBIGUOUS_MULTIPLE_ROWS",
               "statement": None, "auto_action_eligible": False,
               "note": "같은 (SCHEMA_NAME, DIGEST) 로 2행 이상 — 해석하지 않는다"}
        out.update(scope)
        return out
    if not data:
        out = {"status": STATUS_NOT_OBSERVED, "digest_identity": "NOT_FOUND",
               "statement": None, "auto_action_eligible": False,
               "note": ("지정 digest 가 현재 요약 테이블에 없다. 통계 리셋/재시작/"
                        "digest 축출 모두 가능하며 '실행되지 않았다' 는 뜻이 아니다. "
                        + ("NULL 스키마(기본 스키마 없음)로 조회한 결과다"
                           if null_schema_requested else
                           "그 digest 가 기본 스키마 없이 실행된 것이라면 SCHEMA_NAME 은 "
                           "NULL 이므로 이 이름으로는 매칭되지 않는다 — schema_name=%r "
                           "으로 다시 지목해야 하며 이 결과를 'digest 없음' 으로 "
                           "읽으면 안 된다" % NULL_SCHEMA_TOKEN))}
        out.update(scope)
        return out
    row = data[0]
    row_schema = row.get("schema_name")
    schema_matches = (row_schema is None if null_schema_requested
                      else str(row_schema) == str(schema_name))
    if not schema_matches or str(row.get("digest")) != str(digest):
        out = {"status": STATUS_ERROR, "digest_identity": "IDENTITY_MISMATCH",
               "statement": None, "auto_action_eligible": False,
               "note": "서버가 돌려준 (schema, digest) 가 요청값과 다르다 — 결과를 쓰지 않는다"}
        out.update(scope)
        return out

    exec_count = _as_int(row.get("exec_count")) or 0
    rows_sent = _as_int(row.get("rows_sent"))
    rows_examined = _as_int(row.get("rows_examined"))
    sort_scan = _as_int(row.get("sort_scan"))
    sort_range = _as_int(row.get("sort_range"))
    sort_rows = _as_int(row.get("sort_rows"))
    merge_passes = _as_int(row.get("sort_merge_passes"))
    tmp_tables = _as_int(row.get("tmp_tables"))
    tmp_disk = _as_int(row.get("tmp_disk_tables"))

    def _per_call(value):
        if value is None or exec_count <= 0:
            return None
        return round(value / exec_count, 3)

    sort_calls = None
    if sort_scan is not None and sort_range is not None:
        sort_calls = sort_scan + sort_range
    sort_share = None
    if sort_calls is not None and exec_count > 0:
        sort_share = round(min(sort_calls / exec_count, 1.0), 4)

    if sort_calls is None or tmp_disk is None:
        cause = "UNDETERMINED_MISSING_COUNTERS"
    elif sort_calls == 0 and tmp_disk == 0:
        cause = "NEITHER_SORT_NOR_DISK_TMP_OBSERVED"
    elif (merge_passes or 0) > 0 or (sort_calls > 0 and tmp_disk == 0):
        cause = "SORT_DOMINANT_CANDIDATE"
    elif tmp_disk > 0 and sort_calls == 0:
        cause = "DISK_TMP_TABLE_DOMINANT_CANDIDATE"
    else:
        cause = "SORT_AND_DISK_TMP_BOTH_PRESENT"

    statement = {
        "schema_name": row.get("schema_name"), "digest": row.get("digest"),
        "exec_count": exec_count,
        "total_latency_ms": _picoseconds_to_ms(row.get("sum_timer_wait_ps")),
        "max_latency_ms": _picoseconds_to_ms(row.get("max_timer_wait_ps")),
        "lock_time_ms": _picoseconds_to_ms(row.get("sum_lock_time_ps")),
        "rows_sent": rows_sent, "rows_examined": rows_examined,
        "rows_affected": _as_int(row.get("rows_affected")),
        "rows_examined_per_call": _per_call(rows_examined),
        "rows_sent_per_call": _per_call(rows_sent),
        "examine_to_return_ratio": (round(rows_examined / rows_sent, 3)
                                    if rows_examined is not None and rows_sent else None),
        "sort_scan": sort_scan, "sort_range": sort_range, "sort_rows": sort_rows,
        "sort_merge_passes": merge_passes,
        "sort_rows_per_call": _per_call(sort_rows),
        "tmp_tables": tmp_tables, "tmp_disk_tables": tmp_disk,
        "select_scan": _as_int(row.get("select_scan")),
        "select_full_join": _as_int(row.get("select_full_join")),
        "select_range": _as_int(row.get("select_range")),
        "no_index_used": _as_int(row.get("no_index_used")),
        "no_good_index_used": _as_int(row.get("no_good_index_used")),
        "errors": _as_int(row.get("errors")), "warnings": _as_int(row.get("warnings")),
        "first_seen": row.get("first_seen"), "last_seen": row.get("last_seen"),
        "observed_at": row.get("observed_at"),
        "digest_text_included": False,
    }
    return {
        "status": STATUS_OK,
        "digest_identity": "CONFIRMED_EXACT",
        "schema_scope": scope["schema_scope"],
        "null_schema_addressing": scope["null_schema_addressing"],
        "statement": statement,
        "sort_call_share": sort_share,
        "overhead_cause_candidate": cause,
        "histogram": histogram,
        "cumulative_only": True,
        "auto_action_eligible": False,
        "note": ("모든 SUM_* 은 서버 기동(또는 통계 리셋) 이후 누적이다. 최근 구간의 "
                 "악화 여부는 두 시점 비교가 필요하며 이 한 번의 조회로는 판정되지 않는다. "
                 "인덱스 추가·쿼리 재작성은 별도 조치 승인 사항이다"),
        "topn_reuse_disproof": ("get_top_queries 는 ORDER BY 고정 상위 N 만 반환하고 digest "
                                "파라미터가 없어 지정 digest 를 지목할 수 없으며, "
                                "SUM_SORT_SCAN/SUM_SORT_RANGE/SUM_SORT_ROWS/"
                                "SUM_CREATED_TMP_TABLES 를 응답에 포함하지 않는다"),
    }


def build_instrumentation_consumer_query() -> str:
    """setup_consumers 전건 조회 SQL(서버 고정 소량)."""
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    NAME AS name, ENABLED AS enabled\n"
        "FROM performance_schema.setup_consumers\n"
        "ORDER BY NAME\n"
        "LIMIT {limit}",
        timeout=TARGET_TIMEOUT_MS, limit=CONSUMER_FETCH_LIMIT)


def build_instrumentation_prefix_query() -> str:
    """setup_instruments 를 접두(상위 2단계) 단위로 집계하는 조회 SQL."""
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    SUBSTRING_INDEX(NAME, '/', 2) AS prefix,\n"
        "    COUNT(*) AS total,\n"
        "    SUM(ENABLED = 'YES') AS enabled_count,\n"
        "    SUM(TIMED = 'YES') AS timed_count\n"
        "FROM performance_schema.setup_instruments\n"
        "GROUP BY prefix\n"
        "ORDER BY (COUNT(*) - SUM(ENABLED = 'YES')) DESC, prefix\n"
        "LIMIT {limit}",
        timeout=TARGET_TIMEOUT_MS, limit=INSTRUMENT_PREFIX_FETCH_LIMIT)


def build_diagnostic_variable_query() -> str:
    """진단 판정에 필요한 전역 변수 화이트리스트 조회 SQL(고정 상수)."""
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    VARIABLE_NAME AS variable_name,\n"
        "    VARIABLE_VALUE AS variable_value\n"
        "FROM performance_schema.global_variables\n"
        "WHERE VARIABLE_NAME IN ({names})\n"
        "ORDER BY VARIABLE_NAME",
        timeout=TARGET_TIMEOUT_MS,
        names=_quoted_in_list(DIAGNOSTIC_VARIABLE_WHITELIST))


_WAIT_PREFIXES = ("wait/synch", "wait/io", "wait/lock")


def normalize_instrumentation_coverage(
    consumer_rows: Optional[Iterable[Dict[str, Any]]],
    prefix_rows: Optional[Iterable[Dict[str, Any]]],
    variable_rows: Optional[Iterable[Dict[str, Any]]],
    prefixes_requested: bool = True,
    prefixes_source_status: str = STATUS_OK,
    variables_source_status: str = STATUS_OK,
    prefixes_error_type: str = "",
    variables_error_type: str = "",
) -> Dict[str, Any]:
    """consumer/instrument/변수 상태를 '결측 사유' 로 환산한다.

    닫는 공백: MY-TS-010-A01, MY-TS-026-A01, MY-TS-027-A01, MY-TS-005-A02,
    MY-TS-012-A01 및 MY-TS-020-A01/MY-TS-009-A01/MY-TS-001-A03 의 변수 축.
    목적은 "0 인가 미수집인가" 를 수집 단계에서 가르는 것이며 설정 변경 권고가
    아니다(활성화는 별도 변경 승인).
    """
    consumers: Dict[str, bool] = {}
    consumer_unknown: List[str] = []
    raw_consumers = [r for r in list(consumer_rows or []) if isinstance(r, dict)]
    consumers_truncated = len(raw_consumers) > CONSUMER_REPORT_LIMIT
    for row in raw_consumers[:CONSUMER_REPORT_LIMIT]:
        name = row.get("name")
        if not name:
            continue
        value = str(row.get("enabled") or "").upper()
        if value in ("YES", "NO"):
            consumers[str(name)] = value == "YES"
        else:
            consumer_unknown.append(str(name))

    prefixes: List[Dict[str, Any]] = []
    raw_prefixes = [r for r in list(prefix_rows or []) if isinstance(r, dict)]
    prefixes_truncated = len(raw_prefixes) > INSTRUMENT_PREFIX_REPORT_LIMIT
    for row in raw_prefixes[:INSTRUMENT_PREFIX_REPORT_LIMIT]:
        total = _as_int(row.get("total"))
        enabled = _as_int(row.get("enabled_count"))
        timed = _as_int(row.get("timed_count"))
        disabled_ratio = None
        if total and enabled is not None and total > 0:
            disabled_ratio = round((total - enabled) / total, 4)
        prefixes.append({"prefix": row.get("prefix"), "total": total,
                         "enabled_count": enabled, "timed_count": timed,
                         "disabled_ratio": disabled_ratio})

    variables: Dict[str, Any] = {}
    for row in list(variable_rows or []):
        if isinstance(row, dict) and row.get("variable_name"):
            variables[str(row["variable_name"])] = row.get("variable_value")
    missing_vars = [name for name in DIAGNOSTIC_VARIABLE_WHITELIST if name not in variables]

    def _consumer(name: str) -> Optional[bool]:
        return consumers.get(name)

    wait_prefix_states = {
        entry["prefix"]: entry for entry in prefixes
        if entry.get("prefix") and str(entry["prefix"]).startswith(_WAIT_PREFIXES)
    }
    statements_digest = _consumer("statements_digest")
    waits_current = _consumer("events_waits_current")
    global_instr = _consumer("global_instrumentation")

    def _axis(enabled: Optional[bool], label: str) -> Dict[str, Any]:
        if enabled is None:
            return {"state": "UNKNOWN", "trustworthy": False,
                    "reason": "%s consumer 상태를 확인하지 못했다 — 0 을 '문제 없음' 으로 읽지 말 것" % label}
        if global_instr is False:
            return {"state": "DISABLED_GLOBAL", "trustworthy": False,
                    "reason": "global_instrumentation 이 OFF — 하위 consumer 설정과 무관하게 전 축 결측"}
        if enabled:
            return {"state": "ENABLED", "trustworthy": True,
                    "reason": "%s consumer ON — 값 0 은 '관측된 0' 으로 해석 가능" % label}
        return {"state": "DISABLED", "trustworthy": False,
                "reason": "%s consumer OFF — 해당 축의 0/빈 결과는 결측이다" % label}

    prefixes_failed = source_axis_failed(prefixes_source_status)
    variables_failed = source_axis_failed(variables_source_status)
    slow_log = str(variables.get("slow_query_log") or "").upper()
    slow_state = ("UNKNOWN" if variables_failed or "slow_query_log" in missing_vars
                  else "ON" if slow_log in ("ON", "1") else "OFF")
    if prefixes_failed:
        prefix_note = ("setup_instruments 집계 조회가 실패했다(%s) — 빈 접두 목록은 "
                       "'계측 정상' 이 아니라 미수집이다"
                       % str(prefixes_source_status or "").upper())
    elif not prefixes_requested:
        prefix_note = "include_instrument_prefixes=False — 접두 집계를 조회하지 않았다"
    elif prefixes:
        prefix_note = "setup_instruments 접두 집계 관측값"
    else:
        prefix_note = "조회 성공·행 0건 — setup_instruments 가 비어 있다(비정상 신호)"
    status = STATUS_OK
    if (missing_vars or consumer_unknown or consumers_truncated or prefixes_truncated
            or not consumers or (prefixes_requested and not prefixes)
            or prefixes_failed or variables_failed):
        status = STATUS_PARTIAL
    return {
        "status": status,
        "consumers": consumers,
        "consumers_unknown_value": consumer_unknown,
        "consumers_truncated": consumers_truncated,
        "instrument_prefixes": prefixes,
        "instrument_prefixes_requested": bool(prefixes_requested),
        "instrument_prefixes_truncated": prefixes_truncated,
        "instrument_prefix_report_limit": INSTRUMENT_PREFIX_REPORT_LIMIT,
        "instrument_prefixes_source_status": str(prefixes_source_status or STATUS_OK).upper(),
        "instrument_prefixes_unavailable": prefixes_failed,
        "instrument_prefixes_error_type": str(prefixes_error_type or ""),
        "instrument_prefixes_note": prefix_note,
        "wait_prefix_states": wait_prefix_states,
        "diagnostic_variables": variables,
        "diagnostic_variables_missing": missing_vars,
        "diagnostic_variables_source_status": str(variables_source_status or STATUS_OK).upper(),
        "diagnostic_variables_unavailable": variables_failed,
        "diagnostic_variables_error_type": str(variables_error_type or ""),
        "diagnostic_variables_missing_reason": ("QUERY_FAILED" if variables_failed
                                                else "ROW_ABSENT" if missing_vars else ""),
        "axis_trust": {
            "statement_digest": _axis(statements_digest, "statements_digest"),
            "wait_events_current": _axis(waits_current, "events_waits_current"),
        },
        "slow_query_log_state": slow_state,
        "slow_query_log_note": ("변수 조회가 실패해 slow_query_log 상태가 불명이다 — "
                                "OFF 로 단정하지 않는다" if variables_failed else
                                "slow_query_log=OFF 이면 슬로우 로그 원문 부재는 "
                                "'느린 쿼리 없음' 이 아니다" if slow_state != "ON" else
                                "slow_query_log=ON — 로그 경로 조회가 유효하다"),
        "change_recommendation_allowed": False,
        "auto_action_eligible": False,
        "note": ("이 결과는 '무엇을 믿을 수 있는지' 의 메타 증거다. consumer/instrument "
                 "활성화는 오버헤드를 늘리는 설정 변경이며 별도 승인 사항이다"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# 계정(USER) 축 누적 write 스냅샷 — 수집 공백 보완 (MY-TS-016 계열)
#
# 왜 필요한가
#   어떤 로그인 계정이 완료된 DML 문장 수와 영향 행 수를 얼마나 누적했는지를
#   돌려주는 읽기 경로가 기존 수집에 없다. 기본/확장 mysqld_exporter 는 계정
#   차원을 내보내지 않고(userstats 는 Percona 전용), CloudWatch/Performance
#   Insights 에도 사용자 차원 카운터가 없으며, 기존 Custom 지표는 연결 수
#   (mysql_rt_connections_by_user_host) 또는 tmp table 기준 상위 10건
#   (mysql_std_statement_attrib_by_user) 만 본다 — 둘 다 "쓰기량" 이 아니다.
#   digest 축은 여러 계정이 공유하는 digest 를 계정에 귀속시킬 수 없다.
#
# 공식 근거 (MySQL 8.0 Reference Manual, 2026-10-26 직접 확인)
#   - performance-schema-statement-summary-tables.html:
#     events_statements_summary_by_account_by_event_name 은 (USER, HOST,
#     EVENT_NAME) 으로 집계하며 COUNT_STAR / SUM_ROWS_AFFECTED / SUM_ERRORS 를
#     제공한다. 값은 서버 기동(또는 P_S 통계 초기화) 이후 **누적**이다.
#   - performance-schema-accounts-table.html:
#     performance_schema_accounts_size = 0 이면 계정 단위 통계가 비활성이고,
#     USER/HOST 가 NULL 인 행은 **내부 스레드 또는 인증에 실패한 세션**이다.
#     (overflow 버킷이 아니며 digest 축의 NULL catchall 과도 다른 의미다.)
#   - performance-schema-status-monitoring.html(29.7):
#     Performance_schema_accounts_lost 는 계정 테이블이 가득 차 계정 단위
#     통계를 만들지 못한 횟수다. > 0 이면 집계가 불완전하다.
#   - performance-schema-instrument-naming.html:
#     statement/sql/<sql command> 는 SQL 문장별, statement/com/<COM_xxx> 는
#     명령별 instrument 이고 statement/abstract/* 는 분류 전 임시 instrument 다.
#     공식 문서는 statement/sql/* 전체 목록을 열거하지 않는다 — 그래서 아래
#     허용목록은 "고정 목록 + 미분류 후보 공시" 두 축으로만 정당화한다.
#
# 이 블록이 하지 않는 것(설계상 금지)
#   - rate(초당 쓰기량) 산출: 누적값 2표본 차분 계약은 별도 pure helper 로
#     남긴다. 기존 histogram 쌍 소비자(summarize_latency_window_from_snapshots /
#     compare_histogram_window)는 raw_buckets·bucket_number·BUCKET_TIMER_HIGH 와
#     scope GLOBAL|DIGEST 를 요구하므로 계정 카운터에 재사용할 수 없다.
#   - HOST 전문·SQL 원문 노출: HOST 는 조회하지 않고 USER 축으로만 집계한다.
#   - 배치/애플리케이션 책임 귀속, 자동조치, 설정 변경 권고.
# ─────────────────────────────────────────────────────────────────────────────

ACCOUNT_WRITE_REPORT_LIMIT = 10
ACCOUNT_WRITE_LIMIT_HARD_CAP = 10
ACCOUNT_WRITE_FETCH_LIMIT = ACCOUNT_WRITE_REPORT_LIMIT + 1
ACCOUNT_WRITE_TIMEOUT_MS = 5000
_ACCOUNT_WRITE_NULL_USER_MARKER = "(NULL USER)"
ACCOUNT_WRITE_NULL_USER_TOKEN = _ACCOUNT_WRITE_NULL_USER_MARKER
ACCOUNT_WRITE_NULL_USER_MEANING = (
    "USER 가 NULL 인 집계 행 — 공식 문서 기준 내부 스레드 또는 인증 실패 세션이다. "
    "overflow 버킷이 아니며 digest 축의 NULL catchall 과도 다르다")
ACCOUNT_WRITE_INSTRUMENT_ROW_LIMIT = 400
ACCOUNT_WRITE_UNCLASSIFIED_REPORT_LIMIT = 20

#: 집계에 포함하는 완료 DML 문장 instrument(고정 허용목록).
ACCOUNT_WRITE_INCLUDED_EVENTS: Tuple[str, ...] = (
    "statement/sql/insert",
    "statement/sql/insert_select",
    "statement/sql/update",
    "statement/sql/update_multi",
    "statement/sql/delete",
    "statement/sql/delete_multi",
    "statement/sql/replace",
    "statement/sql/replace_select",
    "statement/sql/load",
)

#: 쓰기처럼 보이지만 제외하는 instrument 와 그 사유. 제외량은 숨기지 않고
#: 별도 집계로 공시한다(은폐 금지). 명칭은 공식 명명 규칙에서 유도한 후보이며
#: 서버에 존재하지 않는 이름은 매칭되지 않고 사라진다.
ACCOUNT_WRITE_EXCLUDED_EVENTS: Dict[str, str] = {
    "statement/sql/truncate": (
        "TRUNCATE TABLE 은 DDL 성격이고 SUM_ROWS_AFFECTED 가 삭제 행 수를 의미하지 "
        "않는다 — 쓰기 행 수에 섞으면 과대 집계된다"),
    "statement/sql/prepare": (
        "prepare 단계는 실행이 아니다 — 실행 문장과 함께 세면 이중 계상된다"),
    "statement/sql/execute_sql": (
        "SQL 구문 prepared statement 의 EXECUTE 래퍼 — 내부 DML 문장과 이중 계상 위험"),
    "statement/com/Prepare": (
        "COM_STMT_PREPARE 래퍼 — 실행이 아니며 이중 계상 위험"),
    "statement/com/Execute": (
        "COM_STMT_EXECUTE 래퍼 — 바이너리 프로토콜 실행 경로가 DML instrument 와 "
        "함께 계수될 수 있어 제외한다"),
    "statement/com/Query": (
        "COM_QUERY 래퍼 — 모든 텍스트 프로토콜 문장을 포함하므로 쓰기 집계가 아니다"),
}

#: 미분류 쓰기 후보 탐지용(허용/제외 어디에도 없는 instrument 발견 → 공시).
_ACCOUNT_WRITE_CANDIDATE_RE = re.compile(
    r"(insert|update|delete|replace|load|truncate|merge)", re.IGNORECASE)

_ACCOUNT_WRITE_EVENT_RE = re.compile(r"^statement/[A-Za-z0-9_]+/[A-Za-z0-9_ ]{1,64}$")

ACCOUNT_WRITE_REQUIRED_CONSUMERS: Tuple[str, ...] = (
    "global_instrumentation",
    "thread_instrumentation",
)
ACCOUNT_WRITE_ACCOUNTS_SIZE_VARIABLE = "performance_schema_accounts_size"
ACCOUNT_WRITE_ACCOUNTS_LOST_STATUS = "Performance_schema_accounts_lost"

# performance_schema_accounts_size 는 "설정값" 이고 누적 카운터가 아니다.
# 공식 정의(sql/sys_vars.cc, Sys_pfs_accounts_size):
#   "Maximum number of instrumented user@host accounts. Use 0 to disable,
#    -1 for automated scaling.", VALID_RANGE(-1, 1024*1024),
#   DEFAULT(PFS_AUTOSCALE_VALUE) 이고 PFS_AUTOSCALE_VALUE 는 (-1)
#   (storage/perfschema/pfs_server.h). 따라서 -1 은 손상값이 아니라 기본값이다.
# storage/perfschema/pfs_autosize.cc 의 apply_heuristic 은 m_account_sizing 을
# 양수로 바꾸지 않는다(P_S 비활성 시 0 으로만 내린다) — 즉 자동 크기 조정 상태를
# -1 그대로 돌려줄 수 있다. 카운터용 음수 거부 파서를 이 값에 쓰면 기본 설정
# 서버에서 항상 ACCOUNT_STATS_STATE_UNKNOWN 으로 막히므로 파서를 분리한다.
ACCOUNT_WRITE_ACCOUNTS_SIZE_AUTOSCALE_VALUE = -1
ACCOUNT_WRITE_ACCOUNTS_SIZE_SEMANTICS = (
    "performance_schema_accounts_size 는 계정 테이블 용량 설정이다 — "
    "0 은 계정 단위 통계 비활성, -1 은 자동 크기 조정(기본값), 양수는 최대 계정 수 "
    "상한이다. 누적 카운터가 아니므로 음수 거부 규칙을 적용하지 않는다")
ACCOUNT_WRITE_ACCOUNTS_SIZE_RUNTIME_NOTE = (
    "-1(자동 크기 조정)은 공식 기본값이며 허용 상태로 처리한다. 다만 실제 서버가 "
    "global_variables 에서 -1 을 그대로 돌려주는지는 이 오프라인 구현에서 "
    "런타임 검증하지 않았다(RUNTIME_UNVERIFIED) — 값이 무엇이든 용량 상한을 "
    "단정하지 않고 완전성은 accounts_lost 로만 판정한다")

ACCOUNT_WRITE_LIMIT_SEMANTICS = (
    "LIMIT 은 반환 행 수 상한일 뿐 서버 스캔 범위의 상한이 아니다 — GROUP BY 는 "
    "account x event 요약 행 전체를 집계한 뒤 상위 N 만 돌려준다")

ACCOUNT_WRITE_INTERPRETATION_LIMITS: Tuple[str, ...] = (
    "값은 서버 기동(또는 P_S 통계 초기화) 이후 누적이다 — '최근 구간의 쓰기 상위' 가 아니다",
    "상위 N 계정만 반환한다 — 전체 계정 목록도, 전체 쓰기량의 합도 아니다",
    "USER 축 집계이며 HOST 는 조회하지 않는다 — 같은 계정의 서로 다른 호스트가 합쳐지므로 "
    "특정 애플리케이션·배치 인스턴스·작업 ID 를 식별하지 못한다",
    "특정 배치/애플리케이션의 책임을 귀속시키는 근거가 아니다",
    "SQL 원문·digest 를 수집하지 않는다 — 무엇을 썼는지는 이 결과로 알 수 없다",
    "자동조치·설정 변경 권고·인과 판정의 근거가 아니다(report_only)",
    "performance_schema_accounts_size = -1(자동 크기 조정, 공식 기본값)이면 계정 "
    "테이블의 용량 상한을 알 수 없다 — 수집은 허용하되 완전성은 "
    "Performance_schema_accounts_lost 로만 판정한다",
    "현재 consumer/instrument 활성 상태만 확인한다 — setup_actors 규칙이나 "
    "threads.INSTRUMENTED/HISTORY 로 과거·현재 선택 제외된 스레드가 있었는지는 "
    "검증하지 않으므로, 누락된 쓰기가 없다고 말할 수 없다",
    "계정 생성·삭제 이력과 performance_schema 통계 reset 이력을 검증하지 않는다 — "
    "사라진 계정의 누적분은 이 결과에 없다",
)

ACCOUNT_WRITE_COMPLETE_SET_SCOPE = (
    "complete_account_set 은 '현재 계측된 account x event 요약에서 반환된 행들의 값이 "
    "완전하고 잘리지 않았다' 는 뜻으로만 읽어야 한다 — 모든 계정의 전체 누적 쓰기를 "
    "빠짐없이 봤다는 의미가 아니다")
ACCOUNT_WRITE_HISTORICAL_COVERAGE = "UNKNOWN"
ACCOUNT_WRITE_HISTORICAL_COVERAGE_NOTE = (
    "setup_actors 규칙과 threads.INSTRUMENTED/HISTORY 의 과거·현재 선택 제외, 계정 "
    "생성·삭제, 통계 reset 이력을 확인하지 않았다 — 과거 계측 커버리지는 불명이다")


def _account_write_quoted_events(names: Iterable[str]) -> str:
    """instrument 이름을 SQL 리터럴 목록으로 만든다(형식 미검증 이름은 거부)."""
    quoted: List[str] = []
    for name in names:
        text = "" if name is None else str(name)
        if not _ACCOUNT_WRITE_EVENT_RE.match(text):
            raise ValueError("INVALID_EVENT_NAME")
        quoted.append("'%s'" % text)
    if not quoted:
        raise ValueError("EMPTY_EVENT_ALLOWLIST")
    return ", ".join(quoted)


def validate_account_write_limit(value: Any) -> int:
    """상위 계정 반환 개수 검증. 조용히 보정하지 않고 거부한다(상한 10)."""
    if isinstance(value, bool):
        raise ValueError("INVALID_REPORT_LIMIT")
    if isinstance(value, float) and (not math.isfinite(value) or value != int(value)):
        # 2.5 -> 2 로 조용히 깎으면 호출자가 요청하지 않은 개수를 돌려주게 된다.
        raise ValueError("INVALID_REPORT_LIMIT")
    number = _as_int(value)
    if number is None or number < 1 or number > ACCOUNT_WRITE_LIMIT_HARD_CAP:
        raise ValueError("INVALID_REPORT_LIMIT")
    return number


def build_account_write_snapshot_query(report_limit: int = ACCOUNT_WRITE_REPORT_LIMIT) -> str:
    """계정(USER)별 완료 DML 문장 수 / 영향 행 수 누적 조회 SQL.

    - HOST 는 선택하지 않는다(비노출). 같은 USER 의 여러 HOST 행은 합쳐진다.
    - HAVING 을 쓰지 않는다 — 0/NULL 집계를 걸러 '쓰기 없음' 으로 위장하지 않는다.
    - fetch = report_limit + 1 로 조회해 잘림(truncation) 을 탐지한다.
    """
    limit = validate_account_write_limit(report_limit)
    events = _account_write_quoted_events(ACCOUNT_WRITE_INCLUDED_EVENTS)
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ "
        "a.USER AS account_user, "
        "COUNT(*) AS event_name_rows, "
        "SUM(a.COUNT_STAR) AS completed_write_statements, "
        "SUM(a.SUM_ROWS_AFFECTED) AS rows_affected_total, "
        "SUM(a.SUM_ERRORS) AS write_errors_total, "
        "SUM(CASE WHEN a.EVENT_NAME IN ('statement/sql/insert', "
        "'statement/sql/insert_select') THEN a.COUNT_STAR ELSE 0 END) AS insert_statements, "
        "SUM(CASE WHEN a.EVENT_NAME IN ('statement/sql/update', "
        "'statement/sql/update_multi') THEN a.COUNT_STAR ELSE 0 END) AS update_statements, "
        "SUM(CASE WHEN a.EVENT_NAME IN ('statement/sql/delete', "
        "'statement/sql/delete_multi') THEN a.COUNT_STAR ELSE 0 END) AS delete_statements, "
        "SUM(CASE WHEN a.EVENT_NAME IN ('statement/sql/replace', "
        "'statement/sql/replace_select') THEN a.COUNT_STAR ELSE 0 END) AS replace_statements, "
        "SUM(CASE WHEN a.EVENT_NAME = 'statement/sql/load' "
        "THEN a.COUNT_STAR ELSE 0 END) AS load_statements "
        "FROM performance_schema.events_statements_summary_by_account_by_event_name a "
        "WHERE a.EVENT_NAME IN ({events}) "
        "GROUP BY a.USER "
        "ORDER BY completed_write_statements DESC, rows_affected_total DESC, account_user ASC "
        "LIMIT {fetch}",
        timeout=ACCOUNT_WRITE_TIMEOUT_MS, events=events, fetch=limit + 1)


def build_account_write_excluded_event_query() -> str:
    """제외한 쓰기 유사 instrument 의 누적량 조회 SQL(계정 차원 없음).

    제외를 침묵으로 처리하지 않기 위한 공시용이다. USER 를 선택하지 않으므로
    계정 식별 정보가 추가로 노출되지 않는다.
    """
    events = _account_write_quoted_events(sorted(ACCOUNT_WRITE_EXCLUDED_EVENTS))
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ "
        "a.EVENT_NAME AS event_name, "
        "SUM(a.COUNT_STAR) AS statements, "
        "SUM(a.SUM_ROWS_AFFECTED) AS rows_affected "
        "FROM performance_schema.events_statements_summary_by_account_by_event_name a "
        "WHERE a.EVENT_NAME IN ({events}) "
        "GROUP BY a.EVENT_NAME "
        "ORDER BY a.EVENT_NAME ASC "
        "LIMIT {fetch}",
        timeout=ACCOUNT_WRITE_TIMEOUT_MS, events=events,
        fetch=len(ACCOUNT_WRITE_EXCLUDED_EVENTS) + 1)


def build_account_write_instrumentation_query() -> str:
    """계정 통계 활성 여부·손실·표본 시각 조회 SQL.

    performance_schema_accounts_size = 0 이면 계정 단위 집계가 없고,
    Performance_schema_accounts_lost > 0 이면 집계가 불완전하다. 둘 중 하나라도
    확인되지 않으면 결과를 '쓰기 없음' 으로 접지 않고 fail-closed 한다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ "
        "NOW(6) AS sampled_at, 'VARIABLE' AS source, "
        "VARIABLE_NAME AS name, VARIABLE_VALUE AS value "
        "FROM performance_schema.global_variables "
        "WHERE VARIABLE_NAME IN ('{size_var}') "
        "UNION ALL "
        "SELECT NOW(6) AS sampled_at, 'STATUS' AS source, "
        "VARIABLE_NAME AS name, VARIABLE_VALUE AS value "
        "FROM performance_schema.global_status "
        "WHERE VARIABLE_NAME IN ('{lost_status}') "
        "LIMIT 8",
        timeout=ACCOUNT_WRITE_TIMEOUT_MS,
        size_var=ACCOUNT_WRITE_ACCOUNTS_SIZE_VARIABLE,
        lost_status=ACCOUNT_WRITE_ACCOUNTS_LOST_STATUS)


def build_account_write_consumer_query() -> str:
    """계정 축 statement 집계의 필요조건 consumer 상태 조회 SQL."""
    names = ", ".join("'%s'" % n for n in ACCOUNT_WRITE_REQUIRED_CONSUMERS)
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ NAME, ENABLED "
        "FROM performance_schema.setup_consumers "
        "WHERE NAME IN ({names}) "
        "ORDER BY NAME ASC LIMIT {fetch}",
        timeout=ACCOUNT_WRITE_TIMEOUT_MS, names=names,
        fetch=len(ACCOUNT_WRITE_REQUIRED_CONSUMERS) + 1)


def build_account_write_instrument_state_query() -> str:
    """statement instrument 활성 상태 조회 SQL(허용목록 판정 + 미분류 후보 탐지).

    statement/sql/* 전체를 상한 내에서 읽어 (a) 허용목록 instrument 가 실제로
    ENABLED 인지, (b) 쓰기처럼 보이지만 허용/제외 목록 어디에도 없는 이름이
    서버에 존재하는지(버전 드리프트) 를 함께 판정한다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ NAME, ENABLED, TIMED "
        "FROM performance_schema.setup_instruments "
        "WHERE NAME LIKE 'statement/sql/%' "
        "ORDER BY NAME ASC LIMIT {fetch}",
        timeout=ACCOUNT_WRITE_TIMEOUT_MS,
        fetch=ACCOUNT_WRITE_INSTRUMENT_ROW_LIMIT + 1)


def account_write_rate_followup_contract() -> Dict[str, Any]:
    """구간 rate 를 만들기 위해 '앞으로' 필요한 계약. 지금은 구현하지 않는다.

    불완전한 rate 를 만들지 않기 위해 요구사항만 고정해 둔다. 기존 히스토그램
    쌍 소비자는 bucket 축 전용이라 재사용할 수 없다.
    """
    return {
        "implemented": False,
        "reason": ("누적 스냅샷 1표본만으로는 구간 쓰기율을 산출할 수 없고, 잘못된 "
                   "차분은 재시작·통계 초기화·계정 테이블 overflow 를 쓰기 증가로 오독한다"),
        "reuse_of_histogram_pair_consumers": False,
        "reuse_blocked_because": ("summarize_latency_window_from_snapshots / "
                                  "compare_histogram_window 는 raw_buckets·bucket_number·"
                                  "BUCKET_TIMER_HIGH 와 scope GLOBAL|DIGEST 를 요구한다 — "
                                  "계정 카운터에는 해당 입력이 존재하지 않는다"),
        "required_for_followup": [
            "동일 server_uuid 와 동일 boot 구간(uptime 단조 증가) 확인",
            "두 표본 모두에서 accounts_lost 증가 없음 확인(증가 시 차분 폐기)",
            "두 표본의 계정 집합 차이 처리(신규/소멸 계정은 차분 불가로 표시)",
            "카운터 감소 관측 시 차분을 0 으로 접지 않고 RESET_SUSPECTED 로 표기",
            "표본 간격을 호출자가 보유한 두 표본의 sampled_at 차이로만 계산",
        ],
        "followup_owner_note": "별도 pure helper 로 설계·구현하며 이 함수는 계약 공시용이다",
    }


def _account_write_parse_int(value: Any) -> Optional[int]:
    """부호 판정 없이 "정확한 정수인가" 만 본다(카운터/설정값 공용 전처리)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value == int(value):
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        return int(text) if re.fullmatch(r"[+-]?\d+", text) else None
    try:  # Decimal 등: 손실 없이 정수와 같을 때만
        candidate = int(value)
    except (TypeError, ValueError, OverflowError, ArithmeticError):
        return None
    try:
        return candidate if candidate == value else None
    except (TypeError, ValueError, ArithmeticError):
        return None


def _account_write_sizing_int(value: Any) -> Tuple[Optional[int], str]:
    """P_S sizing 설정값 전용 변환. -1(자동 크기 조정)을 정상값으로 받는다.

    카운터 파서(_account_write_optional_int)와 분리한 이유는 ACCOUNT_WRITE_
    ACCOUNTS_SIZE_SEMANTICS 참조: -1 은 공식 기본값이므로 손상으로 거부하면
    기본 설정 서버에서 수집이 항상 차단된다. 단 -1 미만은 공식 VALID_RANGE
    (-1, 1024*1024) 밖이므로 설정값으로 성립하지 않는다.
    """
    if value is None:
        return None, "MISSING"
    number = _account_write_parse_int(value)
    if number is None:
        return None, "UNPARSEABLE"
    if number < ACCOUNT_WRITE_ACCOUNTS_SIZE_AUTOSCALE_VALUE:
        return None, "INVALID_NEGATIVE"
    if abs(number) > _INT_SANE_ABS_MAX:
        return None, "UNPARSEABLE"
    return number, STATUS_OK


def _account_write_sizing_mode(value: Optional[int], status: str) -> str:
    """설정값을 해석만 한다(활성/비활성 판정의 근거는 호출자가 갖는다)."""
    if status != STATUS_OK or value is None:
        return "UNKNOWN"
    if value == ACCOUNT_WRITE_ACCOUNTS_SIZE_AUTOSCALE_VALUE:
        return "AUTOSCALED"
    if value == 0:
        return "DISABLED"
    return "CAPPED"


def _account_write_optional_int(value: Any) -> Tuple[Optional[int], str]:
    """계정 축 카운터 전용 정수 변환. NULL/해석 불가/음수를 0 으로 치환하지 않는다.

    공용 _as_int 를 쓰지 않는 이유: 이 축의 값은 "단조 증가 누적 카운터" 이므로
      - 소수/비유한 값은 측정값이 아니라 소스 드리프트다(10.5 를 10 으로 깎으면
        호출자는 깎인 사실을 알 수 없다),
      - 음수는 카운터로 성립하지 않는다(0 으로 접으면 '쓰기 없음' 으로 오독된다).
    드라이버가 돌려주는 Decimal 류는 손실 없이 정수와 같을 때만 보존한다.
    (공용 _as_int 의 동작은 바꾸지 않는다 — 다른 축의 계약이 걸려 있다.)
    """
    if value is None:
        return None, "MISSING"
    number = _account_write_parse_int(value)
    if number is None:
        return None, "UNPARSEABLE"
    if number < 0:
        return None, "INVALID_NEGATIVE"
    if abs(number) > _INT_SANE_ABS_MAX:
        return None, "UNPARSEABLE"
    return number, STATUS_OK


def _account_write_sample_time(value: Any) -> Tuple[Optional[str], str]:
    """표본 시각을 JSON 상 안전한 문자열로만 내보다.

    드라이버가 NOW(6) 을 datetime 으로 돌리는 것이 정상이므로
    isoformat 로 밍꾼다(공통 safe_payload 도 datetime 을 isoformat 하지만,
    이 도구의 반환값 자슴이 그와 무관하게 지역화도록 원천에서 맞춘다).
    해석할 수 없는 형은 버리고 결재로 표시한다 — '방금 값' 으로 읽힐 수 없게.
    """
    if value is None:
        return None, "MISSING"
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat(), STATUS_OK
    if isinstance(value, str):
        text = value.strip()
        return (text, STATUS_OK) if text else (None, "MISSING")
    return None, "UNPARSEABLE"


def _account_write_instrumentation(rows: Optional[Iterable[Dict[str, Any]]]) -> Dict[str, Any]:
    """계측/손실/표본시각을 분리해 읽는다(결측은 결측으로 남긴다)."""
    out: Dict[str, Any] = {
        "sampled_at": None,
        "sampled_at_status": "MISSING",
        "accounts_size": None,
        "accounts_size_status": "MISSING",
        "accounts_lost": None,
        "accounts_lost_status": "MISSING",
        "accounts_size_mode": "UNKNOWN",
        "accounts_size_variable": ACCOUNT_WRITE_ACCOUNTS_SIZE_VARIABLE,
        "accounts_size_semantics": ACCOUNT_WRITE_ACCOUNTS_SIZE_SEMANTICS,
        "accounts_size_runtime_note": ACCOUNT_WRITE_ACCOUNTS_SIZE_RUNTIME_NOTE,
        "accounts_lost_status_variable": ACCOUNT_WRITE_ACCOUNTS_LOST_STATUS,
    }
    for row in list(rows or []):
        if not isinstance(row, dict):
            continue
        if out["sampled_at"] is None and row.get("sampled_at") is not None:
            sampled, sampled_status = _account_write_sample_time(row.get("sampled_at"))
            out["sampled_at"] = sampled
            out["sampled_at_status"] = sampled_status
        name = str(row.get("name") or "")
        if name.lower() == ACCOUNT_WRITE_ACCOUNTS_SIZE_VARIABLE.lower():
            value, status = _account_write_sizing_int(row.get("value"))
            out["accounts_size"], out["accounts_size_status"] = value, status
            out["accounts_size_mode"] = _account_write_sizing_mode(value, status)
        elif name.lower() == ACCOUNT_WRITE_ACCOUNTS_LOST_STATUS.lower():
            value, status = _account_write_optional_int(row.get("value"))
            out["accounts_lost"], out["accounts_lost_status"] = value, status
    return out


def _account_write_consumers(rows: Optional[Iterable[Dict[str, Any]]]) -> Dict[str, Any]:
    states: Dict[str, Optional[str]] = {n: None for n in ACCOUNT_WRITE_REQUIRED_CONSUMERS}
    for row in list(rows or []):
        if not isinstance(row, dict):
            continue
        name = str(row.get("NAME") or row.get("name") or "")
        if name in states:
            enabled = row.get("ENABLED", row.get("enabled"))
            states[name] = None if enabled is None else str(enabled).upper()
    missing = [n for n, v in states.items() if v is None]
    off = [n for n, v in states.items() if v is not None and v != "YES"]
    return {"states": states, "missing": missing, "disabled": off}


def _account_write_instruments(rows: Optional[Iterable[Dict[str, Any]]]) -> Dict[str, Any]:
    enabled: List[str] = []
    disabled: List[str] = []
    seen: set = set()
    unclassified: List[str] = []
    truncated = False
    row_list = list(rows or [])
    if len(row_list) > ACCOUNT_WRITE_INSTRUMENT_ROW_LIMIT:
        truncated = True
        row_list = row_list[:ACCOUNT_WRITE_INSTRUMENT_ROW_LIMIT]
    for row in row_list:
        if not isinstance(row, dict):
            continue
        name = str(row.get("NAME") or row.get("name") or "")
        if not name:
            continue
        seen.add(name)
        state = row.get("ENABLED", row.get("enabled"))
        state_text = "" if state is None else str(state).upper()
        if name in ACCOUNT_WRITE_INCLUDED_EVENTS:
            (enabled if state_text == "YES" else disabled).append(name)
        elif (name not in ACCOUNT_WRITE_EXCLUDED_EVENTS
              and _ACCOUNT_WRITE_CANDIDATE_RE.search(name)):
            unclassified.append(name)
    absent = [n for n in ACCOUNT_WRITE_INCLUDED_EVENTS if n not in seen]
    return {
        "allowlist_enabled": sorted(enabled),
        "allowlist_disabled": sorted(disabled),
        "allowlist_absent_in_server": absent,
        "catalog_rows_observed": len(row_list),
        "catalog_truncated": truncated,
        "unclassified_write_candidates": sorted(unclassified)[
            :ACCOUNT_WRITE_UNCLASSIFIED_REPORT_LIMIT],
        "unclassified_write_candidate_count": len(unclassified),
    }


def _account_write_blocked(reason_code: str, note: str, **extra) -> Dict[str, Any]:
    """fail-closed 반환. 계정 행을 노출하지 않고 사유만 돌린다."""
    payload: Dict[str, Any] = {
        "status": STATUS_ERROR,
        "reason_code": reason_code,
        "accounts": [],
        "returned": 0,
        "truncated": False,
        "rate_available": False,
        "rate_followup_contract": account_write_rate_followup_contract(),
        "host_dimension_collected": False,
        "sql_text_collected": False,
        "report_only": True,
        "auto_action_eligible": False,
        "change_recommendation_allowed": False,
        "cumulative_counters": True,
        "freshness_verified": False,
        "historical_instrumentation_coverage": ACCOUNT_WRITE_HISTORICAL_COVERAGE,
        "historical_instrumentation_coverage_note": ACCOUNT_WRITE_HISTORICAL_COVERAGE_NOTE,
        "complete_account_set": False,
        "complete_account_set_scope": ACCOUNT_WRITE_COMPLETE_SET_SCOPE,
        "limit_semantics": ACCOUNT_WRITE_LIMIT_SEMANTICS,
        "interpretation_limits": list(ACCOUNT_WRITE_INTERPRETATION_LIMITS),
        "note": note,
    }
    payload.update(extra)
    return payload


def _account_write_identity(identity: Any) -> Tuple[Optional[str], Optional[int]]:
    if not isinstance(identity, dict):
        return None, None
    uuid = identity.get("server_uuid")
    uuid_text = None if uuid is None or str(uuid).strip() == "" else str(uuid)
    uptime, _ = _account_write_optional_int(identity.get("uptime_seconds"))
    return uuid_text, uptime


def normalize_account_write_snapshot(
    rows: Optional[Iterable[Dict[str, Any]]],
    excluded_rows: Optional[Iterable[Dict[str, Any]]] = None,
    instrumentation_rows: Optional[Iterable[Dict[str, Any]]] = None,
    consumer_rows: Optional[Iterable[Dict[str, Any]]] = None,
    instrument_rows: Optional[Iterable[Dict[str, Any]]] = None,
    identity_before: Optional[Dict[str, Any]] = None,
    identity_after: Optional[Dict[str, Any]] = None,
    report_limit: int = ACCOUNT_WRITE_REPORT_LIMIT,
    rows_source_status: str = STATUS_OK,
    excluded_source_status: str = STATUS_OK,
) -> Dict[str, Any]:
    """계정 축 누적 write 스냅샷을 정규화한다(fail-closed).

    아래 중 하나라도 어긋나면 계정 행을 반환하지 않는다:
      1. 서버 신원(server_uuid)·uptime 이 수집 전후로 확인되지 않음
      2. 수집 전후의 server_uuid 불일치 또는 uptime 역행(다른 서버/재시작 표본 혼합)
      3. 본 집계 조회가 실패(권한/미지원 포함)
      4. 계정 통계 비활성(performance_schema_accounts_size = 0) 또는 활성 여부 불명
      5. 필요 consumer OFF/불명, 허용목록 instrument 가 모두 비활성/부재
      6. 행 구조 손상(dict 아님) 또는 같은 USER 가 중복 등장
    accounts_lost > 0 은 수집 자체는 유효하나 완전성이 깨진 상태이므로
    status=PARTIAL 로 내리고 '상위 N 이 전체 상위' 라는 주장을 금지한다.
    """
    try:
        limit = validate_account_write_limit(report_limit)
    except ValueError:
        return _account_write_blocked(
            "INVALID_REPORT_LIMIT",
            "상위 계정 반환 개수가 허용 범위(1..%d)를 벗어났다 — 보정하지 않고 거부한다"
            % ACCOUNT_WRITE_LIMIT_HARD_CAP,
            report_limit=None)

    instrumentation = _account_write_instrumentation(instrumentation_rows)
    consumers = _account_write_consumers(consumer_rows)
    instruments = _account_write_instruments(instrument_rows)
    meta = {
        "report_limit": limit,
        "instrumentation": instrumentation,
        "consumers": consumers,
        "instruments": instruments,
        "sampled_at": instrumentation.get("sampled_at"),
        "sampled_at_status": instrumentation.get("sampled_at_status", "MISSING"),
        "freshness_verified": False,
        "historical_instrumentation_coverage": ACCOUNT_WRITE_HISTORICAL_COVERAGE,
        "historical_instrumentation_coverage_note": ACCOUNT_WRITE_HISTORICAL_COVERAGE_NOTE,
        "complete_account_set_scope": ACCOUNT_WRITE_COMPLETE_SET_SCOPE,
        "excluded_write_like_events": [],
        "excluded_events_source_status": str(excluded_source_status or STATUS_OK).upper(),
        "excluded_event_reasons": dict(ACCOUNT_WRITE_EXCLUDED_EVENTS),
        "included_events": list(ACCOUNT_WRITE_INCLUDED_EVENTS),
    }

    uuid_before, uptime_before = _account_write_identity(identity_before)
    uuid_after, uptime_after = _account_write_identity(identity_after)
    meta["server_uuid"] = uuid_before
    meta["uptime_seconds"] = uptime_before

    if not uuid_before or not uuid_after or uptime_before is None or uptime_after is None:
        return _account_write_blocked(
            "IDENTITY_UNVERIFIED",
            "server_uuid/uptime 을 수집 전후로 확인할 수 없어 어느 서버·어느 생애 구간의 "
            "누적값인지 단정할 수 없다 — 스냅샷을 증거로 제시하지 않는다", **meta)
    if uuid_before != uuid_after or uptime_after < uptime_before:
        return _account_write_blocked(
            "SOURCE_SKEW",
            "수집 전후의 서버 신원이 다르거나 uptime 이 역행했다(재시작/다른 인스턴스 "
            "라우팅) — 누적값을 한 서버의 값으로 합치지 않고 폐기한다", **meta)

    rows_status = str(rows_source_status or STATUS_OK).upper()
    if rows_status != STATUS_OK:
        return _account_write_blocked(
            "COLLECTION_FAILED",
            "계정 축 집계 조회가 실패했다(%s) — '쓰기 없음' 이 아니다" % rows_status,
            source_status=rows_status, **meta)

    if instrumentation["accounts_size_status"] != STATUS_OK:
        return _account_write_blocked(
            "ACCOUNT_STATS_STATE_UNKNOWN",
            "performance_schema_accounts_size 를 읽지 못해 계정 통계 활성 여부가 불명이다 "
            "— 빈 결과를 '쓰기 없음' 으로 해석할 수 없다", **meta)
    if instrumentation["accounts_size_mode"] == "DISABLED":
        return _account_write_blocked(
            "ACCOUNT_STATS_DISABLED",
            "performance_schema_accounts_size = 0 — 계정 단위 통계가 비활성이다. "
            "활성화는 메모리/오버헤드를 늘리는 설정 변경이며 별도 승인 사항이다", **meta)
    if consumers["missing"] or consumers["disabled"]:
        return _account_write_blocked(
            "CONSUMER_NOT_ENABLED",
            "계정 축 statement 집계의 필요조건 consumer 가 비활성이거나 확인되지 않는다 "
            "(missing=%s, disabled=%s)" % (consumers["missing"], consumers["disabled"]),
            **meta)
    if not instruments["allowlist_enabled"]:
        return _account_write_blocked(
            "WRITE_INSTRUMENTS_NOT_ENABLED",
            "허용목록 DML instrument 가 모두 비활성/부재다 — 0 은 '쓰기 없음' 이 아니다",
            **meta)

    row_list = list(rows or [])
    for row in row_list:
        if not isinstance(row, dict):
            return _account_write_blocked(
                "MALFORMED_ROW",
                "집계 행 구조가 예상과 다르다(dict 아님) — 부분 해석하지 않고 폐기한다",
                **meta)
        if "account_user" not in row or "completed_write_statements" not in row:
            return _account_write_blocked(
                "MALFORMED_ROW",
                "집계 행에 필수 컬럼이 없다 — 소스 드리프트 가능, 결과를 폐기한다", **meta)

    truncated = len(row_list) > limit
    kept = row_list[:limit]
    seen_users: set = set()
    accounts: List[Dict[str, Any]] = []
    for row in kept:
        raw_user = row.get("account_user")
        user_is_null = raw_user is None
        user = ACCOUNT_WRITE_NULL_USER_TOKEN if user_is_null else str(raw_user)
        # 중복 판정 키에 NULL 여부를 함께 넣는다 — 실제로 토큰과 같은 이름의
        # 계정이 존재해도 NULL 집계 행과 충돌로 오판하지 않는다.
        dup_key = (user_is_null, user)
        if dup_key in seen_users:
            return _account_write_blocked(
                "DUPLICATE_ACCOUNT_ROWS",
                "같은 계정이 중복 집계되어 합계를 신뢰할 수 없다 — 결과를 폐기한다", **meta)
        seen_users.add(dup_key)
        statements, statements_status = _account_write_optional_int(
            row.get("completed_write_statements"))
        affected, affected_status = _account_write_optional_int(
            row.get("rows_affected_total"))
        errors, errors_status = _account_write_optional_int(row.get("write_errors_total"))
        family: Dict[str, Any] = {}
        for key, column in (("insert", "insert_statements"),
                            ("update", "update_statements"),
                            ("delete", "delete_statements"),
                            ("replace", "replace_statements"),
                            ("load", "load_statements")):
            value, status = _account_write_optional_int(row.get(column))
            family[key] = {"statements": value, "value_status": status}
        entry = {
            "account_user": user,
            "user_is_null": user_is_null,
            "completed_write_statements": statements,
            "completed_write_statements_status": statements_status,
            "rows_affected_total": affected,
            "rows_affected_total_status": affected_status,
            "write_errors_total": errors,
            "write_errors_total_status": errors_status,
            "statement_family": family,
            "event_name_rows": _account_write_optional_int(row.get("event_name_rows"))[0],
            "host_dimension": "NOT_COLLECTED — USER 축으로 병합됨",
        }
        if user_is_null:
            entry["user_null_meaning"] = ACCOUNT_WRITE_NULL_USER_MEANING
        if statements == 0:
            entry["zero_write_observed"] = True
            entry["zero_write_note"] = ("집계 행은 존재하지만 완료 DML 수가 0 이다 — "
                                        "HAVING 으로 숨기지 않고 그대로 보고한다")
        incomplete = [k for k, v in (
            ("completed_write_statements", statements_status),
            ("rows_affected_total", affected_status),
            ("write_errors_total", errors_status)) if v != STATUS_OK]
        incomplete.extend("statement_family.%s" % k
                          for k, v in family.items() if v["value_status"] != STATUS_OK)
        if incomplete:
            # 결측/해석불가/음수를 가진 계정은 '수집됨' 으로 포장하지 않는다.
            entry["value_incomplete_fields"] = incomplete
            entry["value_incomplete_note"] = ("이 계정의 일부 카운터를 신뢰할 수 없다 — "
                                              "0 으로 간주하거나 합산하지 말 것")
        accounts.append(entry)

    excluded: List[Dict[str, Any]] = []
    for row in list(excluded_rows or []):
        if not isinstance(row, dict):
            continue
        name = str(row.get("event_name") or "")
        statements, statements_status = _account_write_optional_int(row.get("statements"))
        affected, affected_status = _account_write_optional_int(row.get("rows_affected"))
        excluded.append({
            "event_name": name,
            "statements": statements,
            "statements_status": statements_status,
            "rows_affected": affected,
            "rows_affected_status": affected_status,
            "excluded_because": ACCOUNT_WRITE_EXCLUDED_EVENTS.get(name, "허용목록 외 이벤트"),
        })
    meta["excluded_write_like_events"] = excluded

    lost = instrumentation["accounts_lost"]
    coverage_flags: List[str] = []
    if instrumentation["accounts_lost_status"] != STATUS_OK:
        coverage_flags.append("ACCOUNTS_LOST_UNKNOWN")
    elif lost and lost > 0:
        coverage_flags.append("ACCOUNTS_LOST_NONZERO")
    if instruments["allowlist_disabled"]:
        coverage_flags.append("SOME_WRITE_INSTRUMENTS_DISABLED")
    if instruments["allowlist_absent_in_server"]:
        coverage_flags.append("SOME_WRITE_INSTRUMENTS_ABSENT")
    if instruments["unclassified_write_candidate_count"]:
        coverage_flags.append("UNCLASSIFIED_WRITE_CANDIDATES")
    if instruments["catalog_truncated"]:
        coverage_flags.append("INSTRUMENT_CATALOG_TRUNCATED")
    if meta["excluded_events_source_status"] != STATUS_OK:
        coverage_flags.append("EXCLUDED_EVENT_SUMMARY_UNAVAILABLE")
    if truncated:
        coverage_flags.append("TOP_N_TRUNCATED")
    incomplete_accounts = [a["account_user"] for a in accounts
                           if a.get("value_incomplete_fields")]
    if incomplete_accounts:
        coverage_flags.append("ACCOUNT_VALUE_INCOMPLETE")
    if meta["sampled_at_status"] != STATUS_OK:
        # 표본 시각이 없으면 "방금 값" 으로 읽힐 수 있다 — 결측을 명시적으로 올린다.
        coverage_flags.append("SAMPLE_TIME_UNKNOWN")

    status = STATUS_OK
    if not accounts:
        status = STATUS_NOT_OBSERVED
    if coverage_flags and any(f in coverage_flags for f in (
            "ACCOUNTS_LOST_UNKNOWN", "ACCOUNTS_LOST_NONZERO",
            "SOME_WRITE_INSTRUMENTS_DISABLED", "SOME_WRITE_INSTRUMENTS_ABSENT",
            "UNCLASSIFIED_WRITE_CANDIDATES", "INSTRUMENT_CATALOG_TRUNCATED",
            "EXCLUDED_EVENT_SUMMARY_UNAVAILABLE", "ACCOUNT_VALUE_INCOMPLETE",
            "SAMPLE_TIME_UNKNOWN")):
        status = STATUS_PARTIAL

    result: Dict[str, Any] = {
        "status": status,
        "reason_code": "",
        "accounts": accounts,
        "returned": len(accounts),
        "truncated": truncated,
        "coverage_flags": coverage_flags,
        "accounts_with_incomplete_values": incomplete_accounts,
        "complete_account_set": not coverage_flags and not truncated,
        "rate_available": False,
        "rate_followup_contract": account_write_rate_followup_contract(),
        "host_dimension_collected": False,
        "sql_text_collected": False,
        "report_only": True,
        "auto_action_eligible": False,
        "change_recommendation_allowed": False,
        "cumulative_counters": True,
        "cumulative_since": "SERVER_START_OR_PERFORMANCE_SCHEMA_STATS_RESET",
        "limit_semantics": ACCOUNT_WRITE_LIMIT_SEMANTICS,
        "interpretation_limits": list(ACCOUNT_WRITE_INTERPRETATION_LIMITS),
        "note": ("계정(USER)별 완료 DML 문장 수·영향 행 수의 누적 스냅샷이다. "
                 "구간 쓰기율이 아니고 HOST/SQL 원문을 포함하지 않으며, 배치·앱 책임 "
                 "귀속이나 자동조치의 근거가 아니다"),
    }
    result.update(meta)
    if status == STATUS_NOT_OBSERVED:
        result["note"] = ("계측·consumer·계정 통계는 활성이지만 허용목록 DML 집계 행이 "
                          "0 건이다 — 기동 이후 해당 계정 축 쓰기 집계가 없다는 뜻이며, "
                          "조회 실패나 미계측과는 구분된다")
    return result
