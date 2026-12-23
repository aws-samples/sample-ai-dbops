"""SNS subscribe plan/execute of the daily_reporting section with the real runtime modules on a
temporary copy and a fake SNS client. No network, AWS or DB."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from dbops_console import daily_reporting as DR  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402
import daily_install_fixture  # noqa: E402

TOPIC = "arn:aws:sns:ap-northeast-2:111122223333:dbops-daily-dba"
DB_CRED_ARN = "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:dbops/my1"


def group(emails, topic=TOPIC, enabled=True, gid="dba"):
    return {"id": gid, "name": gid, "enabled": enabled, "topic_arn": topic, "emails": emails, "target_ids": ["node:my1"]}


NODE = {"id": "my1", "name": "my1", "engine": "mysql", "region": "ap-northeast-2",
        "endpoint": {"host": "my1.db.internal", "port": 3306}, "secret_id": DB_CRED_ARN, "database": "appdb", "options": {},
        "parameters_enabled": True, "accessible": True, "unavailable_reason": "", "deployment": "self_managed"}


class FakeSns:
    def __init__(self, topic=TOPIC, subs=(), arn_reply=None):
        self.topic, self.subs, self.calls, self.arn_reply = topic, list(subs), [], arn_reply

    def get_topic_attributes(self, TopicArn):
        self.calls.append("get_topic_attributes")
        return {"Attributes": {"TopicArn": self.topic}}

    def list_subscriptions_by_topic(self, **kw):
        self.calls.append("list")
        return {"Subscriptions": list(self.subs)}

    def unsubscribe(self, SubscriptionArn):
        self.calls.append("unsubscribe:" + SubscriptionArn)
        self.subs = [x for x in self.subs if x.get("_arn", x["SubscriptionArn"]) != SubscriptionArn]

    def subscribe(self, TopicArn, Protocol, Endpoint, ReturnSubscriptionArn):
        self.calls.append("subscribe:" + Endpoint)
        arn = TopicArn + ":" + str(len(self.subs) + 1000)
        self.subs.append({"Protocol": "email", "Endpoint": Endpoint, "SubscriptionArn": "PendingConfirmation", "_arn": arn})
        return {"SubscriptionArn": arn if self.arn_reply is None else self.arn_reply}

    def __getattr__(self, name):
        raise AssertionError("forbidden SNS call " + name)


class SnsFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("DBOPS_TEST_TMP", str(Path.home() / ".aki/tmp")))
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        for rel in ("central-console/dbops_console", "ai-agent/daily"):
            shutil.copytree(ROOT / rel, self.repo / rel, ignore=shutil.ignore_patterns("__pycache__"))
        for rel in (DR.CONFIG_REL, DR.LEGACY_REL):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.repo / rel)
        DR_doc = {"kind": "collection", "source_hash": DR.current_hash(self.repo), "enabled": False, "timezone": "Asia/Seoul",
                  "collection_time": "03:00", "report_time": "04:00", "storage": {"bucket": "", "prefix": "", "kms_key_arn": "", "retention_days": 30},
                  "nodes": [NODE], "schema_groups": []}
        files, _, _ = DR.plan(self.repo, DR_doc)
        (self.repo / DR.CONFIG_REL).write_text(files[0]["after_text"], encoding="utf-8", newline="\n")

    def plan(self, groups):
        return DR.plan(self.repo, {"kind": "recipients", "source_hash": DR.current_hash(self.repo), "recipient_groups": groups})

    def save(self, groups):
        files, _, plan = self.plan(groups)
        (self.repo / DR.CONFIG_REL).write_text(files[0]["after_text"], encoding="utf-8", newline="\n")
        return plan

    def test_plan_lists_new_emails_and_only_managed_unsubscribe(self):
        plan = self.save([group(["a@example.com"])])
        self.assertTrue(plan["live_supported"])
        self.assertEqual(plan["sns"]["subscribe"], [{"group_id": "dba", "topic_arn": TOPIC, "subscribe": ["a@example.com"]}])
        _, _, plan = self.plan([group(["b@example.com"])])
        self.assertEqual(plan["sns"]["unsubscribe_managed"], [])
        # a workshop copy has no installer record, so the old topic is not known to be dedicated to daily reports
        self.assertEqual(plan["sns"]["manual"], [{"group_id": "dba", "topic_arn": TOPIC, "action": "review_shared_topic",
                                                  "topic_scope": "unknown", "emails": ["a@example.com"]}])
        self.assertIn("구독은 해지하지 마세요", plan["warnings"][0])
        self.assertFalse(any("직접 해지" in note for note in plan["notes"]))
        self.assertEqual(plan["sns"]["unsubscribe"], "console_managed_only")

    def test_disabled_or_topicless_group_is_not_live(self):
        for g in (group(["a@example.com"], enabled=False), group(["a@example.com"], topic="", enabled=False)):
            _, _, plan = self.plan([g])
            self.assertFalse(plan["live_supported"])
            self.assertEqual(plan["sns"]["subscribe"], [])

    def test_limits_and_topic_checks(self):
        many = ["u%d@example.com" % i for i in range(DR.SNS_MAX_NEW_PER_CHANGE + 1)]
        with self.assertRaises(ConsoleError) as ctx:
            self.plan([group(many)])
        self.assertEqual(ctx.exception.code, "too_many_new_recipients")
        with self.assertRaises(ConsoleError):
            self.plan([group(["a@example.com"], topic=TOPIC + ".fifo")])

    def test_execute_subscribes_only_the_authenticated_principal(self):
        plan = self.save([group(["a@example.com", "b@example.com"])])
        client = FakeSns(subs=[])
        result = DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="B@example.com")
        self.assertEqual([c for c in client.calls if c.startswith("subscribe")], ["subscribe:b@example.com"])
        self.assertEqual(result["status"], "published_pending")
        self.assertEqual(len(result["skipped"]), 1)
        self.assertNotIn("b@example.com", str(result))
        self.assertEqual(len(DR.read_ledger(self.repo)), 1)

    def test_ambiguous_subscription_arn_never_claims_success_or_retries(self):
        plan = self.save([group(["a@example.com"])])
        for reply in ("", "PendingConfirmation", "unrelated:1000"):
            client = FakeSns(arn_reply=reply)
            result = DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="a@example.com")
            self.assertEqual(result["status"], "failed", reply)
            self.assertEqual([c for c in client.calls if c.startswith("subscribe:")], ["subscribe:a@example.com"])
            self.assertTrue(any(not step["ok"] and step["kind"] == "sns_subscribe" for step in result["steps"]))
            self.assertIn("수동", " ".join(result["notes"]))
            self.assertEqual(DR.read_ledger(self.repo), [])

    def test_approver_already_saved_in_group_can_still_subscribe(self):
        self.save([group(["a@example.com"], enabled=False)])
        plan = self.save([group(["a@example.com"], enabled=True)])
        self.assertEqual(plan["sns"]["subscribe"][0]["subscribe"], ["a@example.com"])
        client = FakeSns()
        DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="a@example.com")
        self.assertEqual([c for c in client.calls if c.startswith("subscribe")], ["subscribe:a@example.com"])

    def test_execute_without_email_principal_subscribes_nobody(self):
        plan = self.save([group(["a@example.com"])])
        client = FakeSns()
        result = DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="admin")
        self.assertFalse([c for c in client.calls if c.startswith("subscribe")])
        self.assertEqual(result["status"], "not_executed")

    def test_unsubscribe_only_ledger_entries(self):
        plan = self.save([group(["a@example.com", "b@example.com"])])
        client = FakeSns()
        DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="a@example.com")
        arn = DR.read_ledger(self.repo)[0]["subscription_arn"]
        client.subs.append({"Protocol": "email", "Endpoint": "b@example.com", "SubscriptionArn": TOPIC + ":other"})
        plan = self.save([group(["b@example.com"], enabled=False)])
        self.assertEqual([x["email"] for x in plan["sns"]["unsubscribe_managed"]], ["a@example.com"])
        result = DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="admin")
        self.assertEqual([c for c in client.calls if c.startswith("unsubscribe")], ["unsubscribe:" + arn])
        self.assertEqual(DR.read_ledger(self.repo), [])
        self.assertIn(TOPIC + ":other", [x["SubscriptionArn"] for x in client.subs])

    def test_execute_refuses_when_saved_file_differs_from_plan(self):
        plan = self.save([group(["a@example.com"])])
        self.save([group(["c@example.com"])])
        client = FakeSns()
        result = DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="a@example.com")
        self.assertEqual(result["status"], "not_executed")
        self.assertEqual(client.calls, [])

    def test_execute_without_actions_makes_no_call(self):
        result = DR.execute(self.repo, {"plan": {"sns": {"subscribe": []}}}, lambda region: self.fail("no client"))
        self.assertEqual(result["status"], "not_executed")

    def test_whole_group_deletion_lists_manual_unsubscribe(self):
        self.save([group(["a@example.com"]), group(["x@example.com"], gid="other", topic=TOPIC + "2")])
        _, _, plan = self.plan([group(["a@example.com"])])
        manual = plan["sns"]["manual"]
        self.assertEqual([(m["group_id"], m["emails"]) for m in manual], [("other", ["x@example.com"])])
        self.assertEqual(plan["sns"]["unsubscribe_managed"], [])

    def test_ledger_write_failure_reports_orphan_and_fails(self):
        plan = self.save([group(["a@example.com"])])
        client = FakeSns()
        real = DR.write_ledger
        def boom(repo, entries):
            raise OSError("disk full")
        DR.write_ledger = boom
        try:
            result = DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="a@example.com")
        finally:
            DR.write_ledger = real
        self.assertEqual(result["status"], "failed")
        self.assertTrue(any(x["kind"] == "ledger_write" and not x["ok"] for x in result["steps"]))
        self.assertIn("수동으로 확인", " ".join(result["notes"]))
        self.assertNotIn("a@example.com", str(result))

    def test_approved_source_drift_blocks_sns_and_runner_before_loading_validator(self):
        self._production()
        plan = self.save([group(["a@example.com"])])
        script = self.repo / DR.SYNC_REL
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/bin/bash\n", encoding="utf-8")
        plan["bindings"] = DR._source_bytes(self.repo)["bindings"]
        script.write_text("#!/bin/bash\n# unapproved code\n", encoding="utf-8")
        client = FakeSns()
        runner = lambda *args, **kw: self.fail("unapproved source must not reach runner")
        with patch.object(DR, "_validator", side_effect=AssertionError("untrusted validator imported")):
            for operation in (
                    lambda: DR.deploy(self.repo, {"plan": plan}, runner, lambda region: client, principal="a@example.com"),
                    lambda: DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="a@example.com"),
                    lambda: DR.publish(self.repo, runner, plan["bindings"])):
                refusal = operation()
                self.assertEqual(refusal["status"], "not_executed")
                self.assertEqual(refusal["steps"], [])
                self.assertIn("클러스터", " ".join(refusal["notes"]))
        self.assertEqual(client.calls, [])

    def test_binding_key_addition_removal_and_missing_plan_fail_closed(self):
        self._production()
        plan = self.save([group(["a@example.com"])])
        client = FakeSns()
        runner = lambda *args, **kw: self.fail("unapproved source must not reach runner")
        def refuse(approved):
            changed = dict(plan)
            if approved is None:
                changed.pop("bindings")
            else:
                changed["bindings"] = approved
            result = DR.deploy(self.repo, {"plan": changed}, runner, lambda region: client, principal="a@example.com")
            self.assertEqual(result["status"], "not_executed")
            self.assertEqual(DR.publish(self.repo, runner, approved)["status"], "not_executed")
            self.assertEqual(DR.execute(self.repo, {"plan": changed}, lambda region: client,
                                        principal="a@example.com")["status"], "not_executed")
            self.assertEqual(client.calls, [])
        initial = dict(plan["bindings"])
        refuse(None)
        refuse({})
        refuse({**initial, DR.LEGACY_REL: ["malformed"]})
        refuse({key: value for key, value in initial.items() if key != DR.LEGACY_REL})
        extra = dict(initial)
        extra["ai-agent/daily/new_asset.py"] = None
        refuse(extra)
        added = self.repo / "ai-agent/daily/new_asset.py"
        added.write_text("new asset\n", encoding="utf-8")
        try:
            refuse(initial)
        finally:
            added.unlink()
        self.assertEqual(client.calls, [])

    def test_missing_or_unreadable_approved_source_never_reaches_sns_or_runner(self):
        self._production()
        plan = self.save([group(["a@example.com"])])
        client = FakeSns()
        runner = lambda *args, **kw: self.fail("unreadable source must not reach runner")
        with patch.object(DR, "_read", side_effect=OSError("unavailable file")):
            with patch.object(DR, "_validator", side_effect=AssertionError("untrusted validator imported")):
                self.assertEqual(DR.deploy(self.repo, {"plan": plan}, runner,
                                           lambda region: client, principal="a@example.com")["status"], "not_executed")
                self.assertEqual(DR.publish(self.repo, runner, plan["bindings"])["status"], "not_executed")
                self.assertEqual(DR.execute(self.repo, {"plan": plan}, lambda region: client,
                                            principal="a@example.com")["status"], "not_executed")
        self.assertEqual(client.calls, [])

    def test_ambiguous_subscribe_timeout_requires_manual_reconciliation(self):
        plan = self.save([group(["a@example.com"])])
        class TimeoutSns(FakeSns):
            def subscribe(self, TopicArn, Protocol, Endpoint, ReturnSubscriptionArn):
                self.calls.append("subscribe:" + Endpoint)
                raise TimeoutError("request timed out after SNS accepted it")
        client = TimeoutSns()
        result = DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="a@example.com")
        self.assertEqual(result["status"], "failed")
        self.assertEqual([c for c in client.calls if c.startswith("subscribe:")], ["subscribe:a@example.com"])
        self.assertIn("수동", " ".join(result["notes"]))
        self.assertNotIn("a@example.com", str(result))
        self.assertEqual(DR.read_ledger(self.repo), [])

    def test_unsubscribe_then_failed_ledger_write_requires_manual_reconciliation(self):
        plan = self.save([group(["a@example.com"])])
        client = FakeSns()
        DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="a@example.com")
        arn = DR.read_ledger(self.repo)[0]["subscription_arn"]
        client.subs = [{"Protocol": "email", "Endpoint": "a@example.com", "SubscriptionArn": arn}]
        plan = self.save([group(["a@example.com"], enabled=False)])
        with patch.object(DR, "write_ledger", side_effect=OSError("disk failure")):
            result = DR.execute(self.repo, {"plan": plan}, lambda region: client, principal="admin")
        self.assertEqual(result["status"], "failed")
        self.assertEqual([c for c in client.calls if c.startswith("unsubscribe:")], ["unsubscribe:" + arn])
        self.assertTrue(any(x["kind"] == "ledger_write" and not x["ok"] for x in result["steps"]))
        self.assertIn("수동", " ".join(result["notes"]))
        self.assertNotIn("a@example.com", str(result))

    def test_invalid_ledger_value_never_requests_an_sns_client(self):
        self._production()
        plan = self.save([group(["a@example.com"])])
        ledger = self.repo / DR.LEDGER_REL
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text('{"entries":[{"group_id":"dba","topic_arn":"topic",'
                          '"email":[],"subscription_arn":"arn"}]}', encoding="utf-8")
        with self.assertRaises(ConsoleError) as caught:
            DR.execute(self.repo, {"plan": plan}, lambda region: self.fail("SNS client must not be used"),
                       principal="a@example.com")
        self.assertEqual(caught.exception.code, "daily_sns_ledger_invalid")

    def test_managed_ledger_write_replaces_atomically_and_removes_failed_temp(self):
        item = {"group_id": "dba", "topic_arn": TOPIC, "email": "a@example.com", "subscription_arn": TOPIC + ":123"}
        DR.write_ledger(self.repo, [item])
        ledger = self.repo / DR.LEDGER_REL
        self.assertEqual(DR.read_ledger(self.repo), [item])
        if os.name != "nt":
            self.assertEqual(ledger.stat().st_mode & 0o777, 0o600)
        with patch.object(DR.os, "replace", side_effect=OSError("rename failed")):
            with self.assertRaises(OSError):
                DR.write_ledger(self.repo, [])
        self.assertEqual(DR.read_ledger(self.repo), [item])
        self.assertEqual(list(ledger.parent.glob(ledger.name + ".*.tmp")), [])

    def _production(self):
        # A deployed workspace now carries the installer's daily collector record; without it (or
        # while it is off) nothing is published or subscribed (test_daily_reporting_binding.py).
        daily_install_fixture.install(self.repo, daily_install_fixture.record(secret_arns=[DB_CRED_ARN]))

    def test_publish_plan_only_for_production_variant(self):
        _, _, plan = self.plan([group(["a@example.com"])])
        self.assertNotIn("publish", plan)
        self._production()
        _, _, plan = self.plan([group(["a@example.com"])])
        self.assertEqual(plan["publish"]["configmap"], "ai-daily-reporting-config")
        self.assertTrue(plan["live_supported"])

    def test_publish_runs_publish_then_verify_and_maps_exit_codes(self):
        self._production()
        bindings = DR._source_bytes(self.repo)["bindings"]
        calls = []
        def runner(argv, cwd=None, timeout=None):
            calls.append(argv)
            return {"returncode": 0}
        r = DR.publish(self.repo, runner, bindings)
        self.assertEqual(r["status"], "published_pending")
        self.assertEqual([c[2] for c in calls], ["publish", "verify"])
        self.assertTrue(all(c[3] == "--version" and c[4] == DR.publish_version(self.repo) for c in calls))
        for code, status, reason in ((4, "not_executed", None), (6, "not_executed", "kube_pin_rejected"),
                                     (7, "failed", "failed_state_unknown"), (1, "failed", None)):
            result = DR.publish(self.repo, lambda a, cwd=None, timeout=None, c=code: {"returncode": c}, bindings)
            self.assertEqual(result["status"], status)
            if reason:
                self.assertEqual(result["steps"][0]["reason"], reason)
        calls.clear()
        def bad_verify(argv, cwd=None, timeout=None):
            return {"returncode": 5 if argv[2] == "verify" else 0}
        self.assertEqual(DR.publish(self.repo, bad_verify, bindings)["status"], "failed")

    def test_preflight_pin_rejection_is_not_an_unknown_publish(self):
        self._production()
        bindings = DR._source_bytes(self.repo)["bindings"]
        def preflight(_argv, **_kwargs):
            raise ConsoleError("kube_pin_rejected", "preflight; no subprocess")
        refused = DR.publish(self.repo, preflight, bindings)
        self.assertEqual(refused["status"], "not_executed")
        self.assertEqual(refused["steps"][0]["reason"], "kube_pin_rejected")
        self.assertIn("클러스터는 바뀌지 않았습니다", refused["notes"][0])
        self.assertIn("통합 바인딩 경로(--central-bind-installer)", " ".join(refused["notes"]))
        def unknown(_argv, **_kwargs):
            raise ConsoleError("runner_refused", "unclassified")
        self.assertEqual(DR.publish(self.repo, unknown, bindings)["status"], "failed")
        self.assertEqual(DR.publish(self.repo, lambda *_a, **_k: {"returncode": 7}, bindings)["steps"][0]["reason"], "failed_state_unknown")

    def test_deploy_combines_sns_and_publish(self):
        self._production()
        plan = self.save([group(["a@example.com"])])
        client = FakeSns()
        ok = lambda a, cwd=None, timeout=None: {"returncode": 0}
        r = DR.deploy(self.repo, {"plan": plan}, ok, lambda region: client, principal="a@example.com")
        self.assertEqual(r["status"], "published_pending")
        r = DR.deploy(self.repo, {"plan": plan}, lambda a, cwd=None, timeout=None: {"returncode": 1}, lambda region: FakeSns(),
                      principal="a@example.com")
        self.assertEqual(r["status"], "partial")
        r = DR.deploy(self.repo, {"plan": plan},
                      lambda *_args, **_kwargs: (_ for _ in ()).throw(ConsoleError("kube_pin_rejected", "preflight")),
                      lambda region: FakeSns(), principal="a@example.com")
        self.assertEqual(r["status"], "partial")
        self.assertEqual(r["steps"][-1]["reason"], "kube_pin_rejected")
        for code in (6, 7):
            r = DR.deploy(self.repo, {"plan": plan},
                          lambda a, cwd=None, timeout=None, c=code: {"returncode": c},
                          lambda region: FakeSns(), principal="a@example.com")
            self.assertEqual(r["status"], "partial")
            self.assertEqual(r["steps"][-1]["reason"], "kube_pin_rejected" if code == 6 else "failed_state_unknown")


if __name__ == "__main__":
    unittest.main()
