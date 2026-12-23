"""Review fixes: closure audience, target config fingerprint, pre-compare empty parameters,
observability placeholders, deadline crossing, cross-region topics, mail footer and CLI guards.
Offline: fake clock/S3/SNS/capture from test_reporting_service; sockets blocked there."""
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

AGENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
sys.path.insert(0, str(AGENT / "tests"))
from daily import reporting_config as rc  # noqa: E402
from daily import reporting_service as rs  # noqa: E402
from daily.reporting_store import Store  # noqa: E402
from test_reporting_service import (EMAILS, KMS, TOPIC, FakeSnsClient, Harness, config,  # noqa: E402
                                    setUpModule, tearDownModule)

PLACEHOLDER = "<not_observable:session_scoped>"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.h = Harness(self._tmp.name)

    def tearDown(self):
        self.h.store.close()
        self._tmp.cleanup()

    def reconfigure(self, mutate):
        doc = copy.deepcopy(self.h.cfg)
        mutate(doc)
        self.h.cfg = rc.validate(doc)


class AudienceTests(Base):
    def test_group_added_later_gets_no_historical_outbox_even_if_day_unsettled(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.day("2026-11-11")
        self.assertEqual(self.h.store.audience("2026-11-11"), {"dba": ["node:my-a", "node:my-b", "schema:app"]})
        self.reconfigure(lambda d: d["recipient_groups"].append(
            {"id": "ops", "name": "Ops", "topic_arn": TOPIC + "-ops", "emails": ["ops@example.com"],
             "target_ids": ["node:my-a"]}))
        self.h.service.compose_reports(self.h.cfg, "2026-11-11", rs.ZoneInfo("Asia/Seoul"),
                                       self.h.store.audience("2026-11-11"))
        self.h.day("2026-11-12")
        self.assertIsNone(self.h.store.outbox("ops", "2026-11-11"))
        self.assertIsNotNone(self.h.store.outbox("ops", "2026-11-12"))

    def test_crash_in_window_then_new_group_next_day_keeps_original_audience(self):
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.clock.set("2026-11-11T03:05:00")
        self.h.service.tick(self.h.cfg)
        self.h.restart()
        self.reconfigure(lambda d: d["recipient_groups"].append(
            {"id": "ops", "name": "Ops", "topic_arn": TOPIC + "-ops", "emails": ["ops@example.com"],
             "target_ids": ["node:my-a"]}))
        self.h.clock.set("2026-11-12T02:00:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(sorted(self.h.store.audience("2026-11-11")), ["dba"])
        self.assertIsNone(self.h.store.outbox("ops", "2026-11-11"))
        self.assertEqual(self.h.store.outbox("dba", "2026-11-11")["status"], "sent")

    def test_group_added_inside_window_receives_that_day(self):
        self.h.clock.set("2026-11-10T03:05:00")
        self.h.service.tick(self.h.cfg)
        self.reconfigure(lambda d: d["recipient_groups"].append(
            {"id": "ops", "name": "Ops", "topic_arn": TOPIC + "-ops", "emails": ["ops@example.com"],
             "target_ids": ["node:my-a"]}))
        self.h.clock.set("2026-11-10T03:30:00")
        self.h.service.tick(self.h.cfg)
        self.h.clock.set("2026-11-10T04:00:30")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.outbox("ops", "2026-11-10")["status"], "suppressed")

    def test_recomposition_never_widens_targets_beyond_closure(self):
        self.reconfigure(lambda d: d["recipient_groups"][0].update(target_ids=["node:my-a"]) or
                         d["recipient_groups"].append({"id": "rest", "name": "Rest", "topic_arn": TOPIC + "-rest",
                                                       "emails": ["r@example.com"],
                                                       "target_ids": ["node:my-b", "schema:app"]}))
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.world.params["my-b"]["max_connections"] = "7"
        self.h.sns_client.subs[0]["SubscriptionArn"] = "PendingConfirmation"
        self.assertEqual(self.h.day("2026-11-11")["status"], "blocked")
        self.reconfigure(lambda d: d["recipient_groups"][0].update(target_ids=["node:my-a", "node:my-b"]))
        self.h.sns_client.subs[0]["SubscriptionArn"] = f"{TOPIC}:sub-0"
        self.h.clock.set("2026-11-11T05:01:00")
        self.h.service.tick(self.h.cfg)
        row = self.h.store.outbox("dba", "2026-11-11")
        self.assertEqual(row["status"], "sent")
        self.assertEqual([t["target"] for t in row["detail"]["targets"]], ["node:my-a"])
        message = self.h.sns_client.published[-1]["Message"]
        self.assertNotIn("node:my-b", message)


class TargetConfigTests(Base):
    def test_change_inside_window_recollects(self):
        self.h.day("2026-11-10")
        self.h.clock.set("2026-11-11T03:05:00")
        self.h.service.tick(self.h.cfg)
        self.reconfigure(lambda d: d["nodes"][0]["endpoint"].update(host="other.db.internal"))
        self.h.clock.set("2026-11-11T03:10:00")
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.world.capture_log.count(("my-a", "parameters", False)), 3)
        result = self.h.result("node:my-a", "2026-11-11")
        self.assertIn("target_config_changed", [f["code"] for f in result["flags"]])
        self.assertEqual(result["scopes"][0]["state"], "baseline_gap")
        self.assertEqual(result["status"], "attention")

    def test_recollect_never_overwrites_an_earlier_snapshot_object(self):
        self.h.clock.set("2026-11-10T03:05:00")
        self.h.service.tick(self.h.cfg)
        first = self.h.store.unit("node:my-a", "2026-11-10")["body"]["current"]
        self.reconfigure(lambda d: d["nodes"][0]["endpoint"].update(host="other.db.internal"))
        self.h.world.params["my-a"]["max_connections"] = "1"
        self.h.clock.set("2026-11-10T03:10:00")
        self.h.service.tick(self.h.cfg)
        second = self.h.store.unit("node:my-a", "2026-11-10")["body"]["current"]
        self.assertNotEqual(first["key"], second["key"])
        self.assertEqual(self.h.service.snapshots.get(first["key"], first["digest"])["parameters"]["max_connections"],
                         "1000")

    def test_change_after_deadline_is_attention_not_relabelled(self):
        self.h.day("2026-11-10")
        self.h.clock.set("2026-11-11T03:05:00")
        self.h.service.tick(self.h.cfg)
        self.reconfigure(lambda d: d["nodes"][0].update(name="renamed only"))
        self.reconfigure(lambda d: d["nodes"][1]["endpoint"].update(host="other.db.internal"))
        self.h.clock.set("2026-11-11T04:00:30")
        self.h.service.tick(self.h.cfg)
        row = self.h.store.outbox("dba", "2026-11-11")
        status = {t["target"]: t["status"] for t in row["detail"]["targets"]}
        self.assertEqual(status["node:my-a"], "no_change")
        self.assertEqual(status["node:my-b"], "attention")
        self.assertIn("target_config_changed", self.h.sns_client.published[-1]["Message"])

    def test_schema_group_database_case_is_exact_in_history_key(self):
        targets = rs.Service.targets(self.h.cfg)
        self.assertIn("|appdb|", rs.history_key("schema", targets["schema:app"]["item"]))
        item = dict(targets["schema:app"]["item"], database="AppDB")
        self.assertIn("|AppDB|", rs.history_key("schema", item))


class ParameterTests(Base):
    def test_empty_parameters_rejected_before_compare_keeps_baseline(self):
        self.h.day("2026-11-10")
        key = self.h.result("node:my-a", "2026-11-10")["history_key"]
        baseline = self.h.store.history(key)["scopes"]["parameters"]
        self.h.world.params["my-a"] = {}
        self.h.day("2026-11-11")
        result = self.h.result("node:my-a", "2026-11-11")
        self.assertEqual(result["status"], "attention")
        self.assertEqual(result["scopes"][0]["state"], "incomplete_current")
        self.assertNotIn("changes", result["scopes"][0])
        self.assertEqual(self.h.store.history(key)["scopes"]["parameters"], baseline)
        self.assertNotIn("(삭제, 이전값", self.h.sns_client.published[-1]["Message"])

    def test_placeholder_transition_is_not_a_value_change(self):
        self.h.world.params["my-a"]["work_mem"] = "4MB"
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["work_mem"] = PLACEHOLDER
        self.h.world.params["my-a"]["temp_buffers"] = PLACEHOLDER
        self.h.day("2026-11-11")
        result = self.h.result("node:my-a", "2026-11-11")
        self.assertEqual(result["status"], "attention")
        changes = result["scopes"][0]["changes"]
        self.assertEqual(changes["changed"] + changes["added"] + changes["removed"], [])
        flag = next(f for f in result["flags"] if f["code"] == "parameter_observability_changed")
        self.assertIn("work_mem", flag["detail"])
        self.assertNotIn(PLACEHOLDER, self.h.sns_client.published[-1]["Message"])
        self.h.day("2026-11-12")
        self.assertEqual(self.h.result("node:my-a", "2026-11-12")["status"], "no_change")

    def test_real_change_next_to_placeholder_still_reported(self):
        self.h.world.params["my-a"]["work_mem"] = PLACEHOLDER
        self.h.day("2026-11-10")
        self.h.world.params["my-a"]["max_connections"] = "2000"
        self.h.day("2026-11-11")
        result = self.h.result("node:my-a", "2026-11-11")
        self.assertEqual(result["status"], "changed")
        self.assertEqual([c["name"] for c in result["scopes"][0]["changes"]["changed"]], ["max_connections"])


class DeadlineTests(Base):
    def test_capture_crossing_deadline_is_not_baseline_and_later_units_not_started(self):
        self.h.day("2026-11-10")
        world, clock = self.h.world, self.h.clock
        original = world.capture

        def slow(node, component, **kw):
            result = original(node, component, **kw)
            if node["id"] == "my-a" and component == "parameters":
                clock.set("2026-11-11T04:30:00")
            return result
        self.h.service.capture = slow
        key = self.h.result("node:my-a", "2026-11-10")["history_key"]
        before = self.h.store.history(key)
        clock.set("2026-11-11T03:59:00")
        world.params["my-a"]["max_connections"] = "2000"
        self.h.service.tick(self.h.cfg)
        self.assertEqual(self.h.store.history(key), before)
        self.assertEqual([c for c in world.capture_log if c[0] == "my-b" and c[1] == "parameters"],
                         [("my-b", "parameters", False)])
        self.h.service.tick(self.h.cfg)
        result = self.h.result("node:my-a", "2026-11-11")
        self.assertEqual(result["flags"][0]["code"], "captured_after_deadline")
        self.assertEqual(self.h.result("node:my-b", "2026-11-11")["flags"][0]["code"], "missed")
        message = self.h.sns_client.published[-1]["Message"]
        self.assertIn("captured_after_deadline", message)
        self.assertNotIn("1000 -> 2000", message)


class ConfigAndMailTests(unittest.TestCase):
    def test_cross_region_enabled_topics_rejected(self):
        doc = copy.deepcopy(config())
        doc["recipient_groups"].append({"id": "us", "name": "US", "topic_arn":
                                        "arn:aws:sns:us-east-1:123456789012:dbops-us", "emails": ["u@example.com"],
                                        "target_ids": ["node:my-a"]})
        with self.assertRaises(ValueError) as caught:
            rc.validate(doc)
        self.assertIn("regions", str(caught.exception))
        doc["recipient_groups"][-1]["enabled"] = False
        rc.validate(doc)

    def test_footer_states_two_snapshot_semantics_and_publish_meaning(self):
        from daily.reporting_mail import compose
        mail = compose({"id": "g", "name": "G"}, "2026-11-11", [], "Asia/Seoul", "now")
        self.assertIn("두 스냅샷 시점", mail["message"])
        self.assertIn("원복", mail["message"])
        self.assertIn("중복 전달 가능", mail["message"])
        self.assertIn("받은편지함 도착을 보장하지 않습니다", mail["message"])
        self.assertNotIn("최소 1회", mail["message"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.cfgdir, self.state = self.dir / "config", self.dir / "state"
        self.cfgdir.mkdir()
        (self.cfgdir / rc.CONFIG_FILENAME).write_text(json.dumps(config()), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def run_cli(self, *argv, **factories):
        out = io.StringIO()
        code = rs.main([*argv, "--config", str(self.cfgdir), "--state", str(self.state)],
                       factories=dict(factories, stdout=out))
        return code, json.loads(out.getvalue())

    def legacy(self, enabled):
        (self.cfgdir / "ai-daily.yaml").write_text(f"enabled: {str(enabled).lower()}\n", encoding="utf-8")

    def test_missing_legacy_file_fails_closed(self):
        code, report = self.run_cli("validate")
        self.assertEqual(code, 2)
        self.assertIn("not found", report["legacy_conflict"])
        code, report = self.run_cli("once", sns_client=FakeSnsClient())
        self.assertEqual(code, 3)
        self.assertFalse(self.state.exists())

    def test_enabled_legacy_refuses_and_disabled_config_creates_no_client(self):
        self.legacy(True)
        self.assertEqual(self.run_cli("once")[0], 3)
        self.legacy(False)
        doc = copy.deepcopy(config()); doc["enabled"] = False
        (self.cfgdir / rc.CONFIG_FILENAME).write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.run_cli("validate")[0], 0)
        code, report = self.run_cli("once")
        self.assertEqual(code, 3)
        self.assertIn("disabled", report["refused"])

    def test_config_file_path_finds_legacy_beside_it(self):
        self.legacy(False)
        out = io.StringIO()
        code = rs.main(["validate", "--config", str(self.cfgdir / rc.CONFIG_FILENAME)], factories={"stdout": out})
        self.assertEqual(code, 0)
        self.assertIsNone(json.loads(out.getvalue())["legacy_conflict"])

    def test_reconcile_plans_by_default_and_needs_ack_to_subscribe(self):
        self.legacy(False)
        client = FakeSnsClient(emails=EMAILS[:1])
        code, report = self.run_cli("subscriptions", "reconcile", "--group", "dba", sns_client=client)
        self.assertEqual(code, 0)
        self.assertEqual([p["endpoint"] for p in report["plan"]], [EMAILS[1]])
        self.assertEqual(client.subscribed, [])
        self.assertEqual(self.run_cli("subscriptions", "reconcile", "--group", "dba", "--execute",
                                      sns_client=client)[0], 3)
        self.assertEqual(client.subscribed, [])
        self.run_cli("subscriptions", "reconcile", "--group", "dba", "--execute", "--ack-live-subscribe",
                     sns_client=client)
        self.assertEqual(client.subscribed, [EMAILS[1]])

    def test_outbox_resolve_needs_ack_and_runner_lock(self):
        self.state.mkdir()
        store = Store(self.state / "daily-reporting.db")
        store.create_outbox("dba", "2026-11-11", "uncertain", "fp", "s", "m", {}, 0)
        store.close()
        args = ("outbox", "resolve", "--group", "dba", "--date", "2026-11-11", "--resolution", "sent")
        self.assertEqual(self.run_cli(*args)[0], 3)
        lock = rs._Lock(self.state / "daily-reporting.lock")
        try:
            with self.assertRaises(SystemExit):
                self.run_cli(*args, "--ack-manual-reconciliation")
        finally:
            lock.close()
        code, report = self.run_cli(*args, "--ack-manual-reconciliation")
        self.assertEqual((code, report["status"]), (0, "sent"))


if __name__ == "__main__":
    unittest.main()
