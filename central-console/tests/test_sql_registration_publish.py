"""SQL 등록(사용 상태) 변경안의 운영 반영 연결 시험.

배경: s1 실검증(12/02)에서 사용 상태로 등록한 PostgreSQL SQL 이 저장만 되고 그 화면에서 운영 반영할 길이 없었다
(plan 에 publish 가 없어 deploy 가 deployment_plan_required). 이 시험은 사용 상태 SQL 등록에 그 엔진 하나의 게시 계획을
붙이고, 저장 후 게시 버전에 묶어 실행 직전 정확 대조하는지 확인한다.
시험하지 않는 것: 실제 kubectl/클러스터/DB(모두 mock·접근 0), exporter 적재·수집. 임시 저장소 사본에서만 실행한다.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_redis_registration import ADMIN, _Base, deploy_result  # noqa: E402
from test_script_registration import CASES  # noqa: E402
from dbops_console import apply_config, publication  # noqa: E402
from dbops_console import script_registration as SR  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402

DEPLOYED = "databases:\n  aurora_postgresql:\n    - name: fixture-pg\n  aurora_mysql:\n    - name: fixture-my\n"


class SqlRegistrationPublish(_Base):
    def setUp(self):
        super().setUp()
        (self.repo / "config.yaml").write_text(DEPLOYED, encoding="utf-8")

    def payload(self, engine, enabled=True):
        case = CASES[engine]
        return {"engine": engine, "tier": case["tier"], "name": case["name"], "query": case["query"],
                "metrics": [dict(x) for x in case["metrics"]], "enabled": enabled,
                "source_hash": SR.read(self.repo)["source_hash"]}

    @staticmethod
    def runner(calls):
        def run(argv, cwd=None, timeout=None):
            calls.append(list(argv))
            return {"returncode": 0, "stdout": "{}", "stderr": ""}
        return run

    def test_enabled_registration_attaches_single_engine_publish(self):
        for engine in ("postgresql", "mysql"):
            with self.subTest(engine=engine):
                before = apply_config.plan(self.repo, "scripts", {"engine": engine})["version"]
                files, previous, plan = self.service().plan("script_registration", self.payload(engine))
                self.assertTrue(files)
                self.assertIsNone(previous)
                self.assertIs(plan["live_supported"], True)
                publish = plan["publish"]
                self.assertEqual(publish["engines"], [engine])
                self.assertEqual(publish["namespace"], "db-monitoring")
                self.assertEqual(publish["commands"],
                                 ["NAMESPACE=db-monitoring bash scripts/central-sync.sh publish %s" % engine])
                expect = publish["expect"][engine]
                self.assertEqual(set(expect), {"pre_source_hash", "after_source_hash", "version"})
                self.assertEqual(expect["pre_source_hash"], plan["source_hash"])
                self.assertEqual(expect["after_source_hash"], plan["after_source_hash"])
                self.assertNotEqual(expect["version"], before, "저장 후 게시 버전은 저장 전과 달라야 한다")
                self.assertIn(publication.NOTE_SQL_REGISTRATION, plan["notes"])

    def test_disabled_registration_has_no_publish(self):
        _, _, plan = self.service().plan("script_registration", self.payload("postgresql", enabled=False))
        self.assertNotIn("publish", plan)
        self.assertIs(plan["live_supported"], False)

    def test_engine_missing_from_deployed_config_has_no_publish(self):
        _, _, plan = self.service().plan("script_registration", self.payload("sqlserver"))
        self.assertNotIn("publish", plan)
        self.assertIs(plan["live_supported"], False)
        self.assertIn(publication.NOTE_SQL_NOT_DEPLOYED, plan["notes"])

    def test_workshop_layout_has_no_publish_and_deploy_is_refused(self):
        (self.repo / "config.yaml").unlink()
        svc = self.service(runner=lambda *a, **k: self.fail("runner must not run"), live=True)
        change = self.save(svc, self.payload("postgresql"))
        self.assertNotIn("publish", change["plan"])
        with self.assertRaises(ConsoleError) as ctx:
            svc.deploy(ADMIN, change["id"], {"reason": "deploy sql registration"})
        self.assertEqual(ctx.exception.code, "deployment_plan_required")

    def test_deploy_publishes_the_saved_engine_and_binding_matches(self):
        calls = []
        svc = self.service(runner=self.runner(calls), live=True)
        change = self.save(svc, self.payload("postgresql"))
        approved = change["plan"]["publish"]["expect"]["postgresql"]
        self.assertEqual(apply_config.plan(self.repo, "scripts", {"engine": "postgresql"})["version"], approved["version"])
        pending = {"status": "published_pending", "steps": [], "readback": [], "bound_sources": ["x"]}
        with mock.patch.object(apply_config, "execute", return_value=pending) as execute:
            result = svc.deploy(ADMIN, change["id"], {"reason": "deploy sql registration"})
        self.assertEqual(execute.call_count, 1)
        plan = execute.call_args.args[0]
        self.assertEqual(plan["engine"], "postgresql")
        self.assertEqual(plan["version"], approved["version"])
        self.assertTrue(execute.call_args.kwargs.get("confirm"))
        self.assertEqual(len(calls), 1)
        self.assertIn("postgresql-exporter-params", " ".join(calls[0]))
        deploy = deploy_result(result)
        self.assertEqual(deploy["status"], "published_pending")
        binding = deploy["post_save_binding"]["postgresql"]
        self.assertTrue(binding["match"], binding)
        self.assertEqual(binding["post_save_version"], approved["version"])

    def test_post_save_drift_is_refused_before_cluster(self):
        calls = []
        svc = self.service(runner=self.runner(calls), live=True)
        change = self.save(svc, self.payload("postgresql"))
        with (self.repo / "custom-metrics/postgresql/standard.yaml").open("a", encoding="utf-8", newline="") as handle:
            handle.write("\n# drift after approval\n")
        with mock.patch.object(apply_config, "execute", side_effect=AssertionError("cluster step must not run")) as execute:
            result = svc.deploy(ADMIN, change["id"], {"reason": "deploy sql registration"})
        self.assertEqual(execute.call_count, 0)
        self.assertEqual(calls, [])
        deploy = deploy_result(result)
        self.assertEqual(deploy["status"], "not_executed")
        binding = deploy["post_save_binding"]["postgresql"]
        self.assertFalse(binding["match"])
        self.assertTrue(any("version" in problem for problem in binding["problems"]), binding["problems"])

    def test_expect_engine_mismatch_is_refused(self):
        change = {"section": "script_registration",
                  "plan": {"publish": {"engines": ["postgresql"], "expect": {"mysql": {"version": "console-x"}}}}}
        with self.assertRaises(Exception):
            publication._post_save_binding(change, ["postgresql"], {"postgresql": {"version": "console-x"}})


if __name__ == "__main__":
    import unittest
    unittest.main()
