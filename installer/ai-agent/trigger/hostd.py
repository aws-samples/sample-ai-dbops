"""콘솔 호스트에서 임계치 트리거(trigger.service)를 돌리는 관리자.

통합 콘솔 실행기(unified-console/run.py)가 자식 프로세스로 띄운다. 컨테이너 이미지·IRSA·PVC 가 없다.

하는 일 (INTERVAL 초마다)
  1. 중앙 관리 화면이 고치는 설정 디렉터리(ai-trigger-rules.yaml 외 2개)를 trigger.config.load 로 읽는다.
  2. 시작 조건을 모두 확인한다. 하나라도 빠지면 트리거를 띄우지 않고 사유를 상태 파일에 적는다.
       - 설정이 유효하고 enabled: true, 대상이 1개 이상
       - AI 스택의 인시던트 상태 머신을 찾음 (CloudFormation 스택 <ENV>-workflow 의 출력)
       - 지표 소스를 찾음: AI 스택이 쓰는 AMP 워크스페이스(<ENV>-gateway 의 AmpWorkspaceId),
         없으면 호스트의 로컬 지표 포워드(--metrics-forward-url)
  3. 조건이 맞으면 트리거를 띄운다. 설정 파일·상태 머신·지표 소스가 바뀌면 멈췄다가 다시 띄운다
     (trigger.service 는 규칙 변경의 무중단 재적재를 일부러 거부한다 → 통제된 재시작).
  4. 상태 파일(status.json)을 원자적으로 쓴다. 중앙 관리의 "AI 분석 임계치" 화면이 읽는다.

AWS 조회 실패는 관리자를 죽이지 않는다. 사유로 남기고 다음 주기에 다시 본다.
"""
import argparse
import functools
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import load

log = logging.getLogger("trigger.hostd")

INTERVAL = 10              # 조건 확인 주기(초)
CONFIG_POLL = 1.0          # 설정 파일 변경 확인 주기(초). 해시만 보므로 AWS 를 호출하지 않는다
RESOLVE_TTL = 300          # AWS 조회 결과를 다시 확인하는 간격(초)
RESOLVE_RETRY = 60         # AWS 조회 실패 뒤 다시 시도하는 간격(초)
RESTART_BACKOFF = 30       # 트리거가 스스로 끝났을 때 다시 띄우기 전 대기(초)
STOP_TIMEOUT = 90          # 진행 중인 작업이 끝나기를 기다리는 시간(초)
LOG_MAX_BYTES = 20 * 1024 * 1024
STATUS_FILE = "status.json"
CONFIG_FILES = ("ai-trigger-rules.yaml", "ai-analysis-exclusions.yaml", "ai-deep-dive.yaml")
_UNUSABLE_STACK_STATUS = {"CREATE_IN_PROGRESS", "CREATE_FAILED", "ROLLBACK_IN_PROGRESS", "ROLLBACK_COMPLETE",
                          "ROLLBACK_FAILED", "REVIEW_IN_PROGRESS"}


def iso(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_json(path, payload):
    path = Path(path)
    temporary = path.with_name(path.name + ".new")
    with open(temporary, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        json.dump(payload, stream, ensure_ascii=False)
    os.replace(temporary, path)


def read_json(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def last_triggers(state_dir, limit=50):
    """대상별 마지막 트리거를 최근 순 목록으로 돌려준다. 파일이 없거나 깨졌으면 빈 목록이다."""
    table = read_json(Path(state_dir) / "last-triggers.json") or {}
    rows = [v for v in table.values() if isinstance(v, dict)]
    rows.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
    return rows[:limit]


def config_state(directory):
    """→ (요약, 사유 목록, 파일 해시). 설정을 읽지 못하면 사유만 돌려준다."""
    directory = Path(directory)
    digest = hashlib.sha256()
    for name in CONFIG_FILES:
        try:
            digest.update(name.encode() + b"\0" + (directory / name).read_bytes() + b"\0")
        except OSError:
            return {"enabled": False, "targets": 0}, [f"설정 파일을 읽을 수 없습니다: {name}"], None
    try:
        cfg, _, _ = load(directory)
    except Exception as exc:
        return {"enabled": False, "targets": 0}, [f"설정 파일이 유효하지 않습니다: {str(exc)[:300]}"], digest.hexdigest()
    summary = {"enabled": bool(cfg["enabled"]), "targets": len(cfg["targets"])}
    reasons = []
    if not cfg["enabled"]:
        reasons.append("자동 분석 사용이 꺼져 있습니다 (ai-trigger-rules.yaml 의 enabled: false).")
    if not cfg["targets"]:
        reasons.append("분석 대상이 없습니다. 화면에서 대상을 추가하세요.")
    return summary, reasons, digest.hexdigest()


def _popen_argv(argv, **kwargs):
    """argv 를 셸 없이 띄운다 (subprocess.Popen 과 같은 인자 · 반환값). 목록이 아닌 argv 와 shell=True 는 거부한다."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.Popen, **kwargs)(list(argv))


class StackResolver:
    """AI 스택에서 상태 머신·알림 주제·AMP 워크스페이스를 찾는다. 결과를 잠시 기억한다."""

    def __init__(self, env_name, region, client=None, clock=time.monotonic):
        self.env_name, self.region, self.clock = env_name, region, clock
        self._client = client
        self._facts, self._next = {"state_machine_arn": "", "notify_topic_arn": "", "amp_workspace_id": "",
                                   "errors": ["아직 조회하지 않았습니다."]}, 0.0

    def client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config
            self._client = boto3.client("cloudformation", region_name=self.region,
                                        config=Config(retries={"total_max_attempts": 2}, connect_timeout=5, read_timeout=15))
        return self._client

    def _stack(self, suffix):
        name = f"{self.env_name}-{suffix}"
        try:
            stack = self.client().describe_stacks(StackName=name)["Stacks"][0]
        except Exception as exc:
            code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", type(exc).__name__)
            message = str(exc)
            if code == "ValidationError" and "does not exist" in message:
                return None, f"스택 {name} 이(가) 없습니다."
            return None, f"스택 {name} 조회 실패({code})."
        status = str(stack.get("StackStatus", ""))
        # 업데이트 중인 스택의 리소스는 그대로 쓸 수 있다. 만들어지는 중이거나 지워지는 스택만 제외한다.
        if "DELETE" in status or status in _UNUSABLE_STACK_STATUS:
            return None, f"스택 {name} 상태가 {status} 입니다."
        return stack, None

    def facts(self, force=False):
        if not force and self.clock() < self._next:
            return self._facts
        errors = []
        facts = {"state_machine_arn": "", "notify_topic_arn": "", "amp_workspace_id": ""}
        workflow, error = self._stack("workflow")
        if workflow is None:
            errors.append(error)
        else:
            outputs = {o.get("OutputKey"): o.get("OutputValue") for o in workflow.get("Outputs") or []}
            facts["state_machine_arn"] = str(outputs.get("StateMachineArn") or "")
            facts["notify_topic_arn"] = str(outputs.get("NotifyTopicArn") or "")
            if not facts["state_machine_arn"]:
                errors.append(f"스택 {self.env_name}-workflow 에 StateMachineArn 출력이 없습니다.")
        gateway, error = self._stack("gateway")
        if gateway is not None:
            params = {p.get("ParameterKey"): p.get("ParameterValue") for p in gateway.get("Parameters") or []}
            facts["amp_workspace_id"] = str(params.get("AmpWorkspaceId") or "")
        self._facts = {**facts, "errors": errors}
        self._next = self.clock() + (RESOLVE_RETRY if errors else RESOLVE_TTL)
        return self._facts


def metrics_source(facts, region, forward_url):
    """→ ({"kind", "endpoint"}, 환경변수). AMP 가 먼저, 없으면 로컬 포워드."""
    workspace = facts.get("amp_workspace_id") or ""
    if workspace:
        endpoint = f"https://aps-workspaces.{region}.amazonaws.com/workspaces/{workspace}"
        return {"kind": "amp", "endpoint": endpoint}, {"AMP_ENDPOINT": endpoint}
    if forward_url:
        return {"kind": "prometheus", "endpoint": forward_url}, {"PROMETHEUS_URL": forward_url}
    return {"kind": "none", "endpoint": ""}, None


class Supervisor:
    def __init__(self, config_dir, state_dir, env_name, region, forward_url="", resolver=None,
                 spawn=None, clock=time.time, python=None):
        self.config_dir, self.state_dir = Path(config_dir), Path(state_dir)
        self.env_name, self.region, self.forward_url = env_name, region, forward_url or ""
        self.resolver = resolver or StackResolver(env_name, region)
        self.clock = clock
        self.python = python or sys.executable
        self._spawn = spawn or self._popen
        self.child, self.fingerprint, self.started_at = None, None, None
        self.last_exit, self.not_before = None, 0.0
        self.config_hash = None    # 마지막 step 이 본 설정 해시. 저장 직후 재시작을 앞당기는 데 쓴다
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    # ── 자식 프로세스 ──
    def _popen(self, env):
        log_path = self.state_dir / "trigger.log"
        if log_path.exists() and log_path.stat().st_size > LOG_MAX_BYTES:
            os.replace(log_path, log_path.with_name("trigger.log.1"))
        stream = open(log_path, "ab", buffering=0, opener=lambda p, f: os.open(p, f, 0o600))
        try:
            return _popen_argv([self.python, "-u", "-m", "trigger.service", "--config", str(self.config_dir)],
                               cwd=str(Path(__file__).resolve().parents[1]), env=env, stdout=stream,
                               stderr=subprocess.STDOUT)   # 관리자와 같은 프로세스 그룹: 콘솔이 그룹째 끝낸다
        finally:
            stream.close()

    def _child_env(self, facts, source_env):
        env = os.environ.copy()
        for key in ("AMP_ENDPOINT", "PROMETHEUS_URL", "HARNESS_ID"):
            env.pop(key, None)
        env.update(source_env)
        env.update({"AWS_REGION": self.region, "AWS_DEFAULT_REGION": self.region,
                    "TRIGGER_DISPATCH": "workflow", "TRIGGER_STATE_DIR": str(self.state_dir),
                    "INCIDENT_STATE_MACHINE_ARN": facts["state_machine_arn"],
                    "REPORT_TOPIC_ARN": facts.get("notify_topic_arn") or "", "OPERATION_MODE": "report_only"})
        return env

    def stop(self):
        child, self.child = self.child, None
        if child is None or child.poll() is not None:
            return
        child.send_signal(signal.SIGTERM)
        try:
            child.wait(timeout=STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()

    def _log_tail(self, lines=6):
        try:
            with open(self.state_dir / "trigger.log", "rb") as stream:
                stream.seek(0, os.SEEK_END)
                stream.seek(max(0, stream.tell() - 4000))
                text = stream.read().decode("utf-8", "replace")
        except OSError:
            return []
        return [line[:300] for line in text.splitlines()[-lines:]]

    # ── 한 주기 ──
    def step(self, dry_run=False):
        """조건을 확인하고 트리거를 맞춘다. dry_run 이면 프로세스·상태 파일을 건드리지 않고 판정만 돌려준다."""
        now = self.clock()
        summary, reasons, config_hash = config_state(self.config_dir)
        self.config_hash = config_hash
        facts = {"state_machine_arn": "", "notify_topic_arn": "", "amp_workspace_id": "", "errors": []}
        source, source_env = {"kind": "none", "endpoint": ""}, None
        if not reasons:      # 설정이 준비됐을 때만 AWS 를 조회한다
            facts = self.resolver.facts()
            if not facts.get("state_machine_arn"):
                reasons.append("AI 스택의 인시던트 워크플로를 찾지 못했습니다. 'AI 스택 배포' 화면에서 배포 상태를 확인하세요. "
                               + " ".join(facts.get("errors") or []))
            source, source_env = metrics_source(facts, self.region, self.forward_url)
            if source_env is None:
                reasons.append("지표 소스가 없습니다. AI 스택에 AMP 워크스페이스가 연결되어 있지 않고, "
                               "콘솔 스택의 지표 소스(MetricsSourceJson)도 설정되어 있지 않습니다.")

        if self.child is not None and self.child.poll() is not None:
            self.last_exit = {"code": self.child.returncode, "at": iso(now), "log_tail": self._log_tail()}
            self.child, self.not_before = None, now + RESTART_BACKOFF
            log.warning("trigger exited with status %s", self.last_exit["code"])

        if dry_run:
            return self.status("stopped" if reasons else "ready", reasons, summary, config_hash, facts, source, now)
        if reasons:
            if self.child is not None:
                log.info("stopping trigger: %s", reasons[0])
                write_json(self.state_dir / STATUS_FILE, self.status(
                    "waiting", ["트리거를 멈추는 중입니다: " + reasons[0]], summary, config_hash, facts, source, now))
                self.stop()
            self.fingerprint = None
            state = "stopped"
        else:
            fingerprint = hashlib.sha256(json.dumps(
                [config_hash, facts["state_machine_arn"], facts.get("notify_topic_arn") or "", source],
                sort_keys=True).encode()).hexdigest()
            if self.child is not None and fingerprint != self.fingerprint:
                log.info("configuration changed; restarting trigger")
                # 멈추는 동안(최대 STOP_TIMEOUT) 상태 파일이 갱신되지 않아 화면이 '알 수 없음'이 되지 않게 먼저 기록한다.
                write_json(self.state_dir / STATUS_FILE, self.status(
                    "waiting", ["설정이 바뀌어 트리거를 다시 시작하는 중입니다."], summary, config_hash, facts, source, now))
                self.stop()
                self.not_before = 0.0
            if self.child is None:
                if now >= self.not_before:
                    self.child = self._spawn(self._child_env(facts, source_env))
                    self.fingerprint, self.started_at = fingerprint, now
                    log.info("trigger started (pid %s, metrics=%s)", getattr(self.child, "pid", None), source["kind"])
                    state = "running"
                else:
                    state = "waiting"
                    reasons.append("트리거가 비정상 종료해 잠시 뒤 다시 시작합니다. 아래 종료 기록과 로그를 확인하세요.")
            else:
                state = "running"
        status = self.status(state, reasons, summary, config_hash, facts, source, now)
        write_json(self.state_dir / STATUS_FILE, status)
        return status

    def status(self, state, reasons, summary, config_hash, facts, source, now):
        heartbeat = None
        try:
            heartbeat = float((self.state_dir / "heartbeat").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        running = state == "running"
        return {
            "schema": 1, "updated_at": iso(now), "state": state, "reasons": reasons,
            "pid": getattr(self.child, "pid", None) if running else None,
            "started_at": iso(self.started_at) if running and self.started_at else None,
            "config": {**summary, "hash": config_hash, "directory": str(self.config_dir)},
            "dispatch": {"kind": "workflow", "state_machine": facts.get("state_machine_arn", "").rsplit(":", 1)[-1],
                         "resolved": bool(facts.get("state_machine_arn")),
                         "notify_topic": bool(facts.get("notify_topic_arn"))},
            "metrics": source,
            # 재시작 전 프로세스의 heartbeat 를 지금 것처럼 보이지 않게 한다
            "heartbeat_at": iso(heartbeat) if running and heartbeat and self.started_at and heartbeat >= self.started_at else None,
            "last_trigger": read_json(self.state_dir / "last-trigger.json"),
            # 대상별 마지막 트리거(서버 ID → 기록). last_trigger 는 가장 최근 1건이라 대상이 여럿이면 1건만 보인다
            "last_triggers": last_triggers(self.state_dir),
            "last_notice": read_json(self.state_dir / "last-notice.json"),
            "last_exit": self.last_exit,
            "log_file": str(self.state_dir / "trigger.log"),
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--env-name", default=os.environ.get("ENV_NAME", ""))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", ""))
    parser.add_argument("--metrics-forward-url", default="")
    parser.add_argument("--once", action="store_true",
                        help="시작 조건만 확인해 출력한다(트리거를 띄우지 않고 상태 파일도 쓰지 않는다)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if not args.env_name or not args.region:
        # 조건을 알 수 없으면 띄우지 않는다. 사유는 상태 파일로 남긴다.
        args.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_json(args.state_dir / STATUS_FILE, {
            "schema": 1, "updated_at": iso(), "state": "stopped",
            "reasons": ["ENV_NAME 또는 AWS_REGION 이 설정되지 않아 AI 스택을 찾을 수 없습니다."]})
        return 0
    supervisor = Supervisor(args.config, args.state_dir, args.env_name, args.region, args.metrics_forward_url)
    if args.once:
        print(json.dumps(supervisor.step(dry_run=True), ensure_ascii=False, indent=2))
        return 0
    stopping = []
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopping.append(True))
    try:
        while not stopping:
            try:
                supervisor.step()
            except Exception:
                log.exception("supervisor step failed; retrying")
            deadline = time.monotonic() + INTERVAL
            next_check = time.monotonic() + CONFIG_POLL
            while not stopping and time.monotonic() < deadline:
                time.sleep(0.5)
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + CONFIG_POLL
                    # 화면에서 규칙을 저장하면 다음 INTERVAL 까지 기다리지 않고 바로 다시 평가한다.
                    if config_state(supervisor.config_dir)[2] != supervisor.config_hash:
                        break
    finally:
        supervisor.stop()
        status = read_json(args.state_dir / STATUS_FILE) or {"schema": 1}
        status.update({"updated_at": iso(), "state": "stopped", "pid": None,
                       "reasons": ["콘솔이 종료되어 트리거 관리자를 멈췄습니다."]})
        write_json(args.state_dir / STATUS_FILE, status)
    return 0


if __name__ == "__main__":
    sys.exit(main())
