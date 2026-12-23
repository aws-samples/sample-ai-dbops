"""engine_daily: daily.engine_schedules 읽기/변경안. 임시 레포 사본만 쓰고 원격 호출은 없다."""
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import collection as C  # noqa: E402
from dbops_console import engine_daily as E  # noqa: E402

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="engine-daily-"))
        for rel in (C.CONFIG_REL, "scripts/lib/dbops_daily/config.py"):
            dst = self.tmp / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / rel, dst)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def text(self):
        return (self.tmp / C.CONFIG_REL).read_text(encoding="utf-8")

    def save(self, changes):
        for change in changes:
            (self.tmp / change["path"]).write_text(change["after_text"], encoding="utf-8", newline="")


class TestRead(Base):
    def test_all_engines_inherit_common_by_default(self):
        state = E.read(self.tmp, now=NOW)
        self.assertEqual(set(state["engines"]), {"mysql", "postgresql", "sqlserver", "oracle", "redis"})
        common = state["common"]
        for item in state["engines"].values():
            self.assertTrue(item["supported"] and item["shared_enabled"])
            self.assertEqual((item["time"], item["timezone"]), (common["time"], common["timezone"]))
            self.assertEqual(item["inherited"], {"time": True, "timezone": True})
            self.assertEqual(item["override"], {})
            self.assertEqual(item["enabled"], common["enabled"])
        self.assertEqual(state["engines"]["mysql"]["cron"], {"schedule": "0 3 * * *", "timeZone": "Asia/Seoul"})
        self.assertEqual(state["engines"]["mysql"]["next_scheduled_utc"], "2026-11-11T18:00:00+00:00")


class TestChanges(Base):
    def test_set_partial_override_then_remove(self):
        before = self.text()
        changes = E.build_changes(self.tmp, "postgresql", {"time": "13:00"})
        self.assertEqual(len(changes), 1)
        after = changes[0]["after_text"]
        self.assertIn('  engine_schedules:\n    postgresql:\n      time: "13:00"\n', after)
        inserted = {"  engine_schedules:", "    postgresql:", '      time: "13:00"'}
        self.assertEqual([r for r in after.split("\n") if r not in inserted], before.split("\n"))
        self.save(changes)
        item = E.read(self.tmp, now=NOW)["engines"]["postgresql"]
        self.assertEqual((item["time"], item["timezone"]), ("13:00", "Asia/Seoul"))
        self.assertEqual(item["inherited"], {"time": False, "timezone": True})
        self.assertEqual(item["cron"]["schedule"], "0 13 * * *")
        self.save(E.build_changes(self.tmp, "mysql", {"timezone": "UTC"}))
        self.assertEqual(E.read(self.tmp)["engines"]["postgresql"]["override"], {"time": "13:00"})
        self.save(E.build_changes(self.tmp, "postgresql", {"time": None}))
        self.save(E.build_changes(self.tmp, "mysql", {"timezone": None}))
        self.assertEqual(self.text(), before)

    def test_no_change_and_rejections(self):
        self.assertEqual(E.build_changes(self.tmp, "mysql", {}), [])
        for engine, payload in (("mongodb", {"time": "01:00"}), ("mysql", {"enabled": True}),
                                ("mysql", {"time": "24:00"}), ("mysql", {"timezone": "Nowhere/City"}),
                                ("mysql", {"time": 100}), ("mysql", {"cron": "* * * * *"}), ("mysql", [])):
            with self.subTest(engine=engine, payload=payload), self.assertRaises(C.ConfigError):
                E.build_changes(self.tmp, engine, payload)
        self.assertEqual(E.read(self.tmp)["engines"]["mysql"]["override"], {})

    def test_common_daily_rewrite_keeps_engine_override(self):
        self.save(E.build_changes(self.tmp, "oracle", {"time": "05:15", "timezone": "UTC"}))
        self.save(C.build_changes(self.tmp, {"daily": {"time": "02:00"}}))
        state = E.read(self.tmp, now=NOW)
        self.assertEqual(state["engines"]["oracle"]["time"], "05:15")
        self.assertEqual(state["engines"]["mysql"]["time"], "02:00")

    def test_plan_reports_before_after_without_writing(self):
        before = self.text()
        result = E.plan(self.tmp, "sqlserver", {"time": "23:45", "timezone": "UTC"}, now=NOW)
        self.assertEqual(self.text(), before)
        self.assertEqual(result["before"]["cron"], {"schedule": "0 3 * * *", "timeZone": "Asia/Seoul"})
        self.assertEqual(result["after"]["cron"], {"schedule": "45 23 * * *", "timeZone": "UTC"})
        self.assertEqual(result["after"]["next_scheduled_utc"], "2026-11-11T23:45:00+00:00")
        self.assertTrue(result["requires_redeploy"])
        self.assertEqual(len(result["changes"]), 1)

    def test_rewrite_on_text_for_environment_work_buffer(self):
        text = self.text()
        out = E.rewrite(self.tmp, text, "redis", {"time": "06:00"})
        parsed = C.safe_yaml(out, C.CONFIG_REL)
        self.assertEqual(parsed["daily"]["engine_schedules"], {"redis": {"time": "06:00"}})
        self.assertEqual(E.rewrite(self.tmp, out, "redis", {"time": "06:00"}), out)


if __name__ == "__main__":
    unittest.main()
