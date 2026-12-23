"""No AWS calls: the central workspace assembled from a release and the wizard's installation."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time

import pytest
import yaml

UNIFIED = Path(__file__).parents[1]
ROOT = UNIFIED.parent
# Result record returned by the fake command runners below; nothing is executed.
FakeRunResult = subprocess.CompletedProcess


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lib = _load("central_workspace_tested", UNIFIED / "central_workspace.py")
launcher = _load("unified_launcher_for_workspace", UNIFIED / "run.py")

ACCOUNT = "1111" "2222" "3333"      # made up; in pieces so that no account-shaped literal sits in the source
RECORD = {"project_name": "fixture-mon", "aws_region": "ap-northeast-2", "aws_account_id": ACCOUNT,
          "cluster_name": "fixture-mon-eks", "backend": "eks"}
CONFIG = {"project_name": "fixture-mon", "aws_region": "ap-northeast-2", "aws_account_id": ACCOUNT,
          "eks": {"cluster_name": "fixture-mon-eks"}, "backend": {"type": "eks"},
          "databases": {"aurora_mysql": [{"name": "fixture-mysql"}]}}
INSTALLER_CONFIG = ("tiers:\n  realtime:\n    interval: 10\ndeployment:\n  namespace: \"db-monitoring\"\n")
ROOT_CONFIG = ("tiers:\n  realtime:\n    interval: 10\n\n# ------\n# banner of another section\n# ------\n"
               "# per engine note\nengine_tiers: {}\n\n# daily note\ndaily:\n  enabled: false\n  time: 03:00\n"
               "deployment:\n  namespace: \"observability\"\n")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def release(tmp_path):
    """The smallest release tree with both the root and the installer side."""
    root = tmp_path / "release"
    write(root / "scripts/central-sync.sh", "#!/bin/bash\necho root-publish\n")
    write(root / "scripts/cloudwatch-scope.py", "print(\"central-cloudwatch-scope\")\n")
    write(root / "installer/scripts/lib/dbops_cloudwatch_scope.py", "")
    write(root / "scripts/lib/dbops_manual/__init__.py", "")
    write(root / "custom-metrics/monitoring-config.yaml", ROOT_CONFIG)
    write(root / "custom-metrics/mysql/realtime.yaml", "root: tier\n")
    write(root / "custom-metrics/root-only.yaml", "root: only\n")
    write(root / "ai-agent/config/ai-trigger-rules.yaml", "version: 1\n")
    write(root / "ai-agent/console/web/dist/index.html", "<html></html>")
    write(root / "central-console/config/activity-policies.json", "{}")
    write(root / "config/management.example.yaml", "example: true\n")
    write(root / "unified-console/run.py", "")
    write(root / "installer/deploy.sh", "#!/bin/bash\necho installer-deploy\n")
    write(root / "installer/scripts/central-sync.sh", "#!/bin/bash\necho installer-publish\n")
    write(root / "installer/scripts/cloudwatch-scope.py", "print(\"installer-cloudwatch-scope\")\n")
    write(root / "installer/custom-metrics/monitoring-config.yaml", INSTALLER_CONFIG)
    write(root / "installer/custom-metrics/mysql/realtime.yaml", "installer: tier\n")
    write(root / "installer/auto-discovery/discovery.sh", "#!/bin/bash\n")
    write(root / "installer/console/server.py", "")
    # the wizard's own first-screen configuration is what an unbound workspace shows
    for relative in ("installer/console/lib/configgen.py", "installer/config.example.yaml"):
        write(root / relative, (ROOT / relative).read_text(encoding="utf-8"))
    (root / "installer/.generated").mkdir()
    return root


def installation(folder, *, applied=None, config=CONFIG, record=RECORD):
    folder.mkdir(parents=True, exist_ok=True)
    if record is not None:
        write(folder / "deployed.json", json.dumps(record))
    if config is not None:
        write(folder / "config.yaml", yaml.safe_dump(config))
    if applied is not None:
        write(folder / "applied-config.json", json.dumps({"config": applied}))
    return folder


def test_workspace_takes_deploy_sources_from_the_installer_and_tooling_from_the_release(release, tmp_path):
    workspace = tmp_path / "central-source"
    report = lib.refresh(release, workspace)
    assert report["created"] and report["moved_aside"] is None and not report["conflicts"]
    assert "installer-deploy" in (workspace / "deploy.sh").read_text()
    assert (workspace / "custom-metrics/mysql/realtime.yaml").read_text() == "installer: tier\n"
    assert not (workspace / "custom-metrics/root-only.yaml").exists()      # the installer's directory replaces the root's
    assert "root-publish" in (workspace / "scripts/central-sync.sh").read_text()
    assert "central-cloudwatch-scope" in (workspace / "scripts/cloudwatch-scope.py").read_text()
    assert (workspace / "installer/scripts/lib/dbops_cloudwatch_scope.py").is_file()
    assert "installer-cloudwatch-scope" not in (workspace / "scripts/cloudwatch-scope.py").read_text()
    assert "installer-cloudwatch-scope" in (workspace / "installer/scripts/cloudwatch-scope.py").read_text()
    assert (workspace / "auto-discovery/discovery.sh").is_file()
    assert (workspace / "ai-agent/config/ai-trigger-rules.yaml").is_file()
    assert (workspace / "management.yaml").read_text() == "example: true\n"
    for absent in ("unified-console", "ai-agent/console/web"):
        assert not (workspace / absent).exists(), absent
    assert sorted(path.relative_to(workspace / "installer").as_posix() for path in (workspace / "installer").rglob("*") if path.is_file()) == ["scripts/cloudwatch-scope.py", "scripts/lib/dbops_cloudwatch_scope.py"]
    assert not any(path.is_symlink() for path in workspace.rglob("*"))
    merged = yaml.safe_load((workspace / "custom-metrics/monitoring-config.yaml").read_text())
    assert merged["deployment"]["namespace"] == "db-monitoring"         # the installer's value wins
    assert merged["engine_tiers"] == {} and merged["daily"]["enabled"] is False
    text = (workspace / "custom-metrics/monitoring-config.yaml").read_text()
    assert "# per engine note" in text and "banner of another section" not in text


@pytest.mark.parametrize("relative", ["scripts/cloudwatch-scope.py", "installer/scripts/cloudwatch-scope.py",
                                      "installer/scripts/lib/dbops_cloudwatch_scope.py"])
def test_workspace_refuses_missing_cloudwatch_runtime(release, tmp_path, relative):
    (release / relative).unlink()
    with pytest.raises(RuntimeError, match="missing:.*" + relative):
        lib.refresh(release, tmp_path / "workspace")
    assert not (tmp_path / "workspace" / lib.MARKER).exists()


def test_refresh_keeps_what_the_console_changed_and_updates_the_rest(release, tmp_path):
    workspace = tmp_path / "central-source"
    lib.refresh(release, workspace)
    write(workspace / "custom-metrics/mysql/realtime.yaml", "saved by the console\n")
    write(workspace / "custom-metrics/script-assignments.yaml", "version: 1\n")       # a file only the console creates
    # next release: one file both sides changed, one only the release changed, one removed
    write(release / "installer/custom-metrics/mysql/realtime.yaml", "installer: tier v2\n")
    write(release / "scripts/central-sync.sh", "#!/bin/bash\necho root-publish-v2\n")
    (release / "installer/auto-discovery/discovery.sh").unlink()
    report = lib.refresh(release, workspace)
    assert (workspace / "custom-metrics/mysql/realtime.yaml").read_text() == "saved by the console\n"
    assert report["conflicts"] == ["custom-metrics/mysql/realtime.yaml"]
    assert "root-publish-v2" in (workspace / "scripts/central-sync.sh").read_text()
    assert not (workspace / "auto-discovery/discovery.sh").exists()
    assert (workspace / "custom-metrics/script-assignments.yaml").read_text() == "version: 1\n"
    assert (report["updated"], report["removed"]) == (1, 1)
    # the same release again: nothing to do, the conflict stays on record
    again = lib.refresh(release, workspace)
    assert (again["added"], again["updated"], again["removed"]) == (0, 0, 0)
    assert again["conflicts"] == ["custom-metrics/mysql/realtime.yaml"]
    assert json.loads((workspace / lib.MARKER).read_text())["layout"] == lib.LAYOUT


def test_a_workspace_of_the_previous_layout_is_moved_aside_with_its_saved_files(release, tmp_path):
    workspace = tmp_path / "central-source"
    write(workspace / "custom-metrics/monitoring-config.yaml", "interval: 42\n")
    write(workspace / "installer/deploy.sh", "old whole-release copy\n")
    report = lib.refresh(release, workspace, clock=lambda: time.gmtime(0))
    aside = tmp_path / ("central-source.pre-installer-" + time.strftime("%Y%m%d%H%M%S", time.gmtime(0)))
    assert report["moved_aside"] == str(aside)
    assert (aside / "custom-metrics/monitoring-config.yaml").read_text() == "interval: 42\n"
    assert "installer-deploy" in (workspace / "deploy.sh").read_text()
    assert lib.refresh(release, workspace)["moved_aside"] is None


def test_the_release_itself_is_never_used_as_the_workspace(release, tmp_path):
    for workspace in (release, release / "central-source", tmp_path):
        with pytest.raises(RuntimeError, match="outside the release"):
            lib.refresh(release, workspace)
    assert (release / "installer/deploy.sh").is_file()
    assert not list(tmp_path.glob("*.pre-installer-*"))


def test_release_without_the_central_contract_is_refused(release, tmp_path):
    (release / "scripts/central-sync.sh").unlink()
    with pytest.raises(RuntimeError, match="scripts/central-sync.sh"):
        lib.refresh(release, tmp_path / "central-source")


def test_no_deployment_yet_binds_nothing_and_writes_an_empty_configuration(tmp_path):
    # the real checkout provides the wizard's first-screen configuration
    workspace = tmp_path / "central-source"
    workspace.mkdir()
    binding = lib.bind(ROOT, workspace, tmp_path / "installer-data")
    assert binding == {"schema": "dbops.central.binding/v1", "managed_by": "installer-console",
                       "namespace": "db-monitoring", "bound": False}
    config = yaml.safe_load((workspace / "config.yaml").read_text())
    assert not any(config["databases"].values())
    assert json.loads((workspace / lib.BINDING_REL).read_text())["bound"] is False


def test_binding_follows_the_installer_record(release, tmp_path):
    workspace = tmp_path / "central-source"
    workspace.mkdir()
    data = installation(tmp_path / "installer-data")
    binding = lib.bind(release, workspace, data)
    assert binding["bound"] and binding["cluster"] == "fixture-mon-eks" and binding["config_source"] == "saved"
    assert binding["central_targets"] is True
    assert json.loads((workspace / lib.BINDING_REL).read_text())["central_targets"] is True
    assert yaml.safe_load((workspace / "config.yaml").read_text())["databases"]["aurora_mysql"][0]["name"] == "fixture-mysql"
    stamp = json.loads((workspace / lib.BINDING_REL).read_text())["synced_at"]
    lib.bind(release, workspace, data, clock=lambda: time.gmtime(0))
    assert json.loads((workspace / lib.BINDING_REL).read_text())["synced_at"] == stamp   # unchanged record is not rewritten
    # the verified applied configuration wins over the last generated file
    applied = {**CONFIG, "databases": {"aurora_mysql": [{"name": "applied-mysql"}]}}
    installation(data, applied=applied)
    assert lib.bind(release, workspace, data)["config_source"] == "applied"
    assert yaml.safe_load((workspace / "config.yaml").read_text())["databases"]["aurora_mysql"][0]["name"] == "applied-mysql"
    # a configuration of another deployment is never taken
    other = installation(tmp_path / "other", config={**CONFIG, "project_name": "someone-else"})
    assert lib.installation(other) is None
    assert lib.installation(installation(tmp_path / "bad", record={**RECORD, "cluster_name": "bad name"})) is None


def test_managed_backend_binding_reads_the_workspace_id(tmp_path):
    record, config = {**RECORD, "backend": "managed"}, {**CONFIG, "backend": {"type": "managed"}}
    data = installation(tmp_path / "installer-data", record=record, config=config)
    generated = tmp_path / "generated"
    write(generated / "amp-workspace-id", "ws-0123abcd-4567-89ab-cdef-0123456789ab\n")
    assert lib.installation(data, generated)["amp_workspace_id"] == "ws-0123abcd-4567-89ab-cdef-0123456789ab"
    write(generated / "amp-workspace-id", "not an id\n")
    assert lib.installation(data, generated)["amp_workspace_id"] is None


BOUND = {"bound": True, "cluster": "fixture-mon-eks", "region": "ap-northeast-2", "backend": "eks",
         "amp_workspace_id": None}


def test_connection_is_derived_from_the_installation_when_the_stack_names_no_source():
    found = lib.connection(BOUND, [])
    assert found["source"] == "installation"
    assert found["options"] == [
        "--enable-live", "--health-region", "ap-northeast-2", "--health-cluster-name", "fixture-mon-eks",
        "--health-prometheus-namespace", "db-monitoring", "--health-prometheus-service", "prometheus-server",
        "--health-prometheus-port", "80", "--health-prometheus-local-port", str(lib.DERIVED_LOCAL_PORT),
        "--health-prometheus-single-cluster"]
    assert found["forward"] == {"cluster": "fixture-mon-eks", "region": "ap-northeast-2", "namespace": "db-monitoring",
                                "service": "prometheus-server", "service_port": 80,
                                "local_port": lib.DERIVED_LOCAL_PORT}
    assert lib.forward_command(found["forward"], Path("/state/kube")) == [
        "kubectl", "--kubeconfig=" + str(Path("/state/kube")), "--namespace=db-monitoring", "port-forward", "--address=127.0.0.1",
        "service/prometheus-server", f"{lib.DERIVED_LOCAL_PORT}:80"]


def test_connection_keeps_operator_choices():
    # an explicit read source is used unchanged
    explicit = ["--enable-live", "--health-region", "us-east-1", "--health-workspace-id", "ws-1", "--health-cluster-name", "x"]
    assert lib.connection(BOUND, explicit) == {"options": explicit, "source": "stack", "forward": None,
                                               "cluster": None, "region": None,
                                               "reason": "스택 파라미터로 지정한 연결을 사용합니다."}
    # options that are not about the read source are added to the derived connection
    found = lib.connection(BOUND, ["--enable-live-writes"])
    assert found["source"] == "installation" and found["options"][-1] == "--enable-live-writes"
    assert found["options"][0] == "--enable-live"
    # a stack-managed forward to the same Prometheus is reused instead of starting a second one
    stack = {"cluster": "fixture-mon-eks", "namespace": "db-monitoring", "service": "prometheus-server",
             "service_port": 80, "local_port": 19090}
    found = lib.connection(BOUND, [], stack)
    assert found["forward"] is None and "19090" in found["options"]
    assert lib.connection(BOUND, [], {**stack, "cluster": "another"})["forward"] is not None


def test_connection_without_a_usable_source_starts_central_without_live_options():
    assert lib.connection({"bound": False}, ["--enable-live-writes"])["options"] == []
    managed = {**BOUND, "backend": "managed"}
    assert lib.connection(managed, [])["options"] == [] and lib.connection(managed, [])["source"] == "none"
    found = lib.connection({**managed, "amp_workspace_id": "ws-0123abcd"}, [])
    assert found["options"] == ["--enable-live", "--health-region", "ap-northeast-2", "--health-cluster-name",
                                "fixture-mon-eks", "--health-workspace-id", "ws-0123abcd"]
    assert found["forward"] is None


def test_kubeconfig_command_refuses_unsafe_names(tmp_path):
    assert lib.kubeconfig_command("fixture-mon-eks", "ap-northeast-2", tmp_path / "k")[:3] == ["aws", "eks", "update-kubeconfig"]
    with pytest.raises(ValueError):
        lib.kubeconfig_command("bad name; rm", "ap-northeast-2", tmp_path / "k")


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def binding_for(tmp_path, release, run, explicit=(), clock=None):
    workspace = tmp_path / "central-source"
    lib.refresh(release, workspace)
    state = tmp_path / "state"
    state.mkdir()
    return launcher.CentralBinding(lib, workspace, state, list(explicit), None, {"PATH": "/usr/bin"}, run=run,
                                   clock=clock or Clock())


def test_launcher_connects_once_the_cluster_is_reachable(release, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "ROOT", release)
    monkeypatch.setattr(lib, "ensure_kube_pin", lambda workspace, kubeconfig, cluster, region: (workspace / ".dbops-state/kube-pin.env", ""), raising=False)
    calls, outcome = [], {"code": 1}

    def run(command, **kwargs):
        calls.append(command)
        if outcome["code"] == 0:
            Path(command[command.index("--kubeconfig") + 1]).write_text("kubeconfig")
        return FakeRunResult(command, outcome["code"], "", "cluster not found")

    clock = Clock()
    central = binding_for(tmp_path, release, run, clock=clock)
    # nothing deployed: central runs without live options and nothing is asked of AWS
    plan = central.decide()
    assert plan["source"] == "none" and plan["forward"] is None and "--enable-live" not in plan["options"] and not calls
    assert not central.changed()
    # the wizard starts a deployment; the cluster does not exist yet
    installation(tmp_path / "state/installer")
    assert central.changed()
    plan = central.decide()
    assert plan["source"] == "none" and "--enable-live" not in plan["options"] and "cluster not found" in plan["reason"]
    assert calls[-1][:6] == ["aws", "eks", "update-kubeconfig", "--name", "fixture-mon-eks", "--region"]
    assert not central.changed()
    clock.now += launcher.CONNECTION_RETRY_SECONDS            # the retry is due
    assert central.changed()
    outcome["code"] = 0
    plan = central.decide()
    assert plan["source"] == "installation" and "--health-cluster-name" in plan["options"]
    assert plan["forward"][0] == "kubectl" and plan["forward"][1] == "--kubeconfig=" + plan["kubeconfig"]
    assert (tmp_path / "state/central-kube/ap-northeast-2--fixture-mon-eks").is_file()
    env = launcher.central_environment({"PATH": "/usr/bin"}, plan)
    assert env["KUBECONFIG"] == plan["kubeconfig"] and env["DBOPS_CENTRAL_CONNECTION_SOURCE"] == "installation"
    assert not central.changed()
    # the workspace now carries the installation's configuration
    assert json.loads((tmp_path / "central-source" / lib.BINDING_REL).read_text())["cluster"] == "fixture-mon-eks"
    # cleanup in the wizard removes the record: back to no connection
    (tmp_path / "state/installer/deployed.json").unlink()
    assert central.changed()
    assert "--enable-live" not in central.decide()["options"]


def test_launcher_uses_the_stack_connection_unchanged(release, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "ROOT", release)
    explicit = ["--enable-live", "--health-region", "us-east-1", "--health-workspace-id", "ws-1", "--health-cluster-name", "x"]
    central = binding_for(tmp_path, release, lambda *a, **k: pytest.fail("no AWS call for a stack connection"), explicit)
    installation(tmp_path / "state/installer")
    plan = central.decide()
    assert plan["options"][:len(explicit)] == explicit and "--action-report-dir" in plan["options"] and plan["source"] == "stack" and plan["kubeconfig"] is None


def test_forward_is_restarted_after_it_ends_but_not_in_a_tight_loop(tmp_path):
    started, clock = [], Clock()

    class Child:
        def __init__(self):
            self.code = None
            self.pid = 0

        def poll(self):
            return self.code

    def popen(command, **kwargs):
        started.append(Child())
        return started[-1]

    forward = launcher.Forward({}, tmp_path / "forward.log", popen=popen, clock=clock)
    forward.tick()
    assert not started                                    # nothing wanted
    forward.want(["kubectl", "port-forward"])
    forward.tick()
    forward.tick()
    assert len(started) == 1
    started[0].code = 1                                   # the forward ended (cluster not ready)
    forward.tick()
    assert len(started) == 1                              # not before the pause
    clock.now += launcher.FORWARD_RESTART_SECONDS
    forward.tick()
    assert len(started) == 2
    started[1].code = 0
    forward.stop()


def test_process_inputs_ignore_text_only_changes():
    plan = {"options": ["--enable-live"], "forward": ["kubectl"], "kubeconfig": "/k", "source": "installation", "reason": "a"}
    assert launcher.process_inputs(plan) == launcher.process_inputs({**plan, "reason": "b"})
    assert launcher.process_inputs(plan) != launcher.process_inputs({**plan, "options": []})
    assert launcher.process_inputs(plan) != launcher.process_inputs({**plan, "pin_rejected": True})
    assert launcher.process_inputs(plan) != launcher.process_inputs({**plan, "pin": "/workspace/pin.env"})


def test_reconcile_restarts_for_pin_rejection_and_recovery(monkeypatch):
    base = {"options": [], "forward": None, "kubeconfig": None, "source": "none", "reason": "offline"}
    refused = {**base, "pin_rejected": True, "reason": "pin validation failed"}
    recovered = {**base, "kubeconfig": "/workspace/kube", "pin": "/workspace/pin.env"}
    class Binding:
        def __init__(self):
            self.pending = [refused, recovered]
        def changed(self): return True
        def decide(self): return self.pending.pop(0)
    class Forward:
        def want(self, command): pass
    stops, starts = [], []
    monkeypatch.setattr(launcher, "stop_child", lambda child: stops.append(child))
    children = [object()]
    def start(plan):
        starts.append(plan)
        return object()
    binding = Binding()
    plan, down = launcher.reconcile_central(binding, base, False, children, 0, start, Forward())
    assert not down and plan == refused and starts == [refused] and len(stops) == 1
    plan, down = launcher.reconcile_central(binding, plan, down, children, 0, start, Forward())
    assert not down and plan == recovered and starts == [refused, recovered] and len(stops) == 2


@pytest.mark.parametrize("binding", [{"bound": False}, {**BOUND, "backend": "managed"}])
def test_independent_approval_is_preserved_without_a_live_source(binding):
    result = lib.connection(binding, ["--enable-live-writes", "--require-independent-approval"])
    assert result["source"] == "none"
    assert result["options"] == ["--require-independent-approval"]


OVERLAY = "central-console/config/discovery-overrides.json"


def test_console_owned_discovery_overlay_is_not_taken_from_the_release_and_survives_refresh(release, tmp_path):
    assert OVERLAY in lib.LOCAL_FILES
    write(release / OVERLAY, '{"seed": "release"}\n')
    workspace = tmp_path / "central-source"
    lib.refresh(release, workspace)
    assert not (workspace / OVERLAY).exists()
    assert (workspace / "central-console/config/activity-policies.json").is_file()      # the rest of that folder still comes from the release
    recorded = json.loads((workspace / lib.MARKER).read_text())["release"]
    assert OVERLAY not in recorded and "central-console/config/activity-policies.json" in recorded
    # the console saves its overlay; a changed release copy and the next refresh leave it alone
    write(workspace / OVERLAY, '{"saved": "by the console"}\n')
    saved = (workspace / OVERLAY).read_bytes()
    write(release / OVERLAY, '{"seed": "release v2"}\n')
    write(release / "central-console/config/activity-policies.json", '{"version": 2}')
    report = lib.refresh(release, workspace)
    assert (workspace / OVERLAY).read_bytes() == saved
    assert (report["added"], report["updated"], report["removed"]) == (0, 1, 0)
    assert OVERLAY not in report["kept"] and not report["conflicts"]
    assert OVERLAY not in json.loads((workspace / lib.MARKER).read_text())["release"]
    assert (workspace / "central-console/config/activity-policies.json").read_text() == '{"version": 2}'


@pytest.mark.parametrize("local", sorted(lib.LOCAL_FILES - {lib.MARKER}))
def test_a_local_file_an_older_marker_recorded_is_kept_but_a_dropped_release_file_is_still_removed(release, tmp_path, local):
    write(release / "ai-agent/config/dropped.yaml", "from an older release\n")
    workspace = tmp_path / "central-source"
    lib.refresh(release, workspace)
    assert (workspace / "ai-agent/config/dropped.yaml").is_file()
    (release / "ai-agent/config/dropped.yaml").unlink()
    write(workspace / local, "owned by this workspace\n")
    older = json.loads((workspace / lib.MARKER).read_text())
    older["release"][local] = lib.sha256((workspace / local).read_bytes())     # a marker written before the file became local
    write(workspace / lib.MARKER, json.dumps(older))
    report = lib.refresh(release, workspace)
    assert (workspace / local).read_text() == "owned by this workspace\n"
    assert (report["added"], report["updated"], report["removed"]) == (0, 0, 1)    # only the file the release dropped
    assert not (workspace / "ai-agent/config/dropped.yaml").exists()
    recorded = json.loads((workspace / lib.MARKER).read_text())["release"]
    assert local not in recorded and "ai-agent/config/dropped.yaml" not in recorded


CA = b"-----BEGIN CERTIFICATE-----\nOFFLINE-CA\n-----END CERTIFICATE-----\n"
SERVER = "https://fixture-cluster.invalid"


def update_kubeconfig_stand_in(cluster, calls):
    """Writes what `aws eks update-kubeconfig --alias` writes (one cluster, one user, one context); no CLI runs."""
    def run(command, **kwargs):
        calls.append(command)
        assert command[:3] == ["aws", "eks", "update-kubeconfig"]

        def option(name):
            return command[command.index(name) + 1]
        arn = f"arn:aws:eks:{option('--region')}:{ACCOUNT}:cluster/{option('--name')}"
        document = {"apiVersion": "v1", "kind": "Config", "current-context": option("--alias"),
                    "clusters": [{"name": arn, "cluster": {"server": cluster["server"],
                                                           "certificate-authority-data": base64.b64encode(cluster["ca"]).decode()}}],
                    "contexts": [{"name": option("--alias"), "context": {"cluster": arn, "user": arn}}],
                    "users": [{"name": arn, "user": {"exec": {"command": "offline-not-executed"}}}]}
        write(Path(option("--kubeconfig")), yaml.safe_dump(document))
        return FakeRunResult(command, 0, "", "")
    return run


def test_launcher_pins_the_kubeconfig_it_created_through_the_real_workspace_helper(release, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "ROOT", release)           # no ensure_kube_pin replacement: run.py calls the real helper
    cluster, calls, clock = {"server": SERVER, "ca": CA}, [], Clock()
    central = binding_for(tmp_path, release, update_kubeconfig_stand_in(cluster, calls), clock=clock)
    installation(tmp_path / "state/installer")
    pin_path = tmp_path / "central-source/.dbops-state/kube-pin.env"
    expected = ("KUBE_CONTEXT=fixture-mon-eks\nKUBE_SERVER=" + SERVER + "\nKUBE_CA_SHA256=" + hashlib.sha256(CA).hexdigest() + "\n").encode()
    plan = central.decide()
    assert plan["source"] == "installation" and "pin_rejected" not in plan and len(calls) == 1
    assert plan["kubeconfig"] == str(tmp_path / "state/central-kube/ap-northeast-2--fixture-mon-eks")
    assert plan["pin"] == str(pin_path) and pin_path.read_bytes() == expected
    assert plan["forward"][1] == "--kubeconfig=" + plan["kubeconfig"]
    env = launcher.central_environment({"KUBECONFIG": "operator", "DBOPS_KUBE_PIN_FILE": "ambient"}, plan)
    assert env["KUBECONFIG"] == plan["kubeconfig"] and env["DBOPS_KUBE_PIN_FILE"] == plan["pin"]
    assert "DBOPS_KUBE_PIN_REJECTED" not in env
    # the cluster name is re-created with another endpoint: the old pin is never replaced and central gets no kubeconfig
    cluster.update(server="https://other-cluster.invalid", ca=CA + b"different")
    stale = time.time() - 700                                 # the console-owned kubeconfig is older than ten minutes
    os.utime(plan["kubeconfig"], (stale, stale))
    rejected = central.decide()
    assert len(calls) == 2
    assert rejected["pin_rejected"] is True and rejected["kubeconfig"] is None and "pin" not in rejected
    assert rejected["source"] == "none" and rejected["forward"] is None and "--enable-live" not in rejected["options"]
    assert "클러스터 고정(pin) 검증 실패: kube_pin_conflict" in rejected["reason"]
    assert pin_path.read_bytes() == expected
    env = launcher.central_environment({"KUBECONFIG": "operator", "DBOPS_KUBE_PIN_FILE": "ambient"}, rejected)
    assert env["KUBECONFIG"] == env["DBOPS_KUBE_PIN_FILE"] == "/dev/null/dbops-kube-pin-rejected"
    assert env["DBOPS_KUBE_PIN_REJECTED"] == "1"
    # the original endpoint comes back: the next retry pins again without any repair of the pin file
    cluster.update(server=SERVER, ca=CA)
    os.utime(tmp_path / "state/central-kube/ap-northeast-2--fixture-mon-eks", (stale, stale))
    assert not central.changed()
    clock.now += launcher.CONNECTION_RETRY_SECONDS
    assert central.changed()
    recovered = central.decide()
    assert recovered["source"] == "installation" and recovered["pin"] == str(pin_path) and "pin_rejected" not in recovered
    assert pin_path.read_bytes() == expected and len(calls) == 3


DAILY_KMS = "arn:aws:kms:ap-northeast-2:%s:key/0123abcd-4567-89ab-cdef-0123456789ab" % ACCOUNT


def daily_record(**changes):
    """An installer daily collector record of the RECORD installation (design section 2 contract)."""
    doc = {"schema": "dbops.daily-reporting.binding/v1", "project": "fixture-mon", "region": "ap-northeast-2",
           "account_id": ACCOUNT, "cluster": "fixture-mon-eks", "namespace": "db-monitoring", "enabled": True,
           "image": "%s.dkr.ecr.ap-northeast-2.amazonaws.com/fixture-mon/daily-reporting@sha256:%s" % (ACCOUNT, "b" * 64),
           "role_arn": "arn:aws:iam::%s:role/fixture-mon-daily-reporting-role" % ACCOUNT,
           "storage": {"bucket": "fixture-mon-daily-%s-ap-northeast-2" % ACCOUNT, "prefix": "daily-reporting",
                       "kms_key_arn": DAILY_KMS},
           "default_topic_arn": "arn:aws:sns:ap-northeast-2:%s:fixture-mon-daily-report" % ACCOUNT,
           "topic_name_prefix": "fixture-mon-daily-", "secret_name_prefixes": ["db-monitoring/"], "secret_arns": [],
           "deployment": "ai-daily-reporting", "configmap": "ai-daily-reporting-config",
           "written_at": "2026-12-06T12:00:00Z"}
    doc.update(changes)
    return doc


@pytest.fixture
def daily(release, tmp_path):
    """A bound installation whose wizard left a daily collector record next to its other generated files."""
    write(release / lib.DAILY_RULES_REL, (ROOT / lib.DAILY_RULES_REL).read_text(encoding="utf-8"))
    workspace = tmp_path / "central-source"
    workspace.mkdir()
    data = installation(tmp_path / "installer-data")
    generated = release / "installer/.generated"
    source = generated / lib.DAILY_BINDING_NAME
    write(source, json.dumps(daily_record(), indent=2))
    return {"release": release, "workspace": workspace, "data": data, "generated": generated, "source": source,
            "copy": workspace / lib.DAILY_BINDING_REL}


def test_the_daily_record_is_copied_for_the_bound_installation_with_owner_only_access(daily):
    without = lib.bind(daily["release"], daily["workspace"], daily["data"])
    assert not daily["copy"].exists()                       # no generated folder given: nothing to copy
    binding = lib.bind(daily["release"], daily["workspace"], daily["data"], daily["generated"])
    assert binding == without                               # the central binding record does not change shape
    assert daily["copy"].read_bytes() == daily["source"].read_bytes()
    if os.name != "nt":
        assert daily["copy"].stat().st_mode & 0o777 == 0o600
        assert daily["copy"].parent.stat().st_mode & 0o777 == 0o700
    before = daily["copy"].stat().st_mtime_ns
    lib.bind(daily["release"], daily["workspace"], daily["data"], daily["generated"])
    assert daily["copy"].stat().st_mtime_ns == before       # an unchanged record is not rewritten
    assert not [path.name for path in daily["copy"].parent.iterdir() if path.name.startswith(".daily-binding-")]
    # the wizard rewrites the record (for example the image was rebuilt): the copy follows
    write(daily["source"], json.dumps(daily_record(image=daily_record()["image"].replace("b" * 64, "c" * 64))))
    lib.bind(daily["release"], daily["workspace"], daily["data"], daily["generated"])
    assert json.loads(daily["copy"].read_text())["image"].endswith("c" * 64)


@pytest.mark.parametrize("raw", [
    json.dumps(daily_record(project="someone-else")),
    json.dumps(daily_record(account_id="4444" "5555" "6666")),
    json.dumps(daily_record(region="us-west-2")),
    json.dumps(daily_record(cluster="other-eks")),
    json.dumps(daily_record(namespace="observability")),
    json.dumps(daily_record(storage={**daily_record()["storage"], "prefix": "daily-reporting/"})),
    json.dumps(daily_record(topic_name_prefix="dbops-daily-")),
    json.dumps(daily_record(enabled="yes")),
    json.dumps({**daily_record(), "extra": 1}),
    json.dumps(daily_record())[:-1],
    json.dumps(daily_record())[:-1] + ', "enabled": false}',
    "",
], ids=["project", "account", "region", "cluster", "namespace", "prefix-slash", "topic-prefix", "enabled-type",
        "extra-key", "truncated", "duplicate-key", "empty"])
def test_a_record_of_another_installation_or_a_malformed_one_removes_the_copy(daily, raw):
    lib.bind(daily["release"], daily["workspace"], daily["data"], daily["generated"])
    assert daily["copy"].is_file()
    write(daily["source"], raw)
    lib.bind(daily["release"], daily["workspace"], daily["data"], daily["generated"])
    assert not daily["copy"].exists()
    assert lib.sync_daily_binding(daily["release"], daily["workspace"], daily["generated"],
                                  lib.installation(daily["data"])).startswith("daily_binding_")


def test_the_copy_goes_away_with_the_record_the_installation_or_the_rules(daily):
    args = (daily["release"], daily["workspace"], daily["data"], daily["generated"])
    lib.bind(*args)
    daily["source"].unlink()                                # the add-on was cleaned up
    lib.bind(*args)
    assert not daily["copy"].exists()
    write(daily["source"], json.dumps(daily_record()))
    lib.bind(*args)
    assert daily["copy"].is_file()
    (daily["data"] / "deployed.json").unlink()              # the installation itself was removed
    lib.bind(*args)
    assert not daily["copy"].exists()
    installation(daily["data"])
    lib.bind(*args)
    assert daily["copy"].is_file()
    (daily["release"] / lib.DAILY_RULES_REL).unlink()        # a release without the shared rules copies nothing
    lib.bind(*args)
    assert not daily["copy"].exists()
    assert lib.sync_daily_binding(daily["release"], daily["workspace"], daily["generated"],
                                  lib.installation(daily["data"])) == "daily_binding_rules_missing"


def test_an_oversized_or_linked_record_is_not_copied(daily, tmp_path):
    args = (daily["release"], daily["workspace"], daily["data"], daily["generated"])
    lib.bind(*args)
    write(daily["source"], json.dumps(daily_record()) + " " * (64 * 1024))
    lib.bind(*args)
    assert not daily["copy"].exists()
    elsewhere = tmp_path / "elsewhere.json"
    write(elsewhere, json.dumps(daily_record()))
    daily["source"].unlink()
    try:
        daily["source"].symlink_to(elsewhere)
    except OSError:
        pytest.skip("symbolic links are not available here")
    lib.bind(*args)
    assert not daily["copy"].exists()


def test_a_state_folder_that_is_not_a_folder_is_left_alone(daily):
    write(daily["workspace"] / ".dbops-state", "not a folder\n")
    lib.bind(daily["release"], daily["workspace"], daily["data"], daily["generated"])
    assert (daily["workspace"] / ".dbops-state").read_text() == "not a folder\n"
    assert lib.sync_daily_binding(daily["release"], daily["workspace"], daily["generated"],
                                  lib.installation(daily["data"])) == "daily_binding_conflict"


def test_the_fingerprint_follows_the_daily_record(daily):
    first = lib.fingerprint(daily["data"], daily["generated"])
    write(daily["source"], json.dumps(daily_record(enabled=False), indent=4))
    assert lib.fingerprint(daily["data"], daily["generated"]) != first
    second = lib.fingerprint(daily["data"], daily["generated"])
    daily["source"].unlink()
    assert lib.fingerprint(daily["data"], daily["generated"]) != second


def test_the_launcher_carries_the_daily_record_of_its_release_into_the_workspace(daily, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "ROOT", daily["release"])
    central = binding_for(tmp_path, daily["release"],
                          lambda command, **kwargs: FakeRunResult(command, 1, "", "cluster not found"))
    installation(tmp_path / "state/installer")
    assert central.generated == daily["generated"]
    assert central.changed()
    central.decide()
    copy = tmp_path / "central-source" / lib.DAILY_BINDING_REL
    assert copy.read_bytes() == daily["source"].read_bytes()
    assert not central.changed()
    daily["source"].unlink()
    assert central.changed()
    central.decide()
    assert not copy.exists()
