"""
Health Check 단계 (FR-HC). Step Functions Map 이 check 하나마다 run_check 를 호출하고,
summarize 가 결과를 모아 Investigation 입력을 만든다.

원칙
  - 결측·권한 오류·미지원은 0 이나 OK 로 바꾸지 않는다 → UNKNOWN + 사유 (FR-HC-04)
  - 원시 결과는 S3 에 두고 요약만 다음 단계로 넘긴다 (FR-HC-07, raw_ref)
  - 순간 값만 보면 주기적으로 오르내리는 부하(예: 20분마다 5분 CPU 급등)를 놓친다.
    그래서 조사 구간에서 가장 나빴던 값(peak)도 같은 임계로 판정한다. value 는 현재 값 그대로 둔다
  - 조사 구간 = Intake 가 정한 시간창(ctx.window, window.py). 창이 없으면(이전 입력) 최근 15분.
    기준선(baseline_1h)은 창 시작 직전 1시간, 전주 기준선은 anchor 의 1주 전이다.
    → 장애가 길어도 기준선에 장애 구간이 섞이지 않고, 이미 끝난 장애도 창 안의 최악값으로 잡힌다.
  - 조치 후 재점검(phase=verify)은 '지금' 상태만 본다. 창이나 최근 15분 최악값을 쓰면
    조치 전 급등이 남아 NOT_IMPROVED 로 잘못 판정된다.
"""

import json
import time
from datetime import datetime, timedelta, timezone

import boto3

from checks import CHECKS, GRADE_TIERS, apply_grade, for_target, required_tier
from common import call_tool, journal_put, load_cases, load_grade_thresholds, language_fields, s3_put_json, step_log
from window import minutes_since, parse_ts

SUMMARY_LIMIT = 32 * 1024     # Investigation 에 넘기는 health check 요약 상한 (FR-HC-07)
CATALOG_LIMIT = 8 * 1024      # 케이스 카탈로그 요약 상한 (대화에 남아 매 턴 다시 전송되므로 작게)
STALE_SECONDS = 180
CW_STALE_SECONDS = 600        # CloudWatch 1분 지표는 보통 1~3분 늦게 보인다. 10분 넘게 없으면 stale
PEAK_WINDOW = "15m"           # 시간창이 없을 때 최근 구간 최악값을 보는 창
MAX_PEAK_MINUTES = 7 * 1440   # PromQL subquery 상한 (window.MAX_LOOKBACK 과 같음)


def _span(ctx: dict) -> dict:
    """이번 점검이 보는 구간. 반환 키
      peak_min    : 최악값을 볼 분 (None 이면 최악값 판정 안 함 = 조치 후 재점검)
      label       : 노트에 쓰는 구간 이름
      base_offset : 1시간 기준선을 끝내는 시점 (지금으로부터 분)
      week_offset : 전주 기준선 offset (분)
      onset_min   : onset 을 찾을 거리 (분)"""
    if ctx.get("_phase") == "verify":
        return {"peak_min": None, "label": "", "base_offset": 5, "week_offset": 7 * 1440, "onset_min": 180}
    w = ctx.get("window") or {}
    if not w.get("start"):
        return {"peak_min": 15, "label": f"최근 {PEAK_WINDOW}", "base_offset": 5, "week_offset": 7 * 1440,
                "onset_min": 180}
    span = min(minutes_since(w["start"]), MAX_PEAK_MINUTES)
    return {"peak_min": span, "label": f"조사 구간({w['start']}~)", "base_offset": span,
            "week_offset": 7 * 1440 + minutes_since(w.get("anchor") or w["start"]),
            "onset_min": max(180, span + 60)}


# ───────────────────────────── 치환 / 조회 ─────────────────────────────

def render(text: str, ctx: dict) -> str:
    return text.format(**ctx)


def _render_args(args: dict, ctx: dict) -> dict:
    out = {}
    for k, v in args.items():
        out[k] = v.format(**ctx) if isinstance(v, str) else v
    return out


def _scalar(result: dict) -> tuple[float | None, str | None]:
    """instant 쿼리 결과 → (값, 오류). 시계열이 없으면 (None, None)."""
    if "error" in result:
        return None, str(result["error"])[:300]
    series = result.get("result") or []
    if not series:
        return None, None
    try:
        v = float(series[0]["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None, "unparseable"
    return (None, "nan") if v != v or v in (float("inf"), float("-inf")) else (v, None)


def _promql(expr: str) -> tuple[float | None, str | None, dict]:
    raw = call_tool("query_prometheus", {"promql": expr})
    v, err = _scalar(raw)
    return v, err, raw


def _judge(check: dict, value: float, b1h: float | None) -> tuple[str, str]:
    reasons = []
    op_th = check.get("abnormal")
    if op_th:
        op, th = op_th
        if (op == ">=" and value >= th) or (op == "<" and value < th):
            reasons.append(f"임계 {op} {th}")
    ratio = check.get("ratio")
    if ratio and b1h is not None and b1h > 0:
        k, floor = ratio
        if value >= floor and value >= k * b1h:
            reasons.append(f"직전 1시간 평균 대비 {value / b1h:.1f}배")
    return ("ABNORMAL", ", ".join(reasons)) if reasons else ("OK", "")


# ───────────────────────────── check 종류별 실행 ─────────────────────────────

def _run_collector(check: dict, ctx: dict) -> dict:
    expr = render(check["expr"], ctx)
    up, err, raw = _promql(f"max({expr})")
    age, _, _ = _promql(f"time() - max(timestamp({expr}))")
    if err:
        return {"status": "UNKNOWN", "note": f"query_error: {err}", "raw": raw}
    if up is None:
        return {"status": "UNKNOWN", "note": "no_data: exporter 시계열 없음", "raw": raw}
    if up < 1:
        return {"status": "ABNORMAL", "value": up, "note": "exporter_down: DB 접속 실패", "raw": raw}
    if age is not None and age > STALE_SECONDS:
        return {"status": "UNKNOWN", "value": up, "note": f"stale: 최신 샘플 {int(age)}초 전", "raw": raw}
    return {"status": "OK", "value": up, "note": f"최신 샘플 {int(age or 0)}초 전", "raw": raw}


def _run_promql(check: dict, ctx: dict) -> dict:
    expr = render(check["expr"], ctx)
    value, err, raw = _promql(expr)
    if err:
        return {"status": "UNKNOWN", "note": f"query_error: {err}", "raw": raw, "query": expr}
    if value is None:
        return {"status": "UNKNOWN", "note": "no_data: 시계열 없음", "raw": raw, "query": expr}
    sp = _span(ctx)
    b1h, _, _ = _promql(f"avg_over_time(({expr})[1h:1m] offset {sp['base_offset']}m)")
    b1w, _, _ = _promql(f"avg_over_time(({expr})[15m:1m] offset {sp['week_offset']}m)")
    status, reason = ("OK", "") if check.get("info") else _judge(check, value, b1h)
    peak = None
    if (sp["peak_min"] and status == "OK" and not check.get("info")
            and (check.get("abnormal") or check.get("ratio"))):
        # 임계 방향의 최악값: '>=' 는 최댓값, '<' 는 최솟값. 하루가 넘는 창은 5분 해상도로 본다
        fn = "min_over_time" if (check.get("abnormal") or (">=",))[0] == "<" else "max_over_time"
        res = "1m" if sp["peak_min"] <= 1440 else "5m"
        peak, _, _ = _promql(f"{fn}(({expr})[{sp['peak_min']}m:{res}])")
        if peak is not None and peak != value:
            st, why = _judge(check, peak, b1h)
            if st == "ABNORMAL":
                status, reason = st, f"{sp['label']} 최악 {peak:g} ({why}), 현재 {value:g}"
    out = {"status": status, "value": value, "peak": peak, "peak_15m": peak, "peak_label": sp["label"],
           "baseline_1h": b1h, "baseline_1w": b1w,
           "note": reason or ("전주 기준선 없음" if b1w is None else ""), "raw": raw, "query": expr}
    if status == "ABNORMAL" and check.get("abnormal"):
        out.update(_onset(expr, check["abnormal"], sp["onset_min"]))
    if status == "ABNORMAL" and check.get("subject"):
        subject = _subject(check["subject"], ctx)
        if subject:
            out["subject"] = subject
            where = ".".join(str(subject[name]) for name in check["subject"][1] if subject.get(name))
            out["note"] = f"{where}: {out['note']}" if out["note"] else where
    return out


def _subject(spec: tuple, ctx: dict) -> dict | None:
    """비정상인 점검이 가리키는 대상: (PromQL, 라벨 이름들) → 가장 나쁜 시계열의 그 라벨들. 못 읽으면 None (점검 결과는 그대로)."""
    expr, names = spec
    try:
        series = (call_tool("query_prometheus", {"promql": render(expr, ctx)}).get("result") or [])
        labels = series[0].get("metric") or {} if series else {}
    except Exception:  # noqa: BLE001 — 보조 조회다. 실패해도 점검의 판정은 남는다
        return None
    found = {name: str(labels[name])[:128] for name in names if labels.get(name)}
    return found or None


def _onset(expr: str, op_th: tuple, lookback_min: int = 180) -> dict:
    """임계 초과가 언제 시작됐나 (원인·증상 선후 판단용). 조사 구간(최소 3시간)에서 마지막으로 정상이던 시각 + 1분.
    구간 내내 초과였으면 onset 은 '구간 이전'."""
    op, th = op_th
    normal = "<" if op == ">=" else ">="
    res = "1m" if lookback_min <= 1440 else "5m"
    last_ok, err, _ = _promql(f"max_over_time(timestamp(({expr}) {normal} {th})[{lookback_min}m:{res}])")
    if err:
        return {"onset_note": f"시작 시각 조회 실패: {err[:80]}"}
    if last_ok is None:
        return {"onset": None, "onset_note": f"최근 {lookback_min}분 내내 임계 초과"}
    start = datetime.fromtimestamp(last_ok + 60, tz=timezone.utc)
    return {"onset": start.strftime("%Y-%m-%dT%H:%M:%SZ")}


# CloudWatch 를 직접 읽는 점검 (kind=cloudwatch)
#   AMP 의 aws_rds_* / aws_elasticache_* 는 CloudWatch → exporter(YACE) → AMP 를 거치며 약 10분 늦다.
#   장애 직후 몇 분 안에 도는 Health Check 가 CPU 급등을 못 본 원인 (PG01, 2026-11-08 lab sweep).
#   GetMetricData 로 1분 해상도 원본을 읽어 현재값·직전 1시간 평균·15분 최악값·시작 시각을 한 번에 계산한다.
_cw = None


def _cw_client():
    global _cw
    if _cw is None:
        _cw = boto3.client("cloudwatch")
    return _cw


def _cw_series(check: dict, ctx: dict, start: datetime, end: datetime, period: int) -> list[tuple[datetime, float]]:
    dims = [{"Name": k, "Value": render(v, ctx)} for k, v in check["dims"].items()]
    resp = _cw_client().get_metric_data(
        MetricDataQueries=[{"Id": "m", "ReturnData": True, "MetricStat": {
            "Metric": {"Namespace": check["namespace"], "MetricName": check["metric"], "Dimensions": dims},
            "Period": period, "Stat": check.get("stat", "Average")}}],
        StartTime=start, EndTime=end, ScanBy="TimestampAscending")
    r = (resp.get("MetricDataResults") or [{}])[0]
    return sorted(zip(r.get("Timestamps", []), r.get("Values", [])))


def _cw_onset(points: list, op_th: tuple) -> dict:
    """현재까지 이어진 임계 초과 구간의 시작 시각 (마지막 정상 샘플 다음 샘플)."""
    op, th = op_th
    bad = (lambda v: v >= th) if op == ">=" else (lambda v: v < th)
    start = None
    for ts, v in reversed(points):
        if not bad(v):
            break
        start = ts
    if start is None:
        return {}
    if start == points[0][0]:
        return {"onset": None, "onset_note": "최근 3시간 내내 임계 초과"}
    return {"onset": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def _run_cloudwatch(check: dict, ctx: dict) -> dict:
    now = datetime.now(timezone.utc)
    sp = _span(ctx)
    w = ctx.get("window") or {}
    win_start = parse_ts(w.get("start")) if sp["peak_min"] and w.get("start") else None
    base_start = parse_ts(w.get("baseline_start")) if win_start else None
    anchor = parse_ts(w.get("anchor")) if win_start else None
    query = {"namespace": check["namespace"], "metric": check["metric"], "stat": check.get("stat", "Average"),
             "dims": {k: render(v, ctx) for k, v in check["dims"].items()}}
    fetch_from = min(now - timedelta(hours=3), (base_start or now) - timedelta(minutes=5))
    try:
        points = _cw_series(check, ctx, fetch_from, now, 60)
    except Exception as e:  # 권한·스로틀 등은 UNKNOWN 으로 (0/OK 로 바꾸지 않음)
        return {"status": "UNKNOWN", "note": f"query_error: {type(e).__name__}: {str(e)[:200]}", "raw": {},
                "query": query}
    raw = {"points": [[ts.isoformat(), v] for ts, v in points[-30:]], "count": len(points)}
    if not points:
        return {"status": "UNKNOWN", "note": "no_data: CloudWatch 데이터포인트 없음", "raw": raw, "query": query}
    last_ts, value = points[-1]
    age = (now - last_ts).total_seconds()
    if age > CW_STALE_SECONDS:
        return {"status": "UNKNOWN", "value": value, "note": f"stale: 최신 데이터포인트 {int(age)}초 전",
                "raw": raw, "query": query}
    if win_start:   # 창 시작 직전 1시간 (장애 구간이 섞이지 않음)
        base = [v for ts, v in points if base_start <= ts < win_start]
        week_end = (anchor or win_start) - timedelta(days=7)
    else:
        base = [v for ts, v in points if now - timedelta(minutes=65) <= ts < now - timedelta(minutes=5)]
        week_end = now - timedelta(days=7)
    b1h = sum(base) / len(base) if base else None
    try:
        wk = _cw_series(check, ctx, week_end - timedelta(minutes=15), week_end, 900)
        b1w = wk[-1][1] if wk else None
    except Exception:
        b1w = None
    status, reason = _judge(check, value, b1h)
    peak = None
    if sp["peak_min"]:
        since = win_start or now - timedelta(minutes=15)
        recent = [v for ts, v in points if ts >= since]
        lower = (check.get("abnormal") or (">=",))[0] == "<"
        peak = (min if lower else max)(recent) if recent else None
    if status == "OK" and peak is not None and peak != value:
        st, why = _judge(check, peak, b1h)
        if st == "ABNORMAL":
            status, reason = st, f"{sp['label']} 최악 {peak:g} ({why}), 현재 {value:g}"
    out = {"status": status, "value": value, "peak": peak, "peak_15m": peak, "peak_label": sp["label"],
           "baseline_1h": b1h, "baseline_1w": b1w,
           "note": reason or f"최신 데이터포인트 {int(age)}초 전", "raw": raw, "query": query,
           "source": "cloudwatch"}
    if status == "ABNORMAL" and check.get("abnormal"):
        # 최근 최악값으로 판정된 경우(지금은 정상)도 있으므로 '마지막 초과 샘플까지'의 연속 초과 구간 시작을 본다
        op, th = check["abnormal"]
        hit = [i for i, (_, v) in enumerate(points) if (v >= th if op == ">=" else v < th)]
        if hit:
            out.update(_cw_onset(points[:hit[-1] + 1], check["abnormal"]))
    return out


def _parse_tool(check: dict, raw: dict) -> dict:
    err = str(raw.get("error", "")) if isinstance(raw, dict) else ""
    parser = check["parser"]
    if parser == "pi":
        if "NotAuthorized" in err or "not enabled" in err.lower():
            return {"status": "UNKNOWN", "note": "pi_disabled: Performance Insights 비활성"}
        if err:
            return {"status": "UNKNOWN", "note": f"tool_error: {err[:200]}"}
        return {"status": "OK", "note": "조회 성공 (판정은 Investigation 에서)"}
    if parser == "log":
        if "존재하지 않습니다" in err or "ResourceNotFound" in err:
            return {"status": "UNKNOWN", "note": "log_export_disabled: CloudWatch Logs 내보내기 미설정"}
        if err:
            return {"status": "UNKNOWN", "note": f"tool_error: {err[:200]}"}
        count = raw.get("total_count") or raw.get("count") or len(raw.get("events", []) or [])
        status = "ABNORMAL" if count and int(count) >= 10 else "OK"
        return {"status": status, "value": count, "note": "최근 60분 에러 로그 건수"}
    # info: 판정 없이 조회 성공 여부만
    if err:
        return {"status": "UNKNOWN", "note": f"tool_error: {err[:200]}"}
    return {"status": "OK", "note": "조회 성공 (판정은 Investigation 에서)"}


def _run_tool(check: dict, ctx: dict) -> dict:
    args = _render_args(check["args"], ctx)
    raw = call_tool(check["tool"], args)
    return {**_parse_tool(check, raw), "raw": raw, "tool": check["tool"], "args": args}


def _digest(raw: dict, limit: int = 600) -> str:
    """원시 결과의 짧은 미리보기 (요약에 포함, 전체는 raw_ref)."""
    text = json.dumps(raw, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


# ───────────────────────────── Lambda 진입점 ─────────────────────────────

def run_check(event: dict) -> dict:
    """Map 반복 1회: {incident_id, check_id, ctx} → 요약 결과."""
    incident_id = event["incident_id"]
    phase = event.get("phase", "hc")  # hc | verify (검증 단계 재점검은 별도 경로에 저장)
    # 도구 점검 인자의 {WS} = 조사 구간 시작 (조치 후 재점검이면 빈 값 = 도구 기본 '최근' 구간)
    ws = ((event["ctx"].get("window") or {}).get("start") or "") if phase != "verify" else ""
    ctx = {**event["ctx"], "_phase": phase, "WS": ws}
    grade = ctx.get("grade", "gold")
    check = next(c for c in for_target(ctx["engine"], ctx.get("kind"), ctx.get("role")) if c["id"] == event["check_id"])
    check = apply_grade(check, grade, load_grade_thresholds())
    tier = required_tier(check)
    runner = {"collector": _run_collector, "promql": _run_promql, "cloudwatch": _run_cloudwatch,
              "tool": _run_tool}[check["kind"]]
    if tier and tier not in GRADE_TIERS.get(grade, set()):
        # 이 등급은 해당 tier 지표를 수집하지 않는다 → 조회하지 않고 사유를 남긴다 (FR-HC-04)
        out = {"status": "UNKNOWN", "note": f"not_collected: 등급 {grade} 는 {tier} 지표를 수집하지 않음", "raw": {}}
    else:
        try:
            out = runner(check, ctx)
        except Exception as e:  # 점검 하나의 실패가 전체를 막지 않게 UNKNOWN 으로
            out = {"status": "UNKNOWN", "note": f"check_failed: {type(e).__name__}: {str(e)[:200]}", "raw": {}}
    if check.get("threshold_source"):
        out["threshold_source"] = check["threshold_source"]
    raw = out.pop("raw", {})
    raw_ref = s3_put_json(f"journal/{incident_id}/{phase}/{check['id']}.json", {"check": check["id"], **out, "raw": raw})
    result = {"id": check["id"], "title": check["title"], "unit": check.get("unit", ""), "raw_ref": raw_ref, **out}
    if check["kind"] == "tool":
        result["preview"] = _digest(raw)
    return result


def _round(v):
    return round(v, 4) if isinstance(v, float) else v


def _catalog_summary(engine: str) -> list[dict]:
    """엔진 케이스 카탈로그 요약 (id, 제목, 상황). 상한을 넘으면 상황 문장을 줄인다."""
    cases = load_cases(engine)
    for width in (220, 140, 80, 0):
        items = [{"case_id": c["case_id"], "title": c["title"],
                  **({"situation": c.get("situation", "")[:width]} if width else {})} for c in cases]
        if len(json.dumps(items, ensure_ascii=False)) <= CATALOG_LIMIT:
            return items
    return items


def summarize(event: dict) -> dict:
    """Map 결과를 모아 Journal 에 저장하고 Investigation 메시지를 만든다."""
    started = time.time()
    incident_id, target = event["incident_id"], event["target"]
    order = {"ABNORMAL": 0, "UNKNOWN": 1, "OK": 2}
    results = sorted(event["results"], key=lambda r: (order.get(r["status"], 3), r["id"]))
    for r in results:
        for k in ("value", "baseline_1h", "baseline_1w"):
            if k in r:
                r[k] = _round(r[k])

    # 요약 크기 상한: OK 항목의 미리보기·쿼리부터 줄이고, 그래도 넘으면 OK 항목을 뺀다
    compact = [dict(r) for r in results]
    dropped = 0
    for strip in (("query",), ("query", "preview", "args")):
        if len(json.dumps(compact, ensure_ascii=False)) <= SUMMARY_LIMIT:
            break
        for r in compact:
            if r["status"] == "OK":
                for k in strip:
                    r.pop(k, None)
    while len(json.dumps(compact, ensure_ascii=False)) > SUMMARY_LIMIT and compact and compact[-1]["status"] == "OK":
        compact.pop()
        dropped += 1

    counts = {s: sum(1 for r in results if r["status"] == s) for s in ("ABNORMAL", "UNKNOWN", "OK")}
    raw_ref = s3_put_json(f"journal/{incident_id}/hc/summary.json", results)
    journal_put(incident_id, "HC", {"counts": counts, "results": compact, "dropped_ok_items": dropped,
                                    "raw_ref": raw_ref})

    message = {
        "incident_id": incident_id,
        **language_fields(event.get("language")),      # 모델이 쓰는 글의 언어 (프롬프트의 출력 규칙)
        "target": target,
        "symptom": event.get("symptom", ""),
        # 모든 시간 의존 도구는 이 창을 start_time/end_time 으로 받아야 한다 (hook 이 강제)
        **({"incident_window": event["window"]} if event.get("window") else {}),
        "health_check": {"counts": counts, "results": compact,
                         **({"dropped_ok_items": dropped} if dropped else {})},
        "case_catalog": _catalog_summary(target["engine"]),
        "budget": {"max_tool_calls": 20},
    }
    step_log(incident_id, "health_check", started, counts=counts)
    return {"counts": counts, "investigator_message": json.dumps(message, ensure_ascii=False)}
