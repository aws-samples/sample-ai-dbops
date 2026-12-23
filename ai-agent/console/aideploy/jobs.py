"""AI 스택 배포(aideploy): 설치 콘솔의 작업 실행기(installer/console/lib/jobs.py)를 파일 경로로 불러 감싼다.

그 클래스는 표준 라이브러리만 쓰고, 인자 배열을 셸 없이 자기 세션에서 실행하며, 로그를 줄 단위로 가려 쓰고,
기록을 원자적으로 쓰고, 프로세스 그룹으로 취소하고, 콘솔이 다시 켜졌을 때 죽은 작업을 interrupted 로 고친다.
고정 경로(installer/)에 있어 바뀌지 않는다. 우리가 쓰는 멤버는 tests/test_aideploy_jobs.py 가 고정한다.

여기서 더하는 것은 실행 잠금(<state>/run.lock) 이다. 러너는 첫 단계 전에 이 파일에 배타 flock 을 잡고
자식에게 디스크립터를 물려준다. 러너가 죽어도 그가 띄운 스크립트가 살아 있는 동안은 잠금이 남는다.
→ running() 은 "작업 기록이 실행 중" 이거나 "잠금이 잡혀 있음"(= "orphan") 이고, 그동안 start() 는 거부한다.

잠금은 pid 를 저장하지 않으므로 재부팅 뒤 pid 재사용에 속지 않는다. 그런데 설치 콘솔의 Jobs 는 그렇지 않다: 이전 콘솔이
남긴 "실행 중" 기록의 프로세스 그룹 번호(pgid)가 살아 있으면 그 작업이 아직 돈다고 보고, 취소하면 그 그룹에 신호를 보낸다.
콘솔이 멈출 때 기록이 running 으로 남고 (SPEC 2.8) 재부팅 뒤 그 번호를 다른 프로세스 그룹이 받으면, 화면은 끝없이
"배포 중" 이고 "취소" 는 엉뚱한 프로세스를 죽인다. 그래서 이전 콘솔의 작업은 잠금이 잡혀 있을 때만 살아 있는 것으로 본다
(_drop_stale): 잠금이 비어 있으면 그 기록을 interrupted 로 고치고 놓는다. 러너는 살아 있는 동안 잠금을 쥐고 있다.

Jobs.__init__ 은 <state>/jobs 를 만들고 죽은 작업의 기록을 고쳐 쓴다. 그래서 JobRunner 는 시작할 때는
<state>/jobs 가 이미 있을 때만, 그 밖에는 첫 POST deploy/remove 에서 만든다 (entry.py, app.py). GET 은 만들지 않는다.
"""
from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import os
from pathlib import Path

from . import contract

LOG_LIMIT = 200_000          # 한 번에 돌려주는 로그 바이트 수
LIST_LIMIT = 50


class JobBusy(RuntimeError):
    """다른 작업이 실행 중이거나 실행 잠금이 잡혀 있다."""


class JobStartFailed(RuntimeError):
    """러너 프로세스를 띄우지 못했다 (작업 기록에는 failed 로 남는다)."""


class JobNotRunning(RuntimeError):
    """취소하려는 작업이 지금 실행 중인 작업이 아니다."""


def lock_held(lock_path: str) -> bool:
    """실행 잠금이 잡혀 있는지. 공유 잠금을 기다리지 않고 걸어 본다. 파일이 없으면 False (파일을 만들지 않는다)."""
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


_INSTALLER_JOBS_MODULE = "dbops_aideploy_installer_jobs"


class _SourceOnlyLoader(importlib.machinery.SourceFileLoader):
    """원본 파일만 읽어 컴파일하는 로더. __pycache__ 의 바이트코드를 읽지도 쓰지도 않는다."""

    def get_code(self, fullname):
        path = self.get_filename(fullname)
        return compile(Path(path).read_text(encoding="utf-8"), path, "exec")


def load_installer_jobs(installer_jobs_file: str):
    """설치 콘솔의 jobs.py 를 경로로 불러온다. 바이트코드를 쓰지 않는다 (고정 경로에 __pycache__ 를 남기지 않게).

    릴리스에 든 고정 파일이다. 모듈 이름 공간은 이 함수가 돌려주는 모듈 하나이고 sys.modules 에는 넣지 않는다."""
    path = str(Path(installer_jobs_file))
    loader = _SourceOnlyLoader(_INSTALLER_JOBS_MODULE, path)
    spec = importlib.util.spec_from_file_location(_INSTALLER_JOBS_MODULE, path, loader=loader)
    module = importlib.util.module_from_spec(spec)
    module.__file__ = path
    spec.loader.exec_module(module)
    return module


class JobRunner:
    def __init__(self, jobs_root: str, cwd: str, installer_jobs_file: str, lock_path: str):
        """jobs_root: 작업 기록 디렉터리 <state>/jobs (Store.path("jobs_root")). cwd: 러너의 작업 디렉터리 (ai-agent/console).

        설치 콘솔의 Jobs 는 받은 디렉터리 아래에 "jobs" 를 만들므로 그 부모(<state>)를 넘긴다.
        """
        jobs_root = os.path.abspath(os.fspath(jobs_root))
        if os.path.basename(jobs_root) != "jobs":
            raise ValueError("jobs_root must be the <state>/jobs directory")
        self.module = load_installer_jobs(installer_jobs_file)
        state_dir = os.path.dirname(jobs_root)
        if not os.path.isdir(state_dir):
            os.makedirs(state_dir, mode=0o700, exist_ok=True)
            os.chmod(state_dir, 0o700)
        self.lock_path = os.fspath(lock_path)
        self._jobs = self.module.Jobs(state_dir, os.fspath(cwd))
        self._drop_stale()          # 만들 때 한 번: 그 뒤의 GET 이 기록을 고쳐 쓰지 않게

    def _drop_stale(self) -> None:
        """이전 콘솔이 띄운 것으로 되살린 작업(자기 프로세스 핸들이 없는 작업)이 실행 잠금 없이 "실행 중" 이면 놓는다.

        잠금이 비어 있으면 러너도 그 스크립트도 없다. 기록의 pgid 가 살아 있어 보이는 것은 다른 프로세스 그룹이
        그 번호를 받았기 때문이다. 이 콘솔이 직접 띄운 작업은 건드리지 않는다 (러너가 잠금을 잡기 전의 짧은 틈이 있다).
        """
        jobs = self._jobs
        with jobs.lock:
            current = jobs.current
            if not current or current[1] is not None or lock_held(self.lock_path):
                return
            jobs._update(current[0], status="interrupted", ended=self.module.now())
            jobs.current = None

    def running(self) -> str | None:
        """실행 중인 작업 id. 작업 기록은 끝났는데 잠금만 잡혀 있으면 "orphan". 없으면 None."""
        self._drop_stale()
        job_id = self._jobs.running()
        if job_id:
            return job_id
        return "orphan" if lock_held(self.lock_path) else None

    def start(self, kind, title, argv, *, meta: dict, secret_values=(), on_exit=None) -> dict:
        """작업을 시작하고 기록을 돌려준다. 실행 중이거나 잠금이 잡혀 있으면 JobBusy.

        secret_values: 로그에서 지울 문자열 (계정 ID). 러너에 넘기는 환경은 콘솔의 환경 그대로이고
        스크립트에 넘길 환경은 러너가 허용 목록으로 따로 만든다.
        """
        if self.running():
            raise JobBusy("job running")
        try:
            return self._jobs.start(kind, title, list(argv),
                                    env={"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"},
                                    secret_values=tuple(value for value in secret_values if value),
                                    meta=dict(meta), on_exit=on_exit)
        except RuntimeError:          # 문장에는 작업 id 나 OS 오류 문장이 들어 있다. 종류만 올린다
            if self._jobs.running():
                raise JobBusy("job running") from None
            raise JobStartFailed("job not started") from None

    def get(self, job_id) -> dict | None:
        if not isinstance(job_id, str) or not contract.JOB_ID_RE.fullmatch(job_id):
            return None
        return self._jobs.get(job_id)

    def list(self) -> list[dict]:
        return self._jobs.list(LIST_LIMIT)

    def log(self, job_id, offset) -> dict:
        if not isinstance(job_id, str) or not contract.JOB_ID_RE.fullmatch(job_id):
            raise ValueError("bad job id")
        return self._jobs.log(job_id, max(0, int(offset)), LOG_LIMIT)

    def cancel(self, job_id) -> dict:
        """러너의 프로세스 그룹에 SIGTERM, 30초 뒤 SIGKILL. 러너가 그 안에 자기 스크립트를 멈춘다.

        이전 콘솔이 띄운 작업은 실행 잠금이 잡혀 있을 때만 취소한다: 잠금 없이 남은 기록의 pgid 는 다른 프로세스의 것이다.
        """
        if not isinstance(job_id, str) or not contract.JOB_ID_RE.fullmatch(job_id):
            raise JobNotRunning("bad job id")
        self._drop_stale()
        try:
            return self._jobs.cancel(job_id)
        except RuntimeError:
            raise JobNotRunning("not running") from None
