"""The installer's daily collector record (.dbops-state/daily-reporting-binding.json) decides what
the daily_reporting section may save and whether it may reach the collector and SNS. Real runtime
modules on a temporary copy; no network, AWS, SNS, cluster or DB."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import json
import os
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from dbops_console import daily_binding as BINDING  # noqa: E402
from dbops_console import daily_reporting as DR  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402
import daily_install_fixture as FX  # noqa: E402

REGION, ACCOUNT = FX.REGION, FX.ACCOUNT
TOPIC = "arn:aws:sns:%s:%s:dbops-daily-dba" % (REGION, ACCOUNT)
SECRET_HEAD = "arn:aws:secretsmanager:%s:%s:secret:" % (REGION, ACCOUNT)
DEFAULT_CRED_REF = "db-monitoring/my1"   # secret id references (names, not values)
TEAM_CRED_REF = "team/my1"
NO_CRED_REF = ""


def node(ident="my1", secret=DEFAULT_CRED_REF, host="my1.db.internal", region=REGION, engine="mysql", **extra):
    doc = {"id": ident, "name": ident, "engine": engine, "region": region, "endpoint": {"host": host, "port": 3306},
           "secret_id": secret, "database": "appdb", "options": {}, "parameters_enabled": True, "accessible": True,
           "unavailable_reason": "", "deployment": "self_managed"}
    doc.update(extra)
    return doc


def group(topic=TOPIC, enabled=True, gid="dba", emails=("a@example.com",)):
    return {"id": gid, "name": gid, "enabled": enabled, "topic_arn": topic, "emails": list(emails), "target_ids": ["node:my1"]}


class InstallerRecord(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("DBOPS_TEST_TMP", str(Path.home() / ".aki/tmp")))
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        for rel in ("central-console/dbops_console", "ai-agent/daily"):
            shutil.copytree(ROOT / rel, self.repo / rel, ignore=shutil.ignore_patterns("__pycache__"))
        for rel in (DR.CONFIG_REL, DR.LEGACY_REL):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.repo / rel)
        # A first collection saved in the workshop layout (no config.yaml yet), so recipients can target my1;
        # its display name differs from node() so a test's own collection is always a change.
        self.save(self.collection([node(name="my1-first")]))

    # helpers ---------------------------------------------------------------------------------
    def collection(self, nodes, storage=None):
        return {"kind": "collection", "source_hash": DR.current_hash(self.repo), "enabled": False, "timezone": "Asia/Seoul",
                "collection_time": "03:00", "report_time": "04:00",
                "storage": dict(storage or {"bucket": "", "prefix": "", "kms_key_arn": ""}, retention_days=30),
                "nodes": nodes, "schema_groups": []}

    def recipients(self, groups):
        return {"kind": "recipients", "source_hash": DR.current_hash(self.repo), "recipient_groups": groups}

    def plan(self, payload):
        payload["source_hash"] = DR.current_hash(self.repo)
        return DR.plan(self.repo, payload)

    def save(self, payload):
        files, _, plan = self.plan(payload)
        (self.repo / DR.CONFIG_REL).write_text(files[0]["after_text"], encoding="utf-8", newline="\n")
        return plan

    def refused(self, payload, code):
        with self.assertRaises(ConsoleError) as ctx:
            self.plan(payload)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception.message

    def never(self, *_args, **_kwargs):
        raise AssertionError("SNS or the cluster must not be reached")

    # read --------------------------------------------------------------------------------------
    def test_read_names_the_installation_state_and_never_guesses_one(self):
        view = DR.read(self.repo)
        self.assertEqual((view["installation"]["variant"], view["installation"]["state"]), ("workshop", "out_of_scope"))
        self.assertIn("observability", view["installation"]["reason"])
        self.assertEqual(view["suggested"], {"storage": None, "topic_arn": None, "nodes": []})
        cases = [(None, "absent", "daily_binding_absent"),
                 (b"{not json", "invalid", "daily_binding_invalid"),
                 (FX.record(project="someone-else"), "invalid", "daily_binding_other_installation"),
                 (FX.record(account_id=FX.OTHER_ACCOUNT), "invalid", "daily_binding_other_installation"),
                 (FX.record(namespace="observability"), "invalid", "daily_binding_namespace"),
                 (FX.record(storage=dict(FX.STORAGE, prefix="daily-reporting/")), "invalid", "daily_binding_invalid"),
                 (FX.record(enabled=False), "disabled", "daily_binding_disabled")]
        for binding, state, code in cases:
            FX.install(self.repo, binding, write_record=binding is not None)
            found = DR.read(self.repo)["installation"]
            self.assertEqual((found["variant"], found["state"], found["code"], found["publishable"]),
                             ("production", state, code, False), binding)
            self.assertEqual(found["reason"], BINDING.REFUSALS[code])
            self.assertIn("설치 마법사", found["reason"])
            self.assertEqual(found["binding"] is not None, state == "disabled")
        FX.install(self.repo)
        view = DR.read(self.repo)
        found = view["installation"]
        self.assertEqual((found["state"], found["code"], found["publishable"]), ("enabled", None, True))
        self.assertIn("다음 날짜", found["first_day"])
        self.assertEqual(found["binding"]["image"], FX.record()["image"])
        self.assertEqual(found["problems"], [])                             # the saved my1 secret is inside the record

    def test_read_suggests_the_record_storage_topic_and_the_installation_databases(self):
        FX.install(self.repo)
        suggested = DR.read(self.repo)["suggested"]
        self.assertEqual(suggested["storage"], FX.STORAGE)
        self.assertEqual(suggested["topic_arn"], FX.DEFAULT_TOPIC)
        mysql, redis = suggested["nodes"]
        self.assertEqual((mysql["node"]["engine"], mysql["node"]["deployment"], mysql["node"]["region"]), ("mysql", "aurora", REGION))
        self.assertEqual((mysql["username"], mysql["node"]["secret_id"], mysql["secret_in_scope"]), ("dbmonitor", FX.INSTALLER_SECRET, True))
        self.assertEqual(mysql["needs"], ["database"])                     # the installer config names no database
        self.assertNotIn("username", mysql["node"])                         # offered beside the node, see capabilities
        self.assertEqual((redis["node"]["engine"], redis["node"]["options"]), ("valkey", {"tls_required": False}))
        self.assertEqual(redis["needs"], ["region", "deployment", "secret_id"])
        self.assertIsNone(redis["secret_in_scope"])
        FX.install(self.repo, FX.record(enabled=False))
        self.assertEqual(DR.read(self.repo)["suggested"]["storage"], FX.STORAGE)   # filled even before it is turned on
        FX.install(self.repo, write_record=False)
        suggested = DR.read(self.repo)["suggested"]
        self.assertEqual((suggested["storage"], suggested["topic_arn"]), (None, None))
        self.assertIsNone(suggested["nodes"][0]["secret_in_scope"])        # no record: scope unknown, not assumed

    def test_monitoring_namespace_other_than_db_monitoring_is_not_published(self):
        FX.install(self.repo, namespace="observability")
        found = DR.read(self.repo)["installation"]
        self.assertEqual((found["state"], found["code"], found["publishable"]), ("enabled", "daily_namespace_mismatch", False))
        _, _, plan = self.plan(self.recipients([group()]))
        self.assertNotIn("publish", plan)
        self.assertEqual(plan["publish_refused"]["code"], "daily_namespace_mismatch")
        self.assertFalse(plan["live_supported"])

    # plan refusals -----------------------------------------------------------------------------
    def test_storage_must_equal_the_record_once_it_is_used(self):
        FX.install(self.repo)
        for storage in (dict(FX.STORAGE, bucket="someone-elses-bucket"), dict(FX.STORAGE, prefix="daily-reporting/x"),
                        dict(FX.STORAGE, kms_key_arn=FX.KMS.replace("0123abcd", "fedcba98")),
                        {"bucket": FX.STORAGE["bucket"], "prefix": "", "kms_key_arn": ""}):
            message = self.refused(self.collection([node()], storage), "daily_binding_storage_mismatch")
            self.assertIn(FX.STORAGE["bucket"], message)
        # an unused (empty, disabled) storage is not a claim on anything
        self.plan(self.collection([node()]))
        self.plan(self.collection([node()], FX.STORAGE))

    def test_active_group_topics_stay_in_the_record_account_region_and_prefix(self):
        FX.install(self.repo)
        for topic in ("arn:aws:sns:%s:%s:team-dba" % (REGION, ACCOUNT),
                      "arn:aws:sns:%s:%s:dbops-daily-dba" % (REGION, FX.OTHER_ACCOUNT),
                      "arn:aws:sns:us-west-2:%s:dbops-daily-dba" % ACCOUNT):
            message = self.refused(self.recipients([group(topic)]), "daily_binding_topic_out_of_scope")
            self.assertIn("dbops-daily-", message)
            self.assertNotIn("a@example.com", message)
        self.plan(self.recipients([group(topic="arn:aws:sns:%s:%s:team-dba" % (REGION, ACCOUNT), enabled=False)]))
        self.plan(self.recipients([group(FX.DEFAULT_TOPIC)]))

    def test_secret_references_follow_what_the_installer_granted(self):
        FX.install(self.repo)
        allowed = ["db-monitoring/my1", SECRET_HEAD + "db-monitoring/my1", SECRET_HEAD + "db-monitoring/my1-AbC123",
                   FX.INSTALLER_SECRET, FX.INSTALLER_SECRET[:-len("-R5vp0N")]]
        for secret in allowed:
            self.plan(self.collection([node(secret=secret)]))
        outside = [("team/my1", REGION),                                        # (a) prefix not granted
                   ("db-monitoring/my1", "us-west-2"),                          # (a) only in the record region
                   ("arn:aws:secretsmanager:%s:%s:secret:db-monitoring/my1" % (REGION, FX.OTHER_ACCOUNT), REGION),
                   ("arn:aws:secretsmanager:us-west-2:%s:secret:db-monitoring/my1" % ACCOUNT, REGION),
                   (SECRET_HEAD + "team/my1", REGION),                          # (b) same account, prefix not granted
                   ("db-monitoring/../team/my1", REGION),                       # dot segments only look granted
                   (SECRET_HEAD + "db-monitoring/./my1", REGION),
                   ("db-monitoring//my1", REGION)]
        for secret, region in outside:
            message = self.refused(self.collection([node(secret=secret, region=region)]), "daily_binding_secret_out_of_scope")
            self.assertIn("my1", message)
            self.assertNotIn(secret, message)
        # (c) alone: no name prefix granted, only the installer config's own secret ARNs
        FX.install(self.repo, FX.record(secret_name_prefixes=[]))
        for secret in (FX.INSTALLER_SECRET, FX.INSTALLER_SECRET[:-len("-R5vp0N")]):
            self.plan(self.collection([node(secret=secret)]))
        for secret in (FX.INSTALLER_SECRET + "x", FX.INSTALLER_SECRET[:-1], SECRET_HEAD + "db-monitoring/my1", "db-monitoring/my1"):
            self.refused(self.collection([node(secret=secret)]), "daily_binding_secret_out_of_scope")

    def test_no_record_keeps_saving_but_refuses_publication_and_subscription(self):
        FX.install(self.repo, write_record=False)
        plan = self.save(self.recipients([group()]))
        self.assertNotIn("publish", plan)
        self.assertEqual(plan["publish_refused"]["code"], "daily_binding_absent")
        self.assertTrue(plan["sns"]["subscribe"])                          # what would change is still shown
        self.assertFalse(plan["live_supported"])
        self.assertFalse(any("구독 신청합니다" in note for note in plan["notes"]))
        self.assertTrue(any("설치 마법사" in note for note in plan["notes"]))
        for result in (DR.deploy(self.repo, {"plan": plan}, self.never, self.never, principal="a@example.com"),
                       DR.execute(self.repo, {"plan": plan}, self.never, principal="a@example.com"),
                       DR.publish(self.repo, self.never, plan["bindings"])):
            self.assertEqual((result["status"], result["reason"]), ("not_executed", "daily_binding_absent"))

    def test_a_record_turned_off_refuses_publication_and_still_bounds_what_is_saved(self):
        FX.install(self.repo, FX.record(enabled=False))
        plan = self.save(self.recipients([group()]))
        self.assertEqual(plan["publish_refused"]["code"], "daily_binding_disabled")
        self.assertFalse(plan["live_supported"])
        result = DR.deploy(self.repo, {"plan": plan}, self.never, self.never, principal="a@example.com")
        self.assertEqual((result["status"], result["reason"]), ("not_executed", "daily_binding_disabled"))
        self.refused(self.recipients([group("arn:aws:sns:%s:%s:team-dba" % (REGION, ACCOUNT))]), "daily_binding_topic_out_of_scope")

    def test_a_record_of_the_workshop_namespace_is_not_used(self):
        FX.install(self.repo, FX.record(namespace="observability"))
        plan = self.save(self.recipients([group()]))
        self.assertEqual(plan["publish_refused"]["code"], "daily_binding_namespace")
        result = DR.deploy(self.repo, {"plan": plan}, self.never, self.never, principal="a@example.com")
        self.assertEqual((result["status"], result["reason"]), ("not_executed", "daily_binding_namespace"))
        # an unusable record bounds nothing either: nothing in it is trusted
        self.plan(self.recipients([group("arn:aws:sns:%s:%s:team-dba" % (REGION, ACCOUNT))]))

    # the normal path ---------------------------------------------------------------------------
    def test_a_record_turned_on_publishes_to_the_objects_it_names(self):
        FX.install(self.repo, FX.record(secret_name_prefixes=["db-monitoring/"]))
        plan = self.save(self.collection([node()], FX.STORAGE))
        self.assertTrue(plan["live_supported"])
        self.assertNotIn("publish_refused", plan)
        self.assertEqual({key: plan["publish"][key] for key in ("namespace", "configmap", "deployment", "image")},
                         {"namespace": "db-monitoring", "configmap": "ai-daily-reporting-config",
                          "deployment": "ai-daily-reporting", "image": FX.record()["image"]})
        self.assertIn(DR.FIRST_DAY, plan["notes"])
        calls = []
        def runner(argv, cwd=None, timeout=None):
            calls.append(argv[2])
            return {"returncode": 0}
        result = DR.deploy(self.repo, {"plan": plan}, runner, self.never, principal="admin")
        self.assertEqual(result["status"], "published_pending")
        self.assertEqual(calls, ["publish", "verify"])
        renamed = [node(name="renamed")]
        self.assertEqual(self.plan(self.collection(renamed, FX.STORAGE))[2],
                         self.plan(self.collection(renamed, FX.STORAGE))[2])      # the approval recheck recomputes it
        _, _, plan = self.plan(self.recipients([group()]))
        self.assertTrue(plan["live_supported"] and plan["sns"]["subscribe"] and plan["publish"])

    def test_a_saved_value_outside_the_record_blocks_the_other_section_too(self):
        self.save(self.collection([node(secret=TEAM_CRED_REF)]))             # saved before the record existed
        FX.install(self.repo)
        self.assertEqual([p["code"] for p in DR.read(self.repo)["installation"]["problems"]], ["daily_binding_secret_out_of_scope"])
        plan = self.save(self.recipients([group()]))
        self.assertFalse(plan["live_supported"])
        self.assertTrue(any("다른 설정 영역" in note for note in plan["notes"]))
        result = DR.deploy(self.repo, {"plan": plan}, self.never, self.never, principal="a@example.com")
        self.assertEqual((result["status"], result["reason"]), ("not_executed", "daily_binding_secret_out_of_scope"))

    def test_a_record_changed_after_approval_is_drift(self):
        FX.install(self.repo)
        plan = self.save(self.recipients([group()]))
        FX.install(self.repo, FX.record(written_at="2026-12-07T00:00:00Z"))
        result = DR.deploy(self.repo, {"plan": plan}, self.never, self.never, principal="a@example.com")
        self.assertEqual(result["status"], "not_executed")
        self.assertIn("설치 기록", result["notes"][0])
        self.assertIn(BINDING.COPY_REL, result["notes"][0])

    # recipients left behind ------------------------------------------------------------------
    def removed_from_an_alarm_topic_and_the_daily_topic(self, record):
        """A group on an operations alarm topic (outside the record's daily prefix), saved before the
        installation, is removed while the daily group swaps a@ for b@. ``record``: a record dict or None."""
        alarm = "arn:aws:sns:%s:%s:dbops-mon-alerts" % (REGION, ACCOUNT)
        self.save(self.recipients([group(), group(alarm, gid="dba-team", emails=("oncall@example.com",))]))
        FX.install(self.repo, record, write_record=record is not None)
        _, _, plan = self.plan(self.recipients([group(emails=("b@example.com",))]))
        return alarm, plan

    def test_only_a_daily_topic_inside_the_record_is_left_to_unsubscribe_by_hand(self):
        alarm, plan = self.removed_from_an_alarm_topic_and_the_daily_topic(FX.record())
        self.assertEqual(plan["sns"]["manual"], [
            {"group_id": "dba", "topic_arn": TOPIC, "action": "unsubscribe_manually", "topic_scope": "install",
             "emails": ["a@example.com"]},
            {"group_id": "dba-team", "topic_arn": alarm, "action": "review_shared_topic", "topic_scope": "outside",
             "emails": ["oncall@example.com"]}])
        dedicated = [note for note in plan["notes"] if "직접 해지" in note]
        self.assertEqual(len(dedicated), 1)
        self.assertIn("dba %s(설치 범위 안, 1 명)" % TOPIC, dedicated[0])
        self.assertFalse(any(alarm in note for note in plan["notes"]))     # the alarm topic is never in an unsubscribe note
        shared = [w for w in plan["warnings"] if alarm in w]
        self.assertEqual(shared, [DR.SHARED_TOPIC_WARNING % ("dba-team %s(설치 범위 밖, 1 명)" % alarm)])
        self.assertIn("구독은 해지하지 마세요", shared[0])
        self.assertNotIn("해지하세요", shared[0])
        self.assertNotIn("oncall@example.com", " ".join(plan["notes"] + plan["warnings"]))

    def test_without_a_record_no_topic_is_known_to_be_dedicated(self):
        alarm, plan = self.removed_from_an_alarm_topic_and_the_daily_topic(None)
        self.assertEqual([(m["group_id"], m["action"], m["topic_scope"]) for m in plan["sns"]["manual"]],
                         [("dba", "review_shared_topic", "unknown"), ("dba-team", "review_shared_topic", "unknown")])
        self.assertFalse(any("직접 해지" in note for note in plan["notes"]))
        self.assertEqual(plan["warnings"][0], DR.SHARED_TOPIC_WARNING % "; ".join(
            ("dba %s(설치 기록이 없어 범위 확인 불가, 1 명)" % TOPIC, "dba-team %s(설치 기록이 없어 범위 확인 불가, 1 명)" % alarm)))

    def test_a_console_made_subscription_is_still_unsubscribed_whatever_the_topic(self):
        alarm = "arn:aws:sns:%s:%s:dbops-mon-alerts" % (REGION, ACCOUNT)
        self.save(self.recipients([group(), group(alarm, gid="dba-team", emails=("oncall@example.com",))]))
        made = {"group_id": "dba-team", "topic_arn": alarm, "email": "oncall@example.com", "subscription_arn": alarm + ":1000"}
        DR.write_ledger(self.repo, [made])
        FX.install(self.repo)
        _, _, plan = self.plan(self.recipients([group()]))
        self.assertEqual(plan["sns"]["unsubscribe_managed"], [made])
        self.assertEqual(plan["sns"]["manual"], [])
        self.assertNotIn("warnings", plan)

    # warnings ----------------------------------------------------------------------------------
    def test_plan_warns_about_username_and_tls_without_refusing(self):
        FX.install(self.repo)
        nodes = [node("plain", secret=FX.INSTALLER_SECRET, host="dbops-mysql.cluster-abc.%s.rds.amazonaws.com" % REGION),
                 node("off", options={"tls_required": False}),
                 node("bundle", options={"tls_ca_bundle": "/etc/dbops/tls/corp.pem"}),
                 node("nobundle"),
                 node("cache", engine="valkey", secret=NO_CRED_REF, host="master.c.abc.apn2.cache.amazonaws.com", database="",
                      options={"valkey_source": "elasticache"}, parameters_enabled=False, deployment="standalone")]
        _, _, plan = self.plan(self.collection(nodes))
        warnings = plan["warnings"]
        by_node = {name: [w for w in warnings if w.startswith("서버 %s:" % name)] for name in ("plain", "off", "bundle", "nobundle", "cache")}
        self.assertTrue(any("username 이 비어" in w and "[설치 구성 username 채우기]" in w for w in by_node["plain"]))
        self.assertFalse(any("tls" in w.lower() for w in by_node["plain"]))   # an RDS endpoint uses the bundled CA
        self.assertTrue(any("TLS 를 끄고" in w for w in by_node["off"]))
        self.assertFalse(any("tls_ca_missing" in w for w in by_node["bundle"]))
        self.assertTrue(any("tls_ca_missing" in w for w in by_node["nobundle"]))
        self.assertEqual(by_node["cache"], [])
        self.assertEqual(self.plan(self.collection(nodes))[2]["warnings"], warnings)  # the approval recheck sees the same plan
        _, _, recipients = self.plan(self.recipients([group()]))
        self.assertNotIn("warnings", recipients)

    def test_username_is_saved_once_the_runtime_validator_accepts_it(self):
        accepts = FX.validator_accepts_username()                           # no before the collector branch, yes after
        self.assertIs(DR.read(self.repo)["capabilities"]["node_username"], accepts)
        _, _, plan = self.plan(self.collection([node(secret=FX.INSTALLER_SECRET)]))
        self.assertEqual(any("username 을 받지 않아" in w for w in plan["warnings"]), not accepts)
        with_username = self.collection([node(secret=FX.INSTALLER_SECRET, username="dbmonitor")])
        if not accepts:
            self.refused(with_username, "validation_failed")                # nothing is saved under a key it does not know
            self.assertNotIn("username", DR.read(self.repo)["document"]["nodes"][0])
            return
        self.save(with_username)
        saved = DR.read(self.repo)["document"]["nodes"][0]
        self.assertEqual(saved["username"], "dbmonitor")
        _, _, plan = self.plan(self.collection([node(secret=FX.INSTALLER_SECRET, username="dbmonitor", name="renamed")]))
        self.assertFalse(any("username" in w for w in plan.get("warnings", [])))


class RecordRules(unittest.TestCase):
    EXPECTED = {"project": FX.PROJECT, "region": REGION, "account_id": ACCOUNT, "cluster": FX.CLUSTER}

    def parse(self, doc):
        return BINDING.parse(json.dumps(doc).encode() if not isinstance(doc, bytes) else doc, self.EXPECTED)

    def test_the_fixture_record_is_valid_and_its_storage_saves_under_the_real_validator(self):
        record, code = self.parse(FX.record())
        self.assertEqual(code, "")
        self.assertTrue(BINDING.storage_matches(record, FX.STORAGE))

    def test_malformed_records_are_refused(self):
        image = FX.record()["image"]
        bad = [FX.record(storage=dict(FX.STORAGE, prefix="daily-reporting/")), FX.record(storage=dict(FX.STORAGE, prefix="a//b")),
               FX.record(storage=dict(FX.STORAGE, kms_key_arn="arn:aws:kms:%s:%s:alias/daily" % (REGION, ACCOUNT))),
               FX.record(topic_name_prefix="dbops-"), FX.record(default_topic_arn="arn:aws:sns:%s:%s:other" % (REGION, ACCOUNT)),
               FX.record(image=image.replace(ACCOUNT, FX.OTHER_ACCOUNT)), FX.record(image=image.split("@")[0] + ":latest"),
               FX.record(role_arn="arn:aws:iam::%s:role/x" % FX.OTHER_ACCOUNT), FX.record(deployment="other"),
               FX.record(configmap="other"), FX.record(enabled=1), FX.record(secret_arns=[FX.INSTALLER_SECRET] * 2),
               FX.record(secret_arns=[FX.INSTALLER_SECRET.replace(ACCOUNT, FX.OTHER_ACCOUNT)]),
               FX.record(secret_name_prefixes=["p%d/" % i for i in range(33)]),
               FX.record(written_at="2026-12-06 12:00:00"), FX.record(schema="dbops.daily-reporting.binding/v2"),
               {key: value for key, value in FX.record().items() if key != "written_at"}, dict(FX.record(), extra=True)]
        for doc in bad:
            self.assertEqual(self.parse(doc), (None, "daily_binding_invalid"), doc)
        raw = json.dumps(FX.record())
        for text in (raw[:-1] + ', "enabled": false}', raw.replace("true", "NaN", 1), "[]", "", "\xff"):
            self.assertEqual(self.parse(text.encode("utf-8", "surrogateescape") if text != "\xff" else b"\xff"),
                             (None, "daily_binding_invalid"), text[:20])
        self.assertEqual(self.parse(FX.record(cluster="other-eks"))[1], "daily_binding_other_installation")
        self.assertEqual(self.parse(FX.record(namespace="observability"))[1], "daily_binding_namespace")
        self.assertEqual(BINDING.parse(raw.encode(), dict(self.EXPECTED, account_id=int(ACCOUNT)))[1],
                         "daily_binding_other_installation")
        self.assertEqual(BINDING.parse(b" " * (BINDING.MAX_BYTES + 1), self.EXPECTED)[1], "daily_binding_invalid")

    def test_refusal_reasons_are_actionable_and_name_no_value(self):
        for code, reason in BINDING.REFUSALS.items():
            self.assertTrue(code.startswith("daily_binding_"))
            self.assertIn("설치", reason)
            self.assertNotIn(ACCOUNT, reason)


if __name__ == "__main__":
    unittest.main()
