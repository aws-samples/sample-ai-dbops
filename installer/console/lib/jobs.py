"""긴 작업(deploy.sh, cleanup.sh, 애드온 스크립트)을 백그라운드로 돌리고 로그·상태를 남긴다.

- 한 번에 하나만 실행한다(같은 저장소에서 deploy.sh·cleanup.sh가 겹치면 .generated가 깨진다)
- 명령은 호출하는 쪽이 정한 인자 배열만 실행한다. 셸을 거치지 않는다
- 로그는 파일로 남기고, 암호처럼 보이는 값은 지워서 쓴다(REDACT). 입력으로 받은 비밀은 환경 변수로만 넘기고 로그에 쓰지 않는다
- 상태는 <data>/jobs/<id>.json. 읽고-고치고-쓰기는 모두 잠금 안에서 한다(상태 경쟁 방지)
- 콘솔을 다시 켰을 때 프로세스 그룹이 아직 살아 있으면 '실행 중'으로 보고 새 작업을 막는다. 없으면 'interrupted'
"""
import datetime as dt
import functools
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import tempfile
import threading
import time

REDACT = [
    (re.compile(r"((?:postgres(?:ql)?|mysql|sqlserver|redis)s?://[^:/\s@]+:)[^@\s]+@"), r"\1***@"),
    (re.compile(r"(?i)((?:password|passwd|pwd|secret|token)[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]+"), r"\1***"),
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), "***"),
]
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
STEP = re.compile(r"\[STEP\]\s*(.+)|▶\s*(.+)|^\[(\d+)/(\d+)\]\s*(.+)")
DROP_ENV = ("CONSOLE_TOKEN", "CONSOLE_TOKEN_FILE")   # 자식 프로세스에 넘기지 않는다


def _popen(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.Popen, **kwargs)(list(argv))


def redact(line, extra=()):
    line = ANSI.sub("", line)
    for pat, rep in REDACT:
        line = pat.sub(rep, line)
    for s in extra:
        if s:
            line = line.replace(s, "***")
    return line


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def alive(pgid):
    try:
        os.killpg(int(pgid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


class Jobs:
    def __init__(self, data_dir, repo):
        self.dir = os.path.join(data_dir, "jobs")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.repo = repo
        self.lock = threading.RLock()
        self.current = None      # (job_id, Popen | None, pgid)
        self.stopping = False
        self.workers = {}
        for f in os.listdir(self.dir):
            if f.endswith(".json"):
                j = self._read(f[:-5])
                if j and j.get("status") in ("running", "cancelling"):
                    if alive(j.get("pgid")):
                        self.current = (j["id"], None, j["pgid"])     # 이전 콘솔이 띄운 작업이 아직 돈다
                    else:
                        j.update(status="interrupted", ended=now())
                        self._write(j)

    # ---------------------------------------------------------------- 저장
    def _path(self, jid, ext):
        if not re.fullmatch(r"[0-9TZ-]+-[0-9a-f]{6}", jid or ""):
            raise ValueError("bad job id")
        return os.path.join(self.dir, f"{jid}.{ext}")

    def _read(self, jid):
        try:
            with open(self._path(jid, "json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _write(self, job):
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(job, f, ensure_ascii=False)
        os.replace(tmp, self._path(job["id"], "json"))

    def _update(self, jid, **kw):
        with self.lock:
            j = self._read(jid) or {"id": jid}
            j.update(kw)
            self._write(j)
            return j

    def list(self, limit=50):
        with self.lock:
            out = [self._read(f[:-5]) for f in sorted(os.listdir(self.dir), reverse=True) if f.endswith(".json")]
        return [j for j in out if j][:limit]

    def get(self, jid):
        with self.lock:
            return self._read(jid)

    def log(self, jid, offset=0, limit=200000):
        """offset(바이트)부터 로그를 돌려준다 — 화면이 이어 받는다. UTF-8 글자가 잘리지 않게 마지막 줄바꿈까지만."""
        offset = max(0, int(offset))
        try:
            with open(self._path(jid, "log"), "rb") as f:
                f.seek(offset)
                data = f.read(limit)
        except OSError:
            data = b""
        if len(data) == limit and b"\n" in data:
            data = data[: data.rindex(b"\n") + 1]
        return {"text": data.decode("utf-8", "replace"), "next": offset + len(data)}

    def running(self):
        with self.lock:
            if not self.current:
                return None
            jid, proc, pgid = self.current
            # An exited child can still be draining logs or committing ownership.
            # Keep the slot until _pump has finished its completion callback.
            running = bool(self._read(jid).get("status") in ("running", "cancelling")) if proc else alive(pgid)
            if not running and proc is None:
                job = self._read(jid)
                if job and job.get("status") in ("running", "cancelling"):
                    self._update(jid, status="interrupted", ended=now())
                self.current = None
            return jid if running else None

    # ---------------------------------------------------------------- 실행
    def start(self, kind, title, argv, env=None, secret_values=(), meta=None, stdin_text=None, on_exit=None):
        """stdin_text: 스크립트의 y/N 질문에 줄 답 (없으면 stdin은 /dev/null). on_exit(code): 끝난 뒤 호출."""
        with self.lock:
            if self.stopping:
                raise RuntimeError("콘솔이 종료 중입니다. 다시 시작한 뒤 실행하세요.")
            if self.running():
                raise RuntimeError(f"다른 작업이 실행 중입니다: {self.current[0]}")
            jid = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
            job = {"id": jid, "kind": kind, "title": title, "argv": [redact(a, secret_values) for a in argv],
                   "status": "running", "started": now(), "ended": None, "exit_code": None, "step": None,
                   "meta": meta or {}, "pgid": None}
            self._write(job)
            full_env = {k: v for k, v in os.environ.items() if k not in DROP_ENV}
            full_env.update(env or {})
            if kind == "deploy" and "DBOPS_CENTRAL_WORKSPACE" in full_env:
                expected_repo = Path(__file__).resolve().parents[2]
                if Path(self.repo).resolve() != expected_repo or Path(self.repo).is_symlink():
                    self._update(jid, status="failed", ended=now(), step="바인딩 설치기는 릴리스 경로에서만 실행합니다.")
                    raise RuntimeError("바인딩 설치기는 릴리스 경로에서만 실행합니다.")
            full_env["NO_COLOR"] = "1"
            try:
                proc = _popen(argv, cwd=self.repo, env=full_env,
                                        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                self._update(jid, status="failed", ended=now(), step=f"시작 실패: {e}")
                raise RuntimeError(f"작업을 시작하지 못했습니다: {e}")
            if stdin_text is not None:
                proc.stdin.write(stdin_text.encode())
                proc.stdin.close()
            job = self._update(jid, pgid=proc.pid)
            self.current = (jid, proc, proc.pid)
            worker = threading.Thread(target=self._pump, args=(jid, proc, tuple(secret_values), on_exit), daemon=True)
            self.workers[jid] = worker
            # Register and start atomically with respect to shutdown().
            worker.start()
        return job

    def _pump(self, jid, proc, secret_values, on_exit):
        try:
            with open(self._path(jid, "log"), "a", encoding="utf-8") as log:
                os.chmod(self._path(jid, "log"), 0o600)
                log.write(redact(f"$ {' '.join(self.get(jid)['argv'])}\n", secret_values))
                for raw in proc.stdout:
                    line = redact(raw.decode("utf-8", "replace"), secret_values)
                    try:
                        log.write(line)
                        log.flush()
                    except OSError:
                        pass          # 디스크 문제여도 파이프는 계속 비운다(작업이 write에서 멈추지 않게)
                    m = STEP.search(line.strip())
                    if m:
                        step = next(g for g in m.groups() if g)
                        if m.group(3):
                            step = f"[{m.group(3)}/{m.group(4)}] {m.group(5)}"
                        self._update(jid, step=step.strip()[:160])
        except Exception:  # noqa: BLE001 — 남은 출력을 비우고 아래에서 상태를 닫는다
            try:
                for _ in proc.stdout:
                    pass
            except Exception:  # noqa: BLE001
                pass
        finally:
            code = proc.wait()
            proc.stdout.close()
            callback_error = None
            if on_exit:
                try:
                    with self.lock:
                        cancelled = (self._read(jid) or {}).get("status") in ("cancelling", "interrupted")
                    # A script may trap TERM and exit 0 after doing only part of
                    # its work. Do not commit a successful deployment marker.
                    on_exit(-signal.SIGTERM if cancelled and code == 0 else code)
                except Exception as error:  # noqa: BLE001 — make state failures visible
                    callback_error = redact(str(error), secret_values)
            with self.lock:
                cur = self._read(jid) or {"id": jid}
                interrupted = cur.get("status") == "interrupted"
                cur.update(exit_code=code, ended=now())
                if not interrupted:
                    cur["status"] = "cancelled" if cur.get("status") == "cancelling" else ("succeeded" if code == 0 else "failed")
                if callback_error and not interrupted:
                    cur.update(status="failed", step=f"완료 기록 저장 실패: {callback_error[:160]}")
                self._write(cur)
                if self.current and self.current[0] == jid:
                    self.current = None
                self.workers.pop(jid, None)

    def shutdown(self, grace=3.0, timeout=8.0):
        """Stop detached jobs and persist their final state before the server exits.

        A signal cannot undo AWS requests already accepted by the service. Jobs
        whose completion cannot be observed remain explicitly interrupted.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        with self.lock:
            self.stopping = True
            if not self.current:
                return None
            jid, proc, pgid = self.current
            worker = self.workers.get(jid)
            # Reap an exited leader before checking for surviving descendants.
            if proc is not None:
                proc.poll()
            if alive(pgid):
                self._update(jid, status="cancelling", step="콘솔 종료로 작업을 중지하고 완료 기록을 저장합니다.")
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        until = min(deadline, time.monotonic() + max(0.0, grace))
        while alive(pgid) and time.monotonic() < until:
            time.sleep(min(0.05, max(0.0, until - time.monotonic())))
        if alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if worker is not None:
            worker.join(max(0.0, deadline - time.monotonic()))
        else:
            # A job recovered from another server has no pipe/callback worker.
            while alive(pgid) and time.monotonic() < deadline:
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        with self.lock:
            job = self._read(jid)
            if job and job.get("status") in ("running", "cancelling"):
                job.update(status="interrupted", ended=now(), step=
                           "콘솔 종료로 완료 여부를 확인하지 못했습니다. 재시작 후 AWS 리소스 상태를 확인하세요.")
                self._write(job)
            if self.current and self.current[0] == jid and not alive(pgid):
                self.current = None
            return job

    def cancel(self, jid):
        with self.lock:
            if not self.current or self.current[0] != jid or not self.running():
                raise RuntimeError("실행 중인 작업이 아닙니다")
            j = self._read(jid)
            if j.get("status") != "running":
                return j
            j["status"] = "cancelling"
            self._write(j)
            pgid = self.current[2]
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass

        def force():
            if alive(pgid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        timer = threading.Timer(30, force)
        timer.daemon = True
        timer.start()
        return j
