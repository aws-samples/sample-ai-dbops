"""Offline saved-registration publication: no process, cluster, database or network access."""
import base64
from copy import deepcopy
import importlib.util
import io
import json
import os
import stat
import shutil
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
from types import ModuleType
import hashlib
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/lib"))
from dbops_manual import api, apply, registry, render, snapshot

# Fixture Secret names / key names / values (not credentials).
PG_SM_NAME = "manual-pg-credentials"
LUA_SM_NAME = "manual-lua"
ORA_SM_NAME = "manual-ora"
VK_SM_NAME = "manual-vk"
REDIS_SM_NAME = "manual-redis"
PW_KEY_NAME = "password"
AUTHTOKEN_KEY_NAME = "auth_token"
EMPTY_VALUE = ""
FIXTURE_AUTH_VALUE = "private-token"
FIXTURE_PRIVATE_AUTH = "fixture-private-token"
PG = {"id": "pg-one", "engine": "postgresql", "host": "db.example.invalid", "secret_name": PG_SM_NAME}
UID = "12345678-1234-1234-1234-123456789012"


class Kube:
    def __init__(self, namespace, objects=None, secret=None, redis_lua=True):
        self.namespace = namespace
        self.objects = deepcopy(objects or [])
        self.secret = secret
        self.redis_lua = ({"metadata": {"name": "redis-custom-lua", "namespace": namespace, "uid": UID},
                           "data": {"redis-custom-metrics.lua": "return {}"}} if redis_lua is True else redis_lua)
        self.reads = []
    def list_deployments(self, ns): return [r for r in self.objects if r.get("kind_plural") == "deployments"]
    def list_services(self, ns): return [r for r in self.objects if r.get("kind_plural") == "services"]
    def list_pod_disruption_budgets(self, ns): return [r for r in self.objects if r.get("kind_plural") == "poddisruptionbudgets"]
    def list_markers(self, ns): return []
    def list_workloads(self, ns): return {"items": [], "complete": True}
    def get(self, kind, name, ns):
        self.reads.append((kind, name, ns))
        if kind == "secrets": return deepcopy(self.secret)
        if kind == "configmaps" and name == "redis-custom-lua": return deepcopy(self.redis_lua)
        return next((deepcopy(r) for r in self.objects if r["kind_plural"] == kind and r["metadata"]["name"] == name), None)


class SavedPublication(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home()/".aki/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        (self.repo/"deploy.sh").write_text("#!/bin/bash\n", encoding="utf-8")
        (self.repo/"config.yaml").write_text("eks:\n  cluster_name: fixture-cluster\naws_region: ap-northeast-2\naws_account_id: '111122223333'\n",encoding="utf-8")
        self.calls = []
    def saved(self, target=PG):
        plan = api.plan_register(self.repo, target)
        self.assertTrue(plan["applyable"], plan["refusals"])
        apply.write_files(plan, repo=self.repo, yes=True)
        digest = api.publication_digest(plan)
        return api.saved_publication_plan(self.repo, target["id"], digest)
    def secret(self, plan, values=None):
        values = values if values is not None else {key: "fixture-private-value" for key in plan["target"]["secret"]["keys"].values()}
        return {"metadata": {"name": plan["target"]["secret"]["name"], "namespace": plan["namespace"]},
                "data": {k: base64.b64encode(v.encode()).decode() for k,v in values.items()}}
    def command(self, argv, *, stdin, timeout):
        self.calls.append((argv, json.loads(stdin)))
        if argv[1] == "create":
            body = json.loads(stdin)
            body["metadata"].update(uid=UID, resourceVersion="2")
        else:
            body = {"metadata": {"name": argv[3], "namespace": argv[5], "uid": UID, "resourceVersion": "3"}}
        return 0, json.dumps(body), ""
    def run_plan(self, plan, client):
        runner = apply.LiveRunner(client, command_runner=self.command)
        return api.apply_plan(plan, runner=runner, approve=True, enable_live=True, enable_live_writes=True)
    def objects(self, plan):
        rows=[]
        for kind, manifest in render.manifests(plan["target"], namespace=plan["namespace"]):
            manifest["metadata"].update(uid=UID, resourceVersion="1")
            rows.append(dict(manifest, kind_plural=kind))
        return rows
    def test_six_engines_create_and_update_use_official_apply(self):
        for engine in ("mysql", "postgresql", "sqlserver", "oracle", "redis", "valkey"):
            target = {"id": "test-"+engine, "engine": engine, "host": engine+".example.invalid", "secret_name": "manual-"+engine}
            if engine in ("mysql", "sqlserver"): target["tls"]={"insecure_ack": "explicit test transport risk acknowledgement"}
            plan = self.saved(target)
            self.calls=[]
            result = self.run_plan(plan, Kube(plan["namespace"], secret=self.secret(plan)))
            self.assertEqual(len(result["resources"]), 4 if engine=="oracle" else 3)
            self.assertTrue(all(argv[1]=="create" for argv,_ in self.calls))
            self.calls=[]
            result = self.run_plan(plan, Kube(plan["namespace"], self.objects(plan), self.secret(plan)))
            self.assertTrue(all(argv[1]=="patch" for argv,_ in self.calls))
            for argv, ops in self.calls:
                self.assertEqual(ops[:2],[{"op":"test","path":"/metadata/uid","value":UID},
                                         {"op":"test","path":"/metadata/resourceVersion","value":"1"}])
                self.assertNotIn("--force-conflicts", argv)
            self.assertNotIn("fixture-private-value",json.dumps(result))
    def test_redis_valkey_lua_mount_matches_installer_and_preserves_manual_labels(self):
        for engine in ("redis", "valkey"):
            with self.subTest(engine=engine):
                plan = self.saved({"id": "lua-"+engine, "engine": engine,
                                   "host": "localhost.example.invalid", "secret_name": LUA_SM_NAME})
                deployment = render.deployment_manifest(plan["target"], namespace=plan["namespace"])
                pod = deployment["spec"]["template"]
                container = pod["spec"]["containers"][0]
                self.assertIn("--script=/etc/redis-exporter/redis-custom-metrics.lua", container["args"])
                self.assertEqual(container["volumeMounts"], [{"name": "redis-custom-lua",
                                  "mountPath": "/etc/redis-exporter", "readOnly": True}])
                self.assertEqual(pod["spec"]["volumes"], [{"name": "redis-custom-lua",
                                  "configMap": {"name": "redis-custom-lua", "items": [
                                      {"key": "redis-custom-metrics.lua", "path": "redis-custom-metrics.lua"}]}}])
                self.assertEqual(pod["metadata"]["labels"]["exporter-type"], "redis")
                self.assertEqual(pod["metadata"]["labels"]["managed-by"], "dbops-manual")
                client = Kube(plan["namespace"], secret=self.secret(plan))
                self.calls = []
                self.run_plan(plan, client)
                self.assertIn(("configmaps", "redis-custom-lua", plan["namespace"]), client.reads)
                self.assertEqual(len(self.calls), 3)
                deployment_write = self.calls[0][1]
                redis_container = deployment_write["spec"]["template"]["spec"]["containers"][0]
                self.assertEqual(redis_container["env"][0]["valueFrom"]["secretKeyRef"]["name"], "manual-lua")
                self.assertNotIn("fixture-private-value", json.dumps(deployment_write))

    def test_redis_lua_configmap_identity_and_key_fail_closed_before_first_write(self):
        plan = self.saved({"id": "lua-redis", "engine": "redis",
                           "host": "localhost.example.invalid", "secret_name": LUA_SM_NAME})
        namespace = plan["namespace"]
        good = Kube(namespace).redis_lua
        broken = [None, {}, "bad-body", {"metadata": "invalid", "data": {}},
                  {**deepcopy(good), "metadata": {**good["metadata"], "name": "other"}},
                  {**deepcopy(good), "metadata": {**good["metadata"], "namespace": "other"}},
                  {**deepcopy(good), "metadata": {**good["metadata"], "uid": ""}},
                  {**deepcopy(good), "metadata": {**good["metadata"], "deletionTimestamp": "fixture"}},
                  {**deepcopy(good), "data": {}},
                  {**deepcopy(good), "data": {"redis-custom-metrics.lua": ""}},
                  {**deepcopy(good), "data": {"redis-custom-metrics.lua": None}}]
        for resource in broken:
            with self.subTest(resource=resource):
                self.calls = []
                client = Kube(namespace, secret=self.secret(plan), redis_lua=resource)
                with self.assertRaises(apply.ApplyBlocked):
                    self.run_plan(plan, client)
                self.assertEqual(self.calls, [])
                self.assertIn(("configmaps", "redis-custom-lua", namespace), client.reads)
        plain = api.plan_register(self.repo, plan["target"])
        self.assertTrue(plain["applyable"])
        self.calls = []
        with self.assertRaises(apply.ApplyBlocked):
            self.run_plan(plain, Kube(namespace, secret=self.secret(plan), redis_lua=None))
        self.assertEqual(self.calls, [])
        from dbops_retirement.errors import ApiError
        client = Kube(namespace, secret=self.secret(plan))
        original_get = client.get
        def fail_lua(kind, name, ns):
            if kind == "configmaps":
                raise ApiError("api_error", "unavailable")
            return original_get(kind, name, ns)
        client.get = fail_lua
        with self.assertRaises(apply.ApplyBlocked):
            self.run_plan(plan, client)
        self.assertEqual(self.calls, [])

    def test_redis_valkey_manual_scrape_uses_shared_cadence_relabel_only(self):
        spec = importlib.util.spec_from_file_location("_expected_redis_scrape", ROOT/"scripts/lib/dbops_redis_scrape.py")
        shared = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(shared)
        poison = ModuleType("dbops_redis_scrape")
        poison.redis_scrape_relabel = Mock(side_effect=AssertionError("ambient helper must not be used"))
        non_redis_sha = {
            ("production", "mysql"): "200d0dca69af6b0e0459c315f86975c80a9a1e5e84f916a6991b750847f11bdc",
            ("production", "postgresql"): "ab904fb8f4b578619ce3852d3cb724d48d4de95b60769cf280d87958d07b3aaf",
            ("production", "sqlserver"): "65b5d37309d49994b65376b9518ad092f18f3edcb4fd95e353a5bff3a9df0faf",
            ("production", "oracle"): "277998391a781fa2fe7d13ecbcdda7be2e8387e38b408a6fd0ad936b0a326b69",
            ("workshop", "mysql"): "90b39aa59598f379bca7e57fb7e1e365531503f3a9e5a0651f0431e844277099",
            ("workshop", "postgresql"): "cd8695de692c106253b2927aa129af185138cdca29f09acb6ef62e6810c5d379",
            ("workshop", "sqlserver"): "7b3d3cad9ec8380bd6e16d2ac09f1c2b47be825c489f6d38565bffdc35c2a462",
            ("workshop", "oracle"): "e94b4a7c7145630493c663dbfd62216ce7f72d8da2b64da6e548b8e32b41f76a"}
        with patch.dict(sys.modules, {"dbops_redis_scrape": poison}):
            for variant in ("production", "workshop"):
                for engine in ("redis", "valkey"):
                    with self.subTest(variant=variant, engine=engine):
                        rules = yaml.safe_load(render.scrape_fragment(
                            engine, namespace="db-monitoring", variant=variant))[0]["relabel_configs"]
                        source = "pod" if variant == "workshop" else "endpoints"
                        self.assertEqual(rules[-2:], yaml.safe_load(shared.redis_scrape_relabel(source, indent=0)))
                for engine in ("mysql", "postgresql", "sqlserver", "oracle"):
                    with self.subTest(variant=variant, engine=engine):
                        text = render.scrape_fragment(engine, namespace="db-monitoring", variant=variant)
                        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(),
                                         non_redis_sha[(variant, engine)])
        poison.redis_scrape_relabel.assert_not_called()

    def test_saved_digest_stable_after_save_and_refuses_artifact_drift(self):
        plan=self.saved()
        self.assertEqual(api.publication_digest(plan),plan["publication_digest"])
        path=self.repo/render.manifest_relpath(plan["target"],"deployments")
        path.write_text(path.read_text(encoding="utf-8")+"# edited\n",encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"saved publication artifacts differ from the approval"):api.saved_publication_plan(self.repo,"pg-one",plan["publication_digest"])
        self.assertEqual(self.calls,[])
    def test_update_new_target_digest_changes(self):
        plan=self.saved(); old=plan["publication_digest"]
        update=api.plan_register(self.repo,{**PG,"host":"changed.example.invalid"})
        apply.write_files(update,repo=self.repo,yes=True)
        with self.assertRaisesRegex(ValueError,"saved manual target differs from the approved publication"):api.saved_publication_plan(self.repo,"pg-one",old)
    def test_all_gates_refuse_before_reads(self):
        plan=self.saved(); client=Kube(plan["namespace"],secret=self.secret(plan)); runner=apply.LiveRunner(client,command_runner=self.command)
        for kw in ({},{"approve":True},{"approve":True,"enable_live":True}):
            with self.assertRaises(apply.ApplyBlocked):api.apply_plan(plan,runner=runner,**kw)
        self.assertEqual(client.reads,[]); self.assertEqual(self.calls,[])
    def test_foreign_oracle_configmap_namespace_or_ownership_refused_before_any_write(self):
        plan=self.saved({"id":"ora-one","engine":"oracle","host":"ora.example.invalid","secret_name":ORA_SM_NAME})
        for mutate in (lambda m:m["metadata"]["labels"].update({"managed-by":"someone-else"}),
                       lambda m:m["metadata"].update(namespace="another"),
                       lambda m:m["metadata"].pop("uid")):
            objects=self.objects(plan);mutate(objects[0])
            with self.assertRaises(apply.ApplyBlocked):self.run_plan(plan,Kube(plan["namespace"],objects,self.secret(plan)))
            self.assertEqual(self.calls,[])
    def test_valkey_tls_noauth_empty_password_and_contract_refusal(self):
        plan=self.saved({"id":"vk-one","engine":"valkey","host":"vk.example.invalid","secret":{"name":"manual-vk","keys":{"auth_token":PW_KEY_NAME}}})
        self.run_plan(plan,Kube(plan["namespace"],secret=self.secret(plan,{"password":EMPTY_VALUE,"auth_mode":"noauth"})))
        body=self.calls[0][1];container=body["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("--redis.addr=rediss://vk.example.invalid:6379",container["args"])
        self.assertEqual(container["env"][0]["valueFrom"]["secretKeyRef"]["key"],"password")
        for values in ({"password":EMPTY_VALUE},{"password":FIXTURE_AUTH_VALUE,"auth_mode":"noauth"},{"password":EMPTY_VALUE,"auth_mode":"auth"}):
            self.calls=[]
            with self.assertRaises(apply.ApplyBlocked):self.run_plan(plan,Kube(plan["namespace"],secret=self.secret(plan,values)))
            self.assertEqual(self.calls,[])
    def test_tls_skip_verification_only_for_explicit_acknowledged_mode(self):
        target={"id":"redis-one","engine":"redis","host":"redis.example.invalid","secret_name":REDIS_SM_NAME}
        verified=api.plan_register(self.repo,target)
        container=render.deployment_manifest(verified["target"],namespace=verified["namespace"])["spec"]["template"]["spec"]["containers"][0]
        self.assertNotIn("--skip-tls-verification",container["args"])
        skipped=api.plan_register(self.repo,{**target,"tls":{"mode":"rediss-skip-verify"}})
        self.assertFalse(skipped["applyable"])
        skipped=api.plan_register(self.repo,{**target,"tls":{"mode":"rediss-skip-verify","insecure_ack":"explicit test certificate verification risk"}})
        self.assertTrue(skipped["applyable"])
        container=render.deployment_manifest(skipped["target"],namespace=skipped["namespace"])["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("--skip-tls-verification",container["args"])
    def test_existing_valkey_cli_defaults_do_not_change(self):
        plan=api.plan_register(self.repo,{"id":"vk-legacy","engine":"valkey","host":"vk.example.invalid","secret_name":VK_SM_NAME})
        self.assertEqual(plan["target"]["secret"]["keys"],{"auth_token":AUTHTOKEN_KEY_NAME})
    def test_write_failure_has_no_raw_secret_output_and_no_retry(self):
        plan=self.saved();client=Kube(plan["namespace"],secret=self.secret(plan))
        def fail(*args,**kw):self.calls.append(args);return 1,"private-secret-output","private-secret-error"
        with self.assertRaises(apply.ApplyBlocked) as caught:
            api.apply_plan(plan,runner=apply.LiveRunner(client,command_runner=fail),approve=True,enable_live=True,enable_live_writes=True)
        self.assertEqual(len(self.calls),1);self.assertNotIn("private-secret",str(caught.exception))
    def test_in_memory_target_mutation_refused_before_any_read(self):
        plan=self.saved();plan["target"]["host"]="unapproved.example.invalid"
        client=Kube(plan["namespace"],secret=self.secret(plan))
        with self.assertRaises(apply.ApplyBlocked):self.run_plan(plan,client)
        self.assertEqual(client.reads,[]);self.assertEqual(self.calls,[])
    def test_owned_object_owner_reference_and_shared_oracle_config_refused(self):
        plan=self.saved({"id":"ora-shared","engine":"oracle","host":"ora.example.invalid","secret_name":ORA_SM_NAME})
        for kind in ("owner", "shared"):
            objects=self.objects(plan);client=Kube(plan["namespace"],objects,self.secret(plan))
            if kind=="owner":
                client.objects[0]["metadata"]["ownerReferences"]=[{"uid":"foreign-owner"}]
            else:
                reference={"metadata":{"name":"foreign-worker","uid":"foreign-uid"},"spec":{"template":{"spec":{"containers":[{"envFrom":[{"configMapRef":{"name":objects[0]["metadata"]["name"]}}]}]}}}}
                client.list_workloads=lambda ns:{"items":[reference],"complete":True}
            with self.assertRaises(apply.ApplyBlocked):self.run_plan(plan,client)
            self.assertEqual(self.calls,[])
    def test_update_service_preserves_server_assigned_network_fields(self):
        plan=self.saved();self.run_plan(plan,Kube(plan["namespace"],self.objects(plan),self.secret(plan)))
        argv,operations=next((a,o) for a,o in self.calls if a[2]=="services")
        self.assertNotIn("/spec",[row["path"] for row in operations])
        self.assertNotIn("clusterIP",json.dumps(operations))
    def test_unproven_snapshot_and_secret_identity_refused(self):
        plan=self.saved()
        secret=self.secret(plan);secret["metadata"]["namespace"]="another"
        with self.assertRaises(apply.ApplyBlocked):self.run_plan(plan,Kube(plan["namespace"],secret=secret))
        client=Kube(plan["namespace"],secret=self.secret(plan))
        client.list_workloads=lambda ns:{"items":[],"complete":False}
        with self.assertRaises(apply.ApplyBlocked):self.run_plan(plan,client)
        self.assertEqual(self.calls,[])
    def test_new_and_currently_shared_resources_refused_including_passive_ownership(self):
        plan=self.saved({"id":"ora-boundary","engine":"oracle","host":"ora.example.invalid","secret_name":ORA_SM_NAME})
        for mode in ("new-config", "current-selector", "passive-owner"):
            objects=self.objects(plan)
            if mode=="new-config":
                reference={"metadata":{"name":"foreign-worker","uid":"foreign-uid"},"spec":{"template":{"spec":{"containers":[{"envFrom":[{"configMapRef":{"name":objects[0]["metadata"]["name"]}}]}]}}}}
                objects=objects[1:]
            else:
                if mode=="current-selector":
                    service=next(obj for obj in objects if obj["kind_plural"]=="services")
                    service["spec"]["selector"]={"external":"selected"}
                    labels={"external":"selected"}
                else:
                    labels=render.selector(plan["target"])
                reference={"metadata":{"name":"foreign-worker","uid":"foreign-uid","ownerReferences":[{"uid":UID,"controller":False}]},"spec":{"template":{"metadata":{"labels":labels},"spec":{"containers":[]}}}}
            client=Kube(plan["namespace"],objects,self.secret(plan))
            client.list_workloads=lambda ns:{"items":[reference],"complete":True}
            with self.assertRaises(apply.ApplyBlocked):self.run_plan(plan,client)
            self.assertEqual(self.calls,[])
    def cli_fixture(self, *, output=True, profile=None, mutate=None):
        spec = importlib.util.spec_from_file_location("manual_scoped_cli", ROOT/"scripts/dbops-manual-target.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        for name in ("dbops_scrape_publication", "dbops_target_exclusions", "dbops_discovery_settings"):
            path = self.repo/"scripts/lib"/(name+".py")
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT/"scripts/lib"/(name+".py"), path)
        scope_path = self.repo / 'installer/scripts/lib/dbops_cloudwatch_scope.py'
        scope_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / 'installer/scripts/lib/dbops_cloudwatch_scope.py', scope_path)
        installation = api.publication_installation(self.repo)
        args = ["--region", installation["region"], "eks", "get-token", "--cluster-name", installation["cluster"]]
        if output:
            args += ["--output", "json"]
        execute = {"apiVersion": "client.authentication.k8s.io/v1beta1", "command": "aws", "args": args}
        if profile:
            execute["env"] = [{"name": "AWS_PROFILE", "value": profile}]
        user = {"exec": execute}
        if mutate:
            mutate(user)
        arn = "arn:aws:eks:{region}:{account_id}:cluster/{cluster}".format(**installation)
        kube = self.repo / "dedicated-kubeconfig"
        kube.write_text(json.dumps({"current-context": "fixture-context",
            "clusters": [{"name": arn, "cluster": {"server": "https://fixture.eks.amazonaws.com",
                "certificate-authority-data": base64.b64encode(b"-----BEGIN CERTIFICATE-----fixture").decode()}}],
            "contexts": [{"name": "fixture-context", "context": {"cluster": arn, "user": "host-role"}}],
            "users": [{"name": "host-role", "user": user}]}), encoding="utf-8")
        env = patch.dict(os.environ, {"KUBECONFIG": str(kube)})
        env.start()
        self.addCleanup(env.stop)
        plan = self.saved()
        argv = ["--repo", str(self.repo), "publish-saved", "--id", "pg-one", "--digest", plan["publication_digest"],
                "--approve", "--enable-live", "--enable-live-writes"]
        return cli, argv, kube

    def run_cli(self, cli, args, *, command=None, fake_client=None, apply_plan=None):
        command = command or (lambda argv, **kwargs: (0, json.dumps({"Account": "111122223333"}), ""))
        with patch("dbops_retirement.kube.default_runner", side_effect=command) as process, \
                patch("dbops_retirement.kube.KubectlClient", side_effect=fake_client or (lambda **kwargs: object())) as client, \
                patch("dbops_manual.api.apply_plan", side_effect=apply_plan or (lambda *args, **kwargs: {"resources": []})) as apply_mock, \
                redirect_stdout(io.StringIO()) as out:
            code = cli.main(args)
        return code, json.loads(out.getvalue()), process, client, apply_mock

    def test_cli_uses_snapshot_context_and_ignores_changed_ambient_kubeconfig(self):
        for output in (True, False):
            with self.subTest(aws_cli_output_option=output), patch.dict(os.environ):
                os.environ.pop("AWS_PROFILE", None)
                os.environ.pop("AWS_DEFAULT_PROFILE", None)
                cli, args, source = self.cli_fixture(output=output)
                expected = source.read_bytes()
                seen, snapshots = [], []
                def command(argv, **kwargs):
                    seen.append(argv)
                    if argv[0] == "aws":
                        os.environ["KUBECONFIG"] = str(self.repo/"wrong-kubeconfig")
                        return 0, json.dumps({"Account": "111122223333", "Arn": "fixture-private-arn"}), ""
                    snapshot = Path(argv[2])
                    snapshots.append(snapshot)
                    self.assertEqual(argv[:5], ["kubectl", "--kubeconfig", str(snapshot), "--context", "fixture-context"])
                    self.assertNotEqual(snapshot, source)
                    self.assertEqual(snapshot.parent.parent, self.repo/".generated")
                    self.assertEqual(snapshot.read_bytes(), expected)
                    if os.name != "nt":
                        self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)
                        self.assertEqual(stat.S_IMODE(snapshot.parent.stat().st_mode), 0o700)
                    return 0, "{}", ""
                def client(*, runner):
                    runner(["kubectl", "get", "deployments"])
                    runner(["kubectl", "create", "-f", "-"])
                    return object()
                code, body, process, _, _ = self.run_cli(cli, args, command=command, fake_client=client)
                self.assertEqual(code, 0)
                self.assertEqual(body["status"], "published_pending")
                self.assertEqual(sum(a[0] == "aws" for a in seen), 1)
                self.assertEqual(len(snapshots), 2)
                self.assertTrue(all(not p.exists() and not p.parent.exists() for p in snapshots))
                self.assertEqual(source.read_bytes(), expected)
                self.assertNotIn("fixture-private", json.dumps(body))

    def test_cli_actual_apply_uses_bound_snapshot_after_ambient_kubeconfig_changes(self):
        cli, args, _ = self.cli_fixture()
        plan = api.saved_publication_plan(self.repo, "pg-one", args[args.index("--digest")+1])
        actual_apply = api.apply_plan
        writes = []
        def command(argv, **kwargs):
            if argv[0] == "aws":
                os.environ["KUBECONFIG"] = str(self.repo/"ignored-wrong-kubeconfig")
                return 0, '{"Account":"111122223333"}', ""
            self.assertEqual(argv[1], "--kubeconfig")
            self.assertTrue(Path(argv[2]).is_file())
            self.assertEqual(argv[3:5], ["--context", "fixture-context"])
            writes.append(argv)
            return self.command([argv[0], *argv[5:]], **kwargs)
        def client(*, runner):
            return Kube(plan["namespace"], secret=self.secret(plan))
        code, body, process, _, _ = self.run_cli(cli, args, command=command, fake_client=client, apply_plan=actual_apply)
        self.assertEqual((code, body["status"]), (0, "published_pending"))
        self.assertEqual(len(writes), 3)
        self.assertEqual(process.call_count, 4)

    def test_cli_rejects_credential_environment_change_after_sts(self):
        cli, args, _ = self.cli_fixture()
        with patch.dict(os.environ):
            def command(argv, **kwargs):
                os.environ["AWS_PROFILE"] = "changed-profile"
                return 0, '{"Account":"111122223333"}', ""
            def client(*, runner):
                runner(["kubectl", "create", "-f", "-"])
            code, body, process, _, applied = self.run_cli(cli, args, command=command, fake_client=client)
        self.assertEqual(code, 6)
        self.assertEqual(body["error"], "saved_publication_credentials_changed")
        self.assertEqual(process.call_count, 1)
        applied.assert_not_called()

    def test_cli_same_launcher_profile_is_allowed(self):
        with patch.dict(os.environ, {"AWS_PROFILE": "fixture-profile", "AWS_DEFAULT_PROFILE": "fixture-profile"}):
            cli, args, _ = self.cli_fixture(profile="fixture-profile")
            code, body, process, _, _ = self.run_cli(cli, args)
        self.assertEqual(code, 0)
        self.assertEqual(process.call_count, 1)

    def test_cli_rejects_auth_that_cannot_share_the_sts_identity(self):
        mutations = (
            lambda u: u.update(token=FIXTURE_PRIVATE_AUTH),
            lambda u: u.update(exec={**u["exec"], "command": "not-aws"}),
            lambda u: u["exec"]["args"].extend(["--role-arn", "fixture-private-role"]),
            lambda u: u["exec"]["args"].__setitem__(1, "us-west-2"),
            lambda u: u["exec"]["args"].__setitem__(5, "another-cluster"),
            lambda u: u["exec"].update(env=[{"name": "AWS_PROFILE", "value": "another-profile"}]),
            lambda u: u["exec"].update(env=[{"name": "AWS_ACCESS_KEY_ID", "value": "fixture-private-key"}]),
        )
        for mutate in mutations:
            with self.subTest(mutation=mutate), patch.dict(os.environ, {"AWS_PROFILE": "fixture-profile", "AWS_DEFAULT_PROFILE": "fixture-profile"}):
                cli, args, _ = self.cli_fixture(mutate=mutate)
                code, body, process, client, applied = self.run_cli(cli, args)
                self.assertEqual(code, 6)
                self.assertEqual(body["error"], "saved_publication_credentials_unproven")
                process.assert_not_called(); client.assert_not_called(); applied.assert_not_called()
                self.assertNotIn("fixture-private", json.dumps(body))
                self.assertEqual(list((self.repo/".generated").iterdir()), [])

    def test_cli_sts_failure_wrong_account_and_malformed_identity_refuse_before_kube(self):
        cli, args, _ = self.cli_fixture()
        replies = ((0, json.dumps({"Account": "999900001111", "Arn": "fixture-private-arn"}), ""),
                   (1, "fixture-private-output", "fixture-private-error"),
                   (0, "not-json", ""), (0, "[]", ""), (0, '{"Account":null}', ""))
        for reply in replies:
            with self.subTest(reply=reply):
                code, body, process, client, applied = self.run_cli(cli, args, command=lambda *a, **kw: reply)
                self.assertEqual(code, 6)
                self.assertEqual(body["error"], "saved_publication_identity_mismatch" if reply is replies[0] else "saved_publication_identity_unavailable")
                self.assertEqual(process.call_count, 1)
                client.assert_not_called(); applied.assert_not_called()
                self.assertNotIn("fixture-private", json.dumps(body))
                self.assertEqual(list((self.repo/".generated").iterdir()), [])

    def test_cli_snapshot_tamper_refused_before_next_kubectl(self):
        cli, args, _ = self.cli_fixture()
        snapshots = []
        def client(*, runner):
            runner(["kubectl", "get", "deployments"])
            snapshots[0].write_bytes(b"changed")
            runner(["kubectl", "create", "-f", "-"])
        def command(argv, **kwargs):
            if argv[0] == "aws": return 0, '{"Account":"111122223333"}', ""
            snapshots.append(Path(argv[2]))
            return 0, "{}", ""
        code, body, process, _, applied = self.run_cli(cli, args, command=command, fake_client=client)
        self.assertEqual(code, 6)
        self.assertEqual(body["error"], "saved_publication_kubeconfig_changed")
        self.assertEqual(process.call_count, 2)
        applied.assert_not_called()
        self.assertFalse(snapshots[0].exists())

    def test_cli_source_drift_between_validation_and_snapshot_refused(self):
        cli, args, source = self.cli_fixture()
        context = api.publication_context
        def race(repo):
            binding = context(repo)
            source.write_bytes(source.read_bytes()+b" ")
            return binding
        with patch("dbops_manual.api.publication_context", side_effect=race):
            code, body, process, client, applied = self.run_cli(cli, args)
        self.assertEqual(code, 6)
        process.assert_not_called(); client.assert_not_called(); applied.assert_not_called()

    def test_partial_write_failure_keeps_applied_uncertain_and_not_attempted_objects(self):
        # Review E2E2 M3: a failure on the first, middle or last owned write must report what
        # this run already wrote, without manifest bodies, Secret data, runner output or a retry.
        for fail_at in (1, 2, 3):
            with self.subTest(fail_at=fail_at):
                self.calls = []
                plan = self.saved(); client = Kube(plan["namespace"], secret=self.secret(plan))
                order = [(kind, m["metadata"]["name"]) for kind, m in render.manifests(plan["target"], namespace=plan["namespace"])]
                self.assertEqual(len(order), 3)
                writes = []
                def command(argv, *, stdin, timeout):
                    writes.append(argv)
                    if len(writes) == fail_at:
                        return 1, "private-secret-output", "private-secret-error"
                    return self.command(argv, stdin=stdin, timeout=timeout)
                runner = apply.LiveRunner(client, command_runner=command)
                with self.assertRaises(apply.ApplyBlocked) as caught:
                    api.apply_plan(plan, runner=runner, approve=True, enable_live=True, enable_live_writes=True)
                progress = caught.exception.publication_progress
                rows = [{"kind": k, "name": n} for k, n in order]
                self.assertEqual(progress, {"stage": "apply_owned", "applied": rows[:fail_at - 1],
                                            "uncertain": rows[fail_at - 1], "not_attempted": rows[fail_at:]})
                self.assertEqual(len(writes), fail_at)
                text = json.dumps(progress) + str(caught.exception)
                for secret in ("private-secret", "fixture-private-value", "db.example.invalid"):
                    self.assertNotIn(secret, text)
    def test_refusal_before_the_first_write_reports_nothing_written(self):
        plan=self.saved();plan["target"]["host"]="unapproved.example.invalid"
        client=Kube(plan["namespace"],secret=self.secret(plan))
        with self.assertRaises(apply.ApplyBlocked) as caught:self.run_plan(plan,client)
        self.assertEqual(self.calls,[])
        self.assertEqual(caught.exception.publication_progress["stage"],"before_apply")
        self.assertEqual(caught.exception.publication_progress["applied"],[])
    def test_cli_failure_output_lists_partial_objects_without_secrets(self):
        cli, args, _ = self.cli_fixture()
        plan = api.saved_publication_plan(self.repo, "pg-one", args[args.index("--digest")+1])
        order = [{"kind": k, "name": m["metadata"]["name"]} for k, m in render.manifests(plan["target"], namespace=plan["namespace"])]
        def client(*, runner):
            return Kube(plan["namespace"], secret=self.secret(plan))
        for fail_at in (1, 2, 3):
            with self.subTest(fail_at=fail_at):
                writes = []
                def command(argv, **kwargs):
                    if argv[0] == "aws":
                        return 0, '{"Account":"111122223333"}', ""
                    writes.append(argv)
                    if len(writes) == fail_at:
                        return 1, "private-secret-output", "private-secret-error"
                    return self.command([argv[0], *argv[5:]], **kwargs)
                code, body, _, _, _ = self.run_cli(cli, args, command=command, fake_client=client, apply_plan=api.apply_plan)
                self.assertEqual(code, 6)
                self.assertEqual((body["status"], body["error"], body["failed_stage"]), ("failed", "saved_publication_refused", "apply_owned"))
                self.assertEqual(body["applied_resources"], order[:fail_at - 1])
                self.assertEqual(body["uncertain_resource"], order[fail_at - 1])
                self.assertEqual(body["not_attempted_resources"], order[fail_at:])
                self.assertEqual(len(writes), fail_at)
                self.assertNotIn("private-secret", json.dumps(body)); self.assertNotIn("fixture-private", json.dumps(body))
    def test_reused_exception_instance_reports_this_runs_progress(self):
        # A runner that re-raises one exception object must not leak a previous run's stage.
        reused = RuntimeError("fixture-private-output")
        plan = self.saved(); client = Kube(plan["namespace"], secret=self.secret(plan))
        def refuse_read(plan_dict): raise reused
        runner = apply.LiveRunner(client, command_runner=self.command)
        runner.prepare_registration = refuse_read
        with self.assertRaises(RuntimeError):
            api.apply_plan(plan, runner=runner, approve=True, enable_live=True, enable_live_writes=True)
        self.assertEqual(reused.publication_progress["stage"], "before_apply")
        writes = []
        def command(argv, *, stdin, timeout):
            writes.append(argv)
            if len(writes) == 2: raise reused
            return self.command(argv, stdin=stdin, timeout=timeout)
        with self.assertRaises(RuntimeError):
            api.apply_plan(plan, runner=apply.LiveRunner(client, command_runner=command), approve=True, enable_live=True, enable_live_writes=True)
        self.assertEqual(reused.publication_progress["stage"], "apply_owned")
        self.assertEqual(len(reused.publication_progress["applied"]), 1)
    def test_cli_success_and_preflight_failure_report_written_objects(self):
        cli, args, _ = self.cli_fixture()
        plan = api.saved_publication_plan(self.repo, "pg-one", args[args.index("--digest")+1])
        def command(argv, **kwargs):
            if argv[0] == "aws":
                return 0, '{"Account":"111122223333"}', ""
            return self.command([argv[0], *argv[5:]], **kwargs)
        def client(*, runner):
            return Kube(plan["namespace"], secret=self.secret(plan))
        code, body, _, _, _ = self.run_cli(cli, args, command=command, fake_client=client, apply_plan=api.apply_plan)
        self.assertEqual((code, body["status"], body["resource_count"]), (0, "published_pending", 3))
        self.assertEqual(body["applied_resources"], [{"kind": k, "name": m["metadata"]["name"]} for k, m in render.manifests(plan["target"], namespace=plan["namespace"])])
        code, body, _, _, applied = self.run_cli(cli, args[:-3])
        self.assertEqual((code, body["failed_stage"], body["applied_resources"]), (6, "preflight", []))
        applied.assert_not_called()
    def test_cli_missing_gate_or_malicious_runner_message_never_prints_secret(self):
        cli, args, _ = self.cli_fixture()
        code, body, command, client, applied = self.run_cli(cli, args[:-3])
        self.assertEqual(code, 6)
        command.assert_not_called(); client.assert_not_called(); applied.assert_not_called()
        def fail(*a, **kw): raise RuntimeError("fixture-private-output")
        code, body, command, client, applied = self.run_cli(cli, args, command=fail)
        self.assertEqual(code, 6)
        self.assertEqual(body["error"], "saved_publication_identity_unavailable")
        client.assert_not_called(); applied.assert_not_called()
        self.assertNotIn("fixture-private", json.dumps(body))


if __name__=="__main__":unittest.main()
