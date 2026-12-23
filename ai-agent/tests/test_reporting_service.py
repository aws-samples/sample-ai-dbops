"""Offline multi-day simulation of the grouped daily report.

Fake clock, fake SSE-KMS S3, fake SNS and scripted capture/probe callables. Sockets are blocked
for the whole module so an accidental AWS/DB/network call fails the test instead of leaving.
"""
import copy
import io
import json
from datetime import datetime
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from zoneinfo import ZoneInfo

AGENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
from daily import reporting_config as rc  # noqa: E402
from daily import reporting_service as rs  # noqa: E402
from daily.reporting_sns import SnsGateway  # noqa: E402
from daily.reporting_store import Store  # noqa: E402
from daily.runtime import SnapshotStore  # noqa: E402

EMPTY = ""

SEOUL = ZoneInfo("Asia/Seoul")
KMS = "arn:aws:kms:ap-northeast-2:123456789012:key/1111aaaa-2222-3333-4444-555566667777"
TOPIC = "arn:aws:sns:ap-northeast-2:123456789012:dbops-daily-dba"
EMAILS = ["dba1@example.com", "dba2@example.com"]
_real_connect = socket.socket.connect


def setUpModule():
    def deny(*_args, **_kwargs):
        raise AssertionError("network access attempted during an offline test")
    socket.socket.connect = deny


def tearDownModule():
    socket.socket.connect = _real_connect


def epoch(text):
    return datetime.fromisoformat(text).replace(tzinfo=SEOUL).timestamp()


class Clock:
    def __init__(self, text):
        self.now = epoch(text)

    def set(self, text):
        self.now = epoch(text)

    def __call__(self):
        return self.now


class ClientError(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class FakeS3:
    def __init__(self):
        self.objects, self.deleted, self.puts = {}, [], 0

    def put_object(self, Bucket, Key, Body, ServerSideEncryption, SSEKMSKeyId, Metadata, **_):
        assert ServerSideEncryption == "aws:kms" and SSEKMSKeyId == KMS
        self.objects[Key] = (Body, dict(Metadata))
        self.puts += 1
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": KMS}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError("NoSuchKey", 404)
        body, metadata = self.objects[Key]
        return {"Body": io.BytesIO(body), "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": KMS, "Metadata": metadata}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)
        self.deleted.append(Key)
        return {}


class FakeSnsClient:
    def __init__(self, emails=EMAILS, topic=TOPIC):
        self.topic = topic
        self.subs = [{"Protocol": "email", "Endpoint": email, "SubscriptionArn": f"{topic}:sub-{i}",
                      "TopicArn": topic} for i, email in enumerate(emails)]
        self.published, self.subscribed, self.fail = [], [], []
        self.calls = []

    def get_topic_attributes(self, TopicArn):
        self.calls.append("get_topic_attributes")
        return {"Attributes": {"TopicArn": TopicArn, "FifoTopic": "false"}}

    def list_subscriptions_by_topic(self, TopicArn, NextToken=None):
        self.calls.append("list_subscriptions_by_topic")
        if NextToken is None and len(self.subs) > 1:
            return {"Subscriptions": self.subs[:1], "NextToken": "page-2"}
        return {"Subscriptions": self.subs[1:] if NextToken else self.subs}

    def publish(self, TopicArn, Subject, Message):
        self.calls.append("publish")
        assert TopicArn == self.topic
        if self.fail:
            raise self.fail.pop(0)
        self.published.append({"Subject": Subject, "Message": Message})
        return {"MessageId": f"mid-{len(self.published)}"}

    def subscribe(self, TopicArn, Protocol, Endpoint, ReturnSubscriptionArn):
        self.calls.append("subscribe")
        self.subscribed.append(Endpoint)
        self.subs.append({"Protocol": Protocol, "Endpoint": Endpoint, "SubscriptionArn": "PendingConfirmation"})
        return {"SubscriptionArn": f"{TopicArn}:new-{len(self.subscribed)}"}

    def unsubscribe(self, **_):
        raise AssertionError("unsubscribe must never be called")


def param_snapshot(values, captured, complete=True):
    return {"schema_version": 1, "engine": "mysql", "captured_at": captured, "parameters": dict(values),
            "objects": {}, "coverage": {"parameters": {"complete": complete} if complete else
                                        {"complete": False, "error": "permission_denied"}}, "errors": []}


def schema_snapshot(tables, captured, scopes=("database=appdb",), incomplete=()):
    objects, coverage = {}, {"parameters": {"complete": False, "error": "not_collected: component=schema (parameters "
                                                                          "are captured by the parameters component)"}}
    for scope in scopes:
        coverage[scope] = {"complete": scope not in incomplete}
        if scope in incomplete:
            coverage[scope]["error"] = "timeout"
        for name, definition in tables.items():
            objects[f"{scope}/table/{name}"] = {"scope": scope, "type": "table", "definition": definition}
    return {"schema_version": 1, "engine": "mysql", "captured_at": captured, "parameters": {},
            "objects": objects, "coverage": coverage, "errors": []}


class World:
    """Scripted DB fleet: parameters per node, schema per database, roles per node."""

    def __init__(self, clock):
        self.clock = clock
        self.params = {"my-a": {"max_connections": "1000", "innodb_buffer_pool_size": "8G"},
                       "my-b": {"max_connections": "1000", "innodb_buffer_pool_size": "8G"}}
        self.identity = {"my-a": "mysql:server_uuid=aaaa", "my-b": "mysql:server_uuid=bbbb"}
        self.roles = {"my-a": "primary", "my-b": "secondary"}
        self.tables = {"orders": "id int", "users": "id int"}
        self.fail = {}
        self.capture_log, self.probe_log = [], []
        self.capture_role_override = None
        self.schema_scopes, self.schema_incomplete, self.param_complete = ("database=appdb",), (), True

    def now_text(self):
        return datetime.fromtimestamp(self.clock(), SEOUL).isoformat(timespec="seconds")

    def probe(self, node):
        self.probe_log.append(node["id"])
        return {"identity": self.identity[node["id"]], "role": self.roles[node["id"]], "limitations": []}

    def capture(self, node, component, *, require_primary=False):
        self.capture_log.append((node["id"], component, require_primary))
        failure = self.fail.get((node["id"], component))
        if failure:
            raise failure
        role = self.roles[node["id"]]
        if self.capture_role_override:
            role, identity = self.capture_role_override
        else:
            identity = self.identity[node["id"]]
        if component == "parameters":
            snapshot = param_snapshot(self.params[node["id"]], self.now_text(), self.param_complete)
        else:
            snapshot = schema_snapshot(self.tables, self.now_text(), self.schema_scopes, self.schema_incomplete)
        return {"snapshot": snapshot, "identity": identity, "role": role, "limitations": []}


def node(node_id, **overrides):
    base = {"id": node_id, "name": f"MySQL {node_id}", "engine": "mysql", "region": "ap-northeast-2",
            "endpoint": {"host": f"{node_id}.db.internal", "port": 3306}, "secret_id": f"dbops/{node_id}",
            "database": "appdb", "deployment": "aurora"}
    base.update(overrides)
    return base


def config(**overrides):
    doc = {"version": 1, "enabled": True, "timezone": "Asia/Seoul", "collection_time": "03:00", "report_time": "04:00",
           "storage": {"bucket": "dbops-daily-bkt", "prefix": "daily-reporting", "kms_key_arn": KMS, "retention_days": 30},
           "nodes": [node("my-a"), node("my-b")],
           "schema_groups": [{"id": "app", "name": "주문 DB", "engine": "mysql", "database": "appdb",
                              "node_ids": ["my-a", "my-b"], "mode": "primary_only", "replication": "physical"}],
           "recipient_groups": [{"id": "dba", "name": "DBA 팀", "topic_arn": TOPIC, "emails": list(EMAILS),
                                 "target_ids": ["node:my-a", "node:my-b", "schema:app"]}]}
    doc.update(overrides)
    return rc.validate(doc)


class Harness:
    def __init__(self, tmp, start="2026-11-10T03:05:00"):
        self.tmp = Path(tmp)
        self.clock = Clock(start)
        self.world = World(self.clock)
        self.s3, self.sns_client = FakeS3(), FakeSnsClient()
        self.cfg = config()
        self.open()

    def open(self):
        self.store = Store(self.tmp / "daily-reporting.db")
        snapshots = SnapshotStore("dbops-daily-bkt", "daily-reporting", KMS, client=self.s3)
        self.service = rs.Service(self.store, snapshots, SnsGateway(self.sns_client),
                                  capture=self.world.capture, probe=self.world.probe, clock=self.clock)

    def restart(self):
        self.store.close()
        self.open()

    def day(self, date, capture_at="03:05:00", report_at="04:00:30"):
        self.clock.set(f"{date}T{capture_at}")
        self.service.tick(self.cfg)
        self.clock.set(f"{date}T{report_at}")
        self.service.tick(self.cfg)
        return self.store.outbox("dba", date)

    def result(self, unit, date):
        return self.store.unit(unit, date)["body"]["result"]


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.h = Harness(self._tmp.name)

    def tearDown(self):
        self.h.store.close()
        self._tmp.cleanup()

    def test_first_baseline_then_no_change_are_suppressed(self):
        row = self.h.day("2026-11-10")
        self.assertEqual(row["status"], "suppressed")
        self.assertEqual({self.h.result(u, "2026-11-10")["status"] for u in ("node:my-a", "node:my-b", "schema:app")},
                         {"first_baseline"})
        row = self.h.day("2026-11-11")
        self.assertEqual(row["status"], "suppressed")
        self.assertEqual(self.h.result("node:my-a", "2026-11-11")["status"], "no_change")
        self.assertEqual(self.h.sns_client.published, [])
        self.assertNotIn("publish", self.h.sns_client.calls)

    def test_change_is_mailed_once_with_actual_periods_and_survives_restart(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "2000"
        self.h.world.tables["orders"] = "id bigint"
        row = self.h.day("2026-11-11")
        self.assertEqual(row["status"], "sent")
        self.assertEqual(len(self.h.sns_client.published), 1)
        message = self.h.sns_client.published[0]["Message"]
        self.assertIn("max_connections: 1000 -> 2000", message)
        self.assertIn("2026-11-10T03:05:00+09:00 -> 2026-11-11T03:05:00+09:00", message)
        self.assertIn("database=appdb/table/orders", message)
        self.assertIn("DBA 팀", self.h.sns_client.published[0]["Subject"])
        self.h.restart()
        for minute in ("04:10:00", "05:00:00", "23:59:00"):
            self.h.clock.set(f"2026-11-11T{minute}")
            self.h.service.tick(self.h.cfg)
        self.assertEqual(len(self.h.sns_client.published), 1)
        self.assertEqual(self.h.world.capture_log.count(("my-a", "parameters", False)), 2)

    def test_schema_uses_unique_verified_primary_and_follows_failover(self):
        self.h.day("2026-11-10")
        self.assertIn(("my-a", "schema", True), self.h.world.capture_log)
        self.assertNotIn(("my-b", "schema", True), self.h.world.capture_log)
        self.h.world.roles = {"my-a": "secondary", "my-b": "primary"}
        row = self.h.day("2026-11-11")
        self.assertIn(("my-b", "schema", True), self.h.world.capture_log)
        result = self.h.result("schema:app", "2026-11-11")
        self.assertEqual(result["status"], "no_change")
        self.assertEqual(result["current"]["identity"], "mysql:server_uuid=bbbb")
        self.assertEqual(row["status"], "suppressed")

    def test_ambiguous_election_defers_then_reports_at_deadline(self):
        self.h.world.roles = {"my-a": "primary", "my-b": "primary"}
        self.h.clock.set("2026-11-10T03:05:00")
        self.h.service.tick(self.h.cfg)
        unit = self.h.store.unit("schema:app", "2026-11-10")
        self.assertEqual(unit["phase"], "pending")
        self.assertEqual(unit["body"]["last_error"]["class"], "deferred")
        self.assertFalse([c for c in self.h.world.capture_log if c[1] == "schema"])
        self.h.clock.set("2026-11-10T03:06:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.unit("schema:app", "2026-11-10")["attempts"], 1)
        self.h.clock.set("2026-11-10T04:00:30")
        self.h.service.tick(self.h.cfg)
        result = self.h.result("schema:app", "2026-11-10")
        self.assertEqual(result["status"], "attention")
        self.assertEqual(result["flags"][0]["code"], "capture_failed_at_deadline")
        self.assertEqual(self.h.store.outbox("dba", "2026-11-10")["status"], "sent")

    def test_unknown_probe_role_defers(self):
        self.h.world.roles["my-b"] = "unknown"
        self.h.clock.set("2026-11-10T03:05:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.unit("schema:app", "2026-11-10")["phase"], "pending")

    def test_identity_change_between_election_and_capture_is_rejected(self):
        self.h.world.capture_role_override = ("primary", "mysql:server_uuid=cccc")
        self.h.clock.set("2026-11-10T03:05:00")
        self.h.service.tick(self.h.cfg)
        unit = self.h.store.unit("schema:app", "2026-11-10")
        self.assertEqual(unit["phase"], "pending")
        self.assertIn("between election and capture", unit["body"]["last_error"]["detail"])
        self.assertIsNone(self.h.store.history(rs.history_key("schema", rs.Service.targets(self.h.cfg)["schema:app"]["item"])))

    def test_node_identity_change_starts_separate_history_and_is_reported(self):
        self.h.day("2026-11-10")
        self.h.world.identity["my-a"] = "mysql:server_uuid=zzzz"
        row = self.h.day("2026-11-11")
        result = self.h.result("node:my-a", "2026-11-11")
        self.assertEqual(result["status"], "attention")
        self.assertIn("identity_changed", [flag["code"] for flag in result["flags"]])
        self.assertEqual(result["scopes"][0]["state"], "first_baseline")
        self.assertEqual(row["status"], "sent")

    def test_capture_failure_retries_with_backoff_and_reports_even_without_changes(self):
        self.h.day("2026-11-10")
        self.h.world.fail[("my-b", "parameters")] = ConnectionError("connection refused password=hunter2")
        self.h.clock.set("2026-11-11T03:05:00")
        self.h.service.tick(self.h.cfg)
        self.h.clock.set("2026-11-11T03:07:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.unit("node:my-b", "2026-11-11")["attempts"], 1)
        self.h.clock.set("2026-11-11T03:11:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.unit("node:my-b", "2026-11-11")["attempts"], 2)
        self.h.clock.set("2026-11-11T04:00:30")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.outbox("dba", "2026-11-11")["status"], "sent")
        message = self.h.sns_client.published[-1]["Message"]
        self.assertIn("capture_failed_at_deadline", message)
        self.assertNotIn("hunter2", message)
        self.assertNotIn("hunter2", (Path(self.h.tmp) / "daily-reporting.db").read_bytes().decode("latin-1"))

    def test_runner_started_after_deadline_reports_missed_without_late_capture(self):
        self.h.clock.set("2026-11-10T09:00:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.world.capture_log, [])
        self.assertEqual(self.h.result("node:my-a", "2026-11-10")["flags"][0]["code"], "missed")
        self.assertEqual(self.h.store.outbox("dba", "2026-11-10")["status"], "sent")

    def test_before_collection_time_nothing_happens(self):
        self.h.clock.set("2026-11-10T02:59:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.units_on("2026-11-10"), [])

    def test_incomplete_scope_keeps_last_complete_baseline_with_real_date(self):
        self.h.day("2026-11-10")
        self.h.world.schema_incomplete = ("database=appdb",)
        self.h.world.tables["orders"] = "id bigint"
        self.h.day("2026-11-11")
        result = self.h.result("schema:app", "2026-11-11")
        self.assertEqual(result["status"], "attention")
        self.assertEqual(result["scopes"][0]["state"], "incomplete_current")
        self.h.world.schema_incomplete = ()
        self.h.day("2026-11-12")
        result = self.h.result("schema:app", "2026-11-12")
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["scopes"][0]["baseline_date"], "2026-11-10")
        self.assertEqual(result["scopes"][0]["baseline_captured_at_local"], "2026-11-10T03:05:00+09:00")
        self.assertEqual(result["scopes"][0]["baseline_captured_at"], "2026-11-09T18:05:00+00:00")

    def test_missing_scope_is_not_deletion_and_new_scope_is_not_first_baseline(self):
        self.h.world.schema_scopes = ("database=appdb", "schema=extra")
        self.h.day("2026-11-10")
        self.h.world.schema_scopes = ("database=appdb",)
        self.h.day("2026-11-11")
        result = self.h.result("schema:app", "2026-11-11")
        states = {scope["scope"]: scope["state"] for scope in result["scopes"]}
        self.assertEqual(states["schema=extra"], "missing_scope")
        self.assertEqual(result["status"], "attention")
        self.h.world.schema_scopes = ("database=appdb", "schema=new")
        self.h.day("2026-11-12")
        states = {s["scope"]: s["state"] for s in self.h.result("schema:app", "2026-11-12")["scopes"]}
        self.assertEqual(states["schema=new"], "new_scope")

    def test_incomplete_parameters_never_become_baseline(self):
        self.h.world.param_complete = False
        self.h.day("2026-11-10")
        result = self.h.result("node:my-a", "2026-11-10")
        self.assertEqual(result["status"], "attention")
        key = result["history_key"]
        self.assertEqual(self.h.store.history(key)["scopes"], {})
        self.h.world.params["my-a"] = {}
        self.h.world.param_complete = True
        self.h.day("2026-11-11")
        result = self.h.result("node:my-a", "2026-11-11")
        self.assertIn("empty_parameters", [f["code"] for f in result["flags"]])
        self.assertEqual(self.h.store.history(key)["scopes"], {})

    def test_declared_unavailable_node_is_not_assumed_normal(self):
        doc = copy.deepcopy(self.h.cfg)
        doc["nodes"][1].update(accessible=False, unavailable_reason="RDS standby not reachable", secret_id=EMPTY,
                               endpoint={"host": "", "port": None})
        self.h.cfg = rc.validate(doc)
        self.h.day("2026-11-10")
        result = self.h.result("node:my-b", "2026-11-10")
        self.assertEqual(result["flags"][0]["code"], "declared_unavailable")
        self.assertNotIn("my-b", self.h.world.probe_log)
        self.assertEqual(self.h.store.outbox("dba", "2026-11-10")["status"], "sent")

    def test_journal_holds_refs_not_snapshot_bodies(self):
        self.h.world.params["my-a"]["ssl_key"] = "SuperSecretKeyMaterial"
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["ssl_key"] = "OtherSecretKeyMaterial"
        self.h.day("2026-11-11")
        unit = self.h.store.unit("node:my-a", "2026-11-11")
        self.assertEqual(set(unit["body"]["current"]) >= {"key", "digest"}, True)
        raw = (Path(self.h.tmp) / "daily-reporting.db").read_bytes().decode("latin-1")
        self.assertNotIn("SuperSecretKeyMaterial", raw)
        self.assertNotIn("innodb_buffer_pool_size", raw)
        self.assertIn("<redacted>", self.h.sns_client.published[-1]["Message"])
        self.assertNotIn("SecretKeyMaterial", self.h.sns_client.published[-1]["Message"])

    def test_bounded_mail_counts_omissions(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"].update({f"p{i:04d}": str(i) for i in range(500)})
        self.h.day("2026-11-11")
        message = self.h.sns_client.published[-1]["Message"]
        self.assertIn("omitted", message)
        self.assertLess(len(message.encode()), 120_000)

    def test_uncertain_publish_is_not_retried(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.sns_client.fail = [TimeoutError("read timeout")]
        row = self.h.day("2026-11-11")
        self.assertEqual(row["status"], "uncertain")
        for minute in ("04:30:00", "06:00:00"):
            self.h.clock.set(f"2026-11-11T{minute}")
            self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.sns_client.calls.count("publish"), 1)
        self.assertEqual(self.h.store.outbox("dba", "2026-11-11")["status"], "uncertain")

    def test_definite_rejection_retries_bounded(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.sns_client.fail = [ClientError("Throttled", 400)] * 3
        row = self.h.day("2026-11-11")
        self.assertEqual(row["status"], "retry")
        for minute in ("04:20:00", "05:00:00", "07:00:00", "09:00:00"):
            self.h.clock.set(f"2026-11-11T{minute}")
            self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.outbox("dba", "2026-11-11")["status"], "failed")
        self.assertEqual(self.h.sns_client.calls.count("publish"), 3)

    def test_crash_during_publish_becomes_uncertain(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.clock.set("2026-11-11T03:05:00")
        self.h.service.tick(self.h.cfg)
        self.h.clock.set("2026-11-11T04:00:30")
        self.h.service.process_date(self.h.cfg, "2026-11-11", SEOUL, self.h.clock(), "2026-11-11")
        self.h.store.set_outbox("dba", "2026-11-11", "publishing", self.h.clock(), expect=("pending",))
        self.h.restart()
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.outbox("dba", "2026-11-11")["status"], "uncertain")
        self.assertEqual(self.h.sns_client.published, [])

    def test_subscription_drift_blocks_publish(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.sns_client.subs.append({"Protocol": "email", "Endpoint": "outsider@example.org",
                                       "SubscriptionArn": f"{TOPIC}:sub-x"})
        row = self.h.day("2026-11-11")
        self.assertEqual(row["status"], "blocked")
        self.assertIn("extra_subscribers", row["detail"]["blocked"])
        self.h.sns_client.subs.pop()
        self.h.sns_client.subs[0]["SubscriptionArn"] = "PendingConfirmation"
        self.h.clock.set("2026-11-11T05:01:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.outbox("dba", "2026-11-11")["detail"]["blocked"], ["pending_confirmation"])
        self.assertNotIn("publish", self.h.sns_client.calls)
        self.h.sns_client.subs[0]["SubscriptionArn"] = f"{TOPIC}:sub-0"
        self.h.clock.set("2026-11-11T06:02:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.outbox("dba", "2026-11-11")["status"], "sent")

    def test_same_day_target_change_before_delivery_recomposes(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.world.params["my-b"]["max_connections"] = "7"
        self.h.sns_client.subs.append({"Protocol": "email", "Endpoint": "outsider@example.org",
                                       "SubscriptionArn": f"{TOPIC}:sub-x"})
        self.assertEqual(self.h.day("2026-11-11")["status"], "blocked")
        doc = copy.deepcopy(self.h.cfg)
        doc["recipient_groups"][0]["target_ids"] = ["node:my-b", "schema:app"]
        doc["nodes"][0]["parameters_enabled"] = False
        self.h.cfg = rc.validate(doc)
        self.h.sns_client.subs.pop()
        self.h.clock.set("2026-11-11T05:01:00")
        self.h.service.tick(self.h.cfg)
        row = self.h.store.outbox("dba", "2026-11-11")
        self.assertEqual(row["status"], "sent")
        self.assertTrue(row["detail"]["recomposed"])
        message = self.h.sns_client.published[-1]["Message"]
        self.assertNotIn("node:my-a", message)
        self.assertIn("node:my-b", message)

    def test_disabled_group_cancels_pending(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.sns_client.subs[0]["SubscriptionArn"] = "PendingConfirmation"
        self.h.day("2026-11-11")
        doc = copy.deepcopy(self.h.cfg)
        doc["recipient_groups"][0]["enabled"] = False
        doc["recipient_groups"].append({"id": "ops", "name": "Ops", "topic_arn": TOPIC + "-ops",
                                        "emails": ["ops@example.com"], "target_ids": ["node:my-a", "node:my-b",
                                                                                      "schema:app"]})
        self.h.cfg = rc.validate(doc)
        self.h.clock.set("2026-11-11T05:01:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.outbox("dba", "2026-11-11")["status"], "cancelled")
        self.assertIsNone(self.h.store.outbox("ops", "2026-11-11"))

    def test_retention_keeps_live_baseline_and_expired_baseline_becomes_gap(self):
        self.h.day("2026-11-01")
        self.h.day("2026-11-02")
        self.h.day("2026-12-02")
        self.assertEqual(self.h.result("node:my-a", "2026-12-02")["scopes"][0]["baseline_date"], "2026-11-02")
        self.assertTrue(any("2026-11-01" in key for key in self.h.s3.deleted))
        self.h.clock.set("2027-01-10T02:00:00")
        self.h.service.tick(self.h.cfg)
        self.assertTrue(any("2026-12-02" in key for key in self.h.s3.deleted))
        self.h.day("2027-01-10")
        result = self.h.result("node:my-a", "2027-01-10")
        self.assertEqual(result["scopes"][0]["state"], "baseline_gap")
        self.assertIn("retention_expired", result["scopes"][0]["detail"])
        self.assertEqual(result["status"], "attention")

    def test_disabled_config_tick_refuses(self):
        doc = copy.deepcopy(self.h.cfg); doc["enabled"] = False
        with self.assertRaises(ValueError):
            self.h.service.tick(rc.validate(doc))


if __name__ == "__main__":
    unittest.main()
