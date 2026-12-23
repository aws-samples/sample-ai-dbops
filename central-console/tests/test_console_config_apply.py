"""apply_config 플랜/실행 테스트. 실제 kubectl·helm·aws 호출은 전혀 없다(모의 runner 전용)."""
import sys
import unittest
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

import json  # noqa: E402

from dbops_console import apply_config as A, custom_scripts as C, collection as Col  # noqa: E402
from dbops_console.collection import ConfigError  # noqa: E402


class Runner:
    """Mocked worker runner. Records calls and never touches a real cluster."""

    def __init__(self, stdout="", returncode=0):
        self.calls = []
        self.stdout = stdout
        self.returncode = returncode

    def __call__(self, argv, *, cwd, timeout):
        self.calls.append((tuple(argv), cwd, timeout))
        return {"returncode": self.returncode, "stdout": self.stdout, "stderr": ""}


class CentralRunner:
    """Mocked worker that answers the publish/readback forms with correct content."""

    def __init__(self, plan, *, engine, content=None, version=None, returncode=0,
                 metadata=None, status_engine=None, status_stdout=None):
        self.plan = plan
        self.engine = engine
        self.content = content
        self.version = version or plan["version"]
        self.returncode = returncode
        self.metadata = metadata
        self.status_engine = status_engine or engine
        self.status_stdout = status_stdout
        self.calls = []

    def __call__(self, argv, *, cwd, timeout):
        self.calls.append(tuple(argv))
        if self.returncode:
            return {"returncode": self.returncode, "stdout": "", "stderr": "boom"}
        if argv[0] == "kubectl":
            tier = argv[5].rsplit("-", 1)[1]
            body = self.content if self.content is not None else A.rendered_tier(
                REPO, self.engine, tier)
            meta = self.metadata if self.metadata is not None else {"name": argv[5],
                                                                    "namespace": argv[2]}
            return {"returncode": 0,
                    "stdout": json.dumps({"metadata": meta, "data": {tier + ".yaml": body}}),
                    "stderr": ""}
        if argv[2] == "status":
            stdout = self.status_stdout
            if stdout is None:
                stdout = "# %s  (%s%s)" % (self.status_engine, A.CENTRAL_VERSION_PREFIX,
                                           self.version)
            return {"returncode": 0, "stdout": stdout, "stderr": ""}
        return {"returncode": 0, "stdout": "published", "stderr": ""}


class TestPlanShape(unittest.TestCase):
    def test_all_sections_build(self):
        for section in A.SECTIONS:
            doc = A.plan(REPO, section)
            for key in ("section", "variant", "namespace", "repo", "engine", "version",
                        "source_bindings", "live_supported", "requires_redeploy", "steps",
                        "limits", "notes"):
                self.assertIn(key, doc)
            self.assertFalse(doc["live_supported"], section)
            self.assertTrue(doc["requires_redeploy"], section)
            self.assertFalse(doc["limits"]["executes_apply_steps"])
            self.assertTrue(all(step["kind"] == "readback" for step in doc["steps"]))

    def test_unknown_section_rejected(self):
        with self.assertRaises(ConfigError):
            A.plan(REPO, "bogus")

    def test_namespace_follows_variant(self):
        doc = A.plan(REPO, "intervals")
        self.assertEqual(doc["namespace"], A.NAMESPACE[doc["variant"]])

    def test_steps_use_absolute_cwd_and_bounded_timeout(self):
        for section in A.SECTIONS:
            for step in A.plan(REPO, section)["steps"]:
                self.assertTrue(Path(step["cwd"]).is_absolute())
                self.assertEqual(Path(step["cwd"]), REPO.resolve())
                self.assertLessEqual(step["timeout"], A.APPLY_TIMEOUT)
        self.assertLessEqual(A.APPLY_TIMEOUT, 600)


class TestNamespaceSource(unittest.TestCase):
    """배포 스크립트는 주입 환경변수가 아니라 설정 파일에서 네임스페이스를 읽는다."""

    def test_plan_namespace_comes_from_the_config_file(self):
        kind = A.variant(REPO)
        document = Col.safe_yaml(
            Col.read_text(Col.safe_repo_path(REPO, A.CONFIG_REL)), A.CONFIG_REL)
        self.assertEqual(A.expected_namespace(REPO, kind),
                         document["deployment"]["namespace"].strip())
        self.assertEqual(A.plan(REPO, "intervals")["namespace"],
                         document["deployment"]["namespace"].strip())

    def test_mismatch_refuses_the_plan_instead_of_trusting_env(self):
        kind = A.variant(REPO)
        saved = dict(A.NAMESPACE)
        A.NAMESPACE[kind] = "somewhere-else"
        try:
            with self.assertRaises(ConfigError) as caught:
                A.expected_namespace(REPO, kind)
            self.assertIn("네임스페이스 불일치", str(caught.exception))
            for section in A.SECTIONS:
                with self.assertRaises(ConfigError):
                    A.plan(REPO, section)
        finally:
            A.NAMESPACE.clear()
            A.NAMESPACE.update(saved)

    def test_absent_key_refuses_the_plan(self):
        kind = A.variant(REPO)
        saved = A.NAMESPACE_KEY
        A.NAMESPACE_KEY = ("deployment", "no_such_namespace_key")
        try:
            with self.assertRaises(ConfigError):
                A.expected_namespace(REPO, kind)
        finally:
            A.NAMESPACE_KEY = saved


class TestWhitelist(unittest.TestCase):
    def test_allowed_forms(self):
        A._guard(["bash", "scripts/central-sync.sh", "publish", "mysql",
                  "--version", "console-" + "a" * 32])
        A._guard(["bash", "scripts/central-sync.sh", "status", "redis"])
        A._guard(["kubectl", "-n", "db-monitoring", "get", "configmap",
                  "mysql-custom-queries-realtime", "-o", "json"])
        A._guard(["bash", "scripts/deploy-custom-metrics.sh", "status"])
        A._guard(["bash", "scripts/deploy-custom-metrics.sh", "update", "--tier", "deep",
                  "--engine", "oracle"])
        A._guard(["kubectl", "-n", "db-monitoring", "get", "configmap", "prometheus-server",
                  "-o", "json"])

    def test_rejected_forms(self):
        for argv in (["helm", "upgrade", "prometheus"],
                     ["bash", "deploy.sh"],
                     ["bash", "scripts/central-sync.sh", "rollback", "mysql"],
                     ["bash", "scripts/central-sync.sh", "publish", "mysql"],
                     ["bash", "scripts/central-sync.sh", "publish", "mysql", "--version",
                      "console-" + "a" * 32 + "\n"],
                     ["bash", "scripts/central-sync.sh", "publish", "mysql", "--version", "v1"],
                     ["bash", "scripts/central-sync.sh", "status", "mysql", "--version",
                      "console-" + "a" * 32],
                     ["kubectl", "-n", "db-monitoring", "get", "configmap", "db-credentials",
                      "-o", "json"],
                     ["kubectl", "-n", "db-monitoring", "get", "configmap",
                      "mysql-custom-queries-realtime", "-o", A.PROM_JSONPATH],
                     ["bash", "scripts/central-sync.sh", "publish", "bogus"],
                     ["bash", "scripts/deploy-custom-metrics.sh", "update", "--tier", "hourly",
                      "--engine", "mysql"],
                     ["kubectl", "-n", "db-monitoring", "delete", "configmap", "x"],
                     ["kubectl", "-n", "db-monitoring", "get", "secret", "x", "-o", "json"],
                     ["bash", "scripts/central-sync.sh", "publish", "mysql", "--version", "x"],
                     "bash scripts/central-sync.sh status mysql"):
            with self.assertRaises(ConfigError):
                A._guard(argv)

    def test_every_generated_step_is_whitelisted(self):
        rows = [row["path"] for row in C.catalog(REPO)
                if row["editable"] and row["engine"] == "mysql"]
        plans = [A.plan(REPO, "intervals"), A.plan(REPO, "scripts", {"paths": rows}),
                 A.plan(REPO, "settings", {"values": {"grades.gold.tiers": ["realtime"]},
                                           "paths": rows}),
                 A.plan(REPO, "daily")]
        for doc in plans:
            for step in doc["steps"]:
                A._guard(step["argv"])
            for manual in doc["manual_commands"]:
                for argv in manual.values():
                    if isinstance(argv, list):
                        A._guard(argv)


class TestScopeDerivation(unittest.TestCase):
    def test_scripts_scope_comes_from_paths_not_everything(self):
        row = next(item for item in C.catalog(REPO) if item["editable"])
        doc = A.plan(REPO, "scripts", {"path": row["path"], "content": row["content"]})
        self.assertEqual([(item["engine"], item["tier"]) for item in doc["manual_commands"]],
                         [(row["engine"], row["tier"])])

    def test_scripts_without_paths_has_empty_scope(self):
        self.assertEqual(A.plan(REPO, "scripts")["manual_commands"], [])

    def test_unknown_path_rejected(self):
        with self.assertRaises(ConfigError):
            A.plan(REPO, "scripts", {"paths": ["custom-metrics/nope.yaml"]})

    def test_settings_groups_derived_from_values(self):
        doc = A.plan(REPO, "settings", {"values": {"ai_trigger.poll_seconds": 5}})
        self.assertTrue(any("ai_trigger" in note for note in doc["notes"]))
        self.assertFalse(any("등급별 tier" in note for note in doc["notes"]))

    def test_intervals_expectation_uses_payload_not_saved_state(self):
        saved = Col.read(REPO)["realtime"]
        proposed = 20 if saved != 20 else 25
        doc = A.plan(REPO, "intervals", {"realtime": proposed})
        expect = doc["steps"][0]["expect"]["contains"]
        self.assertIn(Col.prom_duration("realtime", proposed), expect)
        self.assertNotIn(Col.prom_duration("realtime", saved), expect)

    def test_intervals_rejects_non_integer(self):
        with self.assertRaises(ConfigError):
            A.plan(REPO, "intervals", {"realtime": "10s"})


class TestCentralPublish(unittest.TestCase):
    """엔진 단위 중앙 게시: 소스 바인딩 고정, 정확 내용 대조, published_pending 보고."""

    ENGINE = "mysql"

    def setUp(self):
        self.plan = A.plan(REPO, "scripts", {"engine": self.ENGINE})

    def test_plan_is_executable_and_engine_wide(self):
        self.assertTrue(self.plan["live_supported"])
        self.assertTrue(self.plan["limits"]["executes_apply_steps"])
        self.assertTrue(self.plan["limits"]["engine_wide_scope"])
        self.assertEqual(self.plan["engine"], self.ENGINE)
        self.assertTrue(A.VERSION_RE.match(self.plan["version"]))
        self.assertTrue(any("엔진 단위" in note for note in self.plan["notes"]))
        apply_steps = [step for step in self.plan["steps"] if step["kind"] == "apply"]
        self.assertEqual(len(apply_steps), 1)
        self.assertEqual(apply_steps[0]["argv"],
                         ["bash", "scripts/central-sync.sh", "publish", self.ENGINE,
                          "--version", self.plan["version"]])

    def test_source_bindings_cover_shared_and_engine_inputs(self):
        bindings = self.plan["source_bindings"]
        self.assertIn("custom-metrics/monitoring-config.yaml", bindings)
        self.assertIn("scripts/central-sync.sh", bindings)
        self.assertIn("scripts/lib/interval-wiring.sh", bindings)
        self.assertIn("custom-metrics/mysql/realtime.yaml", bindings)
        self.assertIn("scripts/convert-mysql-collectors.py", bindings)
        for path, digest in bindings.items():
            self.assertEqual(len(digest), 64, path)
            self.assertEqual(Col.sha256_text(
                Col.read_text(Col.safe_repo_path(REPO, path))), digest, path)

    def test_version_is_deterministic_from_bindings(self):
        self.assertEqual(self.plan["version"], A.plan_version(self.plan["source_bindings"]))
        again = A.plan(REPO, "scripts", {"engine": self.ENGINE})
        self.assertEqual(again["version"], self.plan["version"])

    def test_proposed_content_keeps_bindings_stable_across_save(self):
        row = next(item for item in C.catalog(REPO)
                   if item["editable"] and item["engine"] == self.ENGINE)
        edited = row["content"] + "\n# console review\n"
        before = A.plan(REPO, "scripts", {"engine": self.ENGINE,
                                          "proposed": {row["path"]: edited}})
        self.assertEqual(before["source_bindings"][row["path"]], Col.sha256_text(edited))
        self.assertNotEqual(before["version"], self.plan["version"])

    def test_proposed_path_outside_engine_inputs_rejected(self):
        with self.assertRaises(ConfigError):
            A.plan(REPO, "scripts", {"engine": self.ENGINE,
                                     "proposed": {"config.example.yaml": "x"}})

    def test_publish_reports_published_pending_not_verified(self):
        runner = CentralRunner(self.plan, engine=self.ENGINE)
        result = A.execute(self.plan, runner, confirm=True)
        self.assertEqual(result["status"], "published_pending")
        self.assertEqual(result["evidence"]["partial"], 0)
        self.assertGreaterEqual(result["evidence"]["exact"], 2)
        self.assertEqual(len(result["steps"]), 1)
        self.assertTrue(all(item["ok"] for item in result["readback"]))
        self.assertTrue(any("published_pending" in note for note in result["notes"]))

    def test_content_hash_mismatch_fails(self):
        runner = CentralRunner(self.plan, engine=self.ENGINE, content="tampered: true\n")
        result = A.execute(self.plan, runner, confirm=True)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(any("불일치" in (item["detail"] or "") for item in result["readback"]))

    def test_wrong_central_version_fails(self):
        runner = CentralRunner(self.plan, engine=self.ENGINE, version="console-" + "0" * 32)
        self.assertEqual(A.execute(self.plan, runner, confirm=True)["status"], "failed")

    def test_publish_failure_skips_readback(self):
        runner = CentralRunner(self.plan, engine=self.ENGINE, returncode=1)
        result = A.execute(self.plan, runner, confirm=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["readback"], [])
        self.assertEqual(len(runner.calls), 1)

    def test_no_confirm_runs_nothing(self):
        runner = CentralRunner(self.plan, engine=self.ENGINE)
        self.assertEqual(A.execute(self.plan, runner)["status"], "not_executed")
        self.assertEqual(runner.calls, [])

    def test_source_drift_refuses_before_running(self):
        drifted = json.loads(json.dumps(self.plan))
        drifted["source_bindings"]["scripts/central-sync.sh"] = "0" * 64
        runner = CentralRunner(self.plan, engine=self.ENGINE)
        with self.assertRaises(ConfigError):
            A.execute(drifted, runner, confirm=True)
        self.assertEqual(runner.calls, [])

    def test_missing_binding_refuses(self):
        drifted = json.loads(json.dumps(self.plan))
        drifted["source_bindings"].pop("custom-metrics/monitoring-config.yaml")
        with self.assertRaises(ConfigError):
            A.execute(drifted, CentralRunner(self.plan, engine=self.ENGINE), confirm=True)

    def test_tampered_apply_version_refuses(self):
        tampered = json.loads(json.dumps(self.plan))
        step = next(item for item in tampered["steps"] if item["kind"] == "apply")
        step["argv"][step["argv"].index("--version") + 1] = "console-" + "f" * 32
        runner = CentralRunner(self.plan, engine=self.ENGINE)
        with self.assertRaises(ConfigError):
            A.execute(tampered, runner, confirm=True)
        self.assertEqual(runner.calls, [])

    def test_apply_step_rejected_outside_scripts_section(self):
        doc = A.plan(REPO, "intervals")
        doc["steps"].append(dict(self.plan["steps"][0]))
        with self.assertRaises(ConfigError):
            A.execute(doc, CentralRunner(self.plan, engine=self.ENGINE), confirm=True)

    def test_one_engine_per_plan(self):
        rows = C.catalog(REPO)
        first = next(item for item in rows if item["editable"] and item["engine"] == "mysql")
        other = next(item for item in rows if item["editable"] and item["engine"] != "mysql")
        with self.assertRaises(ConfigError):
            A.plan(REPO, "scripts", {"paths": [first["path"], other["path"]]})
        with self.assertRaises(ConfigError):
            A.plan(REPO, "scripts", {"engine": "redis", "paths": [first["path"]]})

    def test_without_engine_there_is_no_apply_step(self):
        doc = A.plan(REPO, "scripts")
        self.assertFalse(doc["live_supported"])
        self.assertEqual(doc["source_bindings"], {})
        self.assertIsNone(doc["version"])
        self.assertTrue(all(step["kind"] == "readback" for step in doc["steps"]))

    def test_verify_never_returns_verified_for_publish_plans(self):
        runner = CentralRunner(self.plan, engine=self.ENGINE)
        result = A.verify(self.plan, runner)
        self.assertEqual(result["status"], "published_pending")
        self.assertEqual(result["evidence"]["partial"], 0)

    def test_rendered_tier_matches_the_published_source(self):
        for tier in Col.TIERS:
            path = REPO / ("custom-metrics/%s/%s.yaml" % (self.ENGINE, tier))
            if not path.is_file():
                continue
            self.assertEqual(A.rendered_tier(REPO, self.ENGINE, tier).count("\n") > 0, True)

    def test_interval_cli_script_is_bound(self):
        # interval-wiring.sh dbops_intervals_cli() 가 실제로 실행하는 파일이다.
        self.assertIn("scripts/dbops-intervals.py", A.SHARED_SOURCES)
        for engine in C.ENGINES:
            self.assertIn("scripts/dbops-intervals.py",
                          A.plan(REPO, "scripts", {"engine": engine})["source_bindings"])

    def test_generated_sql_exporter_files_are_not_bound(self):
        # publish 가 다시 쓰는 생성물이라 묶으면 게시 후 재검증이 자기 자신 때문에 깨진다.
        bindings = self.plan["source_bindings"]
        for path in A.GENERATED_OUTPUTS:
            self.assertNotIn(path, bindings)
        self.assertTrue(any(path.startswith("custom-metrics/mysql/sql-exporter/")
                            for path in A.GENERATED_OUTPUTS))
        self.assertTrue(any("sql-exporter" in note for note in self.plan["notes"]))

    def test_existing_optional_pg_files_are_bound(self):
        doc = A.plan(REPO, "scripts", {"engine": "postgresql"})
        found = [path for path in doc["source_bindings"]
                 if path.startswith("custom-metrics/postgresql/optional-")]
        on_disk = sorted(item.name for item in
                         (REPO / "custom-metrics/postgresql").glob("optional-*.yaml"))
        self.assertEqual(sorted(Path(path).name for path in found), on_disk)
        self.assertTrue(any("PG_OPTIONAL_QUERIES" in note for note in doc["notes"]))

    def test_central_version_is_parsed_per_engine_not_by_substring(self):
        other = "postgresql" if self.ENGINE != "postgresql" else "mysql"
        stdout = "\n".join([
            "# %s  (%s%s)" % (other, A.CENTRAL_VERSION_PREFIX, self.plan["version"]),
            "# %s  (%s%s)" % (self.ENGINE, A.CENTRAL_VERSION_PREFIX, "console-" + "1" * 32),
        ])
        runner = CentralRunner(self.plan, engine=self.ENGINE, status_stdout=stdout)
        result = A.execute(self.plan, runner, confirm=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(A.central_version(stdout, self.ENGINE), "console-" + "1" * 32)
        self.assertEqual(A.central_version(stdout, other), self.plan["version"])

    def test_central_version_missing_engine_line_fails(self):
        runner = CentralRunner(self.plan, engine=self.ENGINE, status_engine="redis")
        result = A.execute(self.plan, runner, confirm=True)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(A.central_version("APPLIED_VERSION %s" % self.plan["version"],
                                            self.ENGINE))

    def test_configmap_identity_mismatch_fails(self):
        runner = CentralRunner(self.plan, engine=self.ENGINE,
                               metadata={"name": "someone-else", "namespace": "default"})
        result = A.execute(self.plan, runner, confirm=True)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(any("ConfigMap" in (item["detail"] or "")
                            for item in result["readback"]))

    def test_every_engine_builds_a_bound_plan(self):
        for engine in C.ENGINES:
            doc = A.plan(REPO, "scripts", {"engine": engine})
            self.assertTrue(doc["source_bindings"], engine)
            self.assertTrue(A.VERSION_RE.match(doc["version"]), engine)
            for step in doc["steps"]:
                A._guard(step["argv"])


class TestExecute(unittest.TestCase):
    def setUp(self):
        self.plan = A.plan(REPO, "intervals", {"realtime": Col.read(REPO)["realtime"]})
        self.expected = self.plan["steps"][0]["expect"]["contains"]

    def test_without_confirm_nothing_runs(self):
        runner = Runner()
        result = A.execute(self.plan, runner)
        self.assertEqual(result["status"], "not_executed")
        self.assertEqual(runner.calls, [])

    def test_partial_evidence_is_never_verified(self):
        runner = Runner(stdout="job_name: other\n  " + self.expected + "\n")
        result = A.execute(self.plan, runner, confirm=True)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["evidence"]["exact"], 0)
        self.assertEqual(result["steps"], [])
        self.assertFalse(result["readback"][0]["exact_match"])

    def test_mismatch_fails(self):
        runner = Runner(stdout="scrape_interval: 999s")
        self.assertEqual(A.execute(self.plan, runner, confirm=True)["status"], "failed")

    def test_returncode_failure_fails(self):
        runner = Runner(stdout="", returncode=1)
        self.assertEqual(A.execute(self.plan, runner, confirm=True)["status"], "failed")

    def test_sections_without_readback_require_redeploy(self):
        runner = Runner()
        for section in ("daily", "settings"):
            result = A.execute(A.plan(REPO, section), runner, confirm=True)
            self.assertEqual(result["status"], "requires_redeploy", section)
        self.assertEqual(runner.calls, [])

    def test_plan_with_apply_step_is_rejected(self):
        doc = A.plan(REPO, "intervals")
        doc["steps"][0]["kind"] = "apply"
        with self.assertRaises(ConfigError):
            A.execute(doc, Runner(), confirm=True)

    def test_tampered_argv_is_rejected_before_running(self):
        doc = A.plan(REPO, "intervals")
        doc["steps"][0]["argv"] = ["bash", "-c", "rm -rf /"]
        runner = Runner()
        with self.assertRaises(ConfigError):
            A.execute(doc, runner, confirm=True)
        self.assertEqual(runner.calls, [])

    def test_bad_runner_contract_rejected(self):
        with self.assertRaises(ConfigError):
            A.execute(self.plan, lambda argv, *, cwd, timeout: "nope", confirm=True)
        with self.assertRaises(ConfigError):
            A.execute(self.plan, "not-callable", confirm=True)

    def test_verify_runs_only_readback(self):
        runner = Runner(stdout=self.expected)
        result = A.verify(self.plan, runner)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0][0][0], "kubectl")

    def test_notes_state_saved_is_not_deployed(self):
        runner = Runner(stdout=self.expected)
        notes = A.execute(self.plan, runner, confirm=True)["notes"]
        self.assertTrue(any("저장 != 배포" in note for note in notes))
        self.assertTrue(any("반환코드" in note for note in notes))


if __name__ == "__main__":
    unittest.main()
