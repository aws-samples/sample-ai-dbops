"""Deterministic policy tests: contract validation, per-scope comparison, redaction, schedule, retention."""
from datetime import date, datetime, timezone
from pathlib import Path
import re
import sys
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daily import engine

SEOUL = ZoneInfo("Asia/Seoul")
SERVER = {"server_id": "acct/region/db-1", "db_identifier": "db-1", "engine": "mysql",
          "run_at": "02:30", "timezone": "Asia/Seoul"}


def snapshot(parameters=None, objects=None, coverage=None, errors=None, captured="2026-10-18T17:30:00+00:00"):
    objects = objects if objects is not None else {}
    scopes = {entry["scope"] for entry in objects.values() if isinstance(entry, dict) and "scope" in entry}
    base = {"parameters": {"complete": True}}
    base.update({scope: {"complete": True} for scope in scopes})
    return {"schema_version": 1, "engine": "mysql", "captured_at": captured,
            "parameters": parameters if parameters is not None else {},
            "objects": objects, "coverage": coverage if coverage is not None else base,
            "errors": errors or []}


def redactor():
    return engine.Redactor([re.compile(r"(?i)pass(word|wd)?"), re.compile(r"(?i)secret")],
                           [re.compile(r"(?i)password_history_length")], 256)


class SnapshotContractTests(unittest.TestCase):
    def test_accepts_contract(self):
        normalized = engine.validate_snapshot(snapshot({"max_connections": 500}), "mysql")
        self.assertEqual(normalized["captured_at"], "2026-10-18T17:30:00+00:00")

    def test_rejects_wrong_engine_version_and_shape(self):
        cases = [
            (dict(snapshot(), schema_version=2), "mysql"),
            (dict(snapshot(), engine="postgresql"), "mysql"),
            (dict(snapshot(), captured_at="2026-10-18 17:30:00"), "mysql"),
            (dict(snapshot(), errors=[{"a": 1}]), "mysql"),
            (dict(snapshot(), extra=1), "mysql"),
            (dict(snapshot({"x": float("nan")})), "mysql"),
            (dict(snapshot(), parameters=[]), "mysql"),
        ]
        for payload, target in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(engine.SnapshotError):
                    engine.validate_snapshot(payload, target)

    def test_object_scope_is_mandatory_and_cannot_shadow_parameters(self):
        with self.assertRaises(engine.SnapshotError):
            engine.validate_snapshot(snapshot(objects={"app.t1": {"ddl": "x"}}), "mysql")
        with self.assertRaises(engine.SnapshotError):
            engine.validate_snapshot(snapshot(objects={"app.t1": {"scope": "parameters"}}), "mysql")

    def test_collector_scope_format_is_accepted_and_control_chars_are_not(self):
        payload = snapshot(objects={"app.t1": {"scope": "database=app db", "ddl": "x"},
                                    "HR.EMP": {"scope": "schema=HR", "ddl": "y"},
                                    "ix1": {"scope": "instance", "ddl": "z"}})
        normalized = engine.validate_snapshot(payload, "mysql")
        self.assertEqual(engine.complete_scopes(normalized),
                         ["database=app db", "instance", "parameters", "schema=HR"])
        with self.assertRaises(engine.SnapshotError):
            engine.validate_snapshot(snapshot(objects={"app.t1": {"scope": "db\nname"}}), "mysql")
        with self.assertRaises(engine.SnapshotError):
            engine.validate_snapshot(snapshot(objects={"app.t1": {"scope": " leading"}}), "mysql")

    def test_missing_coverage_scope_is_an_error_not_an_empty_result(self):
        payload = snapshot(objects={"app.t1": {"scope": "tables", "ddl": "x"}},
                           coverage={"parameters": {"complete": True}})
        with self.assertRaises(engine.SnapshotError) as caught:
            engine.validate_snapshot(payload, "mysql")
        self.assertIn("tables", str(caught.exception))

    def test_incomplete_scope_needs_string_error_only(self):
        payload = snapshot(coverage={"parameters": {"complete": False, "error": "permission_denied"}})
        normalized = engine.validate_snapshot(payload, "mysql")
        self.assertEqual(engine.incomplete_scopes(normalized), ["parameters"])
        self.assertEqual(engine.complete_scopes(normalized), [])
        with self.assertRaises(engine.SnapshotError):
            engine.validate_snapshot(snapshot(coverage={"parameters": {"complete": False, "other": 1}}), "mysql")


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.redactor = redactor()

    def validated(self, **kwargs):
        return engine.validate_snapshot(snapshot(**kwargs), "mysql")

    def test_first_capture_has_no_baseline(self):
        result = engine.compare(self.validated(parameters={"a": 1}), {}, self.redactor)
        self.assertFalse(result["changed"])
        self.assertEqual(result["compared"], [])
        self.assertEqual(result["skipped"], [{"scope": "parameters", "reason": "no_baseline"}])

    def test_parameter_change_reports_previous_and_current_with_baseline_date(self):
        previous = self.validated(parameters={"max_connections": 100, "gone": "x"})
        current = self.validated(parameters={"max_connections": 200, "added": "y"})
        result = engine.compare(current, {"parameters": {"date": "2026-10-17", "snapshot": previous}}, self.redactor)
        section = result["scopes"]["parameters"]
        self.assertTrue(result["changed"])
        self.assertEqual(section["baseline_date"], "2026-10-17")
        self.assertEqual(section["changed"], [{"name": "max_connections", "previous": 100, "current": 200}])
        self.assertEqual([item["name"] for item in section["added"]], ["added"])
        self.assertEqual([item["name"] for item in section["removed"]], ["gone"])
        self.assertEqual(result["compared"], [{"scope": "parameters", "baseline_date": "2026-10-17"}])

    def test_object_added_removed_and_definition_change(self):
        previous = self.validated(objects={"app.t1": {"scope": "tables", "ddl": "a"},
                                           "app.t2": {"scope": "tables", "ddl": "b"}})
        current = self.validated(objects={"app.t1": {"scope": "tables", "ddl": "a2"},
                                          "app.t3": {"scope": "tables", "ddl": "c"}})
        result = engine.compare(current, {"parameters": {"date": "2026-10-17", "snapshot": previous},
                                          "tables": {"date": "2026-10-17", "snapshot": previous}}, self.redactor)
        tables = result["scopes"]["tables"]
        self.assertEqual([item["name"] for item in tables["changed"]], ["app.t1"])
        self.assertEqual([item["name"] for item in tables["added"]], ["app.t3"])
        self.assertEqual([item["name"] for item in tables["removed"]], ["app.t2"])

    def test_incomplete_current_scope_never_reports_deletions(self):
        previous = self.validated(objects={"app.t1": {"scope": "tables", "ddl": "a"}})
        current = engine.validate_snapshot(
            snapshot(objects={}, coverage={"parameters": {"complete": True},
                                           "tables": {"complete": False, "error": "permission_denied"}}), "mysql")
        result = engine.compare(current, {"tables": {"date": "2026-10-17", "snapshot": previous}}, self.redactor)
        self.assertNotIn("tables", result["scopes"])
        self.assertIn({"scope": "tables", "reason": "incomplete_current", "error": "permission_denied"},
                      result["skipped"])
        self.assertFalse(result["changed"])

    def test_incomplete_baseline_scope_is_skipped(self):
        previous = engine.validate_snapshot(
            snapshot(coverage={"parameters": {"complete": False, "error": "timeout after 60s"}}), "mysql")
        current = self.validated(parameters={"a": 1})
        result = engine.compare(current, {"parameters": {"date": "2026-10-17", "snapshot": previous}}, self.redactor)
        self.assertEqual(result["skipped"],
                         [{"scope": "parameters", "reason": "incomplete_baseline", "baseline_date": "2026-10-17"}])

    def test_scopes_may_use_different_baseline_dates(self):
        params_baseline = self.validated(parameters={"a": 1})
        tables_baseline = self.validated(objects={"app.t1": {"scope": "tables", "ddl": "a"}})
        current = self.validated(parameters={"a": 2}, objects={"app.t1": {"scope": "tables", "ddl": "a"}})
        result = engine.compare(current, {"parameters": {"date": "2026-10-17", "snapshot": params_baseline},
                                          "tables": {"date": "2026-10-12", "snapshot": tables_baseline}},
                                self.redactor)
        self.assertEqual(result["scopes"]["parameters"]["baseline_date"], "2026-10-17")
        self.assertEqual(result["scopes"]["tables"]["baseline_date"], "2026-10-12")
        self.assertFalse(result["scopes"]["tables"]["has_changes"])

    def test_change_lists_are_bounded_with_omitted_count(self):
        previous = self.validated(parameters={f"p{i}": i for i in range(10)})
        current = self.validated(parameters={f"p{i}": i + 1 for i in range(10)})
        result = engine.compare(current, {"parameters": {"date": "2026-10-17", "snapshot": previous}},
                                self.redactor, limit=3)
        section = result["scopes"]["parameters"]
        self.assertEqual(len(section["changed"]), 3)
        self.assertEqual(section["omitted_count"], 7)
        self.assertTrue(section["changed"][0]["name"] < section["changed"][1]["name"])


class RedactionTests(unittest.TestCase):
    def test_sensitive_names_are_masked_and_allowlist_overrides(self):
        red = redactor()
        self.assertEqual(red.value("master_password", "hunter2"), engine.REDACTED)
        self.assertEqual(red.value("innodb_secret_key", "abc"), engine.REDACTED)
        self.assertEqual(red.value("password_history_length", 5), 5)
        self.assertEqual(red.value("max_connections", 500), 500)

    def test_embedded_credentials_in_definitions_are_scrubbed(self):
        red = redactor()
        entry = red.entry({"scope": "links", "ddl": "CREATE DATABASE LINK l CONNECT TO app IDENTIFIED BY s3cr3t"})
        self.assertNotIn("s3cr3t", entry["ddl"])
        self.assertIn(engine.REDACTED, entry["ddl"])
        self.assertNotIn("p@ss", red.value("source", "mysql://user:p@ss@host:3306/db"))

    def test_long_values_are_truncated(self):
        red = engine.Redactor([], [], 32)
        self.assertLessEqual(len(red.value("ddl", "x" * 500)), 36)


class SanitizeTests(unittest.TestCase):
    def test_classifies_without_leaking(self):
        detail = engine.classify_error(TimeoutError("read timed out after 60s"))
        self.assertEqual(detail["class"], "timeout")
        detail = engine.classify_error(RuntimeError("Access denied for user 'app' password=hunter2"))
        self.assertEqual(detail["class"], "auth_failed")
        self.assertNotIn("hunter2", detail["detail"])
        self.assertEqual(engine.classify_error(RuntimeError("weird"))["class"], "unknown")

    def test_truncates(self):
        self.assertLessEqual(len(engine.sanitize_text("a" * 5000)), 243)


class ScheduleTests(unittest.TestCase):
    @staticmethod
    def epoch(text, zone=SEOUL):
        return datetime.fromisoformat(text).replace(tzinfo=zone).timestamp()

    def test_not_due_before_local_run_time(self):
        self.assertIsNone(engine.due_target_date(SERVER, self.epoch("2026-10-18T02:29:59"), SEOUL))

    def test_due_at_and_after_local_run_time_same_day_only(self):
        self.assertEqual(engine.due_target_date(SERVER, self.epoch("2026-10-18T02:30:00"), SEOUL), "2026-10-18")
        self.assertEqual(engine.due_target_date(SERVER, self.epoch("2026-10-18T23:59:00"), SEOUL), "2026-10-18")
        self.assertEqual(engine.due_target_date(SERVER, self.epoch("2026-10-19T00:10:00"), SEOUL), None)

    def test_utc_container_clock_is_not_assumed(self):
        # 2026-10-17T18:00Z is 2026-10-18 03:00 in Seoul: the local day is already due.
        epoch = datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(engine.due_target_date(SERVER, epoch, SEOUL), "2026-10-18")

    def test_nonexistent_local_time_is_a_configuration_fault(self):
        zone = ZoneInfo("America/New_York")
        with self.assertRaises(engine.ScheduleError):
            engine.due_epoch(date(2026, 3, 8), "02:30", zone)
        self.assertTrue(engine.due_epoch(date(2026, 3, 9), "02:30", zone) > 0)

    def test_ambiguous_local_time_uses_the_first_occurrence(self):
        zone = ZoneInfo("America/New_York")
        first = engine.due_epoch(date(2026, 11, 1), "01:30", zone)
        self.assertEqual(datetime.fromtimestamp(first, timezone.utc).hour, 5)


class RetentionTests(unittest.TestCase):
    def test_cutoff_uses_local_date(self):
        epoch = datetime(2026, 10, 18, 2, 30, tzinfo=SEOUL).timestamp()
        self.assertEqual(engine.retention_cutoff(epoch, SEOUL, 30), "2026-09-18")

    def test_candidates_are_oldest_first_bounded_and_respect_protection(self):
        records = [{"server": "s", "target_date": f"2026-09-{day:02d}", "key": f"k{day}"} for day in (1, 2, 3, 20)]
        chosen = engine.cleanup_candidates(records, "2026-09-18", 2)
        self.assertEqual([item["key"] for item in chosen], ["k1", "k2"])
        protected = engine.cleanup_candidates(records, "2026-09-18", 5, protected_keys={"k1"})
        self.assertEqual([item["key"] for item in protected], ["k2", "k3"])
        self.assertEqual(engine.cleanup_candidates(records, "2026-01-01", 5), [])


if __name__ == "__main__":
    unittest.main()
