"""Round2 integration-review regressions: oversize notice references and secret-safe logging.

Offline only: fake clock, fake S3, fake SNS, fake collectors. These tests guard two fixes that are
easy to regress silently - an oversize SNS notice that leaves no way to find the encrypted objects,
and a log statement that writes an exception message or traceback.
"""
import json
import logging
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daily.runtime import Notifier
from daily.service import Service
from daily.store import Store

from test_daily_service import (KMS, SERVER_ID, TOPIC, FakeCapture, FakeS3, FakeSNS, config, epoch,
                                snapshot)
from daily.runtime import SnapshotStore

LEAK_TEXT = "hunter2"
# Deliberately unlike any pattern in engine._SECRET_TEXT_PATTERNS: a bare high-entropy phrase.
BARE_PHRASE = "Zq7vaultPhrase9Xk"
LEAKY = f"OperationalError (1045): dsn=mysql://app:{LEAK_TEXT}@db-1:3306/appdb"


class OversizeNoticeTests(unittest.TestCase):
    """An oversize report must still carry the object identifiers, never a partial diff."""

    def setUp(self):
        self.sns = FakeSNS()
        self.notifier = Notifier(TOPIC, client=self.sns, max_bytes=900)
        self.notice = {
            "kind": "daily_changes", "server_id": SERVER_ID, "db_identifier": "db-1",
            "engine": "mysql", "target_date": "2026-10-18", "captured_at": "2026-10-18T02:30:00Z",
            "snapshot_key": "daily/db-1/2026-10-18/job.json", "snapshot_digest": "a" * 64,
            "baseline_refs": [{"date": "2026-10-17", "key": "daily/db-1/2026-10-17/job.json",
                               "digest": "b" * 64, "scopes": ["parameters"]}],
            "omitted": 4200,
            "changes": {"parameters": {"changed": [{"name": f"p{i}", "from": "a", "to": "b"}
                                                   for i in range(300)], "omitted_count": 4200}}}

    def published(self):
        return self.sns.messages[-1]["body"]

    def test_oversize_fallback_keeps_current_and_baseline_references(self):
        self.notifier.publish(self.notice)
        body = self.published()
        self.assertEqual(body["snapshot_key"], "daily/db-1/2026-10-18/job.json")
        self.assertEqual(body["snapshot_digest"], "a" * 64)
        self.assertEqual(body["baseline_refs"][0]["date"], "2026-10-17")
        self.assertEqual(body["omitted"], 4200)
        self.assertNotIn("changes", body)
        self.assertIn("encrypted snapshot objects are the complete record", body["message"])
        self.assertNotIn("stays in the journal", body["message"])
        # Baselines are per scope; the notice must not promise "yesterday's object".
        self.assertNotIn("previous day", body["message"])
        self.assertIn("per scope", body["message"])

    def test_many_baseline_references_are_bounded_then_dropped(self):
        roomy = Notifier(TOPIC, client=self.sns, max_bytes=2400)
        self.notice["baseline_refs"] = [{"date": f"2026-09-{day:02d}", "key": f"k/{day}",
                                         "digest": str(day) * 64, "scopes": [f"database=d{day}"]}
                                        for day in range(1, 26)]
        roomy.publish(self.notice)
        bounded = self.published()
        self.assertEqual(len(bounded["baseline_refs"]), Notifier.MAX_BASELINE_REFS)
        self.assertEqual(bounded["baseline_refs_omitted"], 15)

        tight = Notifier(TOPIC, client=self.sns, max_bytes=700)  # too small for any reference list
        tight.publish(self.notice)
        minimal = self.published()
        self.assertNotIn("baseline_refs", minimal)
        self.assertEqual(minimal["snapshot_key"], "daily/db-1/2026-10-18/job.json")

    def test_a_small_notice_is_published_unchanged(self):
        small = {"kind": "daily_no_change", "server_id": SERVER_ID, "target_date": "2026-10-18"}
        self.notifier.publish(small)
        self.assertEqual(self.published(), small)


class ReferenceSupplyTests(unittest.TestCase):
    """The scheduler, not the notifier, knows which objects were compared."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = config()
        self.s3, self.sns, self.capture = FakeS3(), FakeSNS(), FakeCapture()
        self.store = Store(Path(self.tmp.name) / "daily.db")
        self.now = epoch("2026-10-18T01:00:00")
        snapshots = SnapshotStore(self.cfg["storage"]["bucket"], self.cfg["storage"]["prefix"], KMS,
                                  client=self.s3)
        self.service = Service(self.cfg, self.store, snapshots, Notifier(TOPIC, client=self.sns),
                               capture=self.capture, clock=lambda: self.now, owner="owner-a")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def tick(self, text):
        self.now = epoch(text)
        self.service.tick()

    def test_change_notice_carries_both_object_references(self):
        self.capture.result = snapshot({"max_connections": 100})
        self.tick("2026-10-18T02:30:00")
        self.capture.result = snapshot({"max_connections": 200}, captured="2026-10-19T02:30:00+09:00")
        self.tick("2026-10-19T02:30:00")
        changes = [m["body"] for m in self.sns.messages if m["body"]["kind"] == "daily_changes"]
        self.assertEqual(len(changes), 1)
        notice = changes[0]
        self.assertTrue(notice["snapshot_key"].endswith(".json"))
        self.assertEqual(len(notice["snapshot_digest"]), 64)
        self.assertEqual([ref["date"] for ref in notice["baseline_refs"]], ["2026-10-18"])
        self.assertEqual(notice["baseline_refs"][0]["scopes"], ["parameters"])
        self.assertIn(notice["baseline_refs"][0]["key"], self.s3.objects)
        self.assertEqual(notice["omitted"], 0)

    def test_baseline_only_run_has_no_baseline_reference(self):
        self.tick("2026-10-18T02:30:00")
        recorded = [row["body"] for row in self.store.notices_of(SERVER_ID)]
        self.assertEqual([body["kind"] for body in recorded], ["daily_baseline"])
        self.assertEqual(recorded[0]["baseline_refs"], [])
        self.assertTrue(recorded[0]["snapshot_key"])


class SecretSafeLoggingTests(unittest.TestCase):
    """Logs must carry the exception type only: no message, no traceback, no pattern-scrub reliance."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = config()
        self.s3, self.sns, self.capture = FakeS3(), FakeSNS(), FakeCapture()
        self.store = Store(Path(self.tmp.name) / "daily.db")
        self.now = epoch("2026-10-18T02:30:00")
        snapshots = SnapshotStore(self.cfg["storage"]["bucket"], self.cfg["storage"]["prefix"], KMS,
                                  client=self.s3)
        self.service = Service(self.cfg, self.store, snapshots, Notifier(TOPIC, client=self.sns),
                               capture=self.capture, clock=lambda: self.now, owner="owner-a")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def assertNoSecret(self, logs):
        text = "\n".join(logs.output)
        self.assertNotIn(LEAK_TEXT, text)
        self.assertNotIn("dsn=", text)
        self.assertNotIn("Traceback", text)
        return text

    def test_pass_failure_logs_the_type_not_the_message(self):
        class LeakyError(RuntimeError):
            pass

        self.service.process = lambda *_a, **_k: (_ for _ in ()).throw(LeakyError(LEAKY))
        with self.assertLogs("daily.service", level="ERROR") as logs:
            self.service.tick()
        text = self.assertNoSecret(logs)
        self.assertIn("LeakyError", text)
        self.assertIn("daily pass failed", text)

    def test_the_notice_path_still_explains_the_failure(self):
        """A classified capture failure is a normal outcome: notice only, no log of the message."""
        self.capture.error = RuntimeError(LEAKY)
        self.service.tick()
        bodies = [m["body"] for m in self.sns.messages]
        self.assertEqual([body["kind"] for body in bodies], ["daily_capture_failed"])
        self.assertNotIn(LEAK_TEXT, json.dumps(bodies))
        self.assertTrue(bodies[0]["error_class"])

    def test_a_broken_config_file_never_echoes_its_contents_on_the_run_path(self):
        """A YAML parser error quotes the offending line; the service start-up must not relay it."""
        from daily.service import main
        directory = Path(self.tmp.name) / "config"
        directory.mkdir()
        (directory / "ai-daily.yaml").write_text(f"enabled: true\nservers: [oops: {LEAK_TEXT}\n",
                                                 encoding="utf-8")
        with self.assertRaises(SystemExit) as run_path:
            main(["run", "--config", str(directory)])
        message = str(run_path.exception)
        self.assertNotIn(LEAK_TEXT, message)
        self.assertIn("ConfigError", message)
        self.assertIn("validate-config", message)

        # The explicit local command still shows the detail: that is its purpose.
        with self.assertRaises(Exception) as local:
            main(["validate-config", "--config", str(directory)])
        self.assertIn(LEAK_TEXT, str(local.exception))

    def test_the_reload_notice_carries_the_type_only(self):
        source = (Path(__file__).resolve().parents[1] / "daily" / "service.py").read_text(encoding="utf-8")
        reload_block = source.split("daily config reload failed")[0].rsplit("reloaded = load", 1)[-1]
        self.assertNotIn("sanitize_text(exc)", reload_block)
        notice_block = source.split("daily config reload failed")[1].split("def ")[0]
        self.assertIn("type(exc).__name__", notice_block)
        self.assertNotIn("sanitize_text(exc)", notice_block)

    def test_an_unpatterned_secret_reaches_neither_logs_nor_notices(self):
        """The catch-all path must not depend on regex recognition: type only, everywhere."""
        class OpaqueError(RuntimeError):
            pass

        self.service.process = lambda *_a, **_k: (_ for _ in ()).throw(
            OpaqueError(f"internal failure context={BARE_PHRASE}"))
        with self.assertLogs("daily.service", level="ERROR") as logs:
            self.service.tick()
        self.assertNotIn(BARE_PHRASE, "\n".join(logs.output))
        self.assertIn("OpaqueError", "\n".join(logs.output))

        published = json.dumps([m["body"] for m in self.sns.messages], ensure_ascii=False)
        self.assertNotIn(BARE_PHRASE, published)
        self.assertIn("daily_pass_failed", published)
        self.assertIn("OpaqueError", published)

        journal = json.dumps([row["body"] for row in self.store.notices_of(SERVER_ID)]
                             + [row["body"] for row in self.store.reports_of(SERVER_ID)]
                             + [row["body"] for row in self.store.outbox_rows(SERVER_ID)],
                             ensure_ascii=False, default=str)
        self.assertNotIn(BARE_PHRASE, journal)

    def test_sanitize_text_is_not_used_on_the_catch_all_notice(self):
        """Guards the intent, not the regex: this path may never fall back to pattern scrubbing."""
        source = (Path(__file__).resolve().parents[1] / "daily" / "service.py").read_text(encoding="utf-8")
        block = source.split("daily pass failed for %s")[1].split("def ")[0]
        self.assertIn("type(exc).__name__", block)
        self.assertNotIn("sanitize_text(exc)", block)

    def test_drain_failure_logs_the_type_only(self):
        class SnsDown(RuntimeError):
            pass

        self.service.drain = lambda *_a, **_k: (_ for _ in ()).throw(SnsDown(LEAKY))
        with self.assertLogs("daily.service", level="ERROR") as logs:
            self.service.tick()
        text = self.assertNoSecret(logs)
        self.assertIn("SnsDown", text)
        self.assertIn("daily outbox drain failed", text)

    def test_no_log_call_uses_exception_or_exc_info(self):
        source = (Path(__file__).resolve().parents[1] / "daily" / "service.py").read_text(encoding="utf-8")
        self.assertNotIn("log.exception", source)
        self.assertNotIn("exc_info", source)
        for line in source.splitlines():
            if "log.error" in line or "log.warning" in line:
                self.assertNotIn("sanitize_text(exc)", line, line)
                self.assertNotIn("str(exc)", line, line)


if __name__ == "__main__":
    unittest.main()
