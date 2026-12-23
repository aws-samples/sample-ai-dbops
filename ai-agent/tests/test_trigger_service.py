"""End-to-end offline simulation: AMP frames -> durable policy -> worker -> report/SNS."""
import copy
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, MagicMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trigger.service import Service
from trigger.store import Store
from trigger.admin import reconcile
from trigger.config import load
from trigger.engine import history_key, metric_revision
from test_trigger_engine import TARGET, EMPTY, frame, SEED_T, SEED_CPU


# A metric without a valid comparison baseline no longer triggers normal analysis
# at all (absolute included), so flows that assert an absolute trigger collect one
# explicit seed sample first. The seed itself is below min/absolute/max.
def seeded(*frames):
    return [frame(SEED_T, SEED_CPU)] + list(frames)


class Source:
    def __init__(self):
        self.frames = []
        self.error = None
    def collect(self, target, after, now):
        if self.error:
            raise self.error
        return [f for f in self.frames if f["server_id"] == target["server_id"] and after < f["timestamp"] <= now]


class Runtime:
    def __init__(self):
        self.calls = []
        self.notices = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.block = False
        self.fail = False
        self.notify_fail = False
        self.fingerprint = "same"
    def analyze(self, target, summary):
        self.calls.append((target, summary))
        self.started.set()
        if self.block and not self.release.wait(5):
            raise RuntimeError("test synchronization deadline")
        if self.fail:
            raise RuntimeError("transport outcome unknown")
        return {"job_id": summary["job_id"], "fingerprint": self.fingerprint,
                "findings": [{"issue_key": "cpu", "severity": "warning", "recommendation": "inspect"}]}
    def notify(self, notice):
        if self.notify_fail:
            raise RuntimeError("SNS unavailable")
        self.notices.append(notice)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name)/"test.db")
        self.source, self.runtime = Source(), Runtime()
        self.now = 130
        self.cfg = {"targets": [copy.deepcopy(TARGET)], "max_workers": 2, "max_prompt_signals": 100,
                    "ingestion_delay_seconds": 30, "backlog_seconds": 300}
        self.service = Service(self.cfg, EMPTY, EMPTY, self.store, self.source, self.runtime, clock=lambda:self.now)
    def tearDown(self):
        self.runtime.release.set()
        self.service.close()
        self.store.close()
        self.tmp.cleanup()
    def drain(self):
        for future in list(self.service.running.values()):
            future.result(timeout=5)

    def test_normal_full_flow_with_max_and_no_unconditional_llm(self):
        self.source.frames = seeded(frame(100, 80))
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM reports WHERE status='complete'").fetchone()[0], 1)
        self.service.drain_outbox("a")
        self.assertCountEqual([x["kind"] for x in self.runtime.notices], ["max", "analysis_changed"])
        self.now = 135
        self.source.frames.append(frame(105, 90))
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(len([n for n in self.runtime.notices if n["kind"]=="max"]), 1)

    def test_slow_analysis_retains_new_issue_no_overlap(self):
        self.runtime.block = True
        self.source.frames = seeded(frame(100, 55))
        self.service.tick()
        self.assertTrue(self.runtime.started.wait(5))
        self.now = 135
        self.source.frames.append(frame(105, 99, 0))
        self.service.tick()
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertIn("qps", self.store.read("a")["pending"]["reasons"])
        self.runtime.release.set(); self.drain()
        self.now = 140
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 2)
        self.assertEqual(set(self.runtime.calls[1][1]["reasons"]), {"qps"})

    def test_model_failure_blocks_not_retriggered_even_after_cooldown(self):
        self.runtime.fail = True
        self.source.frames = seeded(frame(100, 55))
        self.service.tick(); self.drain()
        self.assertTrue(self.store.read("a")["blocked"])
        self.now = 4000
        self.source.frames.append(frame(3970, 90))
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)
        job = self.store.read("a")["active"]["job_id"]
        with self.assertRaises(ValueError):
            reconcile(self.store, "a", job, False)
        with self.assertRaises(ValueError):
            reconcile(self.store, "a", "wrong", True)
        reconcile(self.store, "a", job, True)
        self.assertFalse(self.store.read("a")["blocked"])
        self.assertEqual(self.store.read("a")["cooldowns"]["cpu"], 3730)

    def test_amp_failure_does_not_advance_cursor_or_invoke(self):
        self.source.error = RuntimeError("AMP down")
        self.service.tick(); self.drain()
        self.assertIsNone(self.store.read("a")["cursor"])
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.runtime.notices[0]["kind"], "collection_failed")

    def test_notification_failure_keeps_report_without_duplicate_llm(self):
        self.runtime.notify_fail = True
        self.source.frames = seeded(frame(100, 80))
        self.service.tick(); self.drain()
        self.assertIsNone(self.store.read("a")["report_fingerprint"])
        self.assertFalse(self.store.read("a")["blocked"])
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertGreater(self.store.db.execute("SELECT count(*) FROM notices WHERE status='failed'").fetchone()[0], 0)

    def test_failed_sns_retries_without_another_llm(self):
        self.runtime.notify_fail = True
        self.source.frames = seeded(frame(100, 55))
        self.service.tick(); self.drain()
        self.assertIsNotNone(self.store.read("a").get("report_notice"))
        self.runtime.notify_fail = False
        self.now = 431
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(len([n for n in self.runtime.notices if n["kind"] == "analysis_changed"]), 1)
        self.assertIsNone(self.store.read("a").get("report_notice"))

    def test_duplicate_delivery_is_not_new_analysis(self):
        self.source.frames = seeded(frame(100, 55), frame(100, 55))
        self.service.tick(); self.drain()
        self.now = 135
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)

    def test_low_journal_space_pauses_without_deleting_state(self):
        self.source.frames = [frame(100, 55)]
        with patch("trigger.service.shutil.disk_usage") as usage:
            usage.return_value.free = 1
            self.service.tick(); self.drain()
        self.assertEqual(self.runtime.calls, [])
        self.assertIsNone(self.store.read("a")["cursor"])
        self.assertEqual(self.runtime.notices[0]["kind"], "state_capacity")

    def test_exclusion_suppresses_operational_notices_too(self):
        self.service.engine.exclusions = {"timezone":"UTC","servers":[{"server_id":"a","windows":[{"days":["daily"],"start":"00:00","end":"23:59"}]}]}
        self.source.error = RuntimeError("maintenance")
        self.service.tick(); self.drain()
        self.assertEqual(self.runtime.notices, [])
        self.assertEqual(self.runtime.calls, [])

    def test_late_arrival_behind_cursor_is_recovered_once(self):
        self.service.tick(); self.drain()
        self.assertEqual(self.store.read("a")["cursor"], 100)
        self.now = 140
        self.source.frames = [frame(SEED_T, SEED_CPU), frame(99, 55)]
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertTrue(any(n["kind"] == "late_data" for n in self.runtime.notices))
        self.now = 145
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)

    def test_real_amp_adapter_through_service_and_notification(self):
        from trigger.amp import AmpSource
        from test_trigger_amp import FakeAmp, FakeSession, WS, REGION, vector
        cpu = 'cpu{instance="db-a"}'
        stamp = 'timestamp(cpu{instance="db-a"})'
        # Two raw samples: the first only establishes the comparison baseline.
        backend = FakeAmp(series=[({"__name__":"cpu", "instance":"db-a"}, [(95, 45), (100, 80)])],
                          handlers={cpu: lambda t: vector(45 if t < 100 else 80, at=t),
                                    stamp: lambda t: vector(95 if t < 100 else 100, at=t)})
        target = self.cfg["targets"][0]
        target["context_selector"] = '{instance="db-a"}'
        target["metrics"] = [{"id":"cpu", "query":cpu, "timestamp_query":stamp,
                              "max_age_seconds":120, "rule":{"min":10, "absolute":50, "max":70}}]
        self.service.source = AmpSource(WS, REGION, session=FakeSession(backend))
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)
        self.service.drain_outbox("a")
        self.assertCountEqual([n["kind"] for n in self.runtime.notices], ["max", "analysis_changed"])
        summary = self.runtime.calls[0][1]
        self.assertEqual(summary["stats"]["rule:cpu"]["average"], 80)
        self.assertIn(' @ 100.000', summary["raw_ref"]["raw_query_promql"])
        self.now = 135
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)

    def test_missing_baseline_notifies_max_without_any_llm_call(self):
        # 기준 데이터 없음(cpu 첫 샘플) -> 절대 90>=50 이어도 일반 트리거/쿨다운 없음.
        self.source.frames = [frame(100, 90)]
        self.service.tick(); self.drain()
        self.assertEqual(self.runtime.calls, [])
        self.service.drain_outbox("a")
        self.assertEqual([n["kind"] for n in self.runtime.notices], ["max"])
        self.assertEqual(self.store.read("a")["cooldowns"], {})

    def test_zero_baseline_skips_one_metric_not_the_whole_server(self):
        # cpu 기준값 0 -> cpu 판정 전체 skip. 같은 묶음의 qps 는 정상 감지되고
        # cpu 의 max 경보는 독립적으로 발송된다.
        self.source.frames = [frame(95, 0, 1000), frame(100, 90, 0)]
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(set(self.runtime.calls[0][1]["reasons"]), {"qps"})
        self.service.drain_outbox("a")
        self.assertCountEqual([n["kind"] for n in self.runtime.notices], ["max", "analysis_changed"])
        self.assertNotIn("cpu", self.store.read("a")["cooldowns"])

    def test_deep_dive_runs_without_any_baseline(self):
        self.service.engine.deep_dive = {"timezone":"UTC","servers":[{"server_id":"a","periods":[
            {"start":"1970-01-01T00:01:00","end":"1970-01-01T00:10:00"}]}]}
        self.source.frames = [frame(100, 30)]
        self.service.tick(); self.drain()
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(self.runtime.calls[0][1]["reasons"], {})

    def test_missing_and_non_finite_values_are_not_imputed(self):
        self.source.frames = [frame(95, 45, 1000), frame(100, None, float("nan"))]
        self.service.tick(); self.drain()
        self.assertEqual(self.runtime.calls, [])
        metric = next(m for m in TARGET["metrics"] if m["id"] == "cpu")
        key = history_key(metric_revision(TARGET.get("db_identifier"), metric), "cpu")
        self.assertEqual(self.store.read("a")["history"][key], [[95, 45]])

    def test_empty_collection_is_not_deep_dive_trigger(self):
        self.service.engine.deep_dive = {"timezone":"UTC","servers":[{"server_id":"a","periods":[{"start":"1970-01-01T00:00:00","end":"1970-01-02T00:00:00"}]}]}
        self.service.tick(); self.drain()
        self.assertEqual(self.runtime.calls, [])


class ConfigTests(unittest.TestCase):
    def test_repository_templates_validate_disabled(self):
        config = Path(__file__).resolve().parents[1]/"config"
        cfg, ex, dd = load(config)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["targets"], [])
    def test_no_enabled_config_without_targets(self):
        import yaml
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for name,doc in [("ai-trigger-rules.yaml",{"version":1,"enabled":True,"targets":[]}),
                              ("ai-analysis-exclusions.yaml",EMPTY),("ai-deep-dive.yaml",EMPTY)]:
                (root/name).write_text(yaml.safe_dump(doc),encoding="utf-8")
            with self.assertRaises(ValueError):load(root)


class LegacyGuardTests(unittest.TestCase):
    def test_all_legacy_sources_blocked_before_model_or_context(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"lambda"))
        with patch("boto3.client",return_value=MagicMock()), patch.dict(os.environ,{"AI_TRIGGER_POLICY_REQUIRED":"true","AWS_DEFAULT_REGION":"us-east-1"}):
            import invoke_harness
            with patch.object(invoke_harness.ac,"load_model_config",side_effect=AssertionError("must not load")):
                for event in ({"source":"eventbridge_schedule"},{"detail":{"alarmName":"aiops-cpu"}},
                              {"Records":[{}]},{"t1_approved":True}):
                    self.assertIn("Tier 1",invoke_harness.lambda_handler(event,None)["body"])


if __name__ == "__main__":
    unittest.main()


class ReloadStepTests(IntegrationTests):
    """저장 직후 재시작 중 구 프로세스의 통지(5번 결함): 유효한 변경은 config_invalid 가 아니다."""
    def kinds(self):
        return [n["kind"] for n in self.runtime.notices]

    def test_valid_rule_change_pauses_without_config_invalid_sns(self):
        import trigger.service as svc
        changed = dict(self.cfg, targets=[dict(copy.deepcopy(TARGET), db_identifier="other")])
        with patch.object(svc, "load", return_value=(changed, EMPTY, EMPTY)):
            proceed, since = svc.reload_step("x", self.cfg, self.service, None, 1000.0)
            self.assertFalse(proceed)
            self.assertEqual(since, 1000.0)
            self.assertEqual(self.kinds(), [])
            # 유예 안에서는 계속 통지 없음, 이미 대기 시작 시각이 유지된다
            proceed, since = svc.reload_step("x", self.cfg, self.service, since, 1000.0 + svc.RESTART_GRACE_SECONDS - 1)
            self.assertEqual((proceed, since, self.kinds()), (False, 1000.0, []))

    def test_unrestarted_change_is_reported_once_with_its_own_kind_after_grace(self):
        import trigger.service as svc
        changed = dict(self.cfg, targets=[dict(copy.deepcopy(TARGET), db_identifier="other")])
        self.now = 5000
        with patch.object(svc, "load", return_value=(changed, EMPTY, EMPTY)):
            svc.reload_step("x", self.cfg, self.service, 1000.0, 1000.0 + svc.RESTART_GRACE_SECONDS)
            svc.reload_step("x", self.cfg, self.service, 1000.0, 1000.0 + svc.RESTART_GRACE_SECONDS + 5)
        self.assertEqual(self.kinds(), ["config_restart_required"])

    def test_invalid_config_still_reports_config_invalid(self):
        import trigger.service as svc
        self.now = 5000
        with patch.object(svc, "load", side_effect=ValueError("bad yaml")):
            proceed, _ = svc.reload_step("x", self.cfg, self.service, None, 5000.0)
        self.assertFalse(proceed)
        self.assertEqual(self.kinds(), ["config_invalid"])

    def test_unchanged_rules_update_schedules_and_proceed(self):
        import trigger.service as svc
        ex = {"windows": []}
        with patch.object(svc, "load", return_value=(self.cfg, ex, ex)):
            proceed, since = svc.reload_step("x", self.cfg, self.service, 77.0, 1.0)
        self.assertEqual((proceed, since), (True, None))
        self.assertIs(self.service.engine.exclusions, ex)
