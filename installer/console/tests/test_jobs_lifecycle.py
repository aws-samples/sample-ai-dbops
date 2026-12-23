"""Offline process tests: no orphan jobs, lost callback or shared workspace."""
import json
import os
from pathlib import Path
import signal
import functools
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from test_console import server
from jobs import Jobs, alive

def _popen(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.Popen, **kwargs)(list(argv))


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


class JobShutdownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.jobs = Jobs(self.root / "state", self.root)

    def tearDown(self):
        self.jobs.shutdown(grace=.1, timeout=1)
        self.tmp.cleanup()

    def await_file(self, path):
        until = time.monotonic() + 3
        while time.monotonic() < until:
            if path.exists():
                return
            time.sleep(.01)
        self.fail(f"process did not create {path.name}")

    def test_shutdown_stops_detached_process_and_saves_callback(self):
        ready = self.root / "ready"
        effect = self.root / "effect"
        codes = []
        code = ("from pathlib import Path; import time; "
                f"Path({str(ready)!r}).touch(); time.sleep(10); Path({str(effect)!r}).touch()")
        job = self.jobs.start("probe", "probe", [sys.executable, "-c", code], on_exit=codes.append)
        self.await_file(ready)
        final = self.jobs.shutdown(grace=.1, timeout=2)
        self.assertEqual(final["status"], "cancelled")
        self.assertTrue(final["ended"])
        self.assertEqual(codes, [-signal.SIGTERM])
        self.assertFalse(alive(job["pgid"]))
        self.assertFalse(effect.exists())
        self.assertIsNone(Jobs(self.root / "state", self.root).running())
        with self.assertRaisesRegex(RuntimeError, "종료 중"):
            self.jobs.start("probe", "probe", ["true"])

    def test_shutdown_forces_term_ignoring_child(self):
        ready = self.root / "ready"
        code = ("import signal,time; from pathlib import Path; "
                f"signal.signal(signal.SIGTERM,signal.SIG_IGN); Path({str(ready)!r}).touch(); time.sleep(20)")
        job = self.jobs.start("probe", "probe", [sys.executable, "-c", code])
        self.await_file(ready)
        begin = time.monotonic()
        final = self.jobs.shutdown(grace=.1, timeout=2)
        self.assertLess(time.monotonic() - begin, 2.5)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["exit_code"], -signal.SIGKILL)
        self.assertFalse(alive(job["pgid"]))

    def test_term_trap_exit_zero_cannot_commit_success_marker(self):
        ready = self.root / "ready"
        codes = []
        code = ("import signal,time,sys; from pathlib import Path; "
                f"signal.signal(signal.SIGTERM,lambda *_:sys.exit(0)); Path({str(ready)!r}).touch(); time.sleep(20)")
        self.jobs.start("probe", "probe", [sys.executable, "-c", code], on_exit=codes.append)
        self.await_file(ready)
        final = self.jobs.shutdown(grace=.2, timeout=2)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["exit_code"], 0)
        self.assertEqual(codes, [-signal.SIGTERM])

    def test_shutdown_waits_for_successful_completion_callback(self):
        entered = threading.Event()
        saved = self.root / "committed"

        def completed(code):
            entered.set()
            time.sleep(.1)
            saved.write_text(str(code))

        job = self.jobs.start("probe", "probe", [sys.executable, "-c", "pass"], on_exit=completed)
        self.assertTrue(entered.wait(2))
        final = self.jobs.shutdown(grace=.1, timeout=2)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(saved.read_text(), "0")
        self.assertEqual(self.jobs.get(job["id"])["exit_code"], 0)

    def test_unfinished_callback_is_persisted_as_interrupted(self):
        entered, release = threading.Event(), threading.Event()

        def completed(code):
            entered.set()
            release.wait(3)

        job = self.jobs.start("probe", "probe", [sys.executable, "-c", "pass"], on_exit=completed)
        self.assertTrue(entered.wait(2))
        try:
            final = self.jobs.shutdown(grace=0, timeout=.05)
            self.assertEqual(final["status"], "interrupted")
            self.assertTrue(final["ended"])
        finally:
            release.set()
        until = time.monotonic() + 2
        while self.jobs.workers and time.monotonic() < until:
            time.sleep(.01)
        self.assertEqual(self.jobs.get(job["id"])["status"], "interrupted")


class RepositoryLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def try_lock_in_process(self, repo, state):
        code = """
import os,sys
os.environ["CONSOLE_DATA_DIR"] = sys.argv[3]
sys.path.insert(0,sys.argv[1])
import server
try:
    with server.repository_lock(sys.argv[2]):
        print("acquired")
except RuntimeError:
    sys.exit(3)
"""
        return _run([sys.executable, "-c", code, str(server.HERE), str(repo), str(state)],
                              capture_output=True, text=True, timeout=5)

    def test_different_state_directories_share_one_repository_lock(self):
        with server.repository_lock(self.root):
            child = self.try_lock_in_process(self.root, self.root / "other-state")
            self.assertEqual(child.returncode, 3, child.stderr)
            other = self.try_lock_in_process(self.root / "other-repo", self.root / "third-state")
            self.assertEqual(other.returncode, 0, other.stderr)
        retry = self.try_lock_in_process(self.root, self.root / "fresh-state")
        self.assertEqual(retry.returncode, 0, retry.stderr)

    def test_exception_releases_repository_lock(self):
        with self.assertRaisesRegex(ValueError, "fixture"):
            with server.repository_lock(self.root):
                raise ValueError("fixture")
        child = self.try_lock_in_process(self.root, self.root / "fresh-state")
        self.assertEqual(child.returncode, 0, child.stderr)

    def test_server_sigterm_stops_jobs_and_releases_lock(self):
        state = self.root / "state"
        ready = self.root / "job.json"
        callback = self.root / "callback"
        port_file = self.root / "port"
        code = """
import os,sys,json
from pathlib import Path
os.environ["CONSOLE_DATA_DIR"] = sys.argv[3]
os.environ["CONSOLE_INTERNAL"] = "1"
sys.path.insert(0,sys.argv[1])
import server
server.REPO = Path(sys.argv[2])
server.JOBS = server.Jobs(sys.argv[3],server.REPO)
callback_path, port_path = Path(sys.argv[5]), Path(sys.argv[6])
job=server.JOBS.start("probe","probe",[sys.executable,"-c","import time; time.sleep(20)"],
    on_exit=lambda code:callback_path.write_text(str(code)))
Path(sys.argv[4]).write_text(json.dumps(job))
original=server.ThreadingHTTPServer
def http(*args,**kwargs):
    srv=original(*args,**kwargs)
    port_path.write_text(str(srv.server_port))
    return srv
server.ThreadingHTTPServer=http
sys.argv=["server.py","--port","0"]
server.main()
"""
        process = _popen([sys.executable, "-c", code, str(server.HERE), str(self.root), str(state),
                                    str(ready), str(callback), str(port_file)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        job = None
        try:
            until = time.monotonic() + 5
            while not port_file.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(.02)
            self.assertTrue(port_file.exists())
            job = json.loads(ready.read_text())
            os.killpg(process.pid, signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr.decode())
            final = json.loads((state / "jobs" / f"{job['id']}.json").read_text())
            self.assertEqual(final["status"], "cancelled")
            self.assertEqual(callback.read_text(), str(-signal.SIGTERM))
            self.assertFalse(alive(job["pgid"]))
            retry = self.try_lock_in_process(self.root, self.root / "second-state")
            self.assertEqual(retry.returncode, 0, retry.stderr)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=3)
            if job and alive(job["pgid"]):
                os.killpg(job["pgid"], signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
