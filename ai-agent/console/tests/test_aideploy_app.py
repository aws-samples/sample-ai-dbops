"""
aideploy/app.py 오프라인 시험: /api/ai-deploy/* 의 동작 (상태, 초안, 미리보기, 배포·제거 시작, 작업 종료 콜백, 가져오기, 연결 새로 고침).
AWS 호출 없음, 자식 프로세스 없음: 협력 객체는 모두 대역이다 (tests/fixtures_aideploy/app_kit.py). 상태 파일만 실제로 쓴다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_app.py
"""

import copy
import hashlib
import json
import re
import shutil
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import app_kit as kit  # noqa: E402
from aideploy import app as app_mod, contract, jobs as jobs_mod, link as link_mod  # noqa: E402

STATUS_KEYS = {"enabled", "can_deploy", "mode", "env_name", "region", "console_infra_prefix", "infra_prefix",
               "prefix_differs", "state", "stacks", "deployment", "activity_policy_bundle", "job", "connection", "actions", "retained"}
JOB = "20261118T031502Z-4d5e6f"


@pytest.fixture
def make(tmp_path, monkeypatch):
    """Kit 을 만드는 함수. 부를 때마다 새 디렉터리를 쓴다 (한 시험 안의 여러 콘솔이 상태를 나누지 않게)."""
    made = []

    def build(**options):
        made.append(1)
        return kit.Kit(tmp_path / f"console{len(made)}", monkeypatch, **options)
    return build


def policy_status_site(k, repo):
    source_repo = CONSOLE.parents[1]
    for relative in ("central-console/dbops_console", "central-console/data", "ai-agent/policy",
                     "ai-agent/security", "ai-agent/tools", "ai-agent/config"):
        shutil.copytree(source_repo / relative, repo / relative, ignore=shutil.ignore_patterns("__pycache__"))
    k.app.ctx["central_workspace"] = str(repo)
    installer = k.state_dir.parent / "installer"
    installer.mkdir(parents=True, exist_ok=True)
    k.app.ctx["installer_data"] = str(installer)
    (installer / "central-binding.json").write_text(
        json.dumps({"version": 1, "workspace": str(repo.resolve())}), encoding="utf-8")


def approve_policy(k, repo, raw, change_id="approved-1"):
    from aideploy import policy_bundle
    source = repo / policy_bundle.POLICY_REL
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    database = k.state_dir.parent / "central/console.sqlite3"
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE IF NOT EXISTS changes(id TEXT PRIMARY KEY, document TEXT NOT NULL)")
        db.execute("INSERT OR REPLACE INTO changes VALUES (?, ?)", (change_id, json.dumps({
            "section": "activity_policies", "status": "saved_local", "approved_by": "reviewer",
            "approved_at": "2026-12-01T00:00:00Z", "files": [{"path": policy_bundle.POLICY_REL,
                                                               "after_raw_sha256": digest}]})))
    return digest


def plant_workspace_python_sentinels(repo, sentinel):
    for relative in ("central-console/dbops_console/__init__.py", "ai-agent/security/console_policy.py"):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("from pathlib import Path\nPath(" + repr(str(sentinel)) + ").touch()\n", encoding="utf-8")


def old_job(request_id=kit.TOKEN, status="failed", kind="ai-deploy"):
    return {"id": "20261118T031400Z-0a0b0c", "kind": kind, "title": "AI 스택 배포", "argv": ["python", "/opt/x"],
            "status": status, "started": "2026-11-18T03:14:00Z", "ended": "2026-11-18T03:14:30Z", "exit_code": 1,
            "step": "[5/9] 진단 도구 · Gateway (gateway)", "pgid": 4141,
            "meta": {"action": "deploy", "by": kit.CALLER, "request_id": request_id}}


# ───────────────────────────── 상태 계산 (섹션 4.1 의 순서) ─────────────────────────────

def _state(stacks, record, running=None, kind=None):
    return app_mod.compute_state(stacks, contract.owners(stacks, kit.ENV, record), running, kind)


def test_app__state_table_follows_the_order_of_section_4_1():
    owned = kit.all_stacks()
    record = kit.record_for(owned)
    foreign = kit.stack("workflow", role=None)                        # 워크스테이션에서 배포한 스택: 서비스 역할이 없다
    # 1. 작업이 돌고 있으면 스택이 무엇이든 그 작업의 종류다. 잠금만 잡혀 있으면 busy
    assert _state(owned, record, JOB, "ai-deploy") == "deploying"
    assert _state(kit.no_stacks(), None, JOB, "ai-remove") == "removing"
    assert _state(kit.no_stacks(), None, "orphan") == "busy"
    # 2. 스택이 없다
    assert _state(kit.no_stacks(), None) == "not_deployed"
    assert _state(kit.no_stacks(), record) == "not_deployed"
    assert _state({**kit.no_stacks(), "appsignals_mcp": kit.stack("appsignals_mcp")}, None) == "not_deployed"
    # 3. 진행 중인 스택 (외부 스택이 섞여 있어도 먼저 busy)
    assert _state(kit.all_stacks(gateway=kit.stack("gateway", "UPDATE_IN_PROGRESS")), record) == "busy"
    assert _state(kit.all_stacks(gateway=kit.stack("gateway", "DELETE_IN_PROGRESS"), workflow=foreign), record) == "busy"
    # 4. 외부 스택: 그것뿐이면 external, 우리 것이 섞여 있으면 conflict
    assert _state({**kit.no_stacks(), "workflow": foreign}, None) == "external"
    assert _state(kit.all_stacks(workflow=foreign), record) == "conflict"
    assert _state(kit.all_stacks(workflow=foreign), None) == "conflict"          # unclaimed + external
    assert _state(kit.all_stacks(deployer=kit.stack("deployer", ours=False)), record) == "external"
    # 5. AWS 쪽 증거는 있는데 이 콘솔의 기록이 없거나 다르다
    assert _state(owned, None) == "recoverable"
    assert _state(owned, kit.record_for(owned, token=kit.OTHER_TOKEN)) == "recoverable"
    assert _state(kit.all_stacks(gateway=kit.stack("gateway", serial=2)), record) == "recoverable"
    # 6. 여섯 개가 모두 우리 것이고 완료 → deployed, 아니면 incomplete
    assert _state(owned, record) == "deployed"
    assert _state(kit.all_stacks(workflow=kit.stack("workflow", "UPDATE_ROLLBACK_COMPLETE")), record) == "deployed"
    assert _state(kit.all_stacks(gateway=kit.stack("gateway", "ROLLBACK_COMPLETE")), record) == "incomplete"
    assert _state(kit.all_stacks(workflow=None), record) == "incomplete"
    assert _state(kit.all_stacks(workflow=kit.stack("workflow", "UPDATE_ROLLBACK_FAILED")), record) == "incomplete"
    # 변경 세트만 만들어진 스택(REVIEW_IN_PROGRESS)은 진행 중이 아니다: 시작 기록이 있으면 우리 것이고 다시 만든다
    review = kit.all_stacks(workflow=kit.stack("workflow", "REVIEW_IN_PROGRESS", role=None, serial=3))
    started = copy.deepcopy(record)
    started["stack_ids"]["workflow"] = None
    assert _state(review, started) == "incomplete"
    started["started"].remove("workflow")
    assert _state(review, started) == "conflict"


# ───────────────────────────── GET status ─────────────────────────────

def test_app__status_not_deployed_has_the_documented_shape_and_touches_nothing(make):
    k = make()
    status, body, handler = k.get("status")
    assert status == 200 and set(body) == STATUS_KEYS and handler.close_connection is False
    assert (body["enabled"], body["can_deploy"], body["mode"], body["env_name"], body["region"]) == \
        (True, True, "local", kit.ENV, kit.REGION)
    assert (body["console_infra_prefix"], body["infra_prefix"], body["prefix_differs"]) == \
        (kit.CONSOLE_PREFIX, kit.CONSOLE_PREFIX, False)
    assert body["state"] == "not_deployed" and body["deployment"] is None and body["retained"] is None
    assert [row["key"] for row in body["stacks"]] == [*contract.MANAGED_KEYS, "appsignals_mcp"]
    assert body["stacks"][0] == {"key": "deployer", "name": "example-env-ai-deployer", "exists": False, "ownership": "absent"}
    assert body["stacks"][-1] == {"key": "appsignals_mcp", "name": "example-env-appsignals-mcp", "exists": False,
                                  "ownership": "absent", "managed": False}
    assert body["job"] == {"current": None, "orphan": False, "last": None}
    assert body["activity_policy_bundle"] == {"status": "unavailable", "sha256": None, "deployed_at": None}
    assert body["connection"] == {"ready": False, "targets": 0, "amp": False, "harness": False, "checked_at": None}
    assert body["actions"] == {"deploy": True, "remove": False, "reconnect": False, "recover": False,
                               "reasons": {"remove": app_mod.REASONS["nothing"], "reconnect": app_mod.REASONS["reconnect"]}}
    assert not k.state_dir.exists() and not k.state_dir.parent.exists()      # 디렉터리를 만들지 않는다
    assert k.link.reloads == [] and k.store.calls == [] and k.created_jobs == []
    assert sorted(k.cfn.calls) == sorted(contract.stack_name(kit.ENV, key) for key in (*contract.MANAGED_KEYS, "appsignals_mcp"))
    assert k.discovery.calls == []                                           # 상태 화면은 스택 7개만 읽는다


def test_app__status_deployed_matches_the_example_of_section_4_1(make):
    k = make(connected=True, jobs=True)
    record = k.deployed(workflow=None, executor=None, harness=None, gateway=kit.stack("gateway", "ROLLBACK_COMPLETE"))
    record.update(phase="failed", last_job=old_job()["id"])
    k.store._write("deployment.json", record)
    k.jobs.records.append(old_job())
    status, body, _ = k.get("status")
    assert status == 200 and body["state"] == "incomplete" and body["prefix_differs"] is True
    assert body["infra_prefix"] == kit.PREFIX and body["console_infra_prefix"] == kit.CONSOLE_PREFIX
    assert body["stacks"][1] == {"key": "bootstrap", "name": "example-env-bootstrap", "exists": True,
                                 "status": "CREATE_COMPLETE", "ownership": "owned", "updated": "2026-11-18T03:24:40Z"}
    assert body["stacks"][2]["status"] == "ROLLBACK_COMPLETE" and body["stacks"][2]["ownership"] == "owned"
    assert body["stacks"][3] == {"key": "harness", "name": "example-env-harness", "exists": False, "ownership": "absent"}
    assert body["deployment"] == {"id": kit.DEPLOYMENT, "generation": 1, "infra_mode": "existing", "phase": "failed",
                                  "recovered": False, "has_inputs": True, "created_at": "2026-11-18T03:15:00Z",
                                  "engines": ["postgresql", "mysql", "sqlserver"],
                                  "created_by": "cognito:operator@example.com#0a1b2c3d"}
    assert body["job"] == {"current": None, "orphan": False,
                           "last": {"id": "20261118T031400Z-0a0b0c", "kind": "ai-deploy", "status": "failed",
                                    "step": "[5/9] 진단 도구 · Gateway (gateway)", "started": "2026-11-18T03:14:00Z",
                                    "ended": "2026-11-18T03:14:30Z"}}
    assert body["connection"] == {"ready": True, "targets": 2, "amp": True, "harness": False, "checked_at": None}
    assert body["actions"] == {"deploy": True, "remove": True, "reconnect": False, "recover": False,
                               "reasons": {"reconnect": "AI 스택 배포가 끝난 뒤에 사용할 수 있습니다."}}
    assert not kit.leaks(body) and "stack_id" not in json.dumps(body)


@pytest.mark.parametrize("engines", [("mysql",), ("postgresql", "mysql"), ("sqlserver",)], ids="+".join)
def test_app__status_names_the_engines_the_deployment_uses(make, engines):
    """상태 화면은 이 배포가 쓰는 엔진을 알려 준다 (배포 뒤에는 바꿀 수 없는 값): 기록의 입력에서, 입력이 없으면 bootstrap 스택에서."""
    k = make(connected=True)
    record = k.deployed()
    record["inputs"]["engines"] = {engine: engine in engines for engine in contract.ENGINES}
    for engine in contract.ENGINES:
        if engine not in engines:
            record["inputs"]["databases"][engine] = ""
            record["inputs"]["master_secrets"][engine] = ""
    k.store._write("deployment.json", record)
    assert k.get("status")[1]["deployment"]["engines"] == list(engines)
    # 입력 없이 가져온 배포: bootstrap 스택의 Enable* 파라미터가 알려 준다
    record.update(inputs=None, recovered=True)
    k.store._write("deployment.json", record)
    k.cfn.stacks["bootstrap"]["parameters"] = {contract.ENABLE_PARAMETER[engine]: "true" if engine in engines else "false"
                                              for engine in contract.ENGINES}
    k.app._stacks_cache = None
    body = k.get("status")[1]
    assert body["deployment"]["has_inputs"] is False and body["deployment"]["engines"] == list(engines)


@pytest.mark.parametrize("user", ["installer", "viewer"])
@pytest.mark.parametrize("scene", ["no_state_dir", "deployed", "interrupted", "recoverable", "busy"])
def test_app__status_leaves_the_state_directory_byte_identical_and_never_reloads(make, scene, user):
    """설치 권한이 있든 없든 GET status 는 아무것도 쓰지 않고, 디렉터리를 만들지 않고, AI 연결을 다시 만들지 않는다."""
    k = make(mode="web", jobs=scene != "no_state_dir")
    if scene != "no_state_dir":
        record = k.deployed()
        if scene == "interrupted":       # 콘솔이 멈춰 러너가 죽었다: 기록은 deploying, 결과 파일은 running 인 채로 남았다
            record.update(phase="deploying", stack_ids={**record["stack_ids"], "workflow": None},
                          started=[key for key in record["started"] if key != "workflow"])
            k.store._write("deployment.json", record)
            steps = [{"id": key, "title": key, "status": "succeeded", "stack": {"name": key, "stack_id": kit.stack_id(key)}}
                     for key in contract.MANAGED_KEYS if key != "workflow"]
            steps.append({"id": "workflow", "title": "workflow", "status": "running", "stack": None})
            k.store.write_result(kit.result_for(kit.TOKEN, status="running", steps=steps))
            k.cfn.stacks["workflow"] = kit.stack("workflow", "REVIEW_IN_PROGRESS", role=None, serial=5)
            k.jobs.records.append(old_job(status="interrupted"))
        if scene == "recoverable":       # 다른 콘솔이 마지막으로 작업했다: 배포 스택의 토큰이 이 콘솔의 기록에 없다
            k.cfn.stacks["deployer"] = kit.stack("deployer", token=kit.OTHER_TOKEN)
        if scene == "busy":
            k.jobs.lock = True
    before = kit.tree(k.state_dir.parent)
    for _ in range(2):
        status, body, _ = k.get("status", user=user)
        assert status == 200
    expected = {"no_state_dir": "not_deployed", "deployed": "deployed", "interrupted": "incomplete",
                "recoverable": "recoverable", "busy": "busy"}[scene]
    assert body["state"] == expected
    assert kit.tree(k.state_dir.parent) == before
    assert k.link.reloads == [] and k.store.calls == [] and k.created_jobs == [] and k.backend_class.made == 0
    assert k.state["BE"] is None and k.state["INFRA_PREFIX"] == kit.CONSOLE_PREFIX
    assert k.modules.asked == [kit.INSTALLER if user == "installer" else kit.VIEWER] * 2
    if user == "viewer":
        assert body["can_deploy"] is False
        assert body["actions"] == {"deploy": False, "remove": False, "reconnect": False, "recover": False, "reasons": {}}
        assert body["deployment"] is None or "created_by" not in body["deployment"]
    else:
        assert body["can_deploy"] is True and body["actions"]["recover"] is (scene == "recoverable")
    if scene == "interrupted":
        # 실행 중이던 단계는 "시작함" 으로 센다 → 변경 세트만 남은 스택도 이 콘솔 것이다
        assert body["stacks"][5]["status"] == "REVIEW_IN_PROGRESS" and body["stacks"][5]["ownership"] == "owned"
        assert body["job"]["last"]["status"] == "interrupted" and body["deployment"]["phase"] == "failed"
        assert json.loads((k.state_dir / "deployment.json").read_text())["phase"] == "deploying"   # 파일은 그대로다
    if scene == "busy":
        assert body["job"] == {"current": None, "orphan": True, "last": None}


def test_app__status_interrupted_only_when_no_job_runs_and_the_lock_is_free(make):
    k = make(jobs=True)
    record = k.deployed()
    k.store.write_result(kit.result_for(kit.TOKEN, status="running"))
    k.jobs.records.append(old_job(status="failed"))        # 러너만 죽은 경우: 작업 기록은 failed, 결과 파일은 running
    assert k.get("status")[1]["job"]["last"]["status"] == "interrupted"
    k.jobs.lock = True                                     # 러너가 띄운 스크립트가 아직 살아 있다
    body = k.get("status")[1]
    assert body["state"] == "busy" and body["job"]["orphan"] is True and body["job"]["last"]["status"] == "failed"
    k.jobs.lock = False
    k.store.write_result(kit.result_for(kit.TOKEN, status="failed"))
    assert k.get("status")[1]["job"]["last"]["status"] == "failed"
    assert record["phase"] == "deployed"


def test_app__status_while_a_job_runs_shows_the_job_and_disables_every_action(make):
    k = make()
    k.store._write("draft.json", kit.DRAFT)
    digest = k.plan_digest()
    assert k.post("deploy", {"confirm": kit.ENV, "digest": digest})[0] == 202
    k.jobs.records.append(old_job())
    body = k.get("status")[1]
    assert body["state"] == "deploying" and body["job"]["current"]["id"] == JOB and body["job"]["current"]["status"] == "running"
    assert body["job"]["last"]["id"] == old_job()["id"] and body["deployment"]["phase"] == "deploying"
    assert [body["actions"][name] for name in ("deploy", "remove", "reconnect", "recover")] == [False] * 4
    assert body["actions"]["reasons"]["deploy"] == app_mod.REASONS["busy"]


@pytest.mark.parametrize("scene, state, reason", [
    ("external", "external", "external"), ("conflict", "conflict", "conflict"), ("recoverable", "recoverable", "recoverable")])
def test_app__status_actions_for_stacks_this_console_does_not_own(make, scene, state, reason):
    k = make()
    k.deployed()
    if scene == "external":
        (k.state_dir / "deployment.json").unlink()
        k.cfn.stacks = {**kit.no_stacks(), "workflow": kit.stack("workflow", role=None), "bootstrap": kit.stack("bootstrap", role=None)}
    elif scene == "conflict":
        k.cfn.stacks["workflow"] = kit.stack("workflow", role=None)
    else:
        (k.state_dir / "deployment.json").unlink()
    body = k.get("status")[1]
    assert body["state"] == state
    assert (body["actions"]["deploy"], body["actions"]["remove"], body["actions"]["reconnect"]) == (False, False, False)
    assert body["actions"]["recover"] is (scene == "recoverable")
    assert body["actions"]["reasons"]["deploy"] == app_mod.REASONS[reason] == body["actions"]["reasons"]["remove"]
    if scene == "external":
        assert [row["ownership"] for row in body["stacks"] if row["exists"]] == ["external", "external"]


def test_app__status_shows_an_appsignals_stack_made_elsewhere_but_never_manages_it(make):
    k = make()
    k.deployed(appsignals_mcp=kit.stack("appsignals_mcp"))            # 워크스테이션에서 만든 스택: 서비스 역할이 없다
    body = k.get("status")[1]
    assert body["state"] == "deployed"
    assert body["stacks"][-1] == {"key": "appsignals_mcp", "name": "example-env-appsignals-mcp", "exists": True,
                                  "status": "CREATE_COMPLETE", "ownership": "external",
                                  "updated": "2026-11-18T03:24:40Z", "managed": False}


def service_tool(serial: int = 1) -> dict:
    """배포 마법사의 "서비스 조사" 로 만든 도구 스택: 배포 전용 역할이 붙어 있다."""
    return {**kit.stack("appsignals_mcp", serial=serial), "role_arn": kit.ROLE_ARN}


def test_app__status_manages_the_service_investigation_stack_only_when_this_console_made_it(make):
    k = make()
    record = k.deployed(appsignals_mcp=service_tool())
    # 역할은 맞지만 이 콘솔의 기록에 없다: 가져오기 전에는 관리하지 않는다
    row = k.get("status")[1]["stacks"][-1]
    assert (row["ownership"], row["managed"]) == ("unclaimed", False)
    # 기록이 바로 그 스택을 가리킨다: 이 콘솔이 만든 것이다
    record["stack_ids"]["appsignals_mcp"] = kit.stack_id("appsignals_mcp")
    record["started"].append("appsignals_mcp")
    k.store._write("deployment.json", record)
    body = k.get("status")[1]
    assert body["state"] == "deployed"                               # 상태 계산은 반드시 있는 여섯 스택만 본다
    assert body["stacks"][-1] == {"key": "appsignals_mcp", "name": "example-env-appsignals-mcp", "exists": True,
                                  "status": "CREATE_COMPLETE", "ownership": "owned",
                                  "updated": "2026-11-18T03:24:40Z", "managed": True}
    # 같은 이름으로 다시 만들어진 다른 스택(다른 id)은 기록의 것이 아니다
    k.cfn.stacks["appsignals_mcp"] = service_tool(serial=2)
    row = k.get("status")[1]["stacks"][-1]
    assert (row["ownership"], row["managed"]) == ("unclaimed", False)
    # 없으면 absent, 관리 대상도 아니다
    k.cfn.stacks["appsignals_mcp"] = None
    assert k.get("status")[1]["stacks"][-1] == {"key": "appsignals_mcp", "name": "example-env-appsignals-mcp",
                                                "exists": False, "ownership": "absent", "managed": False}


def test_app__status_lists_what_earlier_removals_and_rollbacks_retained(make):
    k = make()
    record = k.deployed()
    record["retained_buckets"] = ["example-env-bootstrap-artifactsbucket-new"]
    k.store._write("deployment.json", record)
    users = [{"engine": "postgresql", "endpoint": "example-db-postgresql.x.example.internal", "users": ["example_env_ro"]}]
    k.store._write("history/20261117T000000Z-aaaaaa.json", {
        "deployment_id": "20261117T000000Z-aaaaaa", "inputs": kit.DRAFT,
        "retained": {"buckets": ["example-env-bootstrap-artifactsbucket-old"], "db_users": users, "notes": ["x"]}})
    # 브라우저로는 DB 식별자가 나간다. 엔드포인트(호스트 이름)는 디스크에만 있다
    body = k.get("status")[1]
    assert body["retained"] == {
        "buckets": ["example-env-bootstrap-artifactsbucket-old", "example-env-bootstrap-artifactsbucket-new"],
        "db_users": [{"engine": "postgresql", "identifier": kit.DRAFT["databases"]["postgresql"], "users": ["example_env_ro"]}]}
    assert "example.internal" not in json.dumps(body) and "endpoint" not in json.dumps(body["retained"])


def test_app__what_was_retained_is_shown_to_installers_only(make):
    """남은 버킷 이름과 DB 계정 이름은 설치 권한이 없는 사용자에게 보내지 않는다 (상태 조회는 로그인한 누구나 한다)."""
    k = make(mode="web")
    k.store._write("history/20261117T000000Z-aaaaaa.json", {
        "deployment_id": "20261117T000000Z-aaaaaa", "inputs": kit.DRAFT,
        "retained": {"buckets": ["example-env-bootstrap-artifactsbucket-old"],
                     "db_users": [{"engine": "mysql", "endpoint": "example-db-mysql.x.example.internal",
                                   "users": ["example_env_ro", "example_env_act"]}]}})
    installer = k.get("status", user="installer")[1]
    assert installer["retained"]["db_users"] == [{"engine": "mysql", "identifier": kit.DRAFT["databases"]["mysql"],
                                                  "users": ["example_env_ro", "example_env_act"]}]
    viewer = k.get("status", user="viewer")[1]
    assert viewer["can_deploy"] is False and viewer["retained"] is None
    text = json.dumps(viewer, ensure_ascii=False)
    for secret in ("example_env_ro", "example_env_act", "artifactsbucket", "example.internal"):
        assert secret not in text, secret
    # 식별자를 모르는 행 (입력 없이 가져온 배포의 기록): 엔진만 알려 준다
    k.store._write("history/20261117T000000Z-aaaaaa.json", {
        "deployment_id": "20261117T000000Z-aaaaaa", "inputs": None,
        "retained": {"buckets": [], "db_users": [{"engine": "mysql", "endpoint": "h.example.internal", "users": ["a_ro"]}]}})
    assert k.get("status", user="installer")[1]["retained"]["db_users"] == [{"engine": "mysql", "identifier": None, "users": ["a_ro"]}]


def test_app__status_with_skip_agent_explains_why_reconnect_is_off(make):
    k = make(skip_agent=True)
    k.deployed()
    body = k.get("status")[1]
    assert body["state"] == "deployed" and body["actions"]["reconnect"] is False
    assert body["actions"]["reasons"] == {"reconnect": app_mod.REASONS["skip_agent"]}


def test_app__a_record_of_another_environment_or_region_is_ignored(make):
    k = make()
    record = k.deployed()
    k.store._write("deployment.json", {**record, "region": "us-west-2"})
    body = k.get("status")[1]
    assert body["deployment"] is None and body["state"] == "recoverable" and body["infra_prefix"] == kit.CONSOLE_PREFIX


@pytest.mark.parametrize("change", [{"region": "us-west-2"}, {"env_name": "another-env"}])
def test_app__a_record_of_another_environment_is_never_overwritten(make, change):
    """같은 상태 디렉터리로 환경 이름·리전을 바꿔 시작한 콘솔: 그 기록은 읽지 않지만 덮어쓰지도 않는다.
    그 파일에만 다른 환경의 스택이 이 콘솔 것이라는 근거(스택 id, 토큰)와 입력이 있다."""
    k = make(jobs=True)
    record = {**k.deployed(), **change}
    k.store._write("deployment.json", record)
    before = (k.state_dir / "deployment.json").read_bytes()
    # (1) 이 환경의 스택이 AWS 에 있다 (기록이 없으니 recoverable): 가져오기가 그 기록을 덮어쓰면 안 된다
    body = k.get("status")[1]
    assert body["state"] == "recoverable" and body["actions"]["recover"] is False and body["actions"]["deploy"] is False
    assert body["actions"]["reasons"]["recover"] == app_mod.REASONS["foreign"]
    status, reply, _ = k.post("recover", {"confirm": kit.ENV})
    assert (status, reply["code"], reply["error"]) == (409, "state_conflict", app_mod.REASONS["foreign"])
    # (2) 이 환경의 스택이 없다: 새 배포도 그 기록을 덮어쓰면 안 된다
    k.cfn.stacks = kit.no_stacks()
    body = k.get("status")[1]
    assert body["state"] == "not_deployed" and body["actions"]["deploy"] is False
    assert body["actions"]["reasons"]["deploy"] == app_mod.REASONS["foreign"]
    assert k.get("plan")[0] == 200                              # 미리보기는 읽기만 한다
    status, reply, _ = k.post("deploy", {"confirm": kit.ENV, "digest": k.plan_digest()})
    assert (status, reply["code"], reply["error"]) == (409, "state_conflict", app_mod.REASONS["foreign"])
    status, reply, _ = k.post("remove", {"confirm": "delete " + kit.ENV, "digest": "0" * 64})
    assert (status, reply["code"]) == (409, "state_conflict")
    assert k.post("reconnect")[1]["code"] == "state_conflict"
    assert (k.state_dir / "deployment.json").read_bytes() == before
    assert k.jobs.records == [] and k.link.reloads == [] and not (k.state_dir / "requests").exists()
    assert not any(isinstance(call, tuple) and call[0] == "save_record" for call in k.store.calls)
    # 환경 이름·리전이 적혀 있지 않은 파일은 기록이 아니다: 막지 않는다 (전과 같다)
    k.store._write("deployment.json", {"schema": 1, "note": "not a record"})
    assert k.get("status")[1]["actions"]["deploy"] is True
    assert k.post("deploy", {"confirm": kit.ENV, "digest": k.plan_digest()})[0] == 202


def test_app__aws_failure_is_aws_error_and_anything_else_is_internal_without_identifiers(make):
    k = make()
    k.cfn.error = kit.aws_failure("DescribeStacks", "AccessDenied")          # botocore 오류: 문장에 계정 ID 와 ARN 이 있다
    status, body, _ = k.get("status")
    assert (status, body) == (502, {"error": "AWS 호출에 실패했습니다 (DescribeStacks: AccessDenied).", "code": "aws_error",
                                    "detail": "DescribeStacks: AccessDenied"})
    k.discovery.error = kit.AwsError("rds:DescribeDBClusters", "ThrottlingException")   # discovery 가 싸서 올린 오류
    status, body, _ = k.get("inventory")
    assert (status, body["code"], body["detail"]) == (502, "aws_error", "rds:DescribeDBClusters: ThrottlingException")
    assert not kit.leaks(body) and k.logs == []
    k.cfn.error = RuntimeError(f"unexpected {kit.CALLER} in {kit.ACCOUNT}")
    status, body, _ = k.get("status")
    assert (status, body) == (500, {"error": "요청을 처리하지 못했습니다.", "code": "internal"})
    assert len(k.logs) == 1 and re.fullmatch(r"\[\d\d:\d\d:\d\d\] ai-deploy GET /api/ai-deploy/status failed: RuntimeError", k.logs[0])


def test_app__policy_status_checks_approved_journal_record_live_code_key_and_source(make, tmp_path):
    from aideploy import policy_bundle
    k = make()
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "none"
    source = repo / policy_bundle.POLICY_REL
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("unapproved", encoding="utf-8")
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"
    raw = b'{"schema":"dbops.console.activity_policies/v1","items":[]}'
    digest = approve_policy(k, repo, raw)
    waiting = k.get("status")[1]["activity_policy_bundle"]
    assert waiting == {"status": "redeploy_required", "sha256": digest, "deployed_at": None}
    record = k.deployed()
    code_key = "executor/code/dbops-executor-" + kit.TOKEN + "-123456789abc.zip"
    record["activity_policy_bundle"] = {"sha256": digest, "code_key": code_key,
                                        "deployed_at": "2026-12-01T00:30:00Z"}
    k.store._write("deployment.json", record)
    k.cfn.stacks["executor"]["parameters"] = {"ActivityPolicyBundled": "yes", "CodeKey": code_key}
    expected = {"status": "deployed", "sha256": digest, "deployed_at": "2026-12-01T00:30:00Z"}
    status, body, _ = k.get("status")
    assert status == 200 and body["activity_policy_bundle"] == expected
    assert code_key not in json.dumps(body) and not kit.leaks(body)
    k.cfn.stacks["executor"]["parameters"]["CodeKey"] = code_key.replace("123456789abc", "000000000000")
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"
    k.cfn.stacks["executor"]["parameters"]["CodeKey"] = code_key
    k.cfn.stacks["executor"]["parameters"]["ActivityPolicyBundled"] = "no"
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"
    k.cfn.stacks["executor"]["parameters"]["ActivityPolicyBundled"] = "yes"
    k.cfn.stacks["executor"] = None
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"
    k.cfn.stacks["executor"] = kit.stack("executor")
    k.cfn.stacks["executor"]["parameters"] = {"ActivityPolicyBundled": "yes", "CodeKey": code_key}
    source.write_bytes(b"tampered")
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"
    source.write_bytes(raw)
    with sqlite3.connect(k.state_dir.parent / "central/console.sqlite3") as db:
        db.execute("UPDATE changes SET document=? WHERE id=?", ("{broken", "approved-1"))
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"


def test_app__policy_uses_release_code_not_workspace_python_for_get_and_post(make, tmp_path):
    from aideploy import policy_bundle
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    raw = b'{"schema":"dbops.console.activity_policies/v1","items":[]}'
    digest = approve_policy(k, repo, raw)
    sentinel = tmp_path / "workspace-code-executed"
    plant_workspace_python_sentinels(repo, sentinel)

    assert k.get("status")[1]["activity_policy_bundle"] == {
        "status": "redeploy_required", "sha256": digest, "deployed_at": None}
    assert not sentinel.exists()

    status, _, _ = start_deploy(k)
    assert status == 202 and not sentinel.exists()
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    assert (k.state_dir / "policy-requests" / f"{request_id}.json").read_bytes() == raw

    other = make(jobs=True)
    other_repo = tmp_path / "tampered-bound-repo"
    policy_status_site(other, other_repo)
    approve_policy(other, other_repo, raw)
    plant_workspace_python_sentinels(other_repo, sentinel)
    (other_repo / policy_bundle.POLICY_REL).write_bytes(raw + b"\n")
    assert other.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"
    status, body, _ = start_deploy(other)
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert not (other.state_dir / "policy-requests").exists() and not sentinel.exists()


@pytest.mark.parametrize("override", ["AIOPS_DIAGNOSTIC_CATALOG_FILE", "AIOPS_CONSOLE_POLICY_FILE"])
def test_app__policy_rejects_external_validation_overrides(make, tmp_path, monkeypatch, override):
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    approve_policy(k, repo, b'{"schema":"dbops.console.activity_policies/v1","items":[]}')
    monkeypatch.setenv(override, str(tmp_path / "untrusted-input"))
    status, body, _ = start_deploy(k)
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert not (k.state_dir / "policy-requests").exists()
    assert k.jobs.records == []


def test_app__policy_rejects_dangling_policy_symlink_with_no_approval(make, tmp_path):
    from aideploy import policy_bundle
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    source = repo / policy_bundle.POLICY_REL
    source.parent.mkdir(parents=True, exist_ok=True)
    try:
        source.symlink_to(tmp_path / "missing-policy.json")
    except (OSError, NotImplementedError):
        pytest.skip("symlink privilege unavailable")
    status, body, _ = start_deploy(k)
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert not (k.state_dir / "policy-requests").exists()
    assert k.jobs.records == []


def test_app__policy_rejects_workspace_policy_data_that_release_rules_cannot_approve(make, tmp_path):
    from aideploy import policy_bundle
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    raw = b'{"schema":"dbops.console.activity_policies/v1","items":[{"action_id":"UNRECOGNIZED","engine":"mysql","mode":"auto"}]}'
    approve_policy(k, repo, raw)
    sentinel = tmp_path / "workspace-code-executed"
    plant_workspace_python_sentinels(repo, sentinel)
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"
    status, body, _ = start_deploy(k)
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert not (k.state_dir / "policy-requests").exists() and not sentinel.exists()


def test_app__policy_bundle_rejects_approval_replacement_during_source_validation(make, tmp_path, monkeypatch):
    from aideploy import policy_bundle
    k = make()
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    raw = b'{"schema":"dbops.console.activity_policies/v1","items":[]}'
    approve_policy(k, repo, raw)
    module = policy_bundle._policy_module()
    original = module._confirm

    def approval_changes_after_source_check(repo_arg, snapshot):
        original(repo_arg, snapshot)
        approve_policy(k, repo, raw + b"\n", change_id="approved-2")

    monkeypatch.setattr(module, "_confirm", approval_changes_after_source_check)
    with pytest.raises(policy_bundle.PolicyBundleError):
        policy_bundle.approved_bytes(repo, k.state_dir, previous_bundled=True)


def test_app__policy_status_never_marks_applied_if_new_approval_wins_during_validation(make, tmp_path, monkeypatch):
    from aideploy import policy_bundle
    k = make()
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    raw = b'{"schema":"dbops.console.activity_policies/v1","items":[]}'
    digest = approve_policy(k, repo, raw)
    record = k.deployed()
    code_key = "executor/code/dbops-executor-" + kit.TOKEN + "-123456789abc.zip"
    record["activity_policy_bundle"] = {"sha256": digest, "code_key": code_key,
                                        "deployed_at": "2026-12-01T00:30:00Z"}
    k.store._write("deployment.json", record)
    k.cfn.stacks["executor"]["parameters"] = {"ActivityPolicyBundled": "yes", "CodeKey": code_key}
    original = policy_bundle.approved_bytes

    def new_approval_during_validation(repo_arg, state_dir, previous_bundled):
        result = original(repo_arg, state_dir, previous_bundled)
        approve_policy(k, repo, raw + b"\n", change_id="approved-2")
        return result

    monkeypatch.setattr(policy_bundle, "approved_bytes", new_approval_during_validation)
    assert k.get("status")[1]["activity_policy_bundle"]["status"] == "unavailable"


# ───────────────────────────── 초안 · 인벤토리 · 미리보기 ─────────────────────────────

def test_app__draft_get_reads_defaults_and_post_stores_with_field_errors(make):
    k = make()
    status, body, _ = k.get("draft")
    assert status == 200 and set(body) == {"draft", "derived", "errors"} and body["errors"] == []
    assert body["draft"]["master_secrets"] == {engine: "" for engine in contract.ENGINES}      # 기본 초안
    assert body["derived"] == {"infra_mode": "existing", "infra_prefix": kit.PREFIX, "prefix_locked": False,
                               "target_source_locked": False,
                               "existing_prefixes": [kit.PREFIX], "harness_name": "example_env", "immutable": [],
                               "amp_forced": True, "app_services_mode": None, "subnet_ids": []}
    assert not k.state_dir.exists() and k.store.calls == []
    bad = {**kit.DRAFT, "db_users": {"readonly": "1bad", "action": "example_env_act"}}
    status, body, _ = k.post("draft", {"draft": bad})
    assert status == 200 and body["draft"]["db_users"]["readonly"] == "1bad"
    assert body["errors"] == [{"field": "db_users.readonly", "message": "소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다."}]
    assert json.loads((k.state_dir / "draft.json").read_text())["db_users"]["readonly"] == "1bad"      # 오류가 있어도 저장한다
    assert stat.S_IMODE(k.state_dir.stat().st_mode) == 0o700 and k.store.calls == ["save_draft"]
    assert k.get("draft")[1]["draft"]["db_users"]["readonly"] == "1bad"
    assert k.get("plan")[0] == 400                                                                   # 계획은 만들 수 없다
    assert k.link.reloads == []


def test_app__a_wizard_opened_for_the_first_time_shows_no_error_on_an_untouched_field(make):
    """처음 여는 마법사 (저장된 초안도, 기록된 입력도 없다): 아직 아무것도 넣지 않은 입력의 "고르세요" 오류는 보내지 않는다.
    값이 들어 있는 입력의 오류는 보내고, 한 번 저장하면 빈 입력의 오류도 보낸다."""
    k = make()
    required = [{"field": f"master_secrets.{engine}", "message": "마스터 시크릿을 선택하세요."} for engine in contract.ENGINES]
    body = k.get("draft")[1]
    assert body["draft"]["master_secrets"] == {engine: "" for engine in contract.ENGINES} and body["errors"] == []
    # 기본 초안에 값이 있는 입력이 틀렸으면 그 오류는 처음부터 보인다
    default = k.model.default_draft
    k.model.default_draft = lambda ctx, facts_, history: {**default(ctx, facts_, history),
                                                          "db_users": {"readonly": "1bad", "action": "example_env_act"}}
    assert k.get("draft")[1]["errors"] == [
        {"field": "db_users.readonly", "message": "소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다."}]
    k.model.default_draft = default
    assert not k.state_dir.exists()
    # 저장한 뒤에는 (단계를 옮길 때마다 저장한다) 빈 입력의 오류도 보낸다: POST 의 응답과 그 뒤의 GET 모두
    status, saved, _ = k.post("draft", {"draft": body["draft"]})
    assert status == 200 and saved["errors"] == required
    assert k.get("draft")[1]["errors"] == required
    assert k.get("plan")[0] == 400
    # 경로를 따라가 값이 있는지 본다
    has = app_mod.App._has_value
    draft = {"databases": {"postgresql": "", "mysql": "x"}, "network": {"subnet_ids": []}, "rerun_db_bootstrap": False,
             "notify_email": ""}
    assert [has(draft, field) for field in ("databases.postgresql", "databases.mysql", "databases", "network.subnet_ids",
                                             "network", "notify_email", "rerun_db_bootstrap", None, "", "unknown.path")] \
        == [False, True, True, False, False, False, True, True, True, True]


def test_app__a_record_of_another_aws_account_is_ignored_and_never_overwritten(make):
    """로컬 모드는 체크아웃마다 상태 디렉터리가 하나다. 다른 계정의 프로필로 콘솔을 다시 시작하면 그 디렉터리에는 앞 계정의
    배포 기록이 있다 (환경 이름과 리전은 같다). 그 기록을 이 계정의 것으로 읽거나 덮어쓰면 앞 계정의 스택이 이 콘솔 것이라는
    근거를 잃는다."""
    other = "123456789012"
    k = make(jobs=True)
    record = {**k.deployed(), "account_id": other, "infra_prefix": "other-db"}
    k.store._write("deployment.json", record)
    k.cfn.stacks = kit.no_stacks()                                # 이 계정에는 스택이 없다
    before = (k.state_dir / "deployment.json").read_bytes()
    body = k.get("status")[1]
    assert body["deployment"] is None and body["state"] == "not_deployed" and body["infra_prefix"] == kit.CONSOLE_PREFIX
    assert body["actions"]["deploy"] is False and body["actions"]["reasons"]["deploy"] == app_mod.REASONS["foreign"]
    assert "AWS 계정" in app_mod.REASONS["foreign"] and body["retained"] is None
    assert k.get("status")[0] == 200 and k.discovery.calls.count({"identity": True}) == 1      # 계정은 한 번만 묻는다
    assert k.get("plan")[0] == 200                                # 미리보기는 읽기만 한다 (새 배포의 계획이다)
    status, reply, _ = k.post("deploy", {"confirm": kit.ENV, "digest": k.plan_digest()})
    assert (status, reply["code"], reply["error"]) == (409, "state_conflict", app_mod.REASONS["foreign"])
    assert k.post("remove", {"confirm": "delete " + kit.ENV, "digest": "0" * 64})[1]["code"] == "state_conflict"
    assert k.post("reconnect")[1]["code"] == "state_conflict" and k.post("recover", {"confirm": kit.ENV})[1]["code"] == "state_conflict"
    assert (k.state_dir / "deployment.json").read_bytes() == before
    assert k.jobs.records == [] and k.link.reloads == [] and not (k.state_dir / "history").exists()
    assert k.app.owns_record() is False                           # 시작할 때 그 기록의 접두사를 AI 연결에 적용하지 않는다
    # 이 계정의 기록은 그대로 읽는다. 계정이 적히지 않은 (이전 모양의) 기록도 환경·리전이 같으면 이 콘솔의 것이다
    k.cfn.stacks = kit.all_stacks()
    for account in (kit.ACCOUNT, None):
        k.store._write("deployment.json", {**record, "account_id": account})
        assert k.get("status")[1]["deployment"]["id"] == kit.DEPLOYMENT and k.app.owns_record() is True
    # 연결된 AI 백엔드가 계정을 알고 있으면 STS 에 묻지 않는다
    connected = make(connected=True)
    connected.store._write("deployment.json", {**connected.deployed(), "account_id": other})
    assert connected.get("status")[1]["deployment"] is None and connected.discovery.calls == []
    # 계정을 확인하지 못하면: 요청은 AWS 오류로 답하고, 시작할 때는 기록의 접두사를 쓰지 않는다
    blind = make()
    blind.store._write("deployment.json", {**blind.deployed(), "account_id": other})
    blind.discovery.error = kit.AwsError("sts:GetCallerIdentity", "AccessDenied")
    assert blind.get("status")[:2] == (502, {"error": "AWS 호출에 실패했습니다 (sts:GetCallerIdentity: AccessDenied).",
                                             "code": "aws_error", "detail": "sts:GetCallerIdentity: AccessDenied"})
    assert blind.app.owns_record() is False


@pytest.mark.parametrize("body, field", [
    ({"draft": {**kit.DRAFT, "surprise": 1}}, "surprise"), ({"draft": {**kit.DRAFT, "rerun_db_bootstrap": "true"}}, "rerun_db_bootstrap"),
    ({"draft": []}, None), ({"draft": "x"}, None), ({}, None), ({"draft": kit.DRAFT, "extra": 1}, None)])
def test_app__draft_with_unknown_keys_or_wrong_types_is_refused_and_not_stored(make, body, field):
    """모양 오류는 400 이고 저장하지 않는다 (model 은 모양 오류를 errors 속성이 있는 ValueError 로 알린다)."""
    k = make()
    status, reply, _ = k.post("draft", body)
    assert (status, reply["code"]) == (400, "bad_request") and not k.state_dir.exists() and k.store.calls == []
    assert not kit.leaks(reply) and "draft shape" not in json.dumps(reply)
    if field:
        assert reply["errors"] == [{"field": field, "message": reply["errors"][0]["message"]}]


def test_app__draft_falls_back_to_the_recorded_inputs_and_ignores_a_broken_file(make):
    k = make()
    record = k.deployed()
    record["inputs"]["notify_email"] = "dba@example.com"
    k.store._write("deployment.json", record)
    (k.state_dir / "draft.json").write_text(json.dumps({"surprise": True}))
    body = k.get("draft")[1]
    assert body["draft"]["notify_email"] == "dba@example.com" and body["derived"]["prefix_locked"] is True
    assert body["derived"]["immutable"] == ["databases", "infra_mode", "infra_prefix", "master_secrets", "db_users", "network"]


def test_app__auto_discovered_collectors_join_the_monitored_targets(make, tmp_path):
    """자동 발견으로 붙은 DB 는 설정 파일에 없고 클러스터의 수집기에 있다. 시크릿은 이름으로 찾고 (값은 읽지 않는다),
    클러스터에 잠깐 못 물어보면 마지막으로 읽은 것을 쓴다 (조사 대상에서 빠지지 않게)."""
    k = make()
    workspace = tmp_path / "central"
    workspace.mkdir()
    (workspace / "config.yaml").write_text(f"aws_account_id: '{kit.ACCOUNT}'\naws_region: {kit.REGION}\ndatabases: {{}}\n",
                                           encoding="utf-8")
    k.app.ctx["central_workspace"] = str(workspace)
    k.app.ctx["installer_data"] = str(tmp_path / "installer")
    k.discovery.extra = {"own_cluster": "example-eks"}
    host = "shop-pg17.example." + kit.REGION + ".rds" + ".amazonaws.com"       # 실제 주소 모양을 피해 조각으로 적는다
    k.discovery.target_inventory = lambda: {"clusters": [], "replication_groups": [], "instances": [
        {"identifier": "shop-pg17", "engine": "postgres", "engine_version": "17.2", "status": "available", "endpoint": host,
         "port": 5432, "cluster": None, "resource_id": "db-CCC1", "replica_of": None, "vpc_id": "vpc-db",
         "security_group_ids": ["sg-1"], "tags": {}}]}
    arn = f"arn:aws:secretsmanager:{kit.REGION}:{kit.ACCOUNT}:secret:/db-monitoring/shop-pg17/credentials-AbCdEf"
    asked = []
    k.discovery.secret_arn = lambda name: asked.append(name) or (arn if name == "/db-monitoring/shop-pg17/credentials" else None)
    row = {"identifier": "shop-pg17", "engine": "postgresql", "account_id": kit.ACCOUNT, "region": kit.REGION, "grade": None}
    box = {"now": 1000.0, "reads": [], "found": {"status": "ok", "reason": None, "rows": [row]}}
    k.app._clock = lambda: box["now"]
    k.app._read_collectors = lambda cluster, data, region: box["reads"].append((cluster, data, region)) or box["found"]

    found = k.app._facts(None)["monitoring"]
    assert box["reads"] == [("example-eks", str(tmp_path / "installer"), kit.REGION)]
    assert found["usable"] and found["collectors"] == {"status": "ok", "reason": None, "count": 1}
    entry = found["doc"]["targets"]["shop-pg17"]
    assert entry["sources"] == ["collector"] and entry["monitoring"] == {"username": None, "secret_arn": arn, "format": "json"}
    assert asked == ["/db-monitoring/shop-pg17/credentials"] and found["extra_secret_arns"] == []      # /db-monitoring/ 은 규약 안이다
    digest = found["summary"]["digest"]

    # 2분 뒤: 클러스터가 대답하지 않는다. 마지막으로 읽은 수집기로 같은 목록을 만든다 (시크릿은 다시 묻지 않는다)
    box.update(now=1120.0, found={"status": "unreadable", "reason": "모니터링 클러스터에서 수집기 목록을 읽지 못했습니다 (kubectl 종료 코드 1).", "rows": []})
    again = k.app._facts(None)["monitoring"]
    assert again["collectors"]["status"] == "unreadable" and again["collectors"]["count"] == 1
    assert again["summary"]["digest"] == digest and asked == ["/db-monitoring/shop-pg17/credentials"]
    # 읽지 못한 결과는 3분 기억한다 (닿지 않는 클러스터를 화면마다 기다리지 않게)
    box["now"] = 1200.0
    k.app._facts(None)
    assert len(box["reads"]) == 2
    box.update(now=1320.0, found={"status": "ok", "reason": None, "rows": []})
    cleared = k.app._facts(None)["monitoring"]
    assert len(box["reads"]) == 3 and cleared["collectors"] == {"status": "ok", "reason": None, "count": 0}
    assert cleared["usable"] is False and cleared["doc"]["targets"] == {}          # 수집기가 정말 없어졌다: 빈 목록이 사실이다


def test_app__inventory_lists_names_only_and_filters_secret_candidates(make):
    k = make()
    managed = {"name": "rds!cluster-0a1b", "arn": kit.ARN + ":secretsmanager:" + kit.REGION + ":" + kit.ACCOUNT + ":secret:rds!cluster-0a1b",
               "kms": "aws-managed", "deleted": False, "owning_service": "rds", "source": "rds-managed", "engine": "postgresql",
               "description": "must not be sent"}
    other = {**managed, "name": "rds!cluster-9z9z", "arn": managed["arn"] + "9"}
    typed = {"name": "team/custom", "arn": "x", "kms": "default", "source": "typed", "engine": None}
    base = kit.facts()
    base["databases"]["postgresql"] = [kit.database("postgresql", kit.DRAFT["databases"]["postgresql"], managed_master_secret=managed["arn"]),
                                       kit.database("postgresql", "example-db-pg16", eligible=False, reason="PostgreSQL 16")]
    k.discovery.extra = {"databases": base["databases"], "secrets": [*base["secrets"], managed, other, typed]}
    k.store._write("draft.json", kit.DRAFT)
    status, body, _ = k.get("inventory")
    assert status == 200 and set(body) == {"databases", "master_secret_candidates", "amp_workspaces", "own_cluster",
                                           "app_services", "prefixes", "defaults", "monitoring"}
    # 이 콘솔에 연결된 모니터링 설치가 없다: 조사 대상은 접두사로 정한다 (예전 방식)
    assert body["monitoring"] == {"status": "absent", "reason": "이 콘솔에 연결된 모니터링 설치가 없습니다.", "usable": False,
                                  "targets": [], "excluded": [], "subnet_ids": [], "vpc_id": None,
                                  "collectors": {"status": "absent", "reason": None, "count": 0}}
    assert body["databases"]["postgresql"][0] == {
        "identifier": "example-db-postgresql-cluster", "kind": "aurora_cluster", "engine_version": "17.9",
        "status": "available", "port": 5432, "vpc_id": "vpc-0a1b2c3d4e5f60718", "eligible": True, "reason": ""}
    assert body["databases"]["postgresql"][1]["eligible"] is False
    assert body["master_secret_candidates"]["postgresql"] == [
        {"name": "example-db/postgresql/master", "source": "named", "kms": "default"},
        {"name": "rds!cluster-0a1b", "source": "rds-managed", "kms": "aws-managed"}]
    assert body["master_secret_candidates"]["mysql"] == [{"name": "example-db/mysql/master", "source": "named", "kms": "default"}]
    assert body["amp_workspaces"] == [{"id": "ws-0a1b2c3d-example", "alias": "example-db-amp", "status": "ACTIVE"}]
    assert body["prefixes"] == {"existing": [kit.PREFIX], "suggested_published": "example"}      # model.prefix_options 의 답
    assert body["defaults"] == {"db_users": {"readonly": "example_env_ro", "action": "example_env_act"},
                                "approval": {"cognito": False, "approver_group": None},
                                "subnet_ids": ["subnet-0aaa0aaa0aaa0aaa0"]}                         # model.default_subnets 의 답
    text = json.dumps(body, ensure_ascii=False)
    assert "must not be sent" not in text and "arn" not in text and "endpoint" not in text and not kit.leaks(body)
    # 고른 DB 를 쿼리로 바꿔 볼 수 있다. 목록에 없는 값은 거부한다
    assert k.get("inventory?postgresql=example-db-pg16")[1]["master_secret_candidates"]["postgresql"] == [
        {"name": "example-db/postgresql/master", "source": "named", "kms": "default"}]
    for query in ("postgresql=unknown-db", "mysql=example-db-postgresql-cluster", "postgresql=a&postgresql=b"):
        assert k.get("inventory?" + query)[0] == 400
    assert k.store.calls == [] and json.loads((k.state_dir / "draft.json").read_text()) == kit.DRAFT


def test_app__inventory_takes_the_prefix_rule_from_the_model_and_the_approver_group_from_the_console(make):
    k = make(mode="web")
    asked = []
    k.model.prefix_options = lambda databases, facts_, ctx, engines=None: \
        asked.append((dict(databases), tuple(engines))) or {"existing": [], "suggested_published": "exa"}
    body = k.get("inventory?mysql=" + kit.DRAFT["databases"]["mysql"])[1]
    assert body["prefixes"] == {"existing": [], "suggested_published": "exa"}
    # 접두사 규칙은 한 곳(model)에만 있다: 쓰는 엔진과, 그 엔진에서 고른 DB 를 넘긴다
    assert asked == [(kit.DRAFT["databases"], contract.ENGINES)]
    assert body["defaults"]["approval"] == {"cognito": True, "approver_group": "dbops-approver"}
    assert body["defaults"]["subnet_ids"] == ["subnet-0aaa0aaa0aaa0aaa0"]
    # 쓰는 엔진의 DB 를 다 고르지 않았으면 서브넷을 제안하지 않는다
    k.discovery.extra = {"databases": {**kit.facts()["databases"], "sqlserver": []}}
    assert k.get("inventory")[1]["defaults"]["subnet_ids"] == []
    # 그 엔진을 쓰지 않기로 하면 (?engines=…) 남은 엔진과 그 DB 만 넘기고, 서브넷도 다시 제안한다
    asked.clear()
    answer = k.get("inventory?engines=postgresql,mysql")
    status, body = answer[0], answer[1]
    assert status == 200
    assert asked == [({engine: kit.DRAFT["databases"][engine] for engine in ("postgresql", "mysql")}, ("postgresql", "mysql"))]
    assert body["defaults"]["subnet_ids"] == ["subnet-0aaa0aaa0aaa0aaa0"]
    assert sorted(body["databases"]) == sorted(contract.ENGINES)          # 목록은 엔진을 쓰든 안 쓰든 세 엔진 모두 보여 준다
    # 엔진 이름이 아니거나 같은 이름이 두 번 오면 거부한다
    for bad in ("oracle", "mysql,mysql", "mysql,valkey"):
        assert k.get("inventory?engines=" + bad)[0] == 400, bad


def test_app__inventory_lists_the_services_that_can_be_investigated(make):
    """서비스 조사 (선택): 고를 수 있는 환경·서비스와, 같은 이름의 도구 스택이 지금 누구 것인지."""
    k = make()
    # 조회하지 못한 Facts (app_services 가 없다): 후보가 없고 읽지 못했다고 알린다
    block = k.get("inventory")[1]["app_services"]
    assert block == {"cluster": "", "candidates": [], "readable": False, "error": None, "stack": "absent",
                     "stack_name": "example-env-appsignals-mcp", "max_services": contract.MAX_APP_SERVICES}
    # 조회 실패의 까닭은 "<연산>: <오류 코드>" 뿐이다
    k.discovery.extra = {"app_services": None, "app_services_error": "application-signals:ListServices: AccessDeniedException"}
    block = k.get("inventory")[1]["app_services"]
    assert block["readable"] is False and block["error"] == "application-signals:ListServices: AccessDeniedException"
    # 보고된 서비스: 환경마다 네임스페이스와 이름순 서비스
    asked = []
    original = k.model.service_choices
    k.model.service_choices = lambda facts_, ctx, record: asked.append(copy.deepcopy(record)) or original(facts_, ctx, record)
    k.discovery.extra = {"own_cluster": "example-eks", "app_services_error": "stale text",
                         "app_services": [{"environment": "eks:example-eks/shop", "services": ["shop-web", "shop-api"]}]}
    block = k.get("inventory")[1]["app_services"]
    assert block == {"cluster": "example-eks", "readable": True, "error": None, "stack": "absent",
                     "stack_name": "example-env-appsignals-mcp", "max_services": 20,
                     "candidates": [{"environment": "eks:example-eks/shop", "namespace": "shop",
                                     "services": ["shop-api", "shop-web"]}]}
    assert asked == [None]                                    # 배포 기록이 없다
    # 다른 방법으로 만든 같은 이름의 스택: external. 이 콘솔이 만든 스택: owned (후보를 정하는 쪽에 그 기록을 넘긴다)
    record = k.deployed(appsignals_mcp=kit.stack("appsignals_mcp"))
    assert k.get("inventory")[1]["app_services"]["stack"] == "external"
    k.cfn.stacks["appsignals_mcp"] = service_tool()
    record["stack_ids"]["appsignals_mcp"] = kit.stack_id("appsignals_mcp")
    k.store._write("deployment.json", record)
    assert k.get("inventory")[1]["app_services"]["stack"] == "owned"
    assert asked[-1]["stack_ids"]["appsignals_mcp"] == kit.stack_id("appsignals_mcp")
    assert not kit.leaks(k.get("inventory")[1]) and k.store.calls == []


def test_app__network_checks_the_vpc_id_before_any_call(make):
    k = make()
    status, body, _ = k.get("inventory/network?vpc_id=vpc-0a1b2c3d4e5f60718")
    assert status == 200 and body["vpc"] == {"id": "vpc-0a1b2c3d4e5f60718", "cidrs": ["100.64.0.0/16"]}
    assert body["subnets"][0]["selectable"] is True
    for bad in ("", "?vpc_id=", "?vpc_id=vpc-XYZ", "?vpc_id=vpc-0a1b2c3d;x", "?vpc_id=vpc-0a1b2c3d&vpc_id=vpc-0a1b2c3e"):
        assert k.get("inventory/network" + bad)[0] == 400
    assert k.discovery.calls == [{"network": "vpc-0a1b2c3d4e5f60718"}]


def test_app__plan_returns_digest_checks_and_scrubbed_parameters_without_side_effects(make):
    k = make()
    k.store._write("draft.json", kit.DRAFT)
    before = kit.tree(k.state_dir.parent)
    status, body, _ = k.get("plan")
    assert status == 200 and set(body) == {"digest", "blocking", "checks", "plan"}
    assert re.fullmatch(r"[0-9a-f]{64}", body["digest"]) and body["blocking"] is False
    assert body["checks"] == k.preflight.checks and body["plan"]["confirm_text"] == kit.ENV
    secret = body["plan"]["parameters"]["bootstrap"]["POSTGRESQL_MASTER_SECRET_ARN"]
    assert ":***:secret:example-db/postgresql/master" in secret and not kit.leaks(body)
    assert k.discovery.calls[0]["refresh"] is True and k.discovery.calls[0]["prefix"] == kit.PREFIX
    assert kit.tree(k.state_dir.parent) == before and k.store.calls == [] and k.link.reloads == []
    assert k.get("plan")[1]["digest"] == body["digest"]                      # 같은 사실이면 같은 digest
    k.preflight.checks = [{"id": "P10", "severity": "error", "title": "DB 보안 그룹 인바운드", "detail": "x", "field": "network.subnet_ids"}]
    assert k.get("plan")[1]["blocking"] is True
    k.cfn.stacks = kit.all_stacks()                                          # 사실이 바뀌면 digest 가 바뀐다
    assert k.get("plan")[1]["digest"] != body["digest"]


def test_app__plan_reads_typed_secret_names_through_discovery(make):
    k = make()
    k.store._write("draft.json", {**kit.DRAFT, "master_secrets": {**kit.DRAFT["master_secrets"], "mysql": "team/custom"}})
    assert k.get("plan")[0] == 200
    assert [call["typed"] for call in k.discovery.calls] == [(), ("team/custom",)]


def test_app__plan_without_a_usable_draft_is_bad_request(make):
    k = make()
    status, body, _ = k.get("plan")
    assert (status, body["code"]) == (400, "bad_request") and "마법사" in body["error"]
    k.store._write("draft.json", {**kit.DRAFT, "db_users": {"readonly": "X", "action": "y"}})
    status, body, _ = k.get("plan")
    assert (status, body["code"]) == (400, "bad_request") and body["errors"][0]["field"] == "db_users.readonly"
    assert k.plan.calls == [] and k.preflight.calls == []


def test_app__removal_plan_needs_a_record_and_uses_the_recorded_prefix(make):
    k = make()
    status, body, _ = k.get("removal-plan")
    assert (status, body["code"]) == (409, "state_conflict")
    k.deployed()
    status, body, _ = k.get("removal-plan")
    assert status == 200 and body["plan"]["action"] == "remove" and body["plan"]["confirm_text"] == "delete example-env"
    assert [row["key"] for row in body["plan"]["stacks"]] == ["workflow", "executor", "harness", "gateway", "bootstrap", "deployer"]
    assert body["checks"] == k.preflight.removal_checks and k.discovery.calls[-1]["prefix"] == kit.PREFIX


# ───────────────────────────── POST deploy ─────────────────────────────

def start_deploy(k, **draft):
    k.store._write("draft.json", {**kit.DRAFT, **draft})
    k.store.calls.clear()
    digest = k.plan_digest()
    return k.post("deploy", {"confirm": kit.ENV, "digest": digest})


def test_app__policy_deploy_rejects_an_existing_bundle_without_binding(make):
    k = make(jobs=True)
    k.deployed()
    k.cfn.stacks["executor"]["parameters"]["ActivityPolicyBundled"] = "yes"
    before = (k.state_dir / "deployment.json").read_bytes()
    digest = k.plan_digest()

    status, body, _ = k.post("deploy", {"confirm": kit.ENV, "digest": digest})
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert (k.state_dir / "deployment.json").read_bytes() == before
    assert not (k.state_dir / "requests").exists()
    assert not (k.state_dir / "policy-requests").exists()
    assert k.jobs.records == []


@pytest.mark.parametrize("marker", ["broken_json", "wrong_version", "extra_key", "symlink",
                                    "wrong_state", "wrong_installer", "mismatched_workspace"])
def test_app__bound_workspace_refuses_invalid_marker_contract(make, tmp_path, marker):
    from aideploy import policy_bundle
    k = make()
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    binding = k.state_dir.parent / "installer" / "central-binding.json"
    state_dir, installer = k.state_dir, binding.parent
    if marker == "broken_json":
        binding.write_text("{broken", encoding="utf-8")
    elif marker == "wrong_version":
        binding.write_text(json.dumps({"version": 2, "workspace": str(repo.resolve())}), encoding="utf-8")
    elif marker == "extra_key":
        binding.write_text(json.dumps({"version": 1, "workspace": str(repo.resolve()), "trusted": True}), encoding="utf-8")
    elif marker == "symlink":
        target = tmp_path / "marker.json"
        target.write_bytes(binding.read_bytes())
        binding.unlink()
        try:
            binding.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("symlink privilege unavailable")
    elif marker == "wrong_state":
        state_dir = k.state_dir.parent / "not-ai-deploy"
    elif marker == "wrong_installer":
        installer = tmp_path / "unrelated-installer"
    else:
        repo = tmp_path / "not-the-bound-repo"
    assert policy_bundle.bound_workspace(state_dir, repo, installer) is None


@pytest.mark.parametrize("marker", ["missing", "wrong_workspace", "relative_workspace"])
def test_app__policy_deploy_rejects_invalid_binding_before_writing_request(make, tmp_path, marker):
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    approve_policy(k, repo, b'{"schema":"dbops.console.activity_policies/v1","items":[]}')
    binding = k.state_dir.parent / "installer" / "central-binding.json"
    if marker == "missing":
        binding.unlink()
    elif marker == "wrong_workspace":
        binding.write_text(json.dumps({"version": 1, "workspace": str(tmp_path.resolve())}), encoding="utf-8")
    else:
        binding.write_text(json.dumps({"version": 1, "workspace": "relative"}), encoding="utf-8")
    k.deployed()
    k.cfn.stacks["executor"]["parameters"]["ActivityPolicyBundled"] = "yes"
    before = (k.state_dir / "deployment.json").read_bytes()
    digest = k.plan_digest()

    status, body, _ = k.post("deploy", {"confirm": kit.ENV, "digest": digest})
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert (k.state_dir / "deployment.json").read_bytes() == before
    assert not (k.state_dir / "requests").exists()
    assert not (k.state_dir / "policy-requests").exists()
    assert k.jobs.records == []


@pytest.mark.parametrize("stale", ["file", "journal"])
def test_app__policy_deploy_refuses_unbound_downgrade_with_stored_policy(make, tmp_path, stale):
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    approve_policy(k, repo, b'{"schema":"dbops.console.activity_policies/v1","items":[]}')
    (k.state_dir.parent / "installer" / "central-binding.json").unlink()
    if stale == "journal":
        from aideploy import policy_bundle
        (repo / policy_bundle.POLICY_REL).unlink()
    status, body, _ = start_deploy(k)
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert not (k.state_dir / "policy-requests").exists()
    assert not (k.state_dir / "requests").exists()
    assert k.jobs.records == []


def test_app__policy_deploy_refuses_without_workspace_when_approval_journal_remains(make, tmp_path):
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    approve_policy(k, repo, b"{\"schema\":\"dbops.console.activity_policies/v1\",\"items\":[]}")
    k.app.ctx["central_workspace"] = None
    k.app.ctx["installer_data"] = None

    status, body, _ = start_deploy(k)
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert not (k.state_dir / "requests").exists()
    assert not (k.state_dir / "policy-requests").exists()
    assert k.jobs.records == []


def test_app__policy_deploy_refuses_dangling_approval_journal_without_binding(make, tmp_path):
    k = make(jobs=True)
    database = k.state_dir.parent / "central" / "console.sqlite3"
    database.parent.mkdir(parents=True, exist_ok=True)
    try:
        database.symlink_to(tmp_path / "missing-console.sqlite3")
    except (OSError, NotImplementedError):
        pytest.skip("symlink privilege unavailable")

    status, body, _ = start_deploy(k)
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert not (k.state_dir / "requests").exists()
    assert k.jobs.records == []


def test_app__policy_deploy_existing_bundle_accepts_valid_binding_and_approval(make, tmp_path):
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    raw = b'{"schema":"dbops.console.activity_policies/v1","items":[]}'
    digest = approve_policy(k, repo, raw)
    k.deployed()
    k.cfn.stacks["executor"]["parameters"]["ActivityPolicyBundled"] = "yes"

    status, body, _ = start_deploy(k)
    assert status == 202 and body["job_id"] == JOB
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    request = json.loads((k.state_dir / "requests" / f"{request_id}.json").read_text())
    assert request["activity_policy"] == {"sha256": digest}
    assert (k.state_dir / "policy-requests" / f"{request_id}.json").read_bytes() == raw


def test_app__policy_deploy_rejects_changed_approval_without_record_or_request(make, tmp_path):
    from aideploy import policy_bundle
    k = make(jobs=True)
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    k.deployed()
    k.cfn.stacks["executor"]["parameters"]["ActivityPolicyBundled"] = "yes"
    raw = b'{"schema":"dbops.console.activity_policies/v1","items":[]}'
    approve_policy(k, repo, raw)
    (repo / policy_bundle.POLICY_REL).write_bytes(raw + b"\n")
    before = (k.state_dir / "deployment.json").read_bytes()
    digest = k.plan_digest()

    status, body, _ = k.post("deploy", {"confirm": kit.ENV, "digest": digest})
    assert (status, body["code"]) == (409, "policy_bundle_invalid")
    assert (k.state_dir / "deployment.json").read_bytes() == before
    assert not (k.state_dir / "requests").exists()
    assert not (k.state_dir / "policy-requests").exists()
    assert k.jobs.records == []


def test_app__policy_deploy_passes_only_approved_snapshot_to_runner(make, tmp_path):
    k = make()
    repo = tmp_path / "bound-repo"
    policy_status_site(k, repo)
    raw = b'{"schema":"dbops.console.activity_policies/v1","items":[]}'
    digest = approve_policy(k, repo, raw)

    status, body, _ = start_deploy(k)
    assert status == 202 and body["job_id"] == JOB
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    request = json.loads((k.state_dir / "requests" / f"{request_id}.json").read_text())
    snapshot = k.state_dir / "policy-requests" / f"{request_id}.json"
    assert request["activity_policy"] == {"sha256": digest}
    assert snapshot.read_bytes() == raw and hashlib.sha256(snapshot.read_bytes()).hexdigest() == digest
    assert k.jobs.records[0]["meta"]["request_id"] == request_id
    if sys.platform != "win32":
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
        assert stat.S_IMODE(snapshot.parent.stat().st_mode) == 0o700


def test_app__unbound_deploy_with_no_policy_keeps_the_original_request(make):
    k = make()
    status, _, _ = start_deploy(k)
    assert status == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    request = json.loads((k.state_dir / "requests" / f"{request_id}.json").read_text())
    assert "activity_policy" not in request
    assert not (k.state_dir / "policy-requests").exists()


def test_app__deploy_writes_record_then_request_then_starts_the_job(make):
    k = make()
    status, body, _ = start_deploy(k)
    assert status == 202 and set(body) == {"job_id", "deployment_id"} and body["job_id"] == JOB
    assert contract.JOB_ID_RE.fullmatch(body["deployment_id"])
    # 순서: 기록 → 요청 파일 → 작업. 작업 실행기는 이때 처음 만든다
    assert k.store.calls == [("save_record", "deploying"), "write_request", "start_job", ("save_record", "deploying")]
    assert k.created_jobs == ["created"]
    record = json.loads((k.state_dir / "deployment.json").read_text())
    request_id = record["last_request"]
    assert contract.REQUEST_ID_RE.fullmatch(request_id) and record["tokens"] == [request_id]
    assert (record["phase"], record["generation"], record["run_version"], record["recovered"]) == ("deploying", 1, 1, False)
    assert (record["env_name"], record["region"], record["account_id"]) == (kit.ENV, kit.REGION, kit.ACCOUNT)
    assert (record["infra_prefix"], record["infra_mode"], record["last_job"]) == (kit.PREFIX, "existing", JOB)
    assert record["inputs"] == kit.DRAFT and "resolved" not in record["inputs"]        # ARN 은 기록에 두지 않는다
    assert record["created"] == record["updated"] == {"at": "2026-11-18T11:06:40Z", "by": kit.CALLER}
    assert record["stack_ids"] == {key: None for key in contract.MANAGED_KEYS} and record["started"] == []
    request = json.loads((k.state_dir / "requests" / f"{request_id}.json").read_text())
    assert request["expect"]["tokens"] == [request_id] and request["deployment_id"] == body["deployment_id"]
    assert request["requested_by"] == kit.CALLER
    job = k.jobs.records[0]
    assert (job["kind"], job["title"]) == ("ai-deploy", "AI 스택 배포")
    assert job["argv"] == [sys.executable, "-u", "-m", "aideploy.runner", "--request",
                           str(k.state_dir / "requests" / f"{request_id}.json")]
    assert job["meta"] == {"action": "deploy", "by": kit.CALLER, "deployment_id": body["deployment_id"],
                           "request_id": request_id, "plan_digest": record["plan_digest"], "env_name": kit.ENV,
                           "infra_prefix": kit.PREFIX, "infra_mode": "existing"}
    assert job["secret_values"] == (kit.ACCOUNT,)                                        # 로그에서 계정 ID 를 지운다
    # 서버 표준 출력: 한 줄, 계정 ID 없음
    assert len(k.logs) == 1 and not kit.leaks(k.logs[0])
    assert re.fullmatch(r"\[\d\d:\d\d:\d\d\] ai-deploy deploy by \S+ job " + JOB, k.logs[0])
    assert k.link.reloads == []                                                          # 연결은 작업이 끝난 뒤에 바꾼다


@pytest.mark.parametrize("change, status, code", [
    ("confirm", 400, "confirm_mismatch"), ("digest", 409, "plan_changed"), ("preflight", 409, "preflight_failed"),
    ("stacks_changed", 409, "plan_changed")])
def test_app__deploy_with_wrong_confirm_changed_plan_or_failing_preflight_starts_nothing(make, change, status, code):
    k = make()
    k.store._write("draft.json", kit.DRAFT)
    digest = k.plan_digest()
    body = {"confirm": kit.ENV, "digest": digest}
    if change == "confirm":
        body["confirm"] = "example-env "
    elif change == "digest":
        body["digest"] = "0" * 64
    elif change == "preflight":
        k.preflight.checks = [{"id": "P08", "severity": "error", "title": "DB", "detail": "x", "field": "databases.postgresql"}]
    else:
        k.cfn.stacks["deployer"] = kit.stack("deployer")          # 미리보기 뒤에 스택이 생겼다
        k.store._write("deployment.json", kit.record_for(k.cfn.stacks))
    k.store.calls.clear()
    got, reply, _ = k.post("deploy", body)
    assert (got, reply["code"]) == (status, code)
    if change == "preflight":
        assert reply["checks"] == k.preflight.checks
    assert not (k.state_dir / "requests").exists() and k.created_jobs == [] and k.jobs.records == []
    assert "write_request" not in k.store.calls and "start_job" not in k.store.calls
    if change != "stacks_changed":
        assert not (k.state_dir / "deployment.json").exists()


@pytest.mark.parametrize("body", [{}, {"confirm": kit.ENV}, {"confirm": kit.ENV, "digest": "xyz"},
                                  {"confirm": 1, "digest": "0" * 64}, {"confirm": kit.ENV, "digest": "0" * 64, "force": True}])
@pytest.mark.parametrize("route", ["deploy", "remove"])
def test_app__deploy_and_remove_bodies_are_strict(make, route, body):
    k = make()
    k.deployed()
    status, reply, _ = k.post(route, body)
    assert (status, reply["code"]) == (400, "bad_request") and k.jobs.records == []


def test_app__a_value_outside_the_value_pattern_is_refused_before_the_record_is_written(make):
    # (1) 요청을 만든 뒤의 마지막 검사: 대역 plan 은 값을 검사하지 않고 스크립트 변수에 넣는다
    k = make()
    status, body, _ = start_deploy(k, notify_email="dba@example.com;rm -rf /")
    assert (status, body["code"]) == (400, "bad_request") and "rm -rf" not in json.dumps(body, ensure_ascii=False)
    assert sorted(p.name for p in k.state_dir.iterdir()) == ["draft.json"] and k.created_jobs == []
    assert k.store.calls == []
    # (2) plan.build_request 가 거부한다 (ValueError): 문장을 내보내지 않는다
    k = make()
    k.plan.refuse_request = True
    k.store._write("draft.json", kit.DRAFT)
    status, body, _ = k.post("deploy", {"confirm": kit.ENV, "digest": k.plan_digest()})
    assert (status, body["code"]) == (400, "bad_request") and not kit.leaks(body) and "unusable" not in body["error"]
    assert sorted(p.name for p in k.state_dir.iterdir()) == ["draft.json"]
    # (3) model.resolve 가 거부한다: 미리보기부터 만들 수 없다
    k = make()
    k.store._write("draft.json", {**kit.DRAFT, "metrics": {**kit.DRAFT["metrics"], "redis_job": "redis job$(id)"}})
    status, body, _ = k.get("plan")
    assert (status, body["code"]) == (400, "bad_request") and body["errors"] == [{"field": None, "message": app_mod.UNSAFE_TEXT}]
    assert k.post("deploy", {"confirm": kit.ENV, "digest": "0" * 64})[0] == 400
    assert k.get("draft")[1]["errors"] == [{"field": None, "message": app_mod.UNSAFE_TEXT}]      # 마법사에는 오류로 보인다
    assert sorted(p.name for p in k.state_dir.iterdir()) == ["draft.json"]
    # app.assert_request 자체: 허용 목록 밖의 변수, 다른 스크립트
    request = {"steps": [{"id": "gateway", "script": contract.SCRIPTS["gateway"], "env": {"AMP_WORKSPACE_ID": "ws-1"}}]}
    app_mod.assert_request(request)
    for broken in ({"id": "gateway", "script": contract.SCRIPTS["gateway"], "env": {"HARNESS_NAME": "x"}},
                   {"id": "gateway", "script": "ai-agent/gateway/other.sh", "env": {}},
                   {"id": "guard", "script": None, "env": {}},
                   {"id": "gateway", "script": contract.SCRIPTS["gateway"], "env": {"AMP_WORKSPACE_ID": 5}}):
        with pytest.raises(ValueError):
            app_mod.assert_request({"steps": [broken]})
    with pytest.raises(ValueError):
        app_mod.assert_request({"deployer_stack": {"parameters": {"VpcId": "vpc-1 x"}}})


def test_app__every_post_except_cancel_answers_409_while_a_job_runs_or_the_lock_is_held(make):
    k = make()
    assert start_deploy(k)[0] == 202
    posts = [("draft", {"draft": kit.DRAFT}), ("deploy", {"confirm": kit.ENV, "digest": "0" * 64}),
             ("remove", {"confirm": "delete " + kit.ENV, "digest": "0" * 64}), ("reconnect", {}), ("recover", {"confirm": kit.ENV})]
    k.store.calls.clear()
    for route, body in posts:
        status, reply, _ = k.post(route, body)
        assert (status, reply["code"]) == (409, "job_running"), route
    assert k.store.calls == [] and len(k.jobs.records) == 1 and k.link.reloads == []
    assert k.post(f"jobs/{JOB}/cancel")[0] == 200                              # 취소는 된다
    k.jobs.finish(143, "cancelled")
    k.jobs.lock = True                                                         # 러너는 죽었지만 그가 띄운 스크립트가 남아 있다
    for route, body in posts:
        assert k.post(route, body)[1]["code"] == "job_running", route
    k2 = make()                                                                # 작업 실행기를 아직 만들지 않은 콘솔도 잠금을 본다
    k2.jobs.lock = True
    assert k2.post("draft", {"draft": kit.DRAFT})[1]["code"] == "job_running" and k2.created_jobs == []


def test_app__rerun_keeps_the_deployment_appends_the_token_and_uses_the_rerun_flag_once(make):
    k = make(jobs=True)
    record = k.deployed()
    status, body, _ = start_deploy(k, rerun_db_bootstrap=True)
    assert status == 202 and body["deployment_id"] == kit.DEPLOYMENT
    saved = json.loads((k.state_dir / "deployment.json").read_text())
    assert saved["tokens"] == [kit.TOKEN, saved["last_request"]] and saved["run_version"] == 2
    assert saved["stack_ids"] == record["stack_ids"] and saved["created"] == record["created"]
    assert saved["inputs"]["rerun_db_bootstrap"] is False
    assert json.loads((k.state_dir / "draft.json").read_text())["rerun_db_bootstrap"] is False   # 다음 "다시 실행" 은 올리지 않는다
    request = json.loads((k.state_dir / "requests" / (saved["last_request"] + ".json")).read_text())
    assert request["expect"]["tokens"] == saved["tokens"] and request["expect"]["stack_ids"] == record["stack_ids"]
    tokens = [kit.TOKEN] + ["%032x" % n for n in range(60)]
    k.jobs.finish(1)
    k.store._write("deployment.json", {**saved, "tokens": tokens})
    assert start_deploy(k)[0] == 202
    assert len(json.loads((k.state_dir / "deployment.json").read_text())["tokens"]) == 50        # 가장 새로운 50개


def test_app__deploy_stores_the_merged_result_of_an_interrupted_job_first(make):
    k = make(jobs=True)
    record = k.deployed(workflow=None)
    record.update(phase="deploying", stack_ids={**record["stack_ids"], "gateway": None}, started=["deployer", "bootstrap"])
    k.store._write("deployment.json", record)
    k.store.write_result(kit.result_for(kit.TOKEN, status="running"))
    k.store._write("draft.json", kit.DRAFT)
    k.store.calls.clear()
    digest = k.plan_digest()
    assert k.store.calls == []
    status, _, _ = k.post("deploy", {"confirm": kit.ENV, "digest": "f" * 64})
    assert status == 409 and k.store.calls == [("save_record", "failed")]       # 합친 기록은 계획을 다시 보기 전에 저장한다
    merged = json.loads((k.state_dir / "deployment.json").read_text())
    assert merged["stack_ids"]["gateway"] == kit.stack_id("gateway") and "gateway" in merged["started"]
    assert k.post("deploy", {"confirm": kit.ENV, "digest": digest})[0] == 202


def test_app__deploy_after_a_deployment_that_created_nothing_continues_the_same_record(make):
    """만들기 전에 멈춘 배포 (스택도, 남긴 것도 없다): 다음 배포가 그 기록을 이어 쓰고, 기록의 스택 id 는 비운다."""
    k = make(jobs=True)
    record = kit.record_for(kit.no_stacks(), phase="failed")
    record.update(stack_ids={**record["stack_ids"], "deployer": kit.stack_id("deployer")}, started=["deployer"],
                  role_arn=kit.ROLE_ARN)          # 배포 스택을 만들다 롤백됐고 그 스택도 이미 없다
    k.store._write("deployment.json", record)
    k.store._write("draft.json", kit.DRAFT)
    assert k.get("status")[1]["state"] == "not_deployed"
    status, body, _ = start_deploy(k)
    assert status == 202 and body["deployment_id"] == kit.DEPLOYMENT
    planned = [record for name, record in k.plan.calls if name in ("build_plan", "build_request")]
    assert all(record["stack_ids"] == {key: None for key in contract.MANAGED_KEYS} and record["started"] == []
               and record["role_arn"] is None for record in planned)
    assert not (k.state_dir / "history").exists()


LEFT_BY_INPUTS = [{"engine": engine, "identifier": kit.DRAFT["databases"][engine], "endpoint": "",
                   "users": ["example_env_ro"] if engine == "sqlserver" else ["example_env_ro", "example_env_act"]}
                  for engine in contract.ENGINES]


def test_app__a_deployment_whose_stacks_are_gone_counts_as_a_past_one_and_keeps_its_db_account_names(make):
    """제거가 끝났는데 종료 콜백이 기록을 옮기지 못했거나 (콘솔 정지) 스택을 콘솔 밖에서 지웠다: 스택은 없고 기록만 남았다.
    DB 계정은 DB 에 남아 있으므로 그 기록은 지난 배포다. GET 은 그렇게 보기만 하고, 다음 POST deploy 가 history/ 로 옮긴다."""
    k = make(jobs=True)
    k.deployed()
    k.cfn.stacks = kit.no_stacks()
    before = kit.tree(k.state_dir)
    body = k.get("status")[1]
    assert body["state"] == "not_deployed" and body["deployment"] is None and body["actions"]["deploy"] is True
    assert body["infra_prefix"] == kit.CONSOLE_PREFIX
    assert body["retained"]["db_users"] == [{"engine": row["engine"], "identifier": row["identifier"], "users": row["users"]}
                                            for row in LEFT_BY_INPUTS]
    # 마법사의 기본 계정 이름은 다음 세대의 것이고, 초안을 해석할 때 지난 배포 목록에 그 기록이 들어 있다
    assert k.get("inventory")[1]["defaults"]["db_users"] == {"readonly": "example_env_ro_g2", "action": "example_env_act_g2"}
    k.model.calls.clear()
    seen = []
    resolve = k.model.resolve
    k.model.resolve = lambda draft, facts_, ctx, record, history: seen.append((record, history)) or resolve(draft, facts_, ctx, record, history)
    assert k.get("draft")[0] == 200 and k.get("plan")[0] == 200
    assert all(record is None and [item["retained"]["db_users"] for item in history] == [LEFT_BY_INPUTS]
               for record, history in seen) and len(seen) >= 2
    assert kit.tree(k.state_dir) == before                      # 여기까지 아무것도 쓰지 않았다
    assert k.get("removal-plan")[1]["code"] == "state_conflict"  # 지울 스택이 없다
    # 다음 배포: 기록을 history/ 로 옮기고 새 배포(새 id, 다음 세대)로 시작한다
    status, started, _ = start_deploy(k)
    assert status == 202 and started["deployment_id"] != kit.DEPLOYMENT
    archived = json.loads((k.state_dir / "history" / f"{kit.DEPLOYMENT}.json").read_text())
    assert archived["retained"] == {"buckets": [], "db_users": LEFT_BY_INPUTS}
    assert archived["removed"] == {"at": "2026-11-18T11:06:40Z", "by": None, "found": "stacks_absent"}
    assert archived["inputs"] == kit.DRAFT and archived["deployment_id"] == kit.DEPLOYMENT
    record = json.loads((k.state_dir / "deployment.json").read_text())
    assert record["deployment_id"] == started["deployment_id"] and record["generation"] == 2
    assert record["tokens"] == [record["last_request"]] and record["stack_ids"] == {key: None for key in contract.MANAGED_KEYS}


def test_app__a_record_is_not_a_past_deployment_while_a_job_runs_or_one_of_its_stacks_exists(make):
    k = make(jobs=True)
    record = k.deployed()
    assert app_mod.App._gone(record, k.cfn.stacks) is False
    only_deployer = {**kit.no_stacks(), "deployer": kit.stack("deployer")}
    assert app_mod.App._gone(record, only_deployer) is False
    replaced = {**kit.no_stacks(), "deployer": kit.stack("deployer", serial=2)}      # 같은 이름으로 다시 만든 다른 스택
    assert app_mod.App._gone(record, replaced) is True
    unrecorded = {**record, "stack_ids": {**record["stack_ids"], "deployer": None}}  # id 를 적기 전에 멈춘 스택은 그 기록의 것이다
    assert app_mod.App._gone(unrecorded, replaced) is False
    assert app_mod.App._gone(record, kit.no_stacks()) is True
    assert k.app._past(record, kit.no_stacks(), running=None)[0] is None
    assert k.app._past(record, kit.no_stacks(), running="20261118T031502Z-4d5e6f")[0] is record     # 마지막 스택이 지워진 직후의 틈
    assert k.app._past(None, kit.no_stacks())[0] is None and k.app._past(record, k.cfn.stacks)[0] is record


def test_app__deploy_is_refused_for_stacks_this_console_does_not_own_even_if_the_checks_pass(make):
    for scene in ("external", "recoverable", "in_progress"):
        k = make()
        k.deployed()
        if scene == "external":
            k.cfn.stacks["workflow"] = kit.stack("workflow", role=None)
        elif scene == "recoverable":
            k.cfn.stacks["deployer"] = kit.stack("deployer", token=kit.OTHER_TOKEN)
        else:
            k.cfn.stacks["gateway"] = kit.stack("gateway", "UPDATE_IN_PROGRESS")
        digest = k.plan_digest()
        status, body, _ = k.post("deploy", {"confirm": kit.ENV, "digest": digest})
        assert (status, body["code"]) == (409, "state_conflict"), scene
        assert k.post("remove", {"confirm": "delete " + kit.ENV, "digest": k.plan_digest(removal=True)})[1]["code"] == "state_conflict"
        assert k.jobs.records == [] and not (k.state_dir / "requests").exists()


@pytest.mark.parametrize("error, status, code", [(jobs_mod.JobBusy("x"), 409, "job_running"),
                                                 (jobs_mod.JobStartFailed("x"), 500, "job_start_failed")])
def test_app__a_job_that_does_not_start_leaves_a_failed_record(make, error, status, code):
    k = make()
    k.jobs.refuse = error
    got, body, _ = start_deploy(k)
    assert (got, body["code"]) == (status, code)
    if code == "job_start_failed":      # internal 과 달리 화면이 그대로 보여 주는 문장이다
        assert body["error"] == "작업을 시작하지 못했습니다. 콘솔 호스트의 상태를 확인하세요."
    record = json.loads((k.state_dir / "deployment.json").read_text())
    assert record["phase"] == "failed" and record["last_job"] is None
    assert k.store.calls == [("save_record", "deploying"), "write_request", "start_job", ("save_record", "failed")]


# ───────────────────────────── 작업 종료 콜백 ─────────────────────────────

@pytest.mark.parametrize("code, result, phase", [
    (0, "succeeded", "deployed"), (0, "failed", "failed"), (1, "succeeded", "failed"), (0, None, "failed"),
    (0, "running", "failed"), (143, "cancelled", "failed"), (-15, "succeeded", "failed")])
def test_app__exit_callback_decides_from_the_exit_code_and_the_result_file_only(make, code, result, phase):
    k = make()
    assert start_deploy(k)[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    if result:
        k.store.write_result(kit.result_for(request_id, status=result))
    k.cfn.stacks = kit.all_stacks(deployer=kit.stack("deployer", token=request_id))     # 작업이 배포 스택에 자기 토큰을 적었다
    k.store.calls.clear()
    k.jobs.finish(code)
    assert k.jobs.status_seen_by_callback == {JOB: "running"}        # 콜백이 불릴 때 작업 기록은 아직 running 이었다
    record = json.loads((k.state_dir / "deployment.json").read_text())
    assert record["phase"] == phase and record["updated"]["by"] == kit.CALLER
    if result:      # 결과 파일의 스택 id 를 기록에 합쳤다
        assert record["stack_ids"]["workflow"] == kit.stack_id("workflow") and "workflow" in record["started"]
        assert record["role_arn"] == kit.ROLE_ARN
    if phase == "deployed":
        assert k.link.reloads == [(kit.PREFIX, False)] and k.state["BE"].prefix == kit.PREFIX
        assert k.state["INFRA_PREFIX"] == kit.PREFIX and k.state["AGENT_ERROR"] is None
        assert record["connection"] == {"ready": True, "targets": 2, "checked_at": "2026-11-18T11:06:40Z"}
        body = k.get("status")[1]
        assert body["state"] == "deployed" and body["connection"]["ready"] is True and body["prefix_differs"] is True
        assert body["actions"]["reconnect"] is True and body["actions"]["reasons"] == {}
    else:
        assert k.link.reloads == [] and k.state["BE"] is None      # 실패한 배포는 연결을 건드리지 않는다
    # 끝난 배포만 조사 대상 서비스 목록 파일을 방금 배포한 입력과 맞춘다 (서비스 조사를 켜지 않았으므로 지운다)
    assert k.store.calls == (["clear_app_services"] if phase == "deployed" else []) + [("save_record", phase)]
    assert not (k.state_dir / "app_services.json").exists()


SERVICES = {"enabled": True, "environment": "eks:example-eks/shop", "services": ["shop-web", "shop-api"]}


def finish_deploy(k, code=0, status="succeeded", **draft):
    """초안을 저장하고 배포를 시작한 뒤, 러너의 결과 파일을 쓰고 작업을 끝낸다. → 끝난 뒤의 배포 기록"""
    assert start_deploy(k, **draft)[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(request_id, status=status))
    k.cfn.stacks = kit.all_stacks(deployer=kit.stack("deployer", token=request_id))
    k.store.calls.clear()
    k.jobs.finish(code)
    return json.loads((k.state_dir / "deployment.json").read_text())


def test_app__a_finished_deployment_writes_the_investigated_services_to_the_state_directory(make):
    """서비스 조사를 켠 배포가 끝나면 조사 대상 서비스 목록이 상태 디렉터리에 남는다 (릴리스 폴더가 아니다).
    콘솔의 Application Signals 화면과 서비스 조사 시작이 이 파일을 읽는다."""
    k = make()
    listed = k.state_dir / "app_services.json"
    record = finish_deploy(k, app_services=SERVICES)
    assert record["phase"] == "deployed" and record["inputs"]["app_services"] == SERVICES
    assert k.store.calls == ["save_app_services", ("save_record", "deployed")]
    assert json.loads(listed.read_text()) == {
        "version": 1, "namespace": "shop", "target_prefix": "svc-",
        "services": [{"name": "shop-web", "depends_on": [], "stores": []},
                     {"name": "shop-api", "depends_on": [], "stores": []}]}
    assert stat.S_IMODE(listed.stat().st_mode) == 0o600
    # 실패한 배포는 파일을 건드리지 않는다 (앞선 배포의 목록이 그대로다)
    before = listed.read_bytes()
    failed = finish_deploy(k, code=1, status="failed", app_services={**SERVICES, "services": ["shop-web"]})
    assert failed["phase"] == "failed" and listed.read_bytes() == before and k.store.calls == [("save_record", "failed")]
    # 옵션을 끈 배포가 끝나면 이 콘솔이 적어 둔 파일을 지운다
    off = finish_deploy(k, app_services={**SERVICES, "enabled": False})
    assert off["phase"] == "deployed" and not listed.exists()
    assert k.store.calls == ["clear_app_services", ("save_record", "deployed")]


@pytest.mark.parametrize("chosen", [
    {**SERVICES, "environment": "shop"}, {**SERVICES, "environment": ""}, {**SERVICES, "services": []},
    {**SERVICES, "services": ["shop.web", "shop_api", ""]}, {**SERVICES, "enabled": "yes"}, None, "on"])
def test_app__a_selection_that_cannot_name_targets_is_never_written(make, chosen):
    k = make()
    k.store._write("app_services.json", {"namespace": "old"})
    k.app._sync_app_services({"inputs": {"app_services": chosen}})
    assert not (k.state_dir / "app_services.json").exists()


def test_app__names_that_cannot_be_target_ids_are_left_out_of_the_written_list(make):
    k = make()
    k.app._sync_app_services({"inputs": {"app_services": {**SERVICES, "services": ["shop-web", "shop.api", 7]}}})
    written = json.loads((k.state_dir / "app_services.json").read_text())
    assert written["namespace"] == "shop" and [item["name"] for item in written["services"]] == ["shop-web"]
    k.app._sync_app_services({"inputs": None})                # 입력 없이 가져온 배포: 적어 둔 목록을 지운다
    assert not (k.state_dir / "app_services.json").exists()


def test_app__exit_callback_of_a_stale_request_changes_nothing(make):
    k = make()
    assert start_deploy(k)[0] == 202
    record = json.loads((k.state_dir / "deployment.json").read_text())
    k.store._write("deployment.json", {**record, "last_request": kit.OTHER_TOKEN})
    before = kit.tree(k.state_dir)
    k.jobs.finish(0)
    assert kit.tree(k.state_dir) == before and k.link.reloads == []


def test_app__exit_callback_failure_reaches_the_job_record_by_type_only(make):
    k = make()
    assert start_deploy(k)[0] == 202

    def broken(record):
        raise OSError(f"cannot write /var/lib/example/{kit.ACCOUNT}/deployment.json")
    k.store.save_record = broken
    with pytest.raises(RuntimeError) as caught:
        k.jobs.finish(0)
    assert str(caught.value) == "OSError" and caught.value.__cause__ is None      # 설치 콘솔의 Jobs 가 이 문장을 작업 기록에 적는다


# ───────────────────────────── POST remove ─────────────────────────────

def start_remove(k):
    k.store.calls.clear()
    return k.post("remove", {"confirm": "delete " + kit.ENV, "digest": k.plan_digest(removal=True)})


def test_app__removal_disconnects_at_start_and_archives_after_success(make):
    k = make(connected=True, jobs=True)
    record = k.deployed()
    record["retained_buckets"] = ["example-env-bootstrap-artifactsbucket-rolledback"]
    k.store._write("deployment.json", record)
    status, body, _ = start_remove(k)
    assert status == 202 and body == {"job_id": JOB, "deployment_id": kit.DEPLOYMENT}
    assert k.store.calls == [("save_record", "deployed"), ("save_record", "removing"), "write_request", "start_job",
                             ("save_record", "removing")]
    # 작업이 시작된 직후에 끊는다: 스택이 사라지는 동안 이 콘솔은 조사를 시작하지 않는다
    assert k.link.reloads == [(None, True)] and k.state["BE"] is None
    assert k.state["AGENT_ERROR"] == link_mod.NOT_DEPLOYED + link_mod.HINT
    job = k.jobs.records[0]
    assert (job["kind"], job["title"], job["meta"]["action"]) == ("ai-remove", "AI 스택 제거", "remove")
    saved = json.loads((k.state_dir / "deployment.json").read_text())
    assert saved["phase"] == "removing" and saved["tokens"] == [kit.TOKEN, saved["last_request"]]
    request = json.loads((k.state_dir / "requests" / (saved["last_request"] + ".json")).read_text())
    assert request["action"] == "remove" and [item["key"] for item in request["stacks"]][-1] == "deployer"
    assert k.get("status")[1]["state"] == "removing"
    retained = {"buckets": ["example-env-bootstrap-artifactsbucket-abc"],
                "db_users": [{"engine": "postgresql", "endpoint": "example-db-postgresql.x.example.internal",
                              "users": ["example_env_ro", "example_env_act"]}], "notes": []}
    k.store.write_result(kit.result_for(saved["last_request"], action="remove", retained=retained))
    k.cfn.stacks = kit.no_stacks()
    k.jobs.finish(0)
    assert k.link.reloads == [(None, True), (None, True)] and k.state["INFRA_PREFIX"] == kit.CONSOLE_PREFIX
    assert not (k.state_dir / "deployment.json").exists()
    archived = json.loads((k.state_dir / "history" / f"{kit.DEPLOYMENT}.json").read_text())
    assert archived["removed"] == {"at": "2026-11-18T11:06:40Z", "by": kit.CALLER}
    assert archived["retained"]["buckets"] == ["example-env-bootstrap-artifactsbucket-abc",
                                               "example-env-bootstrap-artifactsbucket-rolledback"]
    assert archived["retained"]["db_users"] == retained["db_users"] and archived["inputs"] == kit.DRAFT
    # DB 계정은 남는다: 저장된 초안의 계정 이름은 다음 세대의 기본 이름으로 바뀌어 있다
    assert json.loads((k.state_dir / "draft.json").read_text()) == {
        **kit.DRAFT, "db_users": {"readonly": "example_env_ro_g2", "action": "example_env_act_g2"}}
    body = k.get("status")[1]
    assert body["state"] == "not_deployed" and body["deployment"] is None and body["infra_prefix"] == kit.CONSOLE_PREFIX
    assert body["retained"] == {"buckets": archived["retained"]["buckets"],
                                "db_users": [{"engine": "postgresql", "identifier": kit.DRAFT["databases"]["postgresql"],
                                              "users": ["example_env_ro", "example_env_act"]}]}
    assert body["actions"]["deploy"] is True and body["connection"]["ready"] is False


def test_app__a_finished_removal_clears_the_investigated_services_and_a_failed_one_keeps_them(make):
    k = make(connected=True, jobs=True)
    k.deployed()
    listed = k.state_dir / "app_services.json"
    k.store._write("app_services.json", {"version": 1, "namespace": "shop", "target_prefix": "svc-", "services": []})
    assert start_remove(k)[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(request_id, action="remove", status="failed"))
    k.store.calls.clear()
    k.jobs.finish(1)
    assert listed.exists() and "clear_app_services" not in k.store.calls      # 스택이 남아 있다: 목록도 남긴다
    assert start_remove(k)[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(request_id, action="remove"))
    k.cfn.stacks = kit.no_stacks()
    k.store.calls.clear()
    k.jobs.finish(0)
    assert not listed.exists() and not (k.state_dir / "deployment.json").exists()
    assert k.store.calls.index("archive_record") < k.store.calls.index("clear_app_services")


def test_app__a_removal_whose_result_says_succeeded_is_archived_whatever_the_exit_code(make):
    """작업이 끝나는 순간에 "취소" 가 들어오면 설치 콘솔의 Jobs 는 종료 코드 0 을 -15 로 바꿔 콜백에 넘긴다. 러너는 여섯 스택이
    모두 사라진 뒤에야 결과에 succeeded 를 적으므로, 제거는 결과 파일만 본다 (실패로 읽으면 남은 DB 계정 이름을 잃는다)."""
    k = make(connected=True, jobs=True)
    k.deployed()
    assert start_remove(k)[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(request_id, action="remove", retained={
        "buckets": ["example-env-bootstrap-artifactsbucket-abc"], "db_users": RETAINED_USERS, "notes": []}))
    k.cfn.stacks = kit.no_stacks()
    k.jobs.finish(-15, status="cancelled")
    assert not (k.state_dir / "deployment.json").exists()
    archived = json.loads((k.state_dir / "history" / f"{kit.DEPLOYMENT}.json").read_text())
    assert archived["retained"]["db_users"] == RETAINED_USERS
    assert k.link.reloads == [(None, True), (None, True)]
    assert k.get("inventory")[1]["defaults"]["db_users"] == {"readonly": "example_env_ro_g2", "action": "example_env_act_g2"}


@pytest.mark.parametrize("code, result", [(1, "failed"), (143, "cancelled"), (0, "failed"), (1, None)])
def test_app__removal_reconnects_after_failure_or_cancel(make, code, result):
    k = make(connected=True, jobs=True)
    k.deployed()
    assert start_remove(k)[0] == 202 and k.state["BE"] is None
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    if result:
        k.store.write_result(kit.result_for(request_id, action="remove", status=result))
    k.jobs.finish(code)
    assert k.link.reloads == [(None, True), (kit.PREFIX, False)]      # 스택이 남아 있으면 다시 연결된다
    assert k.state["BE"] is not None and k.state["BE"].prefix == kit.PREFIX and k.state["AGENT_ERROR"] is None
    record = json.loads((k.state_dir / "deployment.json").read_text())
    assert record["phase"] == "failed" and not (k.state_dir / "history").exists()
    assert k.get("status")[1]["actions"]["remove"] is True            # 다시 실행하면 멈춘 곳부터 이어진다


RETAINED_USERS = [{"engine": "postgresql", "endpoint": "example-db-postgresql.x.example.internal",
                   "users": ["example_env_ro", "example_env_act"]}]
# 브라우저로 나가는 모양: 호스트 이름 대신 그 배포가 고른 DB 의 식별자
RETAINED_PUBLIC = [{"engine": "postgresql", "identifier": kit.DRAFT["databases"]["postgresql"],
                    "users": ["example_env_ro", "example_env_act"]}]


def test_app__a_second_removal_attempt_keeps_what_the_first_one_retained(make):
    """제거가 bootstrap 스택을 지운 뒤에 멈췄다가 다시 실행되면, 뒤의 작업은 그 스택을 읽지 못해 버킷과 DB 계정을 비운 채로
    적는다. 앞선 시도가 남긴 것이 history/ 에 남아야 다음 배포가 같은 계정 이름을 거부하고, 화면이 남은 버킷을 보여 준다.
    실제 Store 로 본다: 결과 파일의 retained 를 기록에 합쳐 주는 쪽이 Store 다."""
    from aideploy import store as store_mod
    k = make(connected=True, jobs=True)
    k.deployed()
    k.app.store = store_mod.Store(k.state_dir)
    assert start_remove(k)[0] == 202
    first = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(first, action="remove", status="failed", retained={
        "buckets": ["example-env-bootstrap-artifactsbucket-abc"], "db_users": RETAINED_USERS, "notes": ["수동 정리"]}))
    k.jobs.finish(1)
    # 제거 작업은 첫 단계에서 "남을 것" 을 적는다. bootstrap 스택이 아직 있으면 그 버킷과 계정은 쓰이는 중이다
    assert k.get("status")[1]["retained"] is None
    k.cfn.stacks = {**kit.no_stacks(), "deployer": kit.stack("deployer", token=first)}     # bootstrap 까지 지우고 멈췄다
    body = k.get("status")[1]
    assert body["state"] == "incomplete" and body["retained"] == {
        "buckets": ["example-env-bootstrap-artifactsbucket-abc"], "db_users": RETAINED_PUBLIC}
    assert start_remove(k)[0] == 202
    second = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    assert second != first
    k.store.write_result(kit.result_for(second, action="remove", retained={"buckets": [], "db_users": [], "notes": []}))
    k.cfn.stacks = kit.no_stacks()
    k.jobs.finish(0)
    archived = json.loads((k.state_dir / "history" / f"{kit.DEPLOYMENT}.json").read_text())
    assert archived["retained"] == {"buckets": ["example-env-bootstrap-artifactsbucket-abc"], "db_users": RETAINED_USERS,
                                    "notes": ["수동 정리"]}
    assert not (k.state_dir / "deployment.json").exists()
    body = k.get("status")[1]
    assert body["state"] == "not_deployed" and body["retained"] == {
        "buckets": ["example-env-bootstrap-artifactsbucket-abc"], "db_users": RETAINED_PUBLIC}


def test_app__merge_retained_is_a_union_that_never_drops_an_earlier_entry():
    """합치는 규칙은 store.merge_retained 하나다 (기록에 결과를 합칠 때와 종료 콜백이 같이 쓴다)."""
    from aideploy import store as store_mod
    latest = {"buckets": ["b2"], "db_users": [{"engine": "mysql", "endpoint": "m.example.internal", "users": ["u"]}], "notes": []}
    earlier = {"buckets": ["b1", "b2", "", None], "db_users": RETAINED_USERS + ["broken"], "notes": ["n"]}
    merged = store_mod.merge_retained(earlier, latest, ["b3", "b1"])
    assert merged == {"buckets": ["b2", "b1", "b3"], "db_users": [latest["db_users"][0], *RETAINED_USERS], "notes": ["n"]}
    assert latest["buckets"] == ["b2"] and len(latest["db_users"]) == 1            # 받은 값은 바꾸지 않는다
    assert store_mod.merge_retained(None, None) == {"buckets": [], "db_users": []}
    assert store_mod.merge_retained("y", "x", None) == {"buckets": [], "db_users": []}
    assert store_mod.merge_retained({"notes": ["old"]}, {"buckets": ["b"], "notes": ["kept"]}) == {
        "buckets": ["b"], "db_users": [], "notes": ["kept"]}
    assert store_mod.merge_retained(merged, merged, merged["buckets"]) == merged   # 여러 번 합쳐도 같다
    assert not hasattr(app_mod, "merge_retained")


def test_app__browser_copies_of_what_was_retained_carry_the_database_identifier_never_the_host_name(make):
    """남은 DB 계정 행의 엔드포인트(호스트 이름)는 디스크에만 둔다: 상태, 제거 미리보기, 작업 결과 어디로도 나가지 않는다."""
    k = make(connected=True, jobs=True)
    k.deployed()
    status, body, _ = k.get("removal-plan")
    assert status == 200 and body["plan"]["retained"] == {
        "buckets": [f"{kit.ENV}-bootstrap-artifactsbucket-example"],
        "db_users": [{"engine": "postgresql", "identifier": kit.DRAFT["databases"]["postgresql"],
                      "users": ["example_env_ro", "example_env_act"]}], "notes": ["S3 버킷은 남습니다."]}
    assert start_remove(k)[0] == 202                              # 지문은 원래 계획(엔드포인트 포함)으로 만든 것 그대로 맞는다
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(request_id, action="remove", status="failed", retained={
        "buckets": ["example-env-bootstrap-artifactsbucket-abc"], "db_users": RETAINED_USERS, "notes": ["수동 정리"]}))
    k.jobs.finish(1)
    job = k.get("jobs/" + JOB)[1]
    assert job["result"]["retained"] == {"buckets": ["example-env-bootstrap-artifactsbucket-abc"], "db_users": RETAINED_PUBLIC,
                                         "notes": ["수동 정리"]}
    for reply in (body, job, k.get("status")[1], k.get("jobs")[1]):
        text = json.dumps(reply, ensure_ascii=False)
        assert "example.internal" not in text and '"endpoint"' not in text
    assert app_mod.public_retained(None) is None and app_mod.public_retained(["S3 버킷"]) is None
    assert app_mod.public_retained({"db_users": ["broken", {"engine": "mysql", "identifier": "x-mysql", "endpoint": "h", "users": ["u", 7]}]}) \
        == {"buckets": [], "db_users": [{"engine": "mysql", "identifier": "x-mysql", "users": ["u"]}]}


def test_app__removal_needs_the_delete_phrase_a_record_and_passing_checks(make):
    k = make(connected=True)
    assert k.post("remove", {"confirm": "delete " + kit.ENV, "digest": "0" * 64})[1]["code"] == "state_conflict"   # 기록 없음
    k.deployed()
    digest = k.plan_digest(removal=True)
    for confirm in (kit.ENV, "delete", "DELETE " + kit.ENV, "delete  " + kit.ENV):
        assert k.post("remove", {"confirm": confirm, "digest": digest})[1]["code"] == "confirm_mismatch"
    assert k.post("remove", {"confirm": "delete " + kit.ENV, "digest": "0" * 64})[1]["code"] == "plan_changed"
    k.preflight.removal_checks = [{"id": "R06", "severity": "error", "title": "알람 규칙", "detail": "x", "field": None}]
    status, body, _ = k.post("remove", {"confirm": "delete " + kit.ENV, "digest": k.plan_digest(removal=True)})
    assert (status, body["code"]) == (409, "preflight_failed") and body["checks"][0]["id"] == "R06"
    assert k.jobs.records == [] and k.link.reloads == [] and k.state["BE"] is not None      # 거부한 제거는 연결을 끊지 않는다


# ───────────────────────────── POST recover ─────────────────────────────

def test_app__recover_keeps_the_inputs_of_a_record_with_the_same_deployment_id(make):
    k = make()
    record = k.deployed()
    k.cfn.stacks["deployer"] = kit.stack("deployer", token=kit.OTHER_TOKEN)       # 같은 배포를 다른 콘솔이 마지막으로 다뤘다
    assert k.get("status")[1]["state"] == "recoverable"
    k.store.calls.clear()
    status, body, _ = k.post("recover", {"confirm": kit.ENV})
    assert status == 200 and set(body) == STATUS_KEYS and body["state"] == "deployed"
    assert body["deployment"]["recovered"] is True and body["deployment"]["has_inputs"] is True
    assert body["actions"]["deploy"] is True and body["actions"]["remove"] is True
    assert k.plan.calls[-1][0] == "adopted_record" and k.plan.calls[-1][1]["deployment_id"] == record["deployment_id"]
    saved = json.loads((k.state_dir / "deployment.json").read_text())
    assert saved["inputs"] == kit.DRAFT and saved["tokens"] == [kit.OTHER_TOKEN]
    assert saved["connection"] == {"ready": True, "targets": 2, "checked_at": "2026-11-18T11:06:40Z"}
    assert k.link.reloads == [(kit.PREFIX, False)] and k.state["INFRA_PREFIX"] == kit.PREFIX      # 가져온 접두사로 다시 연결한다
    assert k.discovery.calls[-1]["refresh"] is True
    assert k.logs and re.fullmatch(r"\[\d\d:\d\d:\d\d\] ai-deploy recover by \S+ job -", k.logs[-1]) and not kit.leaks(k.logs[-1])


@pytest.mark.parametrize("local_record", [None, "other_deployment"])
def test_app__recover_without_a_matching_record_has_no_inputs_and_cannot_be_rerun(make, local_record):
    k = make()
    k.cfn.stacks = kit.all_stacks()
    if local_record:      # 이 콘솔에는 다른 배포의 기록만 있다: 그 입력을 이어 쓰지 않는다
        k.store._write("deployment.json", kit.record_for(kit.all_stacks(), deployment="20261101T000000Z-ffffff",
                                                         token=kit.OTHER_TOKEN))
    assert k.get("status")[1]["actions"] == {"deploy": False, "remove": False, "reconnect": False, "recover": True,
                                             "reasons": {"deploy": app_mod.REASONS["recoverable"],
                                                         "remove": app_mod.REASONS["recoverable"],
                                                         "reconnect": app_mod.REASONS["recoverable"]}}
    status, body, _ = k.post("recover", {"confirm": kit.ENV})
    assert status == 200 and body["state"] == "deployed" and k.plan.calls[-1] == ("adopted_record", None)
    assert body["deployment"] == {"id": kit.DEPLOYMENT, "generation": 1, "infra_mode": "existing", "phase": "deployed",
                                  "recovered": True, "has_inputs": False, "created_at": "2026-11-18T11:06:40Z",
                                  "engines": ["postgresql", "mysql", "sqlserver"],      # bootstrap 스택에 Enable* 이 없다 → 세 엔진
                                  "created_by": kit.CALLER.replace(kit.ACCOUNT, "***")}
    assert body["actions"]["deploy"] is False and body["actions"]["reasons"]["deploy"] == app_mod.REASONS["no_inputs"]
    assert body["actions"]["remove"] is True and body["actions"]["reconnect"] is True
    # 입력이 없는 배포: 미리보기와 다시 실행은 안 되고, 제거 계획은 된다
    k.store._write("draft.json", kit.DRAFT)
    assert k.get("plan")[1]["code"] == "state_conflict"
    assert k.post("deploy", {"confirm": kit.ENV, "digest": "0" * 64})[1]["code"] == "state_conflict"
    assert k.get("removal-plan")[0] == 200
    assert k.jobs.records == []


def test_app__recover_needs_the_environment_name_and_state_recoverable(make):
    k = make()
    k.cfn.stacks = kit.all_stacks()
    for body in ({}, {"confirm": 7}, {"confirm": kit.ENV, "digest": "x"}):
        assert k.post("recover", body)[1]["code"] == "bad_request"
    assert k.post("recover", {"confirm": "delete " + kit.ENV})[1]["code"] == "confirm_mismatch"
    assert k.store.calls == [] and k.link.reloads == [] and k.discovery.calls == []
    for scene in ("not_deployed", "deployed", "external", "conflict"):
        k = make()
        if scene == "deployed":
            k.deployed()
        elif scene == "external":
            k.cfn.stacks = {**kit.no_stacks(), "workflow": kit.stack("workflow", role=None)}
        elif scene == "conflict":
            k.cfn.stacks = kit.all_stacks(workflow=kit.stack("workflow", role=None))
        k.store.calls.clear()
        status, body, _ = k.post("recover", {"confirm": kit.ENV})
        assert (status, body["code"]) == (409, "state_conflict"), scene
        assert not any(name == "adopted_record" for name, _ in k.plan.calls) and k.link.reloads == []
    k = make()                                   # 배포 스택에 쓸 만한 값이 없다 (plan.adopted_record 가 ValueError)
    k.cfn.stacks = kit.all_stacks()
    k.cfn.stacks["deployer"]["outputs"].pop(contract.OUT_DEPLOYMENT_ID)
    k.cfn.stacks["deployer"]["tags"].pop(contract.TAG_DEPLOYMENT_ID)
    status, body, _ = k.post("recover", {"confirm": kit.ENV})
    assert (status, body["code"]) == (409, "state_conflict") and not kit.leaks(body) and not k.state_dir.exists()


def test_app__recover_keeps_the_inputs_when_the_deployer_stack_has_no_outputs(make):
    """만들다 롤백된 배포 스택에는 출력이 없다. 배포 id 는 파라미터·태그에도 있고 (plan.adopted_record 가 그 순서로 읽는다),
    같은 배포의 기록이 이 콘솔에 있으면 그 입력을 이어 쓴다."""
    k = make()
    record = k.deployed()
    rolled_back = kit.stack("deployer", "ROLLBACK_COMPLETE", token=kit.OTHER_TOKEN)
    rolled_back["outputs"] = {}
    rolled_back["parameters"].update(DeploymentId=kit.DEPLOYMENT, InfraPrefix=kit.PREFIX)
    k.cfn.stacks = {**kit.no_stacks(), "deployer": rolled_back}
    assert k.get("status")[1]["state"] == "recoverable"
    status, body, _ = k.post("recover", {"confirm": kit.ENV})
    assert status == 200 and body["deployment"]["has_inputs"] is True and body["deployment"]["id"] == kit.DEPLOYMENT
    assert k.plan.calls[-1][0] == "adopted_record" and k.plan.calls[-1][1]["deployment_id"] == record["deployment_id"]
    assert json.loads((k.state_dir / "deployment.json").read_text())["inputs"] == kit.DRAFT
    # 태그에만 id 가 있어도 같다. 다른 배포의 id 면 입력을 이어 쓰지 않는다
    for parameters, tag, kept in (({"InfraPrefix": kit.PREFIX}, kit.DEPLOYMENT, True),
                                  ({"InfraPrefix": kit.PREFIX, "DeploymentId": "20261101T000000Z-ffffff"}, kit.DEPLOYMENT, False)):
        k = make()
        k.deployed()
        other = kit.stack("deployer", "ROLLBACK_COMPLETE", token=kit.OTHER_TOKEN)
        other["outputs"] = {}
        other["parameters"].update(parameters)
        other["tags"][contract.TAG_DEPLOYMENT_ID] = tag
        k.cfn.stacks = {**kit.no_stacks(), "deployer": other}
        status, body, _ = k.post("recover", {"confirm": kit.ENV})
        assert status == 200 and body["deployment"]["has_inputs"] is kept, parameters
        assert (k.plan.calls[-1][1] is not None) is kept


# ───────────────────────────── POST reconnect ─────────────────────────────

def test_app__reconnect_rebuilds_the_backend_with_the_effective_prefix(make):
    k = make()
    assert k.post("reconnect")[1]["code"] == "state_conflict"                     # 기록 없음
    k.deployed()
    k.store.calls.clear()
    status, body, _ = k.post("reconnect")
    assert (status, body) == (200, {"connection": {"ready": True, "targets": 2, "amp": True, "harness": False,
                                                   "checked_at": "2026-11-18T11:06:40Z"}})
    assert k.link.reloads == [(kit.PREFIX, False)] and k.state["BE"].prefix == kit.PREFIX
    assert k.store.calls == [("save_record", "deployed")]
    assert json.loads((k.state_dir / "deployment.json").read_text())["connection"]["ready"] is True
    assert k.post("reconnect", {"prefix": "other"})[1]["code"] == "bad_request"
    k.backend_class.fail = SystemExit("no exports for " + kit.CALLER)             # 다시 만들지 못해도 이전 연결은 남는다
    status, body, _ = k.post("reconnect")
    assert status == 200 and body["connection"]["ready"] is True and set(body["connection"]) == {
        "ready", "targets", "amp", "harness", "checked_at"}
    k.cfn.stacks["workflow"] = kit.stack("workflow", role=None)                   # deployed · incomplete 가 아니면 거부
    assert k.post("reconnect")[1]["code"] == "state_conflict"


def test_app__reconnect_with_skip_agent_is_409_agent_skipped(make):
    k = make(skip_agent=True)
    k.deployed()
    status, body, _ = k.post("reconnect")
    assert (status, body["code"]) == (409, "agent_skipped") and k.link.reloads == [] and k.backend_class.made == 0


# ───────────────────────────── 작업 조회 · 취소 ─────────────────────────────

def test_app__job_views_hide_argv_process_ids_paths_and_arns(make):
    k = make()
    status, body, _ = k.get("jobs")
    assert (status, body) == (200, {"jobs": []}) and k.created_jobs == [] and not k.state_dir.exists()
    assert k.get(f"jobs/{JOB}")[0] == 404 and k.get(f"jobs/{JOB}/log")[0] == 404
    assert start_deploy(k)[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    listed = k.get("jobs")[1]["jobs"]
    assert listed == [{"id": JOB, "kind": "ai-deploy", "title": "AI 스택 배포", "status": "running", "step": None,
                       "started": "2026-11-18T03:15:02Z", "ended": None, "exit_code": None,
                       "by": kit.CALLER.replace(kit.ACCOUNT, "***")}]
    status, body, _ = k.get(f"jobs/{JOB}")
    assert status == 200 and body == listed[0]                                    # 결과 파일이 아직 없다
    code_key = "executor/code/dbops-executor-" + request_id + "-123456789abc.zip"
    k.store.write_result(kit.result_for(request_id, status="running",
                                        activity_policy_bundle={"sha256": "a" * 64, "code_key": code_key}))
    status, body, _ = k.get(f"jobs/{JOB}")
    assert status == 200 and body["result"]["status"] == "running" and len(body["result"]["steps"]) == 9
    assert "role_arn" not in body["result"] and "activity_policy_bundle" not in body["result"]
    assert code_key not in json.dumps(body)
    assert body["result"]["steps"][3]["stack"] == {"name": "example-env-bootstrap", "status": "CREATE_COMPLETE"}
    text = json.dumps(body, ensure_ascii=False)
    assert "argv" not in text and "pgid" not in text and str(k.state_dir) not in text and "stack_id" not in text
    assert not kit.leaks(body)
    status, body, _ = k.get(f"jobs/{JOB}/log?offset=0")
    assert status == 200 and body["text"].startswith("[1/9]") and body["next"] == len(body["text"])
    assert k.get(f"jobs/{JOB}/log?offset={body['next']}")[1] == {"text": "", "next": body["next"]}
    for bad in ("offset=-1", "offset=1e3", "offset=", "offset=1&offset=2", "offset=9999999999999"):
        assert k.get(f"jobs/{JOB}/log?{bad}")[0] == 400
    assert k.get("jobs/20261118T031502Z-000000")[0] == 404


def test_app__cancel_asks_the_runner_to_stop_and_reminds_about_cloudformation(make):
    k = make()
    assert k.post(f"jobs/{JOB}/cancel")[0] == 404                                 # 작업 실행기가 아직 없다
    assert start_deploy(k)[0] == 202
    assert k.post(f"jobs/{JOB}/cancel", {"force": True})[1]["code"] == "bad_request"
    status, body, _ = k.post(f"jobs/{JOB}/cancel")
    assert status == 200 and body["id"] == JOB and body["status"] == "cancelling" and "CloudFormation" in body["message"]
    assert set(body) == {"id", "kind", "title", "status", "step", "started", "ended", "exit_code", "by", "message"}
    assert re.fullmatch(r"\[\d\d:\d\d:\d\d\] ai-deploy cancel by \S+ job " + JOB, k.logs[-1])
    k.jobs.finish(143, "cancelled")
    status, body, _ = k.post(f"jobs/{JOB}/cancel")
    assert (status, body["code"]) == (409, "state_conflict")
    assert k.post("jobs/20261118T031502Z-000000/cancel")[0] == 404


# ───────────────────────────── 잠금 · 기록에 남는 사람 ─────────────────────────────

def test_app__every_read_then_write_sequence_holds_the_server_lock(make):
    k = make(jobs=True)
    k.deployed()
    held = []
    for name in ("save_draft", "save_record", "archive_record", "write_request"):
        real = getattr(k.store, name)
        setattr(k.store, name, lambda value, real=real, name=name: (held.append((name, k.app._lock._is_owned())), real(value))[1])
    real_reload = k.link.reload
    k.link.reload = lambda *a, **kw: (held.append(("reload", k.app._lock._is_owned())), real_reload(*a, **kw))[1]
    assert k.post("draft", {"draft": kit.DRAFT})[0] == 200
    assert k.post("reconnect")[0] == 200
    assert k.post("deploy", {"confirm": kit.ENV, "digest": k.plan_digest()})[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(request_id))
    k.jobs.finish(0)                                                              # 작업 종료 콜백
    assert k.post("remove", {"confirm": "delete " + kit.ENV, "digest": k.plan_digest(removal=True)})[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(request_id, action="remove"))
    k.jobs.finish(0)
    k.cfn.stacks = kit.all_stacks()
    assert k.post("recover", {"confirm": kit.ENV})[0] == 200
    assert {name for name, _ in held} == {"save_draft", "save_record", "archive_record", "write_request", "reload"}
    assert all(owned for _, owned in held), held
    assert k.app._lock._is_owned() is False


def test_app__who_is_the_signed_in_user_in_web_mode_and_the_caller_arn_in_local_mode(make):
    web = make(mode="web")
    assert start_deploy(web)[0] == 202
    record = json.loads((web.state_dir / "deployment.json").read_text())
    assert record["created"]["by"] == "cognito:operator@example.com#0a1b2c3d" == web.jobs.records[0]["meta"]["by"]
    assert web.logs[-1].endswith("ai-deploy deploy by cognito:operator@example.com#0a1b2c3d job " + JOB)
    local = make()
    handler = kit.FakeHandler("POST", "/api/ai-deploy/reconnect")
    assert local.app.who(handler) == "local-console"                             # AI 연결이 없어도 죽지 않는다 (BE 를 읽지 않는다)
    assert local.app.who(handler, kit.facts()) == kit.CALLER
    connected = make(connected=True)
    assert connected.app.who(handler) == kit.CALLER
    assert web.app.who(kit.FakeHandler("GET", "/api/ai-deploy/status")) == "unknown"


def test_app__the_account_id_is_scrubbed_even_before_any_aws_call(make):
    """계정 ID 를 아직 모를 때도(시작 직후, 기록 없음) ARN 의 계정 자리는 지운다. 알게 된 뒤에는 어디에 있든 지운다."""
    k = make(jobs=True)
    k.jobs.records.append(old_job())
    body = k.get("jobs")[1]
    assert body["jobs"][0]["by"] == kit.CALLER.replace(kit.ACCOUNT, "***") and not kit.leaks(body)
    assert k.app.scrub({"note": f"account {kit.ACCOUNT}"}) == {"note": f"account {kit.ACCOUNT}"}     # 아직 모른다
    k.store._write("history/20261117T000000Z-aaaaaa.json", {"deployment_id": "20261117T000000Z-aaaaaa", "account_id": kit.ACCOUNT})
    assert k.app.scrub({"note": f"account {kit.ACCOUNT}", "n": 5, "list": [kit.ACCOUNT, None]}) == {
        "note": "account ***", "n": 5, "list": ["***", None]}


def test_app__a_failing_draft_update_after_removal_does_not_fail_the_removal(make):
    k = make(connected=True, jobs=True)
    k.deployed()
    assert start_remove(k)[0] == 202
    request_id = json.loads((k.state_dir / "deployment.json").read_text())["last_request"]
    k.store.write_result(kit.result_for(request_id, action="remove"))
    k.model.default_draft = lambda ctx, facts, history: (_ for _ in ()).throw(KeyError(kit.CALLER))
    k.jobs.finish(0)                                                              # 콜백은 예외를 내지 않는다
    assert (k.state_dir / "history" / f"{kit.DEPLOYMENT}.json").is_file() and not (k.state_dir / "deployment.json").exists()
    assert json.loads((k.state_dir / "draft.json").read_text()) == kit.DRAFT
    assert k.logs[-1].endswith("ai-deploy draft update failed: KeyError") and not kit.leaks(k.logs[-1])
