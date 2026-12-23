"""Offline tests for the notification/threshold settings patch.

No AWS, DB, cluster, kubectl or network call. The module under test is copied
into a temporary package together with a stub `collection` sibling, so neither
the patch directory nor an installed edition is imported in place or written to.

The suite runs from two layouts without edits:

* patch layout   ``notification-threshold-patch/tests/``
  module under test is ``../settings_patched.py``; both workspace editions are
  compared and used as real-file fixtures.
* installed layout ``<repo>/central-console/tests/``
  module under test is ``../dbops_console/settings.py`` of **that** edition, and
  only that edition's files are used as fixtures.
"""
import importlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
EDITION_MARKER = "ai-agent/config/ai-trigger-rules.yaml"


def _resolve_layout():
    """Locate the settings module, the extension package and the repos to read.

    Returns a dict with mode/settings/module/repos. Nothing is guessed: each
    candidate must exist on disk, and a missing piece is reported as a skip
    reason instead of being silently substituted.
    """
    parent = HERE.parent
    patched = parent / "settings_patched.py"
    if patched.is_file():
        editions = [parent.parent / name for name in ("workshop", "production")]
        repos = [path for path in editions if (path / EDITION_MARKER).is_file()]
        return {"mode": "patch", "settings": patched,
                "module": parent / "notification_threshold",
                "repos": repos, "editions": editions}
    installed = parent / "dbops_console" / "settings.py"
    if installed.is_file():
        repo = parent.parent
        return {"mode": "installed", "settings": installed,
                "module": parent / "dbops_console" / "notification_threshold",
                "repos": [repo] if (repo / EDITION_MARKER).is_file() else [],
                "editions": [repo]}
    return {"mode": "unknown", "settings": None, "module": None,
            "repos": [], "editions": []}


LAYOUT = _resolve_layout()


def _layout_skip():
    if LAYOUT["mode"] == "unknown":
        return ("settings module not found next to the tests: expected "
                "../settings_patched.py (patch) or ../dbops_console/settings.py (installed)")
    if not LAYOUT["module"].is_dir():
        return "extension package not found: %s" % LAYOUT["module"]
    return None


SKIP_LAYOUT = _layout_skip()
NO_REPO = "no edition repository next to this layout (%s)" % LAYOUT["mode"]


def _repos():
    return LAYOUT["repos"]


def _repo_text(repo, relative):
    return (repo / Path(relative)).read_text(encoding="utf-8")


STUB_COLLECTION = '''
from pathlib import Path
import yaml

CONFIG_REL = "custom-metrics/monitoring-config.yaml"
TIERS = ("realtime", "standard", "deep")


class ConfigError(ValueError):
    pass


def repo_root(repo):
    return Path(repo)


def safe_repo_path(repo, relative):
    root = repo_root(repo).resolve()
    path = (root / relative).resolve()
    if root not in path.parents and path != root:
        raise ConfigError("path escapes the repository: %s" % relative)
    return path


def read_text(path, *, limit=1 << 20):
    data = Path(path).read_text(encoding="utf-8")
    if len(data.encode("utf-8")) > limit:
        raise ConfigError("file too large")
    return data


def file_change(repo, relative, after_text):
    return {"path": relative, "after": after_text}


def load_repo_module(repo, relative, alias):
    raise ConfigError("not used in tests")


def safe_yaml(text, source):
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError("invalid yaml in %s: %s" % (source, exc))


def safe_yaml_all(text, source):
    return list(yaml.safe_load_all(text))
'''

AI_RULES = """# comment head must survive
version: 1
enabled: false
poll_seconds: 5
targets:
  - server_id: "123456789012/ap-northeast-2/db-1"
    db_identifier: db-1
    context_selector: '{instance="db-1"}'
    metrics:
      - id: qps
        query: 'max(x)'
        timestamp_query: 'min(y)'
        max_age_seconds: 120
        rule:
          min: 100      # keep this trailing note
          absolute: 5000
          increase_percent: 30
          cooldown_seconds: 3600
      - id: cpu
        query: 'max(c)'
        timestamp_query: 'min(c)'
        max_age_seconds: 120
        rule:
          absolute: 70
# tail comment
"""

ALERT_RULES = """groups:
  - name: mysql_performance
    rules:
      - alert: MySQLConnectionsHigh
        expr: db:mysql_threads_connected > 100
        for: 5m   # sustained
        annotations:
          threshold: '100'
      - alert: MySQLSlowQueries
        expr: db:mysql_slow_queries_rate > 5
        for: 3m
        annotations:
          threshold: '5/s'
"""

MANAGEMENT = """automatic_analysis:
  aws_region: ap-northeast-2
  report_topic_arn: arn:aws:sns:ap-northeast-2:123456789012:aiops-reports
"""

#: 6키 전부를 선언한 규칙. 편집 결과를 실제 trigger/rules.py 에 그대로 먹인다.
AI_RULES_SIX = """version: 1
enabled: true
poll_seconds: 5
targets:
  - server_id: "123456789012/ap-northeast-2/db-1"
    db_identifier: db-1
    context_selector: '{instance="db-1"}'
    metrics:
      - id: qps
        query: 'max(x)'
        timestamp_query: 'min(y)'
        max_age_seconds: 120
        rule:
          min: 100
          absolute: 5000
          increase_percent: 30
          decrease_percent: 40
          cooldown_seconds: 3600
          max: 9000
"""

#: 블록 시퀀스를 부모 키와 같은 열에 쓴 선언(실제 edition 의 metric_availability 그룹 형태).
#: YAML 로 유효하며 현재 콘솔 라이터는 기존 서식을 유지하면서 이 목록의 값을 편집한다.
ALERT_RULES_FLAT = """groups:
  - name: metric_availability
    rules:
    - alert: MySQLCoreMetricMissing
      expr: absent(dbha:mysql_global_status_threads_connected:max)
      for: 10m
      annotations:
        threshold: 'absent'
"""

#: 소비 근거 파일의 fixture. 실제 코드와 같은 토큰만 담는다(런타임 복제가 아니다).
RULES_READER = '''"""Fixture stand-in for ai-agent/trigger/rules.py."""
_RULE_KEYS = frozenset({"min", "absolute", "increase_percent", "decrease_percent",
                        "cooldown_seconds", "max"})
'''
CONFIG_READER = '''"""Fixture stand-in for ai-agent/trigger/config.py."""
FIELDS = ("enabled", "poll_seconds", "ingestion_delay_seconds", "backlog_seconds",
          "replay_seconds", "context_lookback_seconds", "max_workers",
          "max_prompt_signals", "summary_seconds", "notify_retry_seconds",
          "max_notify_attempts")
'''
DEPLOY_TRIGGER_READER = '#!/bin/sh\n: "${REPORT_TOPIC_ARN:?}"\n'
DEPLOY_ALL_READER = ('#!/bin/sh\n: "${ALERT_EMAIL:-}"\n'
                     'aws amp put-rule-groups-namespace '
                     '--data "fileb://alerting/amp-alert-rules-complete.yaml"\n')
DEPLOY_SH_READER = ("#!/bin/sh\n"
                    "yq '.alerting.email_endpoints | length' \"$CONFIG_FILE\"\n"
                    "yq '.monitoring.cloudwatch.mode' \"$CONFIG_FILE\"\n"
                    "yq '.alerting.enabled' \"$CONFIG_FILE\"\n")


def _load_module(path, name):
    """Import a repository file by path, without putting the repo on sys.path."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

MONITORING_CONFIG = """grades:
  gold:
    tiers: [realtime, standard, deep]
  silver:
    tiers: [realtime, standard]
  bronze:
    tiers: [realtime]
  none:
    tiers: []
"""


def _make_repo(root, *, variant="workshop", ai=AI_RULES, alerts=ALERT_RULES,
               management=MANAGEMENT, rules_reader=RULES_READER):
    """Fixture repository: the edited documents plus the files that read them.

    편집 가능한 행은 소비 근거 파일에 토큰이 남아 있을 때만 편집 대상이므로, 리더
    파일을 함께 둔다. `rules_reader=None` 은 "읽는 코드가 사라진" 상태를 만든다.
    """
    def write(relative, text):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    write("ai-agent/config/ai-trigger-rules.yaml", ai)
    write("custom-metrics/monitoring-config.yaml", MONITORING_CONFIG)
    write("deploy-all.sh", DEPLOY_ALL_READER)
    write("ai-agent/trigger/config.py", CONFIG_READER)
    write("ai-agent/setup/deploy-trigger.sh", DEPLOY_TRIGGER_READER)
    if rules_reader is not None:
        write("ai-agent/trigger/rules.py", rules_reader)
    if alerts is not None:
        write("alerting/amp-alert-rules-complete.yaml", alerts)
    if management is not None:
        write("management.yaml", management)
    if variant == "production":
        write("deploy.sh", DEPLOY_SH_READER)
        write("config.yaml",
              "monitoring:\n"
              "  cloudwatch:\n"
              "    mode: 'off'\n"
              "alerting:\n"
              "  enabled: true\n"
              "  email_endpoints: []\n")
    return root


def _build_package(tmp):
    """Temp package: stub collection + copied extension + copied settings module."""
    pkg = Path(tmp) / "dbops_console_probe"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "collection.py").write_text(STUB_COLLECTION, encoding="utf-8")
    shutil.copytree(LAYOUT["module"], pkg / "notification_threshold")
    shutil.copy(LAYOUT["settings"], pkg / "settings.py")
    return pkg


class _Probe:
    """Imports the copied settings module and its extension once per run."""

    tmp = None
    settings = None
    addressing = None
    specs = None
    ConfigError = None

    @classmethod
    def start(cls):
        if cls.settings is not None:
            return
        cls.tmp = tempfile.mkdtemp(prefix="dbops-nt-")
        _build_package(cls.tmp)
        sys.path.insert(0, cls.tmp)
        cls.settings = importlib.import_module("dbops_console_probe.settings")
        cls.addressing = importlib.import_module(
            "dbops_console_probe.notification_threshold.addressing")
        cls.specs = importlib.import_module(
            "dbops_console_probe.notification_threshold.specs")
        cls.ConfigError = importlib.import_module(
            "dbops_console_probe.collection").ConfigError

    @classmethod
    def stop(cls):
        if cls.tmp is None:
            return
        if cls.tmp in sys.path:
            sys.path.remove(cls.tmp)
        for name in [key for key in sys.modules if key.startswith("dbops_console_probe")]:
            del sys.modules[name]
        shutil.rmtree(cls.tmp, ignore_errors=True)
        cls.tmp = cls.settings = cls.addressing = cls.specs = cls.ConfigError = None


@unittest.skipIf(SKIP_LAYOUT, SKIP_LAYOUT or "")
class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _Probe.start()
        cls.settings = _Probe.settings
        cls.addressing = _Probe.addressing
        cls.specs = _Probe.specs
        cls.ConfigError = _Probe.ConfigError

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dbops-repo-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)


class _Harness(_Base):
    pass


class TestAddressing(_Base):
    def test_parse_path_indices(self):
        self.assertEqual(self.addressing.parse_path("targets[0].metrics[1].rule.absolute"),
                         ["targets", 0, "metrics", 1, "rule", "absolute"])

    def test_parse_path_rejects_garbage(self):
        for bad in ("", "a..b", "targets[x]", "targets[0", "[0]", None):
            with self.assertRaises(self.addressing.PathError):
                self.addressing.parse_path(bad)

    def test_locate_nested_sequence(self):
        lines = AI_RULES.split("\n")
        index, column, key = self.addressing.locate(lines, "targets[0].metrics[0].rule.min")
        self.assertEqual(key, "min")
        self.assertIn("min: 100", lines[index])
        self.assertEqual(lines[index][column:column + 4], "min:")

    def test_locate_inline_key_on_dash_line(self):
        lines = ALERT_RULES.split("\n")
        index, column, key = self.addressing.locate(lines, "groups[0].rules[1].alert")
        self.assertEqual(key, "alert")
        self.assertIn("MySQLSlowQueries", lines[index])

    def test_index_out_of_range_is_reported(self):
        with self.assertRaises(self.addressing.PathError) as ctx:
            self.addressing.locate(AI_RULES.split("\n"), "targets[0].metrics[9].rule.min")
        self.assertIn("index out of range", str(ctx.exception))

    def test_unknown_key_is_reported(self):
        with self.assertRaises(self.addressing.PathError):
            self.addressing.locate(AI_RULES.split("\n"), "targets[0].metrics[0].rule.nope")

    def test_set_path_value_preserves_comment_and_siblings(self):
        out = self.addressing.set_path_value(AI_RULES, "targets[0].metrics[0].rule.min", 250)
        self.assertIn("min: 250      # keep this trailing note", out)
        self.assertIn("# comment head must survive", out)
        self.assertIn("# tail comment", out)
        before = AI_RULES.split("\n")
        after = out.split("\n")
        self.assertEqual(len(before), len(after))
        self.assertEqual(1, sum(1 for a, b in zip(before, after) if a != b))

    def test_set_path_value_on_inline_dash_key(self):
        out = self.addressing.set_path_value(ALERT_RULES, "groups[0].rules[0].for", "9m")
        self.assertIn("for: 9m   # sustained", out)
        self.assertIn("for: 3m", out)

    def test_render_scalar_rejects_bool_and_nonfinite(self):
        with self.assertRaises(self.addressing.PathError):
            self.addressing.render_scalar(True)
        with self.assertRaises(self.addressing.PathError):
            self.addressing.render_scalar(float("nan"))

    def test_expected_document_requires_existing_key(self):
        import yaml
        doc = yaml.safe_load(AI_RULES)
        ok = self.addressing.expected_document(doc, [("targets[0].metrics[0].rule.min", 7)])
        self.assertEqual(ok["targets"][0]["metrics"][0]["rule"]["min"], 7)
        self.assertEqual(doc["targets"][0]["metrics"][0]["rule"]["min"], 100)
        with self.assertRaises(self.addressing.PathError):
            self.addressing.expected_document(doc, [("targets[0].metrics[0].rule.nope", 1)])
        with self.assertRaises(self.addressing.PathError):
            self.addressing.expected_document(doc, [("targets[0].metrics[0]", 1)])

    def test_dig_returns_none_outside_range(self):
        import yaml
        doc = yaml.safe_load(AI_RULES)
        self.assertEqual(self.addressing.dig(doc, "targets[0].metrics[1].rule.absolute"), 70)
        self.assertIsNone(self.addressing.dig(doc, "targets[5].metrics[0].rule.min"))


class TestSpecs(_Base):
    def test_rule_keys_match_runtime_allowlist(self):
        if not _repos():
            self.skipTest(NO_REPO)
        for repo in _repos():
            with self.subTest(repo=repo.name):
                declared = _repo_text(repo, "ai-agent/trigger/rules.py").split("_RULE_KEYS")[1]
                for key in self.specs.RULE_KEYS:
                    self.assertIn('"%s"' % key, declared)

    def test_empty_targets_yields_no_rows(self):
        import yaml
        if not _repos():
            self.skipTest(NO_REPO)
        for repo in _repos():
            with self.subTest(repo=repo.name):
                doc = yaml.safe_load(_repo_text(repo, EDITION_MARKER))
                self.assertFalse(doc["enabled"])
                self.assertEqual(doc["targets"], [])
                self.assertEqual(self.specs.ai_rule_specs(doc), [])

    def test_only_declared_rule_keys_become_rows(self):
        import yaml
        rows = self.specs.ai_rule_specs(yaml.safe_load(AI_RULES))
        keys = {row["key"] for row in rows if row["editable"]}
        self.assertEqual(keys, {
            "ai_trigger.targets[0].metrics[0].rule.min",
            "ai_trigger.targets[0].metrics[0].rule.absolute",
            "ai_trigger.targets[0].metrics[0].rule.increase_percent",
            "ai_trigger.targets[0].metrics[0].rule.cooldown_seconds",
            "ai_trigger.targets[0].metrics[1].rule.absolute",
        })
        locked = {row["key"] for row in rows if not row["editable"]}
        self.assertIn("ai_trigger.targets[0].metrics[0].query", locked)

    def test_unknown_rule_key_in_file_is_rejected(self):
        import yaml
        bad = AI_RULES.replace("          absolute: 5000", "          absolut: 5000")
        with self.assertRaises(self.specs.SpecError):
            self.specs.ai_rule_specs(yaml.safe_load(bad))

    def test_workshop_alert_rows_on_real_file(self):
        import yaml
        repos = [repo for repo in _repos()
                 if (repo / self.specs.WORKSHOP_ALERT_REL).is_file()]
        if not repos:
            self.skipTest("no edition ships %s" % self.specs.WORKSHOP_ALERT_REL)
        repo = repos[0]
        rows = self.specs.workshop_alert_specs(
            yaml.safe_load(_repo_text(repo, self.specs.WORKSHOP_ALERT_REL)))
        editable = [row for row in rows if row["editable"]]
        self.assertEqual(sum(1 for line in _repo_text(repo, self.specs.WORKSHOP_ALERT_REL).split("\n")
                             if line.strip().startswith("for:")), len(editable))
        self.assertTrue(all(row["type"] == "duration" for row in editable))
        self.assertTrue(all(row["key"].endswith(".for") for row in editable))
        locked = [row for row in rows if not row["editable"]]
        self.assertTrue(any(row["key"].endswith(".expr") for row in locked))
        self.assertTrue(any(row["key"].endswith(".annotations.threshold") for row in locked))

    def test_report_topic_locked_without_management_file(self):
        rows = self.specs.notification_specs("workshop", None, False, None)
        row = [item for item in rows if item["key"] == "notifications.report_topic_arn"][0]
        self.assertFalse(row["editable"])
        self.assertIn("management.yaml", row["noneditable_reason"])

    def test_report_topic_editable_when_declared(self):
        import yaml
        rows = self.specs.notification_specs("workshop", yaml.safe_load(MANAGEMENT), True, None)
        row = [item for item in rows if item["key"] == "notifications.report_topic_arn"][0]
        self.assertTrue(row["editable"])
        self.assertEqual(row["type"], "sns_arn")
        self.assertIn("저장 != 배포/구독", row["note"])

    def test_arn_regex_matches_deploy_trigger_contract(self):
        if not _repos():
            self.skipTest(NO_REPO)
        for repo in _repos():
            with self.subTest(repo=repo.name):
                script = _repo_text(repo, "ai-agent/setup/deploy-trigger.sh")
                self.assertIn("arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:.+", script)

    def test_number_check_rejects_bool_negative_and_nonfinite(self):
        for bad in (True, False, -1, float("nan"), float("inf"), "5", None, []):
            with self.assertRaises(self.specs.SpecError):
                self.specs.check_number("k", bad)
        self.assertEqual(self.specs.check_number("k", 0), 0)
        with self.assertRaises(self.specs.SpecError):
            self.specs.check_number("increase_percent", 0, positive=True)

    def test_format_checks(self):
        self.assertTrue(self.specs.check_sns_arn("k", "arn:aws:sns:ap-northeast-2:123456789012:t"))
        for bad in ("arn:aws:sns:ap-northeast-2:12345:t", "topic", "", None):
            with self.assertRaises(self.specs.SpecError):
                self.specs.check_sns_arn("k", bad)
        self.assertEqual(self.specs.check_duration("k", "5m"), "5m")
        for bad in ("5", "m", "5 m", 5, "-5m"):
            with self.assertRaises(self.specs.SpecError):
                self.specs.check_duration("k", bad)
        self.assertEqual(self.specs.check_email_list("k", "a@b.com, c@d.com"),
                         ["a@b.com", "c@d.com"])
        with self.assertRaises(self.specs.SpecError):
            self.specs.check_email_list("k", "a@b.com, a@b.com")
        with self.assertRaises(self.specs.SpecError):
            self.specs.check_email_list("k", "nope")


class TestSettingsModule(_Harness):
    def test_catalog_has_no_threshold_row_for_untouched_repo(self):
        if not _repos():
            self.skipTest(NO_REPO)
        _make_repo(self.root, ai=_repo_text(_repos()[0], EDITION_MARKER), management=None)
        rows = self.settings.catalog(self.root)
        self.assertEqual([], [row for row in rows if ".rule." in row["key"]])
        topic = [row for row in rows if row["key"] == "notifications.report_topic_arn"][0]
        self.assertFalse(topic["editable"])
        enabled = [row for row in rows if row["key"] == "ai_trigger.enabled"][0]
        self.assertFalse(enabled["value"])

    def test_catalog_exposes_declared_thresholds(self):
        _make_repo(self.root)
        index = {row["key"]: row for row in self.settings.catalog(self.root)}
        row = index["ai_trigger.targets[0].metrics[0].rule.absolute"]
        self.assertEqual(row["value"], 5000)
        self.assertTrue(row["editable"])
        self.assertIn("저장 != 배포", row["note"])
        self.assertFalse(index["alert_rules.groups[0].rules[0].expr"]["editable"])
        self.assertEqual(index["alert_rules.groups[0].rules[0].for"]["value"], "5m")

    def test_locked_rows_cannot_be_written(self):
        _make_repo(self.root)
        for key, value in (("alert_rules.groups[0].rules[0].expr", "x > 1"),
                           ("ai_trigger.targets[0].metrics[0].query", "max(z)"),
                           ("ai_trigger.targets", [])):
            with self.assertRaises(self.ConfigError):
                self.settings.validate(self.root, {"values": {key: value}})

    def test_unknown_key_rejected(self):
        _make_repo(self.root)
        with self.assertRaises(self.ConfigError):
            self.settings.validate(self.root, {"values": {
                "ai_trigger.targets[0].metrics[0].rule.nope": 1}})
        with self.assertRaises(self.ConfigError):
            self.settings.validate(self.root, {"values": {
                "ai_trigger.targets[9].metrics[0].rule.min": 1}})

    def test_rule_value_rules_enforced(self):
        _make_repo(self.root)
        base = "ai_trigger.targets[0].metrics[0].rule."
        for key, bad in ((base + "min", True), (base + "absolute", -5),
                         (base + "increase_percent", 0), (base + "cooldown_seconds", "3600")):
            with self.assertRaises(self.ConfigError):
                self.settings.validate(self.root, {"values": {key: bad}})

    def test_build_changes_single_line_and_guard(self):
        _make_repo(self.root)
        changes = self.settings.build_changes(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 250}})
        self.assertEqual(1, len(changes))
        after = changes[0]["after"]
        self.assertIn("min: 250      # keep this trailing note", after)
        before = AI_RULES.split("\n")
        self.assertEqual(1, sum(1 for a, b in zip(before, after.split("\n")) if a != b))
        self.assertIn("저장 != 배포", changes[0]["note"])

    def test_simultaneous_changes_in_one_file(self):
        _make_repo(self.root)
        changes = self.settings.build_changes(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 150,
            "ai_trigger.targets[0].metrics[0].rule.absolute": 6000,
            "ai_trigger.targets[0].metrics[1].rule.absolute": 80,
            "ai_trigger.poll_seconds": 7}})
        self.assertEqual(1, len(changes))
        import yaml
        doc = yaml.safe_load(changes[0]["after"])
        self.assertEqual(doc["poll_seconds"], 7)
        self.assertEqual(doc["targets"][0]["metrics"][0]["rule"]["min"], 150)
        self.assertEqual(doc["targets"][0]["metrics"][0]["rule"]["absolute"], 6000)
        self.assertEqual(doc["targets"][0]["metrics"][1]["rule"]["absolute"], 80)
        self.assertEqual(doc["targets"][0]["metrics"][0]["rule"]["increase_percent"], 30)
        self.assertIn("# comment head must survive", changes[0]["after"])

    def test_duration_change_on_alert_rule(self):
        _make_repo(self.root)
        changes = self.settings.build_changes(self.root, {"values": {
            "alert_rules.groups[0].rules[1].for": "4m"}})
        self.assertEqual(1, len(changes))
        self.assertEqual(changes[0]["path"], self.specs.WORKSHOP_ALERT_REL)
        import yaml
        doc = yaml.safe_load(changes[0]["after"])
        self.assertEqual(doc["groups"][0]["rules"][1]["for"], "4m")
        self.assertEqual(doc["groups"][0]["rules"][0]["for"], "5m")
        self.assertEqual(doc["groups"][0]["rules"][1]["expr"], "db:mysql_slow_queries_rate > 5")

    def test_report_topic_arn_change(self):
        _make_repo(self.root)
        new = "arn:aws:sns:ap-northeast-2:210987654321:other-topic"
        changes = self.settings.build_changes(self.root, {"values": {
            "notifications.report_topic_arn": new}})
        self.assertEqual([self.specs.MANAGEMENT_REL], [change["path"] for change in changes])
        self.assertIn(new, changes[0]["after"])
        with self.assertRaises(self.ConfigError):
            self.settings.validate(self.root, {"values": {
                "notifications.report_topic_arn": "arn:aws:sns:bad"}})

    def test_workshop_alert_email_env_change(self):
        _make_repo(self.root)
        changes = self.settings.build_changes(self.root, {"values": {
            "env.ALERT_EMAIL": "ops@example.com"}})
        self.assertEqual(1, len(changes))
        self.assertEqual(changes[0]["path"], "central-console/state/console-settings.json")
        self.assertEqual(json.loads(changes[0]["after"])["ALERT_EMAIL"], "ops@example.com")
        with self.assertRaises(self.ConfigError):
            self.settings.validate(self.root, {"values": {"env.ALERT_EMAIL": "nope"}})

    def test_production_email_endpoints_list(self):
        _make_repo(self.root, variant="production", alerts=None)
        self.assertEqual("production", self.settings.variant(self.root))
        changes = self.settings.build_changes(self.root, {"values": {
            "alerting.email_endpoints": "a@b.com, c@d.com"}})
        self.assertEqual(["config.yaml"], [change["path"] for change in changes])
        import yaml
        self.assertEqual(yaml.safe_load(changes[0]["after"])["alerting"]["email_endpoints"],
                         ["a@b.com", "c@d.com"])

    def test_production_has_no_workshop_alert_rows(self):
        _make_repo(self.root, variant="production", alerts=None)
        keys = {row["key"] for row in self.settings.catalog(self.root)}
        self.assertFalse(any(key.startswith("alert_rules.") for key in keys))
        self.assertNotIn("env.ALERT_EMAIL", keys)

    def test_failure_leaves_files_untouched(self):
        _make_repo(self.root)
        path = self.root / "ai-agent/config/ai-trigger-rules.yaml"
        before = path.read_text(encoding="utf-8")
        with self.assertRaises(self.ConfigError):
            self.settings.build_changes(self.root, {"values": {
                "ai_trigger.targets[0].metrics[0].rule.min": 150,
                "ai_trigger.targets[0].metrics[0].rule.absolute": -1}})
        self.assertEqual(before, path.read_text(encoding="utf-8"))
        changes = self.settings.build_changes(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 150}})
        self.assertTrue(changes)
        self.assertEqual(before, path.read_text(encoding="utf-8"))

    def test_no_op_change_is_reported(self):
        _make_repo(self.root)
        result = self.settings.validate(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 100}})
        self.assertTrue(result["no_op"])
        self.assertEqual([], self.settings.build_changes(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 100}}))

    def test_threshold_row_locks_when_runtime_reader_is_gone(self):
        """소비 근거 파일이 없으면 임계치 행은 편집 불가로 내려간다(fail closed)."""
        key = "ai_trigger.targets[0].metrics[0].rule.absolute"
        _make_repo(self.root, ai=AI_RULES_SIX)
        index = {row["key"]: row for row in self.settings.catalog(self.root)}
        self.assertTrue(index[key]["editable"])
        self.assertEqual(index[key]["source_ref"], "ai-agent/trigger/rules.py")
        (self.root / "ai-agent/trigger/rules.py").unlink()
        locked = {row["key"]: row for row in self.settings.catalog(self.root)}
        self.assertFalse(locked[key]["editable"])
        self.assertIn("연결되지 않은", locked[key]["noneditable_reason"])
        with self.assertRaises(self.ConfigError):
            self.settings.validate(self.root, {"values": {key: 10}})

    def test_reader_without_the_token_also_locks_the_row(self):
        key = "ai_trigger.targets[0].metrics[0].rule.absolute"
        _make_repo(self.root, ai=AI_RULES_SIX,
                   rules_reader='_RULE_KEYS = frozenset()\n')
        index = {row["key"]: row for row in self.settings.catalog(self.root)}
        self.assertFalse(index[key]["editable"])
        with self.assertRaises(self.ConfigError):
            self.settings.validate(self.root, {"values": {key: 10}})

    def test_same_indent_sequence_row_is_editable_and_only_its_scalar_changes(self):
        """YAML의 부모 키와 같은 열에 놓인 list 항목도 정확히 주소 지정한다."""
        import yaml
        key = "alert_rules.groups[0].rules[0].for"
        _make_repo(self.root, alerts=ALERT_RULES_FLAT)
        index = {row["key"]: row for row in self.settings.catalog(self.root)}
        self.assertEqual(index[key]["value"], "10m")
        self.assertTrue(index[key]["editable"])
        changes = self.settings.build_changes(self.root, {"values": {key: "9m"}})
        self.assertEqual(1, len(changes))
        before, after = ALERT_RULES_FLAT.splitlines(), changes[0]["after"].splitlines()
        self.assertEqual(1, sum(a != b for a, b in zip(before, after)))
        self.assertEqual(yaml.safe_load(changes[0]["after"])["groups"][0]["rules"][0]["for"], "9m")

    def test_flat_sequence_stops_before_sibling_mapping_key(self):
        text = "groups:\n  - name: g\n    rules:\n    - alert: a\n      for: 10m\n    description: sibling\n    - alert: orphan\n      for: 20m\n"
        self.assertEqual(self.addressing.locate(text.split("\n"), "groups[0].rules[0].for")[2], "for")
        with self.assertRaises(self.addressing.PathError):
            self.addressing.locate(text.split("\n"), "groups[0].rules[1].for")

    def test_flat_sequence_without_items_remains_locked(self):
        text = "groups:\n  - name: g\n    rules: []\n    next: value\n"
        with self.assertRaises(self.addressing.PathError):
            self.addressing.locate(text.split("\n"), "groups[0].rules[0].for")

    def test_real_edition_alert_rows_are_writable_or_locked(self):
        repos = [repo for repo in _repos()
                 if (repo / self.specs.WORKSHOP_ALERT_REL).is_file()]
        if not repos:
            self.skipTest("no edition ships %s" % self.specs.WORKSHOP_ALERT_REL)
        real = _repo_text(repos[0], self.specs.WORKSHOP_ALERT_REL)
        _make_repo(self.root, ai=_repo_text(repos[0], EDITION_MARKER), alerts=real)
        rows = [row for row in self.settings.catalog(self.root)
                if row["key"].startswith("alert_rules.") and row["key"].endswith(".for")]
        self.assertTrue(rows)
        editable = [row for row in rows if row["editable"]]
        self.assertTrue(editable)
        for row in rows:
            if not row["editable"]:
                self.assertEqual(row["noneditable_reason"],
                                 self.settings.UNADDRESSABLE_REASON, row["key"])
        for row in editable[:3] + editable[-3:]:
            changes = self.settings.build_changes(self.root, {"values": {row["key"]: "11m"}})
            self.assertEqual(1, len(changes), row["key"])
            after = changes[0]["after"].split("\n")
            self.assertEqual(1, sum(1 for a, b in zip(real.split("\n"), after) if a != b),
                             row["key"])

    def test_real_edition_alert_file_round_trip(self):
        repos = [repo for repo in _repos()
                 if (repo / self.specs.WORKSHOP_ALERT_REL).is_file()]
        if not repos:
            self.skipTest("no edition ships %s" % self.specs.WORKSHOP_ALERT_REL)
        repo = repos[0]
        real_ai = _repo_text(repo, EDITION_MARKER)
        real_alerts = _repo_text(repo, self.specs.WORKSHOP_ALERT_REL)
        _make_repo(self.root, ai=real_ai, alerts=real_alerts)
        changes = self.settings.build_changes(self.root, {"values": {
            "alert_rules.groups[1].rules[0].for": "7m"}})
        self.assertEqual(1, len(changes))
        before, after = real_alerts.split("\n"), changes[0]["after"].split("\n")
        self.assertEqual(len(before), len(after))
        self.assertEqual(1, sum(1 for a, b in zip(before, after) if a != b))
        import yaml
        self.assertEqual(yaml.safe_load(changes[0]["after"])["groups"][1]["rules"][0]["for"], "7m")


@unittest.skipIf(SKIP_LAYOUT, SKIP_LAYOUT or "")
class TestRuleConsumption(_Base):
    """편집한 6키가 실제 ai-agent/trigger/rules.py 소비에 그대로 닿는지 확인한다.

    콘솔이 만든 YAML 을 다시 파싱해 그 규칙 dict 를 런타임 검증기·평가기에 직접
    먹인다. AWS·DB·네트워크 호출은 없고 rules.py 는 stdlib 전용이다.
    """

    rules = None
    rules_source = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for repo in _repos():
            candidate = repo / "ai-agent/trigger/rules.py"
            if candidate.is_file():
                cls.rules_source = candidate
                cls.rules = _load_module(candidate, "dbops_trigger_rules_probe")
                break

    def setUp(self):
        super().setUp()
        if self.rules is None:
            self.skipTest("no edition ships ai-agent/trigger/rules.py")
        _make_repo(self.root, ai=AI_RULES_SIX,
                   rules_reader=self.rules_source.read_text(encoding="utf-8"))

    def _edited_rule(self, values):
        import yaml
        changes = self.settings.build_changes(self.root, {"values": values})
        self.assertEqual([EDITION_MARKER], [change["path"] for change in changes])
        doc = yaml.safe_load(changes[0]["after"])
        return doc["targets"][0]["metrics"][0]["rule"]

    def test_six_keys_land_in_a_rule_the_runtime_accepts(self):
        wanted = {"min": 7, "absolute": 1234, "increase_percent": 11,
                  "decrease_percent": 12, "cooldown_seconds": 600, "max": 4321}
        self.assertEqual(set(wanted), set(self.specs.RULE_KEYS))
        base = "ai_trigger.targets[0].metrics[0].rule."
        rule = self._edited_rule({base + key: value for key, value in wanted.items()})
        self.assertEqual(wanted, rule)
        self.rules.validate_rule(rule)

    def test_edited_absolute_changes_the_runtime_decision(self):
        base = "ai_trigger.targets[0].metrics[0].rule."
        rule = self._edited_rule({base + "absolute": 250, base + "increase_percent": 400,
                                  base + "decrease_percent": 400})
        self.rules.validate_rule(rule)
        self.assertEqual([], self.rules.evaluate(rule, 200.0, 100.0))
        self.assertIn(self.rules.REASON_ABSOLUTE, self.rules.evaluate(rule, 300.0, 100.0))

    def test_edited_min_gate_blocks_the_rise_branch(self):
        base = "ai_trigger.targets[0].metrics[0].rule."
        rule = self._edited_rule({base + "min": 1000, base + "absolute": 250,
                                  base + "increase_percent": 400,
                                  base + "decrease_percent": 400})
        self.rules.validate_rule(rule)
        self.assertEqual([], self.rules.evaluate(rule, 300.0, 100.0))

    def test_edited_decrease_percent_fires_without_the_min_gate(self):
        base = "ai_trigger.targets[0].metrics[0].rule."
        rule = self._edited_rule({base + "decrease_percent": 50, base + "min": 100,
                                  base + "increase_percent": 400, base + "absolute": 999999})
        self.rules.validate_rule(rule)
        self.assertIn(self.rules.REASON_DECREASE, self.rules.evaluate(rule, 10.0, 100.0))

    def test_console_rejects_exactly_what_the_runtime_rejects(self):
        base = "ai_trigger.targets[0].metrics[0].rule."
        for key, bad in (("min", -1), ("absolute", True), ("increase_percent", 0),
                         ("decrease_percent", -0.5), ("cooldown_seconds", -5),
                         ("max", float("nan"))):
            with self.subTest(key=key):
                with self.assertRaises(self.ConfigError):
                    self.settings.validate(self.root, {"values": {base + key: bad}})
                probe = {key: bad}
                if key not in ("absolute", "increase_percent", "decrease_percent", "max"):
                    # 발동 조건이 하나도 없는 규칙은 런타임이 따로 거부하므로 하나를 채운다.
                    probe["absolute"] = 1
                with self.assertRaises(self.rules.RuleConfigError):
                    self.rules.validate_rule(probe)

    def test_runtime_allowlist_is_the_one_the_specs_expose(self):
        source = self.rules_source.read_text(encoding="utf-8")
        declared = source.split("_RULE_KEYS")[1]
        for key in self.specs.RULE_KEYS:
            self.assertIn('"%s"' % key, declared)
        self.assertEqual(6, len(self.specs.RULE_KEYS))


if __name__ == "__main__":
    unittest.main()
