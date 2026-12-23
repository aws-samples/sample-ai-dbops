"""Offline end-to-end daily simulation: fake clock, fake S3, fake SNS, fake collectors.

No AWS, no database and no network is used. Every assertion here is about policy behaviour:
one run per local day, baseline-first, per-scope baselines, partial coverage never implying
deletions, durable notices across an SNS outage, bounded retention and reader-side redaction.
"""
import io
import json
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daily.config import validate
from daily.runtime import Notifier, SnapshotStore, StorageError
from daily.service import Service, check_env, main
from daily.store import Store

DB1_SM_ARN = "arn:aws:secretsmanager:ap-northeast-2:123456789012:secret:dbops/db-1"  # Secrets Manager ARN 참조(자격증명 아님)
# 스냅샷에서 가려져야 하는 가짜 파라미터 값
OLD_FAKE_PW = "oldS3cret"
NEW_FAKE_PW = "newS3cret"

SEOUL = ZoneInfo("Asia/Seoul")
SERVER_ID = "123456789012/ap-northeast-2/db-1"
KMS = "arn:aws:kms:ap-northeast-2:123456789012:key/1111aaaa-2222-3333-4444-555566667777"
TOPIC = "arn:aws:sns:ap-northeast-2:123456789012:ai-dbops-reports"


def epoch(text):
    return datetime.fromisoformat(text).replace(tzinfo=SEOUL).timestamp()


def config(**overrides):
    document = {"version": 1, "enabled": True,
                "storage": {"bucket": "ai-dbops-daily", "prefix": "daily", "kms_key_arn": KMS,
                            "retention_days": 30, "max_deletes_per_run": 2},
                "notifications": {"topic_arn": TOPIC},
                "servers": [{"server_id": SERVER_ID, "db_identifier": "db-1", "engine": "mysql",
                             "enabled": True, "timezone": "Asia/Seoul", "run_at": "02:30",
                             "region": "ap-northeast-2",
                             "secret_id": DB1_SM_ARN}]}
    document.update(overrides)
    return validate(document)


def snapshot(parameters=None, objects=None, coverage=None, errors=None, captured="2026-10-18T02:30:00+09:00"):
    objects = objects or {}
    base = {"parameters": {"complete": True}}
    base.update({entry["scope"]: {"complete": True} for entry in objects.values()})
    if coverage:
        base.update(coverage)
    return {"schema_version": 1, "engine": "mysql", "captured_at": captured,
            "parameters": parameters or {}, "objects": objects, "coverage": base, "errors": errors or []}


class FakeS3:
    def __init__(self):
        self.objects, self.deleted = {}, []
        self.sse, self.versioned = "aws:kms", False
        self.fail_put = self.fail_get = self.fail_delete = None

    def put_object(self, Bucket, Key, Body, ContentType, ServerSideEncryption, SSEKMSKeyId, Metadata):
        if self.fail_put:
            raise self.fail_put
        self.objects[Key] = {"body": Body, "meta": dict(Metadata), "sse": self.sse, "kms": SSEKMSKeyId}
        return {"ServerSideEncryption": self.sse, "SSEKMSKeyId": SSEKMSKeyId}

    def get_object(self, Bucket, Key):
        if self.fail_get:
            raise self.fail_get
        if Key not in self.objects:
            raise RuntimeError(f"NoSuchKey: {Key}")
        stored = self.objects[Key]
        return {"ServerSideEncryption": stored["sse"], "SSEKMSKeyId": stored["kms"],
                "Metadata": stored["meta"], "Body": io.BytesIO(stored["body"])}

    def delete_object(self, Bucket, Key):
        if self.fail_delete:
            raise self.fail_delete
        self.objects.pop(Key, None)
        self.deleted.append(Key)
        return {"VersionId": "v1", "DeleteMarker": True} if self.versioned else {}


class FakeSNS:
    def __init__(self):
        self.messages, self.fail = [], None

    def publish(self, TopicArn, Subject, Message):
        if self.fail:
            raise self.fail
        self.messages.append({"subject": Subject, "body": json.loads(Message)})
        return {"MessageId": str(len(self.messages))}


class FakeCapture:
    def __init__(self):
        self.result = snapshot({"max_connections": 100})
        self.error = None
        self.calls = []

    def __call__(self, target):
        self.calls.append(target)
        if self.error:
            raise self.error
        return self.result(target) if callable(self.result) else json.loads(json.dumps(self.result))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = config()
        self.s3, self.sns, self.capture = FakeS3(), FakeSNS(), FakeCapture()
        self.store = Store(Path(self.tmp.name) / "daily.db")
        self.now = epoch("2026-10-18T01:00:00")
        self.service = self.build("owner-a")

    def build(self, owner):
        snapshots = SnapshotStore(self.cfg["storage"]["bucket"], self.cfg["storage"]["prefix"], KMS,
                                  client=self.s3)
        notifier = Notifier(TOPIC, client=self.sns)
        return Service(self.cfg, self.store, snapshots, notifier, capture=self.capture,
                       clock=lambda: self.now, owner=owner)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def at(self, text, service=None):
        self.now = epoch(text)
        (service or self.service).tick()

    @property
    def server(self):
        return self.cfg["servers"][0]

    def kinds(self):
        return [message["body"]["kind"] for message in self.sns.messages]

    def recorded(self):
        return [row["kind"] for row in self.store.notices_of(SERVER_ID) if row["status"] == "recorded"]

    def run_of(self, date):
        return self.store.get_run(SERVER_ID, date)


class ScheduleTests(Base):
    def test_not_due_before_local_run_time(self):
        self.at("2026-10-18T02:29:00")
        self.assertEqual(self.capture.calls, [])
        self.assertIsNone(self.run_of("2026-10-18"))

    def test_first_run_is_baseline_only_without_a_change_notice(self):
        self.at("2026-10-18T02:30:00")
        self.assertEqual(len(self.capture.calls), 1)
        self.assertEqual(self.capture.calls[0]["server_id"], SERVER_ID)
        self.assertNotIn("timezone", self.capture.calls[0])
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.recorded(), ["daily_baseline"])
        self.assertEqual(self.run_of("2026-10-18")["phase"], "done")
        state = self.store.read(SERVER_ID)
        self.assertEqual(state["scope_baselines"]["parameters"]["date"], "2026-10-18")
        self.assertEqual(state["last_success_date"], "2026-10-18")

    def test_same_day_is_never_captured_twice(self):
        self.at("2026-10-18T02:30:00")
        self.at("2026-10-18T05:00:00")
        self.at("2026-10-18T23:59:00")
        self.assertEqual(len(self.capture.calls), 1)

    def test_restart_catches_up_once_and_never_backfills(self):
        self.at("2026-10-18T02:30:00")
        restarted = self.build("owner-b")  # New process, same journal.
        self.at("2026-10-18T09:00:00", restarted)
        self.assertEqual(len(self.capture.calls), 1)
        self.at("2026-10-21T10:00:00", restarted)  # Two local days were missed entirely.
        self.assertEqual(len(self.capture.calls), 2)
        self.at("2026-10-21T11:00:00", restarted)
        self.assertEqual(len(self.capture.calls), 2)
        self.assertEqual([record["target_date"] for record in self.store.list_snapshots(SERVER_ID)],
                         ["2026-10-18", "2026-10-21"])
        self.assertIsNone(self.run_of("2026-10-19"))
        self.assertIsNone(self.run_of("2026-10-20"))

    def test_lease_keeps_a_second_process_out(self):
        other = self.build("owner-b")
        self.now = epoch("2026-10-18T02:30:00")
        self.store.claim(SERVER_ID, "2026-10-18", "job", "owner-a", self.now, self.cfg["lease_seconds"])
        other.tick()
        self.assertEqual(self.capture.calls, [])
        self.assertEqual(self.run_of("2026-10-18")["owner"], "owner-a")

    def test_nonexistent_local_time_is_reported_not_guessed(self):
        self.cfg = config(servers=[dict(self.cfg["servers"][0], timezone="America/New_York", run_at="02:30")])
        service = self.build("owner-dst")
        self.now = datetime(2026, 3, 8, 12, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
        service.tick()
        self.assertEqual(self.capture.calls, [])
        self.assertEqual(self.kinds(), ["daily_schedule_invalid"])


class ComparisonTests(Base):
    def day_one(self):
        self.capture.result = snapshot({"max_connections": 100},
                                       {"app.t1": {"scope": "tables", "ddl": "a"}})
        self.at("2026-10-18T02:30:00")

    def test_changes_are_notified_with_the_actual_baseline_date(self):
        self.day_one()
        self.capture.result = snapshot({"max_connections": 200},
                                       {"app.t2": {"scope": "tables", "ddl": "b"}},
                                       captured="2026-10-19T02:30:00+09:00")
        self.at("2026-10-19T02:30:00")
        self.assertEqual(self.kinds(), ["daily_changes"])
        body = self.sns.messages[0]["body"]
        self.assertEqual(body["target_date"], "2026-10-19")
        self.assertEqual(body["expected_baseline_date"], "2026-10-18")
        parameters = body["changes"]["parameters"]
        self.assertEqual(parameters["baseline_date"], "2026-10-18")
        self.assertEqual(parameters["changed"], [{"name": "max_connections", "previous": 100, "current": 200}])
        tables = body["changes"]["tables"]
        self.assertEqual([item["name"] for item in tables["added"]], ["app.t2"])
        self.assertEqual([item["name"] for item in tables["removed"]], ["app.t1"])

    def test_unchanged_day_is_recorded_not_published(self):
        self.day_one()
        self.capture.result = snapshot({"max_connections": 100},
                                       {"app.t1": {"scope": "tables", "ddl": "a"}},
                                       captured="2026-10-19T02:30:00+09:00")
        self.at("2026-10-19T02:30:00")
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.recorded(), ["daily_baseline", "daily_no_change"])

    def test_partial_capture_alerts_and_keeps_the_last_successful_scope_baseline(self):
        self.day_one()
        # Day two: the tables scope could not be read. No deletion may be inferred from that.
        self.capture.result = snapshot({"max_connections": 100}, {},
                                       coverage={"tables": {"complete": False, "error": "permission_denied"}},
                                       captured="2026-10-19T02:30:00+09:00")
        self.at("2026-10-19T02:30:00")
        self.assertIn("daily_capture_incomplete", self.kinds())
        self.assertNotIn("daily_changes", self.kinds())
        incomplete = next(m["body"] for m in self.sns.messages if m["body"]["kind"] == "daily_capture_incomplete")
        self.assertEqual(incomplete["incomplete_scopes"], ["tables"])
        self.assertEqual(incomplete["error_class"], "permission_denied")
        state = self.store.read(SERVER_ID)
        self.assertEqual(state["scope_baselines"]["tables"]["date"], "2026-10-18")
        self.assertEqual(state["scope_baselines"]["parameters"]["date"], "2026-10-19")
        self.assertEqual(state["last_success_date"], "2026-10-18")
        # Day three: the scope is readable again and the real deletion is compared against day one.
        self.sns.messages.clear()
        # A scope read successfully with zero objects still declares its coverage.
        self.capture.result = snapshot({"max_connections": 100}, {},
                                       coverage={"tables": {"complete": True}},
                                       captured="2026-10-20T02:30:00+09:00")
        self.at("2026-10-20T02:30:00")
        self.assertEqual(self.kinds(), ["daily_changes"])
        tables = self.sns.messages[0]["body"]["changes"]["tables"]
        self.assertEqual(tables["baseline_date"], "2026-10-18")
        self.assertEqual([item["name"] for item in tables["removed"]], ["app.t1"])

    def test_partial_capture_is_alerted_even_when_other_scopes_changed(self):
        self.day_one()
        self.capture.result = snapshot({"max_connections": 300}, {},
                                       coverage={"tables": {"complete": False, "error": "timeout after 60s"}},
                                       captured="2026-10-19T02:30:00+09:00")
        self.at("2026-10-19T02:30:00")
        self.assertEqual(sorted(self.kinds()), ["daily_capture_incomplete", "daily_changes"])

    def test_capture_errors_without_incomplete_scope_still_alert(self):
        self.capture.result = snapshot({"max_connections": 100}, errors=["skipped view definitions"])
        self.at("2026-10-18T02:30:00")
        self.assertEqual(self.kinds(), ["daily_capture_incomplete"])
        self.assertEqual(self.recorded(), ["daily_baseline"])

    def test_unreadable_baseline_object_never_fabricates_changes(self):
        self.day_one()
        self.s3.objects.clear()  # Baseline object is gone, journal still references it.
        self.capture.result = snapshot({"max_connections": 100},
                                       {"app.t1": {"scope": "tables", "ddl": "a"}},
                                       captured="2026-10-19T02:30:00+09:00")
        self.at("2026-10-19T02:30:00")
        self.assertIn("daily_baseline_gap", self.kinds())
        self.assertNotIn("daily_changes", self.kinds())
        self.assertEqual(sorted(self.kinds()), ["daily_baseline_gap", "daily_no_comparison"])
        self.assertEqual(self.recorded(), ["daily_baseline"])


class FailureTests(Base):
    def test_capture_failure_is_terminal_for_the_day_and_never_deletes(self):
        self.capture.error = RuntimeError("Access denied for user 'daily'")
        self.at("2026-10-18T02:30:00")
        self.assertEqual(self.kinds(), ["daily_capture_failed"])
        self.assertEqual(self.sns.messages[0]["body"]["error_class"], "auth_failed")
        self.assertEqual(self.run_of("2026-10-18")["phase"], "failed")
        self.assertEqual(self.store.read(SERVER_ID)["scope_baselines"], {})
        self.assertEqual(self.store.list_snapshots(SERVER_ID), [])
        self.at("2026-10-18T06:00:00")
        self.assertEqual(len(self.capture.calls), 1)

    def test_invalid_snapshot_contract_is_a_failure_not_an_empty_capture(self):
        self.capture.result = {"schema_version": 1, "engine": "mysql",
                               "captured_at": "2026-10-18T02:30:00+09:00",
                               "parameters": {}, "objects": {"app.t1": {"scope": "tables"}},
                               "coverage": {"parameters": {"complete": True}}, "errors": []}
        self.at("2026-10-18T02:30:00")
        self.assertEqual(self.kinds(), ["daily_capture_failed"])
        self.assertEqual(self.store.read(SERVER_ID)["scope_baselines"], {})

    def test_storage_failure_stops_before_any_baseline(self):
        self.s3.fail_put = RuntimeError("AccessDenied on s3:PutObject")
        self.at("2026-10-18T02:30:00")
        self.assertEqual(self.kinds(), ["daily_storage_failed"])
        self.assertEqual(self.store.list_snapshots(SERVER_ID), [])
        self.assertEqual(self.store.read(SERVER_ID)["scope_baselines"], {})

    def test_object_must_be_sse_kms(self):
        self.s3.sse = "AES256"
        self.at("2026-10-18T02:30:00")
        self.assertEqual(self.kinds(), ["daily_storage_failed"])

    def test_tampered_snapshot_digest_is_rejected(self):
        self.at("2026-10-18T02:30:00")
        key = self.store.list_snapshots(SERVER_ID)[0]["key"]
        self.s3.objects[key]["body"] = b'{"schema_version":1}'
        self.capture.result = snapshot({"max_connections": 999}, captured="2026-10-19T02:30:00+09:00")
        self.at("2026-10-19T02:30:00")
        self.assertIn("daily_baseline_gap", self.kinds())

    def test_oversized_snapshot_is_refused_before_upload(self):
        store = SnapshotStore("ai-dbops-daily", "daily", KMS, client=self.s3, max_bytes=512)
        with self.assertRaises(StorageError):
            store.put(SERVER_ID, "2026-10-18", "job", snapshot({f"p{i}": "x" * 20 for i in range(100)}))
        self.assertEqual(self.s3.objects, {})

    def test_sns_subject_is_sanitized(self):
        notifier = Notifier(TOPIC, client=self.sns)
        notifier.publish({"kind": "daily_changes", "server_id": "acct/region/db\n1\t2"})
        subject = self.sns.messages[0]["subject"]
        self.assertNotIn("\n", subject)
        self.assertLessEqual(len(subject), 100)

    def test_scoped_delete_refuses_foreign_keys(self):
        store = SnapshotStore("ai-dbops-daily", "daily", KMS, client=self.s3)
        with self.assertRaises(StorageError):
            store.delete("other-prefix/x.json")
        with self.assertRaises(StorageError):
            store.get("other-prefix/x.json")


class NotificationDurabilityTests(Base):
    def test_sns_outage_retries_from_the_journal_without_recapturing(self):
        self.at("2026-10-18T02:30:00")
        self.capture.result = snapshot({"max_connections": 500}, captured="2026-10-19T02:30:00+09:00")
        self.sns.fail = RuntimeError("Throttling: rate exceeded")
        self.at("2026-10-19T02:30:00")
        self.assertEqual(self.kinds(), [])
        pending = self.store.outbox_rows(SERVER_ID, "pending")
        self.assertEqual([row["kind"] for row in pending], ["daily_changes"])
        self.assertEqual(pending[0]["attempts"], 1)
        self.assertEqual(self.run_of("2026-10-19")["phase"], "done")
        self.sns.fail = None
        self.at("2026-10-19T03:00:00")
        self.assertEqual(self.kinds(), ["daily_changes"])
        self.assertEqual(len(self.capture.calls), 2)
        self.assertEqual(self.store.outbox_rows(SERVER_ID, "pending"), [])

    def test_failure_alert_survives_an_sns_outage(self):
        self.capture.error = RuntimeError("connection refused")
        self.sns.fail = RuntimeError("SNS unavailable")
        self.at("2026-10-18T02:30:00")
        self.assertEqual(self.kinds(), [])
        self.assertEqual([row["kind"] for row in self.store.outbox_rows(SERVER_ID, "pending")],
                         ["daily_capture_failed"])
        self.sns.fail = None
        self.at("2026-10-18T03:00:00")
        self.assertEqual(self.kinds(), ["daily_capture_failed"])
        self.assertEqual(len(self.capture.calls), 1)

    def test_retries_are_bounded_then_exhausted(self):
        self.capture.error = RuntimeError("connection refused")
        self.sns.fail = RuntimeError("SNS unavailable")
        self.at("2026-10-18T02:30:00")
        for hour in range(3, 12):
            self.at(f"2026-10-18T{hour:02d}:00:00")
        rows = self.store.outbox_rows(SERVER_ID)
        self.assertEqual([row["status"] for row in rows], ["exhausted"])
        self.assertEqual(rows[0]["attempts"], self.cfg["max_notify_attempts"])
        self.assertEqual(self.store.retry_notices(SERVER_ID, self.now), 1)
        self.sns.fail = None
        self.at("2026-10-18T13:00:00")
        self.assertEqual(self.kinds(), ["daily_capture_failed"])

    def test_operational_warnings_are_rate_limited(self):
        self.cfg = config(servers=[dict(self.cfg["servers"][0], timezone="America/New_York")])
        service = self.build("owner-dst")
        for minute in (0, 30):
            self.now = datetime(2026, 3, 8, 12, minute, tzinfo=ZoneInfo("America/New_York")).timestamp()
            service.tick()
        self.assertEqual(self.kinds(), ["daily_schedule_invalid"])


class RetentionTests(Base):
    def seed_old_snapshot(self, target_date):
        key = f"daily/{target_date}/old.json"
        self.s3.objects[key] = {"body": b"{}", "meta": {}, "sse": "aws:kms", "kms": KMS}
        self.store.record_snapshot = None  # Index writes go through commit; insert directly for the fixture.
        with self.store.lock:
            self.store.db.execute("INSERT OR REPLACE INTO snapshots(server,target_date,key,digest,created) "
                                  "VALUES (?,?,?,?,?)", (SERVER_ID, target_date, key, "x" * 64, 0))
        return key

    def test_expired_snapshots_are_deleted_bounded_and_current_is_protected(self):
        keys = [self.seed_old_snapshot(date) for date in ("2026-08-01", "2026-08-02", "2026-08-03")]
        self.at("2026-10-18T02:30:00")
        self.assertEqual(self.s3.deleted, keys[:2])  # max_deletes_per_run = 2
        remaining = [record["target_date"] for record in self.store.list_snapshots(SERVER_ID)]
        self.assertEqual(remaining, ["2026-08-03", "2026-10-18"])
        self.assertIn(self.store.list_snapshots(SERVER_ID)[-1]["key"], self.s3.objects)

    def test_retention_that_removes_a_held_baseline_is_explained_not_faked(self):
        self.capture.result = snapshot({"max_connections": 100}, {"app.t1": {"scope": "tables", "ddl": "a"}})
        self.at("2026-10-18T02:30:00")
        held = self.store.list_snapshots(SERVER_ID)[0]["key"]
        # The tables scope keeps failing, so its baseline stays on day one while parameters move on.
        self.capture.result = snapshot({"max_connections": 100}, {},
                                       coverage={"tables": {"complete": False, "error": "permission_denied"}},
                                       captured="2026-11-20T02:30:00+09:00")
        self.at("2026-11-20T02:30:00")  # Day one is now older than retention_days.
        self.assertIn(held, self.s3.deleted)
        state = self.store.read(SERVER_ID)
        self.assertNotIn("tables", state["scope_baselines"])
        self.assertEqual(state["baseline_gap"]["tables"]["reason"], "retention_expired")
        self.sns.messages.clear()
        self.capture.result = snapshot({"max_connections": 100}, {"app.t1": {"scope": "tables", "ddl": "a"}},
                                       captured="2026-11-21T02:30:00+09:00")
        self.at("2026-11-21T02:30:00")
        self.assertIn("daily_baseline_gap", self.kinds())
        gap = next(m["body"] for m in self.sns.messages if m["body"]["kind"] == "daily_baseline_gap")
        self.assertEqual(gap["gaps"]["tables"]["reason"], "retention_expired")
        self.assertEqual(gap["gaps"]["tables"]["baseline_date"], "2026-10-18")

    def test_versioned_bucket_limitation_is_reported(self):
        self.s3.versioned = True
        self.seed_old_snapshot("2026-08-01")
        self.at("2026-10-18T02:30:00")
        self.assertIn("daily_retention_versioned", self.kinds())

    def test_delete_failure_keeps_the_index_entry(self):
        key = self.seed_old_snapshot("2026-08-01")
        self.s3.fail_delete = RuntimeError("AccessDenied on s3:DeleteObject")
        self.at("2026-10-18T02:30:00")
        self.assertIn("daily_retention_failed", self.kinds())
        self.assertIn(key, [record["key"] for record in self.store.list_snapshots(SERVER_ID)])


class MissedDayTests(Base):
    def test_a_day_that_crashed_before_capture_is_marked_missed_not_captured_late(self):
        self.now = epoch("2026-10-18T02:30:00")
        self.store.claim(SERVER_ID, "2026-10-18", "job", "owner-a", self.now, self.cfg["lease_seconds"])
        self.at("2026-10-20T03:00:00")  # Process returns two local days later.
        self.assertEqual([call for call in self.capture.calls], self.capture.calls[-1:])
        missed = next(m["body"] for m in self.sns.messages if m["body"]["kind"] == "daily_run_missed")
        self.assertEqual(missed["target_date"], "2026-10-18")
        self.assertEqual(self.run_of("2026-10-18")["phase"], "failed")
        self.assertEqual([record["target_date"] for record in self.store.list_snapshots(SERVER_ID)],
                         ["2026-10-20"])

    def test_an_old_captured_day_still_finishes_its_comparison(self):
        self.now = epoch("2026-10-18T02:30:00")
        self.service.process(self.server, self.now)
        # Simulate a crash right after the capture commit of day one.
        self.store.commit(SERVER_ID, "2026-10-18", "owner-a", "captured", self.now,
                          body=self.run_of("2026-10-18")["body"])
        restarted = self.build("owner-b")
        self.at("2026-10-19T09:00:00", restarted)
        self.assertEqual(self.run_of("2026-10-18")["phase"], "done")
        self.assertEqual(self.run_of("2026-10-19")["phase"], "done")
        self.assertNotIn("daily_run_missed", self.kinds())


class SecrecyTests(Base):
    def test_values_are_redacted_and_never_written_to_the_state_volume(self):
        self.capture.result = snapshot({"max_connections": 100, "master_password": OLD_FAKE_PW})
        self.at("2026-10-18T02:30:00")
        self.capture.result = snapshot(
            {"max_connections": 100, "master_password": NEW_FAKE_PW},
            {"app.lnk": {"scope": "links",
                         "ddl": "CREATE DATABASE LINK app CONNECT TO remote IDENTIFIED BY topSecret1"}},
            captured="2026-10-19T02:30:00+09:00")
        self.at("2026-10-19T02:30:00")
        body = json.dumps(self.sns.messages[0]["body"])
        self.assertIn("<redacted>", body)
        self.assertNotIn("newS3cret", body)
        self.assertNotIn("oldS3cret", body)
        self.assertNotIn("topSecret1", body)
        for path in Path(self.tmp.name).rglob("*"):
            if path.is_file():
                blob = path.read_bytes()
                for secret in (b"oldS3cret", b"newS3cret", b"topSecret1"):
                    self.assertNotIn(secret, blob, f"{secret!r} leaked into {path.name}")

    def test_snapshot_payload_stays_in_the_encrypted_object_only(self):
        self.at("2026-10-18T02:30:00")
        key = self.store.list_snapshots(SERVER_ID)[0]["key"]
        self.assertIn(b"max_connections", self.s3.objects[key]["body"])
        for path in Path(self.tmp.name).rglob("*"):
            if path.is_file():
                self.assertNotIn(b"max_connections", path.read_bytes())


class CliTests(unittest.TestCase):
    def test_validate_prints_one_line_json_for_the_shipped_default(self):
        from io import StringIO
        from contextlib import redirect_stdout
        buffer = StringIO()
        with redirect_stdout(buffer):
            self.assertEqual(main(["--config", str(Path(__file__).resolve().parents[1] / "config"),
                                   "--validate"]), 0)
        payload = json.loads(buffer.getvalue().strip())
        self.assertEqual(payload["enabled"], False)
        self.assertEqual(payload["targets"], 0)
        self.assertEqual(buffer.getvalue().strip().count("\n"), 0)

    def test_validate_config_subcommand_matches_the_flag(self):
        from io import StringIO
        from contextlib import redirect_stdout
        buffer = StringIO()
        with redirect_stdout(buffer):
            main(["validate-config", "--config", str(Path(__file__).resolve().parents[1] / "config")])
        self.assertTrue(json.loads(buffer.getvalue())["valid"])

    def test_unknown_collector_option_fails_validate_not_the_scheduled_minute(self):
        from daily.service import check_collector_options

        class Collectors:
            @staticmethod
            def validate_options(engine_name, options):
                if set(options) - {"databases"}:
                    raise ValueError(f"unknown options: {sorted(set(options) - {'databases'})}")
                return options

        cfg = {"servers": [{"server_id": "db-1", "engine": "mysql", "options": {"typo_option": 1}}]}
        import sys
        sys.modules["daily.collectors"] = Collectors
        try:
            out = check_collector_options(cfg)
        finally:
            del sys.modules["daily.collectors"]
        self.assertTrue(out["options_checked"])
        self.assertEqual(out["valid"], False)
        self.assertEqual(out["option_errors"][0]["server_id"], "db-1")
        self.assertIn("unknown options", out["option_errors"][0]["error"])

    def test_missing_collector_module_is_reported_as_skipped_not_as_a_pass(self):
        from daily.service import check_collector_options
        import daily as daily_pkg
        from unittest import mock
        # Missing-module simulation must clear the cached package attribute too.
        # Otherwise an earlier import bypasses the sys.modules sentinel.
        had_attr = "collectors" in daily_pkg.__dict__
        saved_attr = daily_pkg.__dict__.get("collectors")
        if had_attr:
            del daily_pkg.collectors
        try:
            with mock.patch.dict(sys.modules, {"daily.collectors": None}):
                out = check_collector_options({"servers": []})
        finally:
            if had_attr:
                daily_pkg.collectors = saved_attr
        self.assertFalse(out["options_checked"])
        self.assertTrue(out["options_skip_reason"])

    def test_run_refuses_a_disabled_configuration(self):
        with self.assertRaises(SystemExit):
            main(["--config", str(Path(__file__).resolve().parents[1] / "config")])

    def test_env_drift_is_refused(self):
        import os
        cfg = config()
        os.environ["DAILY_SNAPSHOT_BUCKET"] = "someone-elses-bucket"
        try:
            with self.assertRaises(SystemExit):
                check_env(cfg)
            os.environ["DAILY_SNAPSHOT_BUCKET"] = cfg["storage"]["bucket"]
            check_env(cfg)
        finally:
            os.environ.pop("DAILY_SNAPSHOT_BUCKET", None)


if __name__ == "__main__":
    unittest.main()
