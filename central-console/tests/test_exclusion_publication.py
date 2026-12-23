"""Offline approval/digest/CLI response boundary tests for central scrape publication."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import sys
import types

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console import exclusion_publication as adapter
from dbops_console import target_exclusions
from dbops_console.errors import ConsoleError

VERSION = "console-" + "b" * 32
ENTRY = {"source": "aws", "engine": "mysql", "instance": "orders", "account_id": "123456789012",
         "region": "ap-northeast-2", "cluster": "demo"}


def put(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    paths = ["scripts/central-scrape-sync.py", "scripts/lib/dbops_scrape_publication.py",
             "scripts/lib/dbops_target_exclusions.py", "scripts/lib/dbops_discovery_settings.py", "installer/scripts/lib/dbops_cloudwatch_scope.py", "scripts/cloudwatch-scope.py",
             "central-console/dbops_console/exclusion_publication.py"]
    for rel in paths:
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dest)
    put(tmp_path, "config.yaml", "eks:\n  cluster_name: demo\naws_account_id: '123456789012'\naws_region: ap-northeast-2\n")
    ca = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nFAKE-OFFLINE\n-----END CERTIFICATE-----\n").decode()
    kube = {"apiVersion": "v1", "kind": "Config", "current-context": "demo", "clusters": [
        {"name": "arn:aws:eks:ap-northeast-2:123456789012:cluster/demo",
         "cluster": {"server": "https://test.invalid", "certificate-authority-data": ca}}],
        "contexts": [{"name": "demo", "context": {"cluster": "arn:aws:eks:ap-northeast-2:123456789012:cluster/demo", "user": "fake"}}],
        "users": [{"name": "fake", "user": {"exec": {"command": "false"}}}]}
    path = put(tmp_path, "fake-kubeconfig.yaml", yaml.safe_dump(kube))
    monkeypatch.setenv("KUBECONFIG", str(path))
    put(tmp_path, "deploy.sh", 'python3 "${SCRIPT_DIR}/scripts/lib/dbops_target_exclusions.py" apply\n')
    return tmp_path


def plans(repo):
    payload = {"operation": "exclude", "selector": ENTRY}
    files, previous, plan = target_exclusions.plan(repo, payload)
    return files, previous, adapter.attach(repo, payload, files, plan)


def save(repo, files):
    for file in files:
        put(repo, file["path"], file["after_text"])


def good_runner(calls):
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return {"returncode": 0, "stdout": json.dumps({"schema": "dbops.central.scrape-publication/v1", "status": "verified",
            "namespace": "db-monitoring", "configmap": "prometheus-server", "version": argv[4], "source_sha256": argv[6],
            "readback_verified": True, "collector_verified": False, "config_sha256": "c" * 64,
            "report": {"removed_job_count": 2, "removed_jobs": ["mysql", "mysql-manual"]},
            "notes": ["IGNORED_RAW_SOURCE_SECRET"]}), "stderr": "NEVER_LOG_STDERR"}
    return run


def test_attach_has_public_plan_and_exact_digest(repo):
    files, previous, plan = plans(repo)
    assert plan["live_supported"] and not plan["requires_redeploy"]
    assert plan["publish"]["engines"] == ["mysql"]
    assert plan["publish"]["namespace"] == "db-monitoring"
    assert plan["publish"]["commands"] and plan["publish"]["verify"]
    assert len(plan["source_bindings"]["scrape"]["sha256"]) == 64
    save(repo, files)
    assert plan["source_bindings"]["scrape"] == adapter._library(repo).source_binding(repo)


def test_saved_execute_fixed_argv_and_no_output_leak(repo):
    files, _, plan = plans(repo)
    save(repo, files)
    calls = []
    result = adapter.execute(repo, {"plan": plan}, good_runner(calls))
    digest = plan["source_bindings"]["scrape"]["sha256"]
    assert calls == [(["python3", "scripts/central-scrape-sync.py", "publish", "--version", "console-" + digest[:32],
                      "--expected-sha256", digest], {"cwd": str(repo.resolve()), "timeout": 180})]
    assert result["status"] == "verified" and not result["collector_verified"]
    assert result["readback"][0]["ok"]
    assert any("관리 job 2건: mysql, mysql-manual" in note for note in result["notes"])
    assert "SECRET" not in json.dumps(result) and "NEVER_LOG_STDERR" not in json.dumps(result)


@pytest.mark.parametrize("rel", ["config.yaml", "scripts/central-scrape-sync.py", "scripts/lib/dbops_target_exclusions.py",
                                "central-console/dbops_console/exclusion_publication.py"])
def test_approved_sources_changed_refuses_without_runner(repo, rel):
    files, _, plan = plans(repo)
    save(repo, files)
    path = repo / rel
    path.write_text(path.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    calls = []
    with pytest.raises(ConsoleError, match="새 초안"):
        adapter.execute(repo, {"plan": plan}, good_runner(calls))
    assert not calls


def test_execute_before_save_is_refused(repo):
    _, _, plan = plans(repo)
    calls = []
    with pytest.raises(ConsoleError):
        adapter.execute(repo, {"plan": plan}, good_runner(calls))
    assert not calls


@pytest.mark.parametrize("raw", ["not-json", "{}", json.dumps({"status": "verified", "collector_verified": True})])
def test_malformed_or_wrong_readback_response_not_success_and_no_secret(repo, raw):
    files, _, plan = plans(repo)
    save(repo, files)
    result = adapter.execute(repo, {"plan": plan}, lambda *args, **kwargs: {
        "returncode": 0, "stdout": raw, "stderr": "PASSWORD_NEVER_RETURN"})
    assert result["status"] == "failed" and not result["steps"][0]["ok"]
    assert "PASSWORD" not in json.dumps(result)


def test_runner_error_never_leaks_stderr_or_exception(repo):
    files, _, plan = plans(repo)
    save(repo, files)
    def fails(*args, **kwargs):
        raise RuntimeError("CREDENTIAL_SECRET")
    result = adapter.execute(repo, {"plan": plan}, fails)
    assert result["status"] == "failed" and "CREDENTIAL_SECRET" not in json.dumps(result)


@pytest.mark.parametrize("report", [None, {}, {"removed_job_count": -1, "removed_jobs": []},
    {"removed_job_count": 2, "removed_jobs": ["mysql", "mysql"]},
    {"removed_job_count": 2, "removed_jobs": ["mysql-manual", "mysql"]},
    {"removed_job_count": 1, "removed_jobs": ["mysql", "mysql-manual"]},
    {"removed_job_count": 1, "removed_jobs": ["mysql;SECRET"]}])
def test_success_without_exact_bounded_job_report_is_not_accepted(repo, report):
    files, _, plan = plans(repo)
    save(repo, files)
    def runner(argv, **kwargs):
        response = json.loads(good_runner([])(argv, **kwargs)["stdout"])
        if report is None:
            response.pop("report")
        else:
            response["report"] = report
        return {"returncode": 0, "stdout": json.dumps(response), "stderr": "SECRET_STDERR"}
    result = adapter.execute(repo, {"plan": plan}, runner)
    assert result["status"] == "failed" and not result["steps"][0]["ok"]
    assert "SECRET" not in json.dumps(result)


def test_more_than_fifty_removed_jobs_report_is_bounded_and_discloses_total(repo):
    files, _, plan = plans(repo)
    save(repo, files)
    names = ["managed_%03d" % index for index in range(50)]
    def runner(argv, **kwargs):
        response = json.loads(good_runner([])(argv, **kwargs)["stdout"])
        response["report"] = {"removed_job_count": 51, "removed_jobs": names}
        return {"returncode": 0, "stdout": json.dumps(response)}
    result = adapter.execute(repo, {"plan": plan}, runner)
    assert result["status"] == "verified"
    assert any("관리 job 51건: " in note and "managed_049 외 추가 항목" in note
               for note in result["notes"])


def test_more_than_fifty_named_removed_jobs_is_refused(repo):
    files, _, plan = plans(repo)
    save(repo, files)
    def runner(argv, **kwargs):
        response = json.loads(good_runner([])(argv, **kwargs)["stdout"])
        response["report"] = {"removed_job_count": 51,
                              "removed_jobs": ["managed_%03d" % index for index in range(51)]}
        return {"returncode": 0, "stdout": json.dumps(response)}
    result = adapter.execute(repo, {"plan": plan}, runner)
    assert result["status"] == "failed" and not result["steps"][0]["ok"]


def test_manual_helper_preserves_passed_version(repo):
    calls = []
    result = adapter.publish_current(repo, good_runner(calls), VERSION)
    assert calls[0][0][4] == VERSION
    assert result["status"] == "verified" and not result["collector_verified"]


@pytest.mark.parametrize("version", ["../escape", "console-" + "A" * 32, "console-" + "b" * 31, "console-" + "b" * 33])
def test_invalid_version_no_command(repo, version):
    calls = []
    with pytest.raises(ConsoleError):
        adapter.publish_current(repo, good_runner(calls), version)
    assert not calls


def test_legacy_no_production_config_keeps_deploy_only(repo):
    (repo / "config.yaml").unlink()
    plan = {"live_supported": False, "requires_redeploy": True, "notes": []}
    assert adapter.attach(repo, {"operation": "exclude"}, [{"path": "x"}], plan) is plan


def test_no_unrelated_operation_or_empty_changes_attach(repo):
    plan = {"live_supported": False}
    assert adapter.attach(repo, {"operation": "create"}, [{"path": "x"}], plan) is plan
    assert adapter.attach(repo, {"operation": "include"}, [], plan) is plan


def test_manual_expected_sha_prevents_toctou_without_runner(repo):
    before = adapter._library(repo).source_binding(repo)["sha256"]
    put(repo, "central-console/config/discovery-overrides.json", "{}")
    calls = []
    with pytest.raises(ConsoleError, match="scrape 소스"):
        adapter.publish_current(repo, good_runner(calls), VERSION, before)
    assert not calls


def test_missing_kubeconfig_downgrades_to_local_only(repo, monkeypatch):
    monkeypatch.delenv("KUBECONFIG")
    files, _, plan = plans(repo)
    assert plan["live_supported"] is False and plan["requires_redeploy"] is True
    assert "publish" not in plan and "scrape" not in plan.get("source_bindings", {})
    assert "게시 불가" in " ".join(plan["notes"])
    calls = []
    with pytest.raises(ConsoleError, match="새 초안"):
        adapter.execute(repo, {"plan": plan}, good_runner(calls))
    assert not calls


@pytest.mark.parametrize("cached", [False, True])
def test_release_libraries_ignore_import_path_and_cached_workspace_modules(repo, tmp_path, monkeypatch, cached):
    files, _, base = plans(repo)
    shadow = tmp_path / "shadow"
    sentinel = tmp_path / "workspace-code-executed"
    code = "from pathlib import Path\nPath(%r).write_text('executed')\nraise RuntimeError('WORKSPACE_SECRET')\n" % str(sentinel)
    for name in ("dbops_target_exclusions", "dbops_discovery_settings"):
        put(shadow, name + ".py", code)
        put(repo, "scripts/lib/" + name + ".py", code)
        if cached:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
        else:
            monkeypatch.delitem(sys.modules, name, raising=False)
    put(repo, "scripts/lib/dbops_scrape_publication.py", code)
    monkeypatch.setattr(sys, "path", [str(shadow)] + [value for value in sys.path if "scripts/lib" not in value.replace("\\", "/")])
    before = list(sys.path)
    plan = adapter.attach(repo, {"operation": "exclude", "selector": ENTRY}, files, base)
    assert plan["live_supported"]
    save(repo, files)
    calls = []
    assert adapter.execute(repo, {"plan": plan}, good_runner(calls))["status"] == "verified"
    lib = adapter._library(repo)
    assert Path(lib.__file__).resolve() == ROOT / adapter.LIBRARY
    assert Path(lib.discovery.__file__).resolve() == ROOT / "scripts/lib/dbops_discovery_settings.py"
    assert Path(lib.exclusions.__file__).resolve() == ROOT / "scripts/lib/dbops_target_exclusions.py"
    assert lib._configuration(repo)["cluster"] == "demo"
    overlay = {"schema": lib.DISCOVERY_SCHEMA, "installation": lib._configuration(repo),
               "auto_discovery": {"enabled_engines": [], "accounts": [], "excluded_identifiers": []}}
    put(repo, lib.DISCOVERY_PATH, json.dumps(overlay))
    assert lib._discovery(repo) == overlay["auto_discovery"]
    assert sys.path == before and not sentinel.exists()
    assert len(calls) == 1


@pytest.mark.parametrize("action", ["attach", "execute", "publish_current"])
@pytest.mark.parametrize("failure", [ImportError, SyntaxError, RuntimeError])
def test_library_load_failure_is_explicit_and_never_runs_command(repo, monkeypatch, action, failure):
    files, _, plan = plans(repo)
    save(repo, files)
    original = adapter.importlib.util.spec_from_file_location
    def unavailable(name, path):
        if Path(path).name == "dbops_discovery_settings.py":
            raise failure("TOOL_LOAD_SECRET")
        return original(name, path)
    monkeypatch.setattr(adapter.importlib.util, "spec_from_file_location", unavailable)
    before = list(sys.path)
    calls = []
    with pytest.raises(ConsoleError, match="도구 로드") as error:
        if action == "attach":
            adapter.attach(repo, {"operation": "exclude", "selector": ENTRY}, files, plan)
        elif action == "execute":
            adapter.execute(repo, {"plan": plan}, good_runner(calls))
        else:
            adapter.publish_current(repo, good_runner(calls), VERSION)
    assert error.value.code == "scrape_tool_load_failed" and error.value.status == 503
    assert "SECRET" not in str(error.value) and not calls and sys.path == before
