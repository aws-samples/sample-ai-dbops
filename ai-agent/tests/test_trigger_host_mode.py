"""콘솔 호스트 구성의 임계치 트리거: 서명 없는 Prometheus 소스 + 워크플로 시작 런타임 + 관리자(hostd).

AWS 를 부르지 않는다. Prometheus 는 이 파일 안의 로컬 HTTP 서버, Step Functions·SNS·CloudFormation 은 가짜 객체다.
끝에서 끝까지 시험은 실제 Service 루프를 돌린다: 설정 적재(trigger.config.load) → 수집(HTTP) → 규칙 판정 →
작업자 → StartExecution 입력 → 워크플로 intake 의 실제 진입점 코드로 입력을 다시 읽는다.
"""
import copy
import importlib
import importlib.util
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

AGENT = Path(__file__).resolve().parents[1]
REPO = AGENT.parent
sys.path.insert(0, str(AGENT))

from trigger import hostd  # noqa: E402
from trigger.amp import AmpConfigError, AmpSource  # noqa: E402
from trigger.config import load  # noqa: E402
from trigger.prometheus import PrometheusSource, StdlibAwsSession, UrllibTransport  # noqa: E402
from trigger.runtime import PolicyBlockedError, PreDispatchError  # noqa: E402
from trigger.service import Service, build_backends  # noqa: E402
from trigger.store import Store  # noqa: E402
from trigger.workflow_runtime import WorkflowRuntime, build_symptom  # noqa: E402

ACCOUNT, REGION, DB = "123456789012", "ap-northeast-2", "demo-mysql-cluster"
SERVER_ID = f"{ACCOUNT}/{REGION}/{DB}"
MACHINE = f"arn:aws:states:{REGION}:{ACCOUNT}:stateMachine:demo-env-incident"
RUNNING = "dbha:mysql_global_status_threads_running"
T0 = 1_800_000_000


def central_defaults():
    """중앙 관리 화면이 대상을 만들 때 쓰는 바로 그 생성기 (central-console/dbops_console/ai_thresholds.py)."""
    sys.path.insert(0, str(REPO / "central-console"))
    try:
        return importlib.import_module("dbops_console.ai_thresholds")
    finally:
        sys.path.remove(str(REPO / "central-console"))


def write_config(directory, targets, enabled=True, poll_seconds=5):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("ai-analysis-exclusions.yaml", "ai-deep-dive.yaml"):
        shutil.copyfile(AGENT / "config" / name, directory / name)
    (directory / "ai-trigger-rules.yaml").write_text(json.dumps({
        "version": 1, "enabled": enabled, "poll_seconds": poll_seconds, "targets": targets}), encoding="utf-8")
    return directory


class FakePrometheus:
    """/api/v1/query 만 답한다. 계열 = {이름: [(시각, 값), ...]}, 라벨은 한 DB 의 정규 계열 라벨."""
    LABELS = {"account_id": ACCOUNT, "region": REGION, "instance": DB, "db_instance": DB,
              "db_engine": "aurora_mysql", "job": "mysql", "namespace": "db-monitoring"}

    def __init__(self):
        self.series, self.requests = {}, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                query = parse_qs(parts.query)
                outer.requests.append((parts.path, dict(self.headers)))
                if parts.path != "/api/v1/query":
                    self.send_response(404); self.end_headers(); return
                body = json.dumps(outer.answer(query["query"][0], float(query["time"][0]))).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(3)

    def add(self, ts, running):
        """정규 계열 한 점: 값(:max)과 원본 시각(:observed_at)."""
        self.series.setdefault(RUNNING + ":max", []).append((ts, running))
        self.series.setdefault(RUNNING + ":observed_at", []).append((ts, ts))

    def answer(self, promql, at):
        matrix = re.fullmatch(r"\{.*\}\[(\d+)s\]", promql)
        if matrix:
            start = at - int(matrix.group(1))
            result = [{"metric": {"__name__": name, **self.LABELS},
                       "values": [[ts, str(v)] for ts, v in points if start < ts <= at]}
                      for name, points in self.series.items() if name.endswith((":max", ":rate5m"))]
            return {"status": "success", "data": {"resultType": "matrix",
                                                  "result": [r for r in result if r["values"]]}}
        name = re.search(r"dbha:[A-Za-z0-9_:]+", promql).group(0)
        points = [(ts, v) for ts, v in self.series.get(name, []) if at - 300 < ts <= at]
        result = [{"metric": {k: self.LABELS[k] for k in ("account_id", "region", "instance")},
                   "value": [at, str(points[-1][1])]}] if points else []
        return {"status": "success", "data": {"resultType": "vector", "result": result}}


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeStepFunctions:
    def __init__(self):
        self.calls, self.error = [], None

    def start_execution(self, stateMachineArn, name, input):
        if self.error:
            raise self.error
        if any(c["name"] == name for c in self.calls):
            raise ClientError("ExecutionAlreadyExists")
        self.calls.append({"stateMachineArn": stateMachineArn, "name": name, "input": json.loads(input)})
        return {"executionArn": stateMachineArn.replace(":stateMachine:", ":execution:") + ":" + name}


class FakeSns:
    def __init__(self):
        self.published = []

    def publish(self, **kwargs):
        self.published.append(kwargs)
        return {"MessageId": "1"}


def load_intake():
    """워크플로 intake 를 AWS 호출 없이 불러온다(모듈을 불러올 때 클라이언트 객체만 만든다)."""
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
    os.environ.setdefault("AWS_REGION", REGION)
    os.environ.setdefault("AWS_DEFAULT_REGION", os.environ["AWS_REGION"])
    os.environ.setdefault("ACCOUNT_ID", ACCOUNT)
    source = str(AGENT / "workflow" / "src")
    sys.path.insert(0, source)
    try:
        return importlib.import_module("intake"), importlib.import_module("window")
    finally:
        sys.path.remove(source)


def intake_event(execution_input):
    """상태 머신이 Intake Lambda 에 넘기는 모양 (workflow/statemachine.py 의 Intake 인자 표현식과 같은 기본값)."""
    get = execution_input.get
    return {"target_id": get("target_id", ""), "symptom": get("symptom", ""), "server_id": get("server_id", ""),
            "source": get("source", "manual"), "requested_by": get("requested_by", ""),
            "execution_arn": "arn:aws:states:test", "lab": get("lab"), "db_identifier": get("db_identifier", ""),
            "mode": get("mode", ""), "collection_interval": get("collection_interval", ""),
            "alarm": get("alarm"), "incident_time": get("incident_time", "")}


# ── 수집 소스 ──────────────────────────────────────────────────────────────────
class PrometheusSourceTests(unittest.TestCase):
    def test_only_loopback_is_accepted_unless_remote_is_explicitly_allowed(self):
        self.assertEqual(PrometheusSource("http://127.0.0.1:19090/", REGION).endpoint, "http://127.0.0.1:19090")
        self.assertEqual(PrometheusSource("http://localhost:19090", REGION).endpoint, "http://localhost:19090")
        for bad in ("http://prometheus-server.db-monitoring.svc", "ftp://127.0.0.1:1", "http://user:pw@127.0.0.1:1",
                    "http://127.0.0.1:1/?x=1", "", "127.0.0.1:19090"):
            with self.assertRaises(AmpConfigError, msg=bad):
                PrometheusSource(bad, REGION)
        remote = PrometheusSource("http://prometheus-server.db-monitoring.svc:80", REGION, allow_remote=True)
        self.assertEqual(remote.endpoint, "http://prometheus-server.db-monitoring.svc:80")

    def test_amp_source_still_refuses_non_amp_hosts(self):
        with self.assertRaises(AmpConfigError):
            AmpSource("http://127.0.0.1:19090", REGION)

    def test_requests_carry_no_signature_and_frames_use_real_sample_times(self):
        prom = FakePrometheus()
        self.addCleanup(prom.close)
        for i, value in enumerate((5, 6, 7)):
            prom.add(T0 + 15 * i, value)
        target = central_defaults().default_target("mysql", ACCOUNT, REGION, DB)
        frames = PrometheusSource(prom.url, REGION).collect(target, T0 - 1, T0 + 40)
        self.assertEqual([f["timestamp"] for f in frames], [T0, T0 + 15, T0 + 30])
        self.assertEqual([f["values"]["threads_running"] for f in frames], [5.0, 6.0, 7.0])
        self.assertEqual([f["values"]["queries_rate"] for f in frames], [None, None, None])   # 결측은 0 이 아니다
        self.assertEqual(frames[0]["observed_at"]["threads_running"], T0)
        for _, headers in prom.requests:
            lowered = {k.lower() for k in headers}
            self.assertFalse(lowered & {"authorization", "x-amz-date", "x-amz-security-token"})

    def test_http_error_is_reported_not_swallowed(self):
        prom = FakePrometheus()
        self.addCleanup(prom.close)
        response = UrllibTransport().request("GET", prom.url + "/nope", {}, 5)
        self.assertEqual(response.status_code, 404)

    def test_stdlib_session_can_stand_in_for_the_requests_transport(self):
        session = StdlibAwsSession()
        self.assertTrue(hasattr(session, "get_credentials") and hasattr(session, "request"))


# ── 워크플로 시작 런타임 ────────────────────────────────────────────────────────
TARGET = {"server_id": SERVER_ID, "db_identifier": DB, "metrics": [
    {"id": "threads_running", "rule": {"min": 10, "absolute": 30, "increase_percent": 200, "max": 100}}]}
SUMMARY = {"job_id": "job-1", "start": T0, "end": T0 + 60,
           "reasons": {"threads_running": {"first": T0 + 30, "last": T0 + 45, "count": 2, "types": ["absolute", "increase"]}},
           "stats": {"rule:threads_running": {"last": 42, "max": 45, "min": 8}}}


class WorkflowRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sfn, self.sns = FakeStepFunctions(), FakeSns()
        self.runtime = WorkflowRuntime(MACHINE, REGION, topic_arn="", state_dir=self.tmp.name,
                                       sfn=self.sfn, sns=self.sns, clock=lambda: T0 + 70)

    def last(self, name="last-trigger.json"):
        return json.loads((Path(self.tmp.name) / name).read_text(encoding="utf-8"))

    def test_start_execution_input_is_the_t1_contract(self):
        result = self.runtime.analyze(TARGET, copy.deepcopy(SUMMARY))
        self.assertEqual(len(self.sfn.calls), 1)
        call = self.sfn.calls[0]
        self.assertEqual(call["stateMachineArn"], MACHINE)
        self.assertRegex(call["name"], r"^t1-[0-9a-f]{40}$")
        payload = call["input"]
        self.assertEqual(set(payload), {"server_id", "db_identifier", "collection_interval", "mode", "symptom",
                                        "source", "requested_by", "incident_time"})
        self.assertEqual((payload["server_id"], payload["db_identifier"], payload["mode"], payload["source"]),
                         (SERVER_ID, DB, "report_only", "t1"))
        self.assertEqual(payload["collection_interval"], "60")
        self.assertEqual(payload["incident_time"], "2027-01-15T08:00:45Z")
        for needle in ("threads_running", "최근값 42", "구간 최대 45", "절대 임계치 이상(30)", "증가율 임계치 이상(200%)"):
            self.assertIn(needle, payload["symptom"])
        # Service.work 가 받는 모양: 통지할 finding 이 없는 정상 리포트 + 실행 ARN
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["effective_findings"], [])
        self.assertTrue(result["fingerprint"])
        self.assertTrue(result["execution_arn"].endswith(call["name"]))
        self.assertEqual(self.last()["execution_arn"], result["execution_arn"])
        self.assertEqual(self.last()["metrics"], [{"id": "threads_running", "types": ["absolute", "increase"]}])

    def test_same_job_sent_twice_counts_as_started_once(self):
        first = self.runtime.analyze(TARGET, copy.deepcopy(SUMMARY))
        second = self.runtime.analyze(TARGET, copy.deepcopy(SUMMARY))
        self.assertEqual(len(self.sfn.calls), 1)
        self.assertEqual(first["execution_arn"], second["execution_arn"])

    def test_each_target_keeps_its_own_last_trigger_and_the_latest_stays_compatible(self):
        clock = [T0 + 70]
        runtime = WorkflowRuntime(MACHINE, REGION, topic_arn="", state_dir=self.tmp.name,
                                  sfn=self.sfn, sns=self.sns, clock=lambda: clock[0])
        other_db = "demo-other-cluster"
        other = dict(TARGET, server_id=f"{ACCOUNT}/{REGION}/{other_db}", db_identifier=other_db)
        runtime.analyze(TARGET, copy.deepcopy(SUMMARY))
        clock[0] += 5
        runtime.analyze(other, dict(copy.deepcopy(SUMMARY), job_id="job-2"))
        self.assertEqual(self.last()["db_identifier"], other_db)            # 기존 단일 슬롯 = 가장 최근
        table = self.last("last-triggers.json")
        self.assertEqual(sorted(v["db_identifier"] for v in table.values()), sorted([DB, other_db]))
        self.assertEqual([p.name for p in Path(self.tmp.name).glob("*.new")], [])   # 임시 파일 잔존 없음

    def test_concurrent_records_do_not_lose_or_corrupt_the_files(self):
        import threading
        errors = []

        def run(i):
            try:
                db = f"demo-db-{i}"
                t = dict(TARGET, server_id=f"{ACCOUNT}/{REGION}/{db}", db_identifier=db)
                self.runtime._record(t, copy.deepcopy(SUMMARY), execution_arn=f"arn-{i}")
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=run, args=(i,)) for i in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(self.last("last-triggers.json")), 16)
        json.loads((Path(self.tmp.name) / "last-trigger.json").read_text(encoding="utf-8"))

    def test_wrong_account_region_or_identifier_is_a_permanent_refusal(self):
        for target in (dict(TARGET, server_id=f"999999999999/{REGION}/{DB}"),
                       dict(TARGET, server_id=f"{ACCOUNT}/us-east-1/{DB}"),
                       dict(TARGET, db_identifier="other"), dict(TARGET, server_id="x")):
            with self.assertRaises(PolicyBlockedError):
                self.runtime.analyze(target, copy.deepcopy(SUMMARY))
        self.assertEqual(self.sfn.calls, [])
        self.assertIn("TARGET_", self.last()["error"])

    def test_permission_and_missing_machine_do_not_retry_but_throttling_does(self):
        for code in ("AccessDeniedException", "StateMachineDoesNotExist", "InvalidExecutionInput"):
            self.sfn.error = ClientError(code)
            with self.assertRaises(PolicyBlockedError):
                self.runtime.analyze(TARGET, copy.deepcopy(SUMMARY))
        for error in (ClientError("ThrottlingException"), ClientError("ExecutionLimitExceeded"), OSError("network")):
            self.sfn.error = error
            with self.assertRaises(PreDispatchError):
                self.runtime.analyze(TARGET, copy.deepcopy(SUMMARY))
            self.assertNotIsInstance(error, PolicyBlockedError)
        self.assertIn("다시 시도", self.last()["error"])

    def test_notice_without_a_topic_is_recorded_and_not_published(self):
        self.runtime.notify({"kind": "max", "server_id": SERVER_ID, "metric": "threads_running", "value": 120})
        self.assertEqual(self.sns.published, [])
        self.assertEqual(self.last("last-notice.json")["kind"], "max")

    def test_notice_with_a_topic_is_published(self):
        runtime = WorkflowRuntime(MACHINE, REGION, topic_arn="arn:aws:sns:test", state_dir=self.tmp.name,
                                  sfn=self.sfn, sns=self.sns)
        runtime.notify({"kind": "data_gap", "server_id": SERVER_ID, "message": "no samples"})
        self.assertEqual(self.sns.published[0]["TopicArn"], "arn:aws:sns:test")

    def test_state_machine_arn_and_region_are_checked_at_start(self):
        for arn, region in (("", REGION), ("arn:aws:lambda:x", REGION), (MACHINE, "us-east-1")):
            with self.assertRaises(ValueError):
                WorkflowRuntime(arn, region, state_dir=self.tmp.name)

    def test_scheduled_deep_dive_without_a_crossed_metric_still_has_a_symptom(self):
        text = build_symptom(TARGET, {"reasons": {}, "stats": {}, "start": T0, "end": T0 + 60})
        self.assertIn("정기 분석", text)


class BackendSelectionTests(unittest.TestCase):
    def test_environment_selects_source_and_runtime(self):
        cfg = {"context_lookback_seconds": 300}
        with tempfile.TemporaryDirectory() as tmp:
            source, runtime = build_backends(cfg, {
                "AWS_REGION": REGION, "PROMETHEUS_URL": "http://127.0.0.1:19090", "TRIGGER_DISPATCH": "workflow",
                "INCIDENT_STATE_MACHINE_ARN": MACHINE, "TRIGGER_STATE_DIR": tmp})
            self.assertIsInstance(source, PrometheusSource)
            self.assertIsInstance(runtime, WorkflowRuntime)
            self.assertEqual(runtime.topic, "")
            endpoint = f"https://aps-workspaces.{REGION}.amazonaws.com/workspaces/ws-12345678-aaaa"
            source, runtime = build_backends(cfg, {
                "AWS_REGION": REGION, "AMP_ENDPOINT": endpoint, "TRIGGER_DISPATCH": "workflow",
                "INCIDENT_STATE_MACHINE_ARN": MACHINE, "TRIGGER_STATE_DIR": tmp, "REPORT_TOPIC_ARN": "arn:aws:sns:t"})
            self.assertIs(type(source), AmpSource)
            self.assertIsInstance(source._requester, StdlibAwsSession)
            self.assertEqual(runtime.topic, "arn:aws:sns:t")
        with self.assertRaises(SystemExit):
            build_backends(cfg, {"AWS_REGION": REGION, "TRIGGER_DISPATCH": "lambda"})


# ── 끝에서 끝까지: 실제 Service 루프 ────────────────────────────────────────────
class EndToEndTests(unittest.TestCase):
    STEP = 15

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.prom = FakePrometheus()
        self.addCleanup(self.prom.close)
        target = central_defaults().default_target("mysql", ACCOUNT, REGION, DB)
        self.rule = target["metrics"][0]["rule"]
        self.assertEqual((self.rule["min"], self.rule["absolute"], self.rule["max"], self.rule["cooldown_seconds"]),
                         (10, 30, 100, 1800))
        cfg, exclusions, deep = load(write_config(Path(self.tmp.name) / "config", [target]))
        self.sfn, self.sns = FakeStepFunctions(), FakeSns()
        self.state = Path(self.tmp.name) / "state"
        self.state.mkdir()
        self.now = T0
        self.runtime = WorkflowRuntime(MACHINE, REGION, topic_arn="arn:aws:sns:test", state_dir=self.state,
                                       sfn=self.sfn, sns=self.sns, clock=lambda: self.now)
        self.store = Store(self.state / "trigger.db")
        self.service = Service(cfg, exclusions, deep, self.store, PrometheusSource(self.prom.url, REGION),
                               self.runtime, clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.addCleanup(self.service.close)
        self.sample_at = T0 - 60

    def run_for(self, seconds, value):
        """value 로 seconds 동안 15초마다 샘플을 넣고, 같은 간격으로 서비스 한 주기를 돌린다."""
        until = self.now + seconds
        while self.now < until:
            self.now += self.STEP
            while self.sample_at + self.STEP <= self.now:
                self.sample_at += self.STEP
                self.prom.add(self.sample_at, value)
            self.service.tick()
            for future in list(self.service.running.values()):
                future.result(timeout=10)
        self.service.tick()

    def kinds(self):
        return [json.loads(p["Message"])["kind"] for p in self.sns.published]

    def test_threshold_crossing_starts_the_workflow_once_and_respects_cooldown(self):
        # 1) min 미만: 3배로 뛰어도(2 → 8, 증가율 300%) 시작하지 않는다
        self.run_for(180, 2)
        self.run_for(180, 8)
        self.assertEqual(self.sfn.calls, [])

        # 2) 절대 임계치(30) 이상: 정확히 한 번 시작한다
        self.run_for(120, 40)
        self.assertEqual(len(self.sfn.calls), 1)
        payload = self.sfn.calls[0]["input"]
        self.assertEqual((payload["server_id"], payload["db_identifier"], payload["mode"], payload["source"]),
                         (SERVER_ID, DB, "report_only", "t1"))
        self.assertIn("threads_running", payload["symptom"])
        self.assertIn("절대 임계치 이상(30)", payload["symptom"])

        # 3) 그 입력을 워크플로의 실제 진입점 코드가 T1 요청으로 읽는다
        intake, window = load_intake()
        intake.ACCOUNT_ID, intake.REGION = ACCOUNT, REGION
        event = intake_event(payload)
        target_id, symptom, source = intake._entry(event, {DB: {"kind": "aurora_cluster", "engine": "mysql"}})
        self.assertEqual((target_id, source), (DB, "t1"))
        self.assertEqual(symptom, payload["symptom"])
        self.assertRegex(target_id, r"[A-Za-z0-9-]{1,63}")
        intake._check_server_id(event["server_id"], target_id)      # 다르면 IntakeError(TARGET_MISMATCH)
        self.assertEqual(window.build_window(event)["anchor_source"], "user")

        # 4) 대기시간(1800초) 안에서는 계속 높아도 다시 시작하지 않는다
        self.run_for(300, 45)
        self.assertEqual(len(self.sfn.calls), 1)
        self.assertNotIn("max", self.kinds())

        # 5) 상한(100) 이상: 알림만 나가고 워크플로는 시작하지 않는다
        self.run_for(90, 120)
        self.assertEqual(len(self.sfn.calls), 1)
        self.assertEqual(self.kinds().count("max"), 1)
        notice = json.loads(self.sns.published[self.kinds().index("max")]["Message"])
        self.assertEqual((notice["metric"], notice["value"], notice["max"]), ("threads_running", 120.0, 100))

        # 6) 상태 기록: 마지막 트리거에 실행 ARN, 분석 결과가 저장소에 complete 로 남고 서버는 잠기지 않는다
        last = json.loads((self.state / "last-trigger.json").read_text(encoding="utf-8"))
        self.assertTrue(last["execution_arn"].endswith(self.sfn.calls[0]["name"]))
        self.assertIsNone(last["error"])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM reports WHERE status='complete'").fetchone()[0], 1)
        state = self.store.read(SERVER_ID)
        self.assertFalse(state["blocked"])
        self.assertIsNone(state["active"])
        self.assertNotIn("report_schema", self.kinds())
        self.assertNotIn("analysis_uncertain", self.kinds())

    def test_after_the_cooldown_a_still_high_value_starts_a_second_execution(self):
        self.run_for(120, 12)
        self.run_for(60, 40)
        self.assertEqual(len(self.sfn.calls), 1)
        self.run_for(1830, 60)
        self.assertEqual(len(self.sfn.calls), 2)
        self.assertNotEqual(self.sfn.calls[0]["name"], self.sfn.calls[1]["name"])

    def test_start_failure_keeps_the_signal_and_retries_without_blocking(self):
        self.sfn.error = ClientError("ThrottlingException")
        self.run_for(120, 12)
        self.run_for(60, 40)
        self.assertEqual(self.sfn.calls, [])
        self.assertFalse(self.store.read(SERVER_ID)["blocked"])
        self.assertIn("analysis_predispatch_failed", self.kinds())
        self.sfn.error = None
        self.run_for(30, 40)
        self.assertEqual(len(self.sfn.calls), 1)

    def test_denied_start_is_not_retried_every_poll(self):
        self.sfn.error = ClientError("AccessDeniedException")
        self.run_for(120, 12)
        self.run_for(120, 40)
        self.assertEqual(self.kinds().count("analysis_skipped_policy"), 1)
        self.sfn.error = None
        self.run_for(120, 40)
        self.assertEqual(self.sfn.calls, [])          # 대기시간이 지나기 전에는 다시 보내지 않는다
        self.assertFalse(self.store.read(SERVER_ID)["blocked"])


# ── 관리자(hostd) ──────────────────────────────────────────────────────────────
class FakeChild:
    def __init__(self, env):
        self.env, self.pid, self.returncode, self.signals = env, 4242, None, []

    def poll(self):
        return self.returncode

    def send_signal(self, signum):
        self.signals.append(signum)
        self.returncode = -signum

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


class FakeResolver:
    def __init__(self, machine=MACHINE, topic="", workspace=""):
        self.value = {"state_machine_arn": machine, "notify_topic_arn": topic, "amp_workspace_id": workspace,
                      "errors": [] if machine else ["스택 demo-env-workflow 이(가) 없습니다."]}
        self.calls = 0

    def facts(self, force=False):
        self.calls += 1
        return self.value


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = central_defaults().default_target("mysql", ACCOUNT, REGION, DB)
        self.spawned, self.now = [], 1000.0

    def supervisor(self, resolver=None, forward="http://127.0.0.1:19090", enabled=True, targets=None):
        write_config(self.root / "config", [self.target] if targets is None else targets, enabled=enabled)

        def spawn(env):
            self.spawned.append(FakeChild(env))
            return self.spawned[-1]

        return hostd.Supervisor(self.root / "config", self.root / "state", "demo-env", REGION, forward,
                                resolver=resolver or FakeResolver(), spawn=spawn, clock=lambda: self.now)

    def status_file(self):
        return json.loads((self.root / "state" / "status.json").read_text(encoding="utf-8"))

    def test_disabled_or_empty_rules_do_not_start_and_do_not_call_aws(self):
        resolver = FakeResolver()
        status = self.supervisor(resolver, enabled=False, targets=[]).step()
        self.assertEqual((status["state"], self.spawned, resolver.calls), ("stopped", [], 0))
        self.assertTrue(any("enabled: false" in r for r in status["reasons"]))
        self.assertTrue(any("대상이 없습니다" in r for r in status["reasons"]))
        self.assertEqual(stat.S_IMODE((self.root / "state" / "status.json").stat().st_mode), 0o600)

    def test_missing_workflow_is_named_as_the_reason(self):
        status = self.supervisor(FakeResolver(machine="")).step()
        self.assertEqual((status["state"], self.spawned), ("stopped", []))
        self.assertIn("인시던트 워크플로를 찾지 못했습니다", status["reasons"][0])
        self.assertIn("demo-env-workflow", status["reasons"][0])

    def test_no_metrics_source_is_named_as_the_reason(self):
        status = self.supervisor(forward="").step()
        self.assertEqual((status["state"], self.spawned), ("stopped", []))
        self.assertIn("지표 소스가 없습니다", status["reasons"][0])

    def test_local_forward_is_used_when_the_ai_stack_has_no_amp(self):
        status = self.supervisor().step()
        self.assertEqual(status["state"], "running")
        env = self.spawned[0].env
        self.assertEqual((env["PROMETHEUS_URL"], env["TRIGGER_DISPATCH"], env["INCIDENT_STATE_MACHINE_ARN"]),
                         ("http://127.0.0.1:19090", "workflow", MACHINE))
        self.assertNotIn("AMP_ENDPOINT", env)
        self.assertEqual(env["REPORT_TOPIC_ARN"], "")
        self.assertEqual(status["metrics"], {"kind": "prometheus", "endpoint": "http://127.0.0.1:19090"})
        self.assertEqual(status["dispatch"]["state_machine"], "demo-env-incident")
        self.assertEqual(self.status_file()["pid"], 4242)

    def test_amp_workspace_of_the_ai_stack_comes_first(self):
        resolver = FakeResolver(topic="arn:aws:sns:topic", workspace="ws-12345678-aaaa")
        status = self.supervisor(resolver).step()
        env = self.spawned[0].env
        self.assertEqual(env["AMP_ENDPOINT"], f"https://aps-workspaces.{REGION}.amazonaws.com/workspaces/ws-12345678-aaaa")
        self.assertNotIn("PROMETHEUS_URL", env)
        self.assertEqual(env["REPORT_TOPIC_ARN"], "arn:aws:sns:topic")
        self.assertEqual(status["metrics"]["kind"], "amp")
        self.assertTrue(status["dispatch"]["notify_topic"])

    def test_saved_rule_change_restarts_the_trigger(self):
        supervisor = self.supervisor()
        supervisor.step()
        supervisor.step()
        self.assertEqual(len(self.spawned), 1)             # 바뀐 것이 없으면 그대로 둔다
        changed = copy.deepcopy(self.target)
        changed["metrics"][0]["rule"]["absolute"] = 3
        write_config(self.root / "config", [changed])
        status = supervisor.step()
        self.assertEqual(len(self.spawned), 2)
        self.assertEqual(self.spawned[0].signals, [signal.SIGTERM])
        self.assertEqual(status["state"], "running")

    def test_turning_analysis_off_stops_the_running_trigger(self):
        supervisor = self.supervisor()
        supervisor.step()
        write_config(self.root / "config", [self.target], enabled=False)
        status = supervisor.step()
        self.assertEqual((status["state"], status["pid"]), ("stopped", None))
        self.assertEqual(self.spawned[0].signals, [signal.SIGTERM])

    def test_invalid_rules_stop_the_trigger_and_show_the_validation_error(self):
        supervisor = self.supervisor()
        supervisor.step()
        broken = copy.deepcopy(self.target)
        broken["metrics"][0]["query"] = "max(mysql_global_status_threads_running)"     # 원시 계열 + 신원 라벨 없는 집계
        write_config(self.root / "config", [broken])
        status = supervisor.step()
        self.assertEqual(status["state"], "stopped")
        self.assertIn("설정 파일이 유효하지 않습니다", status["reasons"][0])

    def test_crashed_trigger_is_recorded_and_restarted_after_a_pause(self):
        supervisor = self.supervisor()
        supervisor.step()
        (self.root / "state" / "trigger.log").write_text("line one\nTraceback: boom\n", encoding="utf-8")
        self.spawned[0].returncode = 1
        status = supervisor.step()
        self.assertEqual(status["state"], "waiting")
        self.assertEqual(status["last_exit"]["code"], 1)
        self.assertIn("Traceback: boom", status["last_exit"]["log_tail"])
        self.assertEqual(len(self.spawned), 1)
        self.now += hostd.RESTART_BACKOFF + 1
        self.assertEqual(supervisor.step()["state"], "running")
        self.assertEqual(len(self.spawned), 2)

    def test_status_lists_every_target_trigger_and_survives_a_broken_table(self):
        supervisor = self.supervisor()
        state = self.root / "state"
        supervisor.step()
        (state / "last-triggers.json").write_text(json.dumps({
            "a": {"at": "2026-12-01T00:00:01Z", "server_id": "a", "db_identifier": "A"},
            "b": {"at": "2026-12-01T00:00:09Z", "server_id": "b", "db_identifier": "B"}}), encoding="utf-8")
        self.assertEqual([r["server_id"] for r in supervisor.step()["last_triggers"]], ["b", "a"])
        (state / "last-triggers.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(supervisor.step()["last_triggers"], [])

    def test_status_is_written_as_restarting_before_the_slow_stop(self):
        supervisor = self.supervisor()
        supervisor.step()
        seen = []
        original = supervisor.stop

        def slow_stop():
            seen.append(self.status_file())      # 멈추는 동안 화면이 읽는 상태
            original()
        supervisor.stop = slow_stop
        changed = copy.deepcopy(self.target)
        changed["metrics"][0]["rule"]["absolute"] = 3
        write_config(self.root / "config", [changed])
        supervisor.step()
        self.assertEqual(seen[0]["state"], "waiting")
        self.assertIn("다시 시작", seen[0]["reasons"][0])
        self.assertEqual(self.status_file()["state"], "running")

    def test_config_hash_is_exposed_so_the_loop_can_react_within_a_second(self):
        supervisor = self.supervisor()
        supervisor.step()
        before = supervisor.config_hash
        self.assertEqual(hostd.config_state(self.root / "config")[2], before)
        changed = copy.deepcopy(self.target)
        changed["metrics"][0]["rule"]["absolute"] = 3
        write_config(self.root / "config", [changed])
        self.assertNotEqual(hostd.config_state(self.root / "config")[2], before)
        self.assertLessEqual(hostd.CONFIG_POLL, 2)

    def test_dry_run_reports_without_starting_or_writing(self):
        status = self.supervisor().step(dry_run=True)
        self.assertEqual((status["state"], self.spawned), ("ready", []))
        self.assertFalse((self.root / "state" / "status.json").exists())

    def test_stack_resolver_reads_outputs_and_parameters_and_fails_soft(self):
        class Cfn:
            def __init__(self):
                self.fail = False

            def describe_stacks(self, StackName):
                if self.fail:
                    raise ClientError("AccessDenied")
                if StackName == "demo-env-workflow":
                    return {"Stacks": [{"StackStatus": "UPDATE_COMPLETE", "Outputs": [
                        {"OutputKey": "StateMachineArn", "OutputValue": MACHINE},
                        {"OutputKey": "NotifyTopicArn", "OutputValue": "arn:aws:sns:topic"}]}]}
                return {"Stacks": [{"StackStatus": "CREATE_COMPLETE", "Parameters": [
                    {"ParameterKey": "AmpWorkspaceId", "ParameterValue": "ws-12345678-aaaa"}]}]}

        clock = [0.0]
        cfn = Cfn()
        resolver = hostd.StackResolver("demo-env", REGION, client=cfn, clock=lambda: clock[0])
        facts = resolver.facts()
        self.assertEqual((facts["state_machine_arn"], facts["notify_topic_arn"], facts["amp_workspace_id"], facts["errors"]),
                         (MACHINE, "arn:aws:sns:topic", "ws-12345678-aaaa", []))
        cfn.fail = True
        self.assertEqual(resolver.facts()["state_machine_arn"], MACHINE)          # 기억한 값을 쓴다
        clock[0] += hostd.RESOLVE_TTL + 1
        failed = resolver.facts()
        self.assertEqual(failed["state_machine_arn"], "")
        self.assertIn("AccessDenied", failed["errors"][0])


class RealProcessTests(unittest.TestCase):
    """관리자가 실제 `python -m trigger.service` 를 띄우는 경로. 임계치를 넘기지 않아 AWS 호출이 없다."""

    def test_supervisor_starts_restarts_and_stops_the_real_service(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        prom = FakePrometheus()
        self.addCleanup(prom.close)
        now = time.time()
        for age in range(600, 0, -15):
            prom.add(now - age, 2)
        target = central_defaults().default_target("mysql", ACCOUNT, REGION, DB)
        write_config(root / "config", [target], poll_seconds=1)
        supervisor = hostd.Supervisor(root / "config", root / "state", "demo-env", REGION, prom.url,
                                      resolver=FakeResolver())
        self.addCleanup(supervisor.stop)
        self.assertEqual(supervisor.step()["state"], "running")
        first = supervisor.child.pid
        deadline = time.time() + 30
        while time.time() < deadline and not (root / "state" / "heartbeat").exists():
            time.sleep(0.3)
        log = (root / "state" / "trigger.log").read_text(encoding="utf-8", errors="replace") \
            if (root / "state" / "trigger.log").exists() else ""
        self.assertTrue((root / "state" / "heartbeat").exists(), "service did not complete a tick:\n" + log[-2000:])
        self.assertIsNone(supervisor.child.poll(), log[-2000:])
        self.assertTrue(any(path == "/api/v1/query" for path, _ in prom.requests))
        self.assertIsNotNone(supervisor.step()["heartbeat_at"])

        changed = copy.deepcopy(target)
        changed["metrics"][0]["rule"]["absolute"] = 20
        write_config(root / "config", [changed], poll_seconds=1)
        status = supervisor.step()
        self.assertEqual(status["state"], "running")
        self.assertNotEqual(supervisor.child.pid, first)
        try:
            os.kill(first, 0)
            alive = True
        except OSError:
            alive = False
        self.assertFalse(alive, "the previous trigger process must be gone before the new one starts")

        child = supervisor.child
        supervisor.stop()
        self.assertIsNotNone(child.poll())


if __name__ == "__main__":
    unittest.main()
