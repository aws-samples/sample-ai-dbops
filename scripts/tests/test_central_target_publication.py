"""Offline fake-kubectl CAS regression for approved discovery publication."""
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest

CLI = Path(__file__).resolve().parents[1] / "central-target-sync.py"
spec = importlib.util.spec_from_file_location("central_target_sync_cas", CLI)
pub = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pub)

VERSION = "console-" + "a" * 32
DIGEST = "a" * 64
BEFORE = {"enabled_engines": "mysql", "accounts.yaml": "accounts: []\n",
          "excluded_identifiers": "", "custom": "preserved"}
ENGINE_DDB = "dynamodb"
DESIRED = {"enabled_engines": "dynamodb", "accounts.yaml": "accounts: []\n",
           "excluded_identifiers": ""}
KUBE = {"context": "fixture", "server": "https://fixture.invalid", "ca_sha256": DIGEST, "pinned": True}
PLAN = {"digest": DIGEST, "version": VERSION, "kube": KUBE,
        "desired": {"requested": ["dynamodb"], "published": ["dynamodb"], "dropped": [],
                    "token": ENGINE_DDB, "data": DESIRED, "needs_account_exclusions": False},
        "sources_sha256": DIGEST, "kube_sha256": DIGEST}


class FakeKubectl:
    def __init__(self, validation_fails=False, race=None):
        self.cm = {"metadata": {"name": pub.CONFIG_CM, "namespace": pub.NAMESPACE, "uid": "cm-1",
                                "resourceVersion": "1", "labels": pub.OWNER_LABELS.copy()},
                   "data": BEFORE.copy(), "binaryData": {"user": "eA=="}}
        self.cron = {"kind": "CronJob", "metadata": {"name": pub.CRONJOB, "namespace": pub.NAMESPACE,
                     "uid": "cron-1", "labels": pub.OWNER_LABELS.copy()}, "spec": {"suspend": False,
                     "jobTemplate": {"spec": {"template": {"spec": {"containers": [{"name": "discovery", "env": []}],
                         "volumes": [{"configMap": {"name": pub.CONFIG_CM}},
                                     {"configMap": {"name": pub.SCRIPT_CM}}]}}}}}, "status": {"active": []}}
        self.jobs = {}
        self.validation_fails = validation_fails
        self.race = race
        self.patches = []
        self.creates = []
        self.calls = []

    def __call__(self, argv, stdin_text, timeout):
        assert argv[:5] == ["kubectl", "--context", "fixture", "-n", pub.NAMESPACE]
        assert 0 < timeout <= 570
        args = argv[5:]
        self.calls.append(args)
        if args[:2] == ["get", "cronjob"]:
            return 0, json.dumps(self.cron)
        if args == ["get", "configmap", "-o", "name"]:
            return 0, ""
        if args[:2] == ["get", "configmap"]:
            doc = self.cm if args[2] == pub.CONFIG_CM else {"data": {"discovery.sh": "official"}}
            return 0, json.dumps(doc)
        if args[:2] in (["get", "deployment"], ["get", "service"]):
            return 0, json.dumps({"items": []})
        if args[:2] == ["create", "job"]:
            name = args[2]
            return 0, json.dumps({"kind": "Job", "metadata": {"name": name},
                                  "spec": {"template": {"spec": {"containers": [{"env": []}]}}}})
        if args == ["create", "-f", "-"]:
            doc = json.loads(stdin_text)
            name = doc["metadata"]["name"]
            self.creates.append(doc)
            failed = self.validation_fails and "validate" in name
            self.jobs[name] = {"status": {"failed": 1, "conditions": [{"type": "Failed", "status": "True"}]}} if failed else {"status": {"succeeded": 1}}
            return 0, json.dumps(self.jobs[name])
        if args[:2] == ["get", "job"]:
            return 0, json.dumps(self.jobs[args[2]])
        if args[:2] == ["patch", "configmap"]:
            assert args[3:5] == ["--type=json", "-p"]
            operations = json.loads(args[5])
            self.patches.append(operations)
            if self.race == "initial" and len(self.patches) == 1:
                self.cm["metadata"]["resourceVersion"] = "2"
            if self.race == "restore" and len(self.patches) == 2:
                self.cm["data"]["enabled_engines"] = "external-author"
                self.cm["metadata"]["resourceVersion"] = "3"
            if self.race == "unknown" and len(self.patches) == 1:
                self.cm["data"]["enabled_engines"] = "partial-write"
            for operation in operations:
                if operation["op"] != "test":
                    continue
                keys = operation["path"].split("/")[1:]
                current = self.cm
                for key in keys:
                    current = current[key]
                if current != operation["value"]:
                    return 1, "CAS conflict"
            for operation in operations:
                if operation["op"] == "test":
                    continue
                key = operation["path"].split("/")[-1]
                if operation["op"] == "remove":
                    self.cm["data"].pop(key)
                else:
                    self.cm["data"][key] = operation["value"]
            self.cm["metadata"]["resourceVersion"] = str(int(self.cm["metadata"]["resourceVersion"]) + 1)
            return 0, json.dumps(self.cm)
        raise AssertionError("unexpected fake kubectl argv: " + str(args))


def publish(tmp_path, fake):
    with patch.object(pub, "build_plan", return_value=PLAN), patch.object(pub, "resolve_kube", return_value=KUBE):
        return pub.publish(tmp_path, fake, VERSION, DIGEST, env={}, clock=lambda: 10,
                           sleep=lambda seconds: pytest.fail("unexpected wait"), wall=lambda: 1761000000)


def test_normal_patch_validate_and_apply_use_fixed_commands(tmp_path):
    fake = FakeKubectl()
    result = publish(tmp_path, fake)
    assert result["status"] == "published_pending" and result["exporters_preserved"] is True
    assert fake.cm["data"] == dict(BEFORE, **DESIRED)
    assert len(fake.patches) == 1 and len(fake.creates) == 2
    assert fake.patches[0][:2] == [{"op": "test", "path": "/metadata/uid", "value": "cm-1"},
                                   {"op": "test", "path": "/metadata/resourceVersion", "value": "1"}]
    assert fake.creates[0]["spec"]["template"]["spec"]["containers"][0]["env"] == [{"name": "DISCOVERY_VALIDATE_ONLY", "value": "true"}]
    assert fake.creates[1]["spec"]["template"]["spec"]["containers"][0]["env"] == [{"name": "AUTO_CLEANUP", "value": "false"}]


def test_initial_resource_version_race_refuses_without_write_or_retry(tmp_path):
    fake = FakeKubectl(race="initial")
    result = publish(tmp_path, fake)
    assert result["status"] == "not_executed" and result["reason"] == "configmap_patch_rejected"
    assert fake.cm["data"] == BEFORE and len(fake.patches) == 1 and fake.creates == []


def test_failed_validation_restores_only_the_published_revision(tmp_path):
    fake = FakeKubectl(validation_fails=True)
    result = publish(tmp_path, fake)
    assert result["status"] == "failed" and result["reason"] == "validate_job_failed"
    assert result["config_restored"] is True and fake.cm["data"] == BEFORE
    assert len(fake.patches) == 2 and len(fake.creates) == 1
    assert fake.patches[1][1] == {"op": "test", "path": "/metadata/resourceVersion", "value": "2"}


def test_restore_race_preserves_another_writers_changes(tmp_path):
    fake = FakeKubectl(validation_fails=True, race="restore")
    result = publish(tmp_path, fake)
    assert result["status"] == "failed" and result["reason"] == "config_restore_failed"
    assert result["config_restored"] is False and fake.cm["data"]["enabled_engines"] == "external-author"
    assert len(fake.patches) == 2 and len(fake.creates) == 1

def test_initial_patch_error_with_changed_state_reports_possible_partial_write(tmp_path):
    fake = FakeKubectl(race="unknown")
    result = publish(tmp_path, fake)
    assert result["status"] == "failed" and result["reason"] == "configmap_state_unknown"
    assert fake.cm["data"]["enabled_engines"] == "partial-write"
    assert len(fake.patches) == 1 and fake.creates == []


@pytest.mark.parametrize("change", ["digest", "unreadable"])
def test_preflight_source_drift_refuses_before_first_write(tmp_path, change):
    fake = FakeKubectl()
    drifted = False
    plan_reads = 0

    def build_plan(*args):
        nonlocal plan_reads
        plan_reads += 1
        if not drifted:
            return PLAN
        if change == "unreadable":
            raise pub.PubError("source_unreadable")
        return dict(PLAN, digest="b" * 64, version="console-" + "b" * 32)

    def runner(argv, stdin_text, timeout):
        nonlocal drifted
        if argv[5:7] == ["get", "service"]:
            drifted = True
        return fake(argv, stdin_text, timeout)

    with patch.object(pub, "build_plan", side_effect=build_plan), patch.object(pub, "resolve_kube", return_value=KUBE):
        result = pub.publish(tmp_path, runner, VERSION, DIGEST, env={}, clock=lambda: 10,
                             sleep=lambda seconds: pytest.fail("unexpected wait"), wall=lambda: 1761000000)
    assert drifted and plan_reads == 2
    assert result["status"] == "not_executed"
    assert result["reason"] == ("source_unreadable" if change == "unreadable" else "approved_binding_changed")
    assert fake.patches == [] and fake.creates == [] and fake.cm["data"] == BEFORE


@pytest.mark.parametrize("failure", ["get_failed", "missing", "invalid_json", "transport"])
def test_patch_response_loss_with_unreadable_state_reports_possible_write(tmp_path, failure):
    fake = FakeKubectl()
    attempted = False

    def runner(argv, stdin_text, timeout):
        nonlocal attempted
        args = argv[5:]
        if args[:2] == ["patch", "configmap"]:
            assert fake(argv, stdin_text, timeout)[0] == 0
            attempted = True
            if failure == "transport":
                raise OSError("fake response lost")
            return 127, ""
        if attempted and args[:3] == ["get", "configmap", pub.CONFIG_CM]:
            return {"get_failed": (127, ""), "missing": (0, ""), "invalid_json": (0, "invalid")}[failure]
        return fake(argv, stdin_text, timeout)

    result = publish(tmp_path, runner)
    assert result["status"] == "failed" and result["reason"] == "configmap_state_unknown"
    assert attempted and fake.cm["data"] == dict(BEFORE, **DESIRED)
    assert len(fake.patches) == 1 and fake.creates == []
