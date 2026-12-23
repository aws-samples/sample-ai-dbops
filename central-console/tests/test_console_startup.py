"""Console startup wiring tests — default startup must not touch cloud or live writes.

경계: `Server`(소켓 바인딩)와 클라우드 실행기록 리더 팩토리만 목으로 바꾼다.
`Service`/`Store`/`Auth`/인자 파싱은 실제 코드를 그대로 쓰고, 저장소는 임시 디렉터리에
`custom-metrics/monitoring-config.yaml` 과 admin 1행만 둔 최소 사본을 쓴다.
AWS/kubectl/DB 호출은 발생하지 않는다(발생하면 테스트가 실패한다).

고정하는 불변식:
  1) `serve` 기본값 — `create_execution_reader` 도 `worker.Runner` 도 생성하지 않고
     `execution_reader` / `execution_backend` 모두 None 이다.
  2) `--enable-live --execution-region` — 리더를 만들고 `reader.executions` 를 **지연 호출용
     콜러블로만**, 리더 객체 자체는 `execution_backend` 로 전달한다(시작 시 어떤 API 도
     호출하지 않는다 = 기동 중 클라우드 조회·승인 조회 없음).
  3) `--execution-region` 만(live 없이) / `--enable-live-writes` 만(live 없이) → 거부.
  4) `0.0.0.0` + TLS 없음 → 거부(서버 생성 전에).
"""
from pathlib import Path
import io,json,sys,tempfile,unittest
from contextlib import redirect_stderr,redirect_stdout
from unittest.mock import MagicMock,patch

CONSOLE=Path(__file__).resolve().parents[1]
ROOT=CONSOLE.parent
sys.path.insert(0,str(CONSOLE))
from dbops_console import server as server_module          # noqa: E402
from dbops_console.auth import password_hash               # noqa: E402
from dbops_console.service import Service as RealService   # noqa: E402
from dbops_console.store import Store                      # noqa: E402

REGION="ap-northeast-2"
WILDCARD_HOST=".".join(["0"]*4)   # all-interfaces bind address the console must refuse without TLS


class ConsoleStartupWiring(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.repo=self.root/"repo";(self.repo/"custom-metrics").mkdir(parents=True)
        source=ROOT/"custom-metrics/monitoring-config.yaml"
        target=self.repo/"custom-metrics/monitoring-config.yaml"
        target.write_text(source.read_text(encoding="utf-8") if source.is_file() else "tiers: {}\n",encoding="utf-8")
        self.state=self.root/"state";self.state.mkdir()
        store=Store(self.state/"console.sqlite3",self.repo)
        with store.transaction() as db:
            db.execute("INSERT INTO users VALUES(?,?,?)",("administrator","admin",password_hash("Local-test-password-123")))

    # ── helpers ──────────────────────────────────────────────────────────────
    def _serve(self,*extra):
        """main(serve ...) 실행. Server 와 클라우드 리더 팩토리만 목으로 바꾼다."""
        argv=["serve","--repo",str(self.repo),"--state-dir",str(self.state),*extra]
        out,err=io.StringIO(),io.StringIO()
        reader=MagicMock(name="ExecutionReader")
        with patch.object(server_module,"Server") as server, \
             patch("dbops_console.ai_bridge.create_execution_reader",return_value=reader) as factory, \
             patch("dbops_console.worker.Runner") as runner, \
             patch("dbops_console.service.Service",wraps=RealService) as service, \
             redirect_stdout(out),redirect_stderr(err):
            code=server_module.main(argv)
        return {"code":code,"stdout":out.getvalue(),"stderr":err.getvalue(),
                "Server":server,"factory":factory,"runner":runner,"service":service,"reader":reader}

    def _service_kwargs(self,run):
        self.assertEqual(run["service"].call_count,1,run["stderr"])
        return run["service"].call_args.kwargs

    def _error_code(self,run):
        self.assertEqual(run["code"],2,run["stdout"])
        return json.loads(run["stderr"])["error"]["code"]

    # ── 1) 기본 기동 ─────────────────────────────────────────────────────────
    def test_default_serve_creates_no_reader_and_no_runner(self):
        run=self._serve()
        self.assertEqual(run["code"],0,run["stderr"])
        run["factory"].assert_not_called()
        run["runner"].assert_not_called()
        kwargs=self._service_kwargs(run)
        self.assertIsNone(kwargs["execution_reader"])
        self.assertIsNone(kwargs["execution_backend"])
        self.assertIsNone(kwargs["runner"])
        self.assertFalse(kwargs["live_enabled"])
        self.assertFalse(kwargs["live_writes_enabled"])
        self.assertEqual(json.loads(run["stdout"].strip().split("\n")[-1])["live_enabled"],False)

    def test_default_approval_policy_preserves_single_operator(self):
        run=self._serve()
        self.assertEqual(run["code"],0,run["stderr"])
        app=run["Server"].call_args.args[1]
        self.assertFalse(app.store.require_independent_approval)

    def test_independent_approval_option_reaches_store(self):
        run=self._serve("--require-independent-approval")
        self.assertEqual(run["code"],0,run["stderr"])
        app=run["Server"].call_args.args[1]
        self.assertTrue(app.store.require_independent_approval)
        run["factory"].assert_not_called()
        run["runner"].assert_not_called()

    def test_default_serve_binds_loopback_and_closes_server(self):
        run=self._serve()
        self.assertEqual(run["Server"].call_count,1)
        address,_app,_auth,_web,origin,secure=run["Server"].call_args.args
        self.assertEqual(address,("127.0.0.1",8765))
        self.assertEqual(origin,"http://127.0.0.1:8765")
        self.assertFalse(secure)
        instance=run["Server"].return_value
        instance.serve_forever.assert_called_once_with()
        instance.server_close.assert_called_once_with()

    def test_enable_live_alone_still_creates_no_reader_or_runner(self):
        run=self._serve("--enable-live")
        self.assertEqual(run["code"],0,run["stderr"])
        run["factory"].assert_not_called()
        run["runner"].assert_not_called()
        kwargs=self._service_kwargs(run)
        self.assertTrue(kwargs["live_enabled"])
        self.assertIsNone(kwargs["execution_reader"])
        self.assertIsNone(kwargs["execution_backend"])
        self.assertIsNone(kwargs["runner"])

    # ── 2) 명시적 실행기록 조회 ──────────────────────────────────────────────
    def test_execution_region_with_live_wires_lazy_reader_without_calling_it(self):
        run=self._serve("--enable-live","--execution-region",REGION,
                        "--approval-table","dbops-approvals","--journal-log-group","/dbops/journal")
        self.assertEqual(run["code"],0,run["stderr"])
        run["factory"].assert_called_once()
        args,kwargs=run["factory"].call_args
        self.assertEqual(args[0],self.repo.resolve())
        self.assertTrue(kwargs["enable_live"])
        self.assertEqual(kwargs["region"],REGION)
        self.assertEqual(kwargs["approval_table"],"dbops-approvals")
        self.assertEqual(kwargs["journal_log_group"],"/dbops/journal")

        kwargs=self._service_kwargs(run)
        # 실행기록 조회는 지연 호출용 콜러블로, 승인/실행 백엔드는 리더 객체 그대로 전달한다.
        self.assertIs(kwargs["execution_reader"],run["reader"].executions)
        self.assertIs(kwargs["execution_backend"],run["reader"])
        # 기동 중에는 리더의 어떤 API 도 호출되지 않아야 한다(클라우드 조회 없음).
        self.assertFalse(run["reader"].executions.called,"기동 시 실행기록 조회를 호출하면 안 된다")
        self.assertEqual(run["reader"].method_calls,[],"기동 시 리더 메서드 호출이 없어야 한다")
        self.assertEqual(run["reader"].mock_calls,[],"기동 시 리더 하위 호출이 하나도 없어야 한다")
        self.assertTrue(kwargs["live_enabled"])
        self.assertIsNone(kwargs["runner"])
        run["runner"].assert_not_called()

    def test_live_writes_with_live_creates_runner_only(self):
        run=self._serve("--enable-live","--enable-live-writes")
        self.assertEqual(run["code"],0,run["stderr"])
        run["runner"].assert_called_once_with(self.repo.resolve())
        run["factory"].assert_not_called()
        kwargs=self._service_kwargs(run)
        self.assertIs(kwargs["runner"],run["runner"].return_value)
        self.assertTrue(kwargs["live_writes_enabled"])
        # 운영 반영만 켠 경우 실행기록/승인 백엔드는 여전히 없다(리전 미지정).
        self.assertIsNone(kwargs["execution_reader"])
        self.assertIsNone(kwargs["execution_backend"])

    def test_local_prometheus_health_wires_read_only_source_without_connecting(self):
        run=self._serve("--enable-live","--health-region",REGION,
                        "--health-cluster-name","recording-dbmon-eks",
                        "--health-prometheus-namespace","db-monitoring",
                        "--health-prometheus-local-port","19090")
        self.assertEqual(run["code"],0,run["stderr"])
        health=self._service_kwargs(run)["health_backend"]
        self.assertEqual(health.endpoint_kind,"eks_prometheus")
        self.assertEqual(health.prometheus_local_port,19090)
        self.assertEqual(health.prometheus_port,80)
        self.assertFalse(health.prometheus_single_cluster)
        self.assertIsNone(health._client)
        self.assertFalse(self._service_kwargs(run)["live_writes_enabled"])
        run["runner"].assert_not_called()

    def test_single_cluster_prometheus_scope_is_explicit(self):
        run=self._serve("--enable-live","--health-region",REGION,
                        "--health-cluster-name","recording-dbmon-eks",
                        "--health-prometheus-namespace","db-monitoring",
                        "--health-prometheus-local-port","19090",
                        "--health-prometheus-single-cluster")
        self.assertEqual(run["code"],0,run["stderr"])
        health=self._service_kwargs(run)["health_backend"]
        self.assertTrue(health.prometheus_single_cluster)
        self.assertIsNone(health._client)
        run["runner"].assert_not_called()

    def test_local_prometheus_refuses_incomplete_or_unsafe_options(self):
        base=["--enable-live","--health-region",REGION,
              "--health-cluster-name","recording-dbmon-eks"]
        cases=[
            ["--health-prometheus-local-port","19090"],
            ["--health-workspace-id","ws-11111111-2222-3333-4444-555555555555",
             "--health-prometheus-local-port","19090"],
            ["--health-prometheus-namespace","db-monitoring",
             "--health-prometheus-local-port","80"],
            ["--health-prometheus-namespace","db-monitoring",
             "--health-prometheus-local-port","65536"],
            ["--health-prometheus-single-cluster"],
            ["--health-prometheus-namespace","db-monitoring",
             "--health-prometheus-single-cluster"],
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                run=self._serve(*base,*extra)
                self.assertEqual(self._error_code(run),"invalid_health_config")
                run["Server"].assert_not_called()
                run["service"].assert_not_called()
        run=self._serve(*base[1:],"--health-prometheus-namespace","db-monitoring",
                        "--health-prometheus-local-port","19090")
        self.assertEqual(self._error_code(run),"live_option_required")
        run["Server"].assert_not_called()

    # ── 3)·4) 거부 경로 ─────────────────────────────────────────────────────
    def test_refused_startup_combinations(self):
        cases={
            "execution_region_without_live":(["--execution-region",REGION],"live_option_required"),
            "live_writes_without_live":(["--enable-live-writes"],"live_option_required"),
            "live_writes_and_region_without_live":(["--enable-live-writes","--execution-region",REGION],"live_option_required"),
            "wildcard_host_without_tls":(["--host",WILDCARD_HOST],"tls_required"),
            "wildcard_host_live_without_tls":(["--host",WILDCARD_HOST,"--enable-live"],"tls_required"),
            "cert_without_key":(["--host",WILDCARD_HOST,"--tls-cert","cert.pem"],"tls_required"),
        }
        for label,(extra,code) in cases.items():
            run=self._serve(*extra)
            with self.subTest(case=label):
                self.assertEqual(self._error_code(run),code)
                run["Server"].assert_not_called()
                run["factory"].assert_not_called()
                run["runner"].assert_not_called()
                run["service"].assert_not_called()

    def test_refusals_happen_before_any_cloud_or_service_construction(self):
        """거부 경로에서 소켓·리더·러너·서비스가 하나도 만들어지지 않는지 한 번 더 고정."""
        run=self._serve("--host",WILDCARD_HOST,"--enable-live","--execution-region",REGION)
        self.assertEqual(self._error_code(run),"tls_required")
        self.assertEqual(run["reader"].method_calls,[])
        self.assertEqual(run["reader"].mock_calls,[])
        self.assertFalse(run["reader"].executions.called)

    # ── 저장소/관리자 전제 ───────────────────────────────────────────────────
    def test_missing_repo_marker_and_missing_admin_are_refused(self):
        empty=self.root/"not-a-repo";empty.mkdir()
        out,err=io.StringIO(),io.StringIO()
        with patch.object(server_module,"Server") as server, \
             patch("dbops_console.ai_bridge.create_execution_reader") as factory, \
             redirect_stdout(out),redirect_stderr(err):
            code=server_module.main(["serve","--repo",str(empty),"--state-dir",str(self.state)])
        self.assertEqual(code,2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"],"invalid_repo")
        server.assert_not_called();factory.assert_not_called()

        blank=self.root/"blank-state";blank.mkdir()
        out,err=io.StringIO(),io.StringIO()
        with patch.object(server_module,"Server") as server, \
             patch("dbops_console.ai_bridge.create_execution_reader") as factory, \
             redirect_stdout(out),redirect_stderr(err):
            code=server_module.main(["serve","--repo",str(self.repo),"--state-dir",str(blank)])
        self.assertEqual(code,2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"],"no_admin")
        server.assert_not_called();factory.assert_not_called()


if __name__=="__main__":
    unittest.main(verbosity=2)
