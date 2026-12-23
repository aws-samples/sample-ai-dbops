"""No AWS: diagnosis is generated only from the operator's explicit management.yaml and the installer binding."""
import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

UNIFIED = Path(__file__).parents[1]
ROOT = UNIFIED.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wiring = _load("runtime_wiring_generation", UNIFIED / "runtime_wiring.py")
launcher = _load("unified_launcher_generation", UNIFIED / "run.py")

EKS = ["--enable-live", "--health-region", "ap-northeast-2", "--health-cluster-name", "c",
       "--health-prometheus-namespace", "db-monitoring", "--health-prometheus-service", "prometheus-server",
       "--health-prometheus-port", "80", "--health-prometheus-local-port", "19191",
       "--health-prometheus-single-cluster"]
TARGETS = [{"id": "my", "engine": "mysql", "labels": {"db_instance": "m1"}},
           {"id": "pg", "engine": "postgresql", "labels": {"db_instance": "p1"}},
           {"id": "ms", "engine": "sqlserver", "labels": {"db_instance": "s1"}},
           {"id": "vk", "engine": "redis", "labels": {"db_instance": "v1"}},
           {"id": "ora", "engine": "oracle", "labels": {"db_instance": "o1"}}]


@pytest.fixture(autouse=True)
def _clean_modules():
    yield
    for name in [n for n in sys.modules if n == "dbops_management" or n.startswith("dbops_management.")]:
        del sys.modules[name]


def management(**over):
    doc = {"edition": "production", "account_id": "123456789012", "region": "ap-northeast-2",
           "namespace": "db-monitoring", "metrics_backend": "eks", "prometheus_namespace": "db-monitoring",
           "eks_cluster_name": "c", "service_account": "dbops-console",
           "role_arn": "arn:aws:iam::123456789012:role/r", "storage_class": "gp3", "state_storage": "5Gi",
           "ecr_repository": "dbops-console", "ownership_tags": {"dbops.aws/component": "management-console",
                                                                "dbops.aws/environment": "production"},
           "manual_ai": {"enabled": True, "model_id": "anthropic.claude-3-5-sonnet-20241022-v2:0"},
           "diagnosis": {"targets": TARGETS}, "automatic_analysis": {}}
    doc.update(over)
    return doc


def repo_with(tmp_path, doc, bound=True):
    repo = tmp_path / "repo"
    (repo / "scripts/lib").mkdir(parents=True)
    shutil.copytree(ROOT / "scripts/lib/dbops_management", repo / "scripts/lib/dbops_management",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "central-console/config").mkdir(parents=True)
    binding = {"bound": bound, "account_id": "123456789012", "region": "ap-northeast-2", "cluster": "c",
               "backend": "eks", "amp_workspace_id": None}
    (repo / "central-console/config/installation-binding.json").write_text(json.dumps(binding))
    if doc is not None:
        (repo / "management.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    return repo, state


def test_generates_all_five_sources_with_the_forwarded_port(tmp_path):
    repo, state = repo_with(tmp_path, management())
    status, _ = wiring.generate_diagnosis(state, repo, EKS)
    assert status == "generated"
    document = json.loads((state / "diagnosis.generated.json").read_text(encoding="utf-8"))
    assert document["prometheus_local_port"] == 19191 and document["metrics_backend"] == "eks"
    assert {t["engine"] for t in document["targets"]} == {"mysql", "postgresql", "sqlserver", "redis", "oracle"}
    status_doc = json.loads((state / "diagnosis-status.json").read_text(encoding="utf-8"))
    assert set(status_doc["sources"].values()) == {"configured"}
    options, notes = wiring.host_options(state, EKS, [], env={})
    assert "--diagnosis-config" in options and options[options.index("--diagnosis-config") + 1].endswith("diagnosis.generated.json")


def test_unused_source_is_reported_as_unconfigured(tmp_path):
    repo, state = repo_with(tmp_path, management(diagnosis={"targets": TARGETS[:2]}))
    wiring.generate_diagnosis(state, repo, EKS)
    sources = json.loads((state / "diagnosis-status.json").read_text(encoding="utf-8"))["sources"]
    assert sources["mysql"] == sources["postgresql"] == "configured"
    assert sources["oracle"] == sources["redis"] == sources["sqlserver"] == "미구성"


@pytest.mark.parametrize("doc,fragment", [
    (None, "management.yaml"),
    (management(manual_ai={"enabled": False, "disabled_reason": "model not chosen"}, diagnosis={}), "모델"),
    (management(manual_ai={"enabled": True, "model_id": ""}), "management.yaml"),
    (management(account_id="999999999999", role_arn="arn:aws:iam::999999999999:role/r"), "계정"),
    (management(region="us-east-1"), "리전"),
    (management(eks_cluster_name="other"), "클러스터"),
])
def test_no_guessing_blocks_with_a_reason_and_no_file(tmp_path, doc, fragment):
    repo, state = repo_with(tmp_path, doc)
    status, reason = wiring.generate_diagnosis(state, repo, EKS)
    assert status == "blocked" and fragment in reason
    assert not (state / "diagnosis.generated.json").exists()
    assert json.loads((state / "diagnosis-status.json").read_text(encoding="utf-8"))["state"] == "blocked"


def test_unbound_installation_is_blocked(tmp_path):
    repo, state = repo_with(tmp_path, management(), bound=False)
    assert wiring.generate_diagnosis(state, repo, EKS)[0] == "blocked"


def test_operator_written_file_is_never_replaced(tmp_path):
    repo, state = repo_with(tmp_path, management())
    (state / "diagnosis.json").write_text("{}", encoding="utf-8")
    assert wiring.generate_diagnosis(state, repo, EKS)[0] == "provided"
    assert not (state / "diagnosis.generated.json").exists()


def test_not_live_generates_nothing(tmp_path):
    repo, state = repo_with(tmp_path, management())
    assert wiring.generate_diagnosis(state, repo, [])[0] == "not_applicable"


def test_blocked_removes_a_stale_generated_file(tmp_path):
    repo, state = repo_with(tmp_path, management())
    wiring.generate_diagnosis(state, repo, EKS)
    (repo / "management.yaml").write_text(yaml.safe_dump(management(region="us-east-1")), encoding="utf-8")
    assert wiring.generate_diagnosis(state, repo, EKS)[0] == "blocked"
    assert not (state / "diagnosis.generated.json").exists()


def test_execution_values_come_only_from_explicit_keys(tmp_path):
    repo, _ = repo_with(tmp_path, management())
    assert wiring.management_execution(repo) is None
    block = {"console_execution_region": "ap-northeast-2", "aiops_approval_table": "dev-approvals"}
    repo2, _ = repo_with(tmp_path / "b", management(automatic_analysis=block))
    assert wiring.management_execution(repo2) == ("ap-northeast-2", "dev-approvals", "")
    block["aiops_execution_journal_log_group"] = "/aws/lambda/x"
    repo3, _ = repo_with(tmp_path / "c", management(automatic_analysis=block))
    assert wiring.management_execution(repo3)[2] == "/aws/lambda/x"


def test_management_execution_feeds_central_options(tmp_path):
    state = tmp_path
    options, notes = wiring.host_options(state, EKS, [], env={}, execution=("ap-northeast-2", "t-approvals", ""))
    assert options[options.index("--approval-table") + 1] == "t-approvals"
    assert "--journal-log-group" not in options
    off, _ = wiring.host_options(state, [], [], env={}, execution=("ap-northeast-2", "t-approvals", ""))
    assert "--approval-table" not in off


class _Dead:
    pid = 1

    def poll(self):
        return 0


class _Binding:
    def __init__(self):
        self.retry_at, self.clock, self.plans = None, (lambda: 100.0), []

    def changed(self):
        return True

    def decide(self):
        plan = {"options": ["--x"], "forward": None, "kubeconfig": None, "source": "stack"}
        self.plans.append(plan)
        return plan


class _Forward:
    def __init__(self):
        self.wanted = []

    def want(self, command):
        self.wanted.append(command)


def test_failed_central_restart_keeps_the_host_and_retries(monkeypatch):
    binding, forward, children = _Binding(), _Forward(), [_Dead(), "front"]

    def fails(plan):
        raise RuntimeError("did not start")

    plan, down = launcher.reconcile_central(binding, {"options": [], "forward": None, "kubeconfig": None},
                                            False, children, 0, fails, forward)
    assert down is True and binding.retry_at == 100.0 + launcher.CONNECTION_RETRY_SECONDS
    assert children[1] == "front"
    started = []
    plan, down = launcher.reconcile_central(binding, plan, True, children, 0,
                                            lambda p: started.append(p) or "child", forward)
    assert down is False and children[0] == "child" and len(started) == 1


def test_unchanged_connection_does_nothing():
    binding = _Binding()
    binding.changed = lambda: False
    plan, down = launcher.reconcile_central(binding, {"a": 1}, False, [], 0, None, _Forward())
    assert plan == {"a": 1} and down is False and binding.plans == []
