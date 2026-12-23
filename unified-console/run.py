#!/usr/bin/env python3
"""Launch the existing three runtimes behind the AI console's authenticated BFF."""
import argparse
import functools
try:
    import fcntl
except ImportError:  # not available on Windows; only the single-instance lock in main() needs it
    fcntl = None
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
CENTRAL_ALLOWED = {"--enable-live", "--enable-live-writes", "--metrics-origin", "--health-region",
                   "--health-workspace-id", "--health-cluster-name", "--health-prometheus-namespace",
                   "--health-prometheus-service", "--health-prometheus-port",
                   "--health-prometheus-local-port", "--health-prometheus-single-cluster", "--diagnosis-config",
                   "--execution-region", "--approval-table", "--journal-log-group", "--action-report-dir",
                   "--require-independent-approval", "--action-report-s3"}
#: How often the launcher looks for a change of the wizard's installation, and
#: how long it waits before retrying a cluster connection that could not be made.
BINDING_POLL_SECONDS = 5
CONNECTION_RETRY_SECONDS = 60
FORWARD_RESTART_SECONDS = 15


def _popen(argv, **kwargs):
    """Start argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.Popen, **kwargs)(list(argv))


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def module_env(profile=None):
    env = os.environ.copy()
    for key in ("CONSOLE_PUBLIC_CONFIG", "CONSOLE_TOKEN", "CONSOLE_TOKEN_FILE", "CONSOLE_PORT",
                "DBOPS_CENTRAL_WORKSPACE"):
        env.pop(key, None)
    profile = profile or env.get("AWS_PROFILE") or env.get("AWS_DEFAULT_PROFILE")
    if profile:
        for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                    "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN"):
            env.pop(key, None)
        env["AWS_PROFILE"] = profile
        env["AWS_DEFAULT_PROFILE"] = profile
    return env


def wait_for_child(child, port):
    until = time.monotonic() + 30
    while time.monotonic() < until:
        if child.poll() is not None:
            raise RuntimeError(f"Module exited with status {child.returncode}; inspect the state directory logs")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=.2):
                return
        except OSError:
            time.sleep(.1)
    raise RuntimeError("Module did not start within 30 seconds")


def terminate_requested(_signum, _frame):
    raise KeyboardInterrupt()


def stop_child(child, timeout=15):
    if child is None or child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def load_wiring_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "dbops_runtime_wiring", Path(__file__).resolve().with_name("runtime_wiring.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def diagnosis_validator(repo):
    """Check a diagnosis document with central's own contract (no network)."""
    def validate(document):
        folder = str(Path(repo).resolve() / "central-console")
        if folder not in sys.path:
            sys.path.insert(0, folder)
        from dbops_console.diagnosis import DiagnosisConfig, DiagnosisError
        try:
            DiagnosisConfig(document)
        except DiagnosisError as error:
            raise ValueError(str(error)) from None
    return validate


def load_workspace_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "dbops_central_workspace", Path(__file__).resolve().with_name("central_workspace.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def central_environment(env, plan):
    """Central's environment for one connection plan (kubectl of a publish uses KUBECONFIG)."""
    env = dict(env)
    env.pop("DBOPS_KUBE_PIN_FILE", None)
    env.pop("DBOPS_KUBE_PIN_REJECTED", None)
    if plan.get("pin_rejected"):
        env["KUBECONFIG"] = "/dev/null/dbops-kube-pin-rejected"
        env["DBOPS_KUBE_PIN_FILE"] = "/dev/null/dbops-kube-pin-rejected"
        env["DBOPS_KUBE_PIN_REJECTED"] = "1"
    elif plan.get("source") != "installation" or not (plan.get("pin") and plan.get("kubeconfig")):
        env["DBOPS_KUBE_PIN_REJECTED"] = "1"
    else:
        env["KUBECONFIG"] = plan["kubeconfig"]
        env["DBOPS_KUBE_PIN_FILE"] = plan["pin"]
    env["DBOPS_CENTRAL_CONNECTION_SOURCE"] = plan["source"]
    env["DBOPS_CENTRAL_CONNECTION_NOTE"] = plan["reason"]
    return env


def manual_central_environment(env, notes):
    """The manual host keeps its kubeconfig for existing tools but never accepts ambient daily publish pins."""
    env = dict(env)
    env.pop("DBOPS_KUBE_PIN_FILE", None)
    env["DBOPS_KUBE_PIN_REJECTED"] = "1"
    env["DBOPS_CENTRAL_CONNECTION_NOTE"] = " ".join([*notes, "일일 게시에는 통합 바인딩 경로(--central-bind-installer)와 설치 pin 검증이 필요합니다."])
    return env


def write_central_binding_marker(installer_data, workspace):
    installer_data = Path(installer_data)
    marker = installer_data / "central-binding.json"
    content = json.dumps({"version": 1, "workspace": str(Path(workspace).resolve())}, ensure_ascii=False).encode("utf-8")
    installer_data.mkdir(parents=True, exist_ok=True, mode=0o700)
    if marker.is_symlink() or (marker.exists() and not marker.is_file()):
        raise RuntimeError("Refusing unsafe central installer binding marker")
    if marker.exists() and marker.read_bytes() == content:
        marker.chmod(0o600)
        return
    fd, temporary = tempfile.mkstemp(prefix=".central-binding-", dir=installer_data)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, marker)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print("Central installer binding marker updated: " + str(marker), flush=True)


def process_inputs(plan):
    return (tuple(plan["options"]), tuple(plan["forward"] or ()), plan["kubeconfig"],
            plan.get("pin"), bool(plan.get("pin_rejected")))


class Forward:
    """The kubectl port forward for a derived connection; restarted when it ends."""

    def __init__(self, env, log_path, popen=subprocess.Popen, clock=time.monotonic):
        self.env, self.log_path, self.popen, self.clock = env, Path(log_path), popen, clock
        self.command, self.child, self.log, self.next_start = None, None, None, 0.0

    def want(self, command):
        if command == self.command:
            return
        stop_child(self.child, timeout=5)
        self.child, self.command, self.next_start = None, command, 0.0

    def tick(self):
        if not self.command or (self.child is not None and self.child.poll() is None):
            return
        if self.clock() < self.next_start:
            return
        if self.log is None:
            self.log = self.log_path.open("ab", buffering=0)
            os.chmod(self.log_path, 0o600)
        self.next_start = self.clock() + FORWARD_RESTART_SECONDS
        try:
            self.child = self.popen(self.command, cwd=ROOT, env=self.env, stdout=self.log,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except OSError:
            self.child = None

    def stop(self):
        stop_child(self.child, timeout=5)
        self.child = None
        if self.log is not None:
            self.log.close()
            self.log = None


class CentralBinding:
    """Keeps central pointed at the installation the wizard deployed.

    The wizard writes its deployment record after this launcher has started, so
    the connection is decided here and re-decided whenever that record changes.
    A connection that cannot be made (cluster not created yet, no access) never
    stops the console: central then runs without live reads and the reason is shown.
    """

    def __init__(self, lib, workspace, state, explicit, metrics_source, env, run=subprocess.run,
                 clock=time.monotonic, wiring=None, validate=None, approval=None):
        self.lib, self.workspace, self.state = lib, Path(workspace), Path(state)
        # Options that do not need a live metrics source are applied by the host itself; the
        # workspace library only sees the ones that depend on the live connection.
        self.wiring = wiring or load_wiring_module()
        self.explicit, self.always = self.wiring.split_explicit(explicit)
        self.validate = validate
        self.approval = approval
        self.metrics_source, self.env = metrics_source, env
        self.run, self.clock = run, clock
        self.installer_data = self.state / "installer"
        self.generated = ROOT / "installer/.generated"
        self.fingerprint = None
        self.retry_at = None
        self.plan = None

    def stamp(self):
        return self.lib.fingerprint(self.installer_data, self.generated) + "|" + \
            self.wiring.diagnosis_fingerprint(self.state, self.workspace)

    def changed(self):
        """True when the installation record changed or a failed connection is due for a retry."""
        current = self.stamp()
        due = self.retry_at is not None and self.clock() >= self.retry_at
        return current != self.fingerprint or due

    def kubeconfig(self, cluster, region):
        """A console-owned kubeconfig for the bound cluster, or None with the reason."""
        folder = self.state / "central-kube"
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / f"{region}--{cluster}"
        # The wizard rewrites its files on every action; a recent kubeconfig is reused
        # (a cluster re-created under the same name gets a new one after ten minutes,
        # the same rule as installer/console/lib/kube.py).
        if path.is_file() and time.time() - path.stat().st_mtime < 600:
            return path, ""
        try:
            done = self.run(self.lib.kubeconfig_command(cluster, region, path), env=self.env,
                            capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired, ValueError) as error:
            return None, f"클러스터 접속 설정을 만들지 못했습니다({type(error).__name__})."
        if done.returncode != 0:
            return None, "클러스터 접속 설정을 만들지 못했습니다: " + (done.stderr or done.stdout or "").strip()[-200:]
        os.chmod(path, 0o600)
        return path, ""

    def pin(self, kubeconfig, found):
        """(pin file or None, problem or ""). The workspace library creates the pin
        (``ensure_kube_pin(workspace, kubeconfig, cluster, region) -> (path, problem)``);
        a missing helper rejects this installation connection."""
        ensure = getattr(self.lib, "ensure_kube_pin", None)
        if ensure is None:
            return None, "pin helper unavailable"
        try:
            path, problem = ensure(self.workspace, kubeconfig, found["cluster"], found["region"])
        except (OSError, ValueError) as error:
            return None, type(error).__name__
        return (str(path), "") if path and not problem else (None, problem or "pin unavailable")

    def decide(self):
        """Re-read the installation and return what central should run with."""
        installer_fingerprint = self.lib.fingerprint(self.installer_data, self.generated)
        self.fingerprint = installer_fingerprint + "|" + self.wiring.diagnosis_fingerprint(self.state, self.workspace)
        binding = self.lib.bind(ROOT, self.workspace, self.installer_data, self.generated)
        found = self.lib.connection(binding, self.explicit, self.metrics_source)
        plan = {"options": list(found["options"]), "forward": None, "kubeconfig": None,
                "source": found["source"], "reason": found["reason"], "cluster": found.get("cluster")}
        self.retry_at = None
        if found["source"] == "installation":
            path, problem = self.kubeconfig(found["cluster"], found["region"])
            if path is not None:
                pin, pin_problem = self.pin(path, found)
                if pin_problem:
                    plan["pin_rejected"] = True
                    path, problem = None, "클러스터 고정(pin) 검증 실패: " + pin_problem
                else:
                    plan["pin"] = pin
            if path is None:
                plan["pin_rejected"] = True
            if path is not None:
                plan["kubeconfig"] = str(path)
                if found["forward"]:
                    plan["forward"] = self.lib.forward_command(found["forward"], path)
            elif found["forward"]:
                # The in-cluster Prometheus cannot be reached without it: run without live reads for now.
                plan.update(options=[], source="none",
                            reason=problem + " 클러스터가 준비되면 자동으로 다시 연결합니다.")
                self.retry_at = self.clock() + CONNECTION_RETRY_SECONDS
            else:
                plan["reason"] += " " + problem + " 운영 반영(게시)은 접속 설정이 만들어진 뒤 가능합니다."
                self.retry_at = self.clock() + CONNECTION_RETRY_SECONDS
        self.add_host_options(plan)
        self.fingerprint = installer_fingerprint + "|" + self.wiring.diagnosis_fingerprint(self.state, self.workspace)
        self.plan = plan
        return plan

    def add_host_options(self, plan):
        """Reports folder, diagnosis file and independent options; notes go to the page."""
        plan["live"] = bool(plan["options"])
        status, reason = self.wiring.generate_diagnosis(self.state, self.workspace, plan["options"])
        extra, notes = self.wiring.host_options(self.state, plan["options"], self.always, validate=self.validate,
                                                 approval=self.approval,
                                                 execution=self.wiring.management_execution(self.workspace))
        plan["options"] = list(plan["options"]) + self.always + extra
        plan["host_notes"] = notes
        if status == "blocked":
            notes.append("진단: blocked — " + reason)
        if notes:
            plan["reason"] = (plan["reason"] + " " + " ".join(notes)).strip()


def reconcile_central(binding, plan, down, children, index, start, forward):
    """Re-decide central's connection and restart it when it changed (or is still down).

    A restart that fails keeps the host alive: central stays "down", is retried, and the gateway
    answers JSON 503 for it (an exiting host would give the proxy in front an HTML 502).
    Returns (plan, down).
    """
    if not (binding.changed() or down):
        return plan, down
    running = None if down else process_inputs(plan)
    plan = binding.decide()
    if down or process_inputs(plan) != running:
        # Same loopback port and federation secret: the gateway keeps its module address.
        print("Central connection changed (%s); restarting central." % plan["source"], flush=True)
        stop_child(children[index])
        try:
            children[index] = start(plan)
            down = False
        except RuntimeError as error:
            down = True
            binding.retry_at = binding.clock() + CONNECTION_RETRY_SECONDS
            print("Central restart failed (%s); the gateway answers 503 until it is back." % error, flush=True)
        forward.want(plan["forward"])
    return plan, down


def approval_resolver(wiring):
    """Looks up the workflow/executor export for this environment; None when the environment is unknown."""
    env_name = os.environ.get("ENV_NAME")
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if not env_name or not region:
        return None
    return wiring.ApprovalResolver(env_name, region)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=ROOT / ".unified-console")
    parser.add_argument("--installer-profile")
    parser.add_argument("--central-profile")
    parser.add_argument("--central-repo", type=Path, default=ROOT,
                        help="Central management source workspace; must satisfy its scripts/lib contract")
    parser.add_argument("--central-options", type=Path, help="JSON array of central serve arguments")
    parser.add_argument("--central-bind-installer", action="store_true",
                        help="Assemble --central-repo from this release and the installation deployed by the "
                             "installer module, and derive central's live read options from it")
    parser.add_argument("--metrics-source",
                        help="JSON object of an already running metrics forward (cluster, namespace, service, local_port)")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--web", action="store_true", help="Use the existing Cognito SSM configuration")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--skip-agent", action="store_true")
    parser.add_argument("--trigger-metrics-url", default="",
                        help="Local Prometheus forward the AI threshold trigger may read when the AI stack has no AMP workspace")
    parser.add_argument("--skip-trigger", action="store_true", help="Do not supervise the AI threshold trigger")
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    if args.web and any(os.environ.get(key) for key in
                        ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID",
                         "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")):
        parser.error("Web mode requires the host role; clear local AWS profiles and temporary key environment variables")
    if not (ROOT / "ai-agent/console/web/dist/index.html").is_file():
        parser.error("Build the UI first: cd ai-agent/console/web && npm ci && npm run build")
    explicit_options = []
    if args.central_options:
        explicit_options = json.loads(args.central_options.read_text())
        if (not isinstance(explicit_options, list) or not all(isinstance(x, str) for x in explicit_options)
                or any(x.startswith("--") and x not in CENTRAL_ALLOWED for x in explicit_options)):
            parser.error("Invalid central serve options")
    wiring = load_wiring_module()
    explicit_options, report_s3, problem = wiring.extract_s3(explicit_options)
    if problem:
        parser.error(problem)
    if report_s3:
        os.environ[wiring.S3_ENV] = report_s3     # central and the module environments inherit it
    problem = wiring.check_explicit(explicit_options)
    if problem:
        parser.error(problem)
    metrics_source = None
    if args.metrics_source:
        metrics_source = json.loads(args.metrics_source)
        if not isinstance(metrics_source, dict):
            parser.error("Invalid metrics source")
    state = args.state_dir.resolve()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state, 0o700)
    central_binding = None
    if args.central_bind_installer:
        if args.central_repo.resolve() == ROOT or args.central_repo.resolve().is_relative_to(ROOT):
            parser.error("--central-bind-installer needs --central-repo outside this release directory")
        # The workspace is assembled from this release and the wizard's installation
        # before central starts; a change the console saved there is kept.
        workspace_lib = load_workspace_module()
        report = workspace_lib.refresh(ROOT, args.central_repo.resolve())
        print("Central workspace refreshed: " + json.dumps(
            {**report, "kept": len(report["kept"])}, ensure_ascii=False), flush=True)
        central_binding = CentralBinding(workspace_lib, args.central_repo.resolve(), state, explicit_options,
                                         metrics_source, module_env(args.central_profile), wiring=wiring,
                                         validate=diagnosis_validator(args.central_repo),
                                         approval=approval_resolver(wiring))
    if not (args.central_repo / "scripts/lib/dbops_manual").is_dir():
        parser.error("--central-repo must contain the current central management scripts/lib contract")
    lock = (state / "running.lock").open("a")
    try:
        if fcntl is None:
            parser.error("The unified console needs a POSIX host (fcntl is not available)")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.error("This state directory is already in use by another unified console")
    children, logs, auxiliary = [], [], []
    trigger_state = state / "trigger"
    supervise_trigger = not args.skip_trigger and (ROOT / "ai-agent/trigger/hostd.py").is_file()
    forward = None
    previous_signal = signal.signal(signal.SIGTERM, terminate_requested)
    try:
        if central_binding is not None:
            write_central_binding_marker(state / "installer", args.central_repo.resolve())
        with tempfile.TemporaryDirectory(prefix="gateway-", dir=state) as runtime:
            runtime = Path(runtime)
            config = {}
            for name in ("installer", "central"):
                secret = runtime / f"{name}.secret"
                secret.write_text(secrets.token_urlsafe(48))
                secret.chmod(0o600)
                port = available_port()
                env = module_env(getattr(args, name + "_profile"))
                if name == "installer":
                    env["CONSOLE_TOKEN_FILE"] = str(secret)
                    env["CONSOLE_DATA_DIR"] = str(state / "installer")
                    env["CONSOLE_INTERNAL"] = "1"
                    if central_binding is not None:
                        env["DBOPS_CENTRAL_WORKSPACE"] = str(args.central_repo.resolve())
                    command = [sys.executable, "-u", str(ROOT / "installer/console/server.py"), "--port", str(port)]
                else:
                    command = [sys.executable, "-u", str(ROOT / "central-console/console.py"), "serve",
                               "--repo", str(args.central_repo.resolve()), "--state-dir", str(state / "central"),
                               "--host", "127.0.0.1", "--port", str(port), "--federation-secret-file", str(secret)]
                    if supervise_trigger:
                        command.extend(["--ai-trigger-status-file", str(trigger_state / "status.json")])
                    central_base, central_env, central_port = list(command), dict(env), port
                    if central_binding is None:
                        live_explicit, always = wiring.split_explicit(explicit_options)
                        extra, notes = wiring.host_options(state, live_explicit, always,
                                                           validate=diagnosis_validator(args.central_repo),
                                                           approval=approval_resolver(wiring))
                        command.extend(explicit_options + extra)
                        env = manual_central_environment(env, notes)
                log = (state / f"{name}.log").open("ab", buffering=0)
                os.chmod(log.name, 0o600)
                logs.append(log)
                if name == "central" and central_binding is not None:
                    central_log = log

                    def start_central(plan):
                        """Start central for a plan; a derived connection that central rejects must not stop the console."""
                        child = _popen(central_base + plan["options"], cwd=ROOT,
                                                 env=central_environment(central_env, plan), stdout=central_log,
                                                 stderr=subprocess.STDOUT, start_new_session=True)
                        try:
                            wait_for_child(child, central_port)
                            return child
                        except RuntimeError:
                            stop_child(child)
                            if not plan.get("live") or plan["source"] == "stack":
                                raise
                        print("Central did not start with the derived connection; starting it without live reads.",
                              flush=True)
                        plan.update(options=[], forward=None, source="none",
                                    reason="중앙 관리가 자동 연결 옵션으로 시작하지 못해 운영 조회 없이 실행 중입니다. "
                                           "central.log 를 확인하세요.")
                        central_binding.add_host_options(plan)
                        child = _popen(central_base + plan["options"], cwd=ROOT, env=central_environment(central_env, plan),
                                                 stdout=central_log, stderr=subprocess.STDOUT, start_new_session=True)
                        wait_for_child(child, central_port)
                        return child

                    central_plan = central_binding.decide()
                    child = start_central(central_plan)
                    central_index = len(children)
                    children.append(child)
                    forward = Forward(central_env, state / "central-forward.log")
                    forward.want(central_plan["forward"])
                else:
                    child = _popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                             start_new_session=True)
                    children.append(child)
                    wait_for_child(child, port)
                config[name] = {"origin": f"http://127.0.0.1:{port}", "secret_file": str(secret)}
            if supervise_trigger:
                # AI threshold trigger supervisor. It decides by itself whether the trigger can run and
                # records why not; its exit never stops the console (the page then shows a stale status).
                log = (state / "trigger-supervisor.log").open("ab", buffering=0)
                os.chmod(log.name, 0o600)
                logs.append(log)
                command = [sys.executable, "-u", "-m", "trigger.hostd",
                           "--config", str(args.central_repo.resolve() / "ai-agent/config"),
                           "--state-dir", str(trigger_state)]
                if args.trigger_metrics_url:
                    command.extend(["--metrics-forward-url", args.trigger_metrics_url])
                auxiliary.append(_popen(command, cwd=ROOT / "ai-agent", env=module_env(), stdout=log,
                                                  stderr=subprocess.STDOUT, start_new_session=True))
            config_file = runtime / "modules.json"
            config_file.write_text(json.dumps(config))
            config_file.chmod(0o600)
            command = [sys.executable, "-u", str(ROOT / "ai-agent/console/server.py"),
                       "--port", str(args.port), "--bind", args.bind, "--modules-config", str(config_file)]
            for option in ("web", "skip_agent", "open"):
                if getattr(args, option):
                    command.append("--" + option.replace("_", "-"))
            # The AI console prefers the metrics mirror of the cluster this host's installer deployed.
            front_env = {**module_env(), "DBOPS_INSTALLER_DATA": str(state / "installer")}
            if central_binding is not None:
                front_env["DBOPS_CENTRAL_WORKSPACE"] = str(args.central_repo.resolve())
            front = _popen(command, cwd=ROOT, start_new_session=True, env=front_env)
            children.append(front)
            print(f"Unified console started. Module logs/state: {state}", flush=True)
            polled = time.monotonic()
            central_down = False
            while front.poll() is None:
                # A central that failed to restart is retried; the gateway keeps answering JSON 503
                # for it instead of the whole host exiting (which would give the proxy an HTML 502).
                if any(child.poll() is not None for index, child in enumerate(children[:-1])
                       if not (central_down and index == central_index)):
                    raise RuntimeError("A module stopped; stopping the gateway. Inspect module logs and restart.")
                if central_binding is not None:
                    forward.tick()
                    if time.monotonic() - polled >= BINDING_POLL_SECONDS:
                        polled = time.monotonic()
                        central_plan, central_down = reconcile_central(
                            central_binding, central_plan, central_down, children, central_index, start_central, forward)
                time.sleep(.5)
            return front.returncode
    except KeyboardInterrupt:
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous_signal)
        if forward is not None:
            forward.stop()
        for child in [*auxiliary, *reversed(children)]:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    continue
                try:
                    # Installer drains/cancels subprocess jobs and saves their final state.
                    child.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
        for log in logs:
            log.close()
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
