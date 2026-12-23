"""Live runner command boundary tested exclusively with mocked subprocess."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys,tempfile,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from dbops_console.worker import Runner
from dbops_console.errors import ConsoleError

class RunnerBoundary(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name);self.runner=Runner(self.root)
        (self.root/"config.yaml").write_text("{}",encoding="utf8")
        (self.root/"custom-metrics").mkdir()
        (self.root/"custom-metrics/monitoring-config.yaml").write_text("deployment:\n  namespace: db-monitoring\n",encoding="utf8")
    def test_allowed_commands_use_argv_and_no_shell(self):
        for argv in (["bash","scripts/central-sync.sh","status","mysql"],["bash","scripts/deploy-custom-metrics.sh","update","--tier","realtime","--engine","mysql"],["kubectl","-n","db-monitoring","get","configmap","prometheus-server","-o","json"]):
            with self.subTest(argv=argv),patch("dbops_console.worker.subprocess.run",return_value=SimpleNamespace(returncode=0,stdout="observed",stderr="")) as run:
                out=self.runner(argv,cwd=str(self.root),timeout=60)
                self.assertEqual(out["returncode"],0);self.assertFalse(run.call_args.kwargs["shell"]);self.assertEqual(run.call_args.args[0],argv)
    def test_daily_reporting_publish_is_version_pinned_and_production_only(self):
        script="ai-agent/setup/daily-reporting-sync.sh"
        version="console-"+"a"*32
        for action in ("publish","verify"):
            argv=["bash",script,action,"--version",version]
            with self.subTest(action=action),patch("dbops_console.worker.subprocess.run",return_value=SimpleNamespace(returncode=0,stdout="ok",stderr="")) as run:
                self.assertEqual(self.runner(argv,cwd=self.root,timeout=120)["returncode"],0)
                self.assertEqual(run.call_args.args[0],argv)
                self.assertFalse(run.call_args.kwargs["shell"])
                self.assertEqual(run.call_args.kwargs["env"]["NAMESPACE"],"db-monitoring")
        for argv in (["bash",script,"publish","--version","console-"+"a"*31],
                     ["bash",script,"status"],
                     ["bash",script,"publish","--version",version,"--extra"],
                     ["bash",script,"publish","--version",version+"; echo unsafe"]):
            with self.subTest(argv=argv),patch("dbops_console.worker.subprocess.run") as run:
                with self.assertRaises(ConsoleError):self.runner(argv,cwd=self.root,timeout=120)
                run.assert_not_called()
        with patch.dict("os.environ",{"DBOPS_KUBE_PIN_REJECTED":"1","KUBECONFIG":"old-live"}),patch("dbops_console.worker.subprocess.run") as run:
            for action in ("publish", "verify"):
                with self.subTest(action=action),self.assertRaises(ConsoleError) as caught:
                    self.runner(["bash",script,action,"--version",version],cwd=self.root,timeout=120)
                self.assertEqual(caught.exception.code,"kube_pin_rejected")
                self.assertIn("통합 바인딩 경로",caught.exception.message)
            run.assert_not_called()
        with patch("dbops_console.settings.variant",return_value="workshop"),patch("dbops_console.worker.subprocess.run") as run:
            with self.assertRaises(ConsoleError):self.runner(["bash",script,"publish","--version",version],cwd=self.root,timeout=120)
            run.assert_not_called()
        config=self.root/"custom-metrics/monitoring-config.yaml"
        config.write_text("deployment:\n  namespace: observability\n",encoding="utf8")
        with patch("dbops_console.worker.subprocess.run") as run:
            with self.assertRaises(ConsoleError):self.runner(["bash",script,"publish","--version",version],cwd=self.root,timeout=120)
            run.assert_not_called()
    def test_manual_host_rejects_daily_without_disabling_other_manual_commands(self):
        version="console-"+"a"*32
        with patch.dict("os.environ",{"DBOPS_KUBE_PIN_REJECTED":"1","KUBECONFIG":"manual-cluster"}),patch("dbops_console.worker.subprocess.run",return_value=SimpleNamespace(returncode=0,stdout="ok",stderr="")) as run:
            self.runner(["bash","scripts/central-sync.sh","status","mysql"],cwd=self.root,timeout=60)
            self.assertEqual(run.call_args.kwargs["env"]["KUBECONFIG"],"manual-cluster")
            run.reset_mock()
            with self.assertRaises(ConsoleError) as caught:
                self.runner(["bash","ai-agent/setup/daily-reporting-sync.sh","publish","--version",version],cwd=self.root,timeout=120)
            self.assertEqual(caught.exception.code,"kube_pin_rejected")
            run.assert_not_called()

    def test_arbitrary_shell_python_mutation_or_cwd_denied(self):
        for argv in (["bash","-c","echo unsafe"],["python3","-c","print(1)"],["kubectl","-n","monitoring","delete","secret","all"],["bash","scripts/../../other.sh","publish"],["aws","eks","delete-cluster"],["bash","scripts/central-sync.sh","publish","../../other"],["kubectl","-n","db-monitoring","get","configmap","prometheus-server","-o","json","--context=other"],["bash","scripts/deploy-custom-metrics.sh","update","--tier","all","--engine","invalid"]):
            with self.subTest(argv=argv),patch("dbops_console.worker.subprocess.run") as run:
                with self.assertRaises(ConsoleError):self.runner(argv,cwd=str(self.root),timeout=60)
                run.assert_not_called()
        with self.assertRaises(ConsoleError):self.runner(["bash","scripts/central-sync.sh","status"],cwd=str(self.root.parent),timeout=60)
    def test_versioned_publish_and_readback_are_bounded(self):
        allowed=[
            ["bash","scripts/central-sync.sh","publish","mysql","--version","console-"+"a"*32],
            ["kubectl","-n","db-monitoring","get","configmap","mysql-collectors","-o","json"],
            ["kubectl","-n","db-monitoring","get","configmap","postgresql-custom-queries-gold","-o","json"]]
        for argv in allowed:
            with self.subTest(argv=argv),patch("dbops_console.worker.subprocess.run",return_value=SimpleNamespace(returncode=0,stdout="{}",stderr="")) as run:
                self.runner(argv,cwd=self.root,timeout=60);self.assertFalse(run.call_args.kwargs["shell"])
        for engine,version in [("all","console-"+"a"*32),("mysql",";rm"),("mysql","console-"+"a"*31)]:
            with self.subTest(engine=engine,version=version),patch("dbops_console.worker.subprocess.run") as run:
                with self.assertRaises(ConsoleError):self.runner(["bash","scripts/central-sync.sh","publish",engine,"--version",version],cwd=self.root,timeout=60)
                run.assert_not_called()
        with patch("dbops_console.worker.subprocess.run") as run:
            with self.assertRaises(ConsoleError):self.runner(["kubectl","-n","db-monitoring","get","configmap","unrelated-secrets","-o","json"],cwd=self.root,timeout=60)
            run.assert_not_called()
    def test_namespace_is_not_taken_from_ambient_environment(self):
        for variant,expected in [("production","db-monitoring"),("workshop","observability")]:
            with self.subTest(variant=variant),patch("dbops_console.settings.variant",return_value=variant),patch.dict("os.environ",{"NAMESPACE":"wrong-namespace"}),patch("dbops_console.worker.subprocess.run",return_value=SimpleNamespace(returncode=0,stdout="",stderr="")) as run:
                self.runner(["bash","scripts/central-sync.sh","status","mysql"],cwd=self.root,timeout=60)
                self.assertEqual(run.call_args.kwargs["env"]["NAMESPACE"],expected)
    def test_publish_requires_exclusive_versioned_form(self):
        for engine in ("mysql","postgresql","sqlserver","oracle","redis"):
            for suffix in ([],["--version"],["--version","console-"+"a"*32+"\n"],["--version","console-"+"a"*32,"extra"]):
                with self.subTest(engine=engine,suffix=suffix),patch("dbops_console.worker.subprocess.run") as run:
                    with self.assertRaises(ConsoleError):self.runner(["bash","scripts/central-sync.sh","publish",engine]+suffix,cwd=self.root,timeout=60)
                    run.assert_not_called()
    def test_unapproved_render_environment_is_removed(self):
        overrides={key:"unapproved" for key in ("PG_REALTIME_CACHE_SEC","PG_STANDARD_CACHE_SEC","PG_DEEP_CACHE_SEC","PG_OPTIONAL_CACHE_SEC","PG_OPTIONAL_QUERIES","PG_SERVER_VERSION","PG_SERVER_VERSION_NUM","BASH_ENV","ENV","DBOPS_INTERVAL_REPO_ROOT","DBOPS_INTERVAL_CONFIG","DBOPS_CUSTOM_METRICS_DIR","DBOPS_SCRIPTS_DIR","BASH_FUNC_kubectl%%")}
        with patch.dict("os.environ",{**overrides,"HISTORY_KEEP":"0"}),patch("dbops_console.worker.subprocess.run",return_value=SimpleNamespace(returncode=0,stdout="",stderr="")) as run:
            self.runner(["bash","scripts/central-sync.sh","status","postgresql"],cwd=self.root,timeout=60)
            env=run.call_args.kwargs["env"]
            self.assertTrue(set(overrides).isdisjoint(env));self.assertEqual(env["HISTORY_KEEP"],"10")
    def test_custom_namespace_missing_malformed_and_drift_are_refused(self):
        config=self.root/"custom-metrics/monitoring-config.yaml"
        for content in ("deployment:\n  namespace: kube-system\n", "{}", "[", "deployment: null"):
            config.write_text(content,encoding="utf8")
            with self.subTest(content=content),patch("dbops_console.worker.subprocess.run") as run:
                with self.assertRaises(ConsoleError):self.runner(["bash","scripts/deploy-custom-metrics.sh","status"],cwd=self.root,timeout=60)
                run.assert_not_called()
        config.unlink()
        with patch("dbops_console.worker.subprocess.run") as run:
            with self.assertRaises(ConsoleError):self.runner(["bash","scripts/deploy-custom-metrics.sh","status"],cwd=self.root,timeout=60)
            run.assert_not_called()
    def test_readback_is_bound_to_project_namespace(self):
        for variant,expected,wrong in [("production","db-monitoring","observability"),("workshop","observability","db-monitoring")]:
            with self.subTest(variant=variant),patch("dbops_console.settings.variant",return_value=variant),patch("dbops_console.worker.subprocess.run",return_value=SimpleNamespace(returncode=0,stdout="{}",stderr="")) as run:
                self.runner(["kubectl","-n",expected,"get","configmap","mysql-collectors","-o","json"],cwd=self.root,timeout=60)
                run.reset_mock()
                with self.assertRaises(ConsoleError):self.runner(["kubectl","-n",wrong,"get","configmap","mysql-collectors","-o","json"],cwd=self.root,timeout=60)
                run.assert_not_called()
    def test_invalid_timeout(self):
        for timeout in (0,601,True,1.5):
            with self.subTest(timeout=timeout),self.assertRaises(ConsoleError):self.runner(["bash","scripts/central-sync.sh","status"],cwd=str(self.root),timeout=timeout)

if __name__=="__main__":unittest.main()
