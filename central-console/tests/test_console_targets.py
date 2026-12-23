"""Offline tests for the console targets adapter: contract shape, ValueError wrapping, no live."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "scripts" / "lib"))

from dbops_console import targets

PG_CRED_REF = "manual-pg-cred"   # secret NAME reference, not a secret value
INLINE_PW_FIXTURE = "x"          # forbidden inline credential the planner must reject
PG = {"id": "pg-one", "engine": "postgresql", "host": "10.0.0.5", "secret_name": PG_CRED_REF}
REAL_REPO = str(ROOT.parent)


def setUpModule():
    """Other suites in the same process may have bound the library to a deleted fixture repo."""
    targets.catalog(REAL_REPO)


def tearDownModule():
    """This module itself binds/unbinds the library to throwaway fixture repos (LibraryBinding
    below deliberately deletes its fixture mid-test to prove the adapter re-binds). Leaving that
    stale binding in sys.modules would poison any later suite in the same process that imports
    dbops_manual/dbops_retirement directly (bypassing this adapter's own re-bind-on-call guard) -
    e.g. scripts/tests/test_manual_target_remove.py hitting "cannot import name target". Re-bind
    to the real checkout before handing the process off."""
    targets.catalog(REAL_REPO)


LIBRARY_PACKAGES = ("dbops_manual", "dbops_retirement")


def make_fixture_repo(root):
    """A throwaway checkout the adapter accepts: a deploy script plus its own copy of the library.

    The copy matters: the adapter imports ``dbops_manual`` out of the repository it is asked
    about, so a fixture without one is (correctly) refused, and a fixture that shares the real
    checkout's copy would hide the re-binding the console depends on.
    """
    import shutil
    root = Path(root)
    (root / "deploy.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    lib = root / "scripts" / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    for package in LIBRARY_PACKAGES:
        shutil.copytree(ROOT.parent / "scripts" / "lib" / package, lib / package,
                        ignore=shutil.ignore_patterns("__pycache__"))
    return str(root)


class AdapterCase(unittest.TestCase):
    def library(self):
        """The apply module, imported only through the adapter's own (re-binding) path."""
        targets.catalog(self.repo)
        import importlib
        return importlib.import_module("dbops_manual.apply")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = make_fixture_repo(self.root)


class Shape(AdapterCase):
    def test_module_has_no_import_side_effect_and_no_live_surface(self):
        self.assertEqual(targets.SECTION, "targets")
        self.assertEqual(targets.OPERATIONS, ("register", "remove"))
        for forbidden in ("kubectl", "boto3", "subprocess"):
            self.assertNotIn(forbidden, sys.modules.get("dbops_console.targets").__dict__)

    def test_list_targets_is_the_section_row_shape(self):
        self.assertEqual(targets.list_targets(self.repo), [])
        plan = targets.plan_register(self.repo, PG)
        self.write(plan)
        rows = targets.list_targets(self.repo)
        self.assertEqual(set(rows[0]), {"id", "engine", "host", "port", "database", "secret_name",
                                        "grade", "status", "exporter_deployment"})

    def test_catalog_is_a_dict_and_list_targets_is_a_list(self):
        self.assertIsInstance(targets.catalog(self.repo), dict)
        self.assertIsInstance(targets.list_targets(self.repo), list)

    def test_summary_shows_the_limitations_without_inferring_success(self):
        summary = targets.summary(targets.plan_register(self.repo, PG))
        self.assertFalse(summary["live_applyable"])
        self.assertFalse(summary["scrape_wired"])
        self.assertFalse(summary["custom_metrics"]["wired"])
        self.assertFalse(summary["probes"]["queries_database"])
        self.assertTrue(summary["applyable"])
        self.assertEqual(summary["blocking"], [])
        self.assertTrue([item for item in summary["warnings"]
                         if item["name"] == "scrape_wired"])

    def test_file_plans_carry_an_action_and_never_an_empty_text(self):
        rows = targets.file_plans(targets.plan_register(self.repo, PG))
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["action"], "write")
            self.assertTrue(row["after_text"])
        with self.assertRaises(ValueError):
            targets.file_plans({"schema": "dbops-manual-plan/1",
                                "file_plans": [{"path": "x", "after_text": ""}]})
        with self.assertRaises(ValueError):
            targets.file_plans({"schema": "other"})

    def test_removal_file_plans_are_delete_actions_with_a_valid_document(self):
        import yaml
        self.write(targets.plan_register(self.repo, PG))
        rows = targets.file_plans(targets.plan_remove(self.repo, "pg-one", reason="decommission"))
        deletes = [row for row in rows if row["action"] == "delete"]
        self.assertTrue(deletes)
        for row in deletes:
            self.assertTrue(row["after_text"].strip())
            self.assertEqual([doc for doc in yaml.safe_load_all(row["after_text"]) if doc], [])

    def test_rollback_payload_restores_the_current_entry(self):
        self.write(targets.plan_register(self.repo, PG))
        payload = targets.rollback_payload(self.repo, "pg-one")
        self.assertEqual(payload["operation"], "register")
        self.assertEqual(payload["target"]["id"], "pg-one")
        self.assertEqual(targets.plan(self.repo, payload)["mode"], "update")

    def write(self, plan):
        return targets.deploy(self.repo, {"operation": "register", "target": PG},
                              write_local=True, approve=True)["files"]


class Errors(AdapterCase):
    def test_invalid_input_surfaces_as_valueerror(self):
        cases = [lambda: targets.plan_register(self.repo, dict(PG, password=INLINE_PW_FIXTURE)),
                 lambda: targets.plan_register(self.repo, dict(PG, engine="mongodb")),
                 lambda: targets.plan_register(self.repo, dict(PG, custom_metrics=True)),
                 lambda: targets.plan_remove(self.repo, "not-registered"),
                 lambda: targets.plan(self.repo, {"operation": "nope"}),
                 lambda: targets.plan(self.repo, []),
                 lambda: targets.list_targets("relative/path"),
                 lambda: targets.list_targets(self.repo, registry_file="../x.yaml")]
        for index, call in enumerate(cases):
            with self.subTest(case=index), self.assertRaises(ValueError):
                call()

    def test_a_repository_without_a_deploy_script_is_refused(self):
        import shutil
        other = Path(tempfile.mkdtemp(dir=self.root))
        shutil.copytree(self.root / "scripts" / "lib", other / "scripts" / "lib")
        with self.assertRaises(ValueError) as caught:
            targets.list_targets(str(other))
        self.assertIn("deploy", str(caught.exception))

    def test_paths_come_from_the_repo_argument_not_the_cwd(self):
        catalog = targets.catalog(self.repo)
        # The domain API keeps the caller's absolute spelling; /var and /private/var
        # identify the same macOS fixture. Compare canonical locations, not aliases.
        self.assertTrue(Path(catalog["repo"]).is_absolute())
        self.assertEqual(Path(catalog["repo"]).resolve(), Path(self.repo).resolve())
        self.assertEqual(catalog["registry_relpath"],
                         "central-console/manual-targets/registry.yaml")


class Deploy(AdapterCase):
    def test_deploy_without_a_runner_reports_live_disabled_and_changes_nothing(self):
        result = targets.deploy_register(self.repo, PG)
        self.assertFalse(result["applied"])
        self.assertFalse(result["live_enabled"])
        self.assertTrue(result["applyable"])
        self.assertIn("never constructs a runner", result["blocked"])
        self.assertIn("runner_injected", result["blocked"])
        self.assertFalse(result["gates"]["runner_injected"])
        self.assertIsNone(result["files"])
        self.assertFalse((self.root / "central-console").exists())

    def test_deploy_reports_each_missing_gate(self):
        applier = self.library()
        result = targets.deploy_register(self.repo, PG, runner=applier.BlockedRunner(),
                                         approve=True)
        self.assertFalse(result["applied"])
        self.assertIn("enable_live", result["blocked"])

    def test_a_blocked_runner_with_every_gate_still_applies_nothing(self):
        applier = self.library()
        result = targets.deploy_register(self.repo, PG, runner=applier.BlockedRunner(),
                                         approve=True, enable_live=True,
                                         enable_live_writes=True)
        self.assertFalse(result["applied"])
        self.assertTrue(result["blocked"])
        self.assertIn("ApplyBlocked", result["blocked"])

    def test_write_local_needs_approval_and_then_writes_only_files(self):
        blocked = targets.deploy_register(self.repo, PG, write_local=True)
        self.assertIsNone(blocked["files"])
        self.assertIn("approve=True", blocked["blocked"])
        self.assertFalse((self.root / "central-console").exists())
        result = targets.deploy_register(self.repo, PG, write_local=True, approve=True)
        self.assertFalse(result["applied"])
        self.assertTrue(result["files"]["written"])
        self.assertEqual([row["id"] for row in targets.list_targets(self.repo)], ["pg-one"])

    def test_deploy_remove_plans_a_removal_and_stays_disabled(self):
        targets.deploy_register(self.repo, PG, write_local=True, approve=True)
        result = targets.deploy_remove(self.repo, "pg-one", reason="decommission")
        self.assertEqual(result["operation"], "remove")
        self.assertFalse(result["applied"])
        self.assertFalse(result["applyable"], "a removal without a live snapshot is not applyable")
        self.assertIn("live_state_unverified",
                      [item["reason"] for item in result["plan"]["refusals"]])

    def test_invalid_deploy_input_still_raises(self):
        with self.assertRaises(ValueError):
            targets.deploy_register(self.repo, dict(PG, password=INLINE_PW_FIXTURE))


class LibraryBinding(AdapterCase):
    """A deleted fixture repo must not poison the adapter for the next caller."""

    def test_the_adapter_rebinds_after_a_fixture_repository_is_deleted(self):
        import shutil
        fixture = Path(tempfile.mkdtemp())
        make_fixture_repo(fixture)
        self.assertEqual(targets.list_targets(str(fixture)), [])
        shutil.rmtree(fixture, ignore_errors=True)
        self.assertFalse(fixture.exists())
        # Everything the console calls must still work against a real checkout.
        self.assertIsInstance(targets.catalog(REAL_REPO), dict)
        self.assertIsInstance(targets.list_targets(self.repo), list)
        plan = targets.plan_register(self.repo, PG)
        self.assertTrue(targets.file_plans(plan))
        result = targets.deploy_register(self.repo, PG)
        self.assertFalse(result["applied"])
        self.assertTrue(targets.scrape_wired(self.repo, plan))
        self.assertNotIn(str(fixture / "scripts" / "lib"), sys.path)
        bound = sys.modules["dbops_manual"].__path__[0]
        self.assertTrue(Path(bound).is_dir())

    def test_a_library_imported_by_another_suite_from_a_deleted_root_is_replaced(self):
        """The reported failure: cannot import name apply from dbops_manual."""
        import importlib
        import shutil
        fixture = Path(tempfile.mkdtemp())
        make_fixture_repo(fixture)
        sys.path.insert(0, str(fixture / "scripts" / "lib"))
        for name in [key for key in list(sys.modules) if key.split(".")[0] in LIBRARY_PACKAGES]:
            del sys.modules[name]
        self.assertTrue(importlib.import_module("dbops_manual").__path__)
        shutil.rmtree(fixture, ignore_errors=True)
        with self.assertRaises(ImportError):
            importlib.import_module("dbops_manual.apply")
        self.assertIsInstance(targets.catalog(self.repo), dict)
        self.assertTrue(importlib.import_module("dbops_manual.apply").ApplyBlocked)

    def test_a_root_without_the_library_is_refused_clearly(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(empty, ignore_errors=True))
        (empty / "deploy.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            targets.list_targets(str(empty))
        self.assertIn("dbops_manual is missing", str(caught.exception))


class ScrapeWiring(AdapterCase):
    def test_wired_is_read_from_the_deploy_script(self):
        evidence = targets.scrape_wired(self.repo, engine="postgresql")
        self.assertFalse(evidence["wired"])
        self.assertEqual(evidence["file"], "deploy.sh")
        script = self.root / "deploy.sh"
        script.write_text(script.read_text(encoding="utf-8")
                          + "    - job_name: 'postgresql-manual'\n", encoding="utf-8")
        self.assertTrue(targets.scrape_wired(self.repo, engine="postgresql")["wired"])
        plan = targets.plan_register(self.repo, PG)
        self.assertTrue(targets.scrape_wired(self.repo, plan)["wired"])
        self.assertTrue(targets.summary(plan)["scrape_wired"])

    def test_scrape_wired_needs_an_engine_or_a_plan(self):
        with self.assertRaises(ValueError):
            targets.scrape_wired(self.repo)
        with self.assertRaises(ValueError):
            targets.scrape_wired(self.repo, {"schema": "other"})


if __name__ == "__main__":
    unittest.main()
