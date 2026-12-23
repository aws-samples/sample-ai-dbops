import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
ROOT = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))
from dbops_console import apply_config as A, environment as E, publication as P
from dbops_console.collection import ConfigError


class RedisSchedules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        shutil.copytree(ROOT / "custom-metrics", self.repo / "custom-metrics")
        shutil.copytree(ROOT / "scripts/lib", self.repo / "scripts/lib", ignore=shutil.ignore_patterns("__pycache__"))

    def save(self, payload):
        changes, previous, meta = E.plan(self.repo, dict(payload, kind="schedules"))
        for change in changes:
            (self.repo / change["path"]).write_text(change["after_text"], encoding="utf-8", newline="\n")
        return previous, meta

    def row(self):
        return next(row for row in E.read(self.repo)["schedules"]["per_engine"]["items"] if row["engine"] == "redis")

    def test_only_realtime_is_editable_and_inherited_cadence_is_unknown(self):
        row = self.row()
        self.assertTrue(row["supported"])
        self.assertTrue(row["tiers"]["realtime"]["supported"])
        self.assertIsNone(row["tiers"]["realtime"]["value"])
        for tier in ("standard", "deep"):
            self.assertFalse(row["tiers"][tier]["supported"])
            self.assertIn("INFO", row["tiers"][tier]["reason"])

    def test_saved_override_reaches_exact_publish_consumer_and_removes_cleanly(self):
        self.save({"engine": "mysql", "tiers": {"standard": 3}})
        previous, _ = self.save({"engine": "redis", "tiers": {"realtime": 7}})
        config = self.repo / E.MONITORING_CONFIG
        params = A._renderer(self.repo).engine_scrape_params("redis", path=str(config), required=True)
        self.assertEqual(params, {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"})
        self.assertEqual(self.row()["tiers"]["realtime"]["value"], 7)
        self.assertEqual(previous["engine_tiers"]["mysql"]["standard"], 3)
        self.save({"engine": "redis", "tiers": {"realtime": None}})
        self.assertEqual(A._renderer(self.repo).engine_scrape_params("redis", path=str(config), required=True), {})
        self.assertIsNone(self.row()["tiers"]["realtime"]["value"])

    def test_rejects_nonrealtime_invalid_types_and_range(self):
        for tiers in ({"standard": 2}, {"deep": None}, {"realtime": 0}, {"realtime": 61}, {"realtime": True}, {"realtime": "7x"}):
            with self.subTest(tiers=tiers), self.assertRaises(ConfigError):
                self.save({"engine": "redis", "tiers": tiers})
        with self.assertRaises(ConfigError):
            self.save({"engine": "dynamodb", "tiers": {"realtime": 7}})

    def test_sql_realtime_still_cannot_be_shorter_than_common(self):
        with self.assertRaises(ConfigError):
            self.save({"engine": "mysql", "tiers": {"realtime": 1}})
        self.save({"engine": "redis", "tiers": {"realtime": 1}})

    def test_redis_publish_scope_and_scrape_note(self):
        engines, notes = P.engines_for(self.repo, {"kind": "schedules", "engine": "redis", "tiers": {"realtime": 7}})
        self.assertEqual(engines, ["redis"])
        self.assertTrue(any("annotation" in note for note in notes))
        self.assertNotIn(P.NOTE_SCRAPE, notes)
        (self.repo / "config.yaml").write_text("databases:\n  elasticache_redis:\n    - identifier: cache-node\n", encoding="utf-8")
        self.assertEqual(P.deployed_engines(self.repo), ["redis"])


class RedisReadback(unittest.TestCase):
    def step(self, values):
        return A._step("redis-scrape", "readback", "cadence remains unverified",
                       A._configmap_readback("db-monitoring", "redis-exporter-params"), str(ROOT), 10,
                       {"returncode": 0, "verifies": "partial", "configmap_data": {
                           "name": "redis-exporter-params", "namespace": "db-monitoring", "values": values}})

    def read(self, values, data, *, name="redis-exporter-params", namespace="db-monitoring"):
        response = json.dumps({"metadata": {"name": name, "namespace": namespace}, "data": data})
        return A._run(lambda *args, **kwargs: {"returncode": 0, "stdout": response}, self.step(values))

    def test_central_params_are_only_partial_evidence(self):
        values = {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}
        result = self.read(values, values)
        self.assertTrue(result["ok"])
        self.assertFalse(result["exact_match"])
        self.assertEqual(result["evidence"], "partial")

    def test_unset_requires_both_keys_absent(self):
        values = {"SCRAPE_INTERVAL": None, "SCRAPE_TIMEOUT": None}
        self.assertTrue(self.read(values, {"SYNC_VERSION": "v"})["ok"])
        self.assertFalse(self.read(values, {"SCRAPE_INTERVAL": "7s"})["ok"])
        self.assertFalse(self.read(values, {"SCRAPE_INTERVAL": ""})["ok"])

    def test_wrong_identity_missing_value_or_mismatch_fails(self):
        values = {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}
        self.assertFalse(self.read(values, values, name="other")["ok"])
        self.assertFalse(self.read(values, values, namespace="other")["ok"])
        self.assertFalse(self.read(values, {"SCRAPE_INTERVAL": "7s"})["ok"])
        self.assertFalse(self.read(values, dict(values, SCRAPE_TIMEOUT="8s"))["ok"])


if __name__ == "__main__":
    unittest.main()

