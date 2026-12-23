"""[S-08] late_data 알림 억제 간격(late_data_notice_seconds)과 억제 누적 카운트. 오프라인."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest
import yaml
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trigger.config import load
from trigger.engine import Engine
from trigger.store import Store

EMPTY = {"timezone": "UTC", "servers": []}
TARGET = {"server_id": "a", "db_identifier": "db-a", "metrics": [
    {"id": "cpu", "max_age_seconds": 120, "rule": {"min": 10, "absolute": 50, "increase_percent": 30, "max": 70}}]}
ACCOUNT = "1" * 12
SID = f"{ACCOUNT}/ap-northeast-2/db-a"


def frame(t, cpu=30):
    return {"server_id": "a", "timestamp": t, "values": {"cpu": cpu}, "observed_at": {"cpu": t},
            "context": {}, "raw_ref": {"selector": '{instance="db-a"}', "start": t - 5, "end": t}}


def write_cfg(directory, **extra):
    cfg = {"version": 1, "enabled": False, "targets": [{
        "server_id": SID, "db_identifier": "db-a", "context_selector": '{instance="db-a"}',
        "metrics": [{"id": "cpu", "query": "q", "timestamp_query": "t", "max_age_seconds": 120,
                     "rule": {"min": 10, "absolute": 50, "cooldown_seconds": 3600}}]}]}
    cfg.update(extra)
    sched = {"timezone": "UTC", "servers": []}
    for name, doc in (("ai-trigger-rules.yaml", cfg), ("ai-analysis-exclusions.yaml", sched), ("ai-deep-dive.yaml", sched)):
        (Path(directory) / name).write_text(yaml.safe_dump(doc), encoding="utf-8")


class LateDataEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "state.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def engine(self, **kw):
        return Engine(self.store, [copy.deepcopy(TARGET)], EMPTY, EMPTY, **kw)

    def late(self, engine, t, now):
        return [n for n in engine.ingest(frame(t, 20 + t % 7), now) if n["kind"] == "late_data"]

    def test_default_suppresses_for_1800_seconds(self):
        e = self.engine()
        e.ingest(frame(1000), 1000)
        self.assertEqual(len(self.late(e, 950, 1000)), 1)
        self.assertEqual(self.late(e, 951, 1000 + 300), [])      # 300초 뒤에도 억제(이전 동작은 발송)
        self.assertEqual(self.late(e, 952, 1000 + 1799), [])
        out = self.late(e, 953, 1000 + 1800)
        self.assertEqual(len(out), 1)

    def test_suppressed_count_reported_and_reset(self):
        e = self.engine()
        e.ingest(frame(1000), 1000)
        first = self.late(e, 950, 1000)
        self.assertEqual(first[0]["suppressed_count"], 0)
        self.late(e, 951, 1100)
        self.late(e, 952, 1200)
        self.assertEqual(self.store.read("a")["late_data_suppressed"], 2)
        second = self.late(e, 953, 2800)
        self.assertEqual(second[0]["suppressed_count"], 2)
        self.assertEqual(self.store.read("a")["late_data_suppressed"], 0)

    def test_custom_interval_and_floor(self):
        e = self.engine(late_data_notice_seconds=600)
        e.ingest(frame(1000), 1000)
        self.assertEqual(len(self.late(e, 950, 1000)), 1)
        self.assertEqual(self.late(e, 951, 1599), [])
        self.assertEqual(len(self.late(e, 952, 1600)), 1)
        self.assertEqual(self.engine(late_data_notice_seconds=86400).late_data_notice_seconds, 86400)
        for bad in (1, 299, 86401, True, 1800.0, "1800", None):    # 직접 생성도 config 와 같은 범위만 허용
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.engine(late_data_notice_seconds=bad)


class LateDataConfigTests(unittest.TestCase):
    def check(self, **extra):
        with tempfile.TemporaryDirectory() as d:
            write_cfg(d, **extra)
            return load(d)[0]

    def test_default_1800_and_bounds(self):
        self.assertEqual(self.check()["late_data_notice_seconds"], 1800)
        self.assertEqual(self.check(late_data_notice_seconds=300)["late_data_notice_seconds"], 300)
        self.assertEqual(self.check(late_data_notice_seconds=86400)["late_data_notice_seconds"], 86400)
        for bad in (299, 0, -1, 86401, True, "1800", 1800.5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.check(late_data_notice_seconds=bad)

    def test_server_id_validation_not_relaxed(self):
        for bad in ("a", f"{ACCOUNT}/ap-northeast-2", f"{ACCOUNT[:5]}/ap-northeast-2/db-a"):
            with tempfile.TemporaryDirectory() as d:
                write_cfg(d)
                p = Path(d) / "ai-trigger-rules.yaml"
                doc = yaml.safe_load(p.read_text(encoding="utf-8"))
                doc["targets"][0]["server_id"] = bad
                p.write_text(yaml.safe_dump(doc), encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad):
                    load(d)

    def test_service_passes_config_value_to_engine(self):
        from trigger.service import Service
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "state.db")
            try:
                base = {"targets": [copy.deepcopy(TARGET)], "max_workers": 1}
                self.assertEqual(Service(dict(base, late_data_notice_seconds=900), EMPTY, EMPTY, store, None, None)
                                 .engine.late_data_notice_seconds, 900)
                self.assertEqual(Service(base, EMPTY, EMPTY, store, None, None).engine.late_data_notice_seconds, 1800)
            finally:
                store.close()

    def test_shipped_yaml_documents_key(self):
        text = (Path(__file__).resolve().parents[1] / "config" / "ai-trigger-rules.yaml").read_text(encoding="utf-8")
        self.assertIn("late_data_notice_seconds: 1800", text)


if __name__ == "__main__":
    unittest.main()
