"""Exercise the public BFF trust boundary without calling AWS."""
import http.client
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console/lib"))
sys.path.insert(0, str(ROOT / "console"))
from edge_access import PublicEntry
from test_quick_create import release
import yaml

FAKE_CSRF_VALUE = "opaque-csrf-token"      # 테스트용 가짜 CSRF 값


class EdgeAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("edge_server", ROOT / "console/server.py")
        cls.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.server)
        cls.data = tempfile.TemporaryDirectory()
        cls.server.DATA = Path(cls.data.name)
        cls.server.DRAFT = cls.server.DATA / "draft.json"
        cls.server.CONFIG = cls.server.DATA / "config.yaml"
        cls.server.DEPLOYED = cls.server.DATA / "deployed.json"
        cls.server.OWNED_EKS = cls.server.DATA / "eks-created-by-console"
        cls.server.PUBLIC = PublicEntry("https://test.cloudfront.net", "a" * 48, "123456789012", "ap-northeast-2")
        cls.server.TOKEN_FILE = None
        cls.server.TOKEN = FAKE_CSRF_VALUE
        cls.http = cls.server.ThreadingHTTPServer(("127.0.0.1", 0), cls.server.Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.data.cleanup()

    def request(self, path="/console-session", method="GET", headers=None, body=None):
        h = {"Host": "internal-origin", "X-Installer-Viewer-Host": "test.cloudfront.net",
             "X-Installer-Origin": "a" * 48}
        h.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=3)
        conn.request(method, path, json.dumps(body) if body is not None else None, h)
        res = conn.getresponse()
        result = res.status, dict(res.getheaders()), json.loads(res.read())
        conn.close()
        return result

    def test_private_origin_proof_and_exact_host_required(self):
        for h in [{"X-Installer-Viewer-Host": ""}, {"X-Installer-Viewer-Host": "test.cloudfront.net.evil.example"},
                  {"X-Installer-Origin": ""}, {"X-Installer-Origin": "other"}]:
            self.assertEqual(self.request(headers=h)[0], 403)

    def test_public_origin_accepts_custom_domain_and_rejects_non_host_values(self):
        ok = ("https://test.cloudfront.net", "https://console.example.com", "https://a-1.db.example.co.kr")
        for origin in ok:
            self.assertEqual(PublicEntry(origin, "a" * 48, "123456789012", "ap-northeast-2").host, origin[8:])
        bad = ("http://console.example.com", "https://Console.example.com", "https://console.example.com:8443",
               "https://console.example.com/x", "https://console", "https://-x.example.com",
               "https://console.example.com;", "https://user@console.example.com", "https://1.2.3.4")
        for origin in bad:
            with self.assertRaises(ValueError, msg=origin):
                PublicEntry(origin, "a" * 48, "123456789012", "ap-northeast-2")

    def test_bootstrap_is_not_cached_and_never_returns_origin_secret(self):
        code, headers, data = self.request()
        self.assertEqual(code, 200)
        self.assertEqual(data, {"mode": "cloudfront", "token": FAKE_CSRF_VALUE})
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("a" * 48, json.dumps(data))
        self.assertEqual(self.request(headers={"Origin": "https://evil.example"})[0], 403)

    def test_mutation_needs_same_origin_and_csrf_token(self):
        base = {"Content-Type": "application/json", "Origin": "https://test.cloudfront.net",
                "X-Console-Token": FAKE_CSRF_VALUE}
        body = {"draft": {"aws_account_id": "123456789012", "aws_region": "ap-northeast-2"}}
        for h in [{**base, "Origin": ""}, {**base, "Origin": "https://evil.example"},
                  {**base, "X-Console-Token": ""}]:
            self.assertEqual(self.request("/api/draft", "POST", h, body)[0], 401)
        with patch.object(self.server, "save_draft") as save, patch.object(self.server.configgen, "validate", return_value=[]):
            self.assertEqual(self.request("/api/draft", "POST", base, body)[0], 200)
            save.assert_called_once()
            body["draft"]["aws_account_id"] = "999999999999"
            self.assertEqual(self.request("/api/draft", "POST", base, body)[0], 400)
            self.assertEqual(save.call_count, 1)

    def test_missing_rotated_token_file_fails_closed(self):
        with patch.object(self.server, "TOKEN_FILE", "/nonexistent/dbmon-token"):
            self.assertEqual(self.request()[0], 503)
            self.assertEqual(self.request("/api/draft", headers={"X-Console-Token": FAKE_CSRF_VALUE})[0], 401)

    def test_edge_function_uses_viewer_ip_not_spoofable_headers(self):
        template = release.load_cfn_yaml((ROOT / "console/host/quick-create.yaml").read_text())
        code = template["Resources"]["ViewerGate"]["Properties"]["FunctionCode"]["Fn::Sub"]
        code = code.replace("${AllowedClientIPv4}", "203.0.113.7").replace("${AdditionalClientIPv4s}", "")
        assertions = """
const request = {uri: '/', headers: {host:{value:'test.cloudfront.net'},'x-forwarded-for': {value: '203.0.113.7'},
  'x-installer-viewer-host':{value:'forged.example'}}};
if (handler({viewer:{ip:'198.51.100.8'},request}).statusCode !== 403) process.exit(1);
if (handler({viewer:{ip:'203.0.113.7'},request}) !== request) process.exit(2);
if (request.headers['x-installer-viewer-host'].value !== 'test.cloudfront.net') process.exit(3);
"""
        subprocess.run(["node", "-e", code + assertions], check=True)

    def test_multiple_outbound_ips_require_exact_explicit_authorization(self):
        template = release.load_cfn_yaml((ROOT / "console/host/quick-create.yaml").read_text())
        code = template["Resources"]["ViewerGate"]["Properties"]["FunctionCode"]["Fn::Sub"]
        code = code.replace("${AllowedClientIPv4}", "203.0.113.7").replace(
            "${AdditionalClientIPv4s}", "198.51.100.8,198.51.100.9")
        assertions = """
const request = {uri:'/',headers:{host:{value:'test.cloudfront.net'},
  'x-forwarded-for':{value:'198.51.100.8'}}};
for (const ip of ['203.0.113.7','198.51.100.8','198.51.100.9']) {
  if (handler({viewer:{ip},request}) !== request) process.exit(1);
}
for (const ip of ['198.51.100.80','198.51.100.10','::ffff:198.51.100.8','']) {
  const denied = handler({viewer:{ip},request});
  if (denied.statusCode !== 403 || denied.headers['cache-control'].value !== 'no-store') process.exit(2);
  if (!denied.body.includes(ip) || !denied.body.includes('AdditionalClientIPv4s')) process.exit(3);
}
"""
        subprocess.run(["node", "-e", code + assertions], check=True)


if __name__ == "__main__":
    unittest.main()
