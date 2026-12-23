"""AMP(Amazon Managed Prometheus) 원시 샘플 기반 트리거 수집 소스.

AI DBOps 트리거 판정은 "수집기가 실제로 남긴 샘플" 위에서만 이뤄져야 한다.
이 모듈은 다음 원칙을 코드로 고정한다.

  1. 샘플 시각을 만들지 않는다.
     프레임의 timestamp 는 AMP 가 실제로 보유한 raw 샘플 시각이다. 고정 step 으로
     재샘플링(query_range)하면 AMP 가 보간/정렬한 격자점이 생기므로 쓰지 않는다.
     대신 ``selector[Ns]`` 를 instant 쿼리로 한 번 던져 raw matrix 를 받고, 그 안에
     들어 있는 실제 샘플 시각만 프레임 시각으로 사용한다. 반올림/버킷팅도 하지
     않는다(서로 다른 시계열의 미세한 스크랩 지터를 같은 시각으로 묶는 것은 정렬을
     조작하는 것과 같다).
  2. 결측을 0 으로 채우지 않는다.
     값이 없으면 ``None`` 이다. 호출자는 해당 지표를 쓰는 규칙만 건너뛴다.
  3. 소스 시각이 낡은 값은 "현재값"이 아니다.
     메트릭마다 ``timestamp_query`` 로 소스(DB/익스포터)가 그 값을 만든 시각을 함께
     읽어, ``max_age_seconds`` 를 넘으면 값을 ``None`` 으로 떨어뜨린다. 소스 시각을
     확인할 수 없으면(결측/비정상) 신선도를 증명할 수 없으므로 역시 ``None`` 이다.
     소스 시각이 샘플 시각보다 **미래**인 경우도 값을 쓰지 않는다 — 시계 오차이거나
     ``timestamp_query`` 가 관측 시각이 아닌 이벤트 시각(다음 실행 예정/만료 예정)을
     돌려준다는 신호이므로, 신선하다고 보지 않고 ``None`` 으로 둔다. 어느 경우든
     ``observed_at`` 에는 읽은 시각을 그대로 남겨 원인을 진단할 수 있게 한다.
  4. 모호하면 조용히 고르지 않고 예외를 던진다.
     메트릭 식별자 하나는 정확히 하나의 시계열이어야 한다. 0 건은 결측(None), 2 건
     이상은 설정 오류이므로 예외다. AMP 가 error/warning 을 돌려주거나 컨텍스트
     시계열이 한도를 넘으면 잘라내지 않고 예외를 던진다.
  5. 원시 데이터는 AMP 에 남는다.
     프레임은 판정에 필요한 현재값 + 컨텍스트 스냅샷 + ``raw_ref`` 만 담는다. DB 에는
     질의하지 않으며, 원시 포인트 전체는 ``raw_ref`` 로 다시 조회한다.

호출 예::

    src = AmpSource(endpoint="https://aps-workspaces.ap-northeast-2.amazonaws.com"
                             "/workspaces/ws-00000000-0000-0000-0000-000000000000",
                    region="ap-northeast-2")
    frames = src.collect(target, after=last_processed_ts, now=time.time())

``after`` 는 "이미 처리한 마지막 샘플 시각"이며 경계는 ``(after, now]`` 이다. 즉 이미
처리한 샘플은 정확히 제외되고, 새 샘플이 없으면 ``[]`` 를 돌려준다.

범위 길이(``now - after``)는 호출자가 60 초 단위 페이지로 끊어서 넘긴다. 이 모듈은
범위를 임의로 줄이거나 포인트 수를 조용히 제한하지 않는다. 과도한 범위에 대한
유일한 방어선은 ``max_context_series`` 이며, 넘으면 절단 대신 예외다.

────────────────────────────────────────────────────────────────────────
경고 1 — 수집 지연(ingestion lateness)과 "정확히 한 번"의 부재
────────────────────────────────────────────────────────────────────────
이 모듈은 **AMP 가 질의 시점에 이미 보유한 샘플만** 돌려준다. 그 이상은 보장하지
않는다. 특히 다음은 **보장되지 않는다**.

  * ``collect`` 가 ``[]`` 를 돌려준 구간이 "그 구간에 샘플이 없었다"는 뜻은 아니다.
    원격 쓰기 지연(remote_write 재시도, 익스포터 스크랩 지연, AMP 수집 지연) 때문에
    질의 시점엔 아직 없었고 몇 초/몇 분 뒤에 도착한 샘플일 수 있다.
  * 호출자가 ``[]`` 를 받고도 커서를 ``now`` 로 전진시키면, 그 구간에 늦게 도착한
    샘플은 **영구히 조회되지 않는다**. 지연이 호출자의 고정 ``delay`` 보다 길면
    고정 지연만으로는 복구되지 않는다 — 고정 지연은 지연 분포의 상한이 아니다.

따라서 이 모듈은 exactly-once 를 약속하지 않는다. 계약은 "요청한 구간에 대해
질의 시점의 가시 데이터를 적어도 한 번 돌려준다"뿐이다. 중복 제거는 저장소의
책임이다. 같은 ``(server_id, timestamp)`` 라도 다른 시계열의 늦은 도착으로
컨텍스트나 파생 값이 바뀔 수 있으므로 시각만으로 중복 제거하지 않는다.
호출자는 values/observed_at/context를 포함한 내용 해시로 재전달을 구분한다.

지연 복구는 호출자가 **명시적 겹침(overlap)** 으로 선택해야 한다 — 이 모듈이 조용히
처리하지 않는다. 권장 구성(설정값으로 노출할 것, 이 모듈은 강제하지 않는다)::

    delay_seconds    = 30    # now 를 현재시각에서 뒤로 미뤄 1차 지연을 흡수
    overlap_seconds  = N     # after = max(0, cursor - overlap_seconds) 로 재질의
    cursor 전진 규칙  = 프레임을 받았을 때만 마지막 프레임 시각으로 전진시키고,
                        빈 결과로 전진시킬 때는 overlap 만큼 뒤로 물린 값을 쓴다

겹침을 쓰면 같은 샘플이 다시 올라오므로 저장소 멱등성이 전제 조건이다.
``overlap_seconds`` 를 0 으로 두는 것은 "지연 샘플을 버린다"는 운영 판단이며,
기본값으로 숨기면 안 된다.

────────────────────────────────────────────────────────────────────────
경고 2 — 쿼리 비용
────────────────────────────────────────────────────────────────────────
``collect`` 1 회의 쿼리 수는 ``1 + T x M x 2`` 다 (컨텍스트 matrix 1 회 +
프레임마다 메트릭당 값/소스시각 2 회). ``M`` 은 메트릭 수, ``T`` 는 구간 안의
**서로 다른 실제 샘플 시각 수**다.

``T`` 는 스크랩 주기로 정해지지 않는다는 점이 중요하다. 셀렉터가 묶은 시계열들의
스크랩 시각이 서로 어긋나면(익스포터/작업 스케줄 지터, 서로 다른 스크랩 잡) 시각이
합집합으로 쌓여 ``T`` 가 부풀어 오른다. 최악의 경우 ``T`` 는
``(셀렉터가 매칭한 시계열 수) x (구간 내 각 시계열의 포인트 수)`` 까지 커진다.
예: 60 초 페이지, 15 초 주기, 지터로 시각이 전부 어긋난 시계열 20 개, 메트릭 5 개
→ ``T ≈ 80``, 쿼리 ``1 + 80 x 5 x 2 = 801`` 회. AMP 는 쿼리 수/스캔 샘플 수로
과금되므로 이 조합은 비용과 지연이 모두 현실적 한계를 넘는다.

이 모듈은 그 한계를 **임의 재샘플링으로 숨기지 않는다**. 고정 step 격자로 맞추면
싸지지만 AMP 가 정렬/보간한 값이 되어 "실제 샘플" 계약이 깨진다. 대신 비용은 호출자가
설계로 낮춘다(이 모듈은 강제하지 않는다).
  * ``context_selector`` 를 지터가 같은(같은 스크랩 잡) 시계열로 좁힌다 — ``T`` 를
    줄이는 가장 효과적인 방법이다.
  * 페이지 길이를 줄인다(권장 ``RECOMMENDED_PAGE_SECONDS`` = 60).
  * 판정 메트릭 수 ``M`` 을 줄이고, 나머지 신호는 컨텍스트(쿼리 1 회)로만 본다.
  * ``T`` 상한을 운영 기준으로 잡고 초과 시 셀렉터를 재설계한다 — 수용 가능한 상한은
    운영자가 정할 값이라 여기서 기본 임계로 못박지 않는다.
``T`` 와 ``M`` 은 호출자가 ``raw_ref`` 와 반환 프레임 수로 그대로 관측할 수 있다.

────────────────────────────────────────────────────────────────────────
경고 3 — 컨텍스트 완전성과 느린 메트릭
────────────────────────────────────────────────────────────────────────
컨텍스트 matrix 를 ``now - after`` 폭으로만 가져오면, 스크랩 주기가 그보다 긴
메트릭(시간 단위 집계, 느린 커스텀 수집기 등)은 구간 안에 포인트가 없어서 컨텍스트에
**아예 등장하지 않는다**. 그러면 LLM 은 "그 신호가 없다"고 오해한다.

그래서 컨텍스트 조회 폭은 ``max(ceil(now - after), seed_lookback_seconds)`` 로
넓힌다. 즉 ``after`` 이전의 마지막 스크랩까지 seed 로 함께 받아, ``t`` 이하 최신
포인트를 **원본 값과 원본 시각 그대로** 컨텍스트에 넣는다. 오래된 값은 지우거나
현재 시각으로 바꾸지 않는다 — ``context[key]['timestamp']`` 가 곧 신선도 표시이며,
그 값이 ``frame['timestamp']`` 보다 훨씬 과거면 소비자가 낡은 신호로 판단해야 한다.
``raw_ref['context_start']`` 로 실제 조회 시작 시각을 공개한다.

여전히 남는 한계(숨기지 않는다): ``seed_lookback_seconds`` 보다 주기가 더 긴 메트릭은
컨텍스트에 나타나지 않는다. 폭을 늘리면 응답 포인트 수가 선형으로 늘어난다.
대안으로 검토했으나 채택하지 않은 것:
  * ``last_over_time(selector[...])`` — 시계열당 1 점으로 압축되어 싸지만, 출력 샘플의
    시각이 평가 시각으로 바뀌어 **원본 샘플 시각이 사라진다**. 시각 조작 금지 원칙 위반.
  * ``max_over_time(timestamp(selector)[...:...])`` 서브쿼리 — 원본 시각을 근사할 수는
    있으나 해상도가 서브쿼리 step 에 묶여 부정확하고 비용도 크다.
  * 프레임 시각 ``t`` 마다 컨텍스트를 다시 instant 조회 — 정확하지만 쿼리 수가
    시각 수만큼 곱해져 비용이 과도하다.
채택안은 "컨텍스트 조회 1 회 + 원본 시각 보존"이며, 비용/완전성 절충점은
``seed_lookback_seconds`` 로 운영자가 명시적으로 고른다.

────────────────────────────────────────────────────────────────────────
경고 4 — 리플레이 캐시(기본 비활성)와 그 전제
────────────────────────────────────────────────────────────────────────
호출자는 지연 샘플 복구를 위해 같은 구간을 겹쳐 여러 번 질의한다(예: 5 초 주기,
``replay_seconds`` = 120 이면 같은 샘플 시각이 수십 번 재질의된다). 매번 메트릭 쿼리를
다시 던지면 ``T x M x 2`` 가 그 횟수만큼 곱해져 운영비가 비현실적으로 커진다.

그래서 프레임 단위 결과(``values`` + ``observed_at``)를 메모리에 캐시할 수 있다. 다만
**기본값은 비활성**이다. 캐시를 켜려면 ``cache_prefix_seconds`` 로 "메트릭 쿼리가
입력으로 보는 과거 구간의 상한"을 명시해야 한다. 보장할 수 없으면 켜지 않는다 —
조용히 낡은 rate 를 재사용하는 것보다 매번 재질의하는 편이 싸다.

왜 "마지막 스냅샷 해시"로는 부족한가:
``rate(x[1m])`` / ``increase(x[5m])`` / ``*_over_time`` 같은 식의 값은 구간 안의 모든
포인트에 의존한다. 늦게 도착한 샘플이 **마지막 포인트보다 앞쪽에** 끼어들면 최신
스냅샷(값/시각)은 그대로인데 rate 는 바뀐다. 그래서 캐시 키에는 그 시각 이하 구간의
**원시 포인트 전체(정규화 프리픽스)** 해시가 들어간다.

캐시 키 = ``(server_id, 샘플 시각 t, 메트릭 설정 지문, prefix_hash(t))`` 이고
``prefix_hash(t)`` 는 컨텍스트 matrix 의 모든 시계열에서
``t - cache_prefix_seconds <= 포인트 시각 <= t`` 인 **모든 원시 포인트**를
(시계열 키, 시각, 원본 값 문자열)로 정규화해 해싱한 값이다. 즉 그 구간에 포인트가
하나라도 추가/변경되면 키가 달라져 자동으로 재질의한다.

호출자가 지켜야 하는 전제(코드로 검증 불가, 설정 리뷰 항목):
  1. ``context_selector`` 는 ``metrics`` 의 ``query`` / ``timestamp_query`` 가 입력으로
     쓰는 **모든** 시계열을 포함해야 한다. 포함되지 않은 입력에 지연 샘플이 들어오면
     프리픽스 해시가 변하지 않아 낡은 결과를 재사용할 수 있다.
  2. ``cache_prefix_seconds`` 는 모든 메트릭 쿼리의 실질 조회 과거 구간을 덮어야 한다 —
     식에 쓰인 range/서브쿼리 길이뿐 아니라, 라벨 셀렉터만 쓴 instant 식이 과거를
     거슬러 보는 Prometheus lookback delta(기본 5 분)까지 포함한다. 예: ``rate(x[1m])``
     과 plain instant 식을 함께 쓰면 300 초 이상으로 잡아야 한다.
  3. 1·2 를 확신할 수 없으면 ``cache_prefix_seconds`` 를 주지 않는다(= 비활성).

안전장치(전제가 깨진 티가 나는 경우에는 캐시를 쓰지 않는다):
  * 프레임마다 조회된 컨텍스트 범위가 ``[t - cache_prefix_seconds, t]`` 를 실제로
     덮는지 확인한다. 덮지 못하면(``seed_lookback_seconds`` 가 짧아 프리픽스가 잘린
     경우) 그 프레임은 캐시를 **읽지도 쓰지도 않고** 매번 재질의한다. 잘린 프리픽스로
     만든 해시를 쓰면 "지연 샘플이 없었다"고 오판하기 때문이다. 캐시를 실효화하려면
     ``seed_lookback_seconds >= 페이지 길이 + cache_prefix_seconds`` 로 잡아야 한다.
  * 겹침으로 조회 범위가 앞으로 밀려 프리픽스가 달라지면 미스가 될 수 있다 — 비용만
     늘고 정확성은 유지된다(fail-safe 방향).

그 밖의 성질:
  * 캐시는 프로세스 메모리에만 있고 재시작하면 사라진다 — 영속 식별/커서는 호출자의
     저장소 책임이며, 캐시 유실은 비용만 늘리고 정확성을 바꾸지 않는다.
  * 상한(``max_cache_entries``, 기본 5000)과 LRU 로 메모리를 묶는다. 항목이 쫓겨나면
     **다시 AMP 에 질의한다** — 어떤 경우에도 값을 추정/보간/재생성하지 않는다.
  * ``collect`` 마다 해당 서버의 ``after`` 이하 샘플 시각 항목을 정리한다. 경계가
     ``(after, now]`` 라 다시 요청될 수 없는 항목이다.
  * 예외가 난 프레임은 캐시에 남지 않는다.
  * 반환 프레임의 ``values``/``observed_at`` 은 복사본이다. 호출자가 프레임을 수정해도
     캐시가 오염되지 않는다.
  * ``context`` 는 캐시하지 않고 매 ``collect`` 에서 원시 matrix 로부터 다시 만든다.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import OrderedDict
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

DEFAULT_MAX_CONTEXT_SERIES = 2000
DEFAULT_TIMEOUT_SECONDS = 30

# 컨텍스트 조회를 after 이전으로 얼마나 더 넓힐지의 기본값.
# 300 초는 Prometheus 기본 lookback delta 와 같아, 최소한 "plain instant 쿼리와 동등한"
# 컨텍스트 완전성을 보장한다. 시간 단위로 갱신되는 느린 메트릭을 컨텍스트에 포함해야
# 하면 운영자가 명시적으로 늘린다(응답 포인트 수가 선형으로 증가한다).
DEFAULT_SEED_LOOKBACK_SECONDS = 300

# 리플레이 캐시 기본 상한(프레임 단위 항목 수). 유한 상한 + LRU 로 메모리를 묶는다.
# 캐시 자체는 cache_prefix_seconds 를 명시해야 켜진다(기본 비활성).
DEFAULT_MAX_CACHE_ENTRIES = 5000

# 호출자가 지켜야 하는 페이지 길이(이 모듈은 강제하지 않는다 — 문서/참조용).
RECOMMENDED_PAGE_SECONDS = 60

_SIGV4_SERVICE = "aps"
_QUERY_PATH = "/api/v1/query"
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d+$")
_WORKSPACE_PATH_RE = re.compile(r"^/workspaces/ws-[0-9a-fA-F-]{8,}$")
_SELECTOR_FORBIDDEN = ("[", "]", "@", " offset")

# ── HA 정규 계열(opt-in) ────────────────────────────────────────────
# 익스포터 레플리카 2 개가 같은 DB 를 중복 수집한다. rules 가 발행하는 dbha: 계열은
# 레플리카별 생존 게이트(up==1 + up 나이 + 원시 샘플 나이)를 적용한 뒤 max 로 접은
# **단일 논리 계열**이고, :observed_at 은 평가 시각이 아닌 원본 샘플 시각이다.
#
# 이 모드는 target 에 ``ha_canonical: true`` 를 적은 대상에만 적용된다. 기본값은
# false 이며, 운영자가 직접 쓴 자유 질의의 의미를 조용히 바꾸지 않는다(명시적 opt-in).
HA_SERIES_PREFIX = "dbha:"
HA_OBSERVED_AT_SUFFIX = ":observed_at"
HA_RATE_SUFFIX = ":rate5m"
HA_MAX_SUFFIX = ":max"
# 레플리카/스케줄링 축 — 정규 계열에는 남아 있어서는 안 된다.
HA_REPLICA_LABELS = ("pod", "node", "container", "endpoint", "pod_template_hash")
# 집계 시 보존해야 하는 신원 라벨. bare max()/sum() 은 account/region/DB 정체성을
# 지워 서로 다른 DB 를 한 값으로 접어버린다.
HA_IDENTITY_LABELS = ("account_id", "region", "namespace", "job", "instance",
                      "db_instance", "db_engine")
_HA_AGGREGATORS = ("sum", "min", "max", "avg", "count", "group", "topk", "bottomk",
                   "quantile", "stddev", "stdvar", "count_values")
_HA_FUNCS = {
    "rate", "irate", "increase", "abs", "ceil", "floor", "round", "clamp", "clamp_max",
    "clamp_min", "timestamp", "time", "vector", "scalar", "absent", "absent_over_time",
    "delta", "idelta", "deriv", "predict_linear", "histogram_quantile", "label_replace",
    "label_join", "sort", "sort_desc", "max_over_time", "min_over_time", "avg_over_time",
    "sum_over_time", "count_over_time", "last_over_time", "present_over_time", "changes",
    "resets", "exp", "ln", "log2", "log10", "sqrt", "sgn", "by", "without", "on",
    "ignoring", "group_left", "group_right", "and", "or", "unless", "bool", "offset",
    "inf", "nan", "Inf", "NaN", "start", "end", "atan2",
}
_HA_NAME_RE = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
# 집계자 토큰. `dbha:x:max` 의 접미사 max 와 구분하려면 앞뒤를 단어/콜론으로 막아야 한다.
_HA_AGG_RE = re.compile(r"(?<![\w:])(" + "|".join(_HA_AGGREGATORS) + r")(?![\w:])")


def _ha_series_names(expr: str) -> list[str]:
    """식에 등장하는 '시계열 이름' 토큰만 뽑는다(함수/키워드/라벨값 제외)."""
    stripped = re.sub(r'"(?:[^"\\]|\\.)*"', '""', expr)
    stripped = re.sub(r"\{[^{}]*\}", "{}", stripped)
    # 그룹핑/매칭 수정자의 라벨 목록은 시계열 이름이 아니다.
    stripped = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^()]*\)",
                      r"\1()", stripped)
    names = []
    for m in _HA_NAME_RE.finditer(stripped):
        name = m.group(0)
        tail = stripped[m.end():m.end() + 1]
        if name in _HA_FUNCS or name in _HA_AGGREGATORS:
            continue
        if tail == "(":          # 알 수 없는 함수 호출은 이름이 아니다
            continue
        names.append(name)
    return names


def ha_validate_expression(expr: str, where: str, *, observed_at: bool = False) -> None:
    """HA 모드 식 검증 — 정규 계열만, 신원 라벨을 지우는 집계 금지(fail-closed)."""
    if not isinstance(expr, str) or not expr.strip():
        raise AmpConfigError(f"{where} must be explicit PromQL")
    names = _ha_series_names(expr)
    if not names:
        raise AmpConfigError(
            f"{where} references no series; ha_canonical targets must read "
            f"{HA_SERIES_PREFIX}* recorded series")
    for name in names:
        if not name.startswith(HA_SERIES_PREFIX):
            raise AmpConfigError(
                f"{where} reads raw series {name!r}; ha_canonical targets must read "
                f"{HA_SERIES_PREFIX}<RAW>{HA_MAX_SUFFIX}/{HA_RATE_SUFFIX} "
                "(raw series double-count replicas and are not liveness-gated)")
    if observed_at:
        if not all(name.endswith(HA_OBSERVED_AT_SUFFIX) for name in names):
            raise AmpConfigError(
                f"{where} must read {HA_SERIES_PREFIX}<RAW>{HA_OBSERVED_AT_SUFFIX} so freshness "
                "uses the original source sample time, not the rule/query evaluation time")
    elif any(name.endswith(HA_OBSERVED_AT_SUFFIX) for name in names):
        raise AmpConfigError(f"{where} must not read an {HA_OBSERVED_AT_SUFFIX} series as a value")
    _ha_require_grouping(expr, where)


def _ha_match_paren(expr: str, i: int) -> int:
    """``expr[i]`` 의 '(' 에 대응하는 ')' 다음 위치."""
    depth = 0
    while i < len(expr):
        if expr[i] == "(":
            depth += 1
        elif expr[i] == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise AmpConfigError("unbalanced parentheses in PromQL")


# 집계가 지워서는 안 되는 최소 신원 — 계정/리전이 섞이면 서로 다른 계정의 동명 DB 가
# 한 값이 되고, DB 축(db_instance/instance)이 빠지면 같은 계정의 서로 다른 DB 가 접힌다.
_HA_REQUIRED_GROUPING = ("account_id", "region")
# 둘 중 최소 하나는 남아야 한다(둘 다 남기는 것이 정상).
_HA_REQUIRED_GROUPING_ANY = ("db_instance", "instance")


def _ha_require_grouping(expr: str, where: str) -> None:
    """집계자가 신원 라벨을 보존하는지 확인한다(bare max/sum, without(...) 금지)."""
    for match in _HA_AGG_RE.finditer(expr):
        agg = match.group(1)
        tail = expr[match.end():].lstrip()
        if tail.startswith("("):
            # `max(...)` — 뒤에 by(...) 수정자가 따라올 수도 있다.
            close = _ha_match_paren(expr, expr.index("(", match.end()))
            tail = expr[close:].lstrip()
            if not tail.startswith("by"):
                raise AmpConfigError(
                    f"{where} aggregates with bare {agg}(...); keep the identity labels with "
                    f"by ({', '.join(HA_IDENTITY_LABELS)}) or drop the aggregation — a bare "
                    "aggregation collapses different accounts/regions/DBs into one value")
        elif not tail.startswith(("by", "without")):
            continue        # 집계 호출이 아니다
        if tail.startswith("without"):
            raise AmpConfigError(
                f"{where} uses {agg} without(...); on canonical series use "
                f"by ({', '.join(HA_IDENTITY_LABELS)}) so identity labels are explicit")
        labels_open = tail.index("(")
        labels = tail[labels_open + 1:_ha_match_paren(tail, labels_open) - 1]
        present = {lb.strip() for lb in labels.split(",") if lb.strip()}
        missing = [lb for lb in _HA_REQUIRED_GROUPING if lb not in present]
        if missing:
            raise AmpConfigError(
                f"{where} groups by {sorted(present)} which drops {missing}; canonical "
                f"aggregations must carry at least {list(_HA_REQUIRED_GROUPING)} "
                "(and normally the full identity set)")
        if not any(lb in present for lb in _HA_REQUIRED_GROUPING_ANY):
            raise AmpConfigError(
                f"{where} groups by {sorted(present)} with no DB axis; keep at least one of "
                f"{list(_HA_REQUIRED_GROUPING_ANY)} or different databases in the same "
                "account/region collapse into a single value")


# `__name__` 매처만 뽑는다(라벨 *값* 에 우연히 "dbha:" 가 들어간 셀렉터는 통과시키지 않는다).
_HA_NAME_MATCHER_RE = re.compile(r'__name__\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"')


def ha_validate_selector(selector: str) -> None:
    """컨텍스트 셀렉터가 정규 계열만 고르는지 확인한다.

    정규식 기반의 **보수적 어휘 검사**이며 PromQL 파서가 아니다. 통과한 셀렉터가
    정규 계열만 고른다고 증명하지는 않고, 분명히 위험한 형태(__name__ 제약 없음,
    부정 매처, dbha: 로 고정되지 않은 이름, 레플리카 라벨 고정)를 거부한다.
    """
    matchers = _HA_NAME_MATCHER_RE.findall(selector)
    if not matchers:
        raise AmpConfigError(
            f"ha_canonical context_selector must pin __name__ to {HA_SERIES_PREFIX}* series, "
            f"got {selector!r}; without an explicit __name__ matcher the selector can "
            "return raw per-replica series")
    for op, value in matchers:
        if op in ("!~", "!="):
            raise AmpConfigError(
                f"ha_canonical context_selector uses a negative __name__ matcher ({op}), which "
                f"does not restrict the result to {HA_SERIES_PREFIX}* series")
        literal = value[1:] if value.startswith("^") else value
        if not literal.startswith(HA_SERIES_PREFIX):
            raise AmpConfigError(
                f"ha_canonical context_selector matches __name__{op}\"{value}\", which is not "
                f"anchored to {HA_SERIES_PREFIX}*; raw series double-count replicas")
    for label in HA_REPLICA_LABELS:
        if re.search(rf"\b{label}\s*(=~|!~|!=|=)", selector):
            raise AmpConfigError(
                f"ha_canonical context_selector must not pin the replica label {label!r}; "
                "the canonical series has no replica labels")


def ha_validate_target(target: dict) -> bool:
    """target 의 HA 모드 여부를 돌려주고, 켜져 있으면 식/셀렉터를 검증한다."""
    flag = target.get("ha_canonical", False)
    if isinstance(flag, bool) is False:
        raise AmpConfigError(f"ha_canonical must be a boolean, got {flag!r}")
    if not flag:
        return False
    ha_validate_selector(str(target.get("context_selector") or ""))
    for metric in target.get("metrics") or []:
        mid = metric.get("id")
        ha_validate_expression(metric.get("query"), f"metric {mid!r} query")
        ha_validate_expression(metric.get("timestamp_query"),
                               f"metric {mid!r} timestamp_query", observed_at=True)
    return True


class AmpSourceError(Exception):
    """AMP 트리거 수집 공통 예외."""


class AmpConfigError(AmpSourceError):
    """엔드포인트/리전/대상 정의가 계약을 위반한 경우."""


class AmpResponseError(AmpSourceError):
    """AMP 응답이 실패/경고이거나 해석 불가능한 형태인 경우."""


class AmpSeriesError(AmpResponseError):
    """하나여야 하는 시계열이 여러 개로 돌아온 경우."""


class AmpContextLimitError(AmpResponseError):
    """컨텍스트 시계열 수가 한도를 넘어 절단 없이 중단한 경우."""


class AmpValueError(AmpResponseError):
    """값이 선언된 계약(유한 음이 아닌 수)을 위반한 경우."""


class _DefaultCredentialSession:
    """boto3 기본 체인으로 자격증명을 가져오는 지연 초기화 래퍼."""

    def __init__(self) -> None:
        self._session = None

    def get_credentials(self) -> Any:
        if self._session is None:
            import boto3  # 테스트에서 세션을 주입하면 import 자체가 필요 없다.

            self._session = boto3.Session()
        return self._session.get_credentials()


class _RequestsTransport:
    """``requests`` 기반 기본 HTTP 전송.

    ``requests`` 를 지연 import 하는 이유: 세션을 주입하는 호출자/테스트는 이 경로를
    전혀 쓰지 않으므로, 런타임 전용 의존성 때문에 모듈 import 가 실패하면 안 된다.
    """

    def request(self, method: str, url: str, headers: dict, timeout: float) -> Any:
        import requests

        return requests.request(method=method, url=url, headers=headers, timeout=timeout)


def _series_key(labels: dict[str, Any]) -> str:
    """라벨 집합으로부터 안정적인 시계열 키를 만든다.

    ``metric{k="v",...}#<라벨해시 8자>`` 형태다. 라벨을 정렬해 직렬화하므로 같은
    시계열은 호출/실행 간 항상 같은 키가 되고, 해시는 긴 라벨이 잘려 보일 때도
    서로 다른 시계열을 구분해 준다.
    """
    name = str(labels.get("__name__", ""))
    rest = sorted((str(k), str(v)) for k, v in labels.items() if k != "__name__")
    canonical = name + "{" + ",".join(f'{k}="{v}"' for k, v in rest) + "}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]
    return f"{canonical}#{digest}"


def _metrics_fingerprint(metrics: list[dict[str, Any]]) -> str:
    """메트릭 설정(식/소스시각식/신선도)의 정규화 지문.

    설정이 바뀌면 같은 샘플 시각의 캐시 결과를 재사용해서는 안 된다. 값 계산에 실제로
    영향을 주는 필드만, id 로 정렬해 직렬화한다.
    """
    payload = "|".join(
        f"{m['id']}\x1f{m['query']}\x1f{m['timestamp_query']}\x1f{float(m['max_age_seconds'])!r}"
        for m in sorted(metrics, key=lambda m: m["id"])
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _prefix_hash(series: list[tuple[str, dict[str, Any]]], ts: float, horizon: float) -> str:
    """``[ts - horizon, ts]`` 구간 원시 포인트 전체의 정규화 해시.

    마지막 포인트만 보지 않는 이유: ``rate``/``increase``/``*_over_time`` 값은 구간 안의
    모든 포인트에 의존하므로, 최신 포인트보다 **앞쪽에** 끼어든 지연 샘플도 결과를
    바꾼다. 값은 AMP 가 준 원본 문자열을 그대로 쓰고 시각은 ``repr`` 로 왕복 보장되는
    표현을 써서, 1 비트만 달라도 해시가 변하게 한다.
    """
    low = ts - horizon
    chunks: list[str] = []
    for key, entry in series:
        points = []
        for raw in entry.get("values") or []:
            point_ts, _value = _point(raw)
            if point_ts is None or point_ts > ts or point_ts < low:
                continue
            points.append(f"{point_ts!r}\x1f{raw[1]}")
        if points:
            points.sort()
            chunks.append(key + "\x1e" + "\x1d".join(points))
    chunks.sort()
    return hashlib.sha256("\x1c".join(chunks).encode("utf-8")).hexdigest()[:32]


def _parse_float(raw: Any) -> float | None:
    """Prometheus 가 문자열로 주는 수치를 float 로 바꾼다. 해석 불가면 None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        try:
            return float(raw)
        except ValueError:
            return None
    return None


def _point(point: Any) -> tuple[float | None, float | None]:
    """``[ts, "value"]`` 포인트를 (시각, 값) 으로 분해한다."""
    if not isinstance(point, (list, tuple)) or len(point) != 2:
        return None, None
    ts = _parse_float(point[0])
    if ts is None or not math.isfinite(ts):
        ts = None
    return ts, _parse_float(point[1])


def _fmt_time(ts: float) -> str:
    """instant 쿼리 ``time`` 파라미터(초, 밀리초 해상도)."""
    return f"{ts:.3f}"


class AmpSource:
    """AMP 에서 트리거 판정용 프레임을 뽑아내는 수집 소스."""

    def __init__(
        self,
        endpoint: str,
        region: str,
        session: Any = None,
        max_context_series: int = DEFAULT_MAX_CONTEXT_SERIES,
        seed_lookback_seconds: float = DEFAULT_SEED_LOOKBACK_SECONDS,
        max_cache_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        cache_prefix_seconds: float | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.region = self._validate_region(region)
        self.endpoint = self._validate_endpoint(endpoint, self.region)
        if not isinstance(max_context_series, int) or max_context_series < 1:
            raise AmpConfigError("max_context_series must be a positive int")
        self.max_context_series = max_context_series
        seed = _parse_float(seed_lookback_seconds)
        if seed is None or not math.isfinite(seed) or seed < 0:
            raise AmpConfigError(
                f"seed_lookback_seconds must be a finite number >= 0, got {seed_lookback_seconds!r}"
            )
        self.seed_lookback_seconds = seed
        if isinstance(max_cache_entries, bool) or not isinstance(max_cache_entries, int):
            raise AmpConfigError("max_cache_entries must be an int >= 0 (0 disables the cache)")
        if max_cache_entries < 0:
            raise AmpConfigError("max_cache_entries must be >= 0")
        self.max_cache_entries = max_cache_entries
        if cache_prefix_seconds is None:
            self.cache_prefix_seconds = None
        else:
            # max_age_seconds 와 같은 규약: 숫자 타입만 받는다("120" 같은 문자열 설정은
            # 설정 로더에서 숫자로 변환되어야 하며, 여기서 묵인하지 않는다).
            if isinstance(cache_prefix_seconds, bool) or not isinstance(
                cache_prefix_seconds, (int, float)
            ):
                raise AmpConfigError(
                    f"cache_prefix_seconds must be a number or None, got {cache_prefix_seconds!r}"
                )
            horizon = float(cache_prefix_seconds)
            if not math.isfinite(horizon) or horizon <= 0:
                raise AmpConfigError(
                    "cache_prefix_seconds must be a finite number > 0 (or None to disable "
                    f"the replay cache), got {cache_prefix_seconds!r}"
                )
            self.cache_prefix_seconds = horizon
        self.timeout = timeout

        # 리플레이 캐시: 키 -> (values, observed_at). LRU 는 삽입/접근 순서로 관리한다.
        self._cache: OrderedDict[tuple, tuple[dict, dict]] = OrderedDict()
        self.cache_hits = 0
        self.cache_misses = 0
        self.cache_uncovered = 0   # 프리픽스가 잘려 캐시를 건너뛴 프레임 수

        self._session = session if session is not None else _DefaultCredentialSession()
        if not hasattr(self._session, "get_credentials"):
            raise AmpConfigError("session must provide get_credentials()")
        self._requester = (
            self._session if hasattr(self._session, "request") else _RequestsTransport()
        )

    @property
    def cache_enabled(self) -> bool:
        """캐시 사용 조건: 조회 과거 구간 상한이 명시되고 항목 상한이 1 이상."""
        return self.cache_prefix_seconds is not None and self.max_cache_entries > 0

    # ── 설정 검증 ────────────────────────────────────────────────────

    @staticmethod
    def _validate_region(region: Any) -> str:
        if not isinstance(region, str) or not _REGION_RE.match(region):
            raise AmpConfigError(f"invalid AWS region: {region!r}")
        return region

    @staticmethod
    def _validate_endpoint(endpoint: Any, region: str) -> str:
        """AMP 워크스페이스 엔드포인트만 허용한다.

        SigV4 로 서명한 요청을 임의 호스트로 보내면 서명 헤더(=자격증명 파생물)가
        제3자에게 흘러간다. 따라서 호스트가 해당 리전의 AMP 호스트인지, 경로가
        ``/workspaces/ws-...`` 인지까지 확인하고 그 밖은 전부 거부한다.
        """
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise AmpConfigError("endpoint must be a non-empty string")
        parts = urlsplit(endpoint.strip().rstrip("/"))
        if parts.scheme != "https":
            raise AmpConfigError(f"endpoint must use https: {endpoint!r}")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise AmpConfigError(f"endpoint must not carry userinfo/query/fragment: {endpoint!r}")
        host = (parts.hostname or "").lower()
        if parts.port is not None:
            raise AmpConfigError(f"endpoint must not specify a port: {endpoint!r}")
        allowed = {
            f"aps-workspaces.{region}.amazonaws.com",
            f"aps-workspaces-fips.{region}.amazonaws.com",
            f"aps-workspaces.{region}.api.aws",
            f"aps-workspaces-fips.{region}.api.aws",
            f"aps-workspaces.{region}.amazonaws.com.cn",
        }
        if host not in allowed:
            raise AmpConfigError(
                f"endpoint host {host!r} is not an AMP endpoint for region {region!r}; "
                f"allowed: {sorted(allowed)}"
            )
        if not _WORKSPACE_PATH_RE.match(parts.path):
            raise AmpConfigError(
                f"endpoint path must be /workspaces/ws-<id>, got {parts.path!r}"
            )
        return f"https://{host}{parts.path}"

    @staticmethod
    def _validate_selector(selector: Any) -> str:
        """컨텍스트 셀렉터가 "명시적 instant 벡터 셀렉터"인지 확인한다.

        range 를 뒤에 붙여야 하므로 이미 range/offset/@ 가 붙은 식은 받지 않고,
        대상이 명시되지 않은(라벨 매처 없는) 셀렉터도 받지 않는다. 라벨 매처가
        없으면 워크스페이스 전체를 긁어 다른 서버 신호가 섞인다.
        """
        if not isinstance(selector, str) or not selector.strip():
            raise AmpConfigError("context_selector must be a non-empty string")
        sel = selector.strip()
        for token in _SELECTOR_FORBIDDEN:
            if token in sel:
                raise AmpConfigError(
                    f"context_selector must be a plain vector selector "
                    f"(no range/offset/@): {selector!r}"
                )
        if "{" not in sel or not sel.endswith("}"):
            raise AmpConfigError(
                "context_selector must carry explicit label matchers scoping the target, "
                f"got {selector!r}"
            )
        return sel

    @staticmethod
    def _validate_metrics(metrics: Any) -> list[dict[str, Any]]:
        if not isinstance(metrics, (list, tuple)) or not metrics:
            raise AmpConfigError("target['metrics'] must be a non-empty list")
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for raw in metrics:
            if not isinstance(raw, dict):
                raise AmpConfigError(f"metric definition must be a dict, got {type(raw)!r}")
            mid = raw.get("id")
            if not isinstance(mid, str) or not mid.strip():
                raise AmpConfigError("metric 'id' must be a non-empty string")
            if mid in seen:
                raise AmpConfigError(f"duplicate metric id: {mid!r}")
            seen.add(mid)
            for field in ("query", "timestamp_query"):
                if not isinstance(raw.get(field), str) or not raw[field].strip():
                    raise AmpConfigError(f"metric {mid!r} requires a non-empty {field!r}")
            max_age = raw.get("max_age_seconds")
            if isinstance(max_age, bool) or not isinstance(max_age, (int, float)):
                raise AmpConfigError(f"metric {mid!r} requires numeric max_age_seconds")
            if not math.isfinite(float(max_age)) or float(max_age) <= 0:
                raise AmpConfigError(f"metric {mid!r} max_age_seconds must be > 0")
            out.append(raw)
        return out

    # ── HTTP/SigV4 ───────────────────────────────────────────────────

    def _credentials(self) -> Any:
        creds = self._session.get_credentials()
        if creds is None:
            raise AmpConfigError("no AWS credentials available for AMP SigV4 signing")
        return creds.get_frozen_credentials() if hasattr(creds, "get_frozen_credentials") else creds

    def _request_headers(self, url: str) -> dict:
        """요청 헤더. AMP 는 SigV4 서명이 필수다(서명 없는 소스는 trigger/prometheus.py 가 재정의)."""
        signed = AWSRequest(method="GET", url=url)
        SigV4Auth(self._credentials(), _SIGV4_SERVICE, self.region).add_auth(signed)
        return dict(signed.headers)

    def _instant(self, promql: str, at: float) -> dict[str, Any]:
        """instant 쿼리 1 회. 실패/경고는 예외로 올린다."""
        params = {"query": promql, "time": _fmt_time(at)}
        # prometheus_tools 와 같은 규약: 서명 대상 URL 과 실제 요청 URL 을 동일하게 둔다
        # (requests 에 params 를 다시 넘기면 인코딩이 달라져 서명이 깨진다).
        # 공백은 %20 이어야 한다. urlencode 기본값(quote_plus)의 '+' 는 SigV4 정규 쿼리 문자열과 달라
        # 공백이 든 PromQL("max by (…)")이 AMP 에서 403 InvalidSignature 로 거부된다.
        url = f"{self.endpoint}{_QUERY_PATH}?{urlencode(params, quote_via=quote, safe='')}"
        response = self._requester.request(
            method="GET", url=url, headers=self._request_headers(url), timeout=self.timeout
        )
        status = getattr(response, "status_code", None)
        if status is not None and not 200 <= int(status) < 300:
            body = getattr(response, "text", "")
            raise AmpResponseError(
                f"AMP query failed with HTTP {status}: {str(body)[:300]} (query={promql!r})"
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise AmpResponseError(f"AMP returned non-object payload for query={promql!r}")
        if payload.get("status") != "success":
            raise AmpResponseError(
                f"AMP query status={payload.get('status')!r} "
                f"errorType={payload.get('errorType')!r} error={payload.get('error')!r} "
                f"(query={promql!r})"
            )
        warnings = payload.get("warnings") or []
        if warnings:
            # 경고는 보통 조용한 절단/한도 초과를 뜻한다. 판정 입력으로 쓰지 않는다.
            raise AmpResponseError(f"AMP returned warnings {warnings!r} for query={promql!r}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise AmpResponseError(f"AMP payload has no data object for query={promql!r}")
        return data

    def _scalar(self, data: dict[str, Any], metric_id: str, field: str) -> float | None:
        """단일 스칼라를 꺼낸다. 0 건은 None, 2 건 이상/불명 타입은 예외."""
        result_type = data.get("resultType")
        if result_type == "scalar":
            _, value = _point(data.get("result"))
            return value
        if result_type == "vector":
            result = data.get("result")
            if not isinstance(result, list):
                raise AmpResponseError(f"metric {metric_id!r} {field}: vector result is not a list")
            if not result:
                return None
            if len(result) > 1:
                labels = [s.get("metric", {}) for s in result[:5] if isinstance(s, dict)]
                raise AmpSeriesError(
                    f"metric {metric_id!r} {field} returned {len(result)} series; "
                    f"exactly one is required (sample labels: {labels!r})"
                )
            entry = result[0]
            if not isinstance(entry, dict):
                raise AmpResponseError(f"metric {metric_id!r} {field}: malformed vector entry")
            _, value = _point(entry.get("value"))
            return value
        raise AmpResponseError(
            f"metric {metric_id!r} {field} returned unsupported resultType "
            f"{result_type!r}; expected scalar or single-series vector"
        )

    # ── 수집 ─────────────────────────────────────────────────────────

    def collect(self, target: dict, after: float, now: float) -> list[dict]:
        """``(after, now]`` 구간의 실제 샘플 시각마다 프레임 1 개를 만든다."""
        if not isinstance(target, dict):
            raise AmpConfigError("target must be a dict")
        server_id = target.get("server_id")
        if not isinstance(server_id, str) or not server_id.strip():
            raise AmpConfigError("target['server_id'] must be a non-empty string")
        db_identifier = target.get("db_identifier")
        if not isinstance(db_identifier, str) or not db_identifier.strip():
            raise AmpConfigError("target['db_identifier'] must be a non-empty string")
        selector = self._validate_selector(target.get("context_selector"))
        metrics = self._validate_metrics(target.get("metrics"))
        # opt-in 대상만 HA 정규 계열을 강제한다(기존 자유 질의 의미는 그대로).
        ha_canonical = ha_validate_target(target)

        after_f, now_f = _parse_float(after), _parse_float(now)
        if after_f is None or now_f is None or not math.isfinite(after_f) or not math.isfinite(now_f):
            raise AmpConfigError(f"after/now must be finite epoch seconds, got {after!r}/{now!r}")
        if now_f <= after_f:
            return []

        context_start, series = self._fetch_context_matrix(selector, after_f, now_f)
        if ha_canonical:
            self._reject_replica_series(series)
        timestamps = self._sample_timestamps(series, after_f, now_f)
        if not timestamps:
            return []

        self._prune_cache(server_id, after_f)
        fingerprint = _metrics_fingerprint(metrics)

        frames: list[dict] = []
        for ts in timestamps:
            context = self._context_at(series, ts)
            values, observed_at = self._frame_values(
                server_id, ts, fingerprint, series, context_start, metrics
            )
            frames.append(
                {
                    "server_id": server_id,
                    "timestamp": ts,
                    "values": values,
                    "observed_at": observed_at,
                    "context": context,
                    "raw_ref": {
                        "endpoint": self.endpoint,
                        "selector": selector,
                        "start": after_f,
                        "end": ts,
                        # 컨텍스트는 느린 메트릭 seed 때문에 start 보다 앞에서 시작할 수
                        # 있다. 실제 조회 범위를 숨기지 않고 공개한다.
                        "context_start": context_start,
                    },
                }
            )
        return frames

    @staticmethod
    def _reject_replica_series(series: list[tuple[str, dict[str, Any]]]) -> None:
        """정규 계열에 레플리카 라벨이 남아 있으면 **거부**한다.

        남아 있다는 것은 raw 계열을 보고 있다는 뜻이고, 그대로 쓰면 같은 DB 가 컨텍스트에
        레플리카 수만큼 중복으로 들어가 AI 가 한 신호를 두 번 센다. 여기서 조용히
        합치면(client-side max) rules 와 다른 집계가 생기므로 합치지 않고 실패한다.
        """
        for key, entry in series:
            labels = entry.get("metric") if isinstance(entry.get("metric"), dict) else {}
            present = [lb for lb in HA_REPLICA_LABELS if labels.get(lb)]
            if present:
                raise AmpSeriesError(
                    f"ha_canonical context series {key!r} still carries replica labels "
                    f"{present}; point context_selector at {HA_SERIES_PREFIX}* recorded series "
                    "(do not aggregate raw replicas in the consumer)")

    def _frame_values(
        self,
        server_id: str,
        ts: float,
        fingerprint: str,
        series: list[tuple[str, dict[str, Any]]],
        context_start: float,
        metrics: list[dict[str, Any]],
    ) -> tuple[dict[str, float | None], dict[str, float | None]]:
        """프레임 1 개의 값/소스시각을 구한다. 가능하면 리플레이 캐시를 재사용한다.

        캐시 키에는 ``[ts - cache_prefix_seconds, ts]`` 구간의 **원시 포인트 전체** 해시가
        들어간다. 마지막 포인트보다 앞쪽에 끼어든 지연 샘플도 rate/increase 값을 바꾸기
        때문이다. 조회 범위가 그 구간을 덮지 못하면 캐시를 읽지도 쓰지도 않는다.
        적중하지 않으면 **반드시** AMP 에 질의한다 — 쫓겨나거나 덮이지 않은 항목을
        추정으로 되살리지 않는다(모듈 docstring 경고 4).
        """
        key = None
        if self.cache_enabled:
            horizon = float(self.cache_prefix_seconds)
            if context_start <= ts - horizon:
                key = (server_id, ts, fingerprint, _prefix_hash(series, ts, horizon))
            else:
                # 프리픽스가 잘렸다 — 지연 샘플 유입을 감지할 수 없으므로 캐시를 쓰지 않는다.
                self.cache_uncovered += 1

        if key is not None:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                self.cache_hits += 1
                # 호출자가 프레임을 수정해도 캐시가 오염되지 않도록 복사해서 준다.
                return dict(cached[0]), dict(cached[1])

        self.cache_misses += 1
        values: dict[str, float | None] = {}
        observed_at: dict[str, float | None] = {}
        for metric in metrics:
            value, observed = self._metric_at(metric, ts)
            values[metric["id"]] = value
            observed_at[metric["id"]] = observed

        if key is not None:
            self._cache[key] = (dict(values), dict(observed_at))
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_cache_entries:
                self._cache.popitem(last=False)
        return values, observed_at

    def _prune_cache(self, server_id: str, after: float) -> None:
        """다시 요청될 수 없는 항목(경계가 ``(after, now]`` 이므로 ts <= after)을 버린다."""
        if not self._cache:
            return
        stale = [k for k in self._cache if k[0] == server_id and k[1] <= after]
        for key in stale:
            del self._cache[key]

    def _fetch_context_matrix(
        self, selector: str, after: float, now: float
    ) -> tuple[float, list[tuple[str, dict[str, Any]]]]:
        """``selector[Ns]`` instant 쿼리로 raw matrix 를 1 회 가져온다.

        ``N = max(ceil(now - after), seed_lookback_seconds)`` 다. ``after`` 이전까지
        넓히는 이유는 스크랩 주기가 구간보다 긴 느린 메트릭이 컨텍스트에서 아예
        사라지는 것을 막기 위함이다(모듈 docstring 경고 3). 넓힌 구간의 포인트는
        컨텍스트 스냅샷에만 쓰이고, **프레임 시각으로는 쓰이지 않는다** —
        프레임 시각은 ``(after, now]`` 로 엄격히 걸러 이미 처리한 샘플을 제외한다.

        Returns:
            (실제 조회 시작 시각, [(시계열 키, 시계열), ...])
        """
        window = max(math.ceil(now - after), math.ceil(self.seed_lookback_seconds), 1)
        query = f"{selector}[{window}s]"
        data = self._instant(query, now)
        if data.get("resultType") != "matrix":
            raise AmpResponseError(
                f"context query must return a matrix, got {data.get('resultType')!r}"
            )
        result = data.get("result")
        if not isinstance(result, list):
            raise AmpResponseError("context query matrix result is not a list")
        if len(result) > self.max_context_series:
            raise AmpContextLimitError(
                f"context selector matched {len(result)} series > max_context_series="
                f"{self.max_context_series}; narrow context_selector instead of truncating"
            )
        keyed: list[tuple[str, dict[str, Any]]] = []
        seen: set[str] = set()
        for entry in result:
            if not isinstance(entry, dict):
                raise AmpResponseError("context query returned a malformed series entry")
            labels = entry.get("metric") or {}
            if not isinstance(labels, dict):
                raise AmpResponseError("context series has malformed labels")
            key = _series_key(labels)
            if key in seen:
                raise AmpSeriesError(f"context query returned duplicate series key {key!r}")
            seen.add(key)
            keyed.append((key, entry))
        return now - float(window), keyed

    @staticmethod
    def _sample_timestamps(
        series: list[tuple[str, dict[str, Any]]], after: float, now: float
    ) -> list[float]:
        """matrix 안의 실제 샘플 시각을 모아 ``(after, now]`` 만 남긴다.

        값이 NaN 인 포인트도 스크랩은 실제로 일어났으므로 시각으로는 인정한다.
        반올림/버킷팅은 하지 않으므로 서로 다른 시계열의 스크랩 지터는 각각 별개의
        프레임이 된다(정렬을 만들어내지 않는다).
        """
        stamps: set[float] = set()
        for _key, entry in series:
            points = entry.get("values")
            if points is None:
                continue
            if not isinstance(points, list):
                raise AmpResponseError("context series 'values' is not a list")
            for raw in points:
                ts, _value = _point(raw)
                if ts is None:
                    raise AmpResponseError(f"context series has a malformed sample {raw!r}")
                if after < ts <= now:
                    stamps.add(ts)
        return sorted(stamps)

    def _metric_at(self, metric: dict[str, Any], ts: float) -> tuple[float | None, float | None]:
        """시각 ``ts`` 에서 메트릭 현재값과 소스 시각을 읽고 신선도를 적용한다."""
        metric_id = metric["id"]
        value = self._scalar(self._instant(metric["query"], ts), metric_id, "query")
        observed = self._scalar(
            self._instant(metric["timestamp_query"], ts), metric_id, "timestamp_query"
        )

        if value is not None and math.isfinite(value) and value < 0:
            raise AmpValueError(
                f"metric {metric_id!r} returned negative value {value!r} at {ts!r}; "
                "the contract declares a finite non-negative magnitude — fix the expression"
            )
        if value is not None and not math.isfinite(value):
            # NaN/Inf 는 비교 가능한 크기가 아니다. 0 으로 바꾸지 않고 결측으로 둔다.
            value = None

        if observed is not None and (not math.isfinite(observed) or observed <= 0):
            observed = None
        if observed is None:
            # 소스 시각을 확인할 수 없으면 "현재값"임을 증명할 수 없다.
            return None, None
        if observed > ts:
            # 소스 시각이 샘플 시각보다 미래다 — 시계 오차이거나 timestamp_query 가
            # 이벤트 시각(다음 실행 예정, 만료 예정 등)을 돌려주는 경우다. 어느 쪽이든
            # "이 시점의 현재값"임을 증명하지 못하므로 값은 버리고 시각만 남긴다.
            return None, observed
        if ts - observed > float(metric["max_age_seconds"]):
            # 샘플은 있으나 소스가 만든 시점이 낡았다 — 값만 버리고 시각은 남긴다.
            return None, observed
        return value, observed

    @staticmethod
    def _context_at(
        series: list[tuple[str, dict[str, Any]]], ts: float
    ) -> dict[str, dict[str, float]]:
        """``ts`` 이하 마지막 수치 포인트를 시계열별로 모은 컨텍스트 스냅샷.

        값과 시각 모두 AMP 가 준 원본이다(재샘플링/보간/채움 없음). 수치로 해석할 수
        없는 포인트(NaN/Inf/파싱 불가)는 신호가 아니므로 건너뛴다.

        원시 컨텍스트에는 **음수도 그대로 보존한다**. replica lag 보정, delta/추세,
        여유 공간, 온도류 지표처럼 음수가 정상 의미를 갖는 신호가 있고, 컨텍스트는
        해석 없이 전달하는 자리이기 때문이다. 음이 아닌 수 계약은 판정 입력으로
        쓰이는 ``target['metrics']`` 값에만 적용된다(``_metric_at``).

        ``ts`` 보다 훨씬 과거의 시각이 담길 수 있다(느린 메트릭 seed). 소비자는
        ``timestamp`` 와 프레임 시각의 차이로 신선도를 판단해야 한다.
        """
        context: dict[str, dict[str, float]] = {}
        for key, entry in series:
            latest: tuple[float, float] | None = None
            for raw in entry.get("values") or []:
                point_ts, point_value = _point(raw)
                if point_ts is None or point_ts > ts:
                    continue
                if point_value is None or not math.isfinite(point_value):
                    continue
                if latest is None or point_ts >= latest[0]:
                    latest = (point_ts, point_value)
            if latest is not None:
                context[key] = {"value": latest[1], "timestamp": latest[0]}
        return context


__all__ = [
    "AmpSource",
    "AmpSourceError",
    "AmpConfigError",
    "AmpResponseError",
    "AmpSeriesError",
    "AmpContextLimitError",
    "AmpValueError",
    "DEFAULT_MAX_CONTEXT_SERIES",
    "DEFAULT_SEED_LOOKBACK_SECONDS",
    "DEFAULT_MAX_CACHE_ENTRIES",
    "RECOMMENDED_PAGE_SECONDS",
    "HA_SERIES_PREFIX",
    "HA_OBSERVED_AT_SUFFIX",
    "HA_IDENTITY_LABELS",
    "HA_REPLICA_LABELS",
    "ha_validate_expression",
    "ha_validate_selector",
    "ha_validate_target",
]
