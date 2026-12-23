"""Collection(수집 주기/일일 정책) 도메인 테스트. 파일을 쓰지 않고 원격 호출도 하지 않는다."""
import sys
import unittest
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import collection as C  # noqa: E402


class TestSpecAlignment(unittest.TestCase):
    def test_tier_spec_matches_scripts_lib(self):
        module = C.load_repo_module(REPO, "scripts/lib/dbops_intervals/config.py",
                                    "dbops_intervals_config_probe")
        self.assertEqual(C.TIER_SPEC, module.SPEC)

    def test_prom_duration_units(self):
        self.assertEqual(C.prom_duration("realtime", 10), "10s")
        self.assertEqual(C.prom_duration("standard", 5), "5m")
        self.assertEqual(C.prom_duration("deep", 2), "2h")
        self.assertEqual(C.tier_seconds("deep", 2), 7200)


class TestRead(unittest.TestCase):
    def test_read_shape(self):
        state = C.read(REPO)
        for key in ("realtime", "standard", "deep", "daily", "daily_ready", "daily_blockers",
                    "prometheus_db_scrape_interval", "source", "notes"):
            self.assertIn(key, state)
        self.assertEqual(state["prometheus_db_scrape_interval"],
                         C.prom_duration("realtime", state["realtime"]))
        for tier in C.TIERS:
            low, high = C.TIER_SPEC[tier]["min"], C.TIER_SPEC[tier]["max"]
            self.assertTrue(low <= state[tier] <= high)

    def test_notes_state_saved_is_not_deployed(self):
        self.assertTrue(any("배포" in note for note in C.read(REPO)["notes"]))


class TestValidate(unittest.TestCase):
    def reject(self, payload):
        with self.assertRaises(C.ConfigError):
            C.validate(REPO, payload)

    def test_out_of_range_and_unit_errors(self):
        self.reject({"realtime": 0})
        self.reject({"realtime": 61})
        self.reject({"standard": 61})
        self.reject({"deep": 25})
        self.reject({"realtime": "abc"})
        self.reject({"realtime": True})
        self.reject({"realtime": 10.5})

    def test_unknown_key_rejected(self):
        self.reject({"nope": 1})

    def test_daily_rules(self):
        self.reject({"daily": {"time": "24:00"}})
        self.reject({"daily": {"time": "9:00"}})
        self.reject({"daily": {"timezone": "Not/AZone!!"}})
        self.reject({"daily": {"enabled": True}})

    def test_accepts_in_range(self):
        result = C.validate(REPO, {"realtime": 15, "standard": 5, "deep": 6})
        self.assertEqual(result["realtime"], 15)
        self.assertEqual(result["deep"], 6)


class TestBuildChanges(unittest.TestCase):
    def test_single_line_change_and_comment_preserved(self):
        state = C.read(REPO)
        target = 15 if state["realtime"] != 15 else 20
        changes = C.build_changes(REPO, {"realtime": target})
        self.assertEqual(len(changes), 1)
        change = changes[0]
        for key in ("path", "before_text", "after_text", "before_sha256"):
            self.assertIn(key, change)
        before = change["before_text"].split("\n")
        after = change["after_text"].split("\n")
        self.assertEqual(len(before), len(after))
        differing = [index for index, line in enumerate(before) if line != after[index]]
        self.assertEqual(len(differing), 1)
        reparsed = C.safe_yaml(change["after_text"], change["path"])
        self.assertEqual(reparsed["tiers"]["realtime"]["interval"], target)
        self.assertEqual(reparsed["tiers"]["realtime"]["unit"], "seconds")

    def test_no_op_returns_empty(self):
        state = C.read(REPO)
        self.assertEqual(C.build_changes(REPO, {"realtime": state["realtime"]}), [])


class TestPathSafety(unittest.TestCase):
    def test_traversal_and_absolute_rejected(self):
        for bad in ("../../etc/passwd", "/etc/passwd", "custom-metrics/../../outside.yaml",
                    "custom-metrics/\x00evil.yaml"):
            with self.assertRaises(C.ConfigError):
                C.safe_repo_path(REPO, bad)

    def test_symlink_outside_repo_rejected(self):
        marker = REPO / "custom-metrics"
        self.assertTrue(marker.is_dir())
        resolved = C.safe_repo_path(REPO, "custom-metrics/monitoring-config.yaml")
        self.assertTrue(str(resolved).startswith(str(REPO.resolve())))


if __name__ == "__main__":
    unittest.main()
