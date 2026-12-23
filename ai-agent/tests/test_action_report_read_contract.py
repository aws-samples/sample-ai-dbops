"""action_report 순수 읽기 계약·텍스트 마스킹·verification 명시 계약. 실DB/AWS 없음. 임시 디렉터리만 사용."""
import json, os, shutil, sys, tempfile, unittest

AI = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import importlib.util
_spec = importlib.util.spec_from_file_location("_action_report_under_test", os.path.join(AI, "security", "action_report.py"))
ar = importlib.util.module_from_spec(_spec); sys.modules[_spec.name] = ar; _spec.loader.exec_module(ar)  # 패키지 __init__ 의존 회피

# 마스킹 대상인 가짜 AWS 액세스 키 ID(실키 아님) — 소스에 키 모양 리터럴이 남지 않게 조각으로 만든다.
FAKE_AWS_KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"


class ReadContractTests(unittest.TestCase):
    def setUp(self):
        _root = os.environ.get("DBOPS_TEST_TMP") or os.path.join(os.path.expanduser("~"), ".aki", "tmp")
        os.makedirs(_root, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="aiops-report-", dir=_root)
        self.addCleanup(shutil.rmtree, self.d, True)
        self._old = os.environ.get("AIOPS_ACTION_REPORT_DIR")
        os.environ["AIOPS_ACTION_REPORT_DIR"] = self.d
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            os.environ.pop("AIOPS_ACTION_REPORT_DIR", None)
        else:
            os.environ["AIOPS_ACTION_REPORT_DIR"] = self._old

    def _open(self):
        return ar.open_report(engine="mysql", action="ANALYZE_TABLE", db_identifier="db1", params_hash="h",
                              params={"table": "t"}, decision="AUTO", base_decision="AUTO", overlay=None,
                              operation_mode="auto_execute")

    def test_list_and_read_without_body(self):
        rid = self._open()
        rows = ar.list_reports()
        self.assertEqual([r["report_id"] for r in rows], [rid])
        self.assertNotIn("params", rows[0]); self.assertFalse(rows[0]["complete"])
        self.assertEqual(ar.read_report_checked(rid)["report_id"], rid)

    def test_bad_id_oversize_symlink_schema_and_missing_dir(self):
        rid = self._open()
        self.assertIsNone(ar.read_report_checked("../x")); self.assertIsNone(ar.read_report_checked("0" * 32))
        big = "a" * 32
        open(os.path.join(self.d, big + ".json"), "w").write("x" * (ar.MAX_REPORT_BYTES + 1))
        self.assertIsNone(ar.read_report_checked(big))
        bad = "b" * 32
        open(os.path.join(self.d, bad + ".json"), "w").write(json.dumps({"schema": "other", "report_id": bad}))
        self.assertIsNone(ar.read_report_checked(bad))
        mism = "c" * 32
        open(os.path.join(self.d, mism + ".json"), "w").write(json.dumps({"schema": ar.SCHEMA, "report_id": rid}))
        self.assertIsNone(ar.read_report_checked(mism))
        self.assertEqual({r["report_id"] for r in ar.list_reports()}, {rid})
        with self.assertRaises(ar.ReportDirUnavailable):
            ar.list_reports(directory=os.path.join(self.d, "nope"))

    def test_text_secrets_masked_and_verification_requires_explicit_true(self):
        rid = self._open()
        ar.complete_report(rid, {"status": "success", "message": f"password=hunter2 {FAKE_AWS_KEY_ID} postgres://u:pw@h/db",
                                 "verification": {"index_exists": True}}, error="")
        doc = ar.read_report_checked(rid); txt = json.dumps(doc)
        for leak in ("hunter2", FAKE_AWS_KEY_ID, "u:pw@"):
            self.assertNotIn(leak, txt)
        self.assertFalse(doc["verification"]["performed"])
        rid2 = self._open()
        ar.complete_report(rid2, {"status": "success", "verification": {"performed": True, "ok": True}})
        self.assertTrue(ar.read_report_checked(rid2)["verification"]["performed"])
        rid3 = self._open()
        ar.complete_report(rid3, None, error="boom token=abc123")
        self.assertNotIn("abc123", json.dumps(ar.read_report_checked(rid3)))


if __name__ == "__main__":
    unittest.main()
