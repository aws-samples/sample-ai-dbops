"""managed 기본 report_only · 자동 조치 사후 리포트(로컬 durable, fail-closed) · D1 검증. 실DB/AWS 호출 없음."""
import importlib.util, json, os, sys, tempfile, types, unittest
from unittest import mock

AI = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
REPO = os.path.dirname(AI)
sys.path.insert(0, AI)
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
if importlib.util.find_spec("strands") is None:
    _s = types.ModuleType("strands"); _s.tool = lambda f: f; sys.modules["strands"] = _s
if importlib.util.find_spec("yaml") is None:
    _y = types.ModuleType("yaml"); _y.safe_load = json.loads; _y.YAMLError = ValueError
    _y.safe_dump = lambda d, **k: json.dumps(d); sys.modules["yaml"] = _y
from security import action_guard as ag, action_report as ar, console_policy as cp  # noqa: E402

FAKE_RESULT_PW = "x"  # 보고서에서 가려져야 하는 가짜 값


def _write(doc):
    p = os.path.join(tempfile.mkdtemp(), "o.yaml")
    open(p, "w", encoding="utf-8").write(json.dumps(doc))
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.rdir = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, self.rdir, True)
        self._env = mock.patch.dict(os.environ, {"OPERATION_MODE": "auto_execute", "AIOPS_ACTION_REPORT_DIR": self.rdir,
                                                 "AIOPS_TARGET_DB_IDENTIFIER": "db-1"})
        self._env.start(); os.environ.pop("AIOPS_CONSOLE_POLICY_FILE", None)
        self.addCleanup(self._env.stop)
        ag.reset_last_gate()

    def gate(self, decision="AUTO", action="ANALYZE_TABLE", overlay=None, lock=None):
        if overlay:
            os.environ["AIOPS_CONSOLE_POLICY_FILE"] = overlay
        with mock.patch.object(ag, "_policy_decision", return_value=decision), \
             mock.patch.object(ag, "_cross_review_forces_human", return_value=False), \
             mock.patch.object(ag, "_acquire_action_lock", side_effect=lock, return_value="tok") as lk, \
             mock.patch.object(ag, "_consume_approval"):
            return ag.require_action_allowed("mysql", action, {"schema": "s", "table": "t"}, db_identifier="db-1"), lk

    def reports(self):
        return [json.load(open(os.path.join(self.rdir, n), encoding="utf-8")) for n in os.listdir(self.rdir) if n.endswith(".json")]


class ManagedDefault(Base):
    def test_managed_unlisted_is_report_only(self):
        o = _write({"version": 1, "managed": True, "default_mode": "report_only", "engines": {"mysql": {"OPTIMIZE_TABLE": "approval"}}})
        with self.assertRaises(ag.GuardError) as cm:
            self.gate("AUTO", overlay=o)
        self.assertEqual(cm.exception.code, "CONSOLE_POLICY_REPORT_ONLY"); self.assertEqual(self.reports(), [])

    def test_managed_explicit_auto_runs_with_report(self):
        o = _write({"version": 1, "managed": True, "default_mode": "report_only", "engines": {"mysql": {"ANALYZE_TABLE": "auto"}}})
        g, _ = self.gate("AUTO", overlay=o)
        self.assertEqual(g["decision"], "AUTO"); rep = self.reports()
        self.assertEqual(len(rep), 1); self.assertEqual(rep[0]["status"], "authorized"); self.assertFalse(rep[0]["complete"])
        self.assertEqual(rep[0]["policy"]["overlay"]["managed_default"], "report_only")

    def test_legacy_overlay_unlisted_unchanged(self):
        o = _write({"version": 1, "engines": {"mysql": {"OPTIMIZE_TABLE": "approval"}}})
        g, _ = self.gate("AUTO", overlay=o); self.assertEqual(g["decision"], "AUTO")

    def test_managed_auto_cannot_relax_approval(self):
        o = _write({"version": 1, "managed": True, "engines": {"mysql": {"OPTIMIZE_TABLE": "auto"}}})
        g, _ = self.gate("APPROVAL_REQUIRED", action="OPTIMIZE_TABLE", overlay=o)
        self.assertEqual(g["decision"], "APPROVAL_REQUIRED")

    def test_bad_default_mode_fail_closed(self):
        o = _write({"version": 1, "managed": True, "default_mode": "auto", "engines": {}})
        with self.assertRaises(ag.GuardError) as cm:
            self.gate("AUTO", overlay=o)
        self.assertEqual(cm.exception.code, "CONSOLE_POLICY_INVALID")

    def test_catalog_and_plan_contract(self):
        o = _write({"version": 1, "managed": True, "default_mode": "report_only", "engines": {}})
        item = next(i for i in cp.catalog(REPO, overlay_path=o)["items"] if i["engine"] == "mysql" and i["action"] == "ANALYZE_TABLE")
        self.assertEqual((item["mode"], item["default_mode"], item["managed"]), ("report_only", "report_only", True))
        plan = cp.plan_change(REPO, {"engine": "mysql", "action": "ANALYZE_TABLE", "mode": "auto", "reason": "x"}, overlay_path=o)
        self.assertTrue(plan["overlay_document"]["managed"]); self.assertEqual(plan["overlay_document"]["engines"]["mysql"]["ANALYZE_TABLE"], "auto")
        self.assertFalse(plan["file_plans"][0]["no_op"])
        plan2 = cp.plan_change(REPO, {"engine": "mysql", "action": "ANALYZE_TABLE", "mode": "auto", "reason": "x"})
        self.assertTrue(plan2["overlay_document"]["managed"])   # 첫 저장은 관리 활성화(경고 포함)
        self.assertTrue(plan2["validated"]["activates_managed_default"])


class PostReport(Base):
    def test_auto_fail_closed_when_sink_unwritable(self):
        bad = os.path.join(self.rdir, "file"); open(bad, "w").write("x"); os.environ["AIOPS_ACTION_REPORT_DIR"] = bad
        with self.assertRaises(ag.GuardError) as cm:
            _, lk = self.gate("AUTO")
        self.assertEqual(cm.exception.code, "POST_REPORT_UNAVAILABLE")

    def test_auto_sink_failure_does_not_lock(self):
        bad = os.path.join(self.rdir, "file"); open(bad, "w").write("x"); os.environ["AIOPS_ACTION_REPORT_DIR"] = bad
        with mock.patch.object(ag, "_policy_decision", return_value="AUTO"), mock.patch.object(ag, "_cross_review_forces_human", return_value=False), \
             mock.patch.object(ag, "_acquire_action_lock") as lk:
            with self.assertRaises(ag.GuardError):
                ag.require_action_allowed("mysql", "ANALYZE_TABLE", {}, db_identifier="db-1")
            lk.assert_not_called()

    def test_approval_path_not_blocked_by_sink(self):
        bad = os.path.join(self.rdir, "file"); open(bad, "w").write("x"); os.environ["AIOPS_ACTION_REPORT_DIR"] = bad
        g, _ = self.gate("APPROVAL_REQUIRED", action="OPTIMIZE_TABLE")
        self.assertEqual(g["decision"], "APPROVAL_REQUIRED"); self.assertEqual(g["report_id"], "")

    def _tool(self, result, boom=None):
        @ar.post_action_report
        def fake(schema: str, approval_id: str = "") -> dict:
            """doc"""
            self.gate("AUTO")
            if boom:
                raise boom
            return result
        return fake

    def test_wrapper_completes_report(self):
        out = self._tool({"status": "success", "message": "ok", "password": FAKE_RESULT_PW})("s")
        rep = self.reports()[0]
        self.assertTrue(out["post_report"]["complete"]); self.assertEqual(rep["status"], "executed"); self.assertTrue(rep["complete"])
        self.assertFalse(rep["verification"]["performed"]); self.assertNotIn("x", json.dumps(rep["result"]["summary"].get("password", "")).replace("<redacted>", ""))

    def test_wrapper_records_verification_when_given(self):
        self._tool({"status": "success", "verification": {"performed": True, "index_exists": True}})("s")
        self.assertTrue(self.reports()[0]["verification"]["performed"])

    def test_wrapper_incomplete_when_close_write_fails(self):
        real = ar._atomic_write; calls = {"n": 0}
        def flaky(path, doc):
            calls["n"] += 1
            if calls["n"] >= 2: raise ar.ReportSinkError("disk full")
            return real(path, doc)
        with mock.patch.object(ar, "_atomic_write", side_effect=flaky):
            out = self._tool({"status": "success"})("s")
        self.assertTrue(out["report_incomplete"]); self.assertEqual(out["status"], "success")
        self.assertEqual(len(ar.list_incomplete()), 1)

    def test_wrapper_exception_marks_failed(self):
        with self.assertRaises(RuntimeError):
            self._tool(None, boom=RuntimeError("x"))("s")
        self.assertEqual(self.reports()[0]["status"], "failed")

    def test_lock_failure_closes_report_blocked(self):
        with self.assertRaises(ag.GuardError):
            self.gate("AUTO", lock=ag.GuardError("LOCK_HELD", "held"))
        r = self.reports()[0]; self.assertEqual(r["status"], "blocked"); self.assertTrue(r["complete"])

    def test_signature_preserved(self):
        import inspect
        self.assertEqual(list(inspect.signature(self._tool({})).parameters), ["schema", "approval_id"])


class D1Columns(Base):
    def test_mysql_index_accepts_list_columns(self):
        from tools import mysql_action_tools as m
        with mock.patch.object(m, "require_action_allowed", side_effect=ag.GuardError("REPORT_ONLY", "r")):
            out = m.create_index_online("s", "t", "idx_a", ["a", "b(10)"])
        self.assertEqual(out["status"], "BLOCKED")
        with mock.patch.object(m, "require_action_allowed", side_effect=ag.GuardError("REPORT_ONLY", "r")):
            out = m.create_index_online("s", "t", "idx_a", "a, b")
        self.assertEqual(out["status"], "BLOCKED")

    def _run_index_ddl(self, execute):
        from tools import mysql_action_tools as m
        cursor = mock.MagicMock()
        cursor.execute.side_effect = execute
        conn = mock.MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with mock.patch.object(m, "require_action_allowed", return_value={}), \
             mock.patch.object(m, "_get_mysql_action_connection", return_value=conn):
            return m.create_index_online("s", "t", "idx_a", ["a"]), cursor

    def test_mysql_index_ddl_separates_online_options_with_a_space(self):
        # CREATE INDEX 문법은 "ALGORITHM=… LOCK=…" (공백). 쉼표는 ALTER TABLE 문법이라 1064 로 실패한다.
        out, cursor = self._run_index_ddl(None)
        ddl = cursor.execute.call_args.args[0]
        self.assertEqual(out["status"], "success")
        self.assertTrue(ddl.endswith("ALGORITHM=INPLACE LOCK=NONE"), ddl)
        self.assertNotIn(", LOCK", ddl)

    def test_mysql_index_syntax_error_is_returned_not_raised(self):
        from tools import mysql_action_tools as m

        class MySQLError(Exception):
            pass

        class ProgrammingError(MySQLError):     # pymysql 의 계층: ProgrammingError 는 OperationalError 가 아니다
            pass

        fake = types.SimpleNamespace(err=types.SimpleNamespace(MySQLError=MySQLError))   # 미설치 환경의 스텁 대신
        with mock.patch.object(m, "pymysql", fake):
            out, _ = self._run_index_ddl(ProgrammingError(1064, "syntax"))
        self.assertEqual(out["status"], "error")
        self.assertEqual(out["error_code"], 1064)



class RequireApprovalOverlay(Base):
    def _call(self, overlay=None):
        if overlay:
            os.environ["AIOPS_CONSOLE_POLICY_FILE"] = overlay
        with mock.patch.object(ag, "_consume_approval") as ca:
            try:
                r = ag.require_approval("mysql", "EXPLAIN_ANALYZE", {"q": "select 1"}, approval_id="a1", db_identifier="db-1")
            except ag.GuardError as e:
                return e, ca
            return r, ca

    def test_report_only_rejects_before_consuming_approval(self):
        o = _write({"version": 1, "managed": True, "default_mode": "report_only", "engines": {}})
        e, ca = self._call(o)
        self.assertIsInstance(e, ag.GuardError); self.assertEqual(e.code, "CONSOLE_POLICY_REPORT_ONLY")
        ca.assert_not_called()

    def test_no_overlay_and_auto_overlay_still_require_approval(self):
        r, ca = self._call(None); ca.assert_called_once(); self.assertEqual(r["approval_id"], "a1")
        o = _write({"version": 1, "managed": True, "default_mode": "report_only", "engines": {"mysql": {"EXPLAIN_ANALYZE": "auto"}}})
        r, ca = self._call(o); ca.assert_called_once()   # 오버레이 auto 는 승인 필수를 완화하지 못한다

    def test_invalid_overlay_fails_closed(self):
        p = os.path.join(tempfile.mkdtemp(), "bad.yaml"); open(p, "w").write("{not json")
        e, ca = self._call(p)
        self.assertIsInstance(e, ag.GuardError); self.assertEqual(e.code, "CONSOLE_POLICY_INVALID"); ca.assert_not_called()

if __name__ == "__main__":
    unittest.main()
