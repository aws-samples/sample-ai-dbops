"""Offline installation-bound kube pin; no kube/AWS/DB client is called."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest
import yaml

UNIFIED = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("central_workspace_pin_tested", UNIFIED / "central_workspace.py")
lib = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lib)
ACCOUNT = "1111" "2222" "3333"


def installation(folder):
    folder.mkdir()
    config = {"project_name": "fixture-mon", "aws_region": "ap-northeast-2", "aws_account_id": ACCOUNT,
              "eks": {"cluster_name": "fixture-mon-eks"}, "backend": {"type": "eks"}}
    (folder / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    (folder / "deployed.json").write_text(json.dumps({"project_name": config["project_name"],
        "aws_region": config["aws_region"], "aws_account_id": ACCOUNT,
        "cluster_name": "fixture-mon-eks", "backend": "eks"}), encoding="utf-8")
    return folder

CA = b"-----BEGIN CERTIFICATE-----\nOFFLINE-CA\n-----END CERTIFICATE-----\n"
SERVER = "https://fixture-cluster.invalid"
FIXTURE_MERGED_USER_CREDENTIAL = "sensitive"


@pytest.fixture
def pinned(tmp_path):
    workspace = tmp_path / "central"
    workspace.mkdir()
    source = installation(tmp_path / "wizard")
    (workspace / "config.yaml").write_bytes((source / "config.yaml").read_bytes())
    bound = {"schema": "dbops.central.binding/v1", "managed_by": "installer-console",
             "namespace": "db-monitoring", "bound": True, "central_targets": True,
             "project": "fixture-mon", "region": "ap-northeast-2",
             "account_id": ACCOUNT, "cluster": "fixture-mon-eks", "backend": "eks",
             "config_source": "saved", "amp_workspace_id": None}
    path = workspace / lib.BINDING_REL
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(bound), encoding="utf-8")
    kube = tmp_path / "dedicated-kubeconfig"
    document = {
        "apiVersion": "v1", "kind": "Config", "current-context": bound["cluster"],
        "clusters": [{"name": f'arn:aws:eks:{bound["region"]}:{bound["account_id"]}:cluster/{bound["cluster"]}',
                      "cluster": {"server": SERVER, "certificate-authority-data": base64.b64encode(CA).decode()}}],
        "contexts": [{"name": bound["cluster"], "context": {"cluster": f'arn:aws:eks:{bound["region"]}:{bound["account_id"]}:cluster/{bound["cluster"]}',
                                                        "user": "fixture-user", "namespace": "db-monitoring"}}],
        "users": [{"name": "fixture-user", "user": {"exec": {"command": "offline-not-executed"}}}],
    }
    kube.write_text(yaml.safe_dump(document), encoding="utf-8")
    return workspace, bound, kube, document


def pin(pinned):
    workspace, bound, kube, _ = pinned
    return lib.ensure_kube_pin(workspace, kube, bound["cluster"], bound["region"])


def test_first_pin_has_only_three_local_fields_and_is_idempotent(pinned):
    workspace, _bound, _kube, _doc = pinned
    result, reason = pin(pinned)
    assert reason == "" and result == workspace / ".dbops-state/kube-pin.env"
    expected = ("KUBE_CONTEXT=fixture-mon-eks\nKUBE_SERVER=" + SERVER + "\n"
                "KUBE_CA_SHA256=" + hashlib.sha256(CA).hexdigest() + "\n")
    assert result.read_bytes() == expected.encode("utf-8")
    assert "offline-not-executed" not in result.read_text()
    if os.name != "nt":
        assert result.stat().st_mode & 0o777 == 0o600
        assert result.parent.stat().st_mode & 0o777 == 0o700
    original = result.stat().st_mtime_ns
    assert pin(pinned) == (result, "")
    assert result.stat().st_mtime_ns == original
    assert result.read_bytes() == expected.encode("utf-8")


@pytest.mark.parametrize("change", [
    lambda d: d.update({"current-context": "another-alias"}),
    lambda d: d["contexts"][0].update(name="another-alias"),
    lambda d: d["contexts"][0]["context"].update(namespace="wrong"),
    lambda d: d["contexts"][0]["context"].update(user="other"),
    lambda d: d["clusters"][0].update(name="arn:aws:eks:us-west-2:111122223333:cluster/fixture-mon-eks"),
    lambda d: d["clusters"][0]["cluster"].update(server="http://fixture-cluster.invalid"),
    lambda d: d["clusters"][0]["cluster"].update(server="https://username@fixture-cluster.invalid"),
    lambda d: d["clusters"][0]["cluster"].update(server="https://fixture-cluster.invalid/?x=1"),
    lambda d: d["clusters"][0]["cluster"].update(**{"certificate-authority-data": "AAAA?"}),
    lambda d: d["clusters"][0]["cluster"].update(**{"insecure-skip-tls-verify": True}),
    lambda d: d["users"].append({"name": "other", "user": {"token": FIXTURE_MERGED_USER_CREDENTIAL}}),
])
def test_wrong_or_merged_kubeconfig_is_rejected_before_pin(pinned, change):
    workspace, bound, kube, document = pinned
    change(document)
    kube.write_text(yaml.safe_dump(document), encoding="utf-8")
    path, reason = lib.ensure_kube_pin(workspace, kube, bound["cluster"], bound["region"])
    assert path is None and reason and "offline-not-executed" not in reason
    assert not (workspace / ".dbops-state/kube-pin.env").exists()


def test_different_server_or_ca_never_replaces_existing_pin(pinned):
    workspace, bound, kube, document = pinned
    path, reason = pin(pinned)
    assert reason == ""
    original = path.read_bytes()
    for item in ("server", "certificate-authority-data"):
        document["clusters"][0]["cluster"][item] = ("https://other.invalid" if item == "server"
                                                         else base64.b64encode(CA + b"different").decode())
        kube.write_text(yaml.safe_dump(document), encoding="utf-8")
        new_path, problem = lib.ensure_kube_pin(workspace, kube, bound["cluster"], bound["region"])
        assert new_path is None and problem == "kube_pin_conflict"
        assert path.read_bytes() == original


def test_corrupt_or_unsafe_pin_never_auto_repairs(pinned):
    workspace, _bound, _kube, _doc = pinned
    path, _reason = pin(pinned)
    path.write_text("KUBE_CONTEXT=other\n", encoding="utf-8")
    assert pin(pinned) == (None, "kube_pin_conflict")
    assert path.read_text() == "KUBE_CONTEXT=other\n"


def test_unbound_or_foreign_installation_is_rejected(pinned):
    workspace, bound, kube, _doc = pinned
    binding_path = workspace / lib.BINDING_REL
    for changed in ({**bound, "bound": False}, {**bound, "account_id": "999999999999"}):
        binding_path.write_text(json.dumps(changed), encoding="utf-8")
        assert lib.ensure_kube_pin(workspace, kube, bound["cluster"], bound["region"])[0] is None
    assert lib.ensure_kube_pin(workspace, kube, "other", bound["region"])[0] is None
    assert not (workspace / ".dbops-state/kube-pin.env").exists()


def test_refresh_preserves_existing_pin(pinned, tmp_path):
    workspace, _bound, _kube, _doc = pinned
    pin_path, reason = pin(pinned)
    assert reason == ""
    release = tmp_path / "release"
    release.mkdir()
    (release / "scripts").mkdir()
    (release / "scripts/central-sync.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (release / "scripts/lib/dbops_manual").mkdir(parents=True)
    (release / "scripts/lib/dbops_manual/__init__.py").write_text("", encoding="utf-8")
    (release / "installer").mkdir()
    (release / "installer/deploy.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (release / "installer/custom-metrics").mkdir(parents=True)
    (release / "installer/custom-metrics/monitoring-config.yaml").write_text("daily: {}\nengine_tiers: {}\n", encoding="utf-8")
    (release / "config").mkdir()
    (release / "config/management.example.yaml").write_text("version: 1\n", encoding="utf-8")
    for relative in ("scripts/cloudwatch-scope.py", "installer/scripts/cloudwatch-scope.py",
                     "installer/scripts/lib/dbops_cloudwatch_scope.py"):
        (release / relative).parent.mkdir(parents=True, exist_ok=True)
        (release / relative).write_text("", encoding="utf-8")
    original = pin_path.read_bytes()
    (workspace / lib.MARKER).write_text(json.dumps({"layout": lib.LAYOUT, "release": {}}), encoding="utf-8")
    lib.refresh(release, workspace)
    assert pin_path.read_bytes() == original


def test_repeated_refresh_with_a_changed_release_never_touches_or_records_the_pin(pinned, tmp_path):
    workspace, _bound, _kube, _doc = pinned
    pin_path, reason = pin(pinned)
    assert reason == ""
    original = pin_path.read_bytes()
    release = tmp_path / "release"
    for rel, body in {"scripts/central-sync.sh": "#!/bin/sh\n",
                      "scripts/lib/dbops_manual/__init__.py": "",
                      "scripts/cloudwatch-scope.py": "",
                      "installer/scripts/cloudwatch-scope.py": "",
                      "installer/scripts/lib/dbops_cloudwatch_scope.py": "",
                      "installer/deploy.sh": "#!/bin/sh\n",
                      "installer/custom-metrics/monitoring-config.yaml": "daily: {}\nengine_tiers: {}\n",
                      "config/management.example.yaml": "version: 1\n"}.items():
        (release / rel).parent.mkdir(parents=True, exist_ok=True)
        (release / rel).write_text(body, encoding="utf-8")
    (workspace / lib.MARKER).write_text(json.dumps({"layout": lib.LAYOUT, "release": {}}), encoding="utf-8")
    first = lib.refresh(release, workspace)
    assert first["conflicts"] == [] and pin_path.read_bytes() == original
    (release / "installer/deploy.sh").write_text("#!/bin/sh\n# a later release\n", encoding="utf-8")
    second = lib.refresh(release, workspace)
    assert (second["added"], second["updated"], second["removed"]) == (0, 1, 0)
    assert second["kept"] == [] and second["conflicts"] == []
    assert pin_path.read_bytes() == original
    marker = json.loads((workspace / lib.MARKER).read_text(encoding="utf-8"))
    assert ".dbops-state/kube-pin.env" not in marker["release"]
    assert all(not rel.startswith(".dbops-state/") for rel in marker["release"])
    assert sorted(entry.name for entry in pin_path.parent.iterdir()) == ["kube-pin.env"]


def test_kubeconfig_path_must_be_dedicated_regular_file(pinned):
    workspace, bound, kube, _doc = pinned
    assert lib.ensure_kube_pin(workspace, workspace, bound["cluster"], bound["region"])[0] is None
    assert lib.ensure_kube_pin(workspace, Path("missing-relative"), bound["cluster"], bound["region"])[0] is None
    assert lib.ensure_kube_pin(workspace, kube.with_name("absent"), bound["cluster"], bound["region"])[0] is None
    assert not (workspace / ".dbops-state/kube-pin.env").exists()
