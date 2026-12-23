"""항목별 활동 정책(activity-policies.json)이 action_guard 게이트에서 제한 방향으로만 소비되는지 검증(오프라인)."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import importlib.util
import types
from unittest import mock as _mock

_MISSING = set()
for _top in ("structlog", "psycopg2", "pymysql", "boto3", "botocore"):
    try:
        if importlib.util.find_spec(_top) is None:
            _MISSING.add(_top)
    except ValueError:
        pass
for _m in ("structlog", "psycopg2", "psycopg2.sql", "psycopg2.extras", "psycopg2.extensions", "pymysql", "boto3",
           "botocore", "botocore.exceptions"):
    if _m.split(".")[0] in _MISSING:  # 미설치 환경용 스텁(DB/AWS 호출 없음)
        _s = types.ModuleType(_m)
        _s.__path__ = []
        _s.__getattr__ = lambda a: _mock.MagicMock()
        sys.modules[_m] = _s
if importlib.util.find_spec("yaml") is None:
    _y = types.ModuleType("yaml")
    _y.safe_load = lambda t: json.loads(t)
    _y.YAMLError = ValueError
    sys.modules["yaml"] = _y
from security import console_policy as cp  # noqa: E402

SCHEMA = "dbops.console.activity_policies/v1"


def _write(items, raw=None):
    d = tempfile.mkdtemp()
    p = os.path.join(d, "activity-policies.json")
    with open(p, "w", encoding="utf-8") as f:
        f.write(raw if raw is not None else json.dumps({"schema": SCHEMA, "items": items}))
    return p


def _rec(aid, mode, action="KILL_SESSION", engine="mysql"):
    r = {"action_id": aid, "engine": engine, "mode": mode}
    if action:
        r["policy_action"] = action
    return r


class ActivityPolicyRuntime(unittest.TestCase):
    def apply(self, path, decision, engine="mysql", action="KILL_SESSION"):
        env = {cp.ACTIVITY_POLICY_ENV: path} if path else {}
        return cp.apply_activity_restriction(engine, action, decision, env=env)

    def test_env_unset_no_change(self):
        for d in ("AUTO", "APPROVAL_REQUIRED", "BLOCKED"):
            r = self.apply(None, d)
            self.assertEqual((r["applied"], r["decision"], r["restricted"]), (False, d, False))

    def test_report_only_restricts(self):
        p = _write([_rec("MY-TS-002-A02", "report_only")])
        self.assertEqual(self.apply(p, "AUTO")["decision"], "REPORT_ONLY")
        self.assertEqual(self.apply(p, "APPROVAL_REQUIRED")["decision"], "REPORT_ONLY")

    def test_approval_caps_auto_only(self):
        p = _write([_rec("MY-TS-002-A02", "approval")])
        self.assertEqual(self.apply(p, "AUTO")["decision"], "APPROVAL_REQUIRED")
        self.assertEqual(self.apply(p, "APPROVAL_REQUIRED")["decision"], "APPROVAL_REQUIRED")

    def test_auto_never_relaxes(self):
        p = _write([_rec("MY-TS-002-A02", "auto")])
        self.assertEqual(self.apply(p, "APPROVAL_REQUIRED")["decision"], "APPROVAL_REQUIRED")
        self.assertEqual(self.apply(p, "BLOCKED")["decision"], "BLOCKED")

    def test_shared_action_uses_strictest(self):
        p = _write([_rec("MY-TS-002-A02", "auto"), _rec("MY-TS-003-A01", "report_only"), _rec("MY-TS-006-A01", "approval")])
        self.assertEqual(self.apply(p, "AUTO")["decision"], "REPORT_ONLY")

    def test_other_action_and_unlinked_unaffected(self):
        p = _write([_rec("MY-TS-002-A02", "report_only"), _rec("MY-TS-999-A99", "report_only", action=None)])
        self.assertEqual(self.apply(p, "AUTO", action="ANALYZE_TABLE")["decision"], "AUTO")
        self.assertEqual(self.apply(p, "AUTO", engine="postgresql")["decision"], "AUTO")

    def test_legacy_record_binds_through_reviewed_table_and_fails_closed(self):
        legacy = {"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "auto"}
        p = _write([legacy])
        self.assertEqual(self.apply(p, "AUTO")["decision"], "REPORT_ONLY")
        self.assertEqual(self.apply(p, "APPROVAL_REQUIRED")["decision"], "REPORT_ONLY")
        p = _write([{**legacy, "mode": "approval"}])
        self.assertEqual(self.apply(p, "AUTO")["decision"], "REPORT_ONLY")
        self.assertEqual(self.apply(p, "AUTO", action="ANALYZE_TABLE")["decision"], "AUTO")
        p = _write([{**legacy, "mode": "report_only"}])
        self.assertEqual(self.apply(p, "AUTO")["decision"], "REPORT_ONLY")
        p = _write([{"action_id": "MY-TS-999-A99", "engine": "mysql", "mode": "report_only"}])
        self.assertEqual(self.apply(p, "AUTO")["decision"], "AUTO")
        p = _write([{"action_id": "MY-TS-002-A02", "engine": "postgresql", "mode": "auto"}])   # 엔진 불일치 = 표 밖
        self.assertEqual(self.apply(p, "AUTO", engine="postgresql")["decision"], "REPORT_ONLY")
        self.assertEqual(self.apply(p, "AUTO", engine="mysql")["decision"], "AUTO")

    def test_unknown_record_limits_engine_auto_only(self):
        p = _write([{"action_id": "ZZ-X-1", "engine": "mysql", "mode": "auto"}])
        self.assertEqual(self.apply(p, "AUTO", action="ANALYZE_TABLE")["decision"], "REPORT_ONLY")
        self.assertEqual(self.apply(p, "AUTO", action="KILL_SESSION")["decision"], "REPORT_ONLY")
        self.assertEqual(self.apply(p, "APPROVAL_REQUIRED")["decision"], "APPROVAL_REQUIRED")
        self.assertEqual(self.apply(p, "AUTO", engine="postgresql")["decision"], "AUTO")
        p = _write([{"action_id": "ZZ-X-1", "engine": "mysql", "mode": "report_only"}])
        self.assertEqual(self.apply(p, "AUTO")["decision"], "AUTO")
        p = _write([{"action_id": "ZZ-X-1", "engine": "nosuchengine", "mode": "auto"}])
        with self.assertRaises(cp.OverlayError):
            self.apply(p, "AUTO")

    def test_activity_links_match_console_reviewed_links(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "central-console"))
        try:
            from dbops_console import activity_policies as AP
        except Exception as exc:
            self.skipTest(str(exc))
        self.assertEqual(cp.ACTIVITY_LINKS, {k: (v[1], v[2]) for k, v in AP.LINKS.items()})

    def test_all_thirteen_explicit_links_are_checked_in_runtime(self):
        self.assertEqual(len(cp.ACTIVITY_LINKS), 13)
        for aid, (engine, action) in cp.ACTIVITY_LINKS.items():
            with self.subTest(action_id=aid):
                path = _write([_rec(aid, "report_only", action, engine)])
                self.assertEqual(self.apply(path, "AUTO", engine, action)["decision"], "REPORT_ONLY")
                other = "postgresql" if engine == "mysql" else "mysql"
                self.assertEqual(self.apply(path, "AUTO", other, action)["decision"], "AUTO")

    def test_explicit_mismatch_and_unknown_id_limit_only_the_stored_engine_auto(self):
        bad = [
            _rec("MY-TS-002-A02", "auto", action="ANALYZE_TABLE"),
            _rec("MY-TS-002-A02", "approval", engine="postgresql"),
            _rec("MY-TS-999-A99", "auto", action="KILL_SESSION"),
        ]
        for record in bad:
            with self.subTest(record=record):
                engine = record["engine"]
                path = _write([record])
                self.assertEqual(self.apply(path, "AUTO", engine, "ANALYZE_TABLE")["decision"], "REPORT_ONLY")
                self.assertEqual(self.apply(path, "AUTO", engine, "VACUUM_ANALYZE")["decision"], "REPORT_ONLY")
                self.assertEqual(self.apply(path, "APPROVAL_REQUIRED", engine, "ANALYZE_TABLE")["decision"], "APPROVAL_REQUIRED")
                other = "postgresql" if engine == "mysql" else "mysql"
                self.assertEqual(self.apply(path, "AUTO", other, "ANALYZE_TABLE")["decision"], "AUTO")
        path = _write([_rec("MY-TS-002-A02", "auto", engine="not_an_engine")])
        with self.assertRaises(cp.OverlayError):
            self.apply(path, "AUTO")

    def test_shared_classifier_four_cases_enforce_matched_or_engine_only_limits(self):
        cases = [
            (_rec("MY-TS-002-A02", "approval"), "matched", "APPROVAL_REQUIRED", "APPROVAL_REQUIRED"),
            (_rec("MY-TS-002-A02", "approval", action="invalid action!"), "orphan", "REPORT_ONLY", "APPROVAL_REQUIRED"),
            (_rec("MY-TS-002-A02", "approval", action="ANALYZE_TABLE"), "orphan", "REPORT_ONLY", "APPROVAL_REQUIRED"),
            (_rec("MY-TS-002-A02", "approval", engine="unmapped"), "invalid_engine", None, None),
        ]
        for record, verdict, expected_auto, expected_approval in cases:
            with self.subTest(record=record):
                self.assertEqual(cp.classify_activity_record(record)[0], verdict)
                path = _write([record])
                if verdict == "invalid_engine":
                    with self.assertRaises(cp.OverlayError):
                        self.apply(path, "AUTO")
                else:
                    self.assertEqual(self.apply(path, "AUTO")["decision"], expected_auto)
                    self.assertEqual(self.apply(path, "APPROVAL_REQUIRED")["decision"], expected_approval)
                    self.assertEqual(self.apply(path, "AUTO", engine="postgresql")["decision"], "AUTO")

    def test_invalid_files_fail_closed(self):
        bad = [_write([], raw="{"), _write([], raw=json.dumps({"schema": "x", "items": []})),
               _write([_rec("MY-TS-002-A02", "bogus")]), _write([_rec("MY-TS-002-A02", "auto"), _rec("MY-TS-002-A02", "auto")]),
               _write([{"action_id": "A", "engine": "mysql", "mode": "auto", "x": 1}]),
               os.path.join(tempfile.mkdtemp(), "missing.json")]
        for p in bad:
            with self.assertRaises(cp.OverlayError):
                self.apply(p, "AUTO")

    def test_guard_integration(self):
        from unittest import mock
        try:
            from security import action_guard as ag
        except Exception as exc:  # 의존 모듈 미설치 환경
            self.skipTest(str(exc))
        p = _write([_rec("MY-TS-002-A02", "report_only")])
        with mock.patch.dict(os.environ, {cp.ACTIVITY_POLICY_ENV: p}):
            os.environ.pop(cp.CONSOLE_POLICY_ENV, None)
            with self.assertRaises(ag.GuardError) as c:
                ag._apply_console_overlay("mysql", "KILL_SESSION", "APPROVAL_REQUIRED", "db-1")
            self.assertEqual(c.exception.code, "CONSOLE_POLICY_REPORT_ONLY")
            self.assertEqual(ag._apply_console_overlay("mysql", "ANALYZE_TABLE", "AUTO", "db-1")[0], "AUTO")
        with mock.patch.dict(os.environ, {cp.ACTIVITY_POLICY_ENV: p + ".missing"}):
            os.environ.pop(cp.CONSOLE_POLICY_ENV, None)
            with self.assertRaises(ag.GuardError) as c:
                ag._apply_console_overlay("mysql", "ANALYZE_TABLE", "AUTO", "db-1")
            self.assertEqual(c.exception.code, "CONSOLE_POLICY_INVALID")


if __name__ == "__main__":
    unittest.main()
