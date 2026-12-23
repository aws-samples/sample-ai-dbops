"""
aideploy/jobs.py 오프라인 시험: 설치 콘솔의 작업 실행기(installer/console/lib/jobs.py)를 감싼 것과 실행 잠금. AWS 호출 없음.
실제 자식 프로세스(파이썬 한 줄, sleep)를 띄우고, 끝난 것을 확인한 뒤에 시험을 마친다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_jobs.py
"""

import fcntl
import inspect
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import app_kit as kit  # noqa: E402
from aideploy import contract, jobs as jobs_mod  # noqa: E402

INSTALLER_JOBS = REPO / "installer" / "console" / "lib" / "jobs.py"


@pytest.fixture(autouse=True)
def no_thread_is_left_behind():
    """설치 콘솔의 Jobs.cancel 은 30초 뒤에 SIGKILL 을 보내는 타이머 스레드를 띄운다. 시험이 끝나면 그 타이머를 취소한다:
    같은 프로세스의 다른 시험이 스레드 수를 세므로 (SPEC 0) 30초 뒤에 사라지는 스레드를 남기면 그 시험이 흔들린다."""
    before = set(threading.enumerate())
    yield
    for thread in set(threading.enumerate()) - before:
        if isinstance(thread, threading.Timer):
            thread.cancel()
    deadline = time.monotonic() + 5
    while set(threading.enumerate()) - before and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not set(threading.enumerate()) - before


def make(tmp_path) -> jobs_mod.JobRunner:
    state = tmp_path / "ai-deploy"
    return jobs_mod.JobRunner(str(state / "jobs"), str(tmp_path), str(INSTALLER_JOBS), str(state / "run.lock"))


def wait_idle(runner: jobs_mod.JobRunner, job_id: str, timeout: float = 20.0) -> dict:
    """작업이 끝나고 기록이 닫힐 때까지 기다린다. 작업 스레드도 끝났는지 본다."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = runner.get(job_id)
        if runner.running() is None and job["status"] not in ("running", "cancelling") and not runner._jobs.workers:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job did not finish: {runner.get(job_id)}")


def hold_lock(path: Path):
    """러너가 하듯 실행 잠금에 배타 flock 을 잡는다. → 닫으면 풀리는 파일 디스크립터"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_jobs__contract_with_the_installer_class():
    """우리가 쓰는 멤버가 고정 파일에 그대로 있다 (이 시험이 깨지면 설치 콘솔의 작업 실행기가 바뀐 것이다)."""
    module = jobs_mod.load_installer_jobs(str(INSTALLER_JOBS))
    jobs = module.Jobs
    assert list(inspect.signature(jobs.__init__).parameters) == ["self", "data_dir", "repo"]
    assert list(inspect.signature(jobs.start).parameters) == [
        "self", "kind", "title", "argv", "env", "secret_values", "meta", "stdin_text", "on_exit"]
    assert list(inspect.signature(jobs.get).parameters) == ["self", "jid"]
    assert list(inspect.signature(jobs.list).parameters) == ["self", "limit"]
    assert list(inspect.signature(jobs.log).parameters) == ["self", "jid", "offset", "limit"]
    assert list(inspect.signature(jobs.running).parameters) == ["self"]
    assert list(inspect.signature(jobs.cancel).parameters) == ["self", "jid"]
    # 이전 콘솔의 작업을 실행 잠금으로 가릴 때 쓰는 것 (JobRunner._drop_stale): 현재 작업 (id, Popen|None, pgid), 기록 고쳐 쓰기
    assert list(inspect.signature(jobs._update).parameters) == ["self", "jid", "kw"]
    source = INSTALLER_JOBS.read_text(encoding="utf-8")
    assert "self.current = None      # (job_id, Popen | None, pgid)" in source
    assert 'self.current = (j["id"], None, j["pgid"])' in source and "self.current = (jid, proc, proc.pid)" in source
    assert "self.lock = threading.RLock()" in source and callable(module.now)
    assert module.redact("password=hunter2 for 1.2.3.4", ("1.2.3.4",)) == "password=*** for ***"
    # [n/m] 줄이 단계로 잡힌다 (러너가 이 모양으로 찍는다)
    assert module.STEP.search("[5/9] 진단 도구 · Gateway (gateway)").group(5) == "진단 도구 · Gateway (gateway)"
    # 작업 id 는 contract.JOB_ID_RE 에 맞는다
    source = INSTALLER_JOBS.read_text(encoding="utf-8")
    assert 'strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)' in source


def test_jobs__loading_the_installer_file_registers_nothing_and_writes_no_bytecode(monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", False)      # 운영 환경처럼 바이트코드 쓰기가 켜져 있어도
    cache = INSTALLER_JOBS.parent / "__pycache__"
    before = sorted(cache.iterdir()) if cache.exists() else None
    names = set(sys.modules)
    module = jobs_mod.load_installer_jobs(str(INSTALLER_JOBS))
    assert module.__file__ == str(INSTALLER_JOBS) and callable(module.Jobs)
    assert set(sys.modules) == names
    assert (sorted(cache.iterdir()) if cache.exists() else None) == before


def test_jobs__lazy_creation_nothing_exists_until_the_wrapper_is_built(tmp_path):
    state = tmp_path / "ai-deploy"
    assert jobs_mod.lock_held(str(state / "run.lock")) is False
    assert not state.exists()                                   # 잠금을 보는 것만으로는 아무것도 만들지 않는다
    runner = make(tmp_path)
    assert stat.S_IMODE(state.stat().st_mode) == 0o700 and stat.S_IMODE((state / "jobs").stat().st_mode) == 0o700
    assert sorted(p.name for p in state.iterdir()) == ["jobs"]
    assert runner.running() is None and runner.list() == [] and not (state / "run.lock").exists()
    with pytest.raises(ValueError):                             # Store.path("jobs_root") = <state>/jobs 만 받는다
        jobs_mod.JobRunner(str(state), str(tmp_path), str(INSTALLER_JOBS), str(state / "run.lock"))


def test_jobs__record_contains_by_and_the_account_id_is_redacted_in_the_log(tmp_path):
    runner = make(tmp_path)
    seen = {}

    def on_exit(code):
        # 설치 콘솔의 Jobs 는 콜백을 부를 때 기록을 아직 닫지 않았다
        seen.update(code=code, status=runner.get(seen["id"])["status"], running=runner.running())

    script = (f"import os; print('[1/9] 사전 확인'); print('account {kit.ACCOUNT} ok'); "
              "print('bytecode', os.environ.get('PYTHONDONTWRITEBYTECODE'))")
    job = runner.start("ai-deploy", "AI 스택 배포", [sys.executable, "-c", script],
                       meta={"action": "deploy", "by": "cognito:operator@example.com#0a1b2c3d", "request_id": kit.TOKEN},
                       secret_values=(kit.ACCOUNT, ""), on_exit=on_exit)
    seen["id"] = job["id"]
    assert contract.JOB_ID_RE.fullmatch(job["id"]) and job["status"] == "running" and job["kind"] == "ai-deploy"
    done = wait_idle(runner, job["id"])
    assert done["status"] == "succeeded" and done["exit_code"] == 0 and done["step"] == "[1/9] 사전 확인"
    assert done["meta"]["by"] == "cognito:operator@example.com#0a1b2c3d" and done["meta"]["request_id"] == kit.TOKEN
    assert seen == {"id": job["id"], "code": 0, "status": "running", "running": job["id"]}
    log = runner.log(job["id"], 0)
    assert "account *** ok" in log["text"] and kit.ACCOUNT not in log["text"] and "bytecode 1" in log["text"]
    assert kit.ACCOUNT not in json.dumps(done, ensure_ascii=False)          # argv 도 가려서 적는다
    assert log["next"] == len(log["text"].encode("utf-8")) and runner.log(job["id"], log["next"]) == {"text": "", "next": log["next"]}
    log_file = tmp_path / "ai-deploy" / "jobs" / (job["id"] + ".log")
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
    assert [item["id"] for item in runner.list()] == [job["id"]]


def test_jobs__running_is_orphan_while_the_lock_is_held_without_a_job(tmp_path):
    runner = make(tmp_path)
    lock = tmp_path / "ai-deploy" / "run.lock"
    fd = hold_lock(lock)
    try:
        assert jobs_mod.lock_held(str(lock)) is True and jobs_mod.lock_held(str(lock)) is True     # 확인은 잠금을 남기지 않는다
        assert runner.running() == "orphan"
        with pytest.raises(jobs_mod.JobBusy):
            runner.start("ai-deploy", "AI 스택 배포", [sys.executable, "-c", "print(1)"], meta={"by": "x"})
        assert runner.list() == []                               # 거부한 작업은 기록도 남기지 않는다
    finally:
        os.close(fd)
    assert jobs_mod.lock_held(str(lock)) is False and runner.running() is None


def test_jobs__lock_probe_is_shared_and_does_not_block_the_runner(tmp_path):
    lock = tmp_path / "run.lock"
    lock.write_bytes(b"")
    probe = os.open(lock, os.O_RDONLY)
    try:
        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)        # 다른 요청이 확인하는 중이어도
        assert jobs_mod.lock_held(str(lock)) is False            # 확인끼리는 서로를 "실행 중" 으로 보지 않는다
    finally:
        os.close(probe)
    fd = hold_lock(lock)                                         # 확인이 끝나면 러너가 배타 잠금을 잡을 수 있다
    os.close(fd)
    assert lock.read_bytes() == b""


def test_jobs__start_refuses_a_second_job_and_cancel_stops_the_running_one(tmp_path):
    runner = make(tmp_path)
    codes = []
    job = runner.start("ai-remove", "AI 스택 제거", [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"],
                       meta={"by": "x"}, on_exit=codes.append)
    try:
        assert runner.running() == job["id"]
        with pytest.raises(jobs_mod.JobBusy):
            runner.start("ai-deploy", "AI 스택 배포", [sys.executable, "-c", "print(1)"], meta={"by": "x"})
        with pytest.raises(jobs_mod.JobNotRunning):
            runner.cancel("20200101T000000Z-000000")
        with pytest.raises(jobs_mod.JobNotRunning):
            runner.cancel("../" + job["id"])
        assert runner.cancel(job["id"])["status"] == "cancelling"
    finally:
        done = wait_idle(runner, job["id"])
    assert done["status"] == "cancelled" and done["exit_code"] != 0 and codes == [done["exit_code"]]
    with pytest.raises(jobs_mod.JobNotRunning):
        runner.cancel(job["id"])
    assert len(runner.list()) == 1
    with pytest.raises(ProcessLookupError):                      # 프로세스 그룹이 남지 않았다
        os.killpg(done["pgid"], 0)


def test_jobs__a_process_that_cannot_start_is_reported_without_the_os_message(tmp_path):
    runner = make(tmp_path)
    with pytest.raises(jobs_mod.JobStartFailed) as caught:
        runner.start("ai-deploy", "AI 스택 배포", [str(tmp_path / "no-such-binary")], meta={"by": "x"})
    assert str(tmp_path) not in str(caught.value) and caught.value.__cause__ is None
    assert runner.running() is None and runner.list()[0]["status"] == "failed"


def test_jobs__ids_and_offsets_are_checked_before_a_path_is_built(tmp_path):
    runner = make(tmp_path)
    for bad in ("../../etc/passwd", "20261118T031502Z-4d5e6", "20261118T031502Z-4D5E6F", "", None, 7,
                "20261118T031502Z-4d5e6f/../x"):
        assert runner.get(bad) is None
        with pytest.raises(ValueError):
            runner.log(bad, 0)
    assert runner.get("20261118T031502Z-4d5e6f") is None        # 모양은 맞지만 없는 작업
    assert runner.log("20261118T031502Z-4d5e6f", -5) == {"text": "", "next": 0}


def test_jobs__a_dead_job_of_an_earlier_console_is_marked_interrupted_at_creation(tmp_path):
    """콘솔이 멈추면 러너도 죽는다 (SPEC 2.8). 다음 시작 때 기록이 running 으로 남아 있으면 interrupted 로 고친다."""
    jobs_dir = tmp_path / "ai-deploy" / "jobs"
    jobs_dir.mkdir(parents=True)
    dead = {"id": "20261118T031502Z-4d5e6f", "kind": "ai-deploy", "title": "AI 스택 배포", "argv": [], "status": "running",
            "started": "2026-11-18T03:15:02Z", "ended": None, "exit_code": None, "step": "[4/9] 기반 스택 (bootstrap)",
            "meta": {"by": "x"}, "pgid": 2 ** 22 + 12345}       # 없는 프로세스 그룹
    (jobs_dir / (dead["id"] + ".json")).write_text(json.dumps(dead), encoding="utf-8")
    threads = threading.active_count()
    runner = make(tmp_path)
    job = runner.get(dead["id"])
    assert job["status"] == "interrupted" and job["ended"] and runner.running() is None
    assert threading.active_count() == threads                  # 만들 때 스레드를 띄우지 않는다


# ───────────────────────────── 이전 콘솔이 남긴 "실행 중" 기록과 pid 재사용 ─────────────────────────────

def stale_record(tmp_path, pgid: int) -> dict:
    jobs_dir = tmp_path / "ai-deploy" / "jobs"
    jobs_dir.mkdir(parents=True)
    record = {"id": "20261118T031502Z-4d5e6f", "kind": "ai-deploy", "title": "AI 스택 배포", "argv": [], "status": "running",
              "started": "2026-11-18T03:15:02Z", "ended": None, "exit_code": None, "step": "[4/9] 기반 스택 (bootstrap)",
              "meta": {"by": "x"}, "pgid": pgid}
    (jobs_dir / (record["id"] + ".json")).write_text(json.dumps(record), encoding="utf-8")
    return record


@pytest.fixture
def bystander():
    """이 기능과 무관한 프로세스 그룹 (자기 세션의 sleep). 재부팅 뒤 죽은 러너의 pgid 를 받은 다른 프로세스 노릇을 한다."""
    import subprocess
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def test_jobs__a_stale_record_whose_pgid_was_reused_neither_blocks_nor_lets_cancel_kill_the_other_group(tmp_path, bystander):
    """콘솔이 멈춰 기록이 running 으로 남았고, 재부팅 뒤 그 pgid 를 다른 프로세스 그룹이 받았다. 실행 잠금은 비어 있다."""
    record = stale_record(tmp_path, bystander.pid)
    threads = threading.active_count()
    runner = make(tmp_path)
    job = runner.get(record["id"])
    assert job["status"] == "interrupted" and job["ended"]              # 만들 때 고친다 (그 뒤의 GET 이 쓰지 않게)
    assert runner.running() is None
    with pytest.raises(jobs_mod.JobNotRunning):
        runner.cancel(record["id"])
    time.sleep(0.2)
    assert bystander.poll() is None                                     # 무관한 프로세스는 살아 있다
    done = {}
    started = runner.start("ai-deploy", "AI 스택 배포", [sys.executable, "-c", "print('[1/9] 사전 확인')"],
                           meta={"by": "x"}, on_exit=lambda code: done.update(code=code))
    assert wait_idle(runner, started["id"])["status"] == "succeeded" and done == {"code": 0}      # 새 작업도 막히지 않는다
    assert bystander.poll() is None and threading.active_count() == threads


def test_jobs__a_job_of_an_earlier_console_counts_as_running_only_while_the_lock_is_held(tmp_path, bystander):
    """서버만 죽고 러너가 살아남은 경우 (로컬 모드): 잠금이 잡혀 있는 동안은 그 작업이 실행 중이고 취소할 수 있다.
    잠금이 풀리면, 기록의 pgid 가 아직 살아 있어 보여도 실행 중이 아니다."""
    record = stale_record(tmp_path, bystander.pid)                      # 여기서는 이 프로세스가 살아남은 러너 노릇을 한다
    lock = tmp_path / "ai-deploy" / "run.lock"
    fd = hold_lock(lock)
    try:
        runner = make(tmp_path)
        assert runner.running() == record["id"] and runner.get(record["id"])["status"] == "running"
        with pytest.raises(jobs_mod.JobBusy):
            runner.start("ai-deploy", "AI 스택 배포", [sys.executable, "-c", "print(1)"], meta={"by": "x"})
    finally:
        os.close(fd)
    assert bystander.poll() is None
    assert runner.running() is None                                     # 잠금이 풀렸다: pgid 는 살아 있지만 그 작업은 끝났다
    assert runner.get(record["id"])["status"] == "interrupted"
    with pytest.raises(jobs_mod.JobNotRunning):
        runner.cancel(record["id"])
    time.sleep(0.2)
    assert bystander.poll() is None


def test_jobs__cancel_reaches_a_surviving_runner_while_it_holds_the_lock(tmp_path, bystander):
    record = stale_record(tmp_path, bystander.pid)
    fd = hold_lock(tmp_path / "ai-deploy" / "run.lock")
    try:
        runner = make(tmp_path)
        assert runner.cancel(record["id"])["status"] == "cancelling"
        assert bystander.wait(timeout=10) != 0                          # 살아남은 러너의 그룹에 TERM 이 갔다
    finally:
        os.close(fd)
