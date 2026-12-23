"""
T1 저비용 트리거 규칙 엔진 (stdlib 전용, 순수 함수).

AI DBOps(T2, Bedrock) 호출 **전** 단계에서 메트릭 1건의 발동 여부와
서버별 딥다이브/제외 시간대를 판정한다. 외부 호출·I/O·로깅 없음.

설계 근거: 사용자 확정 사항(2026-10-18)
  - 상승형: ``현재값 >= min AND (절대 임계치 OR 상대 증가율)`` — OR 고정, AND 아님.
  - 감소형: 현재값 min 게이트를 적용하지 않는다(실측 0 포함 감지).
  - 비교 기준값이 0이거나 판정에 필요한 데이터가 없으면 **해당 메트릭의 일반
    트리거 판정 전체를 건너뛴다. 절대 임계치 분기도 살려 두지 않는다**
    (2026-10-18 사용자 최종 확정). 결측을 0 등으로 보정하지 않는다.
  - ``max``(SNS 상한 경보)와 ``cooldown_seconds``는 규칙 스키마에 포함하지만
    판정 결과(reason)로 반환하지 않는다. 쿨다운·SNS 발송 간격·알림 라우팅은
    이 모듈이 아니라 디스패처가 소유한다. 따라서 기준값이 무효여도 ``max``
    경보 경로는 이 함수의 빈 결과와 무관하게 현재값만으로 독립 판정된다.

명세로 확정한 세부(사용자 미확정 영역은 여기서 고정하고 문서화한다):
  - 유효한 비교 기준값(유한한 양수)은 ``absolute`` 전용 규칙에도 전제 조건이다.
    따라서 수집 시작 직후·기준 구간 결측처럼 기준값이 없는 첫 샘플은 절대
    임계치를 넘어도 일반 LLM 트리거를 만들지 않는다(워밍업 1구간). 이는 사용자
    최종 확정의 직접 귀결이며, 상한 경보가 필요한 값은 ``max`` SNS 경로가
    기준값 없이도 통지한다.
  - 측정값(current/baseline)이 잘못된 경우는 예외가 아니라 **빈 결과**로 skip한다.
    설정(rule/config)이 잘못된 경우만 ``RuleConfigError``를 던진다.
  - 경계는 모두 ``>=`` 이며, 부동소수 오차로 정확히 임계치인 사례가 누락되지 않게
    상대 비율 비교에만 미세 허용오차(rel_tol=1e-9)를 둔다.
  - 시간 구간은 모두 반열림 ``[start, end)``.
  - 자정을 넘는 반복 구간은 **시작 요일에 귀속**된다(mon 22:00-02:00 = 월 22:00 ~ 화 02:00).
  - ``now``는 반드시 timezone-aware 여야 하며, 설정의 IANA 타임존으로 변환해
    판정한다. 평가기 머신의 로컬 타임존을 암시적으로 쓰지 않는다.
  - **절대 구간**(딥다이브 ``periods``, 일회성 제외 창)은 지역시각을 설정
    타임존으로 해석해 **UTC 순간(instant)** 으로 환산한 뒤 비교한다. DST 전환으로
    존재하지 않는 지역시각(봄 gap)은 조용히 밀지 않고 설정 오류로 거부하며,
    두 번 나타나는 지역시각(가을 fold)은 ``fold=0``(전환 전 오프셋, 첫 번째
    통과)으로 해석한다.
  - **반복 창**(``HH:MM`` + 요일)은 성질상 지역 벽시계 기준이다. 따라서 DST 전환일에
    해당 벽시계 구간은 실제 길이가 1시간 늘거나 줄 수 있고, fold 구간의 벽시계는
    두 번 모두 창 안으로 판정된다.
"""

from __future__ import annotations

import math
from datetime import datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "RuleConfigError",
    "REASON_ABSOLUTE",
    "REASON_INCREASE",
    "REASON_DECREASE",
    "evaluate",
    "validate_rule",
    "validate_schedules",
    "is_deep_dive",
    "is_excluded",
]

REASON_ABSOLUTE = "absolute"
REASON_INCREASE = "increase"
REASON_DECREASE = "decrease"

# 규칙 스키마
_RULE_KEYS = frozenset(
    {"min", "absolute", "increase_percent", "decrease_percent", "cooldown_seconds", "max"}
)
_TRIGGER_KEYS = ("absolute", "increase_percent", "decrease_percent", "max")
_POSITIVE_KEYS = frozenset({"increase_percent", "decrease_percent"})

# 일정 스키마
_SCHEDULE_KEYS = frozenset({"timezone", "servers"})
_PERIOD_KEYS = frozenset({"start", "end"})
_RECURRING_KEYS = frozenset({"start", "end", "days"})
_ONESHOT_KEYS = frozenset({"start_at", "end_at"})
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAILY = "daily"

# 정확히 임계치인 값이 부동소수 오차로 탈락하지 않게 하는 허용오차.
_REL_TOL = 1e-9
_ABS_TOL = 1e-12


class RuleConfigError(ValueError):
    """규칙/일정 설정이 잘못된 경우. ``ValueError`` 로도 잡힌다."""


# ─────────────────────────────────────────────────────────────────────
# 공통 헬퍼
# ─────────────────────────────────────────────────────────────────────


def _is_valid_number(value: Any) -> bool:
    """측정값으로 쓸 수 있는 유한 실수인지. bool 은 숫자로 보지 않는다."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _at_or_above(value: float, threshold: float) -> bool:
    """``value >= threshold``, 단 부동소수 오차 범위의 동일값은 충족으로 본다."""
    return value >= threshold or math.isclose(
        value, threshold, rel_tol=_REL_TOL, abs_tol=_ABS_TOL
    )


# ─────────────────────────────────────────────────────────────────────
# 규칙 검증 / 판정
# ─────────────────────────────────────────────────────────────────────


def validate_rule(rule: dict) -> None:
    """메트릭 규칙 1건을 검증한다. 문제가 있으면 ``RuleConfigError``.

    허용 키: ``min``(기본 0), ``absolute``, ``increase_percent``,
    ``decrease_percent``, ``cooldown_seconds``, ``max``. 알 수 없는 키는 거부한다
    (오타가 조용히 무시되어 임계치가 없는 규칙이 되는 것을 막는다).

    값은 유한한 int/float 이어야 하고 ``bool`` 은 거부한다.
    모든 값은 0 이상이어야 하고, 증가/감소율은 0 초과여야 한다. 대상 메트릭
    (CPU 사용률, QPS, 커넥션/락 수 등)은 음수를 갖지 않으므로 음수 임계치는
    설정 오류로 거부한다.
    발동 조건(``absolute``/``increase_percent``/``decrease_percent``/``max``)이
    하나도 없는 규칙은 영원히 발동하지 않으므로 거부한다.
    """
    if not isinstance(rule, dict):
        raise RuleConfigError(f"rule must be a dict, got {type(rule).__name__}")

    unknown = sorted(set(rule) - _RULE_KEYS)
    if unknown:
        raise RuleConfigError(f"unknown rule key(s): {', '.join(unknown)}")

    for key, value in rule.items():
        if not _is_valid_number(value):
            raise RuleConfigError(
                f"rule[{key!r}] must be a finite number, got {value!r}"
            )
        if key in _POSITIVE_KEYS and value <= 0:
            raise RuleConfigError(f"rule[{key!r}] must be > 0, got {value!r}")
        if value < 0:
            raise RuleConfigError(f"rule[{key!r}] must be >= 0, got {value!r}")

    if not any(key in rule for key in _TRIGGER_KEYS):
        raise RuleConfigError(
            "rule needs at least one of: " + ", ".join(_TRIGGER_KEYS)
        )


def evaluate(
    rule: dict, current: float | None, baseline: float | None
) -> list[str]:
    """규칙 1건을 평가해 충족된 사유 목록을 반환한다(OR, 빈 목록이면 미발동).

    Args:
        rule: :func:`validate_rule` 스키마를 만족하는 규칙.
        current: 현재 수집값. ``None``/비유한/bool 이면 판정 자체를 건너뛴다.
        baseline: 비교 기준값(기본: 직전 1분 평균). ``None``/비유한/bool/0/음수면
            **절대 임계치를 포함한 판정 전체**를 건너뛴다(빈 목록). SNS ``max``
            경보는 이 함수를 거치지 않으므로 영향을 받지 않는다.

    Returns:
        ``["absolute", "increase", "decrease"]`` 의 부분집합(항상 이 순서).
        쿨다운·제외 시간·SNS ``max`` 경보는 호출자(디스패처)가 처리한다.

    Raises:
        RuleConfigError: 규칙 설정이 잘못된 경우.
    """
    validate_rule(rule)

    if not _is_valid_number(current):
        return []

    # 기준값이 0·음수·결측·비유한이면 이 메트릭의 일반 트리거 판정 전체를 건너뛴다.
    # 절대 임계치 분기도 살리지 않는다(2026-10-18 사용자 최종 확정).
    if not _is_valid_number(baseline) or baseline <= 0:
        return []

    minimum = rule.get("min", 0)
    reasons: list[str] = []

    # 1) 절대 임계치 — 현재값만 비교하되, 위 기준값 유효성 전제를 통과한 경우만.
    if "absolute" in rule and current >= minimum and _at_or_above(
        current, rule["absolute"]
    ):
        reasons.append(REASON_ABSOLUTE)

    # 2) 상대 판정 — 음수 현재값은 측정 오류로 보고 비율을 계산하지 않는다.
    if current >= 0:
        if "increase_percent" in rule and current >= minimum:
            increase_pct = (current - baseline) / baseline * 100.0
            if _at_or_above(increase_pct, rule["increase_percent"]):
                reasons.append(REASON_INCREASE)

        # 감소형은 현재값 min 게이트를 적용하지 않는다(사용자 확정).
        if "decrease_percent" in rule:
            decrease_pct = (baseline - current) / baseline * 100.0
            if _at_or_above(decrease_pct, rule["decrease_percent"]):
                reasons.append(REASON_DECREASE)

    return reasons


# ─────────────────────────────────────────────────────────────────────
# 일정(딥다이브 / 제외 시간대) 검증
# ─────────────────────────────────────────────────────────────────────


def _require_zone(config: Any) -> ZoneInfo:
    if not isinstance(config, dict):
        raise RuleConfigError(f"config must be a dict, got {type(config).__name__}")
    unknown = sorted(set(config) - _SCHEDULE_KEYS)
    if unknown:
        raise RuleConfigError(f"unknown config key(s): {', '.join(unknown)}")
    if "timezone" not in config:
        raise RuleConfigError("config['timezone'] is required (IANA name)")
    name = config["timezone"]
    if not isinstance(name, str) or not name.strip():
        raise RuleConfigError(f"config['timezone'] must be an IANA name, got {name!r}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise RuleConfigError(f"unknown IANA timezone: {name!r}") from exc


def _parse_local(value: Any, where: str) -> datetime:
    """오프셋 없는 ISO-8601 지역시각 문자열을 naive datetime 으로 파싱."""
    if not isinstance(value, str):
        raise RuleConfigError(f"{where} must be an ISO-8601 string, got {value!r}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise RuleConfigError(f"{where} is not valid ISO-8601: {value!r}") from exc
    if parsed.tzinfo is not None:
        raise RuleConfigError(
            f"{where} must not carry an offset; local time is interpreted "
            f"in config['timezone']: {value!r}"
        )
    return parsed


def _parse_clock(value: Any, where: str) -> time:
    if not isinstance(value, str):
        raise RuleConfigError(f"{where} must be a 'HH:MM' string, got {value!r}")
    try:
        parsed = time.fromisoformat(value)
    except ValueError as exc:
        raise RuleConfigError(f"{where} is not a valid 'HH:MM' time: {value!r}") from exc
    if parsed.tzinfo is not None:
        raise RuleConfigError(f"{where} must not carry an offset: {value!r}")
    return parsed


def _validate_days(days: Any, where: str) -> frozenset[str]:
    if not isinstance(days, list) or not days:
        raise RuleConfigError(f"{where} must be a non-empty list of weekdays")
    for day in days:
        if not isinstance(day, str):
            raise RuleConfigError(f"{where} entries must be strings, got {day!r}")
    lowered = [d.lower() for d in days]
    if _DAILY in lowered:
        if len(set(lowered)) != 1:
            raise RuleConfigError(f"{where}: 'daily' cannot be combined with weekdays")
        return frozenset(_WEEKDAYS)
    bad = sorted(set(lowered) - set(_WEEKDAYS))
    if bad:
        raise RuleConfigError(f"{where}: unknown day(s) {', '.join(bad)}")
    return frozenset(lowered)


def _validate_period(
    period: Any, where: str, zone: ZoneInfo | None = None
) -> tuple[datetime, datetime]:
    if not isinstance(period, dict):
        raise RuleConfigError(f"{where} must be a dict, got {type(period).__name__}")
    unknown = sorted(set(period) - _PERIOD_KEYS)
    if unknown:
        raise RuleConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")
    missing = sorted(_PERIOD_KEYS - set(period))
    if missing:
        raise RuleConfigError(f"{where}: missing key(s) {', '.join(missing)}")
    start = _parse_local(period["start"], f"{where}['start']")
    end = _parse_local(period["end"], f"{where}['end']")
    if not start < end:
        raise RuleConfigError(f"{where}: 'start' must be earlier than 'end'")
    if zone is not None:
        _to_instant(start, zone, f"{where}['start']")
        _to_instant(end, zone, f"{where}['end']")
    return start, end


def _validate_window(
    window: Any, where: str, zone: ZoneInfo | None = None
) -> dict[str, Any]:
    """제외 창 1건 검증. 반복(start/end/days) 또는 일회성(start_at/end_at)."""
    if not isinstance(window, dict):
        raise RuleConfigError(f"{where} must be a dict, got {type(window).__name__}")
    keys = set(window)
    recurring = bool(keys & _RECURRING_KEYS)
    oneshot = bool(keys & _ONESHOT_KEYS)
    if recurring and oneshot:
        raise RuleConfigError(
            f"{where}: mixes recurring (start/end/days) and one-shot "
            f"(start_at/end_at) fields"
        )
    if oneshot:
        unknown = sorted(keys - _ONESHOT_KEYS)
        if unknown:
            raise RuleConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")
        missing = sorted(_ONESHOT_KEYS - keys)
        if missing:
            raise RuleConfigError(f"{where}: missing key(s) {', '.join(missing)}")
        start_at = _parse_local(window["start_at"], f"{where}['start_at']")
        end_at = _parse_local(window["end_at"], f"{where}['end_at']")
        if not start_at < end_at:
            raise RuleConfigError(f"{where}: 'start_at' must be earlier than 'end_at'")
        if zone is not None:
            _to_instant(start_at, zone, f"{where}['start_at']")
            _to_instant(end_at, zone, f"{where}['end_at']")
        return {"kind": "oneshot", "start_at": start_at, "end_at": end_at}
    if recurring:
        unknown = sorted(keys - _RECURRING_KEYS)
        if unknown:
            raise RuleConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")
        missing = sorted(_RECURRING_KEYS - keys)
        if missing:
            raise RuleConfigError(f"{where}: missing key(s) {', '.join(missing)}")
        start = _parse_clock(window["start"], f"{where}['start']")
        end = _parse_clock(window["end"], f"{where}['end']")
        if start == end:
            raise RuleConfigError(
                f"{where}: 'start' == 'end' is ambiguous (empty vs 24h); "
                f"use '00:00'-'23:59' or two windows instead"
            )
        return {
            "kind": "recurring",
            "start": start,
            "end": end,
            "days": _validate_days(window["days"], f"{where}['days']"),
        }
    raise RuleConfigError(
        f"{where}: needs either start/end/days (recurring) or "
        f"start_at/end_at (one-shot)"
    )


def validate_schedules(config: dict, deep_dive: bool = False) -> None:
    """딥다이브/제외 시간대 설정을 검증한다. 문제가 있으면 ``RuleConfigError``.

    두 설정의 공통 형태는 ``{'timezone': <IANA>, 'servers': [...]}`` 이고,
    서버 항목은 ``server_id`` 와

      - ``deep_dive=True``: ``periods`` = ``[{'start': ISO, 'end': ISO}, ...]``
      - ``deep_dive=False``: ``windows`` = 반복 ``{'start':'HH:MM','end':'HH:MM',
        'days':[...]}`` 또는 일회성 ``{'start_at': ISO, 'end_at': ISO}`` 목록

    을 갖는다. 시각 문자열은 오프셋 없는 지역시각이며 ``timezone`` 으로 해석한다.
    알 수 없는 키는 모두 거부하고, DST gap 에 해당하는(존재하지 않는) 지역시각도
    거부한다. 같은 ``server_id`` 가 여러 번 나오거나
    구간이 서로 겹치는 것은 허용하며 합집합(OR)으로 해석한다.
    """
    zone = _require_zone(config)
    if "servers" not in config:
        raise RuleConfigError("config['servers'] is required")
    servers = config["servers"]
    if not isinstance(servers, list):
        raise RuleConfigError("config['servers'] must be a list")

    entry_key = "periods" if deep_dive else "windows"
    allowed = frozenset({"server_id", entry_key})

    for index, server in enumerate(servers):
        where = f"servers[{index}]"
        if not isinstance(server, dict):
            raise RuleConfigError(f"{where} must be a dict, got {type(server).__name__}")
        unknown = sorted(set(server) - allowed)
        if unknown:
            raise RuleConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")
        server_id = server.get("server_id")
        if not isinstance(server_id, str) or not server_id.strip():
            raise RuleConfigError(f"{where}['server_id'] must be a non-empty string")
        if entry_key not in server:
            raise RuleConfigError(f"{where}['{entry_key}'] is required")
        entries = server[entry_key]
        if not isinstance(entries, list) or not entries:
            raise RuleConfigError(f"{where}['{entry_key}'] must be a non-empty list")
        for j, entry in enumerate(entries):
            item_where = f"{where}['{entry_key}'][{j}]"
            if deep_dive:
                _validate_period(entry, item_where, zone)
            else:
                _validate_window(entry, item_where, zone)


# ─────────────────────────────────────────────────────────────────────
# 시간대 판정
# ─────────────────────────────────────────────────────────────────────


def _require_aware(now: Any) -> datetime:
    """``now`` 가 timezone-aware 인지 확인하고 그대로 반환한다."""
    if not isinstance(now, datetime):
        raise RuleConfigError(f"now must be a datetime, got {type(now).__name__}")
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise RuleConfigError(
            "now must be timezone-aware (UTC recommended); the machine's local "
            "timezone is never assumed"
        )
    return now


def _local_wall_clock(now: datetime, zone: ZoneInfo) -> datetime:
    """aware ``now`` 를 설정 타임존의 naive 지역 벽시계로 변환한다."""
    return now.astimezone(zone).replace(tzinfo=None)


def _to_instant(naive: datetime, zone: ZoneInfo, where: str) -> datetime:
    """naive 지역시각을 UTC 순간으로 환산한다.

    DST gap(존재하지 않는 지역시각)은 ``RuleConfigError`` 로 거부한다. 중복되는
    지역시각은 ``fold=0``(전환 전 오프셋)으로 해석한다.
    """
    localized = naive.replace(tzinfo=zone, fold=0)
    instant = localized.astimezone(timezone.utc)
    if instant.astimezone(zone).replace(tzinfo=None) != naive:
        raise RuleConfigError(
            f"{where}: local time {naive.isoformat()} does not exist in "
            f"{zone.key} (DST gap); choose a time outside the transition"
        )
    return instant


def _entries_for(config: dict, server_id: str, key: str) -> list[Any]:
    out: list[Any] = []
    for server in config["servers"]:
        if server["server_id"] == server_id:
            out.extend(server[key])
    return out


def is_deep_dive(server_id: str, now: datetime, config: dict) -> bool:
    """``now`` 시점에 ``server_id`` 가 기간 한정 딥다이브 대상인지.

    구간은 반열림 ``[start, end)`` 이고, 지역시각을 UTC 순간으로 환산해 비교한다
    (모듈 docstring의 DST 규칙 적용). 만료되면 자동으로 ``False`` 가 되어 일반 모드로 복귀한다.
    딥다이브는 제외 시간대보다 우선한다(우선순위 적용은 디스패처 책임).
    """
    validate_schedules(config, deep_dive=True)
    zone = _require_zone(config)
    instant = _require_aware(now).astimezone(timezone.utc)
    for period in _entries_for(config, server_id, "periods"):
        start, end = _validate_period(period, "periods[]")
        if (
            _to_instant(start, zone, "periods[]['start']")
            <= instant
            < _to_instant(end, zone, "periods[]['end']")
        ):
            return True
    return False


def _recurring_contains(window: dict[str, Any], local: datetime) -> bool:
    start: time = window["start"]
    end: time = window["end"]
    days: frozenset[str] = window["days"]
    today = _WEEKDAYS[local.weekday()]
    clock = local.time()

    if end > start:
        return today in days and start <= clock < end

    # 자정을 넘는 구간: 시작 요일에 귀속된다.
    if today in days and clock >= start:
        return True
    yesterday = _WEEKDAYS[(local.weekday() - 1) % 7]
    return yesterday in days and clock < end


def is_excluded(server_id: str, now: datetime, config: dict) -> bool:
    """``now`` 시점에 ``server_id`` 가 분석/알림 제외 시간대인지.

    반복 창(요일별 또는 ``daily``, 지역 벽시계)과 일회성 창(점검 등, UTC 순간
    환산)을 모두 지원하며 겹치는 창은 합집합이다. 반열림 ``[start, end)``,
    자정을 넘는 반복 창은 시작 요일에 귀속된다. 제외는 분석/알림 억제 신호일 뿐이며 메트릭 수집
    중단을 뜻하지 않는다.
    """
    validate_schedules(config, deep_dive=False)
    zone = _require_zone(config)
    aware = _require_aware(now)
    instant = aware.astimezone(timezone.utc)
    local = _local_wall_clock(aware, zone)
    for raw in _entries_for(config, server_id, "windows"):
        window = _validate_window(raw, "windows[]")
        if window["kind"] == "oneshot":
            if (
                _to_instant(window["start_at"], zone, "windows[]['start_at']")
                <= instant
                < _to_instant(window["end_at"], zone, "windows[]['end_at']")
            ):
                return True
        elif _recurring_contains(window, local):
            return True
    return False
