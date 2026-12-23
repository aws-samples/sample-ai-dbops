"""[LOG-01] '활성 수집' 경로 종단 검증 — 가짜 db_logs 모듈 없이 실제 수집기를 통과시킨다.

기존 tests/test_db_logs_runtime.py 는 비활성(disabled_by_config)·설정오류 경로만 실제 수집기로
확인했다. 이 파일은 그 공백을 메운다: enabled=true 설정(실제 파일) + 가짜 boto3 SDK 클라이언트로
  검증된 대상 문맥 → 구간(interval) → RDS 내보내기 탐색 → filter_log_events → 구조화 진단
  → runtime.build_db_log_evidence/finalize → 1차 payload → 교차검토 입력 → 결과 지문
전 구간을 한 번에 지난다. 네트워크·AWS·LLM 호출은 없다(boto3.client 를 가짜 팩토리로 치환,
AgentCore/aiops_common 은 모의). db_logs 는 실제 패키지를 쓴다 — 대역 모듈을 주입하지 않는다.

핵심 단정
  - 원문 로그(비밀번호·SQL·계정명)는 어떤 출력 경로에도 남지 않는다(payload/교차검토/결과 전수 탐색).
  - counts/summary/서명해시 같은 구조화 값만 근거가 되고, 대상·구간이 정확히 일치한다.
  - 구간은 수집 interval 에 고정되고 수집기 상한(3600s) 안에 있다.
  - 로그 수집 때문에 추가 분석 호출(invoke_agent_runtime)이나 추가 교차검토가 생기지 않는다.
사례: collected / AccessDenied / 페이지 상한(partial). 트리거 경로와 레거시 Lambda 경로 모두.
"""
import json
import os
import sys
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "lambda"))

from trigger import runtime as rt                      # noqa: E402
from trigger.runtime import Runtime                    # noqa: E402

try:
    import db_logs
except ImportError:                                    # 수집기 패키지가 없는 트리에서는 전체 생략
    db_logs = None

HARNESS_ARN = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/test"
ACCOUNT = "111111111111"
REGION = "us-east-1"
INSTANCE = "orders-mysql-1"
ERROR_GROUP = "/aws/rds/instance/%s/error" % INSTANCE
SLOW_GROUP = "/aws/rds/instance/%s/slowquery" % INSTANCE

WINDOW_START = 1792000060.0            # 수집 interval(초) — context_start
WINDOW_MID = 1792000120.0
WINDOW_END = 1792000180.0

PRIMARY_OUTPUT = json.dumps({
    "findings": [{"issue_key": "connection_saturation", "severity": "warning",
                  "recommendation": "check connection pool"}],
    "summary": "connections near max"})

# 원문에 섞인 '절대 유출되면 안 되는' 토큰. 출력 어디에도 등장하면 실패다.
LEAK_PW_TEXT = "P@ssw0rd-LEAK-7h3x"
LEAK_SQL_TEXT = "SELECT * FROM customers WHERE ssn='901231-1234567'"
LEAK_USER_NAME = "svc_payments_admin"


def error_event(seq, timestamp_ms):
    return {"eventId": "3700000000000000000000000000000000000000000000000000%04d" % seq,
            "timestamp": timestamp_ms, "ingestionTime": timestamp_ms + 500,
            "logStreamName": INSTANCE + ".error",
            "message": "2026-10-20T03:02:00.000000Z 42 [ERROR] [MY-010914] [Server] "
                       "Aborted connection 42 to db: 'orders' user: '%s' host: '10.0.3.9' "
                       "(Too many connections) password=%s" % (LEAK_USER_NAME, LEAK_PW_TEXT)}


def slow_event(seq, timestamp_ms):
    return {"eventId": "3800000000000000000000000000000000000000000000000000%04d" % seq,
            "timestamp": timestamp_ms, "ingestionTime": timestamp_ms + 500,
            "logStreamName": INSTANCE + ".slowquery",
            "message": "# Time: 2026-10-20T03:02:02.000000Z\n# User@Host: %s[%s] @ [10.0.3.9]\n"
                       "# Query_time: 4.512000  Lock_time: 0.000100 Rows_sent: 1 "
                       "Rows_examined: 884231\n%s;" % (LEAK_USER_NAME, LEAK_USER_NAME, LEAK_SQL_TEXT)}


ERROR_EVENTS = [error_event(1, int(WINDOW_MID * 1000)),
                error_event(2, int(WINDOW_MID * 1000) + 1000)]
SLOW_EVENTS = [slow_event(1, int(WINDOW_MID * 1000) + 2000)]

CONFIG_ENABLED = "version: 1\nenabled: true\n"
SECRETS = (LEAK_PW_TEXT, LEAK_SQL_TEXT, LEAK_USER_NAME)
RAW_FRAGMENTS = ("Aborted connection", "Query_time:", "User@Host", "FROM customers",
                 "Too many connections")


class _AccessDenied(Exception):
    """botocore ClientError 의 모양만 흉내낸다 — classify_error 는 코드만 본다."""

    def __init__(self, code="AccessDeniedException"):
        super().__init__(code)
        self.response = {"Error": {"Code": code,
                                   "Message": "not authorized (must never be echoed)"}}


class FakeSdk:
    """boto3.client 대역. 호출을 기록하고 지정 동작만 한다(네트워크 없음)."""

    def __init__(self, *, logs_pages=None, logs_error=None, account=ACCOUNT,
                 exports=("error", "slowquery")):
        self.calls = []
        self.logs_pages = logs_pages or {}
        self.logs_error = logs_error
        self.account = account
        self.exports = list(exports)
        self._page_index = {}

    def __call__(self, service, *args, **kwargs):
        self.calls.append(("client", service))
        if service == "sts":
            return SimpleNamespace(get_caller_identity=self._sts)
        if service == "rds":
            return SimpleNamespace(describe_db_instances=self._rds_instances,
                                   describe_db_clusters=self._rds_clusters)
        if service == "logs":
            return SimpleNamespace(filter_log_events=self._filter,
                                   describe_log_streams=self._describe_streams)
        raise AssertionError("unexpected AWS client requested: %s" % service)

    def _sts(self, **kwargs):
        self.calls.append(("sts:GetCallerIdentity", None))
        return {"Account": self.account,
                "Arn": "arn:aws:sts::%s:assumed-role/ai-dbops" % self.account}

    def _rds_instances(self, **kwargs):
        self.calls.append(("rds:DescribeDBInstances", kwargs.get("DBInstanceIdentifier")))
        return {"DBInstances": [{"DBInstanceIdentifier": kwargs.get("DBInstanceIdentifier"),
                                 "Engine": "mysql",
                                 "EnabledCloudwatchLogsExports": list(self.exports)}]}

    def _rds_clusters(self, **kwargs):
        self.calls.append(("rds:DescribeDBClusters", kwargs.get("DBClusterIdentifier")))
        return {"DBClusters": [{"DBClusterIdentifier": kwargs.get("DBClusterIdentifier"),
                                "EnabledCloudwatchLogsExports": list(self.exports)}]}

    def _describe_streams(self, **kwargs):
        self.calls.append(("logs:DescribeLogStreams", kwargs.get("logGroupName")))
        return {"logStreams": [{"logStreamName": INSTANCE + ".error"},
                               {"logStreamName": INSTANCE + ".slowquery"}]}

    def _filter(self, **kwargs):
        group = kwargs.get("logGroupName")
        self.calls.append(("logs:FilterLogEvents", group))
        self.last_filter_kwargs = dict(kwargs)
        if self.logs_error is not None:
            raise self.logs_error
        pages = self.logs_pages.get(group, [])
        index = self._page_index.get(group, 0)
        if index >= len(pages):
            return {"events": []}
        self._page_index[group] = index + 1
        return pages[index]

    def names(self, call):
        return {name for made, name in self.calls if made == call}


def walk_strings(node, path="$"):
    """출력 전체(dict/list/str)를 훑어 (경로, 문자열) 을 모두 내놓는다."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk_strings(value, "%s.%s" % (path, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk_strings(value, "%s[%d]" % (path, index))
    elif isinstance(node, str):
        yield path, node


@unittest.skipIf(db_logs is None, "db_logs 수집기 패키지가 이 트리에 없음")
class EnabledCollectorE2EBase(unittest.TestCase):
    """실제 수집기 + 실제 runtime 조립. AWS/LLM 은 대역, 설정은 실제 파일."""

    def setUp(self):
        self.config = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or ".") \
            / "ai-db-logs-e2e-enabled.yaml"
        self.config.write_text(CONFIG_ENABLED, encoding="utf-8")
        self.addCleanup(lambda: self.config.exists() and self.config.unlink())
        env = mock.patch.dict(os.environ, {"DB_LOG_CONFIG": str(self.config), "AWS_REGION": REGION}, clear=False)
        env.start()
        self.addCleanup(env.stop)

        # ac.build_target_context 가 만들어 주는 '검증된 대상 문맥'의 실제 모양을 그대로 쓴다.
        self.context = {"identifier": INSTANCE, "service": "rds", "engine": "mysql",
                        "account_id": ACCOUNT, "region": REGION, "target_type": "instance",
                        "instance": {"id": INSTANCE, "parent_cluster_id": None},
                        "cluster": {}, "tags": {}, "role": "writer",
                        "role_unverified": False, "target_mismatch": []}
        self.runtime = Runtime.__new__(Runtime)
        self.runtime.ac = MagicMock()
        self.runtime.ac.build_target_context.return_value = self.context
        self.runtime.ac.should_cross_review.return_value = True
        self.runtime.ac.target_context_text.return_value = "- 대상: %s" % INSTANCE
        self.runtime.ac.cross_review.return_value = {"status": "consensus", "requires_human": False}
        self.runtime.ac.cross_review_blocks_automation.side_effect = (
            lambda cr: bool(cr and cr.get("status") != "consensus"))
        self.runtime.ac.verify_primary_model_configuration.return_value = {
            "status": "undeclared", "message": "-"}
        self.runtime.harness = MagicMock(HARNESS_ID=HARNESS_ARN)
        self.runtime.harness._resolve_grade.return_value = "gold"
        self.runtime.model = {"primary_model_id": "anthropic.test"}
        self.runtime.control = MagicMock()
        self.runtime.control.get_agent_runtime_endpoint.return_value = {
            "status": "READY", "liveVersion": "2", "targetVersion": "2"}
        self.runtime.control.get_agent_runtime.return_value = {
            "environmentVariables": {"OPERATION_MODE": "report_only"}}
        self.runtime.client = MagicMock()
        self.runtime._boto3 = MagicMock()
        self.runtime._boto3.client.return_value = self.runtime.client
        self.runtime._Config = MagicMock(side_effect=lambda **kw: kw)
        self.runtime.client.invoke_agent_runtime.return_value = {
            "response": BytesIO(PRIMARY_OUTPUT.encode()), "contentType": "application/json"}
        self.runtime.sns = MagicMock()
        self.runtime.topic = "arn:aws:sns:%s:%s:report" % (REGION, ACCOUNT)
        self.runtime._agentcore_ready = True
        self.target = {"server_id": "%s/%s/%s" % (ACCOUNT, REGION, INSTANCE),
                       "db_identifier": INSTANCE}
        self.summary = {"job_id": "b" * 64,
                        "raw_ref": {"start": WINDOW_MID, "end": WINDOW_END,
                                    "context_start": WINDOW_START}}

    def analyze(self, sdk):
        with mock.patch("boto3.client", sdk):
            return self.runtime.analyze(self.target, self.summary)

    def payload(self):
        kwargs = self.runtime.client.invoke_agent_runtime.call_args.kwargs
        return json.loads(json.loads(kwargs["payload"])["text"])

    def raw_payload(self):
        payload = self.runtime.client.invoke_agent_runtime.call_args.kwargs["payload"]
        return payload.decode("utf-8") if isinstance(payload, bytes) else str(payload)

    def review_input(self):
        return json.loads(self.runtime.ac.cross_review.call_args[0][2])

    def assert_no_raw_content(self, *blobs):
        for blob in blobs:
            for path, value in walk_strings(blob):
                for secret in SECRETS:
                    self.assertNotIn(secret, value, "원문 유출: %s" % path)
                for fragment in RAW_FRAGMENTS:
                    self.assertNotIn(fragment, value, "원문 단편 유출(%s): %s" % (fragment, path))

    @staticmethod
    def collected_sdk():
        return FakeSdk(logs_pages={ERROR_GROUP: [{"events": ERROR_EVENTS}],
                                   SLOW_GROUP: [{"events": SLOW_EVENTS}]})

    @staticmethod
    def groups_by_name(core):
        return {g["log_group"]: g for g in core["groups"] if g.get("log_group")}


class TriggerEnabledCollectedTests(EnabledCollectorE2EBase):

    def test_structured_evidence_for_the_exact_target_and_enabled_exports(self):
        result = self.analyze(self.collected_sdk())
        evidence = result["db_log_evidence"]
        self.assertEqual(evidence["status"], "collected")
        self.assertEqual(evidence["effective_status"], "collected")
        core = evidence["evidence"]
        self.assertEqual(core["schema"], db_logs.SCHEMA)
        self.assertTrue(core["enabled"])
        self.assertEqual(core["status"], "collected")
        self.assertEqual(core["target"]["identifier"], INSTANCE)
        self.assertEqual(core["target"]["account_id"], ACCOUNT)
        self.assertEqual(core["target"]["region"], REGION)
        self.assertEqual(core["target"]["engine_family"], "mysql")
        self.assertEqual(core["target"]["target_mismatch"], [])
        self.assertTrue(core["account_verification"]["verified"])
        self.assertEqual(core["account_verification"]["expected_account"], ACCOUNT)
        self.assertEqual(core["config"]["origin"], "DB_LOG_CONFIG")
        self.assertEqual(core["config"]["excerpt_mode"], "structured_only")

        groups = self.groups_by_name(core)
        self.assertEqual(set(groups), {ERROR_GROUP, SLOW_GROUP})
        self.assertEqual(groups[ERROR_GROUP]["status"], "collected")
        self.assertEqual(groups[SLOW_GROUP]["status"], "collected")
        self.assertEqual(groups[ERROR_GROUP]["counts"]["events_sampled"], len(ERROR_EVENTS))
        self.assertEqual(groups[SLOW_GROUP]["counts"]["events_sampled"], len(SLOW_EVENTS))
        self.assertTrue(groups[ERROR_GROUP]["counts"]["is_total_for_window"])
        self.assertEqual(groups[ERROR_GROUP]["counts"]["duplicate_event_ids_dropped"], 0)
        # 내보내기가 꺼진 로그 타입은 '없음'이 아니라 export_disabled 로 남는다.
        self.assertEqual(core["status_breakdown"],
                         {"collected": 2, "export_disabled": 2})
        self.assertEqual(core["totals"]["events_sampled"], len(ERROR_EVENTS) + len(SLOW_EVENTS))
        self.assertEqual(core["totals"]["groups_queried"], 2)
        self.assertTrue(core["totals"]["events_sampled_is_total"])
        self.assertEqual(core["discovery"]["instance_exports"], ["error", "slowquery"])

    def test_diagnostics_carry_counts_hashes_and_refs_but_no_message(self):
        result = self.analyze(self.collected_sdk())
        core = result["db_log_evidence"]["evidence"]
        groups = self.groups_by_name(core)
        diagnostics = groups[ERROR_GROUP]["diagnostics"]
        self.assertEqual(len(diagnostics), len(ERROR_EVENTS))
        for diagnostic in diagnostics:
            self.assertNotIn("message", diagnostic)
            self.assertNotIn("excerpt", diagnostic)
            self.assertEqual(len(diagnostic["message_sha256_16"]), 16)
            self.assertEqual(diagnostic["category"], "error")
            self.assertEqual(diagnostic["severity"], "ERROR")
            self.assertEqual(diagnostic["error_code"], "MY-010914")
            self.assertEqual(diagnostic["ref"]["log_group"], ERROR_GROUP)
            self.assertEqual(diagnostic["ref"]["log_stream"], INSTANCE + ".error")
            self.assertTrue(diagnostic["ref"]["event_id"].isdigit())
            self.assertEqual(diagnostic["ref"]["timestamp_ms"] // 1000 * 1.0,
                             float(diagnostic["ref"]["timestamp_ms"] // 1000))
        hashes = {d["message_sha256_16"] for d in diagnostics}
        self.assertEqual(len(hashes), 1)        # 같은 원문 → 같은 서명 해시(결정적)
        summary = groups[ERROR_GROUP]["summary"]
        self.assertEqual(summary["by_category"], {"error": len(ERROR_EVENTS)})
        self.assertEqual(summary["by_error_code"], {"MY-010914": len(ERROR_EVENTS)})
        self.assertEqual(summary["first_event_ms"], ERROR_EVENTS[0]["timestamp"])
        self.assertEqual(summary["last_event_ms"], ERROR_EVENTS[-1]["timestamp"])

        slow = groups[SLOW_GROUP]["diagnostics"][0]
        self.assertEqual(slow["category"], "slow_query")
        self.assertAlmostEqual(slow["duration_ms"], 4512.0, places=3)
        self.assertEqual(slow["rows_examined"], 884231)
        self.assertEqual(slow["rows_sent"], 1)
        self.assertAlmostEqual(groups[SLOW_GROUP]["summary"]["duration_ms"]["max"], 4512.0)

    def test_window_is_bounded_and_anchored_to_the_collection_interval(self):
        sdk = self.collected_sdk()
        result = self.analyze(sdk)
        window = result["db_log_evidence"]["window"]
        self.assertEqual(window["start"], WINDOW_START)
        self.assertEqual(window["end"], WINDOW_END)
        self.assertLessEqual(window["end"] - window["start"], 3600)
        self.assertIn("context_start", window["start_basis"])
        self.assertIn("not wall-clock now", window["anchor"])
        interval = result["db_log_evidence"]["evidence"]["interval"]
        self.assertEqual(interval["origin"], "requested_trigger_interval")
        self.assertEqual(interval["effective"]["start_ms"], int(WINDOW_START * 1000))
        self.assertEqual(interval["effective"]["end_ms"], int(WINDOW_END * 1000))
        self.assertFalse(interval["coverage"]["clipped"])
        self.assertEqual(interval["coverage"]["max_window_seconds"], 3600)
        # 실제 API 호출도 같은 구간으로만 나갔다.
        self.assertEqual(sdk.last_filter_kwargs["startTime"], int(WINDOW_START * 1000))
        self.assertEqual(sdk.last_filter_kwargs["endTime"], int(WINDOW_END * 1000))

    def test_raw_passwords_and_sql_never_reach_prompt_review_or_result(self):
        result = self.analyze(self.collected_sdk())
        self.assert_no_raw_content(self.payload(), self.review_input(),
                                   result["db_log_evidence"])
        blob = self.raw_payload()
        for secret in SECRETS:
            self.assertNotIn(secret, blob)
        for fragment in RAW_FRAGMENTS:
            self.assertNotIn(fragment, blob)

    def test_same_digest_reaches_primary_cross_review_and_result_without_extra_calls(self):
        result = self.analyze(self.collected_sdk())
        payload = self.payload()
        digest = result["db_log_evidence_digest"]
        self.assertEqual(payload["db_log_evidence_digest"], digest)
        self.assertEqual(self.review_input()["db_log_evidence_digest"], digest)
        self.assertEqual(payload["db_log_evidence"], result["db_log_evidence"])
        self.assertEqual(rt.finalize_db_log_evidence(result["db_log_evidence"])[1], digest)
        self.assertEqual(len(digest), 64)
        self.assertIn(db_logs.LOG_ANALYSIS_INSTRUCTION, payload["instruction"])
        self.assertEqual(self.runtime.client.invoke_agent_runtime.call_count, 1)
        self.assertEqual(self.runtime.ac.cross_review.call_count, 1)

    def test_collector_touches_only_the_target_identity_and_its_own_groups(self):
        sdk = self.collected_sdk()
        self.analyze(sdk)
        self.assertEqual(sdk.names("rds:DescribeDBInstances"), {INSTANCE})
        self.assertEqual(sdk.names("logs:FilterLogEvents"), {ERROR_GROUP, SLOW_GROUP})
        self.assertEqual(sdk.names("sts:GetCallerIdentity"), {None})
        self.assertEqual({service for made, service in sdk.calls if made == "client"},
                         {"sts", "rds", "logs"})


class TriggerEnabledFailureModeTests(EnabledCollectorE2EBase):

    def test_access_denied_is_not_observed_and_never_healthy(self):
        result = self.analyze(FakeSdk(logs_error=_AccessDenied()))
        evidence = result["db_log_evidence"]
        core = evidence["evidence"]
        self.assertEqual(core["status"], "partial")
        self.assertEqual(evidence["effective_status"], "partial")
        self.assertEqual(core["status_breakdown"], {"access_denied": 2, "export_disabled": 2})
        self.assertEqual(core["totals"]["events_sampled"], 0)
        self.assertFalse(core["totals"]["events_sampled_is_total"])
        self.assertEqual(core["totals"]["incomplete_coverage_statuses"], ["access_denied"])
        for group in self.groups_by_name(core).values():
            self.assertEqual(group["status"], "access_denied")
            self.assertEqual(group["reason"], "filter_log_events_failed")
            self.assertNotIn("diagnostics", group)
        # 예외 메시지 원문은 싣지 않는다 — 오류 코드만.
        for _, value in walk_strings(evidence):
            self.assertNotIn("not authorized", value)
            self.assertNotIn("must never be echoed", value)
        self.assertTrue(result["findings"])                 # 지표 분석은 계속된다
        self.assertEqual(self.runtime.client.invoke_agent_runtime.call_count, 1)
        self.assert_no_raw_content(self.payload(), evidence)

    def test_page_cap_marks_partial_and_keeps_counts_honest(self):
        base = int(WINDOW_MID * 1000)
        pages = [{"events": [error_event(10 + i, base + i * 100)], "nextToken": "t%d" % i}
                 for i in range(4)]
        sdk = FakeSdk(logs_pages={ERROR_GROUP: pages, SLOW_GROUP: [{"events": []}]})
        result = self.analyze(sdk)
        core = result["db_log_evidence"]["evidence"]
        group = self.groups_by_name(core)[ERROR_GROUP]
        self.assertEqual(group["status"], "partial")
        self.assertEqual(group["truncated_by"], ["max_pages_per_group"])
        self.assertTrue(group["counts"]["more_available"])
        self.assertFalse(group["counts"]["is_total_for_window"])
        self.assertEqual(group["counts"]["pages_fetched"], 2)
        self.assertEqual(group["counts"]["events_sampled"], 2)
        self.assertEqual(core["status"], "partial")
        self.assertEqual(result["db_log_evidence"]["effective_status"], "partial")
        self.assertFalse(core["totals"]["events_sampled_is_total"])
        self.assertIn("partial", core["totals"]["incomplete_coverage_statuses"])
        self.assert_no_raw_content(self.payload(), result["db_log_evidence"])


@unittest.skipIf(db_logs is None, "db_logs 수집기 패키지가 이 트리에 없음")
class LambdaEnabledCollectorE2ETests(unittest.TestCase):
    """레거시 EventBridge→Lambda 경로도 같은 실제 수집기·같은 근거 계약을 쓰는지 종단 확인."""

    ALARM_EVENT = {
        "time": "2026-10-20T03:04:05Z",
        "detail": {"alarmName": "aiops-connections-high",
                   "state": {"value": "ALARM", "reason": "DatabaseConnections > 900"},
                   "configuration": {"metrics": [{"metricStat": {"metric": {"dimensions": {
                       "DBInstanceIdentifier": INSTANCE}}}}]}},
    }

    def setUp(self):
        self.config = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or ".") \
            / "ai-db-logs-e2e-enabled-lambda.yaml"
        self.config.write_text(CONFIG_ENABLED, encoding="utf-8")
        self.addCleanup(lambda: self.config.exists() and self.config.unlink())
        with mock.patch("boto3.client", return_value=MagicMock()), \
             mock.patch.dict(os.environ, {"AWS_REGION": REGION, "HARNESS_ID": HARNESS_ARN},
                             clear=False):
            import invoke_harness
        self.ih = invoke_harness
        self.ctx = {"identifier": INSTANCE, "service": "rds", "engine": "mysql",
                    "account_id": ACCOUNT, "region": REGION, "target_type": "instance",
                    "instance": {"id": INSTANCE, "parent_cluster_id": None},
                    "cluster": {}, "tags": {}, "role_unverified": False}

    def build(self, sdk, window="600"):
        with mock.patch.dict(os.environ, {"DB_LOG_CONFIG": str(self.config),
                                          "DB_LOG_WINDOW_SECONDS": window}, clear=False), \
             mock.patch("boto3.client", sdk):
            return self.ih.build_db_log_evidence(self.ctx, self.ALARM_EVENT, [])

    def test_lambda_path_collects_structured_evidence_and_strips_raw_content(self):
        sdk = FakeSdk(logs_pages={ERROR_GROUP: [{"events": ERROR_EVENTS}],
                                  SLOW_GROUP: [{"events": SLOW_EVENTS}]})
        evidence = self.build(sdk)
        frozen, digest = self.ih.finalize_db_log_evidence(evidence)
        self.assertEqual(evidence["status"], "collected")
        self.assertEqual(evidence["effective_status"], "collected")
        core = evidence["evidence"]
        self.assertEqual(core["schema"], db_logs.SCHEMA)
        self.assertEqual(core["target"]["identifier"], INSTANCE)
        self.assertEqual(core["status_breakdown"], {"collected": 2, "export_disabled": 2})
        self.assertEqual(core["totals"]["events_sampled"], len(ERROR_EVENTS) + len(SLOW_EVENTS))
        self.assertTrue(core["totals"]["events_sampled_is_total"])
        # 구간은 알람 사건 시각에 고정되고 상한 안에 있다.
        window = evidence["window"]
        self.assertEqual(window["applied_seconds"], 600)
        self.assertEqual(window["end"] - window["start"], 600)
        self.assertIn("alarm_event_time", window["anchor"])
        self.assertEqual(core["interval"]["effective"]["end_ms"], int(window["end"] * 1000))
        self.assertEqual(sdk.last_filter_kwargs["startTime"], int(window["start"] * 1000))
        for path, value in walk_strings(frozen):
            for secret in SECRETS:
                self.assertNotIn(secret, value, path)
            for fragment in RAW_FRAGMENTS:
                self.assertNotIn(fragment, value, path)
        self.assertEqual(len(digest), 64)
        self.assertEqual(self.ih.finalize_db_log_evidence(evidence)[1], digest)

    def test_lambda_path_surfaces_access_denied_as_partial(self):
        evidence = self.build(FakeSdk(logs_error=_AccessDenied()))
        self.assertEqual(evidence["effective_status"], "partial")
        core = evidence["evidence"]
        self.assertEqual(core["status_breakdown"], {"access_denied": 2, "export_disabled": 2})
        self.assertFalse(core["totals"]["events_sampled_is_total"])
        for _, value in walk_strings(evidence):
            self.assertNotIn("not authorized", value)


if __name__ == "__main__":
    unittest.main()
