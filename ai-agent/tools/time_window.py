"""
진단 도구의 조회 구간 해석 (start_time / end_time).

조사 단계에서는 hook 이 시간 의존 도구에 incident_window 기준의 명시 구간을 요구한다.
도구 자체는 구간이 없으면 예전처럼 '지금부터 N분'을 쓴다 (Health Check·수동 호출 호환).
"""

from datetime import datetime, timedelta, timezone

MAX_RANGE = timedelta(days=7)          # 1회 조회 범위 상한
MAX_AGE = timedelta(days=15)           # CloudWatch 1분 해상도 보존 기간
FUTURE_SLACK = timedelta(minutes=5)


def parse(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        try:
            if s.isdigit():
                return datetime.fromtimestamp(int(s), tz=timezone.utc)
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except (ValueError, OverflowError, OSError) as e:   # 범위를 벗어난 epoch 포함
            raise ValueError(f"시각 '{s[:40]}' 을 읽을 수 없습니다 (ISO 8601, 예: 2026-11-09T12:00:00Z)") from e
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def resolve(start_time=None, end_time=None, default_minutes: int = 15,
            now: datetime | None = None) -> tuple[datetime, datetime]:
    """→ (start, end). 잘못된 구간이면 ValueError."""
    now = now or datetime.now(timezone.utc)
    start, end = parse(start_time), parse(end_time)
    if end is None:
        end = now
    if end > now + FUTURE_SLACK:
        raise ValueError("end_time 이 미래입니다")
    end = min(end, now)
    if start is None:
        start = end - timedelta(minutes=default_minutes)
    if start >= end:
        raise ValueError("start_time 은 end_time 보다 앞이어야 합니다")
    if end - start > MAX_RANGE:
        raise ValueError(f"조회 구간은 {MAX_RANGE.days}일 이하여야 합니다")
    if now - start > MAX_AGE:
        raise ValueError(f"start_time 은 최근 {MAX_AGE.days}일 안이어야 합니다")
    return start, end


def period_for(start: datetime, end: datetime, max_points: int = 500, floor: int = 60) -> int:
    """CloudWatch/PI Period(초): 포인트 수가 max_points 를 넘지 않는 60 의 배수."""
    secs = (end - start).total_seconds()
    p = max(floor, int(secs // max_points) + 1)
    return ((p + 59) // 60) * 60
