"""설치 콘솔 백엔드 오프라인 테스트: config 생성, 작업 실행기, HTTP 보안, 동작 검증.

  python3 -m unittest discover -s console/tests
AWS를 부르지 않는다(필요한 곳은 가짜로 바꾼다).
"""
import hashlib
import http.client
import json
import os
import shutil
import functools
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)
REPO = os.path.dirname(CONSOLE)
sys.path.insert(0, os.path.join(CONSOLE, "lib"))
TMP = tempfile.mkdtemp(prefix="console-test-")
os.environ["CONSOLE_DATA_DIR"] = TMP
# 테스트용 가짜 값 (실제 자격 증명 아님)
FAKE_CONSOLE_KEY = "test-token"
NOT_AN_ARN = "plain-password"
FAKE_LEAK_VALUE = "topsecret-value"
FAKE_AWS_KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_ADMIN_PW = "example-admin-password"
os.environ["CONSOLE_TOKEN"] = FAKE_CONSOLE_KEY
os.environ.setdefault("AWS_REGION", "us-west-2")
sys.path.insert(0, CONSOLE)

import yaml  # noqa: E402

import configgen  # noqa: E402
import kube as kube_mod  # noqa: E402
from jobs import Jobs, redact  # noqa: E402
import server  # noqa: E402

ARN = "arn:aws:secretsmanager:us-west-2:123456789012:secret:db-monitoring/mysql/monitor-AbCdEf"

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def good_draft():
    d = configgen.default_draft()
    d.update(aws_region="us-west-2", aws_account_id="123456789012", project_name="acme-dbmon")
    d["eks"].update(version="1.37", node_instance_type="m7i.large", vpc_id="vpc-0123", subnet_ids=["subnet-a", "subnet-b"])
    d["databases"] = [
        {"engine": "aurora-mysql", "name": "orders-db", "endpoint": "orders.cluster-x.us-west-2.rds.amazonaws.com",
         "port": 3306, "username": "monitor", "secret_arn": ARN, "grade": "silver"},
        {"engine": "redis", "name": "session-cache", "endpoint": "master.cache.example", "tls": True},
        {"engine": "oracle", "name": "erp", "endpoint": "erp.x.rds.amazonaws.com", "username": "monitor",
         "secret_arn": ARN, "service_name": "ERP"},
    ]
    d["alerting"]["email_endpoints"] = ["ops@example.com"]
    return d


def example():
    with open(os.path.join(REPO, "config.example.yaml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


class ConfigTests(unittest.TestCase):
    def test_tool_overview_lists_the_installed_mysql_client(self):
        self.assertIn("dbops-mysql", server.TOOLS)
        self.assertNotIn("mysql", server.TOOLS)

    def test_valid_draft_builds_deploy_config(self):
        d = good_draft()
        self.assertEqual(configgen.validate(d), [])
        cfg = yaml.safe_load(configgen.to_yaml(configgen.build(d, example())))
        # deploy.sh validate_config 필수 키
        for k in ("project_name", "aws_region", "aws_account_id"):
            self.assertTrue(cfg[k])
        self.assertEqual(cfg["eks"]["vpc_id"], "vpc-0123")
        self.assertEqual(cfg["eks"]["subnet_ids"], ["subnet-a", "subnet-b"])
        my = cfg["databases"]["aurora_mysql"][0]
        self.assertEqual((my["name"], my["port"], my["username"], my["password_secret_arn"], my["grade"]),
                         ("orders-db", 3306, "monitor", ARN, "silver"))
        rd = cfg["databases"]["elasticache_redis"][0]
        self.assertEqual((rd["port"], rd["tls_enabled"]), (6379, True))
        self.assertNotIn("auth_token_secret_arn", rd)
        self.assertEqual(cfg["databases"]["rds_oracle"][0]["service_name"], "ERP")
        self.assertEqual(cfg["monitoring"]["cloudwatch"]["mode"], "off")
        self.assertEqual(cfg["monitoring"]["cloudwatch"]["scope"], "declared")
        self.assertIs(cfg["monitoring"]["exporter_ha"], True)
        self.assertEqual(cfg["alerting"]["sns_topic_name"], "acme-dbmon-alerts")
        self.assertEqual(cfg["amp"]["workspace_name"], "acme-dbmon")
        # 예시의 나머지 키는 그대로 (deploy.sh가 기본값 없이 읽는 prometheus 리소스 등)
        self.assertEqual(cfg["prometheus"], example()["prometheus"])
        self.assertEqual(cfg["tags"]["Environment"], "lab")

    def test_cloudwatch_scope_default_legacy_draft_and_explicit_selection(self):
        d = good_draft()
        self.assertEqual(d["monitoring"]["cloudwatch_scope"], "declared")
        expected = configgen.to_yaml(configgen.build(d, example()))
        d["monitoring"].pop("cloudwatch_scope")
        self.assertEqual(configgen.validate(d), [])
        self.assertEqual(configgen.to_yaml(configgen.build(json.loads(json.dumps(d)), example())), expected)
        for scope in ("declared", "account"):
            with self.subTest(scope=scope):
                d["monitoring"]["cloudwatch_scope"] = scope
                self.assertEqual(configgen.shape_errors(d), [])
                self.assertEqual(configgen.validate(d), [])
                self.assertEqual(configgen.build(d, example())["monitoring"]["cloudwatch"]["scope"], scope)
        for scope in ("", "all", "Account", None, True, 1, [], {}):
            with self.subTest(invalid=scope):
                d["monitoring"]["cloudwatch_scope"] = scope
                for validate in (configgen.shape_errors, configgen.validate):
                    self.assertIn("monitoring.cloudwatch_scope", {e["field"] for e in validate(d)})

    def test_injection_shaped_values_rejected(self):
        d = good_draft()
        d["databases"][0]["username"] = "mon'itor"
        d["databases"][0]["endpoint"] = "db.example\nevil: 1"
        d["databases"][0]["port"] = 70000
        fields = {e["field"] for e in configgen.validate(d)}
        self.assertTrue({"databases[0].username", "databases[0].endpoint", "databases[0].port"} <= fields, fields)

    def test_backend_default_eks_and_validation(self):
        d = good_draft()
        cfg = configgen.build(d, example())
        self.assertEqual(cfg["backend"]["type"], "eks")
        self.assertEqual((cfg["backend"]["eks"]["retention"], cfg["backend"]["eks"]["prometheus_storage"]), ("15d", "100Gi"))
        self.assertIn("grafana_storage", cfg["backend"]["eks"])            # 예시의 나머지 값은 유지
        d["backend"].update(type="managed")
        self.assertEqual(configgen.build(d, example())["backend"]["type"], "managed")
        d["backend"].update(type="eks", retention="2 weeks", prometheus_storage="lots")
        self.assertTrue({"backend.retention", "backend.prometheus_storage"} <= {e["field"] for e in configgen.validate(d)})

    def test_amp_mirror_is_on_for_new_drafts_only_and_only_for_the_eks_backend(self):
        d = good_draft()
        self.assertIs(d["backend"]["amp_mirror"], True)                    # 새 설치: 켬
        self.assertEqual(configgen.validate(d), [])
        self.assertEqual(configgen.build(d, example())["backend"]["eks"]["amp_mirror"],
                         {"enabled": True, "workspace_name": "", "existing_workspace_id": "", "scope": "database"})
        d["backend"].pop("amp_mirror")                                      # 이 옵션 전에 저장한 초안: 끔
        self.assertIs(configgen.build(d, example())["backend"]["eks"]["amp_mirror"]["enabled"], False)
        d["backend"].update(type="managed", amp_mirror=True)                # managed 는 이미 AMP 를 쓴다
        self.assertIs(configgen.build(d, example())["backend"]["eks"]["amp_mirror"]["enabled"], False)
        d["backend"].update(type="eks", amp_mirror="yes")
        self.assertIn("backend.amp_mirror", {e["field"] for e in configgen.validate(d)})

    def test_managed_backend_requires_one_unambiguous_admin_group(self):
        d = good_draft()
        d["backend"]["type"] = "managed"
        self.assertIn("grafana.admin_groups", {e["field"] for e in configgen.validate(d)})
        d["grafana"]["admin_groups"] = ["group-admin"]
        self.assertEqual(configgen.validate(d), [])
        d["grafana"]["viewer_groups"] = ["group-admin"]
        self.assertIn("grafana", {e["field"] for e in configgen.validate(d)})

    def test_errors(self):
        d = good_draft()
        d["project_name"] = "Bad_Name"
        d["eks"]["subnet_ids"] = ["subnet-a"]
        d["databases"][0]["secret_arn"] = NOT_AN_ARN
        d["databases"].append(dict(d["databases"][0]))
        fields = {e["field"] for e in configgen.validate(d)}
        self.assertTrue({"project_name", "eks.subnet_ids", "databases[0].secret_arn", "databases[3].name"} <= fields, fields)

    def test_ha_needs_spare_node(self):
        d = good_draft()
        d["eks"].update(node_count=2, node_min=2, node_max=3)
        self.assertIn("eks.node_count", {e["field"] for e in configgen.validate(d)})
        d["monitoring"]["exporter_ha"] = False
        self.assertNotIn("eks.node_count", {e["field"] for e in configgen.validate(d)})

    def test_dynamodb_needs_cloudwatch(self):
        d = good_draft()
        d["databases"] = []
        d["dynamodb"] = True
        self.assertIn("monitoring.cloudwatch_mode", {e["field"] for e in configgen.validate(d)})
        d["monitoring"]["cloudwatch_mode"] = "essential"
        self.assertEqual(configgen.validate(d), [])
        cfg = configgen.build(d, example())
        self.assertEqual(len(cfg["databases"]["dynamodb"]), 1)
        self.assertTrue(cfg["monitoring"]["cloudwatch"]["namespaces"]["dynamodb"])

    def test_existing_ids_reused(self):
        gen = os.path.join(REPO, ".generated")
        made = not os.path.isdir(gen)
        os.makedirs(gen, exist_ok=True)
        p = os.path.join(gen, "amp-workspace-id")
        had = os.path.exists(p)
        old = open(p).read() if had else None
        try:
            with open(p, "w") as f:
                f.write("ws-test-123\n")
            d = good_draft()
            d["backend"]["type"] = "managed"          # AMP ID 재사용은 managed 백엔드에서만
            server.DEPLOYED.write_text(json.dumps({k: d[k] for k in ("project_name", "aws_region", "aws_account_id")}))
            self.assertEqual(server.render_config(d)["amp"]["existing_workspace_id"], "ws-test-123")
            d["project_name"] = "other-project"     # 설정을 바꾼 뒤에는 이전 워크스페이스를 넘기지 않는다
            self.assertEqual(server.render_config(d)["amp"]["existing_workspace_id"], "")
            server.DEPLOYED.unlink()
        finally:
            if had:
                open(p, "w").write(old)
            else:
                os.remove(p)
            if made:
                shutil.rmtree(gen, ignore_errors=True)

    def test_deploy_sh_reads_generated_config(self):
        """deploy.sh load_config/validate_config를 만든 config로 그대로 실행 (yq 필요, AWS 호출 없음)."""
        if not shutil.which("yq"):
            self.skipTest("yq 없음")
        src = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        import re
        fns = "".join(re.search(rf"^{n}\(\) \{{\n.*?^\}}\n", src, re.S | re.M).group(0)
                      for n in ("_yq_bool", "load_config", "validate_config"))
        cfg = os.path.join(TMP, "cfg.yaml")
        with open(cfg, "w") as f:
            f.write(configgen.to_yaml(configgen.build(good_draft(), example())))
        script = ('log_info(){ echo "I:$*"; }; log_warn(){ echo "W:$*"; }; log_error(){ echo "E:$*" >&2; }; '
                  'log_step(){ :; }; log_detail(){ :; }\n' + fns +
                  f'CONFIG_FILE="{cfg}" SCRIPT_DIR="{REPO}"\nset -euo pipefail\nload_config\nvalidate_config\n'
                  'echo "PROJECT=$PROJECT_NAME EKS=$EKS_CLUSTER_NAME"\n')
        r = _run(["bash", "-c", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        self.assertIn("PROJECT=acme-dbmon EKS=db-monitoring-eks", r.stdout)
        self.assertIn("Metrics backend / 지표 백엔드: eks", r.stdout)
        self.assertIn("AI 장애 대응용 지표 미러: 켬 (범위 database)", r.stdout)   # 새 초안의 기본값이 deploy.sh 까지 닿는다


class DeployScriptTests(unittest.TestCase):
    def test_amp_uploads_use_files_not_arguments(self):
        """AMP 규칙·Alertmanager 업로드는 fileb://로. base64를 인자로 넘기면 Linux의 인자 하나당 128KB 제한
        (MAX_ARG_STRLEN)에 걸려 recording rule 516개 단계가 'Argument list too long'으로 실패한다 (2026-11-04 실측)."""
        src = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        self.assertNotIn('--data "$(base64', src)
        self.assertGreaterEqual(src.count('--data "fileb://'), 4)       # amp_put_rule_ns / amp_put_alertmanager (create·put)


    def test_sg_rules_recorded_and_revoked_by_id(self):
        """deploy.sh는 자기가 추가한 SG 규칙 ID만 기록하고, cleanup.sh는 기록이 있으면 그 ID만 지운다
        (기존 클러스터의 고객 앱 DB 접근 규칙을 지우지 않기 위해)."""
        dep = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        cln = open(os.path.join(REPO, "cleanup.sh"), encoding="utf-8").read()
        self.assertIn('scripts/configure-network.py', dep)
        i = cln.index('if [[ -f "${GENERATED_DIR}/sg-rules-created" ]]')
        self.assertNotIn("for port in 3306 5432 1433 6379", cln)  # 소유권 없는 포트별 일괄 삭제 금지
        self.assertIn("--security-group-rule-ids", cln[i:i + 800])

    def test_reused_own_workspace_keeps_ownership(self):
        """콘솔은 재배포 때 .generated의 AMP ID를 existing_workspace_id로 넘긴다. deploy_amp가 그것을 '남의 것'으로 바꾸면
        cleanup이 AMP를 남긴다 (2026-11-04 실측). 이전 실행이 만든 같은 ID면 소유권을 유지해야 한다."""
        import re
        src = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        fn = re.search(r"^deploy_amp\(\) \{\n.*?^\}\n", src, re.S | re.M).group(0)
        for prev_id, prev_own, want in (("ws-1", "true", "true"), ("ws-1", "false", "false"), ("ws-other", "true", "false"), (None, None, "false")):
            d = tempfile.mkdtemp()
            os.makedirs(os.path.join(d, ".generated"))
            if prev_id:
                open(os.path.join(d, ".generated", "amp-workspace-id"), "w").write(prev_id + "\n")
                open(os.path.join(d, ".generated", "amp-created-by-us"), "w").write(prev_own + "\n")
            script = ('log_step(){ :; }; log_info(){ :; }; log_detail(){ :; }\n' + fn +
                      f'SCRIPT_DIR="{d}" AMP_EXISTING_ID=ws-1 AWS_REGION=r\nset -euo pipefail\ndeploy_amp\n'
                      'cat "$SCRIPT_DIR/.generated/amp-created-by-us"\n')
            r = _run(["bash", "-c", script], capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), want, (prev_id, prev_own, r.stderr))

    def test_mysql_sql_exporter_dsn_is_url_form(self):
        """sql_exporter(xo/dburl)는 mysql://user:pw@host:port/ 형식만 읽는다. tcp(host:port)는 'invalid port' 오류로
        사이드카가 실패하고, readiness가 Pod 전체를 NotReady로 만들어 MySQL 지표가 모두 빠진다 (2026-11-04 실측)."""
        src = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        self.assertNotIn("@tcp(${endpoint}", src)
        self.assertEqual(src.count("@${endpoint}:${port}/?timeout=5s"), 2)

    def test_alertmanager_sns_config_has_no_region_field(self):
        """AMP Alertmanager는 sns_configs[].region을 거부한다(ValidationException, 2026-11-04 실측). 리전은 sigv4.region에만."""
        import re
        src = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        blocks = re.findall(r"sns_configs:\n(.*?)(?=\n    - name:|\nEOF|\n[A-Z]+\n)", src, re.S)
        self.assertTrue(blocks)
        for b in blocks:
            self.assertNotRegex(b, r"\n          region:")
            self.assertRegex(b, r"sigv4:\n\s+region:")


class JobTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.jobs = Jobs(self.dir, REPO)

    def wait(self, jid, t=10):
        end = time.time() + t
        while time.time() < end:
            j = self.jobs.get(jid)
            if j["status"] not in ("running", "cancelling"):
                return j
            time.sleep(0.1)
        self.fail("job did not finish")

    def test_runs_and_redacts(self):
        j = self.jobs.start("t", "t", ["bash", "-c", 'echo "[STEP] Deploying X"; echo "password=hunter2 db://u:p@h"; '
                                                     'echo "postgresql://exporter:S3cr3t@db:5432/x"; echo "$SECRET_IN"; exit 3'],
                            env={"SECRET_IN": FAKE_LEAK_VALUE}, secret_values=(FAKE_LEAK_VALUE,))
        done = self.wait(j["id"])
        self.assertEqual((done["status"], done["exit_code"]), ("failed", 3))
        self.assertEqual(done["step"], "Deploying X")
        log = self.jobs.log(j["id"])["text"]
        for leaked in ("hunter2", "S3cr3t", FAKE_LEAK_VALUE):
            self.assertNotIn(leaked, log)
        self.assertIn("password=***", log)

    def test_one_at_a_time_and_cancel(self):
        j = self.jobs.start("t", "t", ["bash", "-c", "sleep 30"])
        with self.assertRaises(RuntimeError):
            self.jobs.start("t", "t", ["true"])
        self.jobs.cancel(j["id"])
        self.assertEqual(self.wait(j["id"])["status"], "cancelled")

    def test_log_offset(self):
        j = self.jobs.start("t", "t", ["bash", "-c", "echo one; echo two"])
        self.wait(j["id"])
        first = self.jobs.log(j["id"], 0)
        self.assertEqual(self.jobs.log(j["id"], first["next"])["text"], "")

    def test_restart_sees_live_job(self):
        j = self.jobs.start("t", "t", ["bash", "-c", "sleep 20"])
        again = Jobs(self.dir, REPO)          # 콘솔을 다시 켠 것처럼
        self.assertEqual(again.running(), j["id"])
        with self.assertRaises(RuntimeError):
            again.start("t", "t", ["true"])
        self.jobs.cancel(j["id"])
        self.assertEqual(self.wait(j["id"])["status"], "cancelled")

    def test_child_env_has_no_console_token(self):
        os.environ["CONSOLE_TOKEN"] = FAKE_CONSOLE_KEY
        j = self.jobs.start("t", "t", ["bash", "-c", 'echo "tok=[${CONSOLE_TOKEN:-none}]"'])
        self.wait(j["id"])
        self.assertIn("tok=[none]", self.jobs.log(j["id"])["text"])

    def test_bad_id(self):
        with self.assertRaises(ValueError):
            self.jobs.log("../../etc/passwd")

    def test_redact_aws_key(self):
        self.assertNotIn(FAKE_AWS_KEY_ID, redact(f"key {FAKE_AWS_KEY_ID} x"))


class KubeTests(unittest.TestCase):
    def test_patch_sets_one_language(self):
        k = kube_mod.Kube(tempfile.mkdtemp(), "us-west-2")
        calls = []
        k.run = lambda cluster, args, timeout=60: calls.append(args) or ""
        k.set_language("app-eks", "deployment", "shop", "order-api", "python")
        patch = json.loads(calls[0][-1])["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(patch["instrumentation.opentelemetry.io/inject-python"], "true")
        self.assertIsNone(patch["instrumentation.opentelemetry.io/inject-java"])   # 다른 언어 주석은 지운다
        k.set_language("app-eks", "deployment", "shop", "order-api", None)
        self.assertTrue(all(v is None for v in json.loads(calls[1][-1])["spec"]["template"]["metadata"]["annotations"].values()))
        for bad in (("pod", "shop", "x", "python"), ("deployment", "Shop;rm", "x", "python"), ("deployment", "shop", "x", "ruby")):
            with self.assertRaises(ValueError):
                k.set_language("app-eks", *bad)

    def test_workloads_parse(self):
        k = kube_mod.Kube(tempfile.mkdtemp(), "us-west-2")
        items = {"items": [
            {"kind": "Deployment", "metadata": {"namespace": "shop", "name": "order-api"},
             "spec": {"replicas": 2, "template": {"metadata": {"annotations": {
                 "instrumentation.opentelemetry.io/inject-python": "true"}}, "spec": {"containers": [{"image": "x:1"}]}}},
             "status": {"readyReplicas": 2}},
            {"kind": "DaemonSet", "metadata": {"namespace": "kube-system", "name": "aws-node"}, "spec": {"template": {}}},
        ]}
        k.run = lambda cluster, args, timeout=60: json.dumps(items)
        w = k.workloads("app-eks")
        self.assertEqual([(x["name"], x["languages"], x["ready"], x["desired"]) for x in w], [("order-api", ["python"], 2, 2)])


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}", "X-Console-Token": FAKE_CONSOLE_KEY}
        h.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"), dict(r.getheaders()))
        c.close()
        return out

    def test_security(self):
        self.assertEqual(self.req("GET", "/api/draft", headers={"X-Console-Token": "wrong"})[0], 401)
        self.assertEqual(self.req("GET", "/api/draft", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.req("GET", "/api/draft", headers={"Origin": "https://evil.example"})[0], 401)
        status, _, headers = self.req("GET", "/api/draft")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))

    def test_draft_roundtrip_and_yaml(self):
        status, out, _ = self.req("POST", "/api/draft", {"draft": good_draft()})
        self.assertEqual((status, out["errors"]), (200, []))
        status, out, _ = self.req("GET", "/api/config.yaml")
        self.assertEqual(status, 200)
        self.assertEqual(yaml.safe_load(out["yaml"])["databases"]["aurora_mysql"][0]["name"], "orders-db")

    def test_cloudwatch_scope_roundtrip_and_console_config_rewrite(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temporary:
            from pathlib import Path
            root = Path(temporary)
            with patch.object(server, "DATA", root), patch.object(server, "DRAFT", root / "draft.json"), \
                    patch.object(server, "CONFIG", root / "config.yaml"):
                d = good_draft()
                d["monitoring"]["cloudwatch_scope"] = "account"
                self.assertEqual(self.req("POST", "/api/draft", {"draft": d})[0], 200)
                saved = self.req("GET", "/api/draft")[1]["draft"]
                self.assertEqual(saved["monitoring"]["cloudwatch_scope"], "account")
                saved["monitoring"]["default_grade"] = "silver"
                self.assertEqual(self.req("POST", "/api/draft", {"draft": saved})[0], 200)
                server.write_config(server.load_draft())
                self.assertEqual(yaml.safe_load(server.CONFIG.read_text(encoding="utf-8"))["monitoring"]["cloudwatch"]["scope"], "account")
                expected = configgen.to_yaml(server.render_config(good_draft()))
                saved["monitoring"].pop("cloudwatch_scope")
                saved["monitoring"]["default_grade"] = "gold"
                self.assertEqual(self.req("POST", "/api/draft", {"draft": saved})[0], 200)
                server.write_config(server.load_draft())
                self.assertEqual(server.CONFIG.read_text(encoding="utf-8"), expected)
                self.assertEqual(server.load_draft()["monitoring"]["cloudwatch_scope"], "declared")
                persisted = server.DRAFT.read_bytes()
                before_sha = hashlib.sha256(persisted).hexdigest()
                saved["monitoring"]["cloudwatch_scope"] = "all"
                self.assertEqual(self.req("POST", "/api/draft", {"draft": saved})[0], 400)
                self.assertEqual(server.DRAFT.read_bytes(), persisted)
                self.assertEqual(hashlib.sha256(server.DRAFT.read_bytes()).hexdigest(), before_sha)
                self.assertEqual(self.req("GET", "/api/draft")[1]["draft"]["monitoring"]["cloudwatch_scope"], "declared")

    def test_destructive_needs_confirm(self):
        self.req("POST", "/api/draft", {"draft": good_draft()})
        started = []
        orig, orig_eks, orig_pf = server.JOBS.start, server.eks_active, server.preflight
        server.JOBS.start = lambda *a, **k: started.append(a) or {"id": "x"}
        server.eks_active = lambda d: False
        server.preflight = lambda d: []
        try:
            self.assertEqual(self.req("POST", "/api/deploy", {"dry_run": False, "confirm": "nope"})[0], 400)
            self.assertEqual(self.req("POST", "/api/cleanup", {"dry_run": False})[0], 400)
            self.assertEqual(started, [])
            self.assertEqual(self.req("POST", "/api/deploy", {"dry_run": True})[0], 202)
            self.assertEqual(started[-1][2][:4], ["bash", "deploy.sh", "--config", os.path.join(TMP, "config.yaml")])
            self.assertIn("--dry-run", started[-1][2])
            self.assertEqual(self.req("POST", "/api/deploy", {"dry_run": False, "confirm": "acme-dbmon"})[0], 202)
            self.assertNotIn("--dry-run", started[-1][2])
        finally:
            server.JOBS.start, server.eks_active, server.preflight = orig, orig_eks, orig_pf

    def test_preflight_blocks_existing_prometheus(self):
        """기존 클러스터에 다른 Prometheus(helm release prometheus)가 있으면 배포 전에 막는다 (2026-11-04 실측)."""
        class FakeKube:
            def __init__(self, ns): self.ns = ns
            def run(self, cluster, args, timeout=60):
                if "pvc" in args:
                    return json.dumps({"spec": {"resources": {"requests": {"storage": "10Gi"}}}})
                if self.ns is None:
                    raise server.KubeError('Error from server (NotFound): clusterroles "prometheus-server" not found')
                return self.ns
        d = good_draft()
        d["eks"]["mode"] = "existing"
        orig = server.kube
        try:
            server.kube = lambda: FakeKube("observability")
            self.assertEqual([i["severity"] for i in server.preflight(d)], ["error"])
            server.kube = lambda: FakeKube(None)
            self.assertEqual(server.preflight(d), [])
            server.kube = lambda: FakeKube("db-monitoring")      # 이 플랫폼이 이미 설치한 것: 다시 배포 가능
            self.assertEqual(server.preflight(d), [])
        finally:
            server.kube = orig

    def test_cleanup_never_deletes_existing_cluster(self):
        """기존 클러스터 모드: --force 없이 '계속=y, EKS 삭제=n'으로 답한다. 새로 만들기 모드만 EKS 삭제=y."""
        seen = []
        orig = server.JOBS.start
        server.JOBS.start = lambda *a, **k: seen.append((a, k)) or {"id": "x"}
        try:
            d = good_draft()
            d["eks"]["mode"] = "existing"
            self.req("POST", "/api/draft", {"draft": d})
            self.assertEqual(self.req("POST", "/api/cleanup", {"dry_run": False, "confirm": "acme-dbmon"})[0], 202)
            (a, k), = seen
            self.assertNotIn("--force", a[2])
            self.assertEqual(k["stdin_text"], "y\nn\n")
            d["eks"]["mode"] = "create"
            self.req("POST", "/api/draft", {"draft": d})
            # '새로 만들기'여도 콘솔이 만든 표시가 없으면(같은 이름의 남의 클러스터) 지우지 않는다
            self.req("POST", "/api/cleanup", {"dry_run": False, "confirm": "acme-dbmon"})
            self.assertEqual(seen[-1][1]["stdin_text"], "y\nn\n")
            server.OWNED_EKS.write_text("db-monitoring-eks|us-west-2|123456789012\n")
            self.req("POST", "/api/cleanup", {"dry_run": False, "confirm": "acme-dbmon"})
            self.assertEqual(seen[-1][1]["stdin_text"], "y\ny\n")
            self.req("POST", "/api/cleanup", {"dry_run": False, "confirm": "acme-dbmon", "delete_eks": False})
            self.assertEqual(seen[-1][1]["stdin_text"], "y\nn\n")
            self.req("POST", "/api/cleanup", {"dry_run": True})          # dry-run은 EKS 질문 하나만
            self.assertEqual(seen[-1][1]["stdin_text"], "y\n")
        finally:
            server.JOBS.start = orig
            server.OWNED_EKS.unlink(missing_ok=True)

    def test_create_mode_refuses_foreign_cluster_with_same_name(self):
        d = good_draft()
        orig = server.eks_active
        try:
            server.eks_active = lambda x: True
            self.assertEqual([i["severity"] for i in server.preflight(d) if "이미 있습니다" in i["message"]], ["error"])
            server.OWNED_EKS.write_text("db-monitoring-eks|us-west-2|123456789012\n")
            self.assertFalse([i for i in server.preflight(d) if "이미 있습니다" in i["message"]])
        finally:
            server.eks_active = orig
            server.OWNED_EKS.unlink(missing_ok=True)

    def test_bad_draft_shape_is_rejected(self):
        self.assertEqual(self.req("POST", "/api/draft", {"draft": {"eks": "oops"}})[0], 400)
        self.assertEqual(self.req("GET", "/api/draft")[0], 200)     # 저장되지 않았으니 화면이 깨지지 않는다

    def test_cleanup_sh_confirm_reads_answers_in_order(self):
        """cleanup.sh의 confirm()이 콘솔이 넣은 답을 순서대로 읽는지 (질문: 계속? → EKS 삭제?)."""
        import re
        src = open(os.path.join(REPO, "cleanup.sh"), encoding="utf-8").read()
        fn = re.search(r"^confirm\(\) \{\n.*?^\}\n", src, re.S | re.M).group(0)
        script = ('YELLOW= NC= FORCE=false\n' + fn + 'confirm "proceed?" && echo P=yes || echo P=no\n'
                  'confirm "delete eks?" && echo E=yes || echo E=no\n')
        r = _run(["bash", "-c", script], input="y\nn\n", capture_output=True, text=True)
        self.assertIn("P=yes", r.stdout)
        self.assertIn("E=no", r.stdout)

    def test_monitoring_user_never_logs_passwords(self):
        self.req("POST", "/api/draft", {"draft": good_draft()})
        seen = []
        orig = server.JOBS.start
        server.JOBS.start = lambda *a, **k: seen.append((a, k)) or {"id": "x"}
        try:
            status, _, _ = self.req("POST", "/api/monitoring-user", {
                "engine": "aurora-mysql", "host": "orders.cluster-x.rds.amazonaws.com", "admin_user": "admin",
                "admin_password": FAKE_ADMIN_PW, "monitor_user": "monitor"})
            self.assertEqual(status, 202)
            (args, kw), = seen
            self.assertNotIn(FAKE_ADMIN_PW, json.dumps(args))                  # 인자·제목에 암호 없음
            self.assertEqual(kw["env"]["ADMIN_PASSWORD"], FAKE_ADMIN_PW)        # 환경 변수로만
            self.assertIn(FAKE_ADMIN_PW, kw["secret_values"])                   # 로그에서 지울 값
            self.assertEqual(self.req("POST", "/api/monitoring-user", {"engine": "oracle", "host": "x"})[0], 400)
        finally:
            server.JOBS.start = orig

    def test_unknown(self):
        self.assertEqual(self.req("GET", "/api/nope")[0], 404)
        self.assertEqual(self.req("POST", "/api/addons/app-signals/deploy", {"clusters": []})[0], 400)


if __name__ == "__main__":
    unittest.main()
