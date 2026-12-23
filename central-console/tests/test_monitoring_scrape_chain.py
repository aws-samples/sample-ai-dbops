"""Offline UI submit to approved overlay and fake scrape publication contract."""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "scripts/tests"))
from test_installation_binding import _Workspace, ADMIN, ACCOUNT, REGION, CLUSTER
from test_engine_monitoring_ui import SOURCE
import page_source
from test_central_scrape_publication import FakeClient, configmap, installer_job, jobs, pub, put, render
from dbops_console import binding, discovery_publication, environment, exclusion_publication
from dbops_console.errors import ConsoleError


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def ui_function(name):
    start = SOURCE.index("function " + name + "(")
    brace = SOURCE.index("{", start)
    depth = 0
    for end in range(brace, len(SOURCE)):
        if SOURCE[end] == "{":
            depth += 1
        elif SOURCE[end] == "}":
            depth -= 1
            if depth == 0:
                return SOURCE[start:end + 1]
    raise AssertionError("Unclosed UI handler: " + name)


class MonitoringScrapeChain(_Workspace):
    def setUp(self):
        super().setUp()
        ca = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nFAKE-OFFLINE\n-----END CERTIFICATE-----\n").decode()
        arn = f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/{CLUSTER}"
        kube = {"apiVersion": "v1", "kind": "Config", "current-context": CLUSTER,
                "clusters": [{"name": arn, "cluster": {"server": "https://test.invalid", "certificate-authority-data": ca}}],
                "contexts": [{"name": CLUSTER, "context": {"cluster": arn, "user": "fixture"}}],
                "users": [{"name": "fixture", "user": {"exec": {"command": "false"}}}]}
        kube_path = self.repo / "fake-kubeconfig.yaml"
        kube_path.write_text(yaml.safe_dump(kube), encoding="utf-8")
        scope = mock.patch.dict(os.environ, {"KUBECONFIG": str(kube_path)})
        scope.start()
        self.addCleanup(scope.stop)

    def submit_ui(self, edit):
        self.assertIn('onChange={({detail})=>{setExcluded(detail.value);emit(rows,detail.value,false);}}', SOURCE)
        self.assertIn('onClick={create}>변경안 생성', SOURCE)
        self.assertIn('await api("/api/changes",{method:"POST"', ui_function("create"))
        node = shutil.which("bun") or shutil.which("node")
        self.assertIsNotNone(node, "A local JS runtime is needed to execute the UI handlers")
        rows = binding.annotate_environment(self.repo, environment.read(self.repo))["monitoring"]["engines"]
        script = (
            "const rows=" + json.dumps(rows) + ';const excluded="";let draft=null;' +
            'function onDraft(value){draft=value;}' + ui_function("emit") +
            'const result={revision:' + json.dumps(self.store.revision()) + '};const reason="fixture approved edit";' +
            'let busy=false,error="",submitted;function setBusy(v){busy=v;}function setError(v){error=v;}' +
            'function setChange(){}function setRegistrationCompleted(){}function setActivityCompleted(){}' +
            'function setDailyCompleted(){}function setDraft(v){draft=v;}function setReason(){}function setChanges(){}' +
            'async function api(path,options){if(path==="/api/changes"){if(options.method!=="POST")throw Error("not POST");' +
            'submitted=JSON.parse(options.body);return {change:{id:"fixture"}};}' +
            'if(path==="/api/settings-changes")return {items:[]};throw Error(path);}' +
            'async ' + ui_function("create") + ';' + edit + ';create().then(()=>console.log(JSON.stringify(submitted)));'
        )
        run = _run_fixed([node, "-e", page_source.JS_TEXT + script], executable=node, env=os.environ.copy(),
                             capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
        submitted = json.loads(run.stdout)
        self.assertEqual(submitted["section"], "environment")
        service = self.service()
        change = service.draft(ADMIN, submitted)
        service.approve(ADMIN, change["id"], {"reason": "fixture approve"})
        saved = service.apply(ADMIN, change["id"], {"reason": "fixture save"})
        self.last_saved = saved
        self.assertEqual(saved["status"], "saved_local")
        self.assertEqual([row["path"] for row in saved["diff"]], [environment.DISCOVERY_OVERRIDE])
        return submitted, json.loads((self.repo / environment.DISCOVERY_OVERRIDE).read_text(encoding="utf-8"))

    def manual(self, engine):
        put(self.repo, render.scrape_relpath(engine),
            render.scrape_fragment(engine, namespace=pub.NAMESPACE, variant="production"))

    def publish_fake(self, client):
        return pub.publish(self.repo, client, "console-" + "a" * 32,
                           pub.source_binding(self.repo)["sha256"])

    def test_discovery_only_ui_engine_toggle_omits_confirm_fields_and_backend_accepts(self):
        node = shutil.which("bun") or shutil.which("node")
        self.assertIsNotNone(node, "A local JS runtime is needed to execute the UI handlers")
        source = SOURCE.split("{id:\"enabled\",header:\"자동 발견 / 수집 경로 설정\"", 1)[1]
        handler = source.split("onChange={({detail})=>{", 1)[1].split(";}}>", 1)[0]
        scoped_expression = SOURCE.split("  const scoped=", 1)[1].split(";", 1)[0]
        rows = [{"engine": "mysql", "enabled": True, "supported": True, "setting_scope": "discovery_only"},
                {"engine": "postgresql", "enabled": True, "supported": True, "setting_scope": "discovery_only"}]
        script = ("const rows=" + json.dumps(rows) + ";const data={engines:rows};const excluded=\"\";const scoped="
                  + scoped_expression + ";"
                  + "let payload=null,accepted=null;function onDraft(value){payload=value.payload;}"
                  + "function setRows(value){accepted=value;}const window={confirm(){throw Error(\"unexpected confirmation\");}};"
                  + ui_function("emit") + ";const detail={checked:false};const r=rows[0];function toggle(){"
                  + handler + ";}toggle();console.log(JSON.stringify({payload,accepted}));")
        result = _run_fixed([node, "-e", page_source.JS_TEXT + script], executable=node, env=os.environ.copy(),
                                capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
        submitted = json.loads(result.stdout)
        self.assertEqual(submitted["payload"], {"kind": "monitoring", "engines": ["postgresql"],
                                                 "excluded_identifiers": []})
        self.assertFalse(any("confirm" in key for key in submitted["payload"]))
        config = self.repo / "config.yaml"
        original = yaml.safe_load(config.read_text(encoding="utf-8"))
        original["monitoring"]["auto_discovery"]["enabled_engines"] = ["mysql", "postgresql"]
        config.write_text(yaml.safe_dump(original), encoding="utf-8")
        with mock.patch.object(binding, "central_targets", return_value=False):
            changes, _, _ = environment.plan(self.repo, submitted["payload"])
        self.assertEqual([item["path"] for item in changes], ["config.yaml"])

    def test_scope_save_is_discovery_only_and_does_not_freeze_scrape_engines(self):
        before = configmap([installer_job("mysql"), installer_job("oracle")])
        client = FakeClient(before)
        saved = self.saved(self.service(), "environment", {"kind": "scope", "accounts": []})
        self.assertEqual(saved["status"], "saved_local")
        overlay = json.loads((self.repo / environment.DISCOVERY_OVERRIDE).read_text(encoding="utf-8"))
        self.assertNotIn("enabled_engines", overlay["auto_discovery"])
        result = self.publish_fake(client)
        self.assertEqual(result["report"]["disabled_engines"], [])
        self.assertEqual(client.cm["data"]["prometheus.yml"], before["data"]["prometheus.yml"])
        self.assertIn("별도 스크레이프 게시", discovery_publication.NOTE_SCOPE)
        self.assertTrue(any("별도 스크레이프 게시" in note for note in saved["plan"]["notes"]))

    def test_first_identifier_only_save_refuses_unprovable_platform_scope_without_drop(self):
        self.manual("oracle")
        submitted, overlay = self.submit_ui('emit(rows,"exact-db",false)')
        self.assertEqual(submitted["payload"], {"kind": "monitoring", "excluded_identifiers": ["exact-db"]})
        self.assertNotIn("enabled_engines", overlay["auto_discovery"])
        platform = FakeClient(configmap([installer_job("mysql"), installer_job("oracle")]))
        before = platform.cm["data"]["prometheus.yml"]
        with self.assertRaisesRegex(pub.PublicationError, "existing_exporter_scope_unprovable"):
            self.publish_fake(platform)
        self.assertEqual(platform.patches, [])
        self.assertEqual(platform.cm["data"]["prometheus.yml"], before)
        manual_only = FakeClient(configmap([{"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}]))
        outcome = self.publish_fake(manual_only)
        self.assertEqual(outcome["report"]["disabled_engines"], [])
        self.assertEqual(outcome["report"]["manual_jobs"], 1)
        self.assertNotIn("drop", [rule.get("action") for j in jobs(manual_only.cm)
                                  for rule in j.get("relabel_configs", [])])

    def test_first_explicit_all_off_drops_only_recognized_families(self):
        self.manual("mysql")
        self.manual("oracle")
        client = FakeClient(configmap([installer_job("mysql"), installer_job("oracle"),
                                       {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}]))
        self.publish_fake(client)
        before = {job["job_name"]: job for job in jobs(client.cm)}
        submitted, overlay = self.submit_ui('emit(rows.map(row=>({...row,enabled:false})),"",true,rows.filter(row=>row.enabled).map(row=>row.engine))')
        self.assertEqual(submitted["payload"]["engines"], [])
        self.assertEqual(overlay["auto_discovery"]["enabled_engines"], [])
        outcome = self.publish_fake(client)
        self.assertEqual(outcome["report"]["disabled_engines"], ["mysql", "postgresql"])
        self.assertEqual(outcome["report"]["removed_jobs"], ["mysql", "mysql-manual"])
        self.assertEqual(outcome["report"]["removed_job_count"], 2)
        after = {job["job_name"]: job for job in jobs(client.cm)}
        for name in ("mysql", "mysql-manual"):
            self.assertEqual(after[name]["relabel_configs"][-1]["action"], "drop")
        for name in ("oracle", "oracle-manual", "prometheus"):
            self.assertEqual(after[name], before[name])
        self.assertTrue(outcome["readback_verified"])
        self.assertFalse(outcome["collector_verified"])

    def test_first_oracle_off_discloses_and_drops_unselected_engine_jobs(self):
        config = self.repo / "config.yaml"
        original = yaml.safe_load(config.read_text(encoding="utf-8"))
        original.setdefault("databases", {})["rds_oracle"] = [{"name": "fixture-oracle"}]
        config.write_text(yaml.safe_dump(original), encoding="utf-8")
        for engine in ("mysql", "oracle", "sqlserver", "valkey"):
            self.manual(engine)
        client = FakeClient(configmap([installer_job(name) for name in ("mysql", "oracle", "mssql", "redis", "dynamodb")] +
                                       [{"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}]))
        self.publish_fake(client)
        before = {job["job_name"]: yaml.safe_dump(job, sort_keys=False).encode() for job in jobs(client.cm)}
        submitted, overlay = self.submit_ui('emit(rows.map(row=>row.engine==="oracle"?{...row,enabled:false}:row),"",true,["oracle"])')
        self.assertEqual(submitted["payload"]["engines"], ["mysql", "postgresql"])
        self.assertEqual(overlay["auto_discovery"]["enabled_engines"], ["mysql", "postgresql"])
        self.assertTrue(any("OFF 엔진: oracle" in note and "별도 게시에서 제외" in note
                            for note in self.last_saved["plan"]["notes"]))
        outcome = self.publish_fake(client)
        self.assertEqual(outcome["report"]["disabled_engines"], ["oracle"])
        after = {job["job_name"]: job for job in jobs(client.cm)}
        for name in ("oracle", "oracle-manual"):
            self.assertEqual(after[name]["relabel_configs"][-1]["action"], "drop", name)
        for name in ("mysql", "mysql-manual", "mssql", "sqlserver-manual", "redis", "redis-manual", "dynamodb", "prometheus"):
            self.assertEqual(yaml.safe_dump(after[name], sort_keys=False).encode(), before[name])

    def test_exclusion_locks_followup_publications_until_restored(self):
        client = FakeClient(configmap([installer_job("mysql"), installer_job("oracle")]))
        self.submit_ui('emit(rows,"exact-db",false)')
        self.assertTrue(any("이후의 무관한 스크레이프 게시도 existing_exporter_scope_unprovable" in note
                            for note in self.last_saved["plan"]["notes"]))
        with self.assertRaisesRegex(pub.PublicationError, "existing_exporter_scope_unprovable"):
            self.publish_fake(client)
        self.manual("oracle")
        with self.assertRaisesRegex(pub.PublicationError, "existing_exporter_scope_unprovable"):
            self.publish_fake(client)
        with self.assertRaisesRegex(ConsoleError, "변경된 값이 없습니다"):
            self.saved(self.service(), "environment", {"kind": "monitoring", "engines": ["mysql", "postgresql"],
                                                       "excluded_identifiers": ["exact-db"]})
        with self.assertRaisesRegex(pub.PublicationError, "existing_exporter_scope_unprovable"):
            self.publish_fake(client)
        self.assertEqual(client.patches, [])
        self.saved(self.service(), "environment", {"kind": "monitoring", "excluded_identifiers": []})
        restored = self.publish_fake(client)
        self.assertEqual(restored["report"]["excluded_targets"], 0)
        self.assertEqual(restored["report"]["disabled_engines"], [])
        self.assertTrue(restored["readback_verified"])

    def test_service_deploy_runs_discovery_only_and_never_publishes_scrape(self):
        self.submit_ui('emit(rows,"exact-db",false)')
        plan = self.last_saved["plan"]
        self.assertTrue(any("별도 스크레이프 게시" in note for note in plan["notes"]))
        fake_runner = mock.Mock(return_value={"returncode": 2, "stdout": json.dumps({
            "schema": discovery_publication.RESULT_SCHEMA, "status": "not_executed",
            "version": plan["publish"]["version"], "digest": plan["publish"]["digest"],
            "reason": "cronjob_missing"})})
        self._assert_discovery_only(plan, fake_runner, "not_executed")

    def _assert_discovery_only(self, plan, fake_runner, expected_status):
        client = FakeClient(configmap([installer_job("mysql")]))
        scrape_lib = exclusion_publication._library(self.repo)
        cli = discovery_publication._cli(self.repo)
        with mock.patch.object(discovery_publication, "_cli", wraps=discovery_publication._cli) as load_cli, \
             mock.patch.object(exclusion_publication, "_library", return_value=scrape_lib) as load_scrape, \
             mock.patch.object(exclusion_publication, "publish_current", side_effect=AssertionError("scrape publication called")) as scrape_adapter, \
             mock.patch.object(scrape_lib, "publish", side_effect=AssertionError("scrape publisher called")) as scrape_publish, \
             mock.patch.object(scrape_lib, "transform", side_effect=AssertionError("scrape transform called")) as scrape_transform, \
             mock.patch.object(scrape_lib, "KubectlClient", return_value=client) as scrape_client, \
             mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected direct process")) as process:
            outcome = self.service(live_enabled=True, live_writes_enabled=True, runner=fake_runner).deploy(
                ADMIN, self.last_saved["id"], {"reason": "fixture discovery only"})
        self.assertEqual(outcome["live_status"], expected_status, outcome.get("deploy_result"))
        self.assertEqual(outcome["deploy_result"]["version"], plan["publish"]["version"])
        self.assertEqual(outcome["deploy_result"]["digest"], plan["publish"]["digest"])
        fake_runner.assert_called_once_with(plan["publish"]["argv"], cwd=str(self.repo.resolve()), timeout=600)
        self.assertGreaterEqual(load_cli.call_count, 1)
        self.assertIs(discovery_publication._cli(self.repo), cli)
        self.assertEqual(cli.__file__, str(self.repo / discovery_publication.CLI_REL))
        load_scrape.assert_not_called()
        scrape_adapter.assert_not_called()
        scrape_publish.assert_not_called()
        scrape_transform.assert_not_called()
        scrape_client.assert_not_called()
        process.assert_not_called()
        self.assertEqual(client.gets, 0)
        self.assertEqual(client.patches, [])

    def test_successful_discovery_publication_does_not_publish_scrape(self):
        self.submit_ui('emit(rows,"exact-db",false)')
        plan = self.last_saved["plan"]
        fake_runner = mock.Mock(return_value={"returncode": 0, "stdout": json.dumps({
            "schema": discovery_publication.RESULT_SCHEMA, "status": "published_pending",
            "version": plan["publish"]["version"], "digest": plan["publish"]["digest"],
            "notes": ["pending_unverified"], "readback": {"configmap_exact": True},
            "exporters_preserved": True})})
        self._assert_discovery_only(plan, fake_runner, "published_pending")


    # Engine OFF/re-include: one deploy runs discovery, then the bound scrape publication.
    MYSQL_OFF = 'emit(rows.map(row=>row.engine==="mysql"?{...row,enabled:false}:row),"",true,["mysql"])'
    MYSQL_ON = 'emit(rows.map(row=>row.engine==="mysql"?{...row,enabled:true}:row),"",true,[],["mysql"])'

    def chain_runner(self, client, discovery_status="not_executed", discovery_reason="cronjob_missing", calls=None):
        calls = [] if calls is None else calls
        plan = self.last_saved["plan"]
        codes = {"published_pending": 0, "not_executed": 2, "failed": 1}

        def run(argv, *, cwd, timeout):
            calls.append(list(argv))
            if argv[1] == discovery_publication.CLI_REL:
                doc = {"schema": discovery_publication.RESULT_SCHEMA, "status": discovery_status,
                       "version": plan["publish"]["version"], "digest": plan["publish"]["digest"]}
                if discovery_reason:
                    doc["reason"] = discovery_reason
                return {"returncode": codes[discovery_status], "stdout": json.dumps(doc), "stderr": ""}
            self.assertEqual(argv[1], exclusion_publication.CLI)
            self.assertEqual(cwd, str(self.repo.resolve()))
            result = pub.publish(self.repo, client, argv[4], argv[6])
            return {"returncode": 0, "stdout": json.dumps(result, ensure_ascii=False, sort_keys=True), "stderr": ""}
        return run, calls

    def deploy_chain(self, runner):
        return self.service(live_enabled=True, live_writes_enabled=True, runner=runner).deploy(
            ADMIN, self.last_saved["id"], {"reason": "fixture engine chain"})

    def test_engine_off_without_discovery_cronjob_drops_jobs_and_on_restores(self):
        client = FakeClient(configmap([installer_job("mysql"), installer_job("postgresql"), installer_job("mssql"),
                                       {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}]))
        original = client.cm["data"]["prometheus.yml"]
        before = {job["job_name"]: job for job in jobs(client.cm)}
        submitted, overlay = self.submit_ui(self.MYSQL_OFF)
        self.assertEqual(submitted["payload"]["confirm_off"], ["mysql"])
        self.assertEqual(overlay["auto_discovery"]["explicit_off"], ["mysql"])
        plan = self.last_saved["plan"]
        self.assertEqual(plan["scrape_publish"]["engines_off"], ["mysql"])
        self.assertEqual(plan["scrape_publish"]["engines_on"], [])
        self.assertEqual(plan["scrape_publish"]["source_sha256"], plan["source_bindings"]["scrape"]["sha256"])
        self.assertIn(exclusion_publication.NOTE_ENGINE_CHAIN, plan["notes"])
        self.assertIn(exclusion_publication.NOTE_ENGINE_SET % ("mysql", "mysql", "없음"), plan["notes"])
        runner, calls = self.chain_runner(client)
        outcome = self.deploy_chain(runner)
        result = outcome["deploy_result"]
        self.assertEqual(outcome["live_status"], "partial", result)
        self.assertEqual(result["discovery"], {"status": "not_executed", "reason": "cronjob_missing"})
        self.assertEqual(result["scrape"], {"status": "verified"})
        self.assertEqual([argv[1] for argv in calls], [discovery_publication.CLI_REL, exclusion_publication.CLI])
        sha = plan["source_bindings"]["scrape"]["sha256"]
        self.assertEqual(calls[1], ["python3", exclusion_publication.CLI, "publish", "--version",
                                    "console-" + sha[:32], "--expected-sha256", sha])
        self.assertIn(exclusion_publication.NOTE_CHAIN_NO_DISCOVERY, result["notes"])
        self.assertTrue(any("확인된 엔진 OFF 관리 job 1건: mysql" in note for note in result["notes"]))
        self.assertFalse(result["collector_verified"])
        self.assertEqual(len(client.patches), 1)
        after = {job["job_name"]: job for job in jobs(client.cm)}
        self.assertEqual(after["mysql"]["relabel_configs"][-1]["action"], "drop")
        for name in ("postgresql", "mssql", "prometheus"):
            self.assertEqual(after[name], before[name])

        submitted, overlay = self.submit_ui(self.MYSQL_ON)
        self.assertEqual(submitted["payload"]["confirm_on"], ["mysql"])
        self.assertEqual(overlay["auto_discovery"]["explicit_off"], [])
        plan = self.last_saved["plan"]
        self.assertEqual(plan["scrape_publish"]["engines_on"], ["mysql"])
        self.assertIn(exclusion_publication.NOTE_ENGINE_SET % ("없음", "없음", "mysql"), plan["notes"])
        runner, calls = self.chain_runner(client)
        outcome = self.deploy_chain(runner)
        self.assertEqual(outcome["live_status"], "partial", outcome["deploy_result"])
        self.assertEqual(len(calls), 2)
        self.assertEqual({job["job_name"]: job for job in jobs(client.cm)}, before)
        self.assertNotEqual(client.cm["data"]["prometheus.yml"], original)  # ownership ledger rewrite, same jobs

    def test_engine_off_with_published_discovery_is_pending_after_scrape(self):
        client = FakeClient(configmap([installer_job("mysql"), installer_job("postgresql")]))
        self.submit_ui(self.MYSQL_OFF)
        runner, calls = self.chain_runner(client, "published_pending", None)
        outcome = self.deploy_chain(runner)
        self.assertEqual(outcome["live_status"], "published_pending", outcome["deploy_result"])
        self.assertEqual(outcome["deploy_result"]["scrape"], {"status": "verified"})
        self.assertNotIn(exclusion_publication.NOTE_CHAIN_NO_DISCOVERY, outcome["deploy_result"]["notes"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(client.patches), 1)

    def test_engine_off_stops_chain_when_discovery_did_not_publish(self):
        for status, reason, expected in (("failed", None, "failed"), ("not_executed", "cronjob_suspended", "not_executed"),
                                         ("not_executed", "kube_binding_changed", "not_executed")):
            with self.subTest(status=status, reason=reason):
                client = FakeClient(configmap([installer_job("mysql")]))
                self.submit_ui(self.MYSQL_OFF)
                runner, calls = self.chain_runner(client, status, reason)
                outcome = self.deploy_chain(runner)
                self.assertEqual(outcome["live_status"], expected, outcome["deploy_result"])
                self.assertEqual(outcome["deploy_result"]["scrape"], {"status": "not_run"})
                self.assertIn(exclusion_publication.NOTE_CHAIN_SKIPPED, outcome["deploy_result"]["notes"])
                self.assertEqual([argv[1] for argv in calls], [discovery_publication.CLI_REL])
                self.assertEqual(client.gets, 0)
                self.assertEqual(client.patches, [])
                self.submit_ui(self.MYSQL_ON)

    def test_engine_off_scrape_only_source_change_refuses_before_discovery(self):
        for status, reason in (("published_pending", None), ("not_executed", "cronjob_missing")):
            with self.subTest(status=status):
                client = FakeClient(configmap([installer_job("mysql")]))
                self.submit_ui(self.MYSQL_OFF)
                registry = self.repo / pub.REGISTRY
                original = registry.read_text(encoding="utf-8") if registry.is_file() else None
                put(self.repo, pub.REGISTRY, "schema: changed-after-approval-%s\n" % status)
                runner, calls = self.chain_runner(client, status, reason)
                outcome = self.deploy_chain(runner)
                result = outcome["deploy_result"]
                self.assertEqual(outcome["live_status"], "not_executed", result)
                self.assertEqual(result["discovery"], {"status": "not_run", "reason": None})
                self.assertEqual(result["scrape"], {"status": "not_executed"})
                self.assertIn(exclusion_publication.NOTE_CHAIN_CHANGED, result["notes"])
                self.assertEqual(calls, [])
                self.assertEqual(client.patches, [])
                if original is None:
                    registry.unlink()
                else:
                    registry.write_text(original, encoding="utf-8")
                self.submit_ui(self.MYSQL_ON)

    def test_engine_off_plan_shows_exact_host_scrape_command(self):
        self.submit_ui(self.MYSQL_OFF)
        scrape = self.last_saved["plan"]["scrape_publish"]
        sha = self.last_saved["plan"]["source_bindings"]["scrape"]["sha256"]
        self.assertEqual(scrape["argv"], ["python3", exclusion_publication.CLI, "publish", "--version",
                                          "console-" + sha[:32], "--expected-sha256", sha])
        self.assertEqual(scrape["commands"], [" ".join(scrape["argv"])])
        review = page_source.read(ROOT / "central-console/peer-web/src/pages/ChangeReview.jsx")
        self.assertIn("<PublishPlan publish={change.plan.publish} scrape={change.plan.scrape_publish} config={config}/>", review)
        self.assertIn("...scrape.commands", review)

    def test_engine_off_without_scrape_binding_is_local_only(self):
        plan = {"live_supported": True, "publish": {"kind": "discovery"}, "notes": ["n"]}
        files = [{"path": exclusion_publication.DISCOVERY_REL, "before_text": None,
                  "after_text": json.dumps({"auto_discovery": {"explicit_off": ["mysql"], "legacy_off": []}})}]
        with mock.patch.dict(os.environ, {"KUBECONFIG": str(self.repo / "missing-kubeconfig.yaml")}):
            out = exclusion_publication.attach_engine_scope(
                self.repo, {"kind": "monitoring", "engines": ["postgresql"]}, files, plan)
        self.assertFalse(out["live_supported"])
        self.assertTrue(out["requires_redeploy"])
        self.assertNotIn("publish", out)
        self.assertNotIn("scrape_publish", out)
        self.assertEqual(out["notes"], ["n", exclusion_publication.NOTE_ENGINE_LOCAL])

    def test_identifier_and_unchanged_engine_drafts_stay_discovery_only(self):
        self.submit_ui('emit(rows,"exact-db",false)')
        self.assertNotIn("scrape_publish", self.last_saved["plan"])
        self.assertNotIn("scrape", self.last_saved["plan"].get("source_bindings") or {})
        plan = {"live_supported": True, "publish": {"kind": "discovery"}, "notes": []}
        same = json.dumps({"auto_discovery": {"explicit_off": ["mysql"], "legacy_off": []}})
        files = [{"path": exclusion_publication.DISCOVERY_REL, "before_text": same, "after_text": same}]
        self.assertIs(exclusion_publication.attach_engine_scope(self.repo, {"kind": "monitoring", "engines": ["postgresql"]},
                                                                files, plan), plan)
        self.assertIs(exclusion_publication.attach_engine_scope(self.repo, {"kind": "scope", "accounts": []}, files, plan), plan)


if __name__ == "__main__":
    import unittest
    unittest.main()
