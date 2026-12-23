"""daily.engine_schedules: config 검증, CronJob 렌더, runtime 일자 slot, cli 가 같은 엔진 시각을 쓰는지. 오프라인 전용."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from dbops_daily import cli, config, manifests, runtime  # noqa: E402

UID = "11111111-2222-3333-4444-555555555555"
DIGEST = "repo/daily@sha256:" + "a" * 64


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def target(tid, engine, port):
    return {"id": tid, "engine": engine, "host": tid + ".example.internal", "port": port,
            "database": "app", "secret_name": tid + "-cred", "exporter_deployment": tid + "-exporter",
            "exporter_uid": UID}


def document(engine_schedules=None, enabled=True):
    daily = {"enabled": enabled, "time": "03:00", "timezone": "Asia/Seoul", "image": DIGEST,
             "targets": [target("my1", "mysql", 3306), target("pg1", "postgresql", 5432)]}
    if engine_schedules is not None:
        daily["engine_schedules"] = engine_schedules
    return {"daily": daily, "deployment": {"namespace": "db-monitoring"}}


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


class TestValidate(unittest.TestCase):
    def test_missing_block_is_common_fallback(self):
        cfg = config.validate(document())
        self.assertEqual(cfg["engine_schedules"], {})
        self.assertEqual(config.schedule(cfg, "postgresql"),
                         {"time": "03:00", "timezone": "Asia/Seoul",
                          "source": {"time": "common", "timezone": "common"}})

    def test_partial_override_inherits_other_field(self):
        cfg = config.validate(document({"postgresql": {"time": "04:30"}, "mysql": None}))
        self.assertEqual(cfg["engine_schedules"], {"postgresql": {"time": "04:30"}})
        slot = config.schedule(cfg, "postgresql")
        self.assertEqual((slot["time"], slot["timezone"]), ("04:30", "Asia/Seoul"))
        self.assertEqual(slot["source"], {"time": "engine", "timezone": "common"})
        self.assertEqual(config.schedule(cfg, "mysql")["time"], "03:00")

    def test_rejections(self):
        for bad in ([], {"mongodb": {"time": "01:00"}}, {"mysql": {"enabled": False}},
                    {"mysql": {"time": "24:00"}}, {"mysql": {"timezone": "Mars/Base"}},
                    {"mysql": {"time": 180}}, {"mysql": "01:00"},
                    {"mysql": {"starting_deadline_seconds": 60}}):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                config.validate(document(bad))

    def test_error_names_engine(self):
        with self.assertRaisesRegex(config.ConfigError, "engine_schedules.oracle.time"):
            config.validate(document({"oracle": {"time": "7:00"}}))


class TestScheduling(unittest.TestCase):
    def setUp(self):
        self.cfg = config.validate(document({"postgresql": {"time": "23:30", "timezone": "UTC"}}))

    def test_due_date_uses_engine_slot(self):
        at_pg = utc(2026, 11, 11, 23, 31)
        self.assertEqual(config.due_date(at_pg, self.cfg, "postgresql"), "2026-11-11")
        self.assertIsNone(config.due_date(at_pg, self.cfg, "mysql"))
        at_my = utc(2026, 11, 11, 18, 1)  # 03:01 KST on 11-12
        self.assertEqual(config.due_date(at_my, self.cfg, "mysql"), "2026-11-12")
        self.assertIsNone(config.due_date(at_my, self.cfg, "postgresql"))
        self.assertEqual(config.due_date(at_my, self.cfg), "2026-11-12")

    def test_next_run_per_engine(self):
        now = utc(2026, 11, 11, 12, 0)
        self.assertEqual(config.next_run(now, self.cfg, "postgresql"), utc(2026, 11, 11, 23, 30))
        self.assertEqual(config.next_run(now, self.cfg, "mysql"), utc(2026, 11, 11, 18, 0))
        self.assertEqual(config.next_run(now, self.cfg, "redis"), config.next_run(now, self.cfg))

    def test_dst_rules_apply_to_engine_timezone(self):
        cfg = config.validate(document({"mysql": {"time": "02:30", "timezone": "America/New_York"}}))
        self.assertIsNone(config.occurrence(datetime(2026, 3, 8).date(), "02:30", "America/New_York"))
        self.assertEqual(config.next_run(utc(2026, 3, 8, 0, 0), cfg, "mysql"), utc(2026, 3, 9, 6, 30))


class TestManifests(unittest.TestCase):
    def render(self, schedules):
        return manifests.render(config.validate(document(schedules)))

    def crons(self, objects):
        return dict((o["metadata"]["labels"][manifests.LABEL_TARGET], o["spec"])
                    for o in objects if o["kind"] == "CronJob")

    def test_cronjob_per_target_engine_schedule(self):
        crons = self.crons(self.render({"postgresql": {"time": "23:05", "timezone": "UTC"}}))
        self.assertEqual((crons["pg1"]["schedule"], crons["pg1"]["timeZone"]), ("5 23 * * *", "UTC"))
        self.assertEqual((crons["my1"]["schedule"], crons["my1"]["timeZone"]), ("0 3 * * *", "Asia/Seoul"))
        for spec in crons.values():
            self.assertEqual(spec["concurrencyPolicy"], "Forbid")
            self.assertEqual(spec["jobTemplate"]["spec"]["backoffLimit"], 0)

    def test_no_override_renders_identically_to_legacy(self):
        self.assertEqual(self.render(None), self.render({}))

    def test_pod_document_round_trips_with_its_engine_only(self):
        objects = self.render({"postgresql": {"time": "23:05"}, "oracle": {"timezone": "UTC"}})
        docs = dict((o["metadata"]["name"], json.loads(o["data"]["config.json"]))
                    for o in objects if o["kind"] == "ConfigMap" and "config.json" in o.get("data", {}))
        pg = docs[config.resource_id({"id": "pg1"}) + "-config"]
        my = docs[config.resource_id({"id": "my1"}) + "-config"]
        cache = docs[manifests.CACHE_NAME + "-config"]
        self.assertEqual(pg["daily"]["engine_schedules"], {"postgresql": {"time": "23:05"}})
        self.assertEqual(my["daily"]["engine_schedules"], {})
        self.assertEqual(cache["daily"]["engine_schedules"], {"postgresql": {"time": "23:05"}})
        cron = self.crons(objects)["pg1"]
        rebuilt = config.validate(pg)
        slot = config.schedule(rebuilt, "postgresql")
        self.assertEqual("%d %d * * *" % tuple(reversed([int(x) for x in slot["time"].split(":")])),
                         cron["schedule"])

    def test_other_engine_change_does_not_roll_mysql_cronjob(self):
        a = self.crons(self.render({"postgresql": {"time": "23:05"}}))
        b = self.crons(self.render({"postgresql": {"time": "22:05"}}))
        self.assertEqual(a["my1"], b["my1"])
        self.assertNotEqual(a["pg1"], b["pg1"])

    def test_namespace_uid_and_rbac_unchanged(self):
        objects = self.render({"postgresql": {"time": "23:05"}})
        self.assertTrue(all(o["metadata"]["namespace"] == "db-monitoring" for o in objects))
        roles = [o for o in objects if o["kind"] == "Role"]
        for role in roles:
            for rule in role["rules"]:
                self.assertTrue(set(rule["verbs"]) <= {"get", "update"})
        unbound = config.validate(document({"postgresql": {"time": "23:05"}}))
        unbound["targets"][0].pop("exporter_uid")
        with self.assertRaises(config.ConfigError):
            manifests.render(unbound)


class FakeAPI:
    def __init__(self, cfg):
        self.objects = {}
        for t in cfg["targets"]:
            self.objects[("deployments", t["exporter_deployment"])] = {
                "metadata": {"uid": UID},
                "spec": {"template": {"metadata": {"labels": {
                    "managed-by": "deploy-sh", "exporter-type": t["engine"], "db-instance": t["id"]}}}}}
            state = manifests.state_config_map(cfg, t)
            state["metadata"]["resourceVersion"] = "1"
            self.objects[("configmaps", manifests.state_name(t))] = state
        self.writes = []

    def get(self, kind, name):
        return deepcopy(self.objects.get((kind, name)))

    def replace(self, kind, name, obj):
        obj = deepcopy(obj)
        current = self.objects[(kind, name)]
        if obj["metadata"]["resourceVersion"] != current["metadata"]["resourceVersion"]:
            raise runtime.Conflict("conflict")
        obj["metadata"]["resourceVersion"] = str(int(current["metadata"]["resourceVersion"]) + 1)
        self.objects[(kind, name)] = obj
        self.writes.append(name)
        return deepcopy(obj)


def collect(_target, _creds):
    return "dbops_daily_probe 1\n"


class TestRuntime(unittest.TestCase):
    def setUp(self):
        self.cfg = config.validate(document({"postgresql": {"time": "23:30", "timezone": "UTC"}}))
        self.api = FakeAPI(self.cfg)
        self.pg, self.my = self.cfg["targets"][1], self.cfg["targets"][0]

    def run_at(self, tgt, when):
        return runtime.run_once(self.cfg, tgt, self.api, collect, lambda: {}, now=when)

    def test_engine_slot_drives_claim(self):
        at = utc(2026, 11, 11, 23, 31)
        self.assertEqual(self.run_at(self.pg, at), {"status": "success", "date": "2026-11-11"})
        self.assertEqual(self.run_at(self.my, at), {"status": "outside_start_window"})
        self.assertEqual(self.run_at(self.pg, utc(2026, 11, 11, 23, 33)),
                         {"status": "already_claimed", "date": "2026-11-11"})

    def test_timezone_change_never_recollects_claimed_date(self):
        self.assertEqual(self.run_at(self.my, utc(2026, 11, 11, 18, 1))["date"], "2026-11-12")
        self.cfg = config.validate(document({"mysql": {"time": "23:30", "timezone": "America/Los_Angeles"}}))
        # 23:30 PDT on 11-11 is 07:30 UTC on 11-12; local slot 11-11 < claimed 11-12.
        self.assertEqual(self.run_at(self.my, utc(2026, 11, 12, 7, 31)),
                         {"status": "already_claimed", "date": "2026-11-11"})

    def test_cache_freshness_uses_engine_next_run(self):
        self.run_at(self.pg, utc(2026, 11, 11, 23, 31))
        # run_once stamps last_success with the wall clock; pin it to the simulated run.
        state = self.api.objects[("configmaps", manifests.state_name(self.pg))]
        state["data"]["last_success"] = str(utc(2026, 11, 11, 23, 31).timestamp())
        text, _ = runtime.cached_metrics(self.cfg, self.api, now=utc(2026, 11, 12, 23, 35))
        self.assertIn('dbops_daily_result_fresh{db_instance="pg1",engine="postgresql"} 1', text)
        text, _ = runtime.cached_metrics(self.cfg, self.api, now=utc(2026, 11, 12, 23, 39))
        self.assertIn('dbops_daily_result_fresh{db_instance="pg1",engine="postgresql"} 0', text)


class TestCli(unittest.TestCase):
    def write(self, tmp, doc):
        import yaml
        path = Path(tmp) / "config.yaml"
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        return path

    def test_set_time_engine_and_next_run(self):
        import io, tempfile, contextlib
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, document(enabled=False))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["set-time", "--config", str(path), "--engine", "postgresql",
                               "--time", "13:00", "--timezone", "UTC"])
            self.assertEqual(rc, 0)
            saved = yaml.safe_load(path.read_text(encoding="utf-8"))["daily"]
            self.assertEqual(saved["engine_schedules"], {"postgresql": {"time": "13:00", "timezone": "UTC"}})
            self.assertEqual((saved["time"], saved["timezone"]), ("03:00", "Asia/Seoul"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["next-run", "--config", str(path)]), 0)
            result = json.loads(out.getvalue())
            self.assertEqual(result["engines"]["postgresql"]["timezone"], "UTC")
            self.assertTrue(result["engines"]["postgresql"]["next_scheduled_utc"].endswith("T13:00:00+00:00"))
            self.assertEqual(result["engines"]["mysql"]["source"], {"time": "common", "timezone": "common"})

    def test_set_time_rejects_invalid_engine_override_without_writing(self):
        import io, tempfile, contextlib
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, document(enabled=False))
            before = path.read_bytes()
            with contextlib.redirect_stderr(io.StringIO()):
                rc = cli.main(["set-time", "--config", str(path), "--engine", "mysql",
                               "--time", "25:00", "--timezone", "UTC"])
            self.assertEqual(rc, 2)
            self.assertEqual(path.read_bytes(), before)


class TestEntryPoint(unittest.TestCase):
    def test_wrapper_runs_local_commands_and_refuses_unapproved_apply(self):
        import subprocess, tempfile
        import yaml
        script = Path(__file__).resolve().parents[1] / "daily-collection.py"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(yaml.safe_dump(document({"mysql": {"time": "05:00"}}, enabled=False)), encoding="utf-8")
            run = lambda *a: _run_argv([sys.executable, str(script), *a, "--config", str(path)],
                                            capture_output=True, text=True, timeout=60)
            ok = run("next-run")
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(json.loads(ok.stdout)["engines"]["mysql"]["time"], "05:00")
            refused = run("apply")
            self.assertEqual(refused.returncode, 2)
            self.assertIn("--approve", refused.stderr)


if __name__ == "__main__":
    unittest.main()
