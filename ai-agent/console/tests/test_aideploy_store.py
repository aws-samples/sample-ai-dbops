"""
AI 스택 배포(aideploy)의 상태 디렉터리 store.py 시험. 임시 디렉터리만 쓴다 (AWS 호출 없음).

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_store.py
"""

import copy
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import model_kit as kit  # noqa: E402
from aideploy import contract as c  # noqa: E402
from aideploy import store as store_mod  # noqa: E402
from aideploy.store import Store, merge_result  # noqa: E402


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def snapshot(root: Path) -> dict:
    """디렉터리 아래 모든 것의 (종류, 권한, 내용 해시). 읽기가 아무것도 바꾸지 않았는지 볼 때 쓴다."""
    out = {}
    for path in sorted(root.rglob("*")):
        body = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        out[str(path.relative_to(root))] = (path.is_dir(), mode(path), body, os.stat(path).st_mtime_ns)
    return out


@pytest.fixture
def state(tmp_path):
    return tmp_path / "modules" / "ai-deploy"          # 아직 없는 디렉터리


def write_result(state: Path, result: dict) -> None:
    """실행기가 하는 일: results/<요청 id>.json 을 쓴다."""
    (state / "results").mkdir(parents=True, exist_ok=True)
    (state / "results" / f"{result['request_id']}.json").write_text(json.dumps(result), encoding="utf-8")


# ───────────────────────────── 읽기는 만들지 않는다 ─────────────────────────────

def test_store__constructor_and_reads_never_create_the_directory(state):
    store = Store(state)
    assert store.effective_prefix(kit.ENV, kit.REGION) is None
    assert store.load_draft() is None and store.load_record() is None and store.view_record() is None
    assert store.history() == [] and store.read_result(kit.REQUEST_ID) is None
    for name in ("jobs_root", "work", "venv", "pip_cache", "results", "lock"):
        store.path(name)
    assert not state.exists() and not state.parent.exists()


def test_store__effective_prefix_reads_the_record_and_never_creates(state):
    store = Store(str(state))                              # 문자열 경로도 받는다
    store.save_record(kit.record(infra_prefix="example"))
    before = snapshot(state)
    assert store.effective_prefix(kit.ENV, kit.REGION) == "example"
    assert store.effective_prefix("other-env", kit.REGION) is None          # 다른 환경의 기록은 쓰지 않는다
    assert store.effective_prefix(kit.ENV, "us-east-1") is None
    assert snapshot(state) == before and sorted(os.listdir(state)) == ["deployment.json"]


@pytest.mark.parametrize("prefix", [None, "", 7, "ab", "has space", "x;y", "Example", "trailing-", "예시", "a" * 41])
def test_store__effective_prefix_ignores_unusable_values(state, prefix):
    store = Store(state)
    store.save_record(kit.record(infra_prefix=prefix))
    assert store.effective_prefix(kit.ENV, kit.REGION) is None


def test_store__reads_leave_the_state_directory_byte_identical(state):
    store = Store(state)
    store.save_draft(kit.draft())
    store.save_record(kit.record())
    store.archive_record(kit.history_entry())
    store.save_record(kit.record())
    write_result(state, kit.result(status="running", steps=[("deployer", "succeeded", kit.stack_id("deployer")),
                                                             ("bootstrap", "running", None)]))
    before = snapshot(state)
    for _ in range(3):
        store.effective_prefix(kit.ENV, kit.REGION)
        store.load_draft(), store.load_record(), store.view_record(), store.history()
        store.read_result(kit.REQUEST_ID)
    assert snapshot(state) == before


# ───────────────────────────── 쓰기: 원자적, 0700 / 0600 ─────────────────────────────

def test_store__first_write_creates_a_private_directory_and_private_files(state):
    old = os.umask(0o022)                                 # 호스트는 UMask=0077 이지만 그것에 기대지 않는다
    try:
        store = Store(state)
        store.save_draft(kit.draft())
        store.save_record(kit.record())
        path = store.write_request({"request_id": kit.REQUEST_ID, "action": "deploy"})
        store.archive_record(kit.history_entry())
    finally:
        os.umask(old)
    assert mode(state) == 0o700 and mode(state / "requests") == 0o700 and mode(state / "history") == 0o700
    for file in (state / "draft.json", Path(path), state / "history" / "20261101T000000Z-aaaaaa.json"):
        assert file.is_file() and mode(file) == 0o600, file
    assert Path(path) == state / "requests" / f"{kit.REQUEST_ID}.json"


def test_store__a_directory_that_was_created_open_is_closed_by_the_next_write(state):
    """상태 디렉터리를 다른 곳(작업 실행기, 운영자)이 먼저 열린 권한으로 만들었어도 쓰는 순간 0700 이 된다."""
    state.mkdir(parents=True)
    (state / "requests").mkdir()
    os.chmod(state, 0o755)
    os.chmod(state / "requests", 0o775)
    store = Store(state)
    store.load_record(), store.view_record(), store.history(), store.effective_prefix(kit.ENV, kit.REGION)
    assert mode(state) == 0o755                            # 읽기는 권한도 바꾸지 않는다
    store.save_draft(kit.draft())
    assert mode(state) == 0o700 and mode(state / "requests") == 0o775       # 쓰지 않은 디렉터리는 그대로
    store.write_request({"request_id": kit.REQUEST_ID, "action": "deploy"})
    assert mode(state / "requests") == 0o700 and mode(state / "draft.json") == 0o600


def test_store__round_trip_and_no_temporary_file_is_left(state):
    store = Store(state)
    draft = kit.draft(notify_email="ops@example.com")
    record = kit.record()
    store.save_draft(draft)
    store.save_record(record)
    store.save_record(record)                             # 덮어쓰기
    assert store.load_draft() == draft and store.load_record() == record
    assert sorted(os.listdir(state)) == ["deployment.json", "draft.json"]
    assert mode(state / "deployment.json") == 0o600
    text = (state / "deployment.json").read_text(encoding="utf-8")
    assert text.endswith("\n") and json.loads(text) == record


def test_store__failed_write_keeps_the_previous_file(state, monkeypatch):
    store = Store(state)
    store.save_record(kit.record(phase="deployed"))
    with pytest.raises(TypeError):
        store.save_record({"phase": object()})            # 직렬화할 수 없다: 아무것도 바뀌지 않는다
    assert store.load_record()["phase"] == "deployed" and os.listdir(state) == ["deployment.json"]

    def broken(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(store_mod.os, "replace", broken)   # 이름을 바꾸는 순간에 실패한다
    with pytest.raises(OSError):
        store.save_record(kit.record(phase="failed"))
    monkeypatch.undo()
    assert store.load_record()["phase"] == "deployed"      # 반쯤 쓴 파일이 보이는 일이 없다
    assert os.listdir(state) == ["deployment.json"]        # 임시 파일도 남지 않는다


def test_store__writes_go_through_a_temporary_file_and_rename(state, monkeypatch):
    store = Store(state)
    seen = []
    real = os.replace

    def spy(source, target):
        seen.append((os.path.dirname(source) == os.path.dirname(target), os.path.basename(source).startswith(".tmp-"),
                     os.path.basename(target), mode(source)))
        return real(source, target)

    monkeypatch.setattr(store_mod.os, "replace", spy)
    store.save_draft(kit.draft())
    assert seen == [(True, True, "draft.json", 0o600)]     # 같은 디렉터리의 임시 파일, 이미 0600


def test_store__non_ascii_text_survives(state):
    store = Store(state)
    store.save_record(kit.record(updated={"at": kit.NOW, "by": "cognito:운영자@example.com#0a1b"}))
    assert store.load_record()["updated"]["by"] == "cognito:운영자@example.com#0a1b"


# ───────────────────────────── 깨진 파일 ─────────────────────────────

@pytest.mark.parametrize("body", [b"", b"{", b"not json", b"[1, 2]", b'"text"', b"null", b"\xff\xfe\x00", b"{" * 5000])
def test_store__corrupt_files_are_treated_as_absent(state, body):
    state.mkdir(parents=True)
    (state / "draft.json").write_bytes(body)
    (state / "deployment.json").write_bytes(body)
    (state / "results").mkdir()
    (state / "results" / f"{kit.REQUEST_ID}.json").write_bytes(body)
    (state / "history").mkdir()
    (state / "history" / f"{kit.DEPLOYMENT_ID}.json").write_bytes(body)
    store = Store(state)
    assert store.load_draft() is None and store.load_record() is None and store.view_record() is None
    assert store.effective_prefix(kit.ENV, kit.REGION) is None
    assert store.read_result(kit.REQUEST_ID) is None and store.history() == []
    store.save_record(kit.record())                        # 그 위에 다시 쓸 수 있다
    assert store.load_record()["deployment_id"] == kit.DEPLOYMENT_ID


def test_store__corrupt_result_does_not_hide_the_record(state):
    store = Store(state)
    store.save_record(kit.record())
    (state / "results").mkdir()
    (state / "results" / f"{kit.REQUEST_ID}.json").write_text("{", encoding="utf-8")
    assert store.view_record() == kit.record()


# ───────────────────────────── 이력 ─────────────────────────────

def test_store__archive_moves_the_record_to_history(state):
    store = Store(state)
    record = kit.record()
    store.save_record(record)
    archived = {**record, "removed": {"at": kit.NOW, "by": kit.BY},
                "retained": {"buckets": ["example-bucket"], "db_users": [], "notes": []}}
    store.archive_record(archived)
    assert store.load_record() is None and not (state / "deployment.json").exists()       # 이제 "배포되지 않음" 이다
    assert store.effective_prefix(kit.ENV, kit.REGION) is None
    assert store.history() == [archived]
    assert (state / "history" / f"{kit.DEPLOYMENT_ID}.json").is_file()
    store.archive_record(archived)                         # 다시 불러도 된다 (기록 파일이 이미 없다)
    assert len(store.history()) == 1


def test_store__history_is_ordered_and_ignores_strangers(state):
    store = Store(state)
    ids = ["20261103T000000Z-cccccc", "20261101T000000Z-aaaaaa", "20261102T000000Z-bbbbbb"]
    for deployment_id in ids:
        store.archive_record(kit.history_entry(deployment_id=deployment_id))
    (state / "history" / "notes.txt").write_text("x", encoding="utf-8")
    (state / "history" / "not-an-id.json").write_text("{}", encoding="utf-8")
    (state / "history" / ".tmp-zz.json").write_text("{}", encoding="utf-8")
    assert [h["deployment_id"] for h in store.history()] == sorted(ids)                    # 오래된 것부터
    assert len(store.history()) + 1 == 4                   # 다음 배포의 세대 = 이력 수 + 1


@pytest.mark.parametrize("deployment_id", [None, "", "../../etc/passwd", "x/y", "20261118T031500Z-1a2b3c/..", 7])
def test_store__archive_refuses_ids_that_are_not_deployment_ids(state, deployment_id):
    store = Store(state)
    store.save_record(kit.record())
    with pytest.raises(ValueError):
        store.archive_record({"deployment_id": deployment_id})
    assert store.load_record() is not None and not (state / "history").exists()


# ───────────────────────────── 요청과 결과 ─────────────────────────────

def test_store__request_file_is_written_once_and_never_overwritten(state):
    store = Store(state)
    request = {"schema": 1, "request_id": kit.REQUEST_ID, "action": "deploy", "steps": []}
    path = store.write_request(request)
    assert json.loads(Path(path).read_text(encoding="utf-8")) == request
    with pytest.raises(FileExistsError):
        store.write_request({**request, "action": "remove"})
    assert json.loads(Path(path).read_text(encoding="utf-8"))["action"] == "deploy"
    assert os.listdir(state / "requests") == [f"{kit.REQUEST_ID}.json"]                     # 임시 파일이 남지 않는다
    # 실행기는 요청 파일의 위치에서 상태 디렉터리를 구한다: <state>/requests/<id>.json
    assert Path(path).resolve().parent.parent == state.resolve()


@pytest.mark.parametrize("request_id", [None, "", "abc", "../" + kit.REQUEST_ID, kit.REQUEST_ID + "/x",
                                        kit.REQUEST_ID.upper(), kit.REQUEST_ID + "0", 5])
def test_store__request_and_result_ids_are_checked_before_touching_a_path(state, request_id):
    store = Store(state)
    with pytest.raises(ValueError):
        store.write_request({"request_id": request_id})
    assert store.read_result(request_id) is None and not state.exists()


def test_store__read_result_returns_what_the_runner_wrote(state):
    store = Store(state)
    result = kit.result(status="failed", steps=[("bootstrap", "failed", kit.stack_id("bootstrap"))])
    write_result(state, result)
    assert store.read_result(kit.REQUEST_ID) == result and store.read_result(kit.OTHER_REQUEST_ID) is None


def test_store__path_names(state):
    store = Store(state)
    root = str(state)
    assert store.path("jobs_root") == f"{root}/jobs" and store.path("work") == f"{root}/work"
    assert store.path("venv") == f"{root}/venv" and store.path("pip_cache") == f"{root}/pip-cache"
    assert store.path("results") == f"{root}/results" and store.path("lock") == f"{root}/run.lock"
    assert store.path("state") == root and store.path("requests") == f"{root}/requests"
    assert store.path("app_services") == f"{root}/app_services.json"      # 이 콘솔이 배포한 조사 대상 서비스 목록
    with pytest.raises(ValueError):
        store.path("../etc")
    # 릴리스 묶음에서 빠지는 이름을 코드 쪽 경로로 쓰지 않는다는 뜻은 아니다: 이것들은 상태 디렉터리 안의 이름이다
    assert not state.exists()


# ───────────────────────────── 결과 합치기 ─────────────────────────────

def _partial_record():
    """deployer · bootstrap 까지 기록된 배포."""
    stacks = {"deployer": kit.deployer_stack(), "bootstrap": kit.stack("bootstrap")}
    return kit.record(stacks=stacks, phase="deploying")


def test_store__merge_is_pure_and_tolerates_a_missing_result():
    record = _partial_record()
    before = copy.deepcopy(record)
    assert merge_result(record, None) == record and merge_result(record, None) is not record
    result = kit.result(steps=[("gateway", "succeeded", kit.stack_id("gateway"))])
    frozen = copy.deepcopy(result)
    merged = merge_result(record, result)
    merged["stack_ids"]["deployer"] = "changed"
    assert record == before and result == frozen
    for junk in ("x", [], 5, {"steps": "x"}, {"request_id": kit.REQUEST_ID, "action": "deploy", "steps": [None, "x", {}]}):
        assert merge_result(record, junk)["stack_ids"] == record["stack_ids"]


def test_store__merge_takes_started_steps_and_their_stack_ids():
    record = _partial_record()
    result = kit.result(status="failed", steps=[
        ("guard", "succeeded", "absent"), ("deployer", "succeeded", kit.stack_id("deployer")),
        ("workspace", "succeeded", "absent"), ("bootstrap", "succeeded", kit.stack_id("bootstrap")),
        ("gateway", "failed", kit.stack_id("gateway")), ("harness", "skipped", None),
        ("executor", "skipped", None), ("workflow", "pending", None), ("verify", "skipped", "absent")])
    merged = merge_result(record, result)
    assert merged["started"] == ["deployer", "bootstrap", "gateway"]            # guard · workspace 는 스택이 아니다
    assert merged["stack_ids"]["gateway"] == kit.stack_id("gateway")
    assert merged["stack_ids"]["harness"] is None and merged["stack_ids"]["workflow"] is None
    assert merged["role_arn"] == kit.role_arn() and merged["phase"] == "deploying"      # 단계(phase)는 서버가 정한다
    # 합친 기록으로 보면 실패한 스택도 이 콘솔의 것이다
    stacks = {"deployer": kit.deployer_stack(), "bootstrap": kit.stack("bootstrap"),
              "gateway": kit.stack("gateway", "ROLLBACK_COMPLETE")}
    assert c.owners(stacks, kit.ENV, record)["gateway"] == "unclaimed"
    assert c.owners(stacks, kit.ENV, merged)["gateway"] == "owned"


def test_store__running_step_counts_as_started():
    """콘솔이 멈추면 실행기는 결과를 고쳐 쓰지 못한다: running 으로 남은 단계가 "만들기 시작함" 이다."""
    record = _partial_record()
    result = kit.result(status="running", steps=[
        ("deployer", "succeeded", kit.stack_id("deployer")), ("bootstrap", "succeeded", kit.stack_id("bootstrap")),
        ("gateway", "running", None), ("harness", "pending", None)])
    merged = merge_result(record, result)
    assert merged["started"] == ["deployer", "bootstrap", "gateway"] and merged["stack_ids"]["gateway"] is None
    # 변경 세트만 만들어지고 죽은 스택(REVIEW_IN_PROGRESS)은 이 "시작함" 기록으로만 소유가 증명된다
    review = {"deployer": kit.deployer_stack(), "bootstrap": kit.stack("bootstrap"),
              "gateway": kit.stack("gateway", "REVIEW_IN_PROGRESS", with_role=False)}
    assert c.owners(review, kit.ENV, record)["gateway"] == "external"
    assert c.owners(review, kit.ENV, merged)["gateway"] == "owned"


def test_store__recreate_deletion_clears_the_recorded_stack_id():
    """다시 만들려고 지운 스택은 결과에 id 가 None 으로 적힌다: 새로 만든 스택이 '다른 id' 로 보이지 않게 한다."""
    record = kit.record(stacks=kit.deployed())
    result = kit.result(status="running", steps=[("deployer", "succeeded", kit.stack_id("deployer")),
                                                 ("bootstrap", "running", None)])
    merged = merge_result(record, result)
    assert merged["stack_ids"]["bootstrap"] is None and "bootstrap" in merged["started"]
    new = kit.deployed(bootstrap=kit.stack("bootstrap", serial="b2"))
    assert c.owners(new, kit.ENV, record)["bootstrap"] == "unclaimed"
    assert c.owners(new, kit.ENV, merged)["bootstrap"] == "owned"
    # 단계에 stack 항목이 없으면 기록된 id 를 건드리지 않는다
    kept = merge_result(record, kit.result(steps=[("bootstrap", "running", "absent")]))
    assert kept["stack_ids"]["bootstrap"] == kit.stack_id("bootstrap")


def test_store__pending_and_skipped_steps_change_nothing():
    record = kit.record(stacks=kit.deployed())
    result = kit.result(status="failed", steps=[(key, status, None) for key, status in
                                                 zip(c.MANAGED_KEYS, ["pending", "skipped"] * 3)])
    merged = merge_result(record, result)
    assert merged["stack_ids"] == record["stack_ids"] and merged["started"] == record["started"]


def test_store__merge_ignores_a_result_of_another_request():
    record = _partial_record()
    foreign = kit.result(request_id=kit.OTHER_REQUEST_ID, steps=[("gateway", "succeeded", kit.stack_id("gateway"))],
                         retained_buckets=["other-bucket"])
    assert merge_result(record, foreign) == record
    assert merge_result(record, {**foreign, "request_id": None}) == record
    known = {**record, "tokens": [kit.REQUEST_ID, kit.OTHER_REQUEST_ID]}
    assert merge_result(known, foreign)["started"] == ["deployer", "bootstrap", "gateway"]


def test_store__merge_collects_retained_buckets_and_removal_results():
    record = kit.record(stacks=kit.deployed(), retained_buckets=["bucket-a"])
    merged = merge_result(record, kit.result(retained_buckets=["bucket-b", "bucket-a", "", None]))
    assert merged["retained_buckets"] == ["bucket-a", "bucket-b"]
    retained = {"buckets": ["bucket-c"], "db_users": [{"engine": "mysql", "endpoint": "h", "users": ["u"]}], "notes": []}
    removal = kit.result("remove", steps=[("workflow", "succeeded", kit.stack_id("workflow")),
                                          ("executor", "running", None), ("deployer", "pending", None)],
                         retained=retained)
    merged = merge_result(record, removal)
    assert merged["retained"] == retained
    # 제거 결과는 "만들기 시작함" 도 스택 id 도 바꾸지 않는다 (지우는 중인 스택의 id 는 그대로 있어야 한다)
    assert merged["stack_ids"] == record["stack_ids"] and merged["started"] == record["started"]


def test_store__second_removal_attempt_does_not_erase_what_the_first_recorded(state):
    """제거가 bootstrap 스택을 지운 뒤에 멈추면, 다시 실행한 제거는 버킷·DB 계정을 읽을 스택이 없어 빈 목록을 적는다.

    앞선 시도가 기록에 남긴 것을 덮어쓰면 이력(history)에 남은 계정 이름이 없어지고, 다음 배포가 같은 이름을 쓴다.
    """
    first = {"buckets": ["bucket-a"], "notes": ["n1"],
             "db_users": [{"engine": "mysql", "endpoint": "h.example.internal", "users": ["u_ro", "u_act"]}]}
    record = kit.record(stacks=kit.deployed(), tokens=[kit.REQUEST_ID, kit.OTHER_REQUEST_ID])
    after_first = merge_result(record, kit.result("remove", status="failed", retained=first))
    assert after_first["retained"] == first
    empty = {"buckets": [], "db_users": [], "notes": ["n2"]}
    second = kit.result("remove", request_id=kit.OTHER_REQUEST_ID, retained=empty)
    merged = merge_result({**after_first, "last_request": kit.OTHER_REQUEST_ID}, second)
    assert merged["retained"] == {"buckets": ["bucket-a"], "db_users": first["db_users"], "notes": ["n2"]}
    assert merge_result(merged, second) == merged                  # 같은 결과를 다시 합쳐도 같다
    assert after_first["retained"] == first and second["retained"] == empty      # 인자는 바꾸지 않는다
    # 새로 읽은 것이 있으면 앞에 두고, 같은 줄은 한 번만 적는다
    newer = {"buckets": ["bucket-b", "bucket-a"], "notes": [],
             "db_users": [first["db_users"][0], {"engine": "postgresql", "endpoint": "p.example.internal", "users": ["u_ro"]}]}
    both = merge_result({**after_first, "last_request": kit.OTHER_REQUEST_ID},
                        kit.result("remove", request_id=kit.OTHER_REQUEST_ID, retained=newer))["retained"]
    assert both["buckets"] == ["bucket-b", "bucket-a"] and both["db_users"] == newer["db_users"] and both["notes"] == ["n1"]
    # 디스크에서도: 첫 시도의 기록을 저장한 뒤 두 번째 결과를 합쳐 본 모습에 계정 이름이 남아 있다
    store = Store(state)
    store.save_record({**after_first, "last_request": kit.OTHER_REQUEST_ID})
    write_result(state, second)
    assert store.view_record()["retained"]["db_users"] == first["db_users"]
    for junk in ("x", 5, ["bucket"], {"buckets": "x", "db_users": [1, "y"]}):      # 기록의 retained 가 망가져 있어도 된다
        assert merge_result({**record, "retained": junk}, kit.result("remove", retained=empty))["retained"]["db_users"] == []


def test_store__merged_record_keeps_the_specified_shape():
    record = _partial_record()
    merged = merge_result(record, kit.result(steps=[("gateway", "succeeded", kit.stack_id("gateway"))]))
    assert set(merged) == set(record)
    assert set(merged["stack_ids"]) == set(c.MANAGED_KEYS)
    sparse = merge_result({"last_request": kit.REQUEST_ID}, kit.result(steps=[("deployer", "running", None)]))
    assert sparse["started"] == ["deployer"] and set(sparse["stack_ids"]) == set(c.MANAGED_KEYS)


# ───────────────────────────── 서비스 조사 도구 스택 (선택) ─────────────────────────────

TOOL = c.APPSIGNALS_KEY


def _tool_stacks(**over):
    return kit.deployed(appsignals_mcp=kit.owned_appsignals_stack(**over))


def test_store__merge_records_the_tool_stack_a_deployment_created():
    record = kit.record(stacks=kit.deployed())
    assert TOOL not in record["stack_ids"] and TOOL not in record["started"]
    result = kit.result(steps=[("executor", "succeeded", kit.stack_id("executor")),
                               (TOOL, "succeeded", kit.stack_id(TOOL)), ("workflow", "succeeded", kit.stack_id("workflow"))])
    merged = merge_result(record, result)
    assert merged["stack_ids"][TOOL] == kit.stack_id(TOOL)
    assert merged["started"] == [*c.MANAGED_KEYS, TOOL]                    # 기록의 순서는 TRACKED_KEYS 의 순서다
    stacks = _tool_stacks()
    assert c.optional_owner(stacks, kit.ENV, record) == "unclaimed" and c.optional_owner(stacks, kit.ENV, merged) == "owned"
    assert merge_result(merged, result) == merged                           # 여러 번 합쳐도 같다
    assert set(merge_result(record, kit.result(steps=[("workflow", "succeeded", kit.stack_id("workflow"))]))["stack_ids"]) \
        == set(c.MANAGED_KEYS)                                              # 그 단계가 없던 배포의 기록에는 그 키가 없다


@pytest.mark.parametrize("status", ["running", "failed"])
def test_store__a_tool_stack_that_was_being_created_stays_started_without_an_id(status):
    """만들다 멈춘 단계: id 를 적기 전이어도 "만들기 시작함" 이 남는다 (변경 세트만 있는 스택의 유일한 소유 근거)."""
    record = kit.record(stacks=kit.deployed())
    merged = merge_result(record, kit.result(status="failed", steps=[(TOOL, status, None), ("workflow", "skipped", None)]))
    assert TOOL in merged["started"] and TOOL not in merged["stack_ids"]
    review = kit.deployed(appsignals_mcp=kit.stack(TOOL, "REVIEW_IN_PROGRESS"))
    assert c.optional_owner(review, kit.ENV, record) == "external" and c.optional_owner(review, kit.ENV, merged) == "owned"
    # 실패한 채로 id 가 적힌 스택(롤백된 스택)은 그 id 로 남는다
    failed = merge_result(record, kit.result(status="failed", steps=[(TOOL, "failed", kit.stack_id(TOOL))]))
    assert failed["stack_ids"][TOOL] == kit.stack_id(TOOL) and TOOL in failed["started"]


def test_store__a_deployment_that_removed_the_tool_stack_drops_it_from_the_record():
    """옵션을 끈 배포가 도구 스택을 지웠다: 단계는 끝났고 스택 id 가 없다. 기록에서 id 와 "시작함" 을 모두 뺀다."""
    stacks = _tool_stacks()
    record = kit.record(stacks=stacks)
    assert record["stack_ids"][TOOL] == kit.stack_id(TOOL) and TOOL in record["started"]
    merged = merge_result(record, kit.result(steps=[("workflow", "succeeded", kit.stack_id("workflow")),
                                                    (TOOL, "succeeded", None)]))
    assert TOOL not in merged["stack_ids"] and TOOL not in merged["started"]
    assert set(merged["stack_ids"]) == set(c.MANAGED_KEYS) and merged["started"] == list(c.MANAGED_KEYS)
    # 그 뒤에 같은 이름으로 생긴 스택은 이 콘솔의 기록에 없는 것이다 (변경 세트만 있는 스택도 남의 것이다)
    assert c.optional_owner(_tool_stacks(serial="b2"), kit.ENV, merged) == "unclaimed"
    assert c.optional_owner(kit.deployed(appsignals_mcp=kit.stack(TOOL, "REVIEW_IN_PROGRESS")), kit.ENV, merged) == "external"
    # 지우다 실패한 단계는 id 를 남긴다 (스택이 아직 있다). 건너뛴 단계는 아무것도 바꾸지 않는다
    for status in ("failed", "running"):
        kept = merge_result(record, kit.result(status="failed", steps=[(TOOL, status, kit.stack_id(TOOL))]))
        assert kept["stack_ids"][TOOL] == kit.stack_id(TOOL) and TOOL in kept["started"]
    for status in ("skipped", "pending"):
        same = merge_result(record, kit.result(status="failed", steps=[(TOOL, status, None)]))
        assert same["stack_ids"] == record["stack_ids"] and same["started"] == record["started"]


def test_store__a_removal_result_never_changes_the_recorded_tool_stack():
    record = kit.record(stacks=_tool_stacks())
    merged = merge_result(record, kit.result(action="remove", steps=[(TOOL, "succeeded", None), ("workflow", "running", None)]))
    assert merged["stack_ids"] == record["stack_ids"] and merged["started"] == record["started"]


def test_store__unknown_step_ids_and_keys_are_never_recorded():
    record = kit.record(stacks=kit.deployed())
    record["started"].append("console")
    merged = merge_result(record, kit.result(steps=[("console", "succeeded", "x"), ("appsignals", "succeeded", "y")]))
    assert set(merged["stack_ids"]) == set(c.MANAGED_KEYS) and merged["started"] == list(c.MANAGED_KEYS)


def test_store__investigated_services_file_round_trip(state):
    store = Store(state)
    path = state / "app_services.json"
    assert store.path("app_services") == str(path)
    store.clear_app_services()                                 # 없어도 된다. 디렉터리를 만들지 않는다
    assert not state.exists()
    store.save_app_services("shop", ["shop-web", "shop-api"])
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "version": 1, "namespace": "shop", "target_prefix": c.SERVICE_TARGET_PREFIX,
        "services": [{"name": "shop-web", "depends_on": [], "stores": []},
                     {"name": "shop-api", "depends_on": [], "stores": []}]}
    assert mode(path) == 0o600 and mode(state) == 0o700
    assert [name for name in os.listdir(state) if name.startswith(".tmp-")] == []
    # 워크플로 빌드와 콘솔이 읽는 릴리스 파일(기본값은 빈 목록)과 같은 모양이다
    shipped = json.loads((kit.REPO / c.APP_SERVICES_FILE).read_text(encoding="utf-8"))
    assert set(json.loads(path.read_text(encoding="utf-8"))) == set(shipped) and shipped["services"] == []
    store.save_app_services("pay", ["pay-api"])                # 덮어쓴다
    assert json.loads(path.read_text(encoding="utf-8"))["namespace"] == "pay"
    before = snapshot(state)
    assert store.load_draft() is None and store.view_record() is None and snapshot(state) == before
    store.clear_app_services()
    assert not path.exists()
    store.clear_app_services()


# ───────────────────────────── view_record: 메모리에서만 합친다 ─────────────────────────────

@pytest.mark.parametrize("status", ["running", "failed", "cancelled"])
def test_store__view_record_merges_a_partial_or_running_result_without_writing(state, status):
    store = Store(state)
    record = _partial_record()
    store.save_record(record)
    write_result(state, kit.result(status=status, steps=[
        ("deployer", "succeeded", kit.stack_id("deployer")), ("bootstrap", "succeeded", kit.stack_id("bootstrap")),
        ("gateway", "running" if status == "running" else "failed", None), ("harness", "pending", None)]))
    before = snapshot(state)
    view = store.view_record()
    assert view["started"] == ["deployer", "bootstrap", "gateway"]
    assert view["stack_ids"]["gateway"] is None and view["deployment_id"] == kit.DEPLOYMENT_ID
    assert store.load_record() == record                   # 디스크의 기록은 그대로다
    assert snapshot(state) == before
    store.save_record(view)                                # 합친 것을 저장하는 것은 호출한 쪽(POST)의 일이다
    assert store.load_record()["started"] == ["deployer", "bootstrap", "gateway"]


def test_store__view_record_uses_only_the_last_request_of_the_record(state):
    store = Store(state)
    record = _partial_record()
    record.update(last_request=kit.OTHER_REQUEST_ID, tokens=[kit.REQUEST_ID, kit.OTHER_REQUEST_ID])
    store.save_record(record)
    write_result(state, kit.result(steps=[("gateway", "succeeded", kit.stack_id("gateway"))]))      # 이전 요청의 결과
    assert store.view_record()["started"] == ["deployer", "bootstrap"]
    write_result(state, kit.result(request_id=kit.OTHER_REQUEST_ID,
                                   steps=[("harness", "running", None)]))
    assert store.view_record()["started"] == ["deployer", "bootstrap", "harness"]
    record["last_request"] = "../../etc/passwd"            # 기록이 망가져도 경로로 쓰지 않는다
    store.save_record(record)
    assert store.view_record()["started"] == ["deployer", "bootstrap"]


def test_store__module_uses_only_the_standard_library_and_no_lock_or_thread():
    source = (CONSOLE / "aideploy" / "store.py").read_text(encoding="utf-8")
    assert "boto3" not in source and "threading" not in source and "subprocess" not in source
    assert "os.replace(" in source and "0o600" in source and "0o700" in source
