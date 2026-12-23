"""수집 주기 정직 표시(SQL 실행 캐시 간격 vs scrape)·SQL 수집기 readiness·Oracle down 경보 고정."""
import re
import sys
import unittest
from pathlib import Path

import yaml

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import collection as C  # noqa: E402


class EffectiveCadence(unittest.TestCase):
    def test_round_up_to_scrape_multiple(self):
        self.assertEqual(C.effective_seconds(10, 30), 30)
        self.assertEqual(C.effective_seconds(30, 30), 30)
        self.assertEqual(C.effective_seconds(31, 30), 60)
        self.assertEqual(C.effective_seconds(120, 30), 120)
        self.assertEqual(C.effective_seconds(20, 15), 30)
        self.assertEqual(C.effective_seconds(30, 15, strict=True), 45)
        self.assertEqual(C.effective_seconds(20, 15, strict=True), 30)

    def test_engine_override_reflected_and_marked_unverified(self):
        rows = C.engine_effective({"realtime": 10, "standard": 1, "deep": 1},
                                  {"engine_tiers": {"mysql": {"realtime": 45}}})
        my = [r for r in rows if r["engine"] == "mysql"][0]
        self.assertEqual(my["tiers"]["realtime"]["setting_seconds"], 45)
        self.assertTrue(my["tiers"]["realtime"]["engine_override"])
        self.assertEqual(my["tiers"]["realtime"]["nominal_seconds"], 60)
        self.assertFalse(my["verified_on_deployment"])

    def test_read_has_engines_for_four_sql_engines(self):
        state = C.read(REPO)
        engines = {e["engine"]: e for e in state["engines"]}
        self.assertEqual(set(engines), {"mysql", "postgresql", "sqlserver", "oracle"})
        self.assertEqual(engines["postgresql"]["scrape_seconds"], 15)
        for key in ("mysql", "sqlserver", "oracle"):
            self.assertEqual(engines[key]["scrape_seconds"], 30)
        rt = engines["mysql"]["tiers"]["realtime"]
        self.assertEqual(rt["setting_seconds"], state["realtime"])
        self.assertGreaterEqual(rt["effective_seconds"], rt["setting_seconds"])
        self.assertEqual(rt["max_seconds"], max(rt["effective_seconds"], rt["setting_seconds"] + 30))

    def test_notes_do_not_claim_scrape_equals_setting(self):
        notes = " ".join(C.read(REPO)["notes"])
        self.assertNotIn("함께 쓰", notes)
        self.assertIn("scrape", notes)


class PerBlockEnginesHideNominal(unittest.TestCase):
    def test_pg_standard_60_but_blocks_30_60_300_and_deep_3600(self):
        state = C.read(REPO)
        self.assertEqual(state["standard"], 1)
        pg = [e for e in state["engines"] if e["engine"] == "postgresql"][0]
        self.assertEqual(pg["kind"], "per-block")
        std, deep, rt = pg["tiers"]["standard"], pg["tiers"]["deep"], pg["tiers"]["realtime"]
        self.assertEqual(std["setting_seconds"], 60)
        self.assertEqual(std["source_block_cache"]["values"], [30, 60, 300])
        self.assertEqual(deep["source_block_cache"]["values"], [3600])
        self.assertEqual(rt["source_block_cache"]["values"], [])
        for tier in (std, deep, rt):
            self.assertIsNone(tier["nominal_seconds"])
            self.assertIsNone(tier["max_seconds"])
            self.assertIn("확인할 수 없습니다", tier["reason"])

    def test_oracle_has_no_single_nominal(self):
        ora = [e for e in C.read(REPO)["engines"] if e["engine"] == "oracle"][0]
        self.assertEqual(ora["kind"], "per-metric")
        for tier in ora["tiers"].values():
            self.assertIsNone(tier["nominal_seconds"])
            self.assertIn("확인할 수 없습니다", tier["reason"])

    def test_collector_engines_keep_nominal(self):
        for e in C.read(REPO)["engines"]:
            if e["kind"] == "collector":
                self.assertIsNotNone(e["tiers"]["realtime"]["nominal_seconds"])

    def test_unreadable_repo_file_means_unknown_not_zero(self):
        self.assertIsNone(C.pg_source_cache_values(None, "standard"))


class ReadinessDoesNotRunSql(unittest.TestCase):
    def test_sidecar_readiness_uses_healthz(self):
        for rel in ("installer/deploy.sh",
                    "installer/auto-discovery/templates/mysql-exporter-template.yaml",
                    "installer/auto-discovery/templates/sqlserver-exporter-template.yaml"):
            text = (REPO / rel).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"readinessProbe:\s*\n\s*httpGet:\s*\n\s*path: /metrics\s*\n\s*port: 9399", rel)
            self.assertNotIn("path: /metrics, port: sqlexp", text, rel)
            self.assertIn("/healthz", text, rel)


class OracleDownAlert(unittest.TestCase):
    def _rules(self, rel):
        doc = yaml.safe_load((REPO / rel).read_text(encoding="utf-8"))
        return [r for g in doc["groups"] for r in g["rules"] if r.get("alert") == "OracleDatabaseDown"]

    def test_both_rule_files_have_it(self):
        for rel in ("alerting/amp-alert-rules-complete.yaml",
                    "installer/alerting/alert-rules/availability-alerts.yaml"):
            rules = self._rules(rel)
            self.assertEqual(len(rules), 1, rel)
            self.assertIn("oracledb_up", rules[0]["expr"])
            self.assertTrue(re.search(r"\)\s*==\s*0\s*$", rules[0]["expr"].strip()))
            self.assertEqual(rules[0]["labels"]["category"], "availability")


if __name__ == "__main__":
    unittest.main()
