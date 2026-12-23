import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("scrape_verification", ROOT / "scripts/verify-scrape-targets.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ScrapeVerificationTests(unittest.TestCase):
    def inspect(self, targets):
        return module.inspect_targets({"status": "success", "data": {"activeTargets": targets}},
                                      "db-monitoring", {"new"}, 1800000000)

    def target(self, pod="new", health="up", last="2027-01-15T07:59:50+00:00"):
        return {"labels": {"namespace": "db-monitoring", "pod": pod, "job": "mysql"},
                "health": health, "lastScrape": last, "scrapeInterval": "30s"}

    def test_removed_pod_failure_does_not_fail_healthy_replacement(self):
        checked, failed = self.inspect([self.target(), self.target("old", "down")])
        self.assertEqual((checked, failed), (1, []))

    def test_current_pod_failure_is_not_ignored(self):
        checked, failed = self.inspect([self.target(health="down")])
        self.assertEqual(checked, 1)
        self.assertEqual(failed[0]["pod"], "new")

    def test_prometheus_nanosecond_and_short_fraction_timestamps(self):
        for fraction in ("1", "61", "610", "610097", "610097516"):
            value = module.parse_timestamp("2027-01-15T07:59:50." + fraction + "Z")
            self.assertAlmostEqual(value, 1799999990 + float("0." + fraction), places=5)
        with self.assertRaises(ValueError):
            module.parse_timestamp("2027-01-15T07:59:50")

    def test_stale_up_and_empty_or_error_response_fail(self):
        self.assertTrue(self.inspect([self.target(last="2020-01-01T00:00:00Z")])[1])
        with self.assertRaises(ValueError):
            self.inspect([])
        with self.assertRaises(ValueError):
            module.inspect_targets({"status": "error"}, "db-monitoring", {"new"}, 1800000000)

    def test_terminating_and_completed_pods_are_excluded(self):
        result = module.live_pods({"items": [
            {"metadata": {"name": "new"}, "status": {"phase": "Running"}},
            {"metadata": {"name": "old", "deletionTimestamp": "now"}},
            {"metadata": {"name": "job"}, "status": {"phase": "Succeeded"}}]})
        self.assertEqual(result, {"new"})


class DiscoveredCollectorTests(unittest.TestCase):
    """A collector that auto-discovery attached is reported when it cannot reach its database, but it does not fail
    the deployment: it is not one of the databases this deployment configured (seen live 2026-12-05)."""

    PODS = {"items": [
        {"metadata": {"name": "pg-exporter-orders-1", "labels": {"component": "database-exporter"}}},
        {"metadata": {"name": "exporter-found-1", "labels": {"component": "database-exporter", "managed-by": "auto-discovery"}}},
    ]}

    def test_only_pods_made_by_discovery_are_discovered(self):
        self.assertEqual(module.discovered_pods(self.PODS), {"exporter-found-1"})
        self.assertEqual(module.discovered_pods({"items": [{"metadata": {"name": "x"}}]}), set())

    def test_failures_are_split_by_owner(self):
        failures = [{"pod": "pg-exporter-orders-1", "db_instance": "orders"}, {"pod": "exporter-found-1", "db_instance": "found"}]
        own, found = module.split(failures, module.discovered_pods(self.PODS))
        self.assertEqual([f["db_instance"] for f in own], ["orders"])
        self.assertEqual([f["db_instance"] for f in found], ["found"])

    def test_a_failure_without_a_pod_label_stays_a_failure_of_this_deployment(self):
        own, found = module.split([{"job": "mysql"}], {"exporter-found-1"})
        self.assertEqual((len(own), len(found)), (1, 0))

    def test_one_warning_line_per_database(self):
        lines = module.warning_lines([{"pod": "exporter-found-1", "db_instance": "found"}],
                                     [{"pod": "exporter-found-1", "db_instance": "found"}, {"pod": "exporter-other-1", "db_instance": "other"}])
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.startswith("⚠️ ") for line in lines))
        self.assertTrue(lines[0].endswith(": found") and lines[1].endswith(": other"))
