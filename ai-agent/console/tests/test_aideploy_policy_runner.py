"""Fake CloudFormation checks for the approved executor policy handoff."""
import hashlib
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import runner_kit as kit  # noqa: E402
from aideploy import runner  # noqa: E402


def policy_job(tmp_path, *, approved=True, existing=False):
    release = tmp_path / "release"
    (release / "ai-agent").mkdir(parents=True)
    (release / "ai-agent" / "deploy-common.sh").write_text("", encoding="utf-8")
    source = tmp_path / "src" / "ai-agent" / "executor" / "deploy.sh"
    source.parent.mkdir(parents=True)
    source.write_text("fake script\n", encoding="utf-8")
    state = tmp_path / "state"
    request = kit.deploy_request(state, release)
    policy = tmp_path / "approved.json"
    if approved:
        policy.write_bytes(b'{"schema":"dbops.console.activity_policies/v1","items":[]}')
        request["activity_policy"] = {"sha256": hashlib.sha256(policy.read_bytes()).hexdigest()}
    cfn = kit.FakeCfn()
    deployer = cfn.add("deployer")
    if existing:
        old = cfn.add("executor", parameters={"ActivityPolicyBundled": "yes"})
        request["expect"]["stack_ids"].update(deployer=deployer["stack_id"], executor=old["stack_id"])
        request["expect"]["started"] = ["deployer", "executor"]
    path = kit.write_request(state, request)
    clock = kit.FakeClock()
    job = runner._DeployJob(request, path, **kit.deps(cfn, clock=clock), cancel=None)
    job.role_arn = kit.SERVICE_ROLE
    job.token_expected = kit.REQUEST_ID
    job.activity_policy_file = policy
    job.ws = {"src": str(tmp_path / "src"), "bin": str(tmp_path / "bin"),
              "venv": str(tmp_path / "venv"), "venv_python": sys.executable,
              "python": sys.executable, "libexec": str(tmp_path / "libexec"),
              "real_aws": str(tmp_path / "fake-aws"), "aws_config": str(tmp_path / "config"),
              "aws_credentials": str(tmp_path / "credentials")}
    return job, cfn


def test_policy_runner_rejects_existing_bundle_before_deployer_update(tmp_path):
    job, cfn = policy_job(tmp_path, approved=False, existing=True)
    with pytest.raises(runner.StepFailed, match="정책 번들을 제거"):
        job._guard()
    assert not cfn.names_called("create_or_update")
    assert not (tmp_path / "state" / "results").exists()


@pytest.mark.parametrize("bundle, key_suffix, succeeds", [
    ("yes", "123456789abc", True), ("no", "123456789abc", False),
    ("yes", "invalid-key", False),
])
def test_policy_runner_requires_live_marker_and_request_code_key(tmp_path, bundle, key_suffix, succeeds):
    job, cfn = policy_job(tmp_path)
    captured = []

    def script(argv, env, cwd, watch=None):
        captured.append((argv, env, cwd))
        cfn.add("executor", parameters={"ActivityPolicyBundled": bundle,
                                        "CodeKey": f"executor/code/dbops-executor-{kit.REQUEST_ID}-{key_suffix}.zip"})
        return 0

    job._run_cmd = script
    if succeeds:
        job._script("executor")
        assert job.result["activity_policy_bundle"] == {
            "sha256": job.request["activity_policy"]["sha256"],
            "code_key": f"executor/code/dbops-executor-{kit.REQUEST_ID}-{key_suffix}.zip"}
    else:
        with pytest.raises(runner.StepFailed, match="정책 번들과 코드 키"):
            job._script("executor")
        assert "activity_policy_bundle" not in job.result
    assert len(captured) == 1
    assert captured[0][1]["ACTIVITY_POLICY_FILE"] == str(job.activity_policy_file)
    assert captured[0][1]["AI_DEPLOY_REQUEST_ID"] == kit.REQUEST_ID
    assert captured[0][0][0] == "bash"


def test_policy_runner_rechecks_snapshot_before_running_script(tmp_path):
    job, cfn = policy_job(tmp_path)
    job.activity_policy_file.write_bytes(b"changed after snapshot")
    with pytest.raises(runner.StepFailed, match="빌드 직전 승인 정책 스냅샷 해시"):
        job._script("executor")
    assert cfn.names_called("create_or_update") == []
    assert "activity_policy_bundle" not in job.result


def test_policy_runner_keeps_non_bundled_executor_environment_unchanged(tmp_path):
    job, _ = policy_job(tmp_path, approved=False)
    environment = job.script_env("executor")
    assert "ACTIVITY_POLICY_FILE" not in environment
    assert "AI_DEPLOY_REQUEST_ID" not in environment


@pytest.mark.parametrize("policy", [None, {}, {"sha256": "not-a-hash"}, {"sha256": "a" * 64, "extra": True}])
def test_policy_runner_rejects_bad_policy_request(tmp_path, policy):
    job, _ = policy_job(tmp_path, approved=False)
    job.request["activity_policy"] = policy
    with pytest.raises(ValueError, match="activity_policy"):
        runner.validate_request(job.request, kit.write_request(tmp_path / "state", job.request))
