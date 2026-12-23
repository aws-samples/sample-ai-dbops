"""No AWS calls: subprocess environment and single-source profile selection."""
import importlib.util
import json
import os
import sys
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("unified_launcher", Path(__file__).parents[1] / "run.py")
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)


def test_selected_profile_cannot_be_overridden_by_inherited_keys(monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "operator")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "inherited-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "inherited-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "inherited-token")
    monkeypatch.setenv("CONSOLE_TOKEN", "outer-console-token")
    monkeypatch.setenv("CONSOLE_PUBLIC_CONFIG", "outer-edge-config")
    for selected, expected in ((None, "operator"), ("installer", "installer")):
        env = launcher.module_env(selected)
        assert env["AWS_PROFILE"] == expected
        assert env["AWS_DEFAULT_PROFILE"] == expected
        assert not ({"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                     "CONSOLE_TOKEN", "CONSOLE_PUBLIC_CONFIG"} & env.keys())


def test_host_role_mode_does_not_invent_a_profile(monkeypatch):
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    env = launcher.module_env()
    assert "AWS_PROFILE" not in env and "AWS_DEFAULT_PROFILE" not in env


class _Child:
    """Stands in for a module process. `exits_after` polls later it reports the given status."""
    def __init__(self, command, exits_after=None, status=0):
        self.command, self.pid, self.returncode = [str(c) for c in command], 1000, None
        self._left, self._status = exits_after, status

    def poll(self):
        if self.returncode is None and self._left is not None:
            self._left -= 1
            if self._left <= 0:
                self.returncode = self._status
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


def _is_gateway(command):
    return any(Path(part).as_posix().endswith("ai-agent/console/server.py") for part in command)


def _launch(monkeypatch, tmp_path, argv):
    """Run main() against a minimal source tree with every process replaced. → started commands."""
    root = tmp_path / "root"
    for relative in ("ai-agent/console/web/dist/index.html", "ai-agent/trigger/hostd.py"):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text("")
    central = tmp_path / "central-source"
    (central / "scripts/lib/dbops_manual").mkdir(parents=True)
    started = []

    def popen(command, **kwargs):
        name = " ".join(str(c) for c in command)
        if "trigger.hostd" in name:
            child = _Child(command, exits_after=1, status=1)       # the supervisor dies at once
            child.cwd = kwargs.get("cwd")
        elif _is_gateway(command):
            child = _Child(command, exits_after=4)                 # the gateway outlives it and ends normally
        else:
            child = _Child(command)
        child.env = kwargs.get("env")
        started.append(child)
        return child

    monkeypatch.setattr(launcher, "ROOT", root)
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)
    monkeypatch.setattr(launcher, "wait_for_child", lambda child, port: None)
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, signum: None, raising=False)
    monkeypatch.setattr(launcher, "fcntl", type("Fcntl", (), {"LOCK_EX": 1, "LOCK_NB": 2, "flock": staticmethod(lambda *_: None)}))
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    for key in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys, "argv", ["run.py", "--state-dir", str(tmp_path / "state"), "--central-repo", str(central),
                                      *argv])
    assert launcher.main() == 0
    return started, tmp_path / "state", central, root


def test_threshold_trigger_supervisor_is_started_beside_the_modules(monkeypatch, tmp_path):
    started, state, central, root = _launch(monkeypatch, tmp_path, ["--trigger-metrics-url", "http://127.0.0.1:19090"])
    commands = [child.command for child in started]
    central_command = next(c for c in commands if any(Path(part).as_posix().endswith("central-console/console.py") for part in c))
    assert central_command[central_command.index("--ai-trigger-status-file") + 1] == str(state / "trigger/status.json")
    supervisor = next(child for child in started if "trigger.hostd" in child.command)
    command = supervisor.command
    assert command[command.index("-m") + 1] == "trigger.hostd"
    assert command[command.index("--config") + 1] == str(central / "ai-agent/config")
    assert command[command.index("--state-dir") + 1] == str(state / "trigger")
    assert command[command.index("--metrics-forward-url") + 1] == "http://127.0.0.1:19090"
    assert supervisor.cwd == root / "ai-agent"
    # The supervisor exited with an error while the gateway was running; the console still ended normally.
    assert supervisor.returncode == 1
    assert commands.index(command) < next(i for i, c in enumerate(commands) if _is_gateway(c))


def test_skip_trigger_starts_no_supervisor_and_gives_central_no_status_file(monkeypatch, tmp_path):
    started, _, _, _ = _launch(monkeypatch, tmp_path, ["--skip-trigger"])
    flat = [part for child in started for part in child.command]
    assert "trigger.hostd" not in flat and "--ai-trigger-status-file" not in flat


def test_front_receives_only_explicit_bound_workspace(monkeypatch, tmp_path):
    monkeypatch.setenv("DBOPS_CENTRAL_WORKSPACE", "ambient-poison")
    started, state, central, _ = _launch(monkeypatch, tmp_path, ["--skip-trigger"])
    front = next(c for c in started if _is_gateway(c.command))
    assert "DBOPS_CENTRAL_WORKSPACE" not in front.env
    installer = next(c for c in started if any(Path(part).as_posix().endswith("installer/console/server.py") for part in c.command))
    assert "DBOPS_CENTRAL_WORKSPACE" not in installer.env
    assert front.env["DBOPS_INSTALLER_DATA"] == str(state / "installer")
    assert not (state / "installer/central-binding.json").exists()

    def bound_workspace(root, workspace):
        workspace.mkdir(parents=True, exist_ok=True)
        return {"kept": [], "created": []}

    monkeypatch.setattr(launcher, "load_workspace_module", lambda: type("Lib", (), {"refresh": staticmethod(bound_workspace)})())
    monkeypatch.setattr(launcher, "CentralBinding", lambda *args, **kwargs: type("Binding", (), {
        "decide": lambda self: {"options": [], "forward": None, "kubeconfig": None, "source": "none", "reason": "offline"},
    })())
    monkeypatch.setattr(launcher, "Forward", lambda *args, **kwargs: type("ForwardStub", (), {"want": lambda self, value: None,
                                                                                               "tick": lambda self: None,
                                                                                               "stop": lambda self: None})())
    started, state, central, _ = _launch(monkeypatch, tmp_path / "bound", ["--skip-trigger", "--central-bind-installer"])
    front = next(c for c in started if _is_gateway(c.command))
    assert front.env["DBOPS_CENTRAL_WORKSPACE"] == str(central.resolve())
    installer = next(c for c in started if any(Path(part).as_posix().endswith("installer/console/server.py") for part in c.command))
    assert installer.env["DBOPS_CENTRAL_WORKSPACE"] == front.env["DBOPS_CENTRAL_WORKSPACE"]
    assert installer.env["CONSOLE_DATA_DIR"] == str(state / "installer")
    assert front.env["DBOPS_INSTALLER_DATA"] == str(state / "installer")
    marker = state / "installer/central-binding.json"
    assert json.loads(marker.read_text(encoding="utf-8")) == {"version": 1, "workspace": str(central.resolve())}
    if os.name != "nt":
        assert marker.stat().st_mode & 0o777 == 0o600
    assert not list(marker.parent.glob(".central-binding-*"))


def test_binding_marker_is_idempotent_replaced_only_on_change_and_never_removed_by_manual_launch(monkeypatch, tmp_path, capsys):
    marker = tmp_path / "state/installer/central-binding.json"
    first = tmp_path / "first"
    second = tmp_path / "second"
    launcher.write_central_binding_marker(marker.parent, first)
    content = marker.read_bytes()
    initial = marker.stat().st_mtime_ns
    capsys.readouterr()
    launcher.write_central_binding_marker(marker.parent, first)
    assert marker.read_bytes() == content
    assert marker.stat().st_mtime_ns == initial
    assert "updated" not in capsys.readouterr().out
    launcher.write_central_binding_marker(marker.parent, second)
    assert json.loads(marker.read_text(encoding="utf-8")) == {"version": 1, "workspace": str(second.resolve())}
    assert "updated" in capsys.readouterr().out
    before = marker.read_bytes()
    _launch(monkeypatch, tmp_path, ["--skip-trigger"])
    assert marker.read_bytes() == before
    assert not list(marker.parent.glob(".central-binding-*"))
