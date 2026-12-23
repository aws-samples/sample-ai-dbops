"""Offline approved registration publication with fake CLI and scrape runners."""
from copy import deepcopy
import base64
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/"central-console"))
from dbops_console import target_registration as reg, target_publication as pub, targets, exclusion_publication
PG_CRED_REF="manual-pg"            # secret NAME references (no secret values)
VK_CRED_REF="manual-vk"
KV_CRED_REF="manual-kv"
NO_CRED_REF=""
VK_DEFAULT_KEY_NAME="password"     # JSON key name inside the Valkey secret
FIXTURE_KUBE_BEARER="fixture-private-token"   # fake kubeconfig bearer, also used as a forbidden inline value
PG={"id":"pg-one","engine":"postgresql","host":"db.example.invalid","secret_name":PG_CRED_REF}

class Publication(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=Path.home()/".aki/tmp");self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)
        (self.repo/"deploy.sh").write_text("#!/bin/bash\n",encoding="utf-8")
        (self.repo/"config.yaml").write_text("eks:\n  cluster_name: fixture-cluster\naws_region: ap-northeast-2\naws_account_id: '111122223333'\n",encoding="utf-8")
        for package in ("dbops_manual","dbops_retirement"):
            shutil.copytree(ROOT/"scripts/lib"/package,self.repo/"scripts/lib"/package,ignore=shutil.ignore_patterns("__pycache__"))
        for relative in ("scripts/lib/dbops_scrape_publication.py","scripts/lib/dbops_target_exclusions.py","scripts/lib/dbops_discovery_settings.py","installer/scripts/lib/dbops_cloudwatch_scope.py","scripts/cloudwatch-scope.py","scripts/lib/dbops_redis_scrape.py"):
            dest=self.repo/relative;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(ROOT/relative,dest)
        arn="arn:aws:eks:ap-northeast-2:111122223333:cluster/fixture-cluster"
        self.kube=self.repo/"kube.json"
        self.kube.write_text(json.dumps({"current-context":"fixture-cluster","clusters":[{"name":arn,"cluster":{"server":"https://fixture.eks.amazonaws.com","certificate-authority-data":base64.b64encode(b"-----BEGIN CERTIFICATE-----fixture").decode()}}],"contexts":[{"name":"fixture-cluster","context":{"cluster":arn,"user":"host-role"}}],"users":[{"name":"host-role","user":{"token":FIXTURE_KUBE_BEARER}}]}),encoding="utf-8")
        self.env=patch.dict(os.environ,{"KUBECONFIG":str(self.kube)});self.env.start();self.addCleanup(self.env.stop)
        self.calls=[]
    def change(self,target=PG,operation="create"):
        files,_,meta=reg.plan(self.repo,{"operation":operation,"target":deepcopy(target)})
        for row in files:
            path=self.repo/row["path"];path.parent.mkdir(parents=True,exist_ok=True);path.write_text(row["after_text"],encoding="utf-8")
        return {"section":"target_registration","status":"saved_local","approved_by":"admin","approved_at":"fixture","plan":meta,"files":files}
    def runner(self,argv,**kwargs):
        self.calls.append(argv)
        return {"returncode":0,"stdout":json.dumps({"schema":"dbops-manual-publication-result/1","status":"published_pending","target_id":argv[4],"digest":argv[6],"exporter_applied":True}),"stderr":"fixture-private-output"}
    def execute(self,change,runner=None,scrape=None):
        def publish(repo,worker,version,expected_sha256=None):
            self.assertEqual(expected_sha256,change["plan"]["source_bindings"]["scrape"]["sha256"])
            return scrape or {"status":"verified","steps":[],"readback":[{"id":"scrape-readback","ok":True}]}
        with patch.object(exclusion_publication,"publish_current",side_effect=publish):
            return pub.execute(self.repo,change,runner or self.runner)
    def test_create_and_update_bind_then_publish_without_claiming_up(self):
        for target,operation in ((PG,"create"),({**PG,"host":"new.example.invalid"},"update")):
            change=self.change(target,operation);result=self.execute(change)
            self.assertTrue(change["plan"]["live_supported"])
            for field in ("engines","namespace","commands","verify"):self.assertIn(field,change["plan"]["publish"])
            self.assertEqual(result["status"],"published_pending");self.assertFalse(result["collector_verified"])
            self.assertEqual(result["readback"],[{"id":"scrape-readback","ok":True}])
            self.assertNotIn("fixture-private",json.dumps(result));self.assertNotIn("file_plans",change["plan"])
    def test_approval_digest_and_saved_source_drift_refused_before_runner(self):
        base=self.change()
        for mutate in (lambda c:c.update(status="draft"),lambda c:c.pop("approved_by"),lambda c:c["plan"]["publish"].update(digest="a"*64),lambda c:c["files"].pop()):
            change=deepcopy(base);mutate(change);self.assertEqual(self.execute(change)["status"],"not_executed")
        self.kube.write_text(self.kube.read_text(encoding="utf-8")+" ",encoding="utf-8")
        self.assertEqual(self.execute(base)["status"],"not_executed");self.assertEqual(self.calls,[])
    def test_unavailable_context_stays_local_only_and_cannot_auto_promote(self):
        self.kube.unlink();change=self.change()
        self.assertFalse(change["plan"]["live_supported"]);self.assertNotIn("publish",change["plan"])
        self.assertEqual(self.execute(change)["status"],"not_executed");self.assertEqual(self.calls,[])
    def test_worker_and_scrape_failures_never_leak_raw_messages(self):
        change=self.change()
        def bad(argv,**kwargs):self.calls.append(argv);return {"returncode":1,"stdout":"fixture-private-output","stderr":"fixture-private-error"}
        result=self.execute(change,bad);self.assertEqual(result["status"],"failed");self.assertEqual(len(self.calls),1)
        self.assertNotIn("fixture-private",json.dumps(result))
        result=self.execute(change,scrape={"status":"failed","notes":["fixture-private-output"]})
        self.assertEqual(result["status"],"failed");self.assertNotIn("fixture-private",json.dumps(result))
    def test_partial_exporter_failure_shows_applied_uncertain_and_not_attempted(self):
        # Review E2E2 M3: keep the CLI's kind/name progress, show it, never retry or leak output.
        change=self.change()
        rows=[{"kind":"deployments","name":"dbops-manual-pg-one"},{"kind":"services","name":"dbops-manual-pg-one"},{"kind":"poddisruptionbudgets","name":"dbops-manual-pg-one"}]
        def partial(argv,**kwargs):
            self.calls.append(argv)
            return {"returncode":6,"stdout":json.dumps({"schema":"dbops-manual-publication-result/1","status":"failed","error":"saved_publication_refused",
                "failed_stage":"apply_owned","applied_resources":rows[:1],"uncertain_resource":rows[1],"not_attempted_resources":rows[2:],
                "collector_verified":False,"extra":"fixture-private-output"}),"stderr":"fixture-private-error"}
        result=self.execute(change,partial)
        self.assertEqual(result["status"],"failed");self.assertEqual(len(self.calls),1)
        self.assertEqual((result["failed_stage"],result["applied_resources"],result["uncertain_resource"],result["not_attempted_resources"]),
                         ("apply_owned",rows[:1],rows[1],rows[2:]))
        self.assertIn("반영됨: deployments/dbops-manual-pg-one",result["notes"][1])
        self.assertIn("상태 불확실(실패): services/dbops-manual-pg-one",result["notes"][1])
        self.assertEqual(result["steps"][0]["detail"],result["notes"][1]);self.assertFalse(result["steps"][0]["ok"])
        self.assertNotIn("fixture-private",json.dumps(result,ensure_ascii=False))
    def test_first_object_failure_never_claims_a_partial_apply(self):
        change=self.change()
        rows=[{"kind":"deployments","name":"dbops-manual-pg-one"},{"kind":"services","name":"dbops-manual-pg-one"},{"kind":"poddisruptionbudgets","name":"dbops-manual-pg-one"}]
        def first(argv,**kwargs):
            self.calls.append(argv)
            return {"returncode":6,"stdout":json.dumps({"schema":"dbops-manual-publication-result/1","status":"failed","error":"saved_publication_refused",
                "failed_stage":"apply_owned","applied_resources":[],"uncertain_resource":rows[0],"not_attempted_resources":rows[1:],"collector_verified":False}),"stderr":""}
        result=self.execute(change,first)
        self.assertEqual((result["status"],result["applied_resources"],result["uncertain_resource"]),("failed",[],rows[0]))
        self.assertNotIn("일부만 반영",result["notes"][1]);self.assertIn("확인된 반영: 없음",result["notes"][1])
        self.assertIn("상태 불확실(실패): deployments/dbops-manual-pg-one",result["notes"][1])
        self.assertIn("시도 안 함: services/dbops-manual-pg-one, poddisruptionbudgets/dbops-manual-pg-one",result["notes"][1])
    def test_preflight_malformed_and_unknown_failures_never_overclaim(self):
        change=self.change()
        def cli(body,code=6):
            def run(argv,**kwargs):self.calls.append(argv);return {"returncode":code,"stdout":json.dumps(body),"stderr":""}
            return run
        base={"schema":"dbops-manual-publication-result/1","status":"failed","error":"saved_publication_refused","collector_verified":False}
        result=self.execute(change,cli({**base,"failed_stage":"preflight","applied_resources":[]}))
        self.assertEqual((result["failed_stage"],result["applied_resources"]),("preflight",[]));self.assertIn("쓴 객체는 없습니다",result["notes"][1])
        for body in ({**base,"failed_stage":"apply_owned","applied_resources":[{"kind":"secrets","name":"fixture-private"}],"uncertain_resource":{"kind":"services","name":"x"},"not_attempted_resources":[]},
                     {**base,"failed_stage":"apply_owned","applied_resources":[{"kind":"services","name":"Bad Name fixture-private"}],"uncertain_resource":{"kind":"services","name":"x"},"not_attempted_resources":[]},
                     {**base,"failed_stage":"preflight","applied_resources":[{"kind":"services","name":"x"}]},
                     {**base,"failed_stage":"apply_unknown"},{**base,"failed_stage":"fixture-private"},{"schema":"other","status":"failed","failed_stage":"preflight","applied_resources":[]}):
            with self.subTest(body=body):
                result=self.execute(change,cli(body))
                self.assertEqual((result["status"],result["failed_stage"]),("failed","apply_unknown"))
                self.assertNotIn("applied_resources",result);self.assertIn("확인할 수 없습니다",result["notes"][1])
                self.assertNotIn("fixture-private",json.dumps(result,ensure_ascii=False))
        # rc 0 with a failed body is never read as progress.
        result=self.execute(change,cli({**base,"failed_stage":"preflight","applied_resources":[]},code=0))
        self.assertEqual(result["failed_stage"],"apply_unknown")
        def boom(argv,**kwargs):raise RuntimeError("fixture-private-output")
        result=self.execute(change,boom)
        self.assertEqual(result["status"],"failed");self.assertIn("확인할 수 없습니다",result["notes"][1])
        self.assertNotIn("fixture-private",json.dumps(result,ensure_ascii=False))
    def test_exporter_success_then_scrape_failure_keeps_exporter_objects(self):
        change=self.change()
        rows=[{"kind":"deployments","name":"dbops-manual-pg-one"},{"kind":"services","name":"dbops-manual-pg-one"}]
        def ok(argv,**kwargs):
            self.calls.append(argv)
            return {"returncode":0,"stdout":json.dumps({"schema":"dbops-manual-publication-result/1","status":"published_pending","target_id":argv[4],"digest":argv[6],"exporter_applied":True,"applied_resources":rows}),"stderr":""}
        result=self.execute(change,ok,scrape={"status":"failed","notes":["fixture-private-output"]})
        self.assertEqual((result["status"],result["exporter_applied"],result["applied_resources"]),("failed",True,rows))
        self.assertIn("스크레이프 게시 또는 재검증에서 실패",result["notes"][1]);self.assertIn("deployments/dbops-manual-pg-one",result["notes"][1])
        self.assertTrue(result["steps"][0]["ok"]);self.assertEqual(len(self.calls),1)
        self.assertNotIn("fixture-private",json.dumps(result,ensure_ascii=False))
        result=self.execute(change,ok)
        self.assertEqual((result["status"],result["applied_resources"]),("published_pending",rows))
    def test_valkey_console_defaults_password_key_but_cli_legacy_is_unchanged(self):
        self.change({"id":"vk-one","engine":"valkey","host":"vk.example.invalid","secret_name":VK_CRED_REF})
        self.assertEqual(targets.rollback_payload(self.repo,"vk-one")["target"]["secret"]["keys"],{"auth_token":VK_DEFAULT_KEY_NAME})
    def test_console_rejects_no_secret_plaintext_and_credential_values(self):
        for engine in ("redis","valkey"):
            target={"id":"kv-one","engine":engine,"host":"kv.example.invalid","secret_name":KV_CRED_REF}
            cases = (({"secret_name":NO_CRED_REF,"secret":{"absent_ack":"no AUTH fixture"}}, "기존 Secret 참조"),
                     ({"tls":{"mode":"plaintext","insecure_ack":"test transport risk"}}, "TLS가 필요"),
                     ({"password":FIXTURE_KUBE_BEARER}, "허용되지 않은 대상 필드"))
            for extra, reason in cases:
                with self.subTest(engine=engine, reason=reason):
                    with self.assertRaisesRegex(ValueError, reason):
                        reg.plan(self.repo,{"operation":"create","target":{**target,**extra}})
    def test_fixed_argv_refuses_paths_options_whitespace_and_nonhex(self):
        for target,digest in (("--help","a"*64),("../target","a"*64),("target ","a"*64),("target","A"*64)):
            with self.assertRaisesRegex(ValueError,"수동 대상 게시 식별자가 올바르지 않습니다"):pub.argv_for(target,digest)

if __name__=="__main__":unittest.main()
