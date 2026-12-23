"""Offline safety gates for installation-bound, render-before-Helm redeploy."""
import base64
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/lib"))
import dbops_redeploy as helper
import dbops_scrape_publication as pub
from test_central_scrape_publication import (FakeClient, PROMETHEUS_JOB, REDIS_TIMING_RULES,
                                             _poison_helper_next_to_pub, configmap, installer_job)

ACCOUNT = "123456789012"
REGION = "ap-northeast-2"
CLUSTER = "test-cluster"
FIXTURE_DISCOVERY_NAME_PATTERN = "/fixture/{identifier}"  # Secrets Manager name template, not a credential
CONFIG = {"project_name": "test", "aws_account_id": ACCOUNT, "aws_region": REGION,
          "eks": {"cluster_name": CLUSTER}, "backend": {"type": "eks"},
          "monitoring": {"auto_discovery": {"enabled_engines": ["mysql", "postgresql"]}}}


def _run_command(argv, **kwargs):
    """Run a test harness from a list-form argv (never a shell string) with subprocess.run's own semantics."""
    if not isinstance(argv, list):
        raise TypeError("argv must be a list")
    call = [argv]
    return subprocess.run(*call, **kwargs)


def _resolve_bash():
    """Locate the test shell: bash on PATH, else Git for Windows under %LOCALAPPDATA%."""
    return shutil.which("bash") or str(Path(os.environ["LOCALAPPDATA"]) / "Programs/Git/bin/bash.exe")


@pytest.fixture(autouse=True)
def private_umask():
    """Private redeploy sources must be 0600 whatever umask the host runner (or bash child) starts with."""
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


def put(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def copy_redis_scrape_cli(script_dir):
    """deploy_prometheus renders Redis/Valkey relabel rules via ${SCRIPT_DIR}/scripts/dbops_redis_scrape.py."""
    source = ROOT / "installer/scripts/dbops_redis_scrape.py"
    scope_cli = ROOT / ("scripts/cloudwatch-scope.py" if Path(script_dir).name != "installer" else "installer/scripts/cloudwatch-scope.py")
    scope_lib = ROOT / "installer/scripts/lib/dbops_cloudwatch_scope.py"
    release = Path(script_dir) if Path(script_dir).name != "installer" else Path(script_dir).parent
    for src, dest in ((scope_cli, Path(script_dir) / "scripts/cloudwatch-scope.py"),
                      (ROOT / "installer/scripts/cloudwatch-scope.py", release / "installer/scripts/cloudwatch-scope.py"),
                      (scope_lib, release / "installer/scripts/lib/dbops_cloudwatch_scope.py")):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src), str(dest))
    if source.is_file():
        target = Path(script_dir) / "scripts/dbops_redis_scrape.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(source), str(target))


def bind_fixture(tmp_path, monkeypatch):
    workspace, data = tmp_path / "workspace", tmp_path / "state/installer"
    workspace.mkdir()
    data.mkdir(parents=True)
    generated = tmp_path / "generated"
    generated.mkdir()
    put(workspace, "config.yaml", yaml.safe_dump(CONFIG))
    config = put(data, "config.yaml", yaml.safe_dump(CONFIG))
    put(data, helper.MARKER, json.dumps({"version": 1, "workspace": str(workspace)}))
    put(workspace, helper.BINDING, json.dumps({"schema": "dbops.central.binding/v1",
        "managed_by": "installer-console", "bound": True, "central_targets": True,
        "namespace": pub.NAMESPACE, "project": "test", "region": REGION,
        "account_id": ACCOUNT, "cluster": CLUSTER, "backend": "eks"}))
    release = {}
    for rel in ("scripts/lib/dbops_redeploy.py", "scripts/lib/dbops_scrape_publication.py",
                "scripts/lib/dbops_target_exclusions.py", "scripts/lib/dbops_discovery_settings.py",
                "installer/scripts/lib/dbops_cloudwatch_scope.py", "installer/scripts/cloudwatch-scope.py", "scripts/cloudwatch-scope.py",
                "scripts/central-target-sync.py"):
        path = workspace / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / rel).read_bytes())
        release[rel] = helper.digest(path.read_bytes())
    put(workspace, helper.WORKSPACE_MARKER,
        json.dumps({"layout": "installer-production/v1", "release": release, "conflicts": []}))
    ca = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nFAKE-OFFLINE\n-----END CERTIFICATE-----\n").decode()
    arn = f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/{CLUSTER}"
    kube = {"apiVersion": "v1", "kind": "Config", "current-context": CLUSTER,
        "clusters": [{"name": arn, "cluster": {"server": "https://test.invalid", "certificate-authority-data": ca}}],
        "contexts": [{"name": CLUSTER, "context": {"cluster": arn, "user": "fake"}}],
        "users": [{"name": "fake", "user": {"exec": {"command": "false"}}}]}
    kube_path = put(tmp_path, "fake-kubeconfig.yaml", yaml.safe_dump(kube))
    pin = put(workspace, ".dbops-state/kube-pin.env", "KUBE_CONTEXT=test-cluster\nKUBE_SERVER=https://test.invalid\nKUBE_CA_SHA256="
              + hashlib.sha256(base64.b64decode(ca)).hexdigest() + "\n")
    monkeypatch.setenv("DBOPS_CENTRAL_WORKSPACE", str(workspace))
    monkeypatch.delenv("DBOPS_KUBE_PIN_FILE", raising=False)
    monkeypatch.setenv("KUBECONFIG", str(kube_path))
    return workspace, data, config, generated


def scrape(jobs):
    return yaml.safe_dump(jobs, sort_keys=False)


def old_client(jobs=None):
    return FakeClient(configmap(jobs if jobs is not None else [installer_job("mysql"),
        {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}]))


def transform_case(tmp_path, monkeypatch, overlay=False, discovery=False):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    jobs = [installer_job("mysql"), installer_job("postgresql")]
    if overlay:
        entry = {"source": "aws", "engine": "mysql", "instance": "orders.1", "account_id": ACCOUNT,
                 "region": REGION, "cluster": CLUSTER}
        put(root, pub.exclusions.OVERLAY_RELPATH, pub.exclusions.render_overlay([entry]))
    if discovery:
        put(root, pub.DISCOVERY_PATH, json.dumps({"schema": pub.DISCOVERY_SCHEMA,
            "installation": {"cluster": CLUSTER, "account_id": ACCOUNT, "region": REGION},
            "auto_discovery": {"enabled_engines": ["mysql"], "explicit_off": ["postgresql"],
                "legacy_off": [], "confirmed_off": ["postgresql"], "confirmed_on": [],
                "accounts": [], "excluded_identifiers": []}}))
    return root, data, config, generated, jobs


def test_release_code_only_and_workspace_mirror_change_fail_closed(tmp_path, monkeypatch):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    assert helper.binding(data, config) == root
    for rel in ("scripts/lib/dbops_redeploy.py", "scripts/lib/dbops_scrape_publication.py",
                "scripts/lib/dbops_target_exclusions.py", "scripts/lib/dbops_discovery_settings.py",
                "installer/scripts/lib/dbops_cloudwatch_scope.py", "installer/scripts/cloudwatch-scope.py", "scripts/cloudwatch-scope.py",
                "scripts/central-target-sync.py"):
        workspace_file = root / rel
        original = workspace_file.read_bytes()
        workspace_file.write_bytes(original + b"\n# changed")
        with pytest.raises(pub.PublicationError, match="central_workspace_release_changed"):
            helper.binding(data, config)
        workspace_file.write_bytes(original)
    assert helper.binding(data, config) == root
    assert not list(generated.iterdir())


def test_release_helper_inside_workspace_is_refused(tmp_path, monkeypatch):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    original = helper.__file__
    monkeypatch.setattr(helper, "__file__", str(root / "scripts/lib/dbops_redeploy.py"))
    with pytest.raises(pub.PublicationError, match="redeploy_helper_inside_workspace"):
        helper.binding(data, config)
    assert helper.__file__ != original
    assert not list(generated.iterdir())


def test_unbound_bytes_and_marker_fail_closed(tmp_path, monkeypatch):
    data = tmp_path / "installer"
    data.mkdir()
    config = put(data, "config.yaml", yaml.safe_dump(CONFIG))
    generated = tmp_path / "generated"
    generated.mkdir()
    monkeypatch.delenv("DBOPS_CENTRAL_WORKSPACE", raising=False)
    assert helper.preflight(data, config, generated) is False
    assert not list(generated.iterdir())
    put(data, helper.MARKER, json.dumps({"version": 1, "workspace": str(tmp_path)}))
    with pytest.raises(pub.PublicationError, match="central_workspace_binding_mismatch"):
        helper.preflight(data, config, generated)
    assert not list(generated.iterdir())
    (data / helper.MARKER).unlink()
    monkeypatch.setenv("DBOPS_CENTRAL_WORKSPACE", str(tmp_path))
    with pytest.raises(pub.PublicationError, match="central_workspace_binding_mismatch"):
        helper.preflight(data, config, generated)


def test_redeploy_private_sources_with_group_or_other_access_are_refused(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX group/other mode bits are not enforced on Windows")
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    private = (data / helper.MARKER, root / helper.BINDING, root / helper.WORKSPACE_MARKER,
               root / ".dbops-state/kube-pin.env")
    for path in private:
        assert os.stat(path).st_mode & 0o777 == 0o600
    assert helper.binding(data, config) == root
    for path in private:
        for loose in (0o644, 0o640, 0o604):
            os.chmod(path, loose)
            with pytest.raises(pub.PublicationError, match=r"^redeploy_source_invalid$"):
                helper.binding(data, config)
            with pytest.raises(pub.PublicationError, match=r"^redeploy_source_invalid$"):
                helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
            assert not list(generated.iterdir())
        os.chmod(path, 0o600)
        assert helper.binding(data, config) == root


@pytest.mark.parametrize("mutation", ["marker", "config", "binding", "pin", "release", "overlay_alias", "overlay_duplicate"])
def test_input_mismatch_fails_before_client(tmp_path, monkeypatch, mutation):
    root, data, config, generated, _ = transform_case(tmp_path, monkeypatch)
    if mutation == "marker":
        put(data, helper.MARKER, json.dumps({"version": 1, "workspace": str(root / "wrong")}))
    elif mutation == "config":
        put(data, "config.yaml", yaml.safe_dump({**CONFIG, "aws_account_id": "999999999999"}))
    elif mutation == "binding":
        raw = json.loads((root / helper.BINDING).read_text())
        raw["region"] = "us-east-1"
        put(root, helper.BINDING, json.dumps(raw))
    elif mutation == "pin":
        (root / ".dbops-state/kube-pin.env").unlink()
    elif mutation == "release":
        put(root, "scripts/lib/dbops_target_exclusions.py", "# changed")
    elif mutation == "overlay_alias":
        put(root, pub.exclusions.OVERLAY_RELPATH,
            "schema: dbops-target-exclusions/1\nexclusions: &e []\nextra: *e\n")
    else:
        put(root, pub.exclusions.OVERLAY_RELPATH,
            "schema: dbops-target-exclusions/1\nexclusions: []\nexclusions: []\n")
    with pytest.raises((pub.PublicationError, ValueError)):
        helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
    assert not list(generated.iterdir())


@pytest.mark.parametrize("scope", [None, "declared", "account"])
def test_console_cloudwatch_scope_preserves_redeploy_binding_and_config_digest(tmp_path, monkeypatch, scope):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    spec = importlib.util.spec_from_file_location("scope_redeploy_configgen", ROOT / "installer/console/lib/configgen.py")
    configgen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(configgen)
    draft = configgen.default_draft()
    draft.update(project_name="test", aws_account_id=ACCOUNT, aws_region=REGION)
    draft["eks"]["cluster_name"] = CLUSTER
    if scope is None:
        draft["monitoring"].pop("cloudwatch_scope", None)
    else:
        draft["monitoring"]["cloudwatch_scope"] = scope
    example = yaml.safe_load((ROOT / "installer/config.example.yaml").read_text(encoding="utf-8"))
    text = configgen.to_yaml(configgen.build(draft, example))
    assert yaml.safe_load(text)["monitoring"]["cloudwatch"]["scope"] == (scope or "declared")
    put(root, "config.yaml", text)
    config.write_text(text, encoding="utf-8")
    assert helper.binding(data, config) == root
    client = old_client()
    assert helper.preflight(data, config, generated, client_factory=lambda: client)
    assert helper.load_state(generated)["config_sha256"] == helper.digest(config.read_bytes())
    assert helper.discovery_data(data, config, generated) == "unchanged"
    changed = yaml.safe_load(text)
    changed["monitoring"]["cloudwatch"]["scope"] = "declared" if scope == "account" else "account"
    config.write_text(configgen.to_yaml(changed), encoding="utf-8")
    with pytest.raises(pub.PublicationError, match="redeploy_sources_changed"):
        helper.discovery_data(data, config, generated)
    assert not client.patches


def test_first_and_second_render_sha_and_third_reuse(tmp_path, monkeypatch):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch, overlay=True, discovery=True)
    client = old_client(jobs)
    assert helper.preflight(data, config, generated, client_factory=lambda: client)
    extra = put(generated, "extra-scrape-configs.yaml", scrape(jobs))
    candidate = put(generated, "candidate.yaml", scrape(jobs))
    for cycle in range(2):
        candidate.write_text(scrape(pub.exclusions.plan_jobs(jobs, pub.exclusions.parse_overlay(
            (root / pub.exclusions.OVERLAY_RELPATH).read_text(encoding="utf-8")), cluster=CLUSTER)[0]), encoding="utf-8")
        report = helper.render(data, config, generated, extra, candidate, "30s", "25s")
        assert report["disabled_engines"] == ["postgresql"]
        sha = helper.digest(extra.read_bytes())
        assert helper.verify(data, config, generated, extra)
        assert sha == helper.load_state(generated)["rendered_sha256"]
        actual = yaml.safe_load(extra.read_text())
        assert actual[0]["relabel_configs"][-1]["action"] == "drop"
        assert actual[1]["relabel_configs"][-1]["source_labels"] == ["db_engine"]
        doc = yaml.safe_load(client.cm["data"]["prometheus.yml"])
        doc["scrape_configs"] = actual
        client.cm["data"]["prometheus.yml"] = yaml.safe_dump(doc, sort_keys=False)
        assert helper.final(data, config, generated, extra, client_factory=lambda: client)
        assert len(client.patches) == 1, "unchanged receipt must not produce a second CAS"
        assert not any(op["path"] == "/data/prometheus.yml" for op in client.patches[-1])
        assert client.cm["data"]["prometheus.yml"] == yaml.safe_dump(doc, sort_keys=False)
        put(generated, "extra-scrape-configs.yaml", scrape(jobs))
        put(generated, "candidate.yaml", scrape(jobs))


@pytest.mark.parametrize("all_off", [False, True])
def test_cloudwatch_platform_job_preserved_across_redeploy(tmp_path, monkeypatch, all_off):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    cloudwatch = {"job_name": "cloudwatch", "static_configs": [{"targets": ["cloudwatch-exporter:5000"]}]}
    assert cloudwatch == installer_job("cloudwatch")
    before = yaml.safe_dump(cloudwatch, sort_keys=False).encode("utf-8")
    jobs = [installer_job("mysql"), cloudwatch]
    if all_off:
        engines = list(pub.FAMILIES)
        put(root, pub.DISCOVERY_PATH, json.dumps({"schema": pub.DISCOVERY_SCHEMA,
            "installation": {"cluster": CLUSTER, "account_id": ACCOUNT, "region": REGION},
            "auto_discovery": {"enabled_engines": [], "explicit_off": engines,
                "legacy_off": [], "confirmed_off": engines, "confirmed_on": [],
                "accounts": [], "excluded_identifiers": []}}))
    # deploy.sh's label-less CloudWatch job (rendered only without DynamoDB) is installer-owned, never foreign.
    assert "cloudwatch" in pub.PLATFORM_JOBS and pub._platform_owned(cloudwatch)
    client = old_client(jobs)
    assert helper.preflight(data, config, generated, client_factory=lambda: client)
    extra = put(generated, "extra-scrape-configs.yaml", scrape(jobs))
    candidate = put(generated, "candidate.yaml", scrape(jobs))
    hashes = []
    for _ in range(2):
        helper.render(data, config, generated, extra, candidate, "30s", "25s")
        assert helper.verify(data, config, generated, extra)
        hashes.append(helper.digest(extra.read_bytes()))
        actual = yaml.safe_load(extra.read_text(encoding="utf-8"))
        saved = next(job for job in actual if job["job_name"] == "cloudwatch")
        assert yaml.safe_dump(saved, sort_keys=False).encode("utf-8") == before
        assert "cloudwatch" not in helper.load_state(generated)["foreign"]
        assert all(row["job"] != "cloudwatch" for row in helper.load_state(generated)["ledger"]["records"])
        doc = yaml.safe_load(client.cm["data"]["prometheus.yml"])
        doc["scrape_configs"] = actual
        client.cm["data"]["prometheus.yml"] = yaml.safe_dump(doc, sort_keys=False)
        assert helper.final(data, config, generated, extra, client_factory=lambda: client)
        extra.write_text(scrape(jobs), encoding="utf-8", newline="\n")
    assert hashes[0] == hashes[1]
    assert all(not any(op["path"] == "/data/prometheus.yml" for op in patch) for patch in client.patches)


class Redeploy:
    """One installer rerun against a modelled live ConfigMap: preflight, render, Helm, final (offline, no kubectl)."""

    def __init__(self, base, monkeypatch, live):
        Path(base).mkdir(parents=True, exist_ok=True)
        self.root, self.data, self.config, self.generated = bind_fixture(Path(base), monkeypatch)
        self.client = old_client(copy.deepcopy(live) + [copy.deepcopy(PROMETHEUS_JOB)])
        self.live = copy.deepcopy(self.client.cm)
        self.helmed = None
        self.extra = self.generated / "extra-scrape-configs.yaml"

    def preflight(self):
        return helper.preflight(self.data, self.config, self.generated, client_factory=lambda: self.client)

    def render(self, jobs):
        put(self.generated, "extra-scrape-configs.yaml", scrape(jobs))
        candidate = put(self.generated, "candidate.yaml", scrape(jobs))
        return helper.render(self.data, self.config, self.generated, self.extra, candidate, "30s", "25s")

    def verify(self):
        return helper.verify(self.data, self.config, self.generated, self.extra)

    def helm(self, jobs=None):
        """Helm replaces the live scrape list with the rendered extra jobs plus the chart's own job."""
        jobs = yaml.safe_load(self.extra.read_text(encoding="utf-8")) if jobs is None else jobs
        doc = yaml.safe_load(self.client.cm["data"]["prometheus.yml"])
        doc["scrape_configs"] = copy.deepcopy(jobs) + [copy.deepcopy(PROMETHEUS_JOB)]
        self.client.cm["data"]["prometheus.yml"] = yaml.safe_dump(doc, sort_keys=False)
        self.helmed = copy.deepcopy(self.client.cm)

    def final(self):
        return helper.final(self.data, self.config, self.generated, self.extra, client_factory=lambda: self.client)

    def state(self):
        return helper.load_state(self.generated)

    def state_bytes(self):
        return helper.state_file(self.generated).read_bytes()

    def live_jobs(self):
        return yaml.safe_load(self.client.cm["data"]["prometheus.yml"])["scrape_configs"]

    def untouched(self):
        assert self.client.patches == [] and self.client.cm == (self.helmed or self.live)

    def blocked_before_helm(self, raw, state):
        """A refused render leaves the generated file and state as they were and no later step may proceed."""
        assert self.extra.read_bytes() == raw and self.state_bytes() == state
        assert self.state()["jobs"] is None
        for step, code in ((self.verify, "redeploy_render_changed"), (self.final, "redeploy_sources_changed")):
            with pytest.raises(pub.PublicationError, match=code):
                step()
        self.untouched()


def clean_rerun(base, monkeypatch, live, new):
    """Installer-owned jobs only: nothing is transformed, adopted, retained or written to the job list."""
    run = Redeploy(base, monkeypatch, live)
    assert run.preflight()
    run.untouched()
    chart = {"prometheus": pub._hash(PROMETHEUS_JOB)}
    assert run.state()["foreign"] == chart and run.state()["retained"] == {}
    raw = scrape(new).encode("utf-8")
    for _ in range(2):
        run.render(new)
        assert run.extra.read_bytes() == raw, "installer bytes must pass through unchanged"
        state = run.state()
        assert state["jobs"] == new and state["rendered_sha256"] == helper.digest(raw)
        assert state["ledger"]["records"] == [] and state["foreign"] == chart and state["retained"] == {}
        assert run.verify()
        run.helm()
        assert run.final()
        assert run.live_jobs() == new + [PROMETHEUS_JOB]
        assert len(run.client.patches) == 1, "the unchanged ledger is written once, never again"
        assert not any(op["path"] == "/data/prometheus.yml" for patch in run.client.patches for op in patch)
        assert run.client.cm["data"] == run.helmed["data"]
    return run


@pytest.mark.parametrize("live_shape,new_shape", [("redis-legacy", "redis-legacy"), ("redis", "redis"),
                                                  ("redis-legacy", "redis"), ("redis", "redis-legacy")])
def test_redis_past_11_and_current_13_rule_jobs_rerun_without_job_writes(tmp_path, monkeypatch, live_shape, new_shape):
    mysql, live, new = installer_job("mysql"), installer_job(live_shape), installer_job(new_shape)
    assert [len(job["relabel_configs"]) for job in (live, new)] == \
        [11 if shape == "redis-legacy" else 13 for shape in (live_shape, new_shape)]
    run = clean_rerun(tmp_path, monkeypatch, [mysql, live], [mysql, new])
    assert "redis" not in run.state()["foreign"]


REDIS_VARIANTS = ["one_timing_rule", "swap_timing_order", "timing_value", "base_rule_order", "base_rule_missing",
                  "extra_rule"]


def redis_variant(mutation):
    broken = installer_job("redis")
    rules = broken["relabel_configs"]
    if mutation == "one_timing_rule":
        rules.pop()
    elif mutation == "swap_timing_order":
        rules[11], rules[12] = rules[12], rules[11]
    elif mutation == "timing_value":
        rules[12]["replacement"] = "$1"
    elif mutation == "base_rule_order":
        rules[0], rules[1] = rules[1], rules[0]
    elif mutation == "base_rule_missing":
        del rules[0]
    else:
        rules.append({"target_label": "team", "replacement": "user"})
    assert broken != installer_job("redis") and installer_job("redis-legacy") != broken
    return broken


@pytest.mark.parametrize("mutation", REDIS_VARIANTS)
def test_redis_non_exact_rule_sets_are_refused_before_helm(tmp_path, monkeypatch, mutation):
    mysql, good, broken = installer_job("mysql"), installer_job("redis"), redis_variant(mutation)
    run = Redeploy(tmp_path, monkeypatch, [mysql, good])
    assert run.preflight()
    state, raw = run.state_bytes(), scrape([mysql, broken]).encode("utf-8")
    with pytest.raises(pub.PublicationError, match="platform_job_ownership_unproven"):
        run.render([mysql, broken])
    run.blocked_before_helm(raw, state)


@pytest.mark.parametrize("mutation", REDIS_VARIANTS)
def test_redis_rule_set_left_behind_by_helm_is_not_accepted_by_final(tmp_path, monkeypatch, mutation):
    mysql, good = installer_job("mysql"), installer_job("redis")
    run = Redeploy(tmp_path, monkeypatch, [mysql, installer_job("redis-legacy")])
    assert run.preflight()
    run.render([mysql, good])
    assert run.verify()
    run.helm([mysql, redis_variant(mutation)])
    with pytest.raises(pub.PublicationError, match="redeploy_live_jobs_mismatch"):
        run.final()
    run.untouched()


@pytest.mark.parametrize("variant", ["execute_marker", "system_exit", "syntax_error", "missing"])
def test_redis_poisoned_sibling_helper_does_not_change_redeploy_approval(tmp_path, monkeypatch, variant):
    mysql, past, current = installer_job("mysql"), installer_job("redis-legacy"), installer_job("redis")
    _, marker = _poison_helper_next_to_pub(tmp_path, monkeypatch, variant)
    # 11-rule live job -> exact 13-rule installer output: approved through every step, helper irrelevant.
    run = clean_rerun(tmp_path / "run", monkeypatch, [mysql, past], [mysql, current])
    assert "redis" not in run.state()["foreign"]
    assert not marker.exists(), "the sibling helper must never be imported or executed"


@pytest.mark.parametrize("tail", ["wide_regex", "swapped_replacements"])
def test_redis_poisoned_13_tail_is_refused_before_helm_even_when_a_sibling_helper_agrees(tmp_path, monkeypatch, tail):
    mysql, past = installer_job("mysql"), installer_job("redis-legacy")
    poisoned = copy.deepcopy(REDIS_TIMING_RULES)
    if tail == "wide_regex":
        poisoned = [dict(rule, regex=".*") for rule in poisoned]
    else:
        poisoned[0]["replacement"], poisoned[1]["replacement"] = poisoned[1]["replacement"], poisoned[0]["replacement"]
    _, marker = _poison_helper_next_to_pub(tmp_path, monkeypatch, "execute_marker", tail=poisoned)
    broken = installer_job("redis")
    broken["relabel_configs"] = broken["relabel_configs"][:11] + poisoned
    run = Redeploy(tmp_path / "run", monkeypatch, [mysql, past])
    assert run.preflight()
    state, raw = run.state_bytes(), scrape([mysql, broken]).encode("utf-8")
    with pytest.raises(pub.PublicationError, match="platform_job_ownership_unproven"):
        run.render([mysql, broken])
    run.blocked_before_helm(raw, state)
    assert not marker.exists()


CLOUDWATCH_FLOWS = {"cw_added": (None, "cloudwatch"), "ddb_to_cw": ("dynamodb", "cloudwatch"),
                    "cw_to_ddb": ("cloudwatch", "dynamodb"), "cw_removed": ("cloudwatch", None),
                    "cw_kept": ("cloudwatch", "cloudwatch"), "ddb_kept": ("dynamodb", "dynamodb")}


def with_exporter_job(name):
    return [installer_job("mysql")] + ([installer_job(name)] if name else [])


@pytest.mark.parametrize("flow", list(CLOUDWATCH_FLOWS))
def test_cloudwatch_and_dynamodb_exporter_jobs_switch_across_redeploy(tmp_path, monkeypatch, flow):
    # deploy.sh renders the db_engine=dynamodb job with DynamoDB targets, else the label-less CloudWatch job.
    assert installer_job("dynamodb")["static_configs"][0]["labels"] == {"db_engine": "dynamodb"}
    assert "labels" not in installer_job("cloudwatch")["static_configs"][0]
    old, new = (with_exporter_job(name) for name in CLOUDWATCH_FLOWS[flow])
    run = clean_rerun(tmp_path, monkeypatch, old, new)
    assert not {"cloudwatch", "dynamodb"} & set(run.state()["foreign"])


def test_cloudwatch_with_dynamodb_is_refused_at_every_redeploy_boundary(tmp_path, monkeypatch):
    mysql, ddb, cw = installer_job("mysql"), installer_job("dynamodb"), installer_job("cloudwatch")
    conflict = "platform_cloudwatch_dynamodb_conflict"
    run = Redeploy(tmp_path / "live", monkeypatch, [mysql, ddb, cw])
    with pytest.raises(pub.PublicationError, match=conflict):
        run.preflight()
    assert not list(run.generated.iterdir())
    run.untouched()
    run = Redeploy(tmp_path / "render", monkeypatch, [mysql, ddb])
    assert run.preflight()
    state, raw = run.state_bytes(), scrape([mysql, ddb, cw]).encode("utf-8")
    with pytest.raises(pub.PublicationError, match=conflict):
        run.render([mysql, ddb, cw])
    run.blocked_before_helm(raw, state)
    run = Redeploy(tmp_path / "final", monkeypatch, [mysql, cw])
    assert run.preflight()
    run.render([mysql, ddb])
    assert run.verify()
    run.helm([mysql, ddb, cw])
    with pytest.raises(pub.PublicationError, match=conflict):
        run.final()
    run.untouched()


def test_live_drift_and_cas_conflict_never_patch_jobs(tmp_path, monkeypatch):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch, overlay=True)
    client = old_client(jobs)
    helper.preflight(data, config, generated, client_factory=lambda: client)
    extra = put(generated, "extra-scrape-configs.yaml", scrape(jobs))
    candidate = put(generated, "candidate.yaml", scrape(pub.exclusions.plan_jobs(jobs,
        pub.exclusions.parse_overlay((root / pub.exclusions.OVERLAY_RELPATH).read_text(encoding="utf-8")), cluster=CLUSTER)[0]))
    helper.render(data, config, generated, extra, candidate, "30s", "25s")
    with pytest.raises(pub.PublicationError, match="redeploy_live_jobs_mismatch"):
        helper.final(data, config, generated, extra, client_factory=lambda: client)
    assert client.patches == []
    doc = yaml.safe_load(client.cm["data"]["prometheus.yml"])
    doc["scrape_configs"] = yaml.safe_load(extra.read_text())
    client.cm["data"]["prometheus.yml"] = yaml.safe_dump(doc, sort_keys=False)
    client.before_patch = lambda cm: cm["metadata"]["annotations"].update({"third-party": "new"})
    with pytest.raises(pub.PublicationError, match="fake_cas_conflict"):
        helper.final(data, config, generated, extra, client_factory=lambda: client)
    assert all(not any(op["path"] == "/data/prometheus.yml" for op in patch) for patch in client.patches)


@pytest.mark.parametrize("entry", [
    {"source": "aws", "engine": "mysql", "instance": "orders.1", "account_id": ACCOUNT,
     "region": REGION, "cluster": "other-cluster"},
    {"source": "aws", "engine": "oracle", "instance": "missing", "account_id": ACCOUNT,
     "region": REGION, "cluster": CLUSTER},
    {"source": "manual", "engine": "mysql", "instance": "missing"},
])
def test_unapplied_exclusion_blocks_helm_render(tmp_path, monkeypatch, entry):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch)
    put(root, pub.exclusions.OVERLAY_RELPATH, pub.exclusions.render_overlay([entry]))
    client = old_client(jobs)
    assert helper.preflight(data, config, generated, client_factory=lambda: client)
    raw = scrape(jobs)
    extra = put(generated, "extra-scrape-configs.yaml", raw)
    candidate = put(generated, "candidate.yaml", raw)
    with pytest.raises(pub.PublicationError, match="exclusion_scope_not_applied"):
        helper.render(data, config, generated, extra, candidate, "30s", "25s")
    assert extra.read_text(encoding="utf-8") == raw
    assert client.patches == []


def test_source_change_after_preflight_stops_render(tmp_path, monkeypatch):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch)
    helper.preflight(data, config, generated, client_factory=lambda: old_client(jobs))
    extra = put(generated, "extra-scrape-configs.yaml", scrape(jobs))
    candidate = put(generated, "candidate.yaml", scrape(jobs))
    raw = extra.read_bytes()
    put(root, pub.exclusions.OVERLAY_RELPATH, pub.exclusions.render_overlay([]))
    with pytest.raises(pub.PublicationError, match="redeploy_sources_changed"):
        helper.render(data, config, generated, extra, candidate, "30s", "25s")
    assert extra.read_bytes() == raw


def test_existing_approved_file_digest_mismatch_refused(tmp_path, monkeypatch):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch, overlay=True)
    database = put(data.parent, "central/console.sqlite3.tmp", "")
    database.unlink()
    database = data.parent / "central/console.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("CREATE TABLE changes (id TEXT, document TEXT)")
        db.execute("INSERT INTO meta VALUES ('repo_root', ?)", (str(root),))
        db.execute("INSERT INTO changes VALUES ('id', ?)", (json.dumps({"status": "saved_local", "files": [
            {"path": pub.exclusions.OVERLAY_RELPATH, "after_sha256": "a" * 64}]}),))
    with pytest.raises(pub.PublicationError, match="redeploy_approved_source_changed"):
        helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
    assert not list(generated.iterdir())


def test_sample_layout_calls_first_two_helm_with_one_file_and_third_reuse():
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    assert '_redeploy_python "${_redeploy_release}/scripts/lib/dbops_target_exclusions.py" apply' in script
    first = script.split("deploy_prometheus() {")[1].split("# DATABASE", 1)[0]
    assert first.index("generate_prometheus_scrape_config") < first.index("helm upgrade --install prometheus")
    assert first.index('scripts/lib/dbops_target_exclusions.py" apply') < first.index("helm upgrade --install prometheus")
    assert 'set -- --set-file "extraScrapeConfigs=${SCRIPT_DIR}/.generated/extra-scrape-configs.yaml"' in first
    assert first.index('if [[ "${DBOPS_REDEPLOY_STATE:-unbound}" != "active" ]]; then\n        generate_prometheus_scrape_config || return 1') < first.index('helm upgrade --install prometheus')
    assert '"$@"' in first
    second = script.split("update_prometheus_scrape_config() {")[1].split("# =============================================================================", 1)[0]
    assert "${DBOPS_REDEPLOY_HELPER}\" verify" in second
    assert 'extraScrapeConfigs="${SCRIPT_DIR}/.generated/extra-scrape-configs.yaml"' in second
    third = script.split("apply_eks_rules_and_alerting() {")[1].split("# =============================================================================", 1)[0]
    assert "--reuse-values" in third and "--set-file" not in third
    main = script.split("main() {")[1]
    assert main.index("apply_eks_rules_and_alerting\n") < main.index("${DBOPS_REDEPLOY_HELPER}\" final")


def test_release_helper_path_and_exclusion_hook():
    spec = importlib.util.spec_from_file_location("offline_package", ROOT / "unified-console/host/package.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = "scripts/lib/dbops_redeploy.py"
    assert (ROOT / path).is_file() and module.eligible(path)
    assert module.eligible("installer/deploy.sh")
    sys.path.insert(0, str(ROOT / "central-console"))
    try:
        from dbops_console import target_exclusions
        assert target_exclusions._hook_present((ROOT / "installer/deploy.sh").read_bytes())
    finally:
        sys.path.pop(0)
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    assert 'DBOPS_REDEPLOY_HELPER="${_redeploy_release}/scripts/lib/dbops_redeploy.py"' in script
    assert '_redeploy_python "${_redeploy_release}/scripts/lib/dbops_target_exclusions.py" apply' in script
    assert 'DBOPS_FIRST_SCRAPE_ARGS' not in script
    assert '_redeploy_python "${DBOPS_REDEPLOY_HELPER}" preflight' in script
    assert '_redeploy_python "${DBOPS_REDEPLOY_HELPER}" render' in script
    assert '_redeploy_python "${DBOPS_REDEPLOY_HELPER}" verify' in script
    assert '_redeploy_python "${DBOPS_REDEPLOY_HELPER}" final' in script


@pytest.mark.parametrize("redirect_before_eks", [True, False])
def test_release_lib_realpath_rejected_before_python(tmp_path, redirect_before_eks):
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    phase = script.split("    # Phase 2: Infrastructure / 인프라 배포", 1)[1].split("    setup_namespace\n", 1)[0]
    guard = (extract_shell_function(script, "_redeploy_release_paths_safe")
             if "_redeploy_release_paths_safe() {" in script else "")
    release = tmp_path / "release"
    installer = release / "installer"
    library = release / "scripts/lib"
    library.mkdir(parents=True)
    installer.mkdir()
    (installer / ".generated").mkdir()   # main() creates it before Phase 2
    for filename in ("dbops_redeploy.py", "dbops_target_exclusions.py",
                     "dbops_scrape_publication.py", "dbops_discovery_settings.py",
                     "dbops_manual/__init__.py", "dbops_manual/engines.py",
                     "dbops_manual/errors.py", "dbops_manual/render.py", "dbops_manual/registry.py"):
        put(library, filename, "raise RuntimeError('should-not-run')\n")
    put(release, "scripts/cloudwatch-scope.py", "raise RuntimeError('should-not-run')\n")
    put(release, "installer/scripts/cloudwatch-scope.py", "raise RuntimeError('should-not-run')\n")
    put(release, "installer/scripts/lib/dbops_cloudwatch_scope.py", "raise RuntimeError('should-not-run')\n")
    put(release, "scripts/central-target-sync.py", "raise RuntimeError('should-not-run')\n")
    foreign = tmp_path / "foreign/lib"
    foreign.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    data = tmp_path / "state"
    put(data, "central-binding.json", "{}")
    config = put(data, "config.yaml", yaml.safe_dump(CONFIG))
    shell_data = f"/{data.drive[0].lower()}{data.as_posix()[2:]}" if data.drive else data.as_posix()
    bash = _resolve_bash()
    probe_log = (tmp_path / "probe.log").as_posix()
    shell = ("set -euo pipefail\n"
             + f"SCRIPT_DIR='{installer.as_posix()}'\nCONSOLE_DATA_DIR='{shell_data}'\nCONFIG_FILE='{config.as_posix()}'\n"
             + f"DBOPS_CENTRAL_WORKSPACE='{workspace.as_posix()}'\nFAKE_LIB='{foreign.as_posix()}'\n"
             + f"REDIRECT_LIB={int(redirect_before_eks)}\nPROBE_LOG='{probe_log}'\n"
             + 'cd(){ if [[ "$1" == -P && "$3" == */scripts/lib && "$REDIRECT_LIB" == 1 ]]; then builtin cd -P -- "$FAKE_LIB"; else builtin cd "$@"; fi; }\n'
             + "deploy_eks_cluster(){ REDIRECT_LIB=1; }; setup_namespace(){ :; };\n"
             + "log_error(){ echo \"$*\" >&2; }; python3(){ if [[ $# == 4 && $1 == -I && $2 == -B && $3 == -c && $4 == \"import yaml\" ]]; then printf \"probe\\n\" >> \"$PROBE_LOG\"; else echo forbidden-python >&2; return 83; fi; };\n"
             + guard + "\nmain_probe(){\n" + phase + "\n    setup_namespace\n}\nmain_probe\n")
    harness = put(tmp_path, "release-lib-realpath.sh", shell)
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    assert result.returncode != 0
    assert "경로가 안전하지 않습니다" in result.stderr
    assert "forbidden-python" not in result.stderr
    probe = tmp_path / "probe.log"
    assert (probe.read_text(encoding="utf-8").splitlines() if probe.exists() else []) == ([] if redirect_before_eks else ["probe"])
    assert script.count("_redeploy_release_paths_safe || return 1") >= 6


@pytest.mark.parametrize("link_path", ["scripts", "scripts/lib", "scripts/lib/dbops_redeploy.py",
    "scripts/lib/dbops_target_exclusions.py", "scripts/lib/dbops_scrape_publication.py",
    "scripts/lib/dbops_discovery_settings.py", "installer/scripts/lib/dbops_cloudwatch_scope.py", "installer/scripts/cloudwatch-scope.py", "scripts/cloudwatch-scope.py",
    "scripts/central-target-sync.py", "scripts/lib/dbops_manual",
    "scripts/lib/dbops_manual/__init__.py", "scripts/lib/dbops_manual/engines.py",
    "scripts/lib/dbops_manual/errors.py", "scripts/lib/dbops_manual/render.py",
    "scripts/lib/dbops_manual/registry.py", "scripts/lib/unexpected.py", "scripts/lib/__pycache__"])
def test_release_symlink_rejected_before_python(tmp_path, link_path):
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    phase = script.split("    # Phase 2: Infrastructure / 인프라 배포", 1)[1].split("    setup_namespace\n", 1)[0]
    guard = (extract_shell_function(script, "_redeploy_release_paths_safe")
             if "_redeploy_release_paths_safe() {" in script else "")
    release = tmp_path / "release"
    installer = release / "installer"
    library = release / "scripts/lib"
    library.mkdir(parents=True)
    installer.mkdir()
    for filename in ("dbops_redeploy.py", "dbops_target_exclusions.py",
                     "dbops_scrape_publication.py", "dbops_discovery_settings.py",
                     "dbops_manual/__init__.py", "dbops_manual/engines.py",
                     "dbops_manual/errors.py", "dbops_manual/render.py", "dbops_manual/registry.py"):
        put(library, filename, "raise RuntimeError('should-not-run')\n")
    put(release, "scripts/cloudwatch-scope.py", "raise RuntimeError('should-not-run')\n")
    put(release, "installer/scripts/cloudwatch-scope.py", "raise RuntimeError('should-not-run')\n")
    put(release, "installer/scripts/lib/dbops_cloudwatch_scope.py", "raise RuntimeError('should-not-run')\n")
    put(release, "scripts/central-target-sync.py", "raise RuntimeError('should-not-run')\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    data = tmp_path / "state"
    put(data, "central-binding.json", "{}")
    config = put(data, "config.yaml", yaml.safe_dump(CONFIG))
    shell_data = f"/{data.drive[0].lower()}{data.as_posix()[2:]}" if data.drive else data.as_posix()
    bash = _resolve_bash()
    target = release / link_path
    if link_path in ("scripts/lib/unexpected.py", "scripts/lib/__pycache__"):
        if link_path.endswith("__pycache__"):
            target.mkdir()
        else:
            put(release, link_path, "raise RuntimeError('unexpected module')\n")
    foreign = tmp_path / "foreign"
    directory = target.is_dir()
    if directory:
        shutil.copytree(target, foreign)
        shutil.rmtree(target)
    else:
        foreign.write_bytes(target.read_bytes())
        target.unlink()
    try:
        target.symlink_to(foreign, target_is_directory=directory)
    except OSError:
        pytest.skip("symlink privilege unavailable")
    shell = ("set -euo pipefail\n"
             + f"SCRIPT_DIR='{installer.as_posix()}'\nCONSOLE_DATA_DIR='{shell_data}'\nCONFIG_FILE='{config.as_posix()}'\n"
             + f"DBOPS_CENTRAL_WORKSPACE='{workspace.as_posix()}'\n"
             + "deploy_eks_cluster(){ :; }; setup_namespace(){ :; };\n"
             + "log_error(){ echo \"$*\" >&2; }; python3(){ echo forbidden-python >&2; return 83; };\n"
             + guard + "\nmain_probe(){\n" + phase + "\n    setup_namespace\n}\nmain_probe\n")
    harness = put(tmp_path, "release-symlink.sh", shell)
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    assert result.returncode != 0
    assert "경로가 안전하지 않습니다" in result.stderr
    assert "forbidden-python" not in result.stderr


@pytest.mark.parametrize("safe", [False, True])
def test_active_scope_validate_requires_release_paths_and_digest_first(tmp_path, safe):
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    phase = script.split("    # Phase 2: Infrastructure / 인프라 배포", 1)[1].split("    setup_namespace\n", 1)[0]
    release = tmp_path / "release"
    installer = release / "installer"
    installer.mkdir(parents=True)
    (installer / ".generated").mkdir()
    data = tmp_path / "state"
    put(data, "central-binding.json", "{}")
    config = put(data, "config.yaml", yaml.safe_dump(CONFIG))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    calls = tmp_path / "calls.log"
    def posix(path):
        return f"/{path.drive[0].lower()}{path.as_posix()[2:]}" if path.drive else path.as_posix()
    bash = _resolve_bash()
    probe = ("set -euo pipefail\n"
             + f"SCRIPT_DIR='{posix(installer)}'\nCONSOLE_DATA_DIR='{posix(data)}'\n"
             + f"CONFIG_FILE='{posix(config)}'\nDBOPS_CENTRAL_WORKSPACE='{posix(workspace)}'\nCALLS='{posix(calls)}'\n"
             + 'log_error(){ :; }; deploy_eks_cluster(){ :; }; setup_namespace(){ :; };\n'
             + 'python3(){ printf "python:%s\\n" "$*" >> "$CALLS"; return 0; };\n'
             + f'_redeploy_release_paths_safe(){{ printf "paths\\n" >> "$CALLS"; return {0 if safe else 1}; }};\n'
             + '_redeploy_python(){ printf "helper:%s\\n" "$*" >> "$CALLS"; '
             + 'case "$*" in *preflight*) echo active;; esac; };\n'
             + 'main_probe(){\n' + phase + '\n    setup_namespace\n}\nmain_probe\n')
    harness = put(tmp_path, "active-scope-guard.sh", probe)
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    calls_seen = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    if safe:
        assert result.returncode == 0, result.stderr
        assert any("preflight" in call for call in calls_seen)
        assert any("installer/scripts/cloudwatch-scope.py --config" in call for call in calls_seen)
        assert calls_seen.index(next(call for call in calls_seen if "preflight" in call)) < calls_seen.index(
            next(call for call in calls_seen if "cloudwatch-scope.py" in call))
    else:
        assert result.returncode != 0
        assert not any("cloudwatch-scope.py" in call for call in calls_seen)
        assert calls_seen == ["paths"]


def test_unbound_inherited_helper_cannot_run_before_setup(tmp_path):
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    phase = script.split("    # Phase 2: Infrastructure / 인프라 배포", 1)[1].split("    setup_namespace\n", 1)[0]
    bash = _resolve_bash()
    shell = ("set -euo pipefail\n"
             + f"SCRIPT_DIR='{tmp_path.as_posix()}'\nCONSOLE_DATA_DIR='{(tmp_path / 'state').as_posix()}'\n"
             + f"CONFIG_FILE='{(tmp_path / 'config.yaml').as_posix()}'\n"
             + "unset DBOPS_CENTRAL_WORKSPACE\nDBOPS_REDEPLOY_HELPER=untrusted.py\n"
             + "deploy_eks_cluster(){ :; }; log_error(){ :; }; python3(){ echo forbidden-python >&2; return 83; };\n"
             + phase + "\n")
    harness = put(tmp_path, "inherited-helper.sh", shell)
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "forbidden-python" not in result.stderr


def test_workspace_pin_without_env_and_mismatch_refused(tmp_path, monkeypatch):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch)
    assert "DBOPS_KUBE_PIN_FILE" not in os.environ
    assert helper.preflight(data, config, generated, client_factory=lambda: old_client(jobs))
    assert os.environ["DBOPS_KUBE_PIN_FILE"] == str(root / ".dbops-state/kube-pin.env")
    monkeypatch.setenv("DBOPS_KUBE_PIN_FILE", str(data / "foreign-pin.env"))
    with pytest.raises(pub.PublicationError, match="redeploy_pin_path_mismatch"):
        helper.binding(data, config)


def test_existing_ledger_without_any_overlay_blocks_untransformed_helm(tmp_path, monkeypatch):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch, overlay=True)
    client = old_client(jobs)
    helper.preflight(data, config, generated, client_factory=lambda: client)
    extra = put(generated, "extra-scrape-configs.yaml", scrape(jobs))
    candidate = put(generated, "candidate.yaml", scrape(pub.exclusions.plan_jobs(jobs,
        pub.exclusions.parse_overlay((root / pub.exclusions.OVERLAY_RELPATH).read_text(encoding="utf-8")), cluster=CLUSTER)[0]))
    helper.render(data, config, generated, extra, candidate, "30s", "25s")
    doc = yaml.safe_load(client.cm["data"]["prometheus.yml"])
    doc["scrape_configs"] = yaml.safe_load(extra.read_text())
    client.cm["data"]["prometheus.yml"] = yaml.safe_dump(doc, sort_keys=False)
    helper.final(data, config, generated, extra, client_factory=lambda: client)
    (root / pub.exclusions.OVERLAY_RELPATH).unlink()
    with pytest.raises(pub.PublicationError, match="redeploy_owned_jobs_without_sources"):
        helper.preflight(data, config, generated, client_factory=lambda: client)


def test_third_party_jobs_are_preserved_in_final(tmp_path, monkeypatch):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch, overlay=True)
    foreign = {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}
    client = old_client([*jobs, foreign])
    helper.preflight(data, config, generated, client_factory=lambda: client)
    extra = put(generated, "extra-scrape-configs.yaml", scrape(jobs))
    candidate = put(generated, "candidate.yaml", scrape(pub.exclusions.plan_jobs(jobs,
        pub.exclusions.parse_overlay((root / pub.exclusions.OVERLAY_RELPATH).read_text(encoding="utf-8")), cluster=CLUSTER)[0]))
    helper.render(data, config, generated, extra, candidate, "30s", "25s")
    doc = yaml.safe_load(client.cm["data"]["prometheus.yml"])
    doc["scrape_configs"] = [*yaml.safe_load(extra.read_text()), foreign]
    client.cm["data"]["prometheus.yml"] = yaml.safe_dump(doc, sort_keys=False)
    assert helper.final(data, config, generated, extra, client_factory=lambda: client)
    assert not any(op["path"] == "/data/prometheus.yml" for op in client.patches[0])


def test_empty_manual_fragment_is_not_treated_as_unbound(tmp_path, monkeypatch):
    root, data, config, generated, jobs = transform_case(tmp_path, monkeypatch)
    (root / pub.FRAGMENTS).mkdir(parents=True)
    assert helper.preflight(data, config, generated, client_factory=lambda: old_client(jobs))
    assert pub.safe_path(root, pub.FRAGMENTS).exists()


def test_optional_cm_lookup_uses_fixed_pinned_kubectl_and_fails_closed(tmp_path, monkeypatch):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    client = helper.RedeployClient()
    approved = pub.source_binding(root)
    client.bind(pub._configuration(root), approved["kube"])
    calls = []
    def run(argv, **options):
        calls.append((argv, options))
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(helper.subprocess, "run", run)
    assert client.get_optional() is None
    assert calls[0][0] == ["kubectl", "--context", CLUSTER, "-n", pub.NAMESPACE,
        "get", "configmap", pub.NAME, "-o", "json", "--ignore-not-found=true"]
    assert calls[0][1]["shell"] is False
    monkeypatch.setattr(helper.subprocess, "run", lambda *a, **k:
        SimpleNamespace(returncode=1, stdout="secret", stderr="secret"))
    with pytest.raises(pub.PublicationError, match="kubectl_operation_failed") as exc:
        client.get_optional()
    assert "secret" not in str(exc.value)
    monkeypatch.setattr(helper.subprocess, "run", lambda *a, **k:
        SimpleNamespace(returncode=0, stdout="not-json", stderr=""))
    with pytest.raises(pub.PublicationError, match="invalid_json_document"):
        client.get_optional()
    assert not list(generated.iterdir())


def test_missing_cm_without_sources_is_bound_without_helm_changes(tmp_path, monkeypatch, capsys):
    root, data, config, generated, _ = transform_case(tmp_path, monkeypatch)
    monkeypatch.setattr(helper.RedeployClient, "get_optional", lambda self: None)
    assert helper.main(["preflight", "--installer-data", str(data), "--config", str(config),
                        "--generated", str(generated)]) == 0
    assert capsys.readouterr().out.strip() == "bound"
    assert not list(generated.iterdir())


def test_missing_cm_with_sources_or_old_state_refuses(tmp_path, monkeypatch):
    root, data, config, generated, _ = transform_case(tmp_path, monkeypatch)
    client = old_client()
    client.get_optional = lambda: None
    put(root, pub.exclusions.OVERLAY_RELPATH, pub.exclusions.render_overlay([]))
    with pytest.raises(pub.PublicationError, match="redeploy_source_requires_existing_prometheus"):
        helper.preflight(data, config, generated, client_factory=lambda: client)
    (root / pub.exclusions.OVERLAY_RELPATH).unlink()
    put(generated, helper.STATE, "{}")
    with pytest.raises(pub.PublicationError, match="redeploy_state_without_prometheus"):
        helper.preflight(data, config, generated, client_factory=lambda: client)
    assert client.patches == []


def test_cli_reports_unbound_without_overlay(tmp_path, monkeypatch, capsys):
    data = tmp_path / "installer"
    data.mkdir()
    config = put(data, "config.yaml", yaml.safe_dump(CONFIG))
    generated = tmp_path / "generated"
    generated.mkdir()
    monkeypatch.delenv("DBOPS_CENTRAL_WORKSPACE", raising=False)
    assert helper.main(["preflight", "--installer-data", str(data), "--config", str(config),
                        "--generated", str(generated)]) == 0
    assert capsys.readouterr().out.strip() == "unbound"


def extract_shell_function(script, name):
    start = script.index(name + "() {")
    cursor = script.index("\n", start) + 1
    while True:
        end = script.index("\n", cursor) + 1
        if script[cursor:end].rstrip("\n") == "}":
            return script[start:end]
        cursor = end


def test_fake_helm_first_second_values_and_third_reuse(tmp_path, monkeypatch):
    root, data, config, _, jobs = transform_case(tmp_path, monkeypatch, overlay=True, discovery=True)
    generated = tmp_path / ".generated"
    generated.mkdir()
    client = old_client(jobs)
    assert helper.preflight(data, config, generated, client_factory=lambda: client)
    bash = _resolve_bash()
    assert Path(bash).is_file() and "System32" not in bash
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    functions = "\n".join(extract_shell_function(script, name) for name in (
        "_exporter_scrape_block", "_sidecar_scrape_block", "generate_prometheus_scrape_config",
        "_redeploy_release_paths_safe", "_redeploy_python", "deploy_prometheus", "update_prometheus_scrape_config", "apply_eks_rules_and_alerting"))
    fake_helm = put(tmp_path, "fake_helm.sh", """#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in repo) exit 0;; esac
for argument in "$@"; do
    case "$argument" in extraScrapeConfigs=*) cp "${argument#extraScrapeConfigs=}" "$DBOPS_HELM_CAPTURE/helm-$DBOPS_HELM_INDEX.yaml";; esac
done
if [[ -f "$DBOPS_HELM_CAPTURE/helm-$DBOPS_HELM_INDEX.yaml" ]]; then
    cp "$DBOPS_HELM_CAPTURE/helm-$DBOPS_HELM_INDEX.yaml" "$DBOPS_HELM_CAPTURE/live-scrape.yaml"
fi
printf "%s\\n" "$*" > "$DBOPS_HELM_CAPTURE/helm-$DBOPS_HELM_INDEX.args"
""")
    values = {"SCRIPT_DIR": generated.parent.as_posix(), "CONFIG_FILE": config.as_posix(),
              "DBOPS_INSTALLER_DATA": data.as_posix(), "DBOPS_CENTRAL_WORKSPACE": str(root),
              "DBOPS_REDEPLOY_HELPER": (ROOT / "scripts/lib/dbops_redeploy.py").as_posix(),
              "DBOPS_REDEPLOY_EXCLUSIONS_CLI": (ROOT / "scripts/lib/dbops_target_exclusions.py").as_posix(),
              "NAMESPACE": "db-monitoring", "BACKEND": "eks", "PROM_RETENTION": "7d",
              "EKS_PROM_RETENTION": "7d", "EKS_PROM_STORAGE": "20Gi", "EKS_ALERTMANAGER_STORAGE": "1Gi",
              "ALERTING_ENABLED": "false", "AMP_MIRROR_ENABLED": "false", "PROM_REQ_CPU": "100m",
              "PROM_REQ_MEM": "128Mi", "PROM_LIM_CPU": "200m", "PROM_LIM_MEM": "256Mi",
              "PROMETHEUS_ROLE_ARN": "offline", "ALERTMANAGER_ROLE_ARN": "offline", "EKS_CLUSTER_NAME": CLUSTER,
              "SCRAPE_INTERVAL": "30s", "SCRAPE_TIMEOUT": "25s", "DBOPS_REDEPLOY_STATE": "active",
              "DBOPS_HELM_CAPTURE": tmp_path.as_posix()}
    shell = "set -euo pipefail\n" + "".join(f"{key}='{value}'\n" for key, value in values.items())
    shell += f"_redeploy_release=$(cd -P -- '{ROOT.as_posix()}' && pwd)\nDBOPS_HELM_INDEX=1\n"
    shell += 'DBOPS_REDEPLOY_HELPER="${_redeploy_release}/scripts/lib/dbops_redeploy.py"\n'
    shell += "export DBOPS_HELM_INDEX DBOPS_HELM_CAPTURE DBOPS_CENTRAL_WORKSPACE\n"
    shell += "log_step(){ :; }; log_info(){ :; }; log_warn(){ :; }; log_error(){ echo \"$*\" >&2; }\n"
    shell += f"helm(){{ if [[ \"$1\" == \"repo\" ]]; then return 0; fi; bash '{fake_helm.as_posix()}' \"$@\"; DBOPS_HELM_INDEX=$((DBOPS_HELM_INDEX + 1)); export DBOPS_HELM_INDEX; }}\n"
    shell += "aws(){ echo forbidden-aws >&2; return 82; }; kubectl(){ case \"$1 $2\" in \"get storageclass\"|\"get pods\") return 0;; *) echo forbidden-kubectl >&2; return 82;; esac; }; yq(){ case \"$1\" in *rds_oracle*|*dynamodb*) printf \"0\\n\";; *) return 7;; esac; }\n"
    shell += f"python3(){{ case \"$1\" in \"$SCRIPT_DIR/scripts/verify-prometheus-config.py\") return 0;; \"$SCRIPT_DIR/scripts/build-eks-rules-values.py\") printf 'serverFiles:\\n' > \"$2\";; *) '{sys.executable.replace(chr(92), '/')}' -X utf8 \"$@\";; esac; }}\n"
    shell += functions + "\nmkdir -p \"$SCRIPT_DIR/.generated\"\n"
    shell += "deploy_prometheus\nupdate_prometheus_scrape_config\napply_eks_rules_and_alerting\n"
    copy_redis_scrape_cli(generated.parent)
    harness = put(tmp_path, "fake-helm-harness.sh", shell)
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    assert result.returncode == 0, result.stderr
    first, second = [(tmp_path / f"helm-{n}.yaml").read_bytes() for n in (1, 2)]
    assert first == second
    assert b"action: drop" in first
    assert "--reuse-values" in (tmp_path / "helm-3.args").read_text()
    assert not (tmp_path / "helm-3.yaml").exists()
    assert (tmp_path / "live-scrape.yaml").read_bytes() == first


def test_non_active_second_helm_has_generated_extra_without_first_helm_change(tmp_path):
    bash = _resolve_bash()
    assert Path(bash).is_file() and "System32" not in bash
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    functions = "\n".join(extract_shell_function(script, name) for name in (
        "_exporter_scrape_block", "_sidecar_scrape_block", "generate_prometheus_scrape_config",
        "_redeploy_release_paths_safe", "_redeploy_python", "deploy_prometheus", "update_prometheus_scrape_config"))
    generated = tmp_path / ".generated"
    generated.mkdir()
    config = put(tmp_path, "config.yaml", yaml.safe_dump({"databases": {"rds_oracle": [], "dynamodb": []}}))
    shell = ("set -euo pipefail\n"
             + f"SCRIPT_DIR={tmp_path.as_posix()}\nCONFIG_FILE={config.as_posix()}\n"
             + "NAMESPACE=db-monitoring\nBACKEND=eks\nPROMETHEUS_ROLE_ARN=offline\n"
             + "ALERTMANAGER_ROLE_ARN=offline\nEKS_CLUSTER_NAME=offline\n"
             + "SCRAPE_INTERVAL=30s\nSCRAPE_TIMEOUT=25s\nDBOPS_REDEPLOY_STATE=unbound\n"
             + "PROMETHEUS_CHART_VERSION=25.27.0\n"
             + "PROM_RETENTION=7d\nEKS_PROM_RETENTION=7d\nEKS_PROM_STORAGE=20Gi\n"
             + "EKS_ALERTMANAGER_STORAGE=1Gi\nALERTING_ENABLED=false\nAMP_MIRROR_ENABLED=false\n"
             + "PROM_REQ_CPU=100m\nPROM_REQ_MEM=128Mi\nPROM_LIM_CPU=200m\nPROM_LIM_MEM=256Mi\n"
             + "log_step(){ :; }; log_info(){ :; }; log_warn(){ :; }; log_error(){ :; };\n"
             + "aws(){ return 82; }; kubectl(){ case \"$1 $2\" in \"get storageclass\"|\"get pods\") return 0;; *) return 82;; esac; }; yq(){ if [[ \"$1\" == *dynamodb* ]]; then printf '1\\n'; else printf '0\\n'; fi; };\n"
             + "python3(){ case \"$1\" in */verify-prometheus-config.py) return 0;; "
             + "\"$SCRIPT_DIR/scripts/dbops_redis_scrape.py\"|\"$SCRIPT_DIR/scripts/cloudwatch-scope.py\") "
             + "if [[ \"${DBOPS_SCOPE_FAIL:-false}\" == true && \"$1\" == *cloudwatch-scope.py ]]; then return 82; fi; "
             + "'%s' -X utf8 \"$@\";; *) return 82;; esac; };\n" % sys.executable.replace("\\", "/")
             + "helm(){ case \"$1\" in repo) return 0;; esac; "
             + "case \"$2\" in --install) stage=first;; *) stage=second;; esac; "
             + "printf '%s\\0' \"$@\" > \"$SCRIPT_DIR/$stage-helm-argv.bin\"; "
             + "for arg in \"$@\"; do case \"$arg\" in extraScrapeConfigs=*) "
             + "test -s \"${arg#extraScrapeConfigs=}\" || return 81;; esac; done; "
             + "printf '%s\\n' \"$*\" >> \"$SCRIPT_DIR/helm-calls.txt\"; };\n"
             + functions + "\ndeploy_prometheus\nupdate_prometheus_scrape_config\n")
    copy_redis_scrape_cli(tmp_path)
    put(tmp_path, "installer/scripts/lib/dbops_cloudwatch_scope.py", (ROOT / "installer/scripts/lib/dbops_cloudwatch_scope.py").read_text(encoding="utf-8"))
    config.write_text(yaml.safe_dump({"aws_region": "ap-northeast-2", "aws_account_id": "111122223333",
                                      "monitoring": {"cloudwatch": {"scope": "account"}},
                                      "databases": {"rds_oracle": [], "dynamodb": [{"table_name": "Orders"}]}}), encoding="utf-8")
    harness = put(tmp_path, "non-active.sh", shell)
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "helm-calls.txt").read_text(encoding="utf-8").splitlines()
    assert len(calls) == 2
    assert "extraScrapeConfigs=" not in calls[0]
    assert "--set-file extraScrapeConfigs=" in calls[1]
    assert (generated / "extra-scrape-configs.yaml").is_file()
    values = f"{generated.as_posix()}/prometheus-values.yaml"
    extra = f"extraScrapeConfigs={generated.as_posix()}/extra-scrape-configs.yaml"
    def argv_bytes(arguments):
        return b"\x00".join(argument.encode("utf-8") for argument in arguments) + b"\x00"
    expected_first = ["upgrade", "--install", "prometheus", "prometheus-community/prometheus",
                      "--namespace", "db-monitoring", "--version", "25.27.0", "--values", values,
                      "--wait", "--timeout", "10m"]
    expected_second = ["upgrade", "prometheus", "prometheus-community/prometheus",
                       "--namespace", "db-monitoring", "--version", "25.27.0", "--values", values,
                       "--set-file", extra, "--reuse-values", "--wait", "--timeout", "5m"]
    assert (tmp_path / "first-helm-argv.bin").read_bytes() == argv_bytes(expected_first)
    assert (tmp_path / "second-helm-argv.bin").read_bytes() == argv_bytes(expected_second)
    scrape = (generated / "extra-scrape-configs.yaml").read_bytes()
    failed = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8", "DBOPS_SCOPE_FAIL": "true"}, timeout=30)
    assert failed.returncode != 0
    assert (tmp_path / "helm-calls.txt").read_text(encoding="utf-8").splitlines() == calls
    assert (generated / "extra-scrape-configs.yaml").read_bytes() == scrape


def discovery_rerun(tmp_path, root, data, config, generated, state="active", iam_hook=""):
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    names = ["_redeploy_release_paths_safe", "_redeploy_python", "deploy_auto_discovery", "_auto_discovery_apply_manifests"]
    if "_redeploy_discovery_data() {" in script:
        names.append("_redeploy_discovery_data")
    functions = "\n".join(extract_shell_function(script, name) for name in names)
    bash = _resolve_bash()
    values = {"SCRIPT_DIR": (ROOT / "installer").as_posix(), "CONFIG_FILE": config.as_posix(),
        "DBOPS_INSTALLER_DATA": data.as_posix(), "DBOPS_CENTRAL_WORKSPACE": str(root),
        "AUTO_DISCOVERY_ENABLED": "true", "AUTO_DISCOVERY_ENGINES": "mysql postgresql",
        "AUTO_DISCOVERY_CLEANUP": "false", "AUTO_DISCOVERY_SECRET_PATTERN": FIXTURE_DISCOVERY_NAME_PATTERN,
        "AUTO_DISCOVERY_MYSQL_EVENTS_STATEMENTS": "false", "AUTO_DISCOVERY_MYSQL_TABLE_LOCKS": "false",
        "AUTO_DISCOVERY_PG_WAL_RECEIVER": "false", "AUTO_DISCOVERY_ROLE_ARN": "offline",
        "AUTO_DISCOVERY_SCHEDULE": "*/5 * * * *", "AUTO_DISCOVERY_IMAGE": "offline",
        "AWS_ACCOUNT_ID": ACCOUNT, "AWS_REGION": REGION, "NAMESPACE": pub.NAMESPACE,
        "DBOPS_REDEPLOY_STATE": state, "CAPTURE": tmp_path.as_posix()}
    shell = "set -euo pipefail\n" + "".join(f"{key}='{value}'\n" for key, value in values.items())
    shell += f"_redeploy_release=$(cd -P -- '{ROOT.as_posix()}' && pwd)\n"
    shell += 'DBOPS_REDEPLOY_HELPER="${_redeploy_release}/scripts/lib/dbops_redeploy.py"\n'
    shell += 'export DBOPS_CENTRAL_WORKSPACE\n'
    shell += f"python3(){{ '{sys.executable.replace(chr(92), '/')}' \"$@\"; }}\n"
    shell += 'log_step(){ :; }; log_info(){ :; }; log_warn(){ :; }; log_detail(){ :; }; log_error(){ echo "$*" >&2; };\n'
    shell += 'aws(){ echo forbidden-aws >&2; return 82; }; yq(){ if [[ "$1" == -o=json ]]; then printf "[]\\n"; else cat; fi; };\n'
    shell += 'kubectl(){ printf \"%s\\n\" \"$*\" >> \"$CAPTURE/kubectl.log\"; if [[ "$1 $2 $3" == "create configmap db-discovery-config" ]]; then shift 3; for arg in "$@"; do case "$arg" in --from-literal=enabled_engines=*) printf "%s" "${arg#--from-literal=enabled_engines=}" > "$CAPTURE/enabled_engines";; --from-file=accounts.yaml=*) cp "${arg#--from-file=accounts.yaml=}" "$CAPTURE/accounts.yaml";; --from-file=excluded_identifiers=*) cp "${arg#--from-file=excluded_identifiers=}" "$CAPTURE/excluded_identifiers";; esac; done; elif [[ "$1" == label || "$1" == apply ]]; then cat >/dev/null; fi; };\n'
    shell += functions + "\n"
    shell += '_auto_discovery_iam(){ :; }; _auto_discovery_check_central_configmaps(){ :; }; _auto_discovery_validate_and_activate(){ :; };\n'
    shell += f"SCRIPT_DIR='{tmp_path.as_posix()}'\nmkdir -p \"$SCRIPT_DIR/.generated\"\n"
    shell += f"cp -R '{(ROOT / 'installer/auto-discovery').as_posix()}' \"$SCRIPT_DIR/auto-discovery\"\n"
    shell += f"cp '{(generated / helper.STATE).as_posix()}' \"$SCRIPT_DIR/.generated/{helper.STATE}\"\n"
    shell += iam_hook + "\ndeploy_auto_discovery\n"
    harness = put(tmp_path, "discovery-rerun.sh", shell)
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    return result


@pytest.mark.parametrize("engines", [[], ["mysql", "oracle"], ["oracle"]])
def test_central_discovery_publish_survives_installer_rerun(tmp_path, monkeypatch, engines):
    from test_central_target_publication import pub as discovery_cli, FakeKubectl, KUBE

    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    node = {"enabled_engines": engines, "accounts": [{"account_id": ACCOUNT, "role_arn": "",
        "regions": [REGION], "description": "Central scope"}],
        "excluded_identifiers": ["db-skip", ACCOUNT + ":" + REGION + ":scoped-db"]}
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG, node))
    monkeypatch.setattr(discovery_cli, "_settings", lambda repo: helper.discovery)
    monkeypatch.setattr(discovery_cli, "resolve_kube", lambda env: KUBE)
    plan = discovery_cli.build_plan(root, env={})
    fake = FakeKubectl()
    discovery_source = (ROOT / "installer/auto-discovery/discovery.sh").read_text(encoding="utf-8")
    def runner(argv, stdin_text, timeout):
        if argv[5:8] == ["get", "configmap", discovery_cli.SCRIPT_CM]:
            return 0, json.dumps({"data": {"discovery.sh": discovery_source}})
        if argv[5:] == ["get", "configmap", "-o", "name"]:
            names = [name for engine in discovery_cli.CENTRAL_ENGINES for name in discovery_cli.central_configmaps(engine)]
            return 0, "\n".join("configmap/" + name for name in names)
        return fake(argv, stdin_text, timeout)
    published = discovery_cli.publish(root, runner, plan["version"], plan["digest"], env={},
        clock=lambda: 10, sleep=lambda seconds: pytest.fail("unexpected wait"), wall=lambda: 1761000000)
    assert published["status"] == "published_pending", published
    expected = {key: fake.cm["data"][key] for key in discovery_cli.KEYS}
    assert expected["enabled_engines"] == ("mysql" if "mysql" in engines else "none")
    assert yaml.safe_load(expected["accounts.yaml"])["accounts"][0]["excluded_identifiers"] == ["scoped-db"]
    assert expected["excluded_identifiers"] == "db-skip\n"
    helper.preflight(data, config, generated, client_factory=lambda: old_client())
    before_config = config.read_bytes()
    result = discovery_rerun(tmp_path, root, data, config, generated)
    assert result.returncode == 0, result.stderr
    actual = {key: (tmp_path / key).read_text(encoding="utf-8") for key in discovery_cli.KEYS}
    assert actual == expected
    assert config.read_bytes() == before_config


@pytest.mark.parametrize("exclusion", ["999999999999:ap-northeast-2:db", ACCOUNT + ":" + REGION + ":db"])
def test_discovery_content_invalid_before_preflight_client(tmp_path, monkeypatch, exclusion):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    node = {"enabled_engines": [], "accounts": [{"account_id": ACCOUNT, "role_arn": "",
        "regions": [REGION, "us-east-1"], "description": "Central scope"}],
        "excluded_identifiers": [exclusion]}
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG, node))
    with pytest.raises(pub.PublicationError, match="redeploy_discovery_scoped_exclusion_"):
        helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
    assert not list(generated.iterdir())


@pytest.mark.parametrize("mutation", ["overlay", "config"])
def test_discovery_rerun_rechecks_inputs_after_iam_before_kubectl(tmp_path, monkeypatch, mutation):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    node = {"enabled_engines": [], "accounts": [], "excluded_identifiers": []}
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG, node))
    helper.preflight(data, config, generated, client_factory=lambda: old_client())
    if mutation == "overlay":
        changed = helper.discovery.render(CONFIG, dict(node, enabled_engines=["mysql"]))
        path = root / pub.DISCOVERY_PATH
    else:
        changed = yaml.safe_dump(dict(CONFIG, monitoring={"auto_discovery": {"enabled_engines": ["redis"]}}))
        path = config
    payload = put(tmp_path, "changed-input.txt", changed)
    hook = f"_auto_discovery_iam(){{ cp '{payload.as_posix()}' '{path.as_posix()}'; }}"
    result = discovery_rerun(tmp_path, root, data, config, generated, iam_hook=hook)
    assert result.returncode != 0
    assert "중앙 discovery 재배포 입력 검증 실패" in result.stderr
    assert not (tmp_path / "kubectl.log").exists()


def test_bound_missing_isolated_yaml_fails_before_eks(tmp_path, monkeypatch):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    phase = script.split("    # Phase 2: Infrastructure / 인프라 배포", 1)[1].split("    setup_namespace\n", 1)[0]
    guard = "\n".join(extract_shell_function(script, name) for name in ("_redeploy_release_paths_safe", "_redeploy_python"))
    shell_data = f"/{data.drive[0].lower()}{data.as_posix()[2:]}" if data.drive else data.as_posix()
    shell = ("set -euo pipefail\n"
        + f"SCRIPT_DIR='{(ROOT / 'installer').as_posix()}'\nCONSOLE_DATA_DIR='{shell_data}'\n"
        + f"CONFIG_FILE='{config.as_posix()}'\nDBOPS_CENTRAL_WORKSPACE='{str(root)}'\n"
        + f"CAPTURE='{tmp_path.as_posix()}'\n"
        + 'log_error(){ echo "$*" >&2; }; python3(){ printf "%s\\n" "$*" > "$CAPTURE/python-argv"; return 1; };\n'
        + 'deploy_eks_cluster(){ echo forbidden > "$CAPTURE/eks-write"; };\n'
        + guard + "\nmain_probe(){\n" + phase + "\n}\nmain_probe\n")
    harness = put(tmp_path, "missing-yaml.sh", shell)
    bash = _resolve_bash()
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    assert result.returncode != 0
    assert "격리 Python의 PyYAML" in result.stderr
    assert "-I -B -c import yaml" in (tmp_path / "python-argv").read_text()
    assert not (tmp_path / "eks-write").exists()


@pytest.mark.parametrize("configured,expected", [({}, "mysql postgresql"),
    (None, "mysql postgresql"), ({"enabled_engines": []}, "none"),
    ({"enabled_engines": ["redis"]}, "redis")])
def test_discovery_scope_only_uses_installer_config_and_private_data(tmp_path, monkeypatch, configured, expected):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    put(data, "config.yaml", yaml.safe_dump(dict(CONFIG, monitoring={"auto_discovery": configured})))
    node = {"accounts": [], "excluded_identifiers": ["db-skip"]}
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG, node))
    helper.preflight(data, config, generated, client_factory=lambda: old_client())
    output = generated / helper.discovery_data(data, config, generated)
    assert output.parent == generated and output.name.startswith("central-discovery-")
    assert sorted(path.name for path in output.iterdir()) == ["accounts.yaml", "enabled_engines", "excluded_identifiers"]
    assert (output / "enabled_engines").read_text() == expected
    assert (output / "excluded_identifiers").read_text() == "db-skip\n"
    assert yaml.safe_load((output / "accounts.yaml").read_text())["accounts"][0]["account_id"] == ACCOUNT
    if os.name != "nt":
        assert output.stat().st_mode & 0o777 == 0o700
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in output.iterdir())


def test_discovery_without_overlay_is_unchanged_and_drift_is_not_absent(tmp_path, monkeypatch):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    helper.preflight(data, config, generated, client_factory=lambda: old_client())
    before = {path.name: path.read_bytes() for path in generated.iterdir()}
    assert helper.discovery_data(data, config, generated) == "unchanged"
    assert {path.name: path.read_bytes() for path in generated.iterdir()} == before
    overlay = put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG,
        {"enabled_engines": [], "accounts": [], "excluded_identifiers": []}))
    helper.preflight(data, config, generated, client_factory=lambda: old_client())
    overlay.unlink()
    with pytest.raises(pub.PublicationError, match="redeploy_sources_changed"):
        helper.discovery_data(data, config, generated)
    assert not list(generated.glob("central-discovery-*"))


@pytest.mark.parametrize("failure", ["write", "readback", "drift"])
def test_discovery_data_failure_cleans_only_its_private_outputs(tmp_path, monkeypatch, failure):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG,
        {"enabled_engines": [], "accounts": [], "excluded_identifiers": []}))
    helper.preflight(data, config, generated, client_factory=lambda: old_client())
    original_read = helper.read_file
    def read(path, *args, **kwargs):
        raw = original_read(path, *args, **kwargs)
        if Path(path).name == "accounts.yaml" and Path(path).parent.name.startswith("central-discovery-"):
            if failure == "readback":
                return b"changed"
            if failure == "drift":
                config.write_bytes(config.read_bytes() + b"\n")
        return raw
    monkeypatch.setattr(helper, "read_file", read)
    if failure == "write":
        original_open = helper.os.open
        def open_file(path, *args, **kwargs):
            if Path(path).name == "accounts.yaml":
                raise PermissionError("offline injected")
            return original_open(path, *args, **kwargs)
        monkeypatch.setattr(helper.os, "open", open_file)
    with pytest.raises((pub.PublicationError, OSError)):
        helper.discovery_data(data, config, generated)
    assert sorted(path.name for path in generated.iterdir()) == [helper.STATE]


def test_discovery_workspace_planner_changed_never_executes_sentinel(tmp_path, monkeypatch):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG,
        {"enabled_engines": [], "accounts": [], "excluded_identifiers": []}))
    sentinel = tmp_path / "executed"
    put(root, "scripts/central-target-sync.py", f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n")
    with pytest.raises(pub.PublicationError, match="central_workspace_release_changed"):
        helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
    assert not sentinel.exists() and not list(generated.iterdir())


def test_redeploy_python_isolated_flags_ignore_pythonpath_poison(tmp_path, monkeypatch):
    release = tmp_path / "release"
    library = release / "scripts/lib"
    library.mkdir(parents=True)
    poison = tmp_path / "poison"
    sentinel = tmp_path / "poison-executed"
    put(poison, "yaml.py", f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\nraise RuntimeError('poison')\n")
    probe = put(library, "probe.py", "import json,site,sys,yaml\nprint(json.dumps({'isolated':sys.flags.isolated,'no_bytecode':sys.flags.dont_write_bytecode,'cache':sys.pycache_prefix,'yaml':yaml.__file__,'prefix':sys.prefix,'base_prefix':sys.base_prefix,'user_site':site.ENABLE_USER_SITE}))\n")
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    shell = ("set -euo pipefail\n" + f"_redeploy_release='{release.as_posix()}'\n"
        + f"python3(){{ '{sys.executable.replace(chr(92), '/')}' \"$@\"; }}\n"
        + extract_shell_function(script, "_redeploy_python")
        + f"\n_redeploy_python '{probe.as_posix()}'\n")
    harness = put(tmp_path, "isolated-python.sh", shell)
    bash = _resolve_bash()
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(poison), "PYTHONIOENCODING": "utf-8"}, timeout=30)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["isolated"] == report["no_bytecode"] == 1
    assert report["cache"] and report["user_site"] is False
    assert Path(report["yaml"]).resolve() == Path(yaml.__file__).resolve()
    assert not sentinel.exists() and not list(library.rglob("*.pyc"))



def test_discovery_null_monitoring_matches_missing_config(tmp_path, monkeypatch):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    put(data, "config.yaml", yaml.safe_dump(dict(CONFIG, monitoring=None)))
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG,
        {"accounts": [], "excluded_identifiers": []}))
    assert helper.preflight(data, config, generated, client_factory=lambda: old_client())
    output = generated / helper.discovery_data(data, config, generated)
    assert (output / "enabled_engines").read_text(encoding="utf-8") == "mysql postgresql"
    assert sorted(path.name for path in output.iterdir()) == ["accounts.yaml", "enabled_engines", "excluded_identifiers"]


@pytest.mark.parametrize("monitoring", [[], False, {"auto_discovery": []},
    {"auto_discovery": False}, {"auto_discovery": {"enabled_engines": None}},
    {"auto_discovery": {"enabled_engines": ["mysql", "mysql"]}}])
def test_discovery_invalid_config_never_reaches_client(tmp_path, monkeypatch, monitoring):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    put(data, "config.yaml", yaml.safe_dump(dict(CONFIG, monitoring=monitoring)))
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG,
        {"accounts": [], "excluded_identifiers": []}))
    with pytest.raises(pub.PublicationError, match="redeploy_discovery_invalid"):
        helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
    assert not list(generated.iterdir())


@pytest.mark.parametrize("fault", [SyntaxError, AttributeError, RuntimeError, SystemExit, "missing", "desired"])
def test_discovery_planner_fault_has_fixed_code_before_client(tmp_path, monkeypatch, capsys, fault):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG,
        {"accounts": [], "excluded_identifiers": []}))
    original = helper.runpy.run_path
    if fault == "missing":
        monkeypatch.setattr(helper.runpy, "run_path", lambda *args, **kwargs: {})
    elif fault == "desired":
        planner = original(str(ROOT / "scripts/central-target-sync.py"), run_name="_dbops_redeploy_discovery")
        def bad_desired(*args):
            raise AttributeError("injected planner error")
        monkeypatch.setattr(helper.runpy, "run_path", lambda *args, **kwargs: dict(planner, _desired=bad_desired))
    else:
        def bad_runpy(*args, **kwargs):
            raise fault("injected planner error")
        monkeypatch.setattr(helper.runpy, "run_path", bad_runpy)
    with pytest.raises(pub.PublicationError, match="^redeploy_discovery_planner_unavailable$"):
        helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
    assert helper.main(["preflight", "--installer-data", str(data), "--config", str(config),
                        "--generated", str(generated)]) == 2
    captured = capsys.readouterr()
    assert captured.err.strip() == "dbops_redeploy: fail-closed: redeploy_discovery_planner_unavailable"
    assert "Traceback" not in captured.err and captured.out == ""
    assert not list(generated.iterdir())


@pytest.mark.parametrize("code,expected", [("scoped_exclusion_unmatched", "scoped_exclusion_unmatched"),
    ("unrecognized_code", "invalid")])
def test_discovery_planner_content_errors_keep_known_codes(tmp_path, monkeypatch, code, expected):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG,
        {"accounts": [], "excluded_identifiers": []}))
    original = helper.runpy.run_path
    planner = original(str(ROOT / "scripts/central-target-sync.py"), run_name="_dbops_redeploy_discovery")
    def invalid_content(*args):
        raise planner["PubError"](code)
    monkeypatch.setattr(helper.runpy, "run_path", lambda *args, **kwargs: dict(planner, _desired=invalid_content))
    with pytest.raises(pub.PublicationError, match="^redeploy_discovery_" + expected + "$"):
        helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
    assert not list(generated.iterdir())



@pytest.mark.parametrize("shape", [None, {}, {"data": {}}, {"data": None}])
def test_discovery_planner_invalid_shape_has_fixed_code(tmp_path, monkeypatch, shape):
    root, data, config, generated = bind_fixture(tmp_path, monkeypatch)
    put(root, pub.DISCOVERY_PATH, helper.discovery.render(CONFIG,
        {"accounts": [], "excluded_identifiers": []}))
    planner = helper.runpy.run_path(str(ROOT / "scripts/central-target-sync.py"),
                                    run_name="_dbops_redeploy_discovery")
    monkeypatch.setattr(helper.runpy, "run_path", lambda *args, **kwargs: dict(planner, _desired=lambda *args: shape))
    with pytest.raises(pub.PublicationError, match="^redeploy_discovery_invalid$"):
        helper.preflight(data, config, generated, client_factory=lambda: pytest.fail("client called"))
    assert not list(generated.iterdir())


@pytest.mark.parametrize("layout", ["linked", "real", "linked-into-workspace"])
def test_generated_folder_reaches_helper_resolved(tmp_path, layout):
    """F-D1-3: the unified host links installer/.generated to its state folder; the helper needs a real folder."""
    script = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    phase = script.split("    # Phase 2: Infrastructure / 인프라 배포", 1)[1].split("    setup_namespace\n", 1)[0]
    release = tmp_path / "release"
    installer = release / "installer"
    installer.mkdir(parents=True)
    (release / "scripts/lib").mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if layout == "real":
        state = installer / ".generated"
        state.mkdir()
    else:
        state = workspace / "generated" if layout == "linked-into-workspace" else tmp_path / "host/installer-generated"
        state.mkdir(parents=True)
        try:
            (installer / ".generated").symlink_to(state, target_is_directory=True)
        except OSError:
            pytest.skip("symlink privilege unavailable")
    data = tmp_path / "data"
    put(data, "central-binding.json", "{}")
    config = put(data, "config.yaml", yaml.safe_dump(CONFIG))
    calls = tmp_path / "calls.log"

    def posix(path):
        return f"/{path.drive[0].lower()}{path.as_posix()[2:]}" if path.drive else path.as_posix()

    bash = _resolve_bash()
    shell = ("set -euo pipefail\n"
             + f"SCRIPT_DIR='{posix(installer)}'\nCONSOLE_DATA_DIR='{posix(data)}'\nCONFIG_FILE='{posix(config)}'\n"
             + f"DBOPS_CENTRAL_WORKSPACE='{posix(workspace)}'\nCALLS='{posix(calls)}'\n"
             + "deploy_eks_cluster(){ :; }; setup_namespace(){ :; }; _redeploy_release_paths_safe(){ :; }\n"
             + "log_error(){ echo \"$*\" >&2; }; python3(){ return 0; }\n"
             + "_redeploy_python(){ printf '%s\\n' \"$@\" > \"$CALLS\"; echo bound; }\n"
             + "main_probe(){\n" + phase + "\n    setup_namespace\n    echo \"generated=$DBOPS_REDEPLOY_GENERATED\"\n}\n"
             + "main_probe\n")
    harness = put(tmp_path, "generated-link.sh", shell)
    result = _run_command([bash, str(harness)], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
    if layout == "linked-into-workspace":
        assert result.returncode != 0
        assert "generated 폴더가 없거나 workspace와 겹칩니다" in result.stderr
        assert not calls.exists()
        return
    assert result.returncode == 0, result.stderr
    args = calls.read_text(encoding="utf-8").splitlines()
    assert args[1] == "preflight"
    assert args[args.index("--generated") + 1] == posix(state.resolve())
    assert result.stdout.strip().endswith("generated=" + posix(state.resolve()))
