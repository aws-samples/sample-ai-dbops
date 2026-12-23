"""Bound central discovery overrides preserve installer sources and approval boundaries."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installation_binding import _Workspace, ADMIN, ACCOUNT, REGION, CLUSTER, workspace_lib, _load
from dbops_console import binding, environment
from dbops_console.collection import ConfigError
from dbops_console.errors import ConsoleError


class TestDiscoveryOverrides(_Workspace):
    def monitor(self, engines):
        rows = environment.read(self.repo)["monitoring"]["engines"]
        enabled = {row["engine"] for row in rows if row["enabled"]}
        confirmed_off = sorted(enabled - set(engines))
        confirmed_on = sorted(row["engine"] for row in rows if row["engine"] in engines
                              and not row["enabled"] and (row["explicit_off"] or row["legacy_off"]))
        return self.saved(self.service(), "environment", {"kind": "monitoring", "engines": engines,
            "confirm_off": confirmed_off, "confirm_on": confirmed_on, "excluded_identifiers": ["exact-db"]})

    def discovery_plan(self):
        cli = _load("central_target_sync_b1", self.repo / "scripts/central-target-sync.py")
        return cli.build_desired(self.repo)["desired"]

    def test_monitoring_is_an_approved_overlay_not_an_installer_edit(self):
        original = (self.repo / "config.yaml").read_bytes()
        done = self.monitor(["sqlserver", "redis"])
        self.assertEqual([f["path"] for f in done["diff"]], [environment.DISCOVERY_OVERRIDE])
        self.assertEqual((self.repo / "config.yaml").read_bytes(), original)
        value = json.loads((self.repo / environment.DISCOVERY_OVERRIDE).read_text(encoding="utf-8"))
        self.assertEqual(value["installation"], {"cluster": CLUSTER, "account_id": ACCOUNT, "region": REGION})
        shown = binding.annotate_environment(self.repo, environment.read(self.repo))
        self.assertTrue(shown["monitoring"]["supported"])
        self.assertEqual([r["engine"] for r in shown["monitoring"]["engines"] if r["enabled"]], ["sqlserver", "redis"])
        scopes = {r["engine"]: r["setting_scope"] for r in shown["monitoring"]["engines"]}
        self.assertEqual(scopes["sqlserver"], "discovery_and_scrape")
        self.assertEqual(scopes["oracle"], "manual_static_scrape")

    def test_all_off_is_explicit_and_survives_scope_edits(self):
        self.monitor([])
        self.saved(self.service(), "environment", {"kind": "scope", "accounts": [
            {"account_id": ACCOUNT, "name": "Hub", "regions": ["us-west-2"], "role_arn": ""}]})
        self.assertEqual([r for r in environment.read(self.repo)["monitoring"]["engines"] if r["enabled"]], [])

    def test_first_identifier_only_change_keeps_installer_engine_scope(self):
        import yaml
        config = self.repo / "config.yaml"
        original = yaml.safe_load(config.read_text(encoding="utf-8"))
        original.setdefault("databases", {})["rds_sqlserver"] = [{"name": "fixture-sqlserver"}]
        original["databases"]["elasticache_redis"] = [{"name": "fixture-redis"}]
        config.write_text(yaml.safe_dump(original), encoding="utf-8")
        before = config.read_bytes()
        done = self.saved(self.service(), "environment", {"kind": "monitoring", "excluded_identifiers": ["exact-db"]})
        self.assertEqual(done["status"], "saved_local")
        value = json.loads((self.repo / environment.DISCOVERY_OVERRIDE).read_text(encoding="utf-8"))
        self.assertNotIn("enabled_engines", value["auto_discovery"])
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(self.discovery_plan()["requested"], original["monitoring"]["auto_discovery"]["enabled_engines"])

    def test_first_all_off_preserves_explicit_empty_selection(self):
        self.assertFalse((self.repo / environment.DISCOVERY_OVERRIDE).exists())
        done = self.monitor([])
        value = json.loads((self.repo / environment.DISCOVERY_OVERRIDE).read_text(encoding="utf-8"))
        self.assertEqual(value["auto_discovery"]["enabled_engines"], [])
        self.assertEqual(self.discovery_plan()["token"], "none")
        self.assertEqual([r for r in environment.read(self.repo)["monitoring"]["engines"] if r["enabled"]], [])
        self.assertEqual(done["status"], "saved_local")

    def test_first_oracle_off_preserves_user_selection(self):
        config = self.repo / "config.yaml"
        import yaml
        document = yaml.safe_load(config.read_text(encoding="utf-8"))
        document.setdefault("databases", {})["rds_oracle"] = [{"name": "fixture-oracle"}]
        config.write_text(yaml.safe_dump(document), encoding="utf-8")
        self.assertTrue(next(r for r in environment.read(self.repo)["monitoring"]["engines"] if r["engine"] == "oracle")["enabled"])
        done = self.monitor(["mysql", "postgresql"])
        value = json.loads((self.repo / environment.DISCOVERY_OVERRIDE).read_text(encoding="utf-8"))
        self.assertEqual(value["auto_discovery"]["enabled_engines"], ["mysql", "postgresql"])
        self.assertEqual(self.discovery_plan()["requested"], ["mysql", "postgresql"])
        self.assertFalse(next(r for r in environment.read(self.repo)["monitoring"]["engines"] if r["engine"] == "oracle")["enabled"])
        self.assertEqual(done["status"], "saved_local")

    def test_first_scope_save_does_not_freeze_installer_engines(self):
        self.saved(self.service(), "environment", {"kind": "scope", "accounts": [
            {"account_id": ACCOUNT, "name": "Hub", "regions": ["us-west-2"], "role_arn": ""}]})
        path = self.repo / environment.DISCOVERY_OVERRIDE
        value = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("enabled_engines", value["auto_discovery"])
        config = self.repo / "config.yaml"
        import yaml
        document = yaml.safe_load(config.read_text(encoding="utf-8"))
        document["monitoring"]["auto_discovery"]["enabled_engines"] = ["sqlserver"]
        config.write_text(yaml.safe_dump(document), encoding="utf-8")
        self.assertTrue(next(r for r in environment.read(self.repo)["monitoring"]["engines"] if r["engine"] == "sqlserver")["enabled"])
        self.assertEqual(self.discovery_plan()["requested"], ["sqlserver"])
        self.assertNotIn("enabled_engines", json.loads(path.read_text(encoding="utf-8"))["auto_discovery"])


    def test_legacy_enabled_only_overlay_is_preserved_until_explicit_migration(self):
        self.saved(self.service(), "environment", {"kind": "scope", "accounts": []})
        path = self.repo / environment.DISCOVERY_OVERRIDE
        legacy = json.loads(path.read_text(encoding="utf-8"))
        legacy["auto_discovery"]["enabled_engines"] = ["mysql", "postgresql"]
        path.write_text(json.dumps(legacy), encoding="utf-8")
        rows = environment.read(self.repo)["monitoring"]["engines"]
        self.assertEqual([r["engine"] for r in rows if r["legacy_off"]],
                         ["sqlserver", "redis", "dynamodb", "oracle"])
        self.saved(self.service(), "environment", {"kind": "scope", "accounts": [
            {"account_id": ACCOUNT, "name": "Hub", "regions": [REGION], "role_arn": ""}]})
        value = json.loads(path.read_text(encoding="utf-8"))["auto_discovery"]
        self.assertEqual(value["enabled_engines"], ["mysql", "postgresql"])
        self.assertNotIn("explicit_off", value)
        with self.assertRaisesRegex(ConsoleError, "명시적으로 확인"):
            self.saved(self.service(), "environment", {"kind": "monitoring", "engines": ["mysql", "postgresql", "oracle"]})
        result = self.monitor(["mysql", "postgresql", "oracle"])
        node = json.loads(path.read_text(encoding="utf-8"))["auto_discovery"]
        self.assertEqual(result["status"], "saved_local")
        self.assertEqual(node["explicit_off"], [])
        self.assertEqual(node["legacy_off"], ["dynamodb", "redis", "sqlserver"])
        self.assertEqual(node["confirmed_on"], ["oracle"])

    def test_unconfirmed_transition_is_rejected_and_unmodified_first_selection_is_noop(self):
        with self.assertRaisesRegex(ConsoleError, "명시적으로 확인"):
            self.saved(self.service(), "environment", {"kind": "monitoring", "engines": []})
        with self.assertRaisesRegex(ConsoleError, "변경된 값이 없습니다"):
            self.saved(self.service(), "environment", {"kind": "monitoring", "engines": ["mysql", "postgresql"]})
        self.assertFalse((self.repo / environment.DISCOVERY_OVERRIDE).exists())

    def test_unmodified_selection_after_scope_or_identifier_edit_never_freezes_installer_engines(self):
        self.saved(self.service(), "environment", {"kind": "scope", "accounts": []})
        self.saved(self.service(), "environment", {"kind": "monitoring", "excluded_identifiers": ["exact-db"]})
        path = self.repo / environment.DISCOVERY_OVERRIDE
        before = path.read_bytes()
        done = self.saved(self.service(), "environment", {"kind": "monitoring", "engines": ["mysql", "postgresql"],
                                                    "excluded_identifiers": ["another-db"]})
        self.assertEqual(done["status"], "saved_local")
        self.assertNotEqual(path.read_bytes(), before)
        node = json.loads(path.read_text(encoding="utf-8"))["auto_discovery"]
        self.assertNotIn("enabled_engines", node)
        self.assertEqual(node["excluded_identifiers"], ["another-db"])
        with self.assertRaisesRegex(ConsoleError, "변경된 값이 없습니다"):
            self.saved(self.service(), "environment", {"kind": "monitoring", "engines": ["mysql", "postgresql"],
                                                      "excluded_identifiers": ["another-db"]})

    def test_installer_engine_order_does_not_bypass_unmodified_selection_guard(self):
        import yaml
        config = self.repo / "config.yaml"
        document = yaml.safe_load(config.read_text(encoding="utf-8"))
        document["monitoring"]["auto_discovery"]["enabled_engines"] = ["postgresql", "mysql"]
        config.write_text(yaml.safe_dump(document), encoding="utf-8")
        with self.assertRaisesRegex(ConsoleError, "변경된 값이 없습니다"):
            self.saved(self.service(), "environment", {"kind": "monitoring", "engines": ["mysql", "postgresql"]})
        self.assertFalse((self.repo / environment.DISCOVERY_OVERRIDE).exists())

    def test_missing_installer_engine_key_keeps_existing_default_in_preview_and_cli(self):
        self.saved(self.service(), "environment", {"kind": "scope", "accounts": []})
        import yaml
        path = self.repo / "config.yaml"
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        config["monitoring"]["auto_discovery"].pop("enabled_engines")
        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        selected = [row["engine"] for row in environment.read(self.repo)["monitoring"]["engines"] if row["enabled"]]
        self.assertEqual(selected, ["mysql", "postgresql"])
        self.assertEqual(self.discovery_plan()["requested"], selected)

    def test_malformed_installer_engine_list_is_never_shown_as_disabled(self):
        self.saved(self.service(), "environment", {"kind": "scope", "accounts": []})
        import yaml
        path = self.repo / "config.yaml"
        original = yaml.safe_load(path.read_text(encoding="utf-8"))
        cli = _load("central_target_sync_bad_installer", self.repo / "scripts/central-target-sync.py")
        for engines in (None, 1, "mysql", ["MYSQL"], ["mysql", "mysql"]):
            with self.subTest(engines=engines):
                changed = json.loads(json.dumps(original))
                changed["monitoring"]["auto_discovery"]["enabled_engines"] = engines
                path.write_text(yaml.safe_dump(changed), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    environment.read(self.repo)
                with self.assertRaises(cli.PubError) as error:
                    cli.build_desired(self.repo)
                self.assertEqual(error.exception.code, "config_invalid")

    def test_duplicate_json_keys_and_directory_overlay_are_refused_on_read(self):
        self.monitor(["mysql"])
        path = self.repo / environment.DISCOVERY_OVERRIDE
        original = path.read_text(encoding="utf-8")
        path.write_text(original.replace("\"schema\":", "\"schema\": \"wrong\", \"schema\":", 1), encoding="utf-8")
        with self.assertRaises(ConfigError):
            environment.read(self.repo)
        path.unlink()
        path.mkdir()
        with self.assertRaises(ConfigError):
            environment.read(self.repo)

    def test_scope_reads_the_saved_accounts(self):
        accounts = [{"account_id": ACCOUNT, "name": "Hub", "regions": ["us-west-2"], "role_arn": ""}]
        done = self.saved(self.service(), "environment", {"kind": "scope", "accounts": accounts})
        self.assertEqual(done["status"], "saved_local")
        self.assertEqual(environment.read(self.repo)["scope"]["accounts"], [dict(accounts[0], enabled=True)])

    def test_rebind_keeps_the_overlay_and_installer_configuration(self):
        self.monitor(["redis"])
        path = self.repo / environment.DISCOVERY_OVERRIDE
        before = path.read_bytes()
        workspace_lib.bind(Path(__file__).resolve().parents[2], self.repo, self.installer_data)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([r["engine"] for r in environment.read(self.repo)["monitoring"]["engines"] if r["enabled"]], ["redis"])

    def test_configuration_copy_is_still_read_only(self):
        self.assertTrue(binding.central_targets(self.repo))
        with self.assertRaises(ConsoleError):
            binding.gate_files(self.repo, [{"path": "config.yaml"}])

    def test_new_registration_section_is_not_installer_gated(self):
        binding.gate(self.repo, "target_registration", {"operation": "create"})
        binding.gate(self.repo, "target_exclusions", {"operation": "exclude"})

    def test_corrupt_and_cross_installation_overlay_fail_closed(self):
        self.monitor(["mysql"])
        path = self.repo / environment.DISCOVERY_OVERRIDE
        original = json.loads(path.read_text(encoding="utf-8"))
        mutations = [{**original, "schema": "unknown"}, {**original, "installation": {**original["installation"], "cluster": "other-cluster"}}, {**original, "extra": True}]
        for value in mutations:
            with self.subTest(value=value):
                path.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    environment.read(self.repo)

    def test_overlay_change_needs_approval_and_detects_drift(self):
        service = self.service()
        change = service.draft(ADMIN, {"section": "environment", "payload": {"kind": "monitoring", "engines": ["redis"],
            "confirm_off": ["mysql", "postgresql"]}, "base_revision": self.store.revision(), "reason": "explicit approved scope"})
        with self.assertRaises(ConsoleError):
            service.apply(ADMIN, change["id"], {"reason": "not approved"})
        service.approve(ADMIN, change["id"], {"reason": "review scope"})
        path = self.repo / environment.DISCOVERY_OVERRIDE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        with self.assertRaises(ConsoleError):
            service.apply(ADMIN, change["id"], {"reason": "must reject local drift"})

    def test_unknown_engines_unsafe_accounts_and_wildcards_are_refused(self):
        cases = [{"kind": "monitoring", "engines": ["redis", "redis"]}, {"kind": "monitoring", "engines": ["unknown"]}, {"kind": "monitoring", "excluded_identifiers": ["db-.*"]}, {"kind": "scope", "accounts": [{"account_id": "4444" "5555" "6666", "regions": [REGION], "role_arn": ""}]}]
        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises((ValueError, ConsoleError)):
                environment.plan(self.repo, payload)


    def test_oracle_manual_scrape_toggle_is_not_discovery_support(self):
        done = self.monitor(["oracle"])
        row = next(r for r in environment.read(self.repo)["monitoring"]["engines"] if r["engine"] == "oracle")
        self.assertTrue(row["supported"] and row["enabled"])
        self.assertIn("자동발견은 지원하지 않습니다", row["reason"])
