"""No AWS calls: the host's default wiring of reports, diagnosis, approvals and independent approval."""
import importlib.util
import json
from pathlib import Path

UNIFIED = Path(__file__).parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wiring = _load("runtime_wiring_tested", UNIFIED / "runtime_wiring.py")
launcher = _load("unified_launcher_wiring", UNIFIED / "run.py")

LIVE = ["--enable-live", "--health-region", "ap-northeast-2", "--health-cluster-name", "c",
        "--health-workspace-id", "ws-12345678"]
EKS = ["--enable-live", "--health-region", "ap-northeast-2", "--health-cluster-name", "c",
       "--health-prometheus-namespace", "db-monitoring", "--health-prometheus-service", "prometheus-server",
       "--health-prometheus-port", "80", "--health-prometheus-local-port", "19191",
       "--health-prometheus-single-cluster"]


def managed_doc(**extra):
    return {"schema_version": 1, "account_id": "123456789012", "region": "ap-northeast-2", "model_id": "m",
            "amp_workspace_id": "ws-12345678", "targets": [], **extra}


def test_report_folder_is_passed_by_default_and_noted(tmp_path):
    options, notes = wiring.host_options(tmp_path, [], [], env={})
    assert options == ["--action-report-dir", str(tmp_path / "action-reports")]
    assert (tmp_path / "action-reports").is_dir()
    assert any("호스트 폴더만" in note for note in notes)


def test_operator_report_dir_is_kept_and_not_duplicated(tmp_path):
    live, always = wiring.split_explicit(["--action-report-dir", "/x", "--enable-live-writes"])
    assert live == ["--enable-live-writes"] and always == ["--action-report-dir", "/x"]
    options, _ = wiring.host_options(tmp_path, [], always, env={})
    assert "--action-report-dir" not in options


def test_s3_prefix_replaces_the_folder_and_bad_values_are_rejected(tmp_path):
    options, notes = wiring.host_options(tmp_path, [], [], env={wiring.S3_ENV: "s3://my-bucket/action-reports/"})
    assert options == [] and any("S3" in n for n in notes)
    rest, uri, problem = wiring.extract_s3(["--enable-live-writes", "--action-report-s3", "s3://b-1/x/"])
    assert (rest, uri, problem) == (["--enable-live-writes"], "s3://b-1/x/", None)
    assert wiring.extract_s3(["--action-report-s3", "http://evil/"])[2]
    assert wiring.extract_s3(["--action-report-s3"])[2]
    options, notes = wiring.host_options(tmp_path, [], [], env={wiring.S3_ENV: "bad"})
    assert "--action-report-dir" in options and any("형식" in n for n in notes)


def test_independent_options_survive_without_an_installation():
    live, always = wiring.split_explicit(["--require-independent-approval", "--enable-live-writes"])
    assert live == ["--enable-live-writes"] and always == ["--require-independent-approval"]


def test_approval_table_is_never_invented(tmp_path):
    _, notes = wiring.host_options(tmp_path, LIVE, [], env={})
    assert any("승인 테이블: 미구성" in note for note in notes)
    _, notes = wiring.host_options(tmp_path, LIVE + ["--execution-region", "r", "--approval-table", "t"], [], env={})
    assert not any("미구성" in n and "승인" in n for n in notes)
    assert wiring.check_explicit(["--approval-table", "t"])
    assert wiring.check_explicit(["--approval-table", "t", "--execution-region", "r"]) is None


def test_diagnosis_needs_live_a_file_and_the_same_source(tmp_path):
    options, notes = wiring.host_options(tmp_path, [], [], env={})
    assert "--diagnosis-config" not in options and any("진단" in n for n in notes)
    options, notes = wiring.host_options(tmp_path, LIVE, [], env={})
    assert "--diagnosis-config" not in options and any("diagnosis.json" in n for n in notes)
    (tmp_path / "diagnosis.json").write_text(json.dumps(managed_doc()))
    options, _ = wiring.host_options(tmp_path, LIVE, [], env={})
    assert options[-2:] == ["--diagnosis-config", str(tmp_path / "diagnosis.json")]
    other = managed_doc(amp_workspace_id="ws-99999999")
    (tmp_path / "diagnosis.json").write_text(json.dumps(other))
    options, notes = wiring.host_options(tmp_path, LIVE, [], env={})
    assert "--diagnosis-config" not in options and any("워크스페이스" in n for n in notes)


def test_diagnosis_with_cluster_prometheus_requires_the_forwarded_port(tmp_path):
    doc = {"schema_version": 1, "account_id": "123456789012", "region": "ap-northeast-2", "model_id": "m",
           "metrics_backend": "eks", "prometheus_namespace": "db-monitoring", "prometheus_service": "prometheus-server",
           "prometheus_port": 80, "targets": []}
    assert wiring.diagnosis_problem(doc, EKS)
    assert wiring.diagnosis_problem({**doc, "prometheus_local_port": 19191}, EKS) is None
    assert wiring.diagnosis_problem({**doc, "prometheus_local_port": 19000}, EKS)


def test_unusable_diagnosis_document_is_reported_not_passed(tmp_path):
    (tmp_path / "diagnosis.json").write_text(json.dumps(managed_doc()))

    def reject(_document):
        raise ValueError("contract")
    options, notes = wiring.host_options(tmp_path, LIVE, [], env={}, validate=reject)
    assert "--diagnosis-config" not in options and any("미구성" in n for n in notes)
    (tmp_path / "diagnosis.json").write_text("{not json")
    options, notes = wiring.host_options(tmp_path, LIVE, [], env={})
    assert "--diagnosis-config" not in options


class FakeLib:
    def __init__(self, bound):
        self.bound = bound

    def fingerprint(self, *_):
        return "f"

    def bind(self, *_):
        return {"bound": self.bound}

    def connection(self, binding, explicit, metrics_source=None):
        # same rule as central_workspace.connection: no installation => every explicit option is dropped
        if not binding["bound"]:
            return {"options": [], "source": "none", "reason": "no installation", "forward": None,
                    "cluster": None, "region": None}
        return {"options": list(LIVE) + list(explicit), "source": "stack", "reason": "bound",
                "forward": None, "cluster": "c", "region": "ap-northeast-2"}


def binding(tmp_path, bound, explicit):
    return launcher.CentralBinding(FakeLib(bound), tmp_path / "ws", tmp_path, explicit, None, {},
                                   wiring=wiring, validate=None)


def test_strict_approval_option_survives_when_nothing_is_installed(tmp_path):
    plan = binding(tmp_path, False, ["--require-independent-approval", "--enable-live-writes"]).decide()
    assert "--require-independent-approval" in plan["options"]
    assert "--enable-live-writes" not in plan["options"]
    assert "--action-report-dir" in plan["options"]
    assert plan["live"] is False


def test_bound_plan_carries_reports_and_the_operator_options(tmp_path):
    (tmp_path / "diagnosis.json").write_text(json.dumps(managed_doc()))
    plan = binding(tmp_path, True, ["--require-independent-approval", "--enable-live-writes"]).decide()
    options = plan["options"]
    assert options.count("--require-independent-approval") == 1
    assert "--enable-live-writes" in options and "--diagnosis-config" in options
    assert "미구성" in plan["reason"] and plan["live"] is True


def test_a_new_diagnosis_file_restarts_central(tmp_path):
    b = binding(tmp_path, True, [])
    b.decide()
    assert not b.changed()
    (tmp_path / "diagnosis.json").write_text("{}")
    assert b.changed()


def test_installation_change_during_decision_is_not_absorbed(tmp_path):
    class ChangingLib(FakeLib):
        def __init__(self):
            super().__init__(False)
            self.version = "before"

        def fingerprint(self, *_):
            return self.version

        def bind(self, *_):
            self.version = "after"
            return {"bound": False}

    b = launcher.CentralBinding(ChangingLib(), tmp_path / "ws", tmp_path, [], None, {}, wiring=wiring)
    b.decide()
    assert b.changed()
    b.decide()
    assert not b.changed()


def test_launcher_allows_the_new_options():
    assert "--require-independent-approval" in launcher.CENTRAL_ALLOWED
    assert "--action-report-s3" in launcher.CENTRAL_ALLOWED


class FakeCfn:
    def __init__(self, exports=None, fail=False):
        self.exports, self.fail, self.calls = exports or [], fail, 0

    def list_exports(self, **kw):
        self.calls += 1
        if self.fail:
            raise RuntimeError("denied")
        return {"Exports": self.exports}


def test_resolver_reads_only_the_exact_export():
    cfn = FakeCfn([{"Name": "dev-ApprovalTableX", "Value": "wrong"}, {"Name": "dev-ApprovalTable", "Value": "dev-approvals"}])
    assert wiring.ApprovalResolver("dev", "ap-northeast-2", client=cfn).refresh() == "dev-approvals"


def test_resolver_absent_or_failed_export_is_unconfigured():
    r = wiring.ApprovalResolver("dev", "ap-northeast-2", client=FakeCfn([{"Name": "other-ApprovalTable", "Value": "x"}]))
    assert r.refresh() == "" and "미구성" in r.note or r.note
    f = wiring.ApprovalResolver("dev", "ap-northeast-2", client=FakeCfn(fail=True))
    assert f.refresh() == "" and "미구성" in f.note


def test_resolver_caches_for_ttl():
    now = [0.0]
    cfn = FakeCfn([{"Name": "dev-ApprovalTable", "Value": "t"}])
    r = wiring.ApprovalResolver("dev", "r", client=cfn, clock=lambda: now[0])
    r.refresh(); r.refresh()
    assert cfn.calls == 1
    now[0] = 301
    r.refresh()
    assert cfn.calls == 2


class PinLib(FakeLib):
    def __init__(self, result):
        super().__init__(True)
        self.result = result

    def connection(self, binding, explicit, metrics_source=None):
        return {"options": list(LIVE), "source": "installation", "reason": "bound", "forward": None,
                "cluster": "c", "region": "ap-northeast-2"}

    def kubeconfig_command(self, *a):
        return ["true"]

    def ensure_kube_pin(self, workspace, kubeconfig, cluster, region):
        return self.result


def _pinned(tmp_path, result):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "central-kube").mkdir()
    (tmp_path / "central-kube" / "ap-northeast-2--c").write_text("k")
    return launcher.CentralBinding(PinLib(result), tmp_path / "ws", tmp_path, [], None, {},
                                   wiring=wiring, validate=None).decide()


def test_manual_host_rejects_daily_publish_without_a_bound_pin():
    previous = {"KUBECONFIG": "operator-manual", "DBOPS_KUBE_PIN_FILE": "ambient-pin",
                "DBOPS_KUBE_PIN_REJECTED": "0"}
    env = launcher.manual_central_environment(previous, ["운영 조회 미구성"])
    assert env["KUBECONFIG"] == "operator-manual"
    assert "DBOPS_KUBE_PIN_FILE" not in env
    assert env["DBOPS_KUBE_PIN_REJECTED"] == "1"
    assert "통합 바인딩 경로(--central-bind-installer)" in env["DBOPS_CENTRAL_CONNECTION_NOTE"]
    assert previous["DBOPS_KUBE_PIN_FILE"] == "ambient-pin"


def test_pin_file_is_handed_to_central(tmp_path):
    plan = _pinned(tmp_path, (tmp_path / "ws/.dbops-state/kube-pin.env", ""))
    assert plan["pin"].endswith("kube-pin.env") and plan["kubeconfig"]
    assert launcher.central_environment({}, plan)["DBOPS_KUBE_PIN_FILE"] == plan["pin"]


def test_pin_failure_withholds_the_kubeconfig_with_a_fixed_reason(tmp_path):
    plan = _pinned(tmp_path, (None, "server 불일치"))
    assert plan["kubeconfig"] is None and "pin" not in plan
    assert "클러스터 고정(pin) 검증 실패: server 불일치" in plan["reason"]
    env = launcher.central_environment({"KUBECONFIG": "old-live", "DBOPS_KUBE_PIN_FILE": "old-pin"}, plan)
    assert env["KUBECONFIG"] == "/dev/null/dbops-kube-pin-rejected"
    assert env["DBOPS_KUBE_PIN_FILE"] == "/dev/null/dbops-kube-pin-rejected"
    assert env["DBOPS_KUBE_PIN_REJECTED"] == "1"



def test_bound_daily_publish_only_accepts_current_installation_pin(tmp_path):
    old_pin = tmp_path / "ws/.dbops-state/kube-pin.env"
    old_pin.parent.mkdir(parents=True)
    old_pin.write_text("old installation pin")
    ambient = {"KUBECONFIG": "operator-manual", "DBOPS_KUBE_PIN_FILE": str(old_pin),
               "DBOPS_KUBE_PIN_REJECTED": "0"}
    valid = _pinned(tmp_path / "valid", (tmp_path / "valid/ws/.dbops-state/kube-pin.env", ""))
    env = launcher.central_environment(ambient, valid)
    assert env["KUBECONFIG"] == valid["kubeconfig"]
    assert env["DBOPS_KUBE_PIN_FILE"] == valid["pin"]
    assert "DBOPS_KUBE_PIN_REJECTED" not in env

    rejected = _pinned(tmp_path / "rejected", (None, "pin mismatch"))
    env = launcher.central_environment(ambient, rejected)
    assert env["DBOPS_KUBE_PIN_REJECTED"] == "1"
    assert env["KUBECONFIG"] == "/dev/null/dbops-kube-pin-rejected"
    assert env["DBOPS_KUBE_PIN_FILE"] == "/dev/null/dbops-kube-pin-rejected"

    for source in ("stack", "none"):
        for extra in ({}, {"pin": str(old_pin), "kubeconfig": "operator-manual"}):
            plan = {"source": source, "reason": "offline", **extra}
            env = launcher.central_environment(ambient, plan)
            assert env["DBOPS_KUBE_PIN_REJECTED"] == "1"
            assert "DBOPS_KUBE_PIN_FILE" not in env
            assert env["KUBECONFIG"] == "operator-manual"
    assert ambient["DBOPS_KUBE_PIN_FILE"] == str(old_pin)
