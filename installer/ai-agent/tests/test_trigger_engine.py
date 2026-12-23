"""Offline state transitions; no AWS or DB service credentials required."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trigger.engine import Engine, prompt_summary, metric_revision, history_key
from trigger.store import Store
from trigger.runtime import parse_findings

EMPTY = {"timezone": "UTC", "servers": []}


def hk(metric_id):
    """[FC-02] 테스트 TARGET 의 지표 revision 을 반영한 history 복합키."""
    metric = next(m for m in TARGET["metrics"] if m["id"] == metric_id)
    return history_key(metric_revision(TARGET["db_identifier"], metric), metric_id)
TARGET = {"server_id": "a", "db_identifier": "db-a", "metrics": [
    {"id": "cpu", "max_age_seconds": 120, "rule": {"min": 10, "absolute": 50, "increase_percent": 30, "max": 70}},
    {"id": "qps", "max_age_seconds": 120, "rule": {"min": 100, "decrease_percent": 30}}]}


# A metric with no valid comparison baseline (missing/0/non-finite) no longer
# triggers normal LLM analysis at all, including the absolute branch. Tests whose
# subject is an absolute trigger therefore seed one explicit baseline sample.
SEED_T, SEED_CPU, SEED_QPS = 95, 45, 1000


def frame(t, cpu=30, qps=1000, server="a"):
    return {"server_id": server, "timestamp": t, "values": {"cpu": cpu, "qps": qps},
            "observed_at": {"cpu": t, "qps": t},
            "context": {"unconfigured": {"value": cpu, "timestamp": t}},
            "raw_ref": {"selector": '{instance="db-a"}', "start": t-5, "end": t}}


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/"state.db"
        self.store = Store(self.path)
        self.targets = [copy.deepcopy(TARGET), dict(copy.deepcopy(TARGET), server_id="b")]
        self.engine = Engine(self.store, self.targets, EMPTY, EMPTY)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def seed(self, *servers):
        # cpu=45 stays under absolute 50/max 70 and keeps a following 55 under
        # increase_percent 30, so the seed itself neither triggers nor is merged.
        for server in servers or ("a",):
            self.engine.ingest(frame(SEED_T, SEED_CPU, SEED_QPS, server), SEED_T)

    def test_cpu_or_and_low_min(self):
        self.engine.ingest(frame(100, 3), 100)
        self.engine.ingest(frame(105, 5), 105)
        self.assertIsNone(self.engine.begin("a", 105))
        self.engine.ingest(frame(200, 30), 200)
        self.engine.ingest(frame(205, 39), 205)
        job = self.engine.begin("a", 205)
        self.assertEqual(job["reasons"]["cpu"]["types"], ["increase"])

    def test_decrease_zero_below_min(self):
        self.engine.ingest(frame(100), 100)
        self.engine.ingest(frame(105, qps=0), 105)
        self.assertEqual(self.engine.begin("a", 105)["reasons"]["qps"]["types"], ["decrease"])

    def test_missing_zero_baseline_not_measured_zero(self):
        self.engine.ingest(frame(100, cpu=None, qps=0), 100)
        self.engine.ingest(frame(105, cpu=None, qps=0), 105)
        self.assertIsNone(self.engine.begin("a", 105))

    def test_cooldown_starts_at_begin_and_other_metric_survives(self):
        self.seed()
        self.engine.ingest(frame(100, 55), 100)
        self.assertEqual(self.store.read("a")["cooldowns"], {})
        job = self.engine.begin("a", 110)
        self.assertIsNotNone(job)
        self.assertEqual(self.store.read("a")["cooldowns"]["cpu"], 3710)
        self.engine.ingest(frame(115, 80, 0), 115)
        self.assertIsNone(self.engine.begin("a", 116))
        self.engine.finish("a", 120, report={"ok": True})
        self.assertEqual(set(self.engine.begin("a", 121)["reasons"]), {"qps"})
        self.assertEqual(self.store.read("a")["cooldowns"]["cpu"], 3710)

    def test_server_scope(self):
        self.seed("a", "b")
        self.engine.ingest(frame(100, 55), 100)
        self.engine.begin("a", 100)
        self.engine.ingest(frame(101, 55, server="b"), 101)
        self.assertIsNotNone(self.engine.begin("b", 101))

    def test_sns_max_independent_and_five_minute_boundary(self):
        self.seed()
        self.assertEqual(len(self.engine.ingest(frame(100, 70), 100)), 1)
        self.engine.begin("a", 100)
        self.engine.finish("a", 101, report={})
        self.assertEqual(self.engine.ingest(frame(399, 90), 399), [])
        self.assertEqual(len(self.engine.ingest(frame(400, 90), 400)), 1)
        self.assertIsNone(self.engine.begin("a", 400))
        self.assertEqual(self.store.read("a")["cooldowns"]["cpu"], 3700)
        self.assertEqual(self.engine.ingest(frame(700, 20), 700), [])

    def test_duplicate_out_of_order_and_stale(self):
        self.seed()
        self.engine.ingest(frame(100), 100)
        self.engine.ingest(frame(100, 90), 100)
        self.assertIsNone(self.engine.begin("a", 100))
        # An unseen out-of-order sample within replay is deliberately recovered, not discarded.
        self.engine.ingest(frame(99, 90), 100)
        self.assertIsNotNone(self.engine.begin("a", 100))
        self.engine.finish("a", 101, report={})
        self.engine.ingest(frame(105, 90), 999)
        self.assertIsNone(self.engine.begin("a", 999))

    def test_late_summary_preserves_min_max_without_double_count(self):
        self.seed()
        self.engine.ingest(frame(100, 55), 100)
        self.engine.ingest(frame(110, 60), 110)
        self.engine.ingest(frame(105, 99), 111)
        self.engine.ingest(frame(105, 99), 112)
        job = self.engine.begin("a", 112)
        stats = job["stats"]["rule:cpu"]
        self.assertEqual((stats["first"], stats["last"], stats["max"], stats["count"]), (55, 60, 99, 3))
        self.assertNotIn("_recent", prompt_summary(job)["stats"]["rule:cpu"])
        self.assertEqual((job["start"], job["end"]), (100, 110))

    def test_full_interval_min_max_and_raw_ref(self):
        self.seed()
        self.engine.ingest(frame(100, 55), 100)
        self.engine.begin("a", 100)
        self.engine.ingest(frame(105, 99, 0), 105)
        self.engine.ingest(frame(110, 20, 1000), 110)
        self.engine.finish("a", 111, report={})
        job = self.engine.begin("a", 112)
        self.assertEqual(job["stats"]["rule:cpu"]["max"], 99)
        self.assertEqual(job["stats"]["rule:cpu"]["min"], 20)
        self.assertIn("unconfigured", job["stats"])
        self.assertEqual(job["raw_ref"]["end"], 110)
        self.assertGreater(prompt_summary(job, 1)["omitted_signal_count"], 0)

    def test_raw_reference_includes_slow_seed_and_left_boundary(self):
        self.seed()
        f = frame(100, 55)
        f["raw_ref"]["context_start"] = -200
        self.engine.ingest(f, 100)
        job = self.engine.begin("a", 100)
        raw = prompt_summary(job)["raw_ref"]
        self.assertEqual(raw["raw_query_promql"], '{instance="db-a"}[301s] @ 100.000')

    def test_normal_mode_does_not_self_perpetuate(self):
        self.seed()
        self.engine.ingest(frame(100, 55), 100)
        self.engine.begin("a", 100)
        self.engine.ingest(frame(105, 20), 105)
        self.engine.finish("a", 110, report={})
        self.assertIsNone(self.engine.begin("a", 110))
        self.assertIsNone(self.store.read("a")["pending"])

    def test_crash_recovery_blocks_unknown_analysis_and_keeps_cooldown(self):
        self.seed()
        self.engine.ingest(frame(100, 55), 100)
        job = self.engine.begin("a", 100)
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.recover(), ["a"])
        engine = Engine(self.store, self.targets, EMPTY, EMPTY)
        self.assertIsNone(engine.begin("a", 4000))
        self.assertEqual(self.store.read("a")["active"]["job_id"], job["job_id"])
        self.assertEqual(self.store.read("a")["cooldowns"]["cpu"], 3700)

    def test_failure_keeps_active_and_original_pending(self):
        self.seed()
        self.engine.ingest(frame(100, 55), 100)
        self.engine.begin("a", 100)
        self.engine.ingest(frame(105, 60, 0), 105)
        self.engine.finish("a", 110, error=RuntimeError("timeout"))
        state = self.store.read("a")
        self.assertTrue(state["blocked"])
        self.assertIsNotNone(state["active"])
        self.assertIsNotNone(state["pending"])
        self.assertIsNone(self.engine.begin("a", 4000))

    def test_deep_dive_overrides_exclusion_and_drains_after_expiry(self):
        exclusion = {"timezone": "UTC", "servers": [{"server_id": "a", "windows": [{"days": ["daily"], "start": "00:00", "end": "23:59"}]}]}
        deep = {"timezone": "UTC", "servers": [{"server_id": "a", "periods": [{"start": "1970-01-01T00:01:40", "end": "1970-01-01T00:02:00"}]}]}
        engine = Engine(self.store, self.targets, exclusion, deep)
        engine.ingest(frame(99, 90), 99)
        self.assertIsNone(engine.begin("a", 99))
        engine.ingest(frame(100, 1), 100)
        self.assertIsNotNone(engine.begin("a", 100))
        engine.ingest(frame(105, 2), 105)
        engine.finish("a", 110, report={})
        self.assertIsNotNone(engine.begin("a", 110))
        engine.finish("a", 111, report={})
        engine.ingest(frame(120, 90), 120)
        self.assertIsNone(engine.begin("a", 120))

    def test_invalid_baseline_sends_max_but_no_normal_llm_trigger(self):
        # 기준 데이터 없음(첫 샘플) -> 절대 임계치 90>=50 이어도 일반 트리거 없음.
        notices = self.engine.ingest(frame(100, 90), 100)
        self.assertEqual([n["kind"] for n in notices], ["max"])
        self.assertIsNone(self.engine.begin("a", 100))
        self.assertEqual(self.store.read("a")["cooldowns"], {})
        self.assertIsNone(self.store.read("a")["pending"])

    def test_zero_baseline_skips_only_that_metric(self):
        # cpu 기준값 0 -> cpu 판정 전체 skip, qps 는 자기 기준값으로 정상 감지.
        self.engine.ingest(frame(95, 0, 1000), 95)
        notices = self.engine.ingest(frame(100, 90, 0), 100)
        self.assertEqual([n["kind"] for n in notices], ["max"])
        job = self.engine.begin("a", 100)
        self.assertEqual(set(job["reasons"]), {"qps"})
        self.assertNotIn("cpu", self.store.read("a")["cooldowns"])

    def test_deep_dive_is_not_gated_by_missing_baseline(self):
        deep = {"timezone": "UTC", "servers": [{"server_id": "a", "periods": [
            {"start": "1970-01-01T00:01:00", "end": "1970-01-01T00:10:00"}]}]}
        engine = Engine(self.store, self.targets, EMPTY, deep)
        engine.ingest(frame(100, 90), 100)
        job = engine.begin("a", 100)
        self.assertTrue(job["deep"])
        self.assertEqual(job["reasons"], {})

    def test_invalid_values_are_never_imputed(self):
        self.engine.ingest(frame(95, 55, 1000), 95)
        self.engine.ingest(frame(100, float("nan"), None), 100)
        self.assertIsNone(self.engine.begin("a", 100))
        self.assertEqual(self.store.read("a")["history"][hk("qps")], [[95, 1000]])
        self.assertEqual(self.store.read("a")["history"][hk("cpu")], [[95, 55]])

    def test_report_semantic_dedup(self):
        self.assertTrue(self.engine.report_changed("a", "same"))
        self.engine.mark_report_notified("a", "same")
        self.assertFalse(self.engine.report_changed("a", "same"))
        self.assertTrue(self.engine.report_changed("a", "new"))
        self.assertIsNone(parse_findings("not JSON"))
        self.assertEqual(parse_findings('{"findings":[]}'), [])
        self.assertIsNone(parse_findings('{"findings":[{}]}'))


if __name__ == "__main__":
    unittest.main()
