"""environment 도메인 테스트 — 변경안은 임시 복사본에만 적용하고 소비 경로(dbops_intervals/render)까지 확인한다."""
import importlib
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import collection as C  # noqa: E402
from dbops_console import environment as E  # noqa: E402


def _copy_repo():
    tmp = Path(tempfile.mkdtemp(prefix="envtest-"))
    for rel in ("config.yaml", "custom-metrics", "scripts/lib", "scripts/render-tier-intervals.py"):
        src = REPO / rel
        if not src.exists():
            continue
        dst = tmp / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            shutil.copy2(src, dst)
    return tmp


def _apply(repo, changes):
    for change in changes:
        (Path(repo) / change["path"]).write_text(change["after_text"], encoding="utf-8", newline="\n")


PRODUCTION = (REPO / "config.yaml").is_file()


@unittest.skipUnless(PRODUCTION, "production 전용(config.yaml 필요)")
class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.repo = _copy_repo()
        self.addCleanup(shutil.rmtree, str(self.repo), True)

    def test_read_contract_shape(self):
        data = E.read(self.repo)
        self.assertEqual(data["variant"], "production")
        for key in ("monitoring", "scope", "schedules", "assignments", "catalog", "notes"):
            self.assertIn(key, data)
        self.assertTrue(data["monitoring"]["supported"])
        self.assertEqual([e["engine"] for e in data["monitoring"]["engines"] if e["enabled"]], ["mysql", "postgresql"])
        self.assertTrue(data["schedules"]["per_engine"]["supported"])
        self.assertTrue(data["schedules"]["daily"]["per_engine"]["supported"])
        oracle = [e for e in data["monitoring"]["engines"] if e["engine"] == "oracle"]
        self.assertEqual(len(oracle), 1)
        self.assertFalse(oracle[0]["supported"] or oracle[0]["enabled"])
        self.assertTrue(oracle[0]["reason"])

    def test_monitoring_roundtrip_and_comments(self):
        payload = {"kind": "monitoring", "engines": ["postgresql", "mysql", "redis"], "excluded_identifiers": ["db-a", "db-b"]}
        changes, previous, plan = E.plan(self.repo, payload)
        self.assertEqual(previous["engines"], ["mysql", "postgresql"])
        self.assertTrue(plan["requires_redeploy"] and not plan["live_supported"])
        _apply(self.repo, changes)
        data = E.read(self.repo)
        self.assertEqual([e["engine"] for e in data["monitoring"]["engines"] if e["enabled"]], ["mysql", "postgresql", "redis"])
        self.assertEqual(data["monitoring"]["excluded_identifiers"]["items"], ["db-a", "db-b"])
        self.assertIn("# 고아 Exporter", (self.repo / "config.yaml").read_text(encoding="utf-8"))
        back, _, _ = E.plan(self.repo, dict(previous))
        _apply(self.repo, back)
        self.assertEqual(E.read(self.repo)["monitoring"]["excluded_identifiers"]["items"], [])

    def test_monitoring_rejects(self):
        for bad in ({"engines": []}, {"engines": ["oracle"]}, {"engines": ["mysql", "mysql"]},
                    {"excluded_identifiers": ["bad id"]}, {"unknown": 1}):
            with self.assertRaises(C.ConfigError):
                E.plan(self.repo, dict(bad, kind="monitoring"))

    def test_scope_roundtrip(self):
        accounts = [
            {"account_id": "123456789012", "name": "Hub", "role_arn": "", "regions": ["ap-northeast-2"]},
            {"account_id": "210987654321", "name": "Prod", "role_arn": "arn:aws:iam::210987654321:role/DBMonitoringTargetRole",
             "regions": ["ap-northeast-2", "us-east-1"]},
        ]
        (self.repo / "config.yaml").write_text(
            (self.repo / "config.yaml").read_text(encoding="utf-8").replace('aws_account_id: ""', 'aws_account_id: "123456789012"'),
            encoding="utf-8", newline="\n")
        changes, previous, _ = E.plan(self.repo, {"kind": "scope", "accounts": accounts})
        self.assertEqual(previous["accounts"], [])
        _apply(self.repo, changes)
        got = E.read(self.repo)["scope"]["accounts"]
        self.assertEqual([a["account_id"] for a in got], ["123456789012", "210987654321"])
        self.assertEqual(got[1]["regions"], ["ap-northeast-2", "us-east-1"])

    def test_scope_rejects(self):
        base = {"account_id": "210987654321", "name": "x", "regions": ["ap-northeast-2"]}
        for bad in (
            [dict(base, role_arn="arn:aws:iam::111111111111:role/x")],
            [dict(base, role_arn="")] if False else [dict(base, account_id="12", role_arn="")],
            [dict(base, role_arn="arn:aws:iam::210987654321:role/x", regions=["nowhere"])],
            [dict(base, role_arn="arn:aws:iam::210987654321:role/x", enabled=False)],
            "none",
        ):
            with self.assertRaises(C.ConfigError):
                E.plan(self.repo, {"kind": "scope", "accounts": bad})

    def test_scope_empty_accounts_means_hub_only(self):
        account = {"account_id": "210987654321", "name": "x", "role_arn": "arn:aws:iam::210987654321:role/x",
                   "regions": ["ap-northeast-2"]}
        changes, previous, _ = E.plan(self.repo, {"kind": "scope", "accounts": [account]})
        self.assertEqual(previous["accounts"], [])
        _apply(self.repo, changes)
        changes, previous, meta = E.plan(self.repo, previous)
        self.assertEqual(len(changes), 1)
        self.assertTrue(any("AWS_ACCOUNT_ID/AWS_REGION" in n for n in meta["notes"]))
        _apply(self.repo, changes)
        self.assertEqual(E.read(self.repo)["scope"]["accounts"], [])
        self.assertEqual(C.safe_yaml((self.repo / "config.yaml").read_text(encoding="utf-8"), "config.yaml")
                         ["monitoring"]["auto_discovery"]["accounts"], [])
        self.assertEqual(previous["accounts"][0]["account_id"], "210987654321")

    def test_schedules_engine_override_reaches_consumer(self):
        changes, previous, _ = E.plan(self.repo, {
            "kind": "schedules",
            "tiers": {"standard": 2},
            "engine_tiers": {"postgresql": {"standard": 5, "deep": 3}},
            "discovery_schedule": "*/10 * * * *",
        })
        self.assertEqual(previous["tiers"]["standard"], 1)
        _apply(self.repo, changes)
        sys.path.insert(0, str(self.repo / "scripts" / "lib"))
        try:
            for name in [m for m in sys.modules if m.startswith("dbops_intervals")]:
                del sys.modules[name]
            cfg = importlib.import_module("dbops_intervals.config")
            cfgpath = str(self.repo / E.MONITORING_CONFIG)
            self.assertEqual(cfg.tier_interval("standard", cfgpath, engine="postgresql").seconds, 300)
            self.assertEqual(cfg.tier_interval("standard", cfgpath, engine="mysql").seconds, 120)
            self.assertEqual(cfg.tier_interval("deep", cfgpath, engine="postgresql").seconds, 3 * 3600)
            render = importlib.import_module("dbops_intervals.render")
            src = (self.repo / "custom-metrics/postgresql/standard.yaml").read_text(encoding="utf-8")
            out = render.render("postgresql", "standard", src, config_path=cfgpath)
            self.assertIn("cache_seconds: 300", out)
            self.assertNotIn("cache_seconds: 120", out)
        finally:
            sys.path.remove(str(self.repo / "scripts" / "lib"))
            for name in [m for m in sys.modules if m.startswith("dbops_intervals")]:
                del sys.modules[name]
        self.assertEqual(E.read(self.repo)["schedules"]["discovery_schedule"]["value"], "*/10 * * * *")
        os_env = dict(os.environ)
        self.assertTrue(os_env is not None)

    def test_schedules_engine_payload_merges_and_removes(self):
        changes, _, _ = E.plan(self.repo, {"kind": "schedules", "engine": "mysql", "tiers": {"standard": 3}})
        _apply(self.repo, changes)
        changes, _, _ = E.plan(self.repo, {"kind": "schedules", "engine": "postgresql", "tiers": {"deep": 2}})
        _apply(self.repo, changes)
        items = dict((i["engine"], i) for i in E.read(self.repo)["schedules"]["per_engine"]["items"])
        self.assertEqual(items["mysql"]["tiers"]["standard"]["value"], 3)
        self.assertEqual(items["postgresql"]["tiers"]["deep"]["value"], 2)
        self.assertTrue(items["postgresql"]["tiers"]["standard"]["inherited"])
        self.assertTrue(items["redis"]["supported"])
        self.assertTrue(items["mysql"]["daily"]["supported"])
        changes, _, _ = E.plan(self.repo, {"kind": "schedules", "engine": "mysql", "tiers": {"standard": None}})
        _apply(self.repo, changes)
        items = dict((i["engine"], i) for i in E.read(self.repo)["schedules"]["per_engine"]["items"])
        self.assertTrue(items["mysql"]["tiers"]["standard"]["inherited"])
        self.assertEqual(items["postgresql"]["tiers"]["deep"]["value"], 2)
        for bad in ({"engine": "redis", "tiers": {"standard": 2}}, {"engine": "mysql", "tiers": {"standard": 2}, "daily": {"time": "04:00"}}):
            with self.assertRaises(C.ConfigError):
                E.plan(self.repo, dict(bad, kind="schedules"))

    def test_schedules_legacy_renderer_honours_override(self):
        changes, _, _ = E.plan(self.repo, {"kind": "schedules", "engine_tiers": {"sqlserver": {"standard": 7}}})
        _apply(self.repo, changes)
        spec = importlib.util.spec_from_file_location("rti", str(self.repo / "scripts" / "render-tier-intervals.py"))
        rti = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rti)
        rti.CFG = str(self.repo / E.MONITORING_CONFIG)
        self.assertEqual(rti.tier_seconds("standard", "sqlserver"), 420)
        self.assertEqual(rti.tier_seconds("standard", "mysql"), 60)

    def test_schedules_rejects(self):
        for bad in (
            {"engine_tiers": {"redis": {"standard": 2}}},
            {"engine_tiers": {"postgresql": {"realtime": 5}}},
            {"engine_tiers": {"postgresql": {"standard": 99}}},
            {"tiers": {"realtime": 99}},
            {"discovery_schedule": "* * * * *"},
            {"discovery_schedule": "*/0 * * * *"},
            {"daily": {"enabled": True}},
        ):
            with self.assertRaises(C.ConfigError, msg=str(bad)):
                E.plan(self.repo, dict(bad, kind="schedules"))

    def test_assignments_instance_rules(self):
        rules = [{"pattern": "core-*", "grade": "gold"}, {"pattern": "*", "grade": "none"}]
        changes, previous, _ = E.plan(self.repo, {"kind": "assignments", "instance_rules": rules})
        self.assertTrue(any(r["pattern"] == "prod-*" for r in previous["instance_rules"]))
        _apply(self.repo, changes)
        self.assertEqual(E.read(self.repo)["assignments"]["instance_rules"]["items"], rules)
        text = (self.repo / E.MONITORING_CONFIG).read_text(encoding="utf-8")
        self.assertIn("AWS Tag Mapping", text)
        self.assertIn("tag_mapping:", text)
        with self.assertRaises(C.ConfigError):
            E.plan(self.repo, {"kind": "assignments", "instance_rules": [{"pattern": "a b", "grade": "gold"}]})

    def test_crlf_source_yields_lf_plan_text(self):
        path = self.repo / E.MONITORING_CONFIG
        raw = path.read_bytes()
        if b"\r\n" not in raw:
            raw = raw.replace(b"\n", b"\r\n")
            path.write_bytes(raw)
        changes, _, _ = E.plan(self.repo, {"kind": "schedules", "engine": "mysql", "tiers": {"standard": 3}})
        after = changes[0]["after_text"].encode("utf-8")
        self.assertNotIn(b"\r", after)  # read_text 가 LF 로 정규화, 원본 개행 복원은 store 책임
        changes, _, _ = E.plan(self.repo, {"kind": "assignments", "instance_rules": [{"pattern": "a*", "grade": "gold"}]})
        after = changes[0]["after_text"].encode("utf-8")
        self.assertNotIn(b"\r", after)  # read_text 가 LF 로 정규화, 원본 개행 복원은 store 책임

    def test_originals_untouched(self):
        before = (REPO / "config.yaml").read_bytes()
        E.plan(REPO, {"kind": "monitoring", "engines": ["mysql"]})
        self.assertEqual(before, (REPO / "config.yaml").read_bytes())


@unittest.skipIf(PRODUCTION, "workshop 전용")
class WorkshopEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.repo = _copy_repo()
        self.addCleanup(shutil.rmtree, str(self.repo), True)

    def test_workshop_sections_contract(self):
        data = E.read(self.repo)
        self.assertEqual(data["variant"], "workshop")
        self.assertTrue(data["monitoring"]["supported"])
        self.assertTrue(data["scope"]["supported"])
        self.assertFalse(data["monitoring"]["scope_effect"]["running_exporters"])
        rows = dict((e["engine"], e) for e in data["monitoring"]["engines"])
        self.assertFalse(rows["oracle"]["supported"] or rows["dynamodb"]["supported"])
        self.assertTrue(rows["oracle"]["reason"] and rows["dynamodb"]["reason"])
        self.assertFalse(data["schedules"]["discovery_schedule"]["supported"])
        with self.assertRaises(C.ConfigError):
            E.plan(self.repo, {"kind": "schedules", "discovery_schedule": "*/5 * * * *"})
        with self.assertRaises(C.ConfigError):
            E.plan(self.repo, {"kind": "monitoring", "engines": ["oracle"]})

    def test_engine_override_and_rules_work(self):
        changes, _, _ = E.plan(self.repo, {"kind": "schedules", "engine": "sqlserver", "tiers": {"standard": 4}})
        _apply(self.repo, changes)
        items = dict((i["engine"], i) for i in E.read(self.repo)["schedules"]["per_engine"]["items"])
        self.assertEqual(items["sqlserver"]["tiers"]["standard"]["value"], 4)
        rules = [{"pattern": "ws-*", "grade": "gold"}]
        changes, _, _ = E.plan(self.repo, {"kind": "assignments", "instance_rules": rules})
        _apply(self.repo, changes)
        self.assertEqual(E.read(self.repo)["assignments"]["instance_rules"]["items"], rules)


    def test_monitoring_and_scope_plan_apply_read(self):
        (self.repo / "auto-discovery").mkdir(exist_ok=True)
        changes, previous, meta = E.plan(self.repo, {"kind": "monitoring", "engines": ["redis", "mysql"],
                                                     "excluded_identifiers": ["ws-old", "222222222222:us-east-1:ws-db"]})
        self.assertEqual([c["path"] for c in changes], ["auto-discovery/discovery-scope.json"])
        self.assertEqual(previous["engines"], ["mysql", "postgresql", "sqlserver", "redis"])
        self.assertIn(E.SCOPE_EFFECT["reason"], meta["notes"])
        _apply(self.repo, changes)
        data = E.read(self.repo)["monitoring"]
        enabled = sorted(e["engine"] for e in data["engines"] if e["enabled"])
        self.assertEqual(enabled, ["mysql", "redis"])
        self.assertEqual(data["excluded_identifiers"]["items"], ["ws-old", "222222222222:us-east-1:ws-db"])
        account = {"account_id": "222222222222", "role_arn": "arn:aws:iam::222222222222:role/t",
                   "regions": ["us-east-1"]}
        changes, _, _ = E.plan(self.repo, {"kind": "scope", "accounts": [account]})
        _apply(self.repo, changes)
        self.assertIn("arn:aws:iam::222222222222:role/t", repr(E.read(self.repo)["scope"]))
        for bad in ({"kind": "scope", "accounts": [dict(account, role_arn="arn:aws:iam::111111111111:role/t")]},
                    {"kind": "monitoring", "engines": ["dynamodb"]},
                    {"kind": "monitoring", "excluded_identifiers": ["bad id"]}):
            with self.assertRaises(C.ConfigError, msg=repr(bad)):
                E.plan(self.repo, bad)


class AssignmentsDelegationTests(unittest.TestCase):
    def setUp(self):
        self.repo = _copy_repo()
        self.addCleanup(shutil.rmtree, str(self.repo), True)

    def test_top_level_payload_delegated_and_meta_preserved(self):
        seen = []
        meta = {"notes": ["peer-note"], "warnings": ["더 짧은 수집주기로 이동"], "moved": [{"script": "s1"}],
                "disabled": ["s2"], "source_bindings": {"s1": "mysql"}, "manual_commands": ["peer-cmd"]}

        class Fake:
            @staticmethod
            def plan(repo, payload):
                seen.append(payload)
                return [], {"kind": "assignments"}, dict(meta)

        payload = {"kind": "assignments", "items": [{"script": "s1"}], "source_hash": "abc", "engine": "mysql"}
        with mock.patch.object(E, "_script_assignments", return_value=Fake):
            _, previous, merged = E.plan(self.repo, payload)
            with self.assertRaises(C.ConfigError):
                E.plan(self.repo, dict(payload, instance_rules=[]))
        self.assertEqual(seen, [payload])
        self.assertEqual(previous, {"kind": "assignments"})
        for key in ("warnings", "moved", "disabled", "source_bindings"):
            self.assertEqual(merged[key], meta[key])
        self.assertIn("peer-note", merged["notes"])
        self.assertEqual(merged["manual_commands"], ["peer-cmd"])


if __name__ == "__main__":
    unittest.main()
