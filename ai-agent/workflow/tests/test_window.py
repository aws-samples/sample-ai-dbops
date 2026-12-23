"""
조사 시간창(incident window) 오프라인 시험.

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests/test_window.py

확인하는 실패 사례 (1순위 개선의 근거)
  - 이미 끝난 CPU 급등: 창 없이(최근 15분)는 OK, 창이 있으면 ABNORMAL
  - 긴 장애에서 기준선 오염: 기준선은 창 시작 직전 1시간이라 장애값이 섞이지 않음
  - 조치 후 재점검: 조치 전 급등이 남아 NOT_IMPROVED 로 잘못 판정되지 않음 (지금 값만)
  - 조사 단계 도구 호출: start_time 없거나 증상 뒤 구간만 보면 hook 이 거부, 예산은 쓰지 않음
  - 구간 Top SQL: 누적이 아니라 구간 증가분, 앞 구간 대비 평균 시간 배수
"""

import importlib.util
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

FAKE_AWS_CREDENTIAL = "test"  # 더미 자격 증명 값 (실제 키가 아니다)
os.environ.update({"AWS_ACCESS_KEY_ID": FAKE_AWS_CREDENTIAL, "AWS_SECRET_ACCESS_KEY": FAKE_AWS_CREDENTIAL, "AWS_REGION": "us-east-1",
                   "AWS_DEFAULT_REGION": "us-east-1", "ACCOUNT_ID": "123456789012"})
WF = Path(__file__).resolve().parents[1]
AGENT = WF.parent
sys.path[:0] = [str(WF / "src"), str(WF)]

import healthcheck  # noqa: E402
import window  # noqa: E402

NOW = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)


# ───────────────────────────── window.build_window ─────────────────────────────

def test_window_from_user_time():
    w = window.build_window({"incident_time": "2026-11-09T10:00:00Z"}, now=NOW)
    assert w["anchor_source"] == "user" and w["anchor"] == "2026-11-09T10:00:00Z"
    assert w["start"] == "2026-11-09T09:30:00Z" and w["end"] == "2026-11-09T12:00:00Z"
    assert w["baseline_start"] == "2026-11-09T08:30:00Z" and w["baseline_end"] == "2026-11-09T09:30:00Z"
    assert w["minutes"] == 150 and w["note"] == ""


def test_window_from_alarm_timestamp():
    alarm = {"alarmName": "aiops-cpu", "state": {"value": "ALARM", "timestamp": "2026-11-09T11:40:00.000+0000"}}
    # CloudWatch 는 +0000 형식을 쓴다
    alarm["state"]["timestamp"] = "2026-11-09T11:40:00+00:00"
    w = window.build_window({"alarm": alarm}, now=NOW)
    assert w["anchor_source"] == "alarm" and w["anchor"] == "2026-11-09T11:40:00Z"


def test_user_time_wins_over_alarm():
    w = window.build_window({"incident_time": "2026-11-09T09:00:00Z",
                             "alarm": {"state": {"timestamp": "2026-11-09T11:40:00+00:00"}}}, now=NOW)
    assert w["anchor_source"] == "user" and w["anchor"] == "2026-11-09T09:00:00Z"


def test_window_defaults_to_received_time():
    w = window.build_window({}, now=NOW)
    assert w["anchor_source"] == "received" and w["anchor"] == "2026-11-09T12:00:00Z"
    assert w["start"] == "2026-11-09T11:30:00Z"


@pytest.mark.parametrize("value,note", [
    ("2026-11-10T12:00:00Z", "미래"),
    ("2026-10-01T00:00:00Z", "7일"),
    ("어제 배치 후", "읽지 못해"),
])
def test_window_clamps_and_explains(value, note):
    w = window.build_window({"incident_time": value}, now=NOW)
    assert note in w["note"]
    anchor = window.parse_ts(w["anchor"])
    assert NOW - timedelta(days=7) <= anchor <= NOW


def test_epoch_seconds_accepted():
    ts = int((NOW - timedelta(hours=1)).timestamp())
    assert window.build_window({"incident_time": ts}, now=NOW)["anchor"] == "2026-11-09T11:00:00Z"


# ───────────────────────────── Health Check: CloudWatch ─────────────────────────────

class _FakeCW:
    def __init__(self, series):
        self.series, self.calls = series, []

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy=None):
        self.calls.append((StartTime, EndTime, MetricDataQueries[0]["MetricStat"]["Period"]))
        pts = self.series(StartTime, EndTime, MetricDataQueries[0]["MetricStat"]["Period"])
        return {"MetricDataResults": [{"Timestamps": [t for t, _ in pts], "Values": [v for _, v in pts]}]}


def _cpu_series(now, spike_from_min, spike_to_min, spike=95.0, base=10.0, total_min=240):
    """지금부터 total_min 분 전까지 1분 간격. spike_from~spike_to 분 전에만 급등."""
    pts = []
    for m in range(total_min, 0, -1):
        v = spike if spike_to_min <= m <= spike_from_min else base
        pts.append((now - timedelta(minutes=m), v))
    return pts


def _cpu_check():
    return next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-CPU")


def _win(now, anchor_min_ago):
    return window.build_window({"incident_time": window.fmt(now - timedelta(minutes=anchor_min_ago))}, now=now)


def test_finished_spike_missed_without_window_caught_with_window(monkeypatch):
    # 70~50분 전 CPU 95% 급등, 지금은 10%. 사람이 "1시간 전에 느렸어"라고 신고
    now = datetime.now(timezone.utc)
    pts = _cpu_series(now, 70, 50)
    monkeypatch.setattr(healthcheck, "_cw_client", lambda: _FakeCW(lambda s, e, p: [x for x in pts if s <= x[0] <= e] if p == 60 else []))
    before = healthcheck._run_cloudwatch(_cpu_check(), {"W": "w"})
    assert before["status"] == "OK"            # 예전 동작: 최근 15분만 봐서 놓침
    after = healthcheck._run_cloudwatch(_cpu_check(), {"W": "w", "window": _win(now, 65)})
    assert after["status"] == "ABNORMAL" and after["peak"] == 95.0 and after["value"] == 10.0
    assert "조사 구간" in after["note"] and after["onset"]


def test_baseline_is_pre_window_not_polluted_by_long_incident(monkeypatch):
    # 2시간 전부터 계속 CPU 60% (임계 80 미만). 직전 1시간 평균은 60 이라 배수 판정이 꺼진다.
    # 창 기준선(창 시작 직전 1시간)은 10% 라 2.5배 규칙으로 ABNORMAL 이 된다.
    now = datetime.now(timezone.utc)
    pts = _cpu_series(now, 125, 1, spike=60.0, base=10.0)
    monkeypatch.setattr(healthcheck, "_cw_client", lambda: _FakeCW(lambda s, e, p: [x for x in pts if s <= x[0] <= e] if p == 60 else []))
    old = healthcheck._run_cloudwatch(_cpu_check(), {"W": "w"})
    assert old["status"] == "OK" and old["baseline_1h"] == pytest.approx(60.0)
    new = healthcheck._run_cloudwatch(_cpu_check(), {"W": "w", "window": _win(now, 120)})
    assert new["baseline_1h"] == pytest.approx(10.0) and new["status"] == "ABNORMAL"


def test_week_baseline_aligned_to_anchor(monkeypatch):
    now = datetime.now(timezone.utc)
    pts = _cpu_series(now, 0, 0)
    fake = _FakeCW(lambda s, e, p: [x for x in pts if s <= x[0] <= e] if p == 60 else [(e, 11.0)])
    monkeypatch.setattr(healthcheck, "_cw_client", lambda: fake)
    w = _win(now, 300)
    healthcheck._run_cloudwatch(_cpu_check(), {"W": "w", "window": w})
    week = [c for c in fake.calls if c[2] == 900][0]
    assert week[1] == window.parse_ts(w["anchor"]) - timedelta(days=7)
    first = [c for c in fake.calls if c[2] == 60][0]
    assert first[0] <= window.parse_ts(w["baseline_start"])   # 기준선 구간까지 읽어 온다


def test_verify_phase_judges_current_value_only(monkeypatch):
    # 조치 전 3분 전까지 95%, 지금은 10%. 재점검이 최근 최악값을 쓰면 NOT_IMPROVED 가 된다
    now = datetime.now(timezone.utc)
    pts = _cpu_series(now, 10, 3)
    monkeypatch.setattr(healthcheck, "_cw_client", lambda: _FakeCW(lambda s, e, p: [x for x in pts if s <= x[0] <= e] if p == 60 else []))
    ctx = {"W": "w", "window": _win(now, 20), "_phase": "verify"}
    out = healthcheck._run_cloudwatch(_cpu_check(), ctx)
    assert out["status"] == "OK" and out["peak"] is None


# ───────────────────────────── Health Check: PromQL ─────────────────────────────

def _prom(queries, values):
    def call(tool, args):
        q = args["promql"]
        queries.append(q)
        key = next((k for k in ("max_over_time(timestamp", "min_over_time", "max_over_time", "avg_over_time") if q.startswith(k)), "now")
        v = values.get(key)
        return {"result": [] if v is None else [{"value": [0, str(v)]}]}
    return call


def test_promql_uses_window_span_and_pre_window_baseline(monkeypatch):
    qs = []
    monkeypatch.setattr(healthcheck, "call_tool", _prom(qs, {"now": 4.0, "avg_over_time": 2.0, "max_over_time": 25.0}))
    now = datetime.now(timezone.utc)
    w = _win(now, 90)                      # 창 시작 = 120분 전
    act = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-ACTIVE")
    out = healthcheck._run_promql(act, {"L": 'db_instance="x"', "window": w})
    assert out["status"] == "ABNORMAL" and out["peak"] == 25.0 and "조사 구간" in out["note"]
    peak_q = next(q for q in qs if q.startswith("max_over_time((") )
    base_q = next(q for q in qs if q.startswith("avg_over_time") and "[1h:1m]" in q)
    assert "[120m:1m]" in peak_q or "[121m:1m]" in peak_q
    assert "offset 120m" in base_q or "offset 121m" in base_q


def test_promql_verify_phase_skips_peak(monkeypatch):
    qs = []
    monkeypatch.setattr(healthcheck, "call_tool", _prom(qs, {"now": 4.0, "avg_over_time": 2.0, "max_over_time": 25.0}))
    act = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-ACTIVE")
    out = healthcheck._run_promql(act, {"L": 'db_instance="x"', "_phase": "verify"})
    assert out["status"] == "OK" and not any(q.startswith("max_over_time((") for q in qs)


def test_run_check_passes_window_start_to_pi_tool(monkeypatch):
    calls = []
    monkeypatch.setattr(healthcheck, "call_tool", lambda tool, args: calls.append((tool, args)) or {"keys": []})
    monkeypatch.setattr(healthcheck, "s3_put_json", lambda *a, **k: "s3://x/y")
    w = window.build_window({}, now=datetime.now(timezone.utc))
    ctx = {"engine": "postgresql", "grade": "gold", "W": "w", "C": "c", "window": w}
    healthcheck.run_check({"incident_id": "INC-x", "check_id": "HC-PG-TOPSQL", "ctx": ctx})
    assert calls[0][1]["start_time"] == w["start"]
    calls.clear()
    healthcheck.run_check({"incident_id": "INC-x", "check_id": "HC-PG-TOPSQL", "ctx": ctx, "phase": "verify"})
    assert calls[0][1]["start_time"] == ""


def test_summarize_puts_window_in_investigation_message(monkeypatch):
    monkeypatch.setattr(healthcheck, "s3_put_json", lambda *a, **k: "s3://x/y")
    monkeypatch.setattr(healthcheck, "journal_put", lambda *a, **k: None)
    monkeypatch.setattr(healthcheck, "load_cases", lambda e: [])
    monkeypatch.setattr(healthcheck, "step_log", lambda *a, **k: None)
    w = window.build_window({}, now=NOW)
    out = healthcheck.summarize({"incident_id": "INC-x", "target": {"engine": "postgresql"}, "window": w,
                                 "results": [{"id": "HC-PG-CPU", "status": "OK", "value": 1.0}]})
    import json
    assert json.loads(out["investigator_message"])["incident_window"] == w


# ───────────────────────────── hook: 시간창 강제 ─────────────────────────────

HOOK = AGENT / "harness-project" / "hook" / "hook.py"
INC = "INC-20261109T120000Z-87482ca6"


class _Table:
    def __init__(self, meta):
        self.meta, self.updates, self.puts = meta, [], []

    def get_item(self, Key):
        return {"Item": self.meta} if Key["sk"] == "META" and self.meta else {}

    def update_item(self, **kw):
        self.updates.append(kw)
        return {"Attributes": {"calls": 1}}

    def put_item(self, **kw):
        self.puts.append(kw)


@pytest.fixture
def hook(monkeypatch):
    monkeypatch.setenv("JOURNAL_TABLE", "t")
    monkeypatch.setenv("JOURNAL_BUCKET", "b")
    spec = importlib.util.spec_from_file_location("hook_window_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wnd():
    return window.build_window({"incident_time": "2026-11-09T10:00:00Z"}, now=NOW)


def _before(phase, tool, args):
    return {"event": "before_tool_call", "sessionId": f"{INC}-{phase}",
            "context": {"toolUseId": "tooluse_1", "toolName": f"diag___{tool}", "toolInput": args}}


@pytest.mark.parametrize("tool,args,ok", [
    ("get_top_sql", {"db_identifier": "w"}, False),                                          # 기본 구간
    ("get_top_sql", {"db_identifier": "w", "start_time": "2026-11-09T09:30:00Z"}, True),     # 창 시작
    ("get_wait_events", {"db_identifier": "w", "start_time": "2026-11-09T11:50:00Z"}, False),  # 증상 뒤만
    ("get_os_metrics", {"db_identifier": "w", "start_time": "2026-11-09T08:30:00Z",
                        "end_time": "2026-11-09T09:30:00Z"}, True),                         # 기준선 구간
    ("query_prometheus", {"promql": "pg_settings_max_connections"}, True),                  # instant
    ("query_prometheus", {"promql": "up", "minutes": 15}, False),                           # 최근 N분 range
    ("get_pg_locks", {"db_identifier": "c"}, True),                                         # 시간 무관 도구
])
def test_window_rules(hook, tool, args, ok):
    assert (hook.window_violation(f"diag___{tool}", args, _wnd()) is None) is ok


def test_denied_call_does_not_spend_budget_and_explains(hook):
    t = _Table({"window": _wnd()})
    hook._table = t
    r = hook.lambda_handler(_before("verify-h1", "get_top_sql", {"db_identifier": "w"}), None)
    assert r["decision"] == "deny" and 'start_time="2026-11-09T09:30:00Z"' in r["reason"]
    assert not t.updates and t.puts[0]["Item"]["status"] == "denied"
    r = hook.lambda_handler(_before("verify-h1", "get_top_sql", {"db_identifier": "w", "start_time": "2026-11-09T09:30:00Z"}), None)
    assert r["decision"] == "allow" and t.updates


def test_ask_phase_and_old_incidents_not_enforced(hook):
    hook._table = _Table({"window": _wnd()})
    assert hook.lambda_handler(_before("ask-abc123", "get_top_sql", {"db_identifier": "w"}), None)["decision"] == "allow"
    hook._table, hook._windows = _Table({}), {}
    assert hook.lambda_handler(_before("verify-h1", "get_top_sql", {"db_identifier": "w"}), None)["decision"] == "allow"


def test_tool_input_as_json_string(hook):
    assert hook.window_violation("diag___get_top_sql", '{"db_identifier": "w"}', _wnd())


# ───────────────────────────── 도구: 구간 인자 ─────────────────────────────

@pytest.fixture
def tools_path(monkeypatch):
    monkeypatch.syspath_prepend(str(AGENT / "gateway" / "src"))
    monkeypatch.syspath_prepend(str(AGENT))
    pytest.importorskip("numpy")
    pytest.importorskip("structlog")


def test_time_window_resolve(tools_path):
    from tools import time_window as tw
    s, e = tw.resolve("2026-11-09T10:00:00Z", "", now=NOW)
    assert (s, e) == (datetime(2026, 11, 9, 10, tzinfo=timezone.utc), NOW)
    s, e = tw.resolve("", "", 15, now=NOW)
    assert e - s == timedelta(minutes=15)
    for bad in [("2026-11-09T13:00:00Z", "2026-11-09T12:30:00Z"), ("2026-10-01T00:00:00Z", ""), ("bad", "")]:
        with pytest.raises(ValueError):
            tw.resolve(*bad, now=NOW)
    assert tw.period_for(NOW - timedelta(days=7), NOW) % 60 == 0


def test_get_top_sql_uses_given_window(tools_path, monkeypatch):
    from tools import cloudwatch_tools as cw
    seen = {}

    class PI:
        def describe_dimension_keys(self, **kw):
            seen.update(kw)
            return {"Keys": []}
    monkeypatch.setattr(cw, "_get_pi_client", lambda *a: PI())
    monkeypatch.setattr(cw, "_pi_identifier", lambda x: "db-ABCDEFGHIJKL")
    start = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0)
    fn = getattr(cw.get_top_sql, "__wrapped__", cw.get_top_sql)
    out = fn("w", start_time=start.isoformat())
    assert seen["StartTime"] == start and out["period"]["start"] == start.isoformat()
    assert "error" in fn("w", start_time="2020-01-01T00:00:00Z")


def test_get_window_top_sql_uses_increase_and_prior_window(tools_path, monkeypatch):
    import gw_amp
    monkeypatch.setenv("AMP_ENDPOINT", "https://aps-workspaces.example/ws")
    calls = []
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end - timedelta(minutes=60)

    def fake_query(promql, amp_endpoint=None, region=None, time=None):
        calls.append((promql, int(time)))
        is_end = int(time) == int(end.timestamp())
        total = "total_time_seconds" in promql
        # q1: 구간 120초(새로 느려짐: 평균 20ms → 앞 구간 2ms), q2: 앞 구간에 없던 SQL
        rows = [("111", "app", (120.0 if total else 6000) if is_end else (12.0 if total else 6000))]
        if is_end:
            rows.append(("222", "app", 30.0 if total else 10))
        return {"status": "success", "result": [{"metric": {"queryid": q, "database": d}, "value": [0, str(v)]}
                                                for q, d, v in rows]}
    monkeypatch.setattr(gw_amp.pt, "query_amp", fake_query)
    out = gw_amp.get_window_top_sql("postgresql", "pg-writer", start.isoformat(), end.isoformat())
    r1, r2 = out["rows"]
    assert r1["queryid"] == "111" and r1["window_avg_ms"] == 20.0 and r1["prior_avg_ms"] == 2.0 and r1["avg_ratio"] == 10.0
    assert r2["queryid"] == "222" and r2["new_in_window"] is True
    assert r1["window_share_pct"] == 80.0
    assert all("max by (queryid, database) (increase(" in q for q, _ in calls)
    assert {t for _, t in calls} == {int(end.timestamp()), int(start.timestamp())}


def test_get_window_top_sql_all_zero_is_coverage_gap_not_no_load(tools_path, monkeypatch):
    """수집된 digest 가 모두 구간 증가분 0 이면 '부하 없음'이 아니라 UNKNOWN(coverage_gap) — v5 MY12 회귀."""
    import gw_amp
    monkeypatch.setenv("AMP_ENDPOINT", "https://aps-workspaces.example/ws")
    zero = {"status": "success", "result": [{"metric": {"sql_digest": f"d{i}", "schema_name": f"workshop_0{i}"},
                                             "value": [0, "0"]} for i in range(1, 4)]}
    monkeypatch.setattr(gw_amp.pt, "query_amp", lambda *a, **k: zero)
    out = gw_amp.get_window_top_sql("mysql", "my-writer", "2026-11-12T21:36:00Z", "2026-11-12T22:06:00Z")
    assert out["status"] == "UNKNOWN" and out["rows"] == [] and "coverage_gap" in out["note"]


def test_get_window_top_sql_rejects_bad_input(tools_path, monkeypatch):
    import gw_amp
    monkeypatch.setenv("AMP_ENDPOINT", "https://aps-workspaces.example/ws")
    assert "error" in gw_amp.get_window_top_sql("postgresql", 'x"} or up{', "2026-11-09T10:00:00Z")
    assert "error" in gw_amp.get_window_top_sql("postgresql", "pg-writer", "")
    assert "error" in gw_amp.get_window_top_sql("oracle", "pg-writer", "2026-11-09T10:00:00Z")


def test_query_prometheus_window_range(tools_path, monkeypatch):
    import gw_amp
    monkeypatch.setenv("AMP_ENDPOINT", "https://aps-workspaces.example/ws")
    seen = {}
    monkeypatch.setattr(gw_amp.pt, "query_amp_range", lambda promql, start, end, step, **k: seen.update(start=start, end=end) or {})
    start = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(microsecond=0)
    gw_amp.query_prometheus("up", start_time=start.isoformat())
    assert int(seen["start"]) == int(start.timestamp())


@pytest.mark.parametrize("value", ["99999999999999999", 1e300, "9" * 40])
def test_out_of_range_epoch_does_not_crash_intake(value):
    """콘솔·CLI 의 증상 시각에 아주 큰 수가 들어와도 Intake 가 죽지 않고 접수 시각으로 대신한다."""
    w = window.build_window({"incident_time": value})
    assert w["anchor_source"] == "received" and "읽지 못해" in w["note"]


def test_hook_out_of_range_epoch_is_denied_not_crashed(hook):
    """도구 입력의 start_time 이 범위를 벗어난 epoch 이면 hook 이 죽지 않고 거부 사유를 돌려준다."""
    why = hook.window_violation("diag___get_top_sql", {"start_time": "99999999999999999"}, _wnd())
    assert why and "start_time" in why


def test_tool_out_of_range_epoch_is_value_error():
    spec = importlib.util.spec_from_file_location("time_window", AGENT / "tools" / "time_window.py")
    tw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tw)
    with pytest.raises(ValueError):
        tw.resolve("99999999999999999")


def _recent_end() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _recent_start() -> str:
    return (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=60)).isoformat()


@pytest.mark.parametrize("failing", [1, 2, 3])
def test_get_window_top_sql_vector_error_is_amp_query_failed_not_empty_result(tools_path, monkeypatch, failing):
    """보조 쿼리(calls, 앞 구간)가 실패해도 오류를 버리지 않고 AMP_QUERY_FAILED 로 응답한다 (빈 값 = 성공 오인 방지)."""
    import gw_amp
    monkeypatch.setenv("AMP_ENDPOINT", "https://aps-workspaces.example/ws")
    n = {"i": 0}

    def fake_query(promql, amp_endpoint=None, region=None, time=None):
        n["i"] += 1
        if n["i"] == failing + 1:
            return {"status": "error", "error": "AccessDenied", "result": []}
        return {"status": "success", "result": [{"metric": {"queryid": "1", "database": "d"}, "value": [0, "5"]}]}
    monkeypatch.setattr(gw_amp.pt, "query_amp", fake_query)
    out = gw_amp.get_window_top_sql("postgresql", "pg-writer", _recent_start(), _recent_end())
    assert out["error_code"] == "AMP_QUERY_FAILED" and "rows" not in out


def test_get_window_top_sql_first_query_error_has_code(tools_path, monkeypatch):
    import gw_amp
    monkeypatch.setenv("AMP_ENDPOINT", "https://aps-workspaces.example/ws")
    monkeypatch.setattr(gw_amp.pt, "query_amp", lambda *a, **k: {"status": "error", "error": "x", "result": []})
    out = gw_amp.get_window_top_sql("postgresql", "pg-writer", _recent_start(), _recent_end())
    assert out["error_code"] == "AMP_QUERY_FAILED" and "error" in out
