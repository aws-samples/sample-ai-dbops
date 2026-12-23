"""콘솔 정책 오버레이/HUMAN_EXECUTION_ONLY 가 실제 게이트(action_guard)에서 소비되는지 검증(실DB/AWS 없음)."""
import os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import importlib, importlib.util
def _stub(name):
    import types as _t
    m = _t.ModuleType(name); m.__path__ = []; m.__getattr__ = lambda a: mock.MagicMock()
    return m


_MISSING_TOP = set()
for _top in ("structlog", "psycopg2", "pymysql", "boto3", "botocore"):
    try:
        if importlib.util.find_spec(_top) is None:
            _MISSING_TOP.add(_top)
    except ValueError:
        pass
for _m in ("structlog", "psycopg2", "psycopg2.sql", "psycopg2.extras", "psycopg2.extensions", "pymysql", "boto3", "botocore", "botocore.exceptions"):
    if _m.split(".")[0] in _MISSING_TOP:
        sys.modules[_m] = _stub(_m)   # 미설치 환경용 스텁(DB/AWS 호출 없음)
if importlib.util.find_spec("yaml") is None:   # JSON 은 YAML 의 부분집합 — 미설치 환경에서 오버레이를 JSON 으로 쓴다
    import json, types
    _y = types.ModuleType("yaml"); _y.safe_load = lambda t: json.loads(t); _y.YAMLError = ValueError
    sys.modules["yaml"] = _y
from security import action_guard as ag  # noqa: E402


def _overlay(mode, engine="mysql", action="ANALYZE_TABLE"):
    d = tempfile.mkdtemp()
    p = os.path.join(d, "o.yaml")
    with open(p, "w", encoding="utf-8") as f:
        import json
        f.write(json.dumps({"version": 1, "engines": {engine: {action: mode}}}))
    return p


class GateConsumesPolicy(unittest.TestCase):
    def _call(self, engine, action, decision, env, params=None):
        base = {"OPERATION_MODE": "auto_execute", "AIOPS_TARGET_DB_IDENTIFIER": "db-1"}
        base.update(env)
        with mock.patch.dict(os.environ, base, clear=False), \
             mock.patch.object(ag, "_policy_decision", return_value=decision), \
             mock.patch.object(ag, "_cross_review_forces_human", return_value=False), \
             mock.patch.object(ag, "_acquire_action_lock", return_value="tok") as lock, \
             mock.patch.object(ag, "_consume_approval") as consume:
            try:
                r = ag.require_action_allowed(engine, action, params or {}, db_identifier="db-1")
                return r, None, lock, consume
            except ag.GuardError as e:
                return None, e, lock, consume

    def setUp(self):
        os.environ.pop("AIOPS_CONSOLE_POLICY_FILE", None)
        import tempfile as _tf
        _rd = _tf.mkdtemp(prefix="aiops-report-test-", dir=os.environ.get("DBOPS_TEST_TMP") or None); self.addCleanup(__import__("shutil").rmtree, _rd, True)   # 테스트 산출물이 작업본에 남지 않게 임시 디렉터리 사용
        _p = mock.patch.dict(os.environ, {"AIOPS_ACTION_REPORT_DIR": _rd}); _p.start(); self.addCleanup(_p.stop)

    def test_no_overlay_unchanged_auto(self):
        r, e, lock, _ = self._call("mysql", "ANALYZE_TABLE", "AUTO", {})
        self.assertIsNone(e); self.assertEqual(r["decision"], "AUTO")

    def test_overlay_report_only_blocks_before_lock(self):
        r, e, lock, _ = self._call("mysql", "ANALYZE_TABLE", "AUTO",
                                   {"AIOPS_CONSOLE_POLICY_FILE": _overlay("report_only")})
        self.assertEqual(e.code, "CONSOLE_POLICY_REPORT_ONLY"); lock.assert_not_called()

    def test_overlay_approval_requires_approval_consumption(self):
        r, e, lock, consume = self._call("mysql", "ANALYZE_TABLE", "AUTO",
                                         {"AIOPS_CONSOLE_POLICY_FILE": _overlay("approval")})
        self.assertIsNone(e); self.assertEqual(r["decision"], "APPROVAL_REQUIRED"); consume.assert_called_once()

    def test_overlay_auto_cannot_relax_approval(self):
        r, e, lock, consume = self._call("mysql", "OPTIMIZE_TABLE", "APPROVAL_REQUIRED",
                                         {"AIOPS_CONSOLE_POLICY_FILE": _overlay("auto", action="OPTIMIZE_TABLE")})
        self.assertEqual(r["decision"], "APPROVAL_REQUIRED"); consume.assert_called_once()

    def test_invalid_overlay_fail_closed(self):
        r, e, lock, _ = self._call("mysql", "ANALYZE_TABLE", "AUTO",
                                   {"AIOPS_CONSOLE_POLICY_FILE": os.path.join(tempfile.gettempdir(), "nope-xyz.yaml")})
        self.assertEqual(e.code, "CONSOLE_POLICY_INVALID"); lock.assert_not_called()

    def test_operation_mode_report_only_still_blocks(self):
        r, e, lock, _ = self._call("mysql", "ANALYZE_TABLE", "AUTO", {"OPERATION_MODE": "report_only"})
        self.assertEqual(e.code, "REPORT_ONLY")

    def test_human_only_blocked_in_every_path(self):
        for action in ("MODIFY_DB_PARAMETER_GROUP", "REBOOT_DB_INSTANCE", "FAILOVER_DB_CLUSTER", "SET_GLOBAL"):
            r, e, lock, _ = self._call("mysql", action, "AUTO", {})
            self.assertEqual(e.code, "HUMAN_EXECUTION_ONLY", action); lock.assert_not_called()

    def test_human_only_sql_in_params_blocked(self):
        r, e, lock, _ = self._call("postgresql", "ANALYZE", "AUTO", {}, params={"sql": "ALTER SYSTEM SET work_mem='1GB'"})
        self.assertEqual(e.code, "HUMAN_EXECUTION_ONLY")

    def test_require_approval_human_only(self):
        with mock.patch.object(ag, "_consume_approval") as consume:
            with self.assertRaises(ag.GuardError) as cm:
                ag.require_approval("mysql", "RESTART_DB_INSTANCE", {}, approval_id="x", db_identifier="db-1")
            self.assertEqual(cm.exception.code, "HUMAN_EXECUTION_ONLY"); consume.assert_not_called()


if __name__ == "__main__":
    unittest.main()
