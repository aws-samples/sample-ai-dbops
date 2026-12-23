"""
조사 시간창 (incident window). LLM 없이 Intake 가 한 번 정하고, 이후 모든 단계가 같은 창을 쓴다.

왜 필요한가
  도구가 '지금부터 N분'으로 조회하면 이미 끝난 장애·간헐 급등·"어제 배치 후" 같은 질문에서 원인 구간을
  보지 못한다. 기준선도 '직전 1시간'이면 장애가 길 때 장애 구간이 기준선에 섞인다.

정하는 법 (anchor = 증상이 보인 시각)
  1. 입력 incident_time (콘솔·CLI 에서 사람이 준 시각, ISO 8601)
  2. CloudWatch 알람 state.timestamp (ALARM 으로 바뀐 시각)
  3. 둘 다 없으면 접수 시각(now)
  창    : [anchor - PRE_MINUTES, now]
  기준선: [창 시작 - BASELINE_MINUTES, 창 시작]   (장애 구간이 섞이지 않는 직전 구간)
  anchor 가 미래면 now, MAX_LOOKBACK 보다 오래면 잘라 내고 note 에 남긴다.
"""

from datetime import datetime, timedelta, timezone

PRE_MINUTES = 30
BASELINE_MINUTES = 60
MAX_LOOKBACK = timedelta(days=7)        # PI 무료 보존 기간, CloudWatch 1분 해상도 보존(15일) 안쪽
MAX_TOOL_RANGE = timedelta(days=7)      # 도구 1회 조회 범위 상한 (hook 이 강제)
FMT = "%Y-%m-%dT%H:%M:%SZ"


def parse_ts(value) -> datetime | None:
    """ISO 8601 (Z 또는 +00:00) 또는 epoch 초 → aware UTC datetime. 못 읽으면 None."""
    if value is None or value == "":
        return None
    # 범위를 벗어난 epoch(아주 큰 수)는 OverflowError/OSError 가 나므로 읽지 못한 값으로 처리한다
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        s = str(value).strip()
        if s.isdigit():
            return datetime.fromtimestamp(int(s), tz=timezone.utc)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(FMT)


def build_window(event: dict, now: datetime | None = None) -> dict:
    """Intake 입력 → 조사 시간창."""
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    notes = []
    anchor, source = None, "received"
    if event.get("incident_time"):
        anchor = parse_ts(event["incident_time"])
        if anchor:
            source = "user"
        else:
            notes.append(f"incident_time '{str(event['incident_time'])[:40]}' 을 읽지 못해 접수 시각을 씀")
    if anchor is None and isinstance(event.get("alarm"), dict):
        anchor = parse_ts((event["alarm"].get("state") or {}).get("timestamp"))
        if anchor:
            source = "alarm"
    if anchor is None:
        anchor = now
    if anchor > now:
        notes.append("anchor 가 미래라 접수 시각으로 바꿈")
        anchor = now
    if now - anchor > MAX_LOOKBACK:
        notes.append(f"anchor 가 {MAX_LOOKBACK.days}일보다 오래돼 {MAX_LOOKBACK.days}일 전으로 자름")
        anchor = now - MAX_LOOKBACK
    anchor = anchor.replace(microsecond=0)
    start = anchor - timedelta(minutes=PRE_MINUTES)
    base_start = start - timedelta(minutes=BASELINE_MINUTES)
    return {"anchor": fmt(anchor), "anchor_source": source, "start": fmt(start), "end": fmt(now),
            "baseline_start": fmt(base_start), "baseline_end": fmt(start),
            "minutes": int((now - start).total_seconds() // 60), "note": "; ".join(notes)}


def minutes_since(ts: str, now: datetime | None = None) -> int:
    """창 시작부터 지금까지 분 (PromQL 범위 계산용, 최소 1)."""
    now = now or datetime.now(timezone.utc)
    dt = parse_ts(ts)
    return max(1, int((now - dt).total_seconds() // 60)) if dt else 1
