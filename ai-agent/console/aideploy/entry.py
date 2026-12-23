"""AI 스택 배포(aideploy): server.py 의 main() 이 파일 경로로 불러 쓰는 입구.

server.py 는 모듈 수준 import 를 늘릴 수 없고, 중앙 콘솔은 server.py 를 ai-agent/console 이 sys.path 에 없는 채로 실행한다.
그래서 이 파일은 모듈 수준에서 같은 폴더의 것을 import 하지 않는다. configure() 가 부모 디렉터리(ai-agent/console)를
sys.path 에 없을 때만 더하고 aideploy 패키지를 import 한다 (패키지 안에서는 상대 import 를 쓴다).

configure() 가 하는 일과 하지 않는 일
  - 디렉터리를 만들지 않고 스레드를 띄우지 않는다.
  - AWS 를 부르지 않는다. 단, 배포 기록이 있고 그 접두사가 콘솔의 시작 접두사와 다르면 AI 연결을 그 접두사로 한 번 다시 만든다
    (그 전에, AI 연결이 없어 계정을 모를 때만 STS 에 한 번 물어 기록이 이 계정의 것인지 확인한다).
  - <state>/jobs 가 이미 있으면 작업 실행기를 만든다 (죽은 콘솔이 남긴 작업 기록을 interrupted 로 고친다).
    GET 요청이 이 일을 하지 않게 시작할 때 해 둔다. 없으면 첫 POST deploy/remove 가 만든다.
  - AI 연결이 없으면(그리고 --skip-agent 가 아니면) 다른 AI 화면의 안내 문장에 이 화면을 가리키는 문장을 붙인다.
상태 디렉터리: <--modules-config 의 두 단계 위>/ai-deploy (호스트에서는 /var/lib/dbops-unified/modules/ai-deploy).
시험은 DBOPS_AI_DEPLOY_STATE_DIR 로 바꾼다.
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

STATE_DIR_ENV = "DBOPS_AI_DEPLOY_STATE_DIR"
INSTALLER_JOBS = "installer/console/lib/jobs.py"


class _Lazy:
    """처음 쓸 때 만드는 객체. 시작할 때 AWS 클라이언트를 만들지 않으려고 쓴다."""

    def __init__(self, factory):
        self._factory, self._target, self._guard = factory, None, threading.Lock()

    def __getattr__(self, name):
        with self._guard:
            if self._target is None:
                self._target = self._factory()
        return getattr(self._target, name)


def _on_path(directory: Path) -> bool:
    target = os.path.realpath(directory)
    return any(entry and os.path.realpath(entry) == target for entry in sys.path)


def configure(*, state: dict, web_config: dict | None, modules_config, skip_agent: bool):
    """state: server.py 의 globals(). 읽는 것: SESSION, REGION, ENV_NAME, INFRA_PREFIX, MODULES, WEB, LAB, Backend, BE,
    AGENT_ERROR. 바꾸는 것은 link.Link 만 바꾼다. → aideploy.app.App"""
    package_dir = Path(__file__).resolve().parent
    console_dir = package_dir.parent
    if not _on_path(console_dir):
        sys.path.append(str(console_dir))
    from aideploy import app as app_mod, cfn as cfn_mod, discovery as discovery_mod, jobs as jobs_mod
    from aideploy import link as link_mod, model, plan, preflight, store as store_mod

    session, region, env_name = state["SESSION"], state["REGION"], state["ENV_NAME"]
    web = state.get("WEB")
    mode = "web" if web_config is not None else "local"
    release_root = console_dir.parent.parent
    state_dir = os.environ.get(STATE_DIR_ENV) or str(Path(modules_config).resolve().parent.parent / "ai-deploy")
    link = link_mod.Link(state, skip_agent=skip_agent)
    cognito = None
    if web_config is not None:
        cognito = {"user_pool_id": str(web_config.get("user_pool_id") or ""),
                   "client_id": str(web_config.get("client_id") or ""),
                   "approver_group": str(web_config.get("approver_group") or "dbops-approver")}
    ctx = {"env_name": env_name, "region": region, "console_infra_prefix": link.console_prefix, "mode": mode,
           "local_profile": os.environ.get("AWS_PROFILE") if mode == "local" else None,
           "cognito": cognito,
           "release_root": str(release_root), "state_dir": str(state_dir), "python": sys.executable,
           "central_workspace": os.environ.get("DBOPS_CENTRAL_WORKSPACE"),
           "installer_data": os.environ.get("DBOPS_INSTALLER_DATA"),
           "skip_agent": bool(skip_agent)}

    def cloudformation():
        from botocore.config import Config
        return cfn_mod.Cfn(session.client("cloudformation", region_name=region, config=Config(
            connect_timeout=5, read_timeout=20, retries={"max_attempts": 3, "mode": "standard"})))

    store = store_mod.Store(state_dir)
    cfn = _Lazy(cloudformation)
    jobs_root, lock_path = store.path("jobs_root"), store.path("lock")

    def jobs_factory():
        return jobs_mod.JobRunner(jobs_root, str(console_dir), str(release_root / INSTALLER_JOBS), lock_path)

    application = app_mod.App(
        ctx=ctx, link=link, store=store, model=model, plan=plan,
        discovery=discovery_mod.Discovery(session, region, cfn=cfn), preflight=preflight,
        probes=preflight.DefaultProbes(cfn, str(release_root)), cfn=cfn,
        modules=state.get("MODULES"), web=web, jobs_factory=jobs_factory)
    recorded = store.effective_prefix(env_name, region)
    # 이 콘솔의 배포가 다른 접두사를 쓴다: AI 연결을 그 접두사로 다시 만든다. 기록이 다른 AWS 계정의 것이면 (같은 상태
    # 디렉터리로 다른 계정에 붙은 로컬 콘솔) 그 접두사는 이 계정의 것이 아니므로 쓰지 않는다
    if recorded and recorded != link.console_prefix and not skip_agent and application.owns_record():
        link.reload(recorded)
    if os.path.isdir(jobs_root):
        application.attach_jobs(jobs_factory())
    link.add_hint()
    # 이 콘솔에 연결된 모니터링 설치가 있을 때만: 모니터링하는 DB 가 바뀌면 조사 대상 목록을 다시 올린다
    if mode == "web" and not skip_agent and ctx["central_workspace"] and os.environ.get("DBOPS_AI_TARGET_SYNC", "on") != "off":
        _start_target_sync(application)
    return application


TARGET_SYNC_SECONDS = 120


def _start_target_sync(application, interval: float = TARGET_SYNC_SECONDS) -> None:
    """모니터링하는 DB 가 바뀌면 조사 대상 목록을 다시 올리는 배경 스레드 (app.sync_targets).

    설치 마법사로 DB 를 더하거나 뺀 뒤 AI 스택을 다시 배포하지 않아도 조사 대상이 따라가게 한다.
    """
    import threading
    import time

    def loop() -> None:
        while True:
            time.sleep(interval)
            application.sync_targets()

    threading.Thread(target=loop, name="ai-target-sync", daemon=True).start()
