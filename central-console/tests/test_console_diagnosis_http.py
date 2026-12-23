"""Actual HTTP/SQLite diagnosis route, fake model backend; no AWS or DB calls."""
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dbops_console.auth import Auth
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

ROOT = Path(__file__).resolve().parents[2]
LOGIN_PW = "Local-test-password-123"   # test-only login fixture

class DiagnosisHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name)/"console.sqlite3", ROOT)
        auth = Auth(self.store)
        for role in ("admin", "viewer"):
            auth.add_user(role, "Local-test-password-123", role)
        self.backend = Mock()
        self.backend.targets.return_value = [{"id":"mysql-writer", "engine":"mysql"}]
        self.backend.diagnose.return_value = {"status":"analyzed", "answer":"로컬 모의 분석", "evidence":[], "report_only":True}
        self.app = Service(ROOT, self.store, live_enabled=True, diagnosis_backend=self.backend)
        self.server = Server(("127.0.0.1",0),self.app,auth,ROOT/"central-console/web","http://127.0.0.1")
        self.port = self.server.server_address[1]
        self.origin = "http://127.0.0.1:"+str(self.port)
        self.server.origin = self.origin
        self.thread = threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.cookie = ""
        self.csrf = ""
        self.login("admin")
    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
    def request(self,method,path,doc=None):
        conn = http.client.HTTPConnection("127.0.0.1",self.port,timeout=10)
        headers = {"Origin":self.origin,"Content-Type":"application/json","Cookie":self.cookie,"X-CSRF-Token":self.csrf}
        conn.request(method,path,None if doc is None else json.dumps(doc),headers)
        res = conn.getresponse()
        status,headers,raw = res.status,dict(res.getheaders()),res.read()
        conn.close()
        return status,json.loads(raw),headers
    def login(self,role):
        status,doc,headers = self.request("POST","/api/login",{"username":role,"password":LOGIN_PW})
        self.assertEqual(status,200,doc)
        self.cookie = headers["Set-Cookie"].split(";")[0]
        self.csrf = doc["csrf_token"]
    def test_roundtrip_and_persisted_history(self):
        status,doc,_ = self.request("POST","/api/diagnoses",{"target_id":"mysql-writer","question":"지금 DB 상태를 분석해줘"})
        self.assertEqual(status,200,doc)
        self.assertTrue(doc["diagnosis"]["report_only"])
        self.backend.diagnose.assert_called_once_with("mysql-writer","지금 DB 상태를 분석해줘")
        status,state,_ = self.request("GET","/api/diagnoses")
        self.assertEqual(status,200,state)
        self.assertTrue(state["configured"])
        self.assertEqual(state["history"][0]["id"],doc["diagnosis"]["id"])
    def test_viewer_cannot_invoke_model(self):
        self.login("viewer")
        status,doc,_ = self.request("POST","/api/diagnoses",{"target_id":"mysql-writer","question":"분석"})
        self.assertEqual(status,403,doc)
        self.backend.diagnose.assert_not_called()
    def test_csrf_cannot_be_omitted(self):
        self.csrf = ""
        status,doc,_ = self.request("POST","/api/diagnoses",{"target_id":"mysql-writer","question":"분석"})
        self.assertEqual(status,403,doc)
        self.backend.diagnose.assert_not_called()
    def test_unconfigured_not_reported_healthy(self):
        self.app.diagnosis_backend = None
        status,doc,_ = self.request("POST","/api/diagnoses",{"target_id":"mysql-writer","question":"분석"})
        self.assertEqual(status,503,doc)
        self.assertEqual(self.store.diagnoses(),[])
    def test_endpoint_or_model_override_denied(self):
        status,doc,_ = self.request("POST","/api/diagnoses",{"target_id":"mysql-writer","question":"분석","model_id":"unapproved"})
        self.assertEqual(status,400,doc)
        self.backend.diagnose.assert_not_called()
    def test_cloud_failure_has_no_fake_success_or_secret(self):
        self.backend.diagnose.side_effect = RuntimeError("private-credential-not-for-browser")
        status,doc,_ = self.request("POST","/api/diagnoses",{"target_id":"mysql-writer","question":"분석"})
        self.assertEqual(status,502,doc)
        self.assertNotIn("private-credential",json.dumps(doc))
        self.assertEqual(self.store.diagnoses(),[])

    def test_backend_errors_map_without_raw_details(self):
        from dbops_console.diagnosis import BusyError,RateLimitError,UnknownTargetError,ConfigError
        for exception,status in [(BusyError,409),(RateLimitError,429),(UnknownTargetError,404),(ConfigError,503)]:
            with self.subTest(exception=exception.__name__):
                self.backend.diagnose.side_effect=exception("private detail")
                code,doc,_=self.request("POST","/api/diagnoses",{"target_id":"mysql-writer","question":"분석"})
                self.assertEqual(code,status,doc)
                self.assertNotIn("private detail",json.dumps(doc))
        self.assertEqual(self.store.diagnoses(),[])

    def test_live_disabled_not_reported_configured(self):
        self.app.live_enabled=False
        status,doc,_=self.request("GET","/api/diagnoses")
        self.assertEqual(status,200,doc)
        self.assertFalse(doc["configured"])

    def test_actual_backend_to_http_and_sqlite(self):
        from test_manual_diagnosis import service,FakeSts,FakeBedrock
        bedrock=FakeBedrock("로컬 통합 검증용 모델 응답")
        self.app.diagnosis_backend=service(sts=FakeSts(),bedrock=bedrock)
        code,doc,_=self.request("POST","/api/diagnoses",{"target_id":"mysql-prod-1","question":"현재 상태를 분석해줘"})
        self.assertEqual(code,200,doc)
        result=doc["diagnosis"]["result"]
        self.assertEqual(result["status"],"ok")
        self.assertTrue(result["evidence"])
        self.assertEqual(result["answer"],"로컬 통합 검증용 모델 응답")
        self.assertEqual(len(bedrock.calls),1)
        self.assertNotIn("toolConfig",bedrock.calls[0])
        self.assertEqual(self.store.diagnoses()[0]["result"],result)
        code,state,_=self.request("GET","/api/state")
        self.assertEqual(code,200,state)
        self.assertTrue(state["diagnosis"]["configured"])
        self.assertEqual(state["diagnosis"]["history"][0]["id"],doc["diagnosis"]["id"])
        self.assertFalse(state["project"]["live_writes_enabled"])

    def test_actual_backend_missing_data_does_not_invoke_model(self):
        from test_manual_diagnosis import service,FakeSts,FakeBedrock,FakeTransport
        bedrock=FakeBedrock()
        self.app.diagnosis_backend=service(sts=FakeSts(),bedrock=bedrock,transport=FakeTransport())
        code,doc,_=self.request("POST","/api/diagnoses",{"target_id":"mysql-prod-1","question":"정상인가요?"})
        self.assertEqual(code,200,doc)
        self.assertNotEqual(doc["diagnosis"]["result"]["status"],"ok")
        self.assertEqual(bedrock.calls,[])

    def test_actual_backend_unknown_target_is_404(self):
        from test_manual_diagnosis import service,FakeSts
        self.app.diagnosis_backend=service(sts=FakeSts())
        code,doc,_=self.request("POST","/api/diagnoses",{"target_id":"unknown","question":"분석"})
        self.assertEqual(code,404,doc)


if __name__ == "__main__":
    unittest.main()
