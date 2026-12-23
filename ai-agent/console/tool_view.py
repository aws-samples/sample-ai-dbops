"""
도구 결과 원본(hook 이 S3 journal/<id>/tool/<toolUseId>.json 에 저장)을 사람이 빠르게 읽는 요약으로 바꾼다.

도구가 52개라 도구별로 만들지 않고 응답 모양별로 요약한다.
  series : [{timestamp, value}] 또는 Prometheus matrix [{metric, values:[[ts, "v"]]}] → 평균·최대(시각)·최소(시각)·추이
  table  : 행 목록 [{...}, ...] (Top SQL, pg_stat_statements, 세션, 락 등) → 핵심 열만 상위 행
  kv     : 값이 스칼라인 객체 (os_metrics, buffer_pool, settings 등) → 키-값
  plan   : EXPLAIN (FORMAT JSON) → 노드 트리 한 줄씩
  error  : {"error": ...}

상태(정상/이상)는 화면이 임의로 정하지 않는다. Health Check 에 임계가 정의된 지표만 그 임계로 표시한다 (STATUS_RULES).
해석 문장은 만들지 않는다. 화면에서 이 호출을 인용한 에이전트 근거 문장을 함께 보여 준다.
"""

import json
import re
import statistics
from datetime import datetime, timezone

MAX_POINTS = 60          # 추이 그래프 점 수 (넘으면 고르게 줄임)
MAX_SERIES = 6
MAX_ROWS = 10
MAX_COLS = 7
MAX_KV = 16
CELL_CHARS = 140
RAW_CHARS = 200_000

HEAD_KEYS = {"description", "metric_group", "db_identifier", "log_group", "period", "period_minutes", "timestamp",
             "status", "result_type", "sort_by", "engine", "_truncated", "incident_id", "tool"}
TS_KEYS = ("timestamp", "time", "ts", "at")
GENERIC_SERIES = {"", "datapoints", "values", "points", "series", "data"}
# Health Check 임계를 빌려 쓰는 지표. (이름 정규식, 엔진별 점검 ID)
STATUS_RULES = [
    (re.compile(r"cpu", re.I), {"postgresql": "HC-PG-CPU", "mysql": "HC-MY-CPU"}),
]


def unwrap(result):
    """Harness 도구 응답 포장 {"status","toolUseId","content":[{"text": "<JSON>"}]} 을 벗겨 실제 데이터를 돌려준다."""
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        texts = [c.get("text", "") for c in result["content"] if isinstance(c, dict) and "text" in c]
        text = "".join(texts)
        try:
            return json.loads(text)
        except ValueError:
            return text
    if isinstance(result, str):
        try:
            return unwrap(json.loads(result))
        except ValueError:
            return result
    return result


def _epoch(v) -> float | None:
    if isinstance(v, (int, float)):
        return float(v) / 1000 if v > 1e11 else float(v)
    try:
        s = str(v).replace("Z", "+00:00")
        if " " in s and "T" not in s:
            s = s.replace(" ", "T", 1)
        d = datetime.fromisoformat(s)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def _iso(e: float) -> str:
    return datetime.fromtimestamp(e, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _series_stats(name: str, pts: list[tuple[float, float]], unit: str | None) -> dict:
    pts = sorted(pts)
    vals = [v for _, v in pts]
    hi = max(pts, key=lambda p: p[1])
    lo = min(pts, key=lambda p: p[1])
    gaps = [b[0] - a[0] for a, b in zip(pts, pts[1:])]
    step = -(-len(pts) // MAX_POINTS)        # 올림 나눗셈: 점이 MAX_POINTS 개를 넘지 않게
    med = statistics.median(vals)
    return {"kind": "series", "name": name, "unit": unit, "n": len(pts), "median": med,
            "peak_ratio": (hi[1] / med) if med else None,
            "start": _iso(pts[0][0]), "end": _iso(pts[-1][0]),
            "interval_s": round(statistics.median(gaps)) if gaps else None,
            "avg": statistics.fmean(vals), "max": hi[1], "max_at": _iso(hi[0]), "min": lo[1], "min_at": _iso(lo[0]),
            "last": pts[-1][1], "points": [[int(t * 1000), v] for t, v in pts[::step]]}


PROM_FUNCS = {"rate", "irate", "increase", "max", "min", "sum", "avg", "count", "by", "without", "max_over_time",
              "min_over_time", "avg_over_time", "sum_over_time", "histogram_quantile", "topk", "bottomk", "abs", "delta",
              "deriv", "clamp_min", "clamp_max", "time", "timestamp", "on", "ignoring", "group_left", "group_right"}
# 지표 이름 일부 → 사람이 읽는 이름 (없으면 지표 이름 그대로)
METRIC_LABELS = [
    (r"temp_bytes", "temp 파일 쓰기량"), (r"cpu", "CPU 사용률"), (r"blks_read", "디스크 블록 읽기"),
    (r"blks_hit", "버퍼 캐시 적중"), (r"xact_commit", "커밋 수"), (r"deadlocks", "데드락 수"),
    (r"active_sessions|threads_running", "활성 세션"), (r"connections|threads_connected", "연결 수"),
    (r"replica_lag|replication_lag", "복제 지연"), (r"history_list_length|trx_rseg_history", "History List Length"),
    (r"dead_tup", "dead tuple"), (r"row_lock", "행 잠금 대기"),
]


def _unit(name: str, promql: str = "") -> str | None:
    n = name.lower()
    if re.search(r"(pct|percent|utilization|%)", n):
        return "%"
    per_s = "/s" if re.search(r"\b(i?rate)\(", promql or "") else ""
    if "bytes" in n:
        return "B" + per_s
    if re.search(r"_seconds\b|_seconds_", n):
        return "s"
    if n.endswith("_ms") or "lag_maximum" in n:
        return "ms"
    if per_s and re.search(r"_total\b|_count\b|commit|deadlock|read|written", n):
        return "/s"
    return None


def promql_title(promql: str) -> tuple[str | None, str | None]:
    """PromQL 에서 첫 지표 이름을 찾아 (사람이 읽는 제목, 단위). 함수·키워드는 건너뛴다."""
    # 지표 이름은 보통 라벨 선택자 { 나 범위 [ 앞에 온다. by (라벨) 안의 이름을 지표로 오인하지 않도록 이것부터 찾는다
    q = re.sub(r"\b(by|without|on|ignoring)\s*\([^)]*\)", "", promql or "")
    found = list(re.finditer(r"([a-zA-Z_:][a-zA-Z0-9_:]*)\s*(\{|\[)", q)) or list(
        re.finditer(r"([a-zA-Z_:][a-zA-Z0-9_:]*)\s*\)", q))
    for m in found:
        name = m.group(1)
        if name.lower() in PROM_FUNCS:
            continue
        label = next((lab for rx, lab in METRIC_LABELS if re.search(rx, name, re.I)), None)
        return (f"{label} · {name}" if label else name), _unit(name, promql)
    return None, None


def _as_points(rows) -> list[tuple[float, float]] | None:
    """[{timestamp, value}] 형태면 점 목록, 아니면 None."""
    if not isinstance(rows, list) or len(rows) < 2 or not all(isinstance(r, dict) for r in rows):
        return None
    key = next((k for k in TS_KEYS if k in rows[0]), None)
    if not key or "value" not in rows[0]:
        return None
    pts = [(_epoch(r.get(key)), _num(r.get("value"))) for r in rows]
    pts = [(t, v) for t, v in pts if t is not None and v is not None]
    return pts if len(pts) >= 2 else None


def _prom_series(data: dict, title: str | None = None, unit: str | None = None) -> list[dict]:
    out = []
    rows = (data.get("result") or [])[:MAX_SERIES]
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("values"), list):
            continue
        pts = [(_epoch(t), _num(v)) for t, v in (x for x in r["values"] if isinstance(x, list) and len(x) == 2)]
        pts = [(t, v) for t, v in pts if t is not None and v is not None]
        if len(pts) >= 2:
            labels = ", ".join(f"{k}={v}" for k, v in (r.get("metric") or {}).items())
            # 계열이 하나면 지표 이름을, 여럿이면 라벨 값을 이름으로 (대상 DB 라벨은 이미 알고 있으므로)
            name = (title or labels or "series") if len(rows) == 1 else (labels or title or "series")
            s = _series_stats(name, pts, unit)
            if labels and len(rows) == 1:
                s["labels"] = labels
            out.append(s)
    return out


def _cell(v):
    if v is None or isinstance(v, (int, float, bool)):
        return v
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= CELL_CHARS else s[:CELL_CHARS] + "…"


def _table(name: str, rows: list[dict]) -> dict:
    cols: list[str] = []
    for r in rows[:MAX_ROWS]:
        for k, v in r.items():
            if k not in cols and not isinstance(v, (dict, list)):
                cols.append(k)
    # 텍스트 열(쿼리 등)을 앞에 두되 열 수는 제한
    cols = cols[:MAX_COLS]
    return {"kind": "table", "name": name, "columns": cols, "total": len(rows),
            "rows": [[_cell(r.get(c)) for c in cols] for r in rows[:MAX_ROWS]]}


def _plan_lines(node: dict, depth: int, out: list[dict]) -> None:
    if not isinstance(node, dict) or len(out) >= 40:
        return
    out.append({"depth": depth, "node": node.get("Node Type"), "relation": node.get("Relation Name"),
                "index": node.get("Index Name"), "cost": node.get("Total Cost"), "rows": node.get("Plan Rows"),
                "filter": _cell(node.get("Filter")), "workers": node.get("Workers Planned")})
    for child in node.get("Plans") or []:
        _plan_lines(child, depth + 1, out)


def _walk(name: str, obj, depth: int, sections: list[dict]) -> None:
    if depth > 3 or len(sections) >= 12:
        return
    if isinstance(obj, list):
        pts = _as_points(obj)
        if pts:
            sections.append(_series_stats(name, pts, _unit(name)))
        elif obj and all(isinstance(r, dict) for r in obj):
            sections.append(_table(name, obj))
        return
    if not isinstance(obj, dict):
        return
    scalars = {k: v for k, v in obj.items() if not isinstance(v, (dict, list)) and k not in HEAD_KEYS}
    if scalars:
        sections.append({"kind": "kv", "name": name,
                         "items": [[k, _cell(v)] for k, v in list(scalars.items())[:MAX_KV]], "total": len(scalars)})
    for k, v in obj.items():
        if isinstance(v, (dict, list)) and k not in HEAD_KEYS:
            _walk(k if name == "" else f"{name}.{k}", v, depth + 1, sections)


def _status(sections: list[dict], engine: str | None, checks: dict | None) -> None:
    """Health Check 임계가 있는 지표에만 상태를 붙인다 (임계 이상이면 abnormal)."""
    if not engine or not checks:
        return
    for s in sections:
        names = [s["name"]] if s["kind"] == "series" else []
        if s["kind"] == "kv":
            for i, (k, v) in enumerate(s["items"]):
                for rx, ids in STATUS_RULES:
                    c = checks.get(ids.get(engine, ""))
                    if rx.search(k) and c and c.get("abnormal") and _num(v) is not None:
                        op, th = c["abnormal"]
                        bad = _num(v) >= th if op == ">=" else _num(v) < th
                        s.setdefault("status", {})[k] = {"state": "abnormal" if bad else "ok", "rule": f"{c['id']} {op} {th}"}
        for n in names:
            for rx, ids in STATUS_RULES:
                c = checks.get(ids.get(engine, ""))
                if rx.search(n) and c and c.get("abnormal"):
                    op, th = c["abnormal"]
                    bad = s["max"] >= th if op == ">=" else s["min"] < th
                    s["status"] = {"state": "abnormal" if bad else "ok", "rule": f"{c['id']} {op} {th}",
                                   "threshold": th}


def summarize(result, engine: str | None = None, checks: dict | None = None, tool_input=None) -> dict:
    """반환: {title, subject, period, sections:[...], raw}. checks = {점검 ID: 점검 정의} (임계 빌려 쓰기).
    tool_input: 도구 입력 (PromQL 이면 지표 이름·단위를 제목으로 쓴다)."""
    data = unwrap(result)
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:      # Journal 의 입력은 600자에서 잘려 JSON 이 깨질 수 있다 → promql 값만 꺼낸다
            m = re.search(r'"promql":\s*"((?:[^"\\]|\\.)*)', tool_input)
            tool_input = {"promql": m.group(1).replace('\\"', '"')} if m else {}
    promql = (tool_input or {}).get("promql", "") if isinstance(tool_input, dict) else ""
    raw = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=1, default=str)
    out = {"raw": raw[:RAW_CHARS], "raw_truncated": len(raw) > RAW_CHARS, "sections": []}
    if not isinstance(data, (dict, list)):
        out["sections"].append({"kind": "text"})     # JSON 이 아니거나 잘린 결과: 화면은 원문(raw)만 보여 준다
        return out
    if isinstance(data, dict):
        out["title"] = data.get("description") or data.get("metric_group")
        out["subject"] = data.get("db_identifier") or data.get("log_group")
        p = data.get("period")
        if isinstance(p, dict):
            out["period"] = {"start": p.get("start"), "end": p.get("end"), "minutes": p.get("minutes")}
        elif data.get("period_minutes"):
            out["period"] = {"minutes": data.get("period_minutes")}
        if data.get("error"):
            out["sections"].append({"kind": "error", "message": _cell(data["error"])})
            return out
        if data.get("result_type") == "matrix":
            title, unit = promql_title(promql)
            out["title"] = title
            if promql:
                out["query"] = promql
            out["sections"] += _prom_series(data, title, unit)
            _status(out["sections"], engine, checks)
            return out
        if isinstance(data.get("plan"), list):
            lines: list[dict] = []
            for p in data["plan"]:
                _plan_lines((p or {}).get("Plan"), 0, lines)
            out["sections"].append({"kind": "plan", "lines": lines})
            rest = {k: v for k, v in data.items() if k != "plan"}
            _walk("", rest, 0, out["sections"])
            return out
    _walk("", data, 0, out["sections"])
    for s in out["sections"]:
        if s["kind"] == "series" and s["name"] in GENERIC_SERIES:
            s["name"] = out.get("title") or "값"
            s["unit"] = s["unit"] or _unit(s["name"])
    _status(out["sections"], engine, checks)
    return out
