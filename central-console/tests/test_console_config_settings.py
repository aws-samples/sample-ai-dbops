"""플랫폼 설정(settings) 도메인 테스트. 두 리포(production/workshop)에서 모두 동작한다."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import settings as S  # noqa: E402
from dbops_console.collection import ConfigError, safe_yaml  # noqa: E402

VARIANT = S.variant(REPO)
#: Workshop env/alert rows declare deploy-all.sh as their reader. A tree without it serves
#: those rows read-only, so the edit-path tests below only apply where the reader exists.
WORKSHOP_READER = (REPO / "deploy-all.sh").is_file()


class TestCatalog(unittest.TestCase):
    def setUp(self):
        self.rows = S.catalog(REPO)
        self.index = {row["key"]: row for row in self.rows}

    def test_catalog_is_a_list_of_contract_rows(self):
        self.assertIsInstance(self.rows, list)
        self.assertTrue(self.rows)
        for row in self.rows:
            for key in ("key", "label", "description", "type", "value", "min", "max", "options",
                        "editable", "apply_mode", "source", "noneditable_reason", "variant"):
                self.assertIn(key, row)
            self.assertEqual(row["variant"], VARIANT)
            if not row["editable"]:
                self.assertTrue(row["noneditable_reason"])

    def test_variant_specific_keys(self):
        if VARIANT == "production":
            self.assertIn("monitoring.cloudwatch.mode", self.index)
            self.assertNotIn("env.CLOUDWATCH_MODE", self.index)
        else:
            self.assertIn("env.CLOUDWATCH_MODE", self.index)
            self.assertNotIn("monitoring.cloudwatch.mode", self.index)

    def test_every_editable_key_cites_reading_source(self):
        """편집 가능한 모든 행은 소비 근거(읽는 코드 + 그 코드에 남아 있는 토큰)를 대야 한다.

        인덱스 경로 행(알림 임계치·경보 지속시간)은 고정 dict 로 미리 적을 수 없으므로
        S.source_ref 계약으로 조회하고, 카탈로그가 내놓는 source_ref 와도 일치해야 한다.
        """
        _, spec_rows = S._specs(REPO)
        index = {row["key"]: row for row in spec_rows}
        for row in self.rows:
            if not row["editable"]:
                continue
            reference = S.source_ref(index[row["key"]])
            self.assertIsNotNone(reference, row["key"])
            path, token = reference
            source = REPO / path
            self.assertTrue(source.is_file(), path)
            self.assertIn(token, source.read_text(encoding="utf-8", errors="replace"), row["key"])
            self.assertEqual(row["source_ref"], path, row["key"])

    def test_notification_and_threshold_rows_cite_their_consumer(self):
        """알림·AI 트리거 임계치 행의 소비 근거를 실제 런타임 코드와 직접 대조한다."""
        expected = {
            "notifications.report_topic_arn": ("ai-agent/setup/deploy-trigger.sh",
                                               "REPORT_TOPIC_ARN"),
            "ai_trigger.targets[0].metrics[0].rule.absolute": ("ai-agent/trigger/rules.py",
                                                               '"absolute"'),
            "ai_trigger.targets[3].metrics[2].rule.cooldown_seconds":
                ("ai-agent/trigger/rules.py", '"cooldown_seconds"'),
        }
        if VARIANT == "production":
            expected["alerting.email_endpoints"] = ("deploy.sh", ".alerting.email_endpoints")
        elif WORKSHOP_READER:
            expected["alert_rules.groups[0].rules[0].for"] = ("deploy-all.sh",
                                                              S.WORKSHOP_ALERT_REL)
            expected["env.ALERT_EMAIL"] = ("deploy-all.sh", "ALERT_EMAIL")
        for key, reference in expected.items():
            self.assertEqual(S.source_ref({"key": key}), reference, key)
            path, token = reference
            self.assertIn(token, (REPO / path).read_text(encoding="utf-8", errors="replace"), key)

    def test_workshop_rows_without_their_reader_are_read_only(self):
        """deploy-all.sh 가 없는 트리에서는 그 스크립트가 읽던 행이 UNWIRED 로 잠긴다."""
        if VARIANT != "workshop" or WORKSHOP_READER:
            return
        declared = {"alert_rules.groups[0].rules[0].for": ("deploy-all.sh", S.WORKSHOP_ALERT_REL),
                    "env.ALERT_EMAIL": ("deploy-all.sh", "ALERT_EMAIL"),
                    "env.CLOUDWATCH_MODE": ("deploy-all.sh", "CLOUDWATCH_MODE")}
        for key, reference in declared.items():
            self.assertEqual(S.source_ref({"key": key}), reference, key)
        locked = [key for key, row in self.index.items() if row["source_ref"] == "deploy-all.sh"]
        self.assertIn("env.CLOUDWATCH_MODE", locked)
        self.assertIn("env.ALERT_EMAIL", locked)
        self.assertTrue([key for key in locked if key.startswith("alert_rules.")])
        for key in locked:
            self.assertFalse(self.index[key]["editable"], key)
            self.assertEqual(self.index[key]["noneditable_reason"], S.UNWIRED_REASON, key)
        with self.assertRaises(ConfigError):
            S.validate(REPO, {"values": {"env.CLOUDWATCH_MODE": "full"}})
        with self.assertRaises(ConfigError):
            S.build_changes(REPO, {"values": {"env.CLOUDWATCH_SCRAPE_INTERVAL": 600}})

    def test_row_with_unknown_reader_is_not_editable(self):
        row = {"key": "nothing.maps.this.key", "type": "int", "target": ("env", "NOT_WIRED"),
               "default": 3, "editable": True, "noneditable_reason": ""}
        value, editable, reason = S._resolve(REPO, row, {}, {})
        self.assertEqual(value, 3)
        self.assertFalse(editable)
        self.assertIn("읽는 코드", reason)

    def test_yaml_row_loses_edit_when_reader_token_is_gone(self):
        _, spec_rows = S._specs(REPO)
        row = {item["key"]: item for item in spec_rows}["grades.gold.tiers"]
        absent = {"grades.gold.tiers": (S.CONFIG_REL, "__ABSENT_READER__")}
        with mock.patch.dict(S.SOURCE_REFS, absent):
            _, editable, reason = S._resolve(REPO, row, {}, {})
            self.assertFalse(editable)
            self.assertIn("연결되지 않은", reason)
            with self.assertRaises(ConfigError):
                S.validate(REPO, {"values": {"grades.gold.tiers": ["realtime"]}})
        self.assertTrue(self.index["grades.gold.tiers"]["editable"])

    def test_alert_duration_rows_editable_and_locked_siblings_are_not(self):
        if VARIANT != "workshop" or not WORKSHOP_READER:
            return
        durations = [key for key in self.index
                     if key.startswith("alert_rules.") and key.endswith(".for")]
        self.assertTrue(durations)
        self.assertTrue([key for key in durations if self.index[key]["editable"]])
        for key in durations:
            row = self.index[key]
            self.assertEqual(row["type"], "duration", key)
            self.assertEqual(row["source_ref"], "deploy-all.sh", key)
            if not row["editable"]:
                # 라이터가 짚을 수 없는 들여쓰기로 선언된 줄은 저장이 실패하므로 잠근다.
                self.assertEqual(row["noneditable_reason"], S.UNADDRESSABLE_REASON, key)
        locked = [key for key in self.index if key.startswith("alert_rules.")
                  and (key.endswith(".expr") or key.endswith(".annotations.threshold"))]
        self.assertTrue(locked)
        for key in locked:
            self.assertFalse(self.index[key]["editable"], key)

    def test_workshop_alert_email_empty_means_no_subscription(self):
        """deploy-all.sh 가 빈 ALERT_EMAIL 을 '구독 없음'으로 읽으므로 빈 값만 허용한다."""
        if VARIANT != "workshop" or not WORKSHOP_READER:
            return
        row = self.index["env.ALERT_EMAIL"]
        self.assertTrue(row["editable"])
        self.assertEqual(row["type"], "email")
        if "ALERT_EMAIL" not in S._state(REPO):
            self.assertEqual(row["value"], S.ENV_EMAIL_UNSET)
        S.validate(REPO, {"values": {"env.ALERT_EMAIL": S.ENV_EMAIL_UNSET}})
        S.validate(REPO, {"values": {"env.ALERT_EMAIL": "ops@example.com"}})
        for bad in ("nope", "a@b.com, c@d.com", " ", 7, None, True, []):
            with self.assertRaises(ConfigError):
                S.validate(REPO, {"values": {"env.ALERT_EMAIL": bad}})

    def test_production_email_endpoints_list_contract(self):
        if VARIANT != "production":
            return
        row = self.index["alerting.email_endpoints"]
        self.assertTrue(row["editable"])
        self.assertEqual(row["type"], "email_list")
        self.assertEqual(row["source_ref"], "deploy.sh")
        S.validate(REPO, {"values": {"alerting.email_endpoints": row["value"]}})
        for bad in ("nope", ["a@b.com", "a@b.com"], 7, [1], True):
            with self.assertRaises(ConfigError):
                S.validate(REPO, {"values": {"alerting.email_endpoints": bad}})

    def test_unwired_environment_setting_is_not_editable(self):
        if VARIANT != "workshop":
            return
        row = {"key": "env.NOT_WIRED", "target": ("env", "NOT_WIRED"),
               "default": 3, "editable": True, "noneditable_reason": ""}
        with mock.patch.dict(S.SOURCE_REFS, {"env.NOT_WIRED": ("deploy-all.sh", "__ABSENT_READER__")}):
            value, editable, reason = S._resolve(REPO, row, {}, {})
        self.assertEqual(value, 3)
        self.assertFalse(editable)
        self.assertIn("연결되지 않은", reason)

    def test_human_only_lock_scope_is_server_config(self):
        row = self.index["ai.server_config_changes"]
        self.assertFalse(row["editable"])
        self.assertIn("재시작", row["noneditable_reason"])
        self.assertIn("action_policy.yaml", row["noneditable_reason"])

    def test_exporter_ha_locked_in_production(self):
        if VARIANT != "production":
            return
        self.assertFalse(self.index["monitoring.exporter_ha"]["editable"])
        self.assertEqual(self.index["monitoring.default_replicas"]["min"], 2)


class TestValidate(unittest.TestCase):
    def reject(self, values):
        with self.assertRaises(ConfigError):
            S.validate(REPO, {"values": values})

    def test_unknown_and_noneditable_rejected(self):
        self.reject({"nope": 1})
        self.reject({"ai.server_config_changes": True})
        self.reject({"ai_trigger.targets": []})

    def test_type_and_range(self):
        self.reject({"ai_trigger.poll_seconds": 0})
        self.reject({"ai_trigger.poll_seconds": 61})
        self.reject({"ai_trigger.poll_seconds": True})
        self.reject({"ai_trigger.enabled": 1})
        self.reject({"grades.gold.tiers": ["realtime", "realtime"]})
        self.reject({"grades.gold.tiers": ["bogus"]})

    def test_grade_invariants(self):
        self.reject({"grades.none.tiers": ["realtime"]})
        self.reject({"grades.bronze.tiers": ["realtime", "deep"]})

    def test_variant_specific_rules(self):
        if VARIANT == "production":
            self.reject({"monitoring.cloudwatch.mode": "native"})
            self.reject({"monitoring.default_replicas": 1})
            self.reject({"alerting.thresholds.cpu_warning": 95})
            self.reject({"alerting.thresholds.disk_usage_warning": 80})
            S.validate(REPO, {"values": {"monitoring.cloudwatch.mode": "essential"}})
        elif WORKSHOP_READER:
            self.reject({"env.CLOUDWATCH_MODE": "off"})
            self.reject({"env.CLOUDWATCH_SCRAPE_INTERVAL": 30})
            self.reject({"env.EKS_NODE_MIN": 9})
            self.reject({"env.CLOUDWATCH_ENGINES": []})
            S.validate(REPO, {"values": {"env.CLOUDWATCH_MODE": "full"}})

    def test_no_op_flag(self):
        row = next(item for item in S.catalog(REPO) if item["editable"])
        result = S.validate(REPO, {"values": {row["key"]: row["value"]}})
        self.assertTrue(result["no_op"])
        self.assertEqual(result["changed"], [])
        self.assertTrue(any("배포" in note for note in result["notes"]))


class TestTypedRoundTrip(unittest.TestCase):
    """catalog 가 내놓은 값은 그대로 validate/build_changes 를 통과하고 변경 0 이어야 한다."""

    def test_every_editable_value_round_trips(self):
        rows = [row for row in S.catalog(REPO) if row["editable"]]
        self.assertTrue(rows)
        for row in rows:
            payload = {"values": {row["key"]: row["value"]}}
            result = S.validate(REPO, payload)
            self.assertEqual(result["values"][row["key"]], row["value"], row["key"])
            changes = S.build_changes(REPO, payload)
            # 불변식: no_op 과 "변경 없음" 은 항상 일치해야 한다. Workshop 의 env 키는 state 파일이
            # 아직 없으면 기본값과 같아도 파일 생성이라는 실제 변경이 된다.
            self.assertEqual(result["no_op"], changes == [], row["key"])
            if changes:
                self.assertEqual(changes[0]["path"], S.STATE_REL, row["key"])

    def test_bulk_round_trip_is_a_no_op(self):
        values = {row["key"]: row["value"] for row in S.catalog(REPO) if row["editable"]}
        result = S.validate(REPO, {"values": values})
        changes = S.build_changes(REPO, {"values": values})
        self.assertEqual(result["no_op"], changes == [])
        self.assertTrue(all(change["path"] == S.STATE_REL for change in changes))

    def test_value_types_match_declared_type(self):
        expected = {"bool": bool, "int": int, "enum": str, "csv": str, "tier_set": list,
                    "number": (int, float), "sns_arn": str, "duration": str,
                    "email": str, "email_list": list}
        for row in S.catalog(REPO):
            if not row["editable"]:
                continue
            # 새 타입이 추가되면 KeyError 로 터지지 않고 이 행에서 명시적으로 실패해야 한다.
            self.assertIn(row["type"], expected, row["key"])
            self.assertIsInstance(row["value"], expected[row["type"]], row["key"])
            if row["type"] in ("int", "number"):
                self.assertNotIsInstance(row["value"], bool, row["key"])


class TestBuildChanges(unittest.TestCase):
    def test_no_op_returns_empty(self):
        row = next(item for item in S.catalog(REPO) if item["editable"])
        self.assertEqual(S.build_changes(REPO, {"values": {row["key"]: row["value"]}}), [])

    def test_grade_change_is_minimal_and_reparses(self):
        changes = S.build_changes(REPO, {"values": {"grades.silver.tiers": ["realtime"]}})
        self.assertEqual(len(changes), 1)
        change = changes[0]
        self.assertEqual(change["before_sha256"][:0], "")
        document = safe_yaml(change["after_text"], change["path"])
        self.assertEqual(document["grades"]["silver"]["tiers"], ["realtime"])
        before = change["before_text"].split("\n")
        after = change["after_text"].split("\n")
        self.assertEqual(len([1 for index, line in enumerate(before)
                              if index < len(after) and line != after[index]]), 1)

    def test_ambiguous_scalar_is_quoted(self):
        if VARIANT != "production":
            return
        changes = S.build_changes(REPO, {"values": {"monitoring.cloudwatch.mode": "off",
                                                    "monitoring.cloudwatch.namespaces.rds": False}})
        document = safe_yaml(changes[0]["after_text"], changes[0]["path"])
        self.assertEqual(document["monitoring"]["cloudwatch"]["mode"], "off")
        self.assertIs(document["monitoring"]["cloudwatch"]["namespaces"]["rds"], False)

    def test_comments_preserved(self):
        if VARIANT != "production":
            return
        changes = S.build_changes(REPO, {"values": {"alerting.thresholds.cpu_warning": 65}})
        line = next(item for item in changes[0]["after_text"].split("\n")
                    if "cpu_warning:" in item)
        self.assertIn("#", line)

    def test_workshop_state_change_is_json(self):
        if VARIANT != "workshop" or not WORKSHOP_READER:
            return
        changes = S.build_changes(REPO, {"values": {"env.CLOUDWATCH_SCRAPE_INTERVAL": 600}})
        self.assertEqual(changes[0]["path"], S.STATE_REL)
        self.assertEqual(json.loads(changes[0]["after_text"])["CLOUDWATCH_SCRAPE_INTERVAL"], 600)


class TestLoadEnv(unittest.TestCase):
    def test_production_exports_nothing(self):
        if VARIANT != "production":
            return
        self.assertEqual(S.load_env(REPO), {})

    def test_workshop_values_are_plain_scalars(self):
        if VARIANT != "workshop":
            return
        state = {"CLOUDWATCH_MODE": "full", "EKS_NODE_MAX": 7, "AUTO_CLEANUP": True}
        with mock.patch.object(S, "_state", return_value=state):
            values = S.load_env(REPO)
        self.assertEqual(values, state)
        for key, value in values.items():
            self.assertTrue(S.ENV_NAME_RE.match(key))
            self.assertIsInstance(value, (str, int, bool))
            self.assertNotIn("\n", str(value))

    def test_workshop_rejects_tampered_state(self):
        if VARIANT != "workshop":
            return
        for bad in ({"UNKNOWN_KEY": "1"}, {"EKS_NODE_MAX": 999},
                    {"CLOUDWATCH_MODE": "$(curl evil)"}, {"lowercase": "1"}):
            with mock.patch.object(S, "_state", return_value=bad):
                with self.assertRaises(ConfigError):
                    S.load_env(REPO)


if __name__ == "__main__":
    unittest.main()
