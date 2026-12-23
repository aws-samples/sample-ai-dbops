"""AI 스택 배포(aideploy): /api/ai-deploy/* 의 동작. 상태, 입력 초안, 미리보기, 배포·제거 작업 시작, 가져오기, 연결 새로 고침, 작업 조회.

협력 객체는 모두 __init__ 의 키워드 인자다 (entry.configure 가 실제 것을 넣고, 시험은 대역을 넣는다):
  ctx        섹션 13.2 의 dict (env_name, region, mode, state_dir, python, release_root, cognito, skip_agent …)
  link       link.Link — AI 연결을 바꾸는 유일한 곳          store      store.Store — 상태 디렉터리의 파일
  model      model 모듈 (validate_draft, resolve, default_draft, typed_secret_names, scrub)
  plan       plan 모듈 (build_plan, build_removal_plan, plan_digest, build_request, build_removal_request, adopted_record)
  discovery  discovery.Discovery (facts, network)           preflight  preflight 모듈 (run, run_removal)
  cfn        cfn.Cfn (describe 만 쓴다: 상태 화면은 스택 7개만 읽는다)
  (plan 에서는 leftovers 도 쓴다: 기록만 보고 아는, 그 배포가 남긴 버킷과 DB 계정)
  modules    module_gateway.Modules (설치 권한)             web        web_auth.WebAuth 또는 None (로컬 토큰 모드)
  jobs       jobs.JobRunner 또는 None                       jobs_factory  JobRunner 를 만드는 함수 (첫 배포·제거 때 부른다)

쓰기 규칙
  - GET 은 아무것도 쓰지 않고, 디렉터리를 만들지 않고, AI 연결을 다시 만들지 않는다. 상태는 기록과 마지막 결과 파일을
    메모리에서 합쳐 보여 준다 (Store.view_record). 합친 것은 작업 종료 콜백과 다음 POST deploy/remove/recover 가 저장한다.
  - 읽고 나서 쓰는 순서(배포, 제거, 가져오기, 연결 새로 고침, 초안 저장, 작업 종료 콜백)는 모두 self._lock 안에서 한다.
  - 작업은 한 번에 하나다: 작업 기록이 실행 중이거나 실행 잠금이 잡혀 있으면 취소를 뺀 모든 POST 가 409 job_running.
  - 서버 표준 출력에는 "[HH:MM:SS] ai-deploy <동작> by <누구> job <id>" 와 실패한 요청의 예외 종류만 남긴다.

기록과 실제가 어긋나는 세 경우
  - 다른 환경·리전·계정의 기록 (같은 상태 디렉터리로 다른 계정에 붙은 로컬 콘솔): 없는 것으로 보되 덮어쓰지 않는다 (_is_foreign).
  - 기록의 스택이 AWS 에 더는 없고 그 배포가 DB 계정이나 버킷을 남겼다 (제거가 끝났는데 종료 콜백이 기록을 옮기지 못했다,
    스택을 콘솔 밖에서 지웠다): 지난 배포로 센다 (_past). GET 은 메모리에서만 그렇게 보고, 다음 POST deploy/recover 가
    history/ 로 옮긴다. 그래야 다음 배포가 DB 에 남은 계정 이름을 다시 쓰지 않는다.
  - 기록의 스택이 없고 남긴 것도 없다 (만들기 전에 멈춘 배포): 다음 배포가 그 기록을 이어 쓴다 (_working).
"""
from __future__ import annotations

import copy
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import collectors as collectors_mod, contract, jobs as jobs_mod, policy_bundle, routes, store as store_mod, \
    targets as targets_mod
from . import model as model_mod
from .model import MAX_TOKENS, forced_amp_workspace
from .routes import Reply

DIGEST_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
VPC_RE = re.compile(r"vpc-[0-9a-f]{8,17}", re.ASCII)
OFFSET_RE = re.compile(r"[0-9]{1,12}", re.ASCII)
TITLES = {"deploy": "AI 스택 배포", "remove": "AI 스택 제거"}
CANCEL_NOTE = "취소를 요청했습니다. CloudFormation 이 이미 받은 스택 작업은 끝까지 진행되므로 상태를 다시 확인하세요."
DEPLOYABLE = ("not_deployed", "incomplete", "deployed")
REMOVABLE = ("incomplete", "deployed")
REASONS = {
    "busy": "실행 중인 작업이나 CloudFormation 작업이 끝난 뒤에 사용할 수 있습니다.",
    "external": "이 콘솔이 배포한 스택이 아니어서 여기서 바꾸거나 지울 수 없습니다.",
    "conflict": "이 콘솔이 배포하지 않은 스택이 섞여 있어 여기서 바꾸거나 지울 수 없습니다.",
    "recoverable": "이 콘솔에 배포 기록이 없습니다. 먼저 '이 콘솔로 가져오기'를 실행하세요.",
    "no_inputs": "가져온 배포에는 입력 기록이 없어 다시 실행할 수 없습니다. 제거한 뒤 새로 배포하세요.",
    "nothing": "이 콘솔이 배포한 AI 스택이 없습니다.",
    "reconnect": "AI 스택 배포가 끝난 뒤에 사용할 수 있습니다.",
    "skip_agent": "이 콘솔은 AI 연결 없이 시작했습니다 (--skip-agent).",
    "foreign": "이 콘솔의 상태 디렉터리에 다른 환경, 리전 또는 AWS 계정의 배포 기록이 있어 여기서 배포하거나 가져올 수 "
               "없습니다. 그 환경의 콘솔에서 먼저 제거하거나, 다른 상태 디렉터리로 콘솔을 시작하세요.",
}


SHAPE_TEXT = "배포 입력의 모양이 올바르지 않습니다 (모르는 항목이나 틀린 형식)."
UNSAFE_TEXT = "입력값에 배포 스크립트로 넘길 수 없는 문자나 값이 있습니다."


def _field_error(error: dict) -> dict:
    return {"field": error.get("field"), "message": error.get("message")}


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def exists(info) -> bool:
    return bool(info) and contract.status_group(info.get("status")) != "absent"


def compute_state(stacks: dict, owners: dict, running, running_kind=None) -> str:
    """섹션 4.1 의 순서. stacks: {key: StackInfo|None}, owners: contract.owners() 의 결과, running: 작업 id | "orphan" | None."""
    if running:
        if running == "orphan":
            return "busy"
        return "removing" if running_kind == contract.JOB_KINDS["remove"] else "deploying"
    present = [key for key in contract.MANAGED_KEYS if exists(stacks.get(key))]
    if not present:
        return "not_deployed"
    if any(contract.status_group(stacks[key].get("status")) == "in_progress" for key in present):
        return "busy"
    kinds = {owners[key] for key in present}
    if contract.EXTERNAL in kinds:
        return "conflict" if kinds & {contract.OWNED, contract.UNCLAIMED} else "external"
    if contract.UNCLAIMED in kinds:
        return "recoverable"
    complete = all(owners[key] == contract.OWNED and contract.status_group((stacks.get(key) or {}).get("status")) == "complete"
                   for key in contract.MANAGED_KEYS)
    return "deployed" if complete else "incomplete"


def assert_request(request: dict) -> None:
    """요청 파일을 쓰기 전에 한 번 더: 스크립트 변수는 단계별 허용 목록 안, 모든 값은 contract.VALUE_RE. 어기면 ValueError."""
    def value_ok(value) -> bool:
        return isinstance(value, str) and contract.VALUE_RE.fullmatch(value) is not None

    for step in request.get("steps") or []:
        allowed = set(contract.COMMON_STEP_ENV) | set(contract.STEP_ENV.get(step.get("id"), ()))
        if step.get("id") not in contract.STEP_ENV or step.get("script") != contract.SCRIPTS.get(step.get("id")):
            raise ValueError("step")
        for name, value in (step.get("env") or {}).items():
            if name not in allowed or not value_ok(value):
                raise ValueError("step variable")
    stack = request.get("deployer_stack") or {}
    for group in ("parameters", "tags"):
        for name, value in (stack.get(group) or {}).items():
            if not value_ok(value):
                raise ValueError("stack value")


def _databases(record) -> dict:
    """기록된 입력의 {엔진: DB 식별자}. 입력 없이 가져온 배포는 빈 dict."""
    inputs = record.get("inputs") if isinstance(record, dict) else None
    chosen = inputs.get("databases") if isinstance(inputs, dict) else None
    return chosen if isinstance(chosen, dict) else {}


def public_retained(retained, databases=None):
    """남은 리소스의 브라우저용 사본. DB 계정 행에서 엔드포인트(호스트 이름)를 빼고 DB 식별자를 적는다.

    엔드포인트는 다음 배포의 계정 이름 확인에 쓰려고 디스크에만 둔다. databases: {엔진: 식별자} — 행에 식별자가
    없을 때 (러너의 제거 결과) 그 배포의 입력에서 채운다. dict 가 아니면 None.
    """
    if not isinstance(retained, dict):
        return None
    databases = databases if isinstance(databases, dict) else {}
    rows = []
    for row in retained.get("db_users") or []:
        if not isinstance(row, dict):
            continue
        identifier = row.get("identifier") or databases.get(row.get("engine"))
        rows.append({"engine": row.get("engine"),
                     "identifier": identifier if isinstance(identifier, str) and identifier else None,
                     "users": [name for name in row.get("users") or [] if isinstance(name, str)]})
    out = {"buckets": [name for name in retained.get("buckets") or [] if isinstance(name, str) and name],
           "db_users": rows}
    if isinstance(retained.get("notes"), list):
        out["notes"] = [note for note in retained["notes"] if isinstance(note, str)]
    return out


def public_result(result: dict, databases=None) -> dict:
    """결과 파일에서 브라우저로 보내지 않는 것(역할 ARN, 스택 ARN, DB 호스트 이름)을 뺀 사본."""
    out = {key: value for key, value in result.items() if key not in ("role_arn", "activity_policy_bundle")}
    steps = []
    for step in result.get("steps") or []:
        step = dict(step) if isinstance(step, dict) else {}
        stack = step.get("stack")
        if isinstance(stack, dict):
            step["stack"] = {"name": stack.get("name"), "status": stack.get("status")}
        steps.append(step)
    out["steps"] = steps
    if "retained" in out:
        out["retained"] = public_retained(out["retained"], databases)
    return out


def job_view(job: dict) -> dict:
    """작업 기록에서 argv, pgid, 경로를 뺀 것."""
    meta = job.get("meta") if isinstance(job.get("meta"), dict) else {}
    return {"id": job.get("id"), "kind": job.get("kind"), "title": job.get("title"), "status": job.get("status"),
            "step": job.get("step"), "started": job.get("started"), "ended": job.get("ended"),
            "exit_code": job.get("exit_code"), "by": meta.get("by")}


def job_brief(job: dict) -> dict:
    return {key: job.get(key) for key in ("id", "kind", "status", "step", "started", "ended")}


class App:
    def __init__(self, *, ctx: dict, link, store, model, plan, discovery, preflight, cfn, modules, web=None,
                 jobs=None, jobs_factory=None, probes=None, lock_held=jobs_mod.lock_held, clock=time.time,
                 log=None, stacks_ttl: float = 2.0):
        self.ctx, self.link, self.store = ctx, link, store
        self.model, self.plan, self.discovery, self.preflight, self.cfn = model, plan, discovery, preflight, cfn
        self.modules, self.web, self.probes = modules, web, probes
        self.env, self.region = ctx["env_name"], ctx["region"]
        # 웹 모드로 시작했으면 세션 claims 없이는 설치 권한을 주지 않는다
        self.web_mode = web is not None or ctx.get("mode") == "web"
        self._jobs, self._jobs_factory, self._lock_held = jobs, jobs_factory, lock_held
        self._clock = clock
        self._log = log
        self._lock = threading.RLock()          # 읽고 나서 쓰는 모든 순서
        self._account = None                    # 응답에서 지울 계정 ID (알게 되면 기억한다)
        self._caller = None                     # 이 콘솔의 자격 증명이 속한 계정 (기록이 이 계정의 것인지 가릴 때 쓴다)
        self._stacks_ttl, self._stacks_cache = stacks_ttl, None
        self._monitoring_cache = None           # (시각, 모니터링 대상 요약) — _monitoring
        self._published_digest = None           # 마지막으로 올린 조사 대상 목록의 지문 — sync_targets
        self._read_collectors = collectors_mod.read      # 자동 발견 수집기 읽기 (시험은 대역을 넣는다)
        self._collectors_good = None            # 마지막으로 읽은 자동 발견 수집기 — 클러스터에 잠깐 못 물어봤을 때 쓴다
        self._collectors_cache = None           # (시각, collectors.read 의 결과)
        self._secret_arns = {}                  # 시크릿 이름 → (시각, ARN 또는 None) — _secret_arn
        self._facts_stale = False               # 작업이 시작됐거나 끝났다: 다음 조회는 5초짜리 결과를 쓰지 않고 다시 읽는다

    # ───────────────────────────── server.py 가 부르는 둘 ─────────────────────────────

    def handle_get(self, handler, path: str) -> None:
        routes.dispatch(self, handler, "GET", path)

    def handle_post(self, handler, path: str) -> None:
        routes.dispatch(self, handler, "POST", path)

    # ───────────────────────────── 공통 ─────────────────────────────

    def log(self, line: str) -> None:
        line = routes.scrub_arn_accounts(line)
        if self._log is not None:
            return self._log(line)
        print(line, flush=True)

    def _log_action(self, action: str, who: str, job_id: str | None) -> None:
        self.log(f"[{datetime.now():%H:%M:%S}] ai-deploy {action} by {who} job {job_id or '-'}")

    def _now(self) -> str:
        return iso(self._clock())

    def _caller_account(self):
        """이 콘솔의 자격 증명이 속한 계정. 연결된 AI 백엔드가 알고 있으면 그것, 아니면 STS 에 한 번 묻고 기억한다."""
        if self._caller:
            return self._caller
        me = getattr(self.link.backend(), "me", None)
        found = me.get("Account") if isinstance(me, dict) else None
        if not found:
            found = (self.discovery.identity() or {}).get("account_id")
        if isinstance(found, str) and found:
            self._caller = self._account = found
        return self._caller

    def _account_id(self):
        if self._caller or self._account:
            return self._caller or self._account
        found = None
        me = getattr(self.link.backend(), "me", None)
        if isinstance(me, dict):
            found = me.get("Account")
        if not found:
            for item in [self.store.load_record(), *reversed(self.store.history())]:
                if isinstance(item, dict) and item.get("account_id"):
                    found = item["account_id"]
                    break
        if isinstance(found, str) and found:
            self._account = found
        return self._account

    def scrub(self, body):
        """모든 응답이 지나간다: ARN 안의 계정 ID 자리, 그리고 알고 있는 계정 ID 를 지운다."""
        body = routes.scrub_arn_accounts(body)
        account = self._account_id()
        return self.model.scrub(body, account) if account else body

    def who(self, handler, facts: dict | None = None) -> str:
        """기록에 남길 사람. 웹: 로그인 사용자, 로컬: 자격 증명 ARN (server.Handler._who 는 BE 가 없으면 죽는다)."""
        if self.web is not None:
            claims = routes.session_claims(handler)
            return str(self.web.who(claims)) if claims is not None else "unknown"
        arn = ((facts or {}).get("identity") or {}).get("arn")
        if not arn:
            me = getattr(self.link.backend(), "me", None)
            arn = me.get("Arn") if isinstance(me, dict) else None
        return str(arn) if arn else "local-console"

    # ── 작업 실행기 ──

    def attach_jobs(self, jobs) -> None:
        self._jobs = jobs

    def _ensure_jobs(self):
        if self._jobs is None:
            self._jobs = self._jobs_factory()      # <state>/jobs 를 만든다: POST deploy/remove 에서만 부른다
        return self._jobs

    def _running(self):
        """실행 중인 작업 id, 잠금만 잡혀 있으면 "orphan", 없으면 None. 아무것도 만들지 않는다."""
        if self._jobs is not None:
            return self._jobs.running()
        return "orphan" if self._lock_held(self.store.path("lock")) else None

    def _running_kind(self, running):
        if not running or running == "orphan" or self._jobs is None:
            return None
        return (self._jobs.get(running) or {}).get("kind")

    def _require_idle(self) -> None:
        if self._running():
            raise Reply("job_running")

    # ── 기록 ──

    def _is_foreign(self, record) -> bool:
        """이 기록이 다른 환경·리전·AWS 계정의 것인지. 환경 이름·리전이 적혀 있지 않은 파일은 기록이 아니다 (False).

        같은 상태 디렉터리로 환경 이름을 바꿔 시작했거나 다른 계정의 프로필로 시작한 로컬 콘솔에서 생긴다. 그런 기록은
        읽을 때는 없는 것으로 보지만 (_view) 덮어쓰지 않는다: 그 환경의 스택이 그 콘솔 것이라는 근거(스택 id, 토큰)와
        입력이 그 파일에만 있다. 계정이 적히지 않은 기록은 환경·리전만 본다.
        """
        if not isinstance(record, dict):
            return False
        env, region = record.get("env_name"), record.get("region")
        if not (isinstance(env, str) and env and isinstance(region, str) and region):
            return False
        if env != self.env or region != self.region:
            return True
        account = record.get("account_id")
        return isinstance(account, str) and bool(account) and account != self._caller_account()

    def owns_record(self) -> bool:
        """시작할 때 한 번 (entry.configure): 상태 디렉터리의 기록이 이 콘솔의 환경·리전·계정 것인지.

        기록의 접두사를 AI 연결에 적용하기 전에 본다. 계정을 확인하지 못하면 False (적용하지 않는다).
        """
        try:
            record = self.store.load_record()
            return isinstance(record, dict) and record.get("env_name") == self.env \
                and record.get("region") == self.region and not self._is_foreign(record)
        except Exception:      # noqa: BLE001 — 시작을 막지 않는다. "AI 연결 새로 고침" 이 다시 확인한다
            return False

    def _view(self, running="unset"):
        """배포 기록을 마지막 결과와 합친 것 (메모리에서만). 다른 환경·리전·계정의 기록은 없는 것으로 본다."""
        record = self.store.view_record()
        if not isinstance(record, dict):
            return None
        if record.get("env_name") != self.env or record.get("region") != self.region or self._is_foreign(record):
            return None
        if record.get("phase") in ("deploying", "removing"):
            if running == "unset":
                running = self._running()
            if not running:
                record["phase"] = "failed"        # 작업이 끝을 기록하지 못하고 죽었다 (콘솔 정지 등)
        return record

    def _foreign_record(self) -> bool:
        """상태 디렉터리의 배포 기록이 다른 환경·리전·계정의 것인지 (_is_foreign)."""
        return self._is_foreign(self.store.load_record())

    @staticmethod
    def _gone(record, stacks: dict) -> bool:
        """기록이 가리키는 배포의 스택이 AWS 에 더는 없는지: 관리 대상 스택이 하나도 없거나, 있는 스택이 모두 기록과
        다른 id 다 (같은 이름으로 다시 만든 다른 스택). 기록에 id 가 없는 스택이 있으면 그 기록의 것으로 본다."""
        ids = record.get("stack_ids") if isinstance(record.get("stack_ids"), dict) else {}
        for key in contract.MANAGED_KEYS:
            live = stacks.get(key)
            if exists(live) and ids.get(key) in (None, live.get("stack_id")):
                return False
        return True

    def _past(self, record, stacks: dict, running=None):
        """→ (지금 배포의 기록 또는 None, 지난 배포 목록).

        기록의 스택이 AWS 에 더는 없고 그 배포가 DB 계정이나 버킷을 남겼으면, 그 기록을 지난 배포로 센다: 제거가 끝났는데
        종료 콜백이 기록을 history/ 로 옮기지 못했거나 (콘솔 정지, 종료 직전의 취소) 스택을 콘솔 밖에서 지운 경우다.
        이렇게 세지 않으면 다음 배포의 기본 계정 이름과 "남은 계정 이름" 확인이 그 계정을 모른다 (고정된 부트스트랩은
        남아 있는 계정의 비밀번호를 바꾸지 않고 실패한다). 여기서는 아무것도 쓰지 않는다: 파일로 옮기는 것은 _store_merged 다.
        작업이 도는 동안에는 그대로 둔다 (마지막 스택이 지워진 뒤 콜백이 돌기 전의 짧은 틈).
        """
        history = self.store.history()
        if record is None or running or not self._gone(record, stacks):
            return record, history
        left = self.plan.leftovers(record)
        if "bootstrap" not in (record.get("started") or []) and not left["buckets"] and not left["db_users"]:
            return record, history          # 남긴 것이 없다 (만들기 전에 멈춘 배포): 다음 배포가 이어 쓴다 (_working)
        return None, [*history, {**record, "retained": left}]

    def _store_merged(self):
        """POST deploy/remove/recover 의 첫 단계: 마지막 결과를 합친 기록을 저장한다. → 지금 배포의 기록 또는 None.

        기록의 배포가 AWS 에 더는 없고 남긴 것이 있으면 (_past) 그 기록을 history/ 로 옮긴다.
        """
        record = self._view(running=None)
        if record is None:
            if self._foreign_record():
                raise Reply("state_conflict", REASONS["foreign"])
            return None
        current, _ = self._past(record, self._stacks(refresh=True))
        if current is None:
            self.store.archive_record({**record, "removed": {"at": self._now(), "by": None, "found": "stacks_absent"},
                                       "retained": self.plan.leftovers(record)})
            self._facts_stale = True
            return None
        self.store.save_record(record)
        return record

    @staticmethod
    def _working(record, stacks: dict):
        """계획에 쓰는 기록. 관리 대상 스택이 하나도 없으면 기록의 스택 id 는 모두 지난 것이므로 비운다
        (그대로 두면 새로 만든 스택이 '다른 id' 로 보인다). 입력 없이 가져온 기록은 스택이 없으면 끝난 것으로 본다."""
        if record is None or any(exists(stacks.get(key)) for key in contract.MANAGED_KEYS):
            return record
        if record.get("inputs") is None:
            return None
        record = copy.deepcopy(record)
        record.update(stack_ids={key: None for key in contract.MANAGED_KEYS}, started=[], role_arn=None)
        return record

    # ── AWS 읽기 ──

    def _facts(self, prefix, *, typed=(), refresh: bool = False) -> dict:
        if self._facts_stale:
            # 작업이 스택을 만들거나 지웠다. 조회 결과를 5초 동안 다시 쓰면 마법사가 바로 뒤에 "스택 없음" 을 본다
            # (접두사 잠금, 바꿀 수 없는 항목). AWS 를 부르는 것은 원래 이 요청이 부르던 조회 그대로다
            self._facts_stale, refresh = False, True
        facts = self.discovery.facts(self.env, prefix or None, typed_secret_names=tuple(typed), refresh=refresh)
        account = (facts.get("identity") or {}).get("account_id")
        if account:
            self._caller = self._account = str(account)
        facts["monitoring"] = self._monitoring(facts, refresh=refresh)
        return facts

    def _monitoring(self, facts: dict, *, refresh: bool = False) -> dict:
        """이 콘솔이 모니터링하는 DB → AI 조사 대상 (targets.py). 예외를 내지 않는다.

        → {"status": "ok" | "absent" | "unreadable", "reason", "usable", "summary", "vpc_id", "subnet_ids",
           "extra_secret_arns", "doc"}. doc (대상 목록 파일의 내용: 주소와 시크릿 ARN 이 들어 있다) 은 브라우저로
        보내지 않는다. 30초 동안 기억한다 (마법사가 초안 · 인벤토리 · 계획을 잇달아 묻는다).
        """
        now = self._clock()
        cached = self._monitoring_cache
        if cached and not refresh and 0 <= now - cached[0] < 30:
            return cached[1]
        out = {"status": "absent", "reason": None, "usable": False, "summary": {"targets": [], "excluded": [], "digest": None},
               "vpc_id": None, "subnet_ids": [], "extra_secret_arns": [], "doc": None,
               "collectors": {"status": "absent", "reason": None, "count": 0}}
        try:
            installation = targets_mod.read_installation(self.ctx.get("central_workspace"))
            out.update(status=installation["status"], reason=installation["reason"])
            account = str((facts.get("identity") or {}).get("account_id") or "")
            inventory, collectors = None, []
            if installation["status"] == "ok" and account:
                # 자동 발견으로 붙은 DB: 설정 파일에는 없고 클러스터의 수집기 라벨에 있다
                found = self._collectors(facts)
                if found["rows"]:
                    inventory = self.discovery.target_inventory()
                    collectors = self._with_secrets(found["rows"], inventory, installation.get("secret_name_pattern"),
                                                    account)
                out["collectors"] = {"status": found["status"], "reason": found["reason"], "count": len(collectors)}
            if installation["status"] == "ok" and (installation["rows"] or installation["unsupported"] or collectors) and account:
                inventory = inventory if inventory is not None else self.discovery.target_inventory()
                arguments = dict(env_name=self.env, account_id=account, region=self.region, installation=installation,
                                 inventory=inventory, collectors=collectors)
                vpc_id = targets_mod.lambda_vpc(targets_mod.build(**arguments)["doc"])
                result = targets_mod.build(lambda_vpc=vpc_id, **arguments)
                # 기본 서브넷: 대상 DB 의 보안 그룹이 이미 받아 주는 것을 먼저 (실습 콘솔에서 id 순으로 골랐더니 P10 이 막았다)
                subnets = targets_mod.default_subnets(result["doc"], vpc_id, facts.get("subnets"), facts.get("security_groups"),
                                                      model_mod.admits)
                out.update(usable=bool(result["doc"]["targets"]), summary=targets_mod.summary(result), vpc_id=vpc_id,
                           subnet_ids=subnets, extra_secret_arns=targets_mod.unconventional_secrets(result["doc"]),
                           doc=result["doc"])
                if not out["usable"]:
                    out["reason"] = "모니터링하는 DB 가운데 AI 가 조사할 수 있는 것이 없습니다."
            elif installation["status"] == "ok" and account:
                # 설정은 읽었는데 등록한 DB 가 없다: 빈 목록이 사실이다 (전에 올린 목록을 그대로 두면 안 된다)
                empty = targets_mod.build(env_name=self.env, account_id=account, region=self.region,
                                          installation=installation, inventory={})
                out.update(summary=targets_mod.summary(empty), doc=empty["doc"],
                           reason=installation["reason"] or "모니터링 설치 설정에 등록한 DB 가 없습니다.")
        except Exception as error:          # AWS 오류 문장에는 ARN 이 들어 있다: 종류만 남긴다
            out.update(status="unreadable", usable=False,
                       reason=f"모니터링하는 DB 를 확인하지 못했습니다 ({type(error).__name__}). 잠시 뒤에 다시 시도하세요.")
        self._monitoring_cache = (now, out)
        return out

    def _collectors(self, facts: dict) -> dict:
        """이 콘솔이 설치한 클러스터의 자동 발견 수집기 (collectors.read). 잠깐 읽지 못하면 마지막으로 읽은 것을 쓴다:
        클러스터에 한 번 못 물어봤다고 조사 대상에서 빼면, 다음에 읽힐 때까지 그 DB 를 조사하지 못한다."""
        now = self._clock()
        cached = self._collectors_cache
        # 읽지 못한 결과는 3분 기억한다: 닿지 않는 클러스터를 화면을 열 때마다 15초씩 기다리지 않게
        if cached and 0 <= now - cached[0] < (180 if cached[1]["status"] == "unreadable" else 20):
            found = cached[1]
        else:
            found = self._read_collectors(str(facts.get("own_cluster") or ""), self.ctx.get("installer_data"), self.region)
            self._collectors_cache = (now, found)
        if found["status"] == "ok":
            self._collectors_good = list(found["rows"])
        elif found["status"] == "unreadable" and self._collectors_good is not None:
            found = {**found, "rows": list(self._collectors_good)}
        return found

    def _secret_arn(self, name: str) -> str | None:
        """시크릿 이름 → ARN (값은 읽지 않는다). 10분 기억한다: 수집기마다, 갱신 때마다 묻지 않게."""
        now = self._clock()
        cached = self._secret_arns.get(name)
        if cached and 0 <= now - cached[0] < 600:
            return cached[1]
        arn = self.discovery.secret_arn(name)
        self._secret_arns[name] = (now, arn)
        return arn

    def _with_secrets(self, rows: list, inventory: dict, pattern, account: str) -> list:
        """수집기마다 모니터링 계정 시크릿의 ARN 을 붙인다 (자동 발견과 같은 이름 규칙: 인스턴스 것, 없으면 클러스터 것).
        DB 에 직접 접속하지 않는 엔진과 다른 계정 · 리전의 수집기는 찾지 않는다."""
        cluster_of = {i["identifier"]: i["cluster"] for i in inventory.get("instances") or [] if i.get("cluster")}
        out = []
        for row in rows:
            arn = None
            local = (not row.get("account_id") or row["account_id"] == account) and \
                (not row.get("region") or row["region"] == self.region)
            if local and targets_mod.COLLECTOR_ENGINE.get(row["engine"]) in ("mysql", "postgresql"):
                for name in collectors_mod.secret_names(row, cluster_of, pattern):
                    arn = self._secret_arn(name)
                    if arn:
                        break
            out.append({**row, "secret_arn": arn})
        return out

    def sync_targets(self) -> dict:
        """모니터링하는 DB 가 바뀌었으면 조사 대상 목록 파일을 다시 올린다. 예외를 내지 않는다.

        배포가 "모니터링하는 DB 를 조사" 하는 방식이고, 기반 스택(버킷)이 있고, 실행 중인 작업이 없을 때만 한다
        (배포 작업은 스스로 올린다). 설정을 읽지 못했을 때는 올리지 않는다: 전에 올린 목록이 남는다.
        → {"synced", "reason", "targets"}
        """
        def skipped(reason: str) -> dict:
            return {"synced": False, "reason": reason, "targets": None}

        with self._lock:
            try:
                running = self._running()
                if running:
                    return skipped("job_running")
                stacks = self._stacks()
                record, _ = self._past(self._view(running), stacks, running)
                inputs = (record or {}).get("inputs") or {}
                if inputs.get("target_source") != contract.TARGET_SOURCE_MONITORING:
                    return skipped("not_monitoring")
                bootstrap = stacks.get("bootstrap")
                bucket = ((bootstrap or {}).get("outputs") or {}).get("ArtifactsBucket")
                if not exists(bootstrap) or not bucket:
                    return skipped("no_bucket")
                found = self._facts(record.get("infra_prefix"))["monitoring"]
                if found["status"] != "ok" or not isinstance(found.get("doc"), dict):
                    return skipped("unreadable")
                digest = found["summary"]["digest"]
                if digest == self._published_digest:
                    return skipped("unchanged")
                targets_mod.publish(self.discovery.session.client("s3", region_name=self.region), bucket, found["doc"])
                self._published_digest = digest
                return {"synced": True, "reason": None, "targets": len(found["doc"]["targets"])}
            except Exception as error:      # noqa: BLE001 — 주기적으로 도는 일이다. 종류만 남긴다
                return skipped(type(error).__name__)

    def _stacks(self, refresh: bool = False) -> dict:
        """스택 7개의 지금 상태 (DescribeStacks). 상태 화면이 2초마다 묻기 때문에 잠깐 기억한다 (메모리에만)."""
        cached = self._stacks_cache
        now = self._clock()
        if not refresh and cached and 0 <= now - cached[0] < self._stacks_ttl:
            return cached[1]
        stacks = {key: self.cfn.describe(contract.stack_name(self.env, key))
                  for key in (*contract.MANAGED_KEYS, contract.APPSIGNALS_KEY)}
        self._stacks_cache = (now, stacks)
        return stacks

    def _state(self, stacks: dict, record, running) -> str:
        owners = contract.owners(stacks, self.env, record)
        return compute_state(stacks, owners, running, self._running_kind(running))

    # ───────────────────────────── GET status ─────────────────────────────

    def get_status(self, req):
        return 200, self._status(req.can_install)

    def _status(self, can: bool, refresh: bool = False) -> dict:
        running = self._running()
        stacks = self._stacks(refresh)
        record, history = self._past(self._view(running), stacks, running)
        owners = contract.owners(stacks, self.env, record)
        state = compute_state(stacks, owners, running, self._running_kind(running))
        prefix = (record or {}).get("infra_prefix") or self.link.console_prefix
        rows = []
        for key in contract.MANAGED_KEYS:
            info = stacks.get(key)
            row = {"key": key, "name": contract.stack_name(self.env, key)}
            if exists(info):
                row.update(exists=True, status=info.get("status"), ownership=owners[key],
                           updated=info.get("updated") or info.get("created"))
            else:
                row.update(exists=False, ownership=contract.ABSENT)
            rows.append(row)
        # 서비스 조사 도구 스택: 배포 마법사의 "서비스 조사" 로 이 콘솔이 만든 것(managed)만 이 화면이 바꾸거나 지운다.
        # 다른 방법(워크스테이션)으로 만든 같은 이름의 스택은 보여 주기만 한다
        extra = stacks.get(contract.APPSIGNALS_KEY)
        row = {"key": contract.APPSIGNALS_KEY, "name": contract.stack_name(self.env, contract.APPSIGNALS_KEY)}
        owner = contract.optional_owner(stacks, self.env, record)
        if exists(extra):
            row.update(exists=True, status=extra.get("status"), ownership=owner,
                       updated=extra.get("updated") or extra.get("created"))
        else:
            row.update(exists=False, ownership=contract.ABSENT)
        row["managed"] = owner == contract.OWNED
        rows.append(row)
        deployment = None
        if record is not None:
            created = record.get("created") or {}
            deployment = {"id": record.get("deployment_id"), "generation": record.get("generation"),
                          "infra_mode": record.get("infra_mode"), "phase": record.get("phase"),
                          "recovered": bool(record.get("recovered")), "has_inputs": record.get("inputs") is not None,
                          "created_at": created.get("at"),
                          # 이 배포가 쓰는 엔진 (기록의 입력, 없으면 bootstrap 스택의 Enable* 파라미터). 배포 뒤에는 바꿀 수 없다
                          "engines": list(self.plan.record_engines({"stacks": stacks}, record))}
            if can:
                deployment["created_by"] = created.get("by")
        return {"enabled": True, "can_deploy": can, "mode": "web" if self.web_mode else "local",
                "env_name": self.env, "region": self.region,
                "console_infra_prefix": self.link.console_prefix, "infra_prefix": prefix,
                "prefix_differs": prefix != self.link.console_prefix,
                "state": state, "stacks": rows, "deployment": deployment,
                "activity_policy_bundle": policy_bundle.bundle_status(
                    self.ctx["central_workspace"], self.ctx["state_dir"], stacks.get("executor"), record,
                    owners.get("executor") == contract.OWNED and state == "deployed", active=bool(running))
                if self.ctx.get("central_workspace") else
                {"status": "unavailable", "sha256": None, "deployed_at": None},
                "job": self._job_status(running),
                "connection": self.link.connection(),
                "actions": self._actions(state, record, stacks, can),
                # 남은 리소스(버킷 이름, DB 계정 이름)는 설치 권한이 있는 사용자에게만 보낸다
                "retained": self._retained(record, stacks, history) if can else None}

    def _job_status(self, running) -> dict:
        current = last = None
        if self._jobs is not None:
            for job in self._jobs.list():
                if running and job.get("id") == running:
                    current = job_brief(job)
                elif last is None:
                    last = job_brief(job)
                    request_id = (job.get("meta") or {}).get("request_id")
                    result = self._result(request_id)
                    # 결과 파일이 running 인데 작업도 잠금도 없으면 끝을 기록하지 못하고 죽은 것이다
                    if not running and result and result.get("status") == "running":
                        last["status"] = "interrupted"
        return {"current": current, "orphan": running == "orphan", "last": last}

    def _result(self, request_id):
        if not isinstance(request_id, str) or not contract.REQUEST_ID_RE.fullmatch(request_id):
            return None
        result = self.store.read_result(request_id)
        return result if isinstance(result, dict) else None

    def _actions(self, state: str, record, stacks: dict, can: bool) -> dict:
        out = {"deploy": False, "remove": False, "reconnect": False, "recover": False, "reasons": {}}
        if not can:
            return out
        blocked = REASONS["busy"] if state in ("busy", "deploying", "removing") else REASONS.get(state)
        adopted = record is not None and record.get("inputs") is None and state != "not_deployed"
        if state in DEPLOYABLE and not adopted:
            out["deploy"] = True
        else:
            out["reasons"]["deploy"] = REASONS["no_inputs"] if state in DEPLOYABLE else blocked
        if record is not None and state in REMOVABLE:
            out["remove"] = True
        else:
            out["reasons"]["remove"] = blocked or REASONS["nothing"]
        ready = all(contract.status_group((stacks.get(key) or {}).get("status")) == "complete"
                    for key in contract.STACK_KEYS)
        if self.link.skip_agent:
            out["reasons"]["reconnect"] = REASONS["skip_agent"]
        elif record is not None and state in REMOVABLE and ready:
            out["reconnect"] = True
        else:
            out["reasons"]["reconnect"] = blocked or REASONS["reconnect"]
        out["recover"] = state == "recoverable"
        if record is None and self._foreign_record():      # 다른 환경의 기록을 덮어쓰게 되는 두 동작은 막는다
            for name in ("deploy", "recover"):
                out[name] = False
                out["reasons"][name] = REASONS["foreign"]
        return out

    def _retained(self, record, stacks: dict, history: list):
        """이전 제거·롤백이 남긴 버킷과 DB 계정 (지난 배포들과 지금 기록에서). 브라우저용 사본이다. 없으면 None."""
        buckets, users = [], []

        def add(kept, databases) -> None:
            kept = public_retained(kept, databases)
            if kept is None:
                return
            buckets.extend(name for name in kept["buckets"] if name not in buckets)
            users.extend(row for row in kept["db_users"] if row not in users)

        for item in history:
            if isinstance(item, dict):
                add(item.get("retained"), _databases(item))
        # 지금 기록: 롤백이 남긴 버킷. 끝나지 않은 제거가 적어 둔 것은 bootstrap 스택이 이미 지워졌을 때만 "남은 것" 이다
        # (제거 작업은 첫 단계에서 "남을 것" 을 적는다. 스택이 아직 있으면 그 버킷과 계정은 쓰이는 중이다)
        left = (record or {}).get("retained") if not exists(stacks.get("bootstrap")) else None
        add(store_mod.merge_retained(None, left, (record or {}).get("retained_buckets") or ()), _databases(record))
        return {"buckets": buckets, "db_users": users} if buckets or users else None

    # ───────────────────────────── 초안 · 미리보기 ─────────────────────────────

    def _validate(self, raw):
        """→ (모양을 갖춘 초안, 항목 오류 [{field, message}]). 모양이 틀리면(모르는 키, 다른 타입, 불리언이 아닌 플래그) bad_request.

        model 은 모양 오류를 예외(errors 속성이 있는 ValueError: model.DraftShapeError)로 알린다.
        """
        try:
            draft, errors = self.model.validate_draft(raw, self.ctx)
        except (ValueError, TypeError) as error:
            found = getattr(error, "errors", None)
            extra = {"errors": [_field_error(item) for item in found if isinstance(item, dict)]} \
                if isinstance(found, list) else None
            raise Reply("bad_request", SHAPE_TEXT, extra) from None
        return draft, [_field_error(error) for error in errors or [] if isinstance(error, dict)]

    def _stored_draft(self, record):
        """저장된 초안, 없으면 지금 배포의 기록된 입력. 모양이 깨진 것은 없는 것으로 본다."""
        inputs = record.get("inputs") if record is not None else None
        for raw in (self.store.load_draft(), inputs):
            if not isinstance(raw, dict):
                continue
            raw = {key: value for key, value in raw.items() if key != "resolved"}
            try:
                self._validate(raw)
            except Reply:
                continue
            return raw
        return None

    def _resolve(self, raw, view, *, refresh: bool):
        """초안 → (검증한 초안, inputs 또는 None, facts, 오류 목록, 지금 배포의 기록, 지난 배포 목록).

        view: 마지막 결과와 합친 기록 (_view). 지난 배포로 셀 기록인지는 여기서 스택을 보고 가린다 (_past).
        모양이 틀리면 bad_request.
        """
        draft, errors = self._validate(raw)
        prefix = draft.get("infra_prefix") if isinstance(draft.get("infra_prefix"), str) else None
        prefix = prefix or (view or {}).get("infra_prefix")
        facts = self._facts(prefix, refresh=refresh)
        typed = tuple(self.model.typed_secret_names(draft, facts) or ())
        if typed:
            facts = self._facts(prefix, typed=typed)
        record, history = self._past(view, facts["stacks"], self._running())
        try:
            inputs, more = self.model.resolve(draft, facts, self.ctx, self._working(record, facts["stacks"]), history)
            wanted = ((inputs or {}).get("resolved") or {}).get("infra_prefix")
            if wanted and wanted != prefix:       # 접두사에 걸리는 대상 목록은 계산된 접두사로 다시 읽는다
                facts = self._facts(wanted, typed=typed)
                inputs, more = self.model.resolve(draft, facts, self.ctx, self._working(record, facts["stacks"]), history)
        except ValueError:
            # 항목 오류는 없는데 스크립트로 넘길 값이 허용 모양을 벗어났다 (기록이나 요청 파일을 쓰기 전이다)
            inputs, more = None, [{"field": None, "message": UNSAFE_TEXT}]
        except (TypeError, KeyError):
            if not errors:
                raise
            inputs, more = None, []               # 항목 오류가 있는 초안은 풀지 못할 수 있다: 오류만 보여 준다
        for error in more or []:
            error = _field_error(error)
            if error not in errors:
                errors.append(error)
        return draft, inputs, facts, errors, record, history

    @staticmethod
    def _derived(inputs, facts: dict) -> dict:
        resolved = (inputs or {}).get("resolved") or {}
        prefix = resolved.get("infra_prefix") or ""
        forced = resolved.get("amp_forced")
        if not isinstance(forced, bool):          # 콘솔은 지표 미러(하나일 때), 없으면 별칭이 접두사로 시작하는 워크스페이스를 쓴다 (섹션 2.7)
            forced = bool(forced_amp_workspace(facts, prefix))
        return {"infra_mode": resolved.get("infra_mode"), "infra_prefix": resolved.get("infra_prefix"),
                "prefix_locked": bool(resolved.get("prefix_locked")),
                "target_source_locked": bool(resolved.get("target_source_locked")),
                "existing_prefixes": list(resolved.get("existing_prefixes") or []),
                "harness_name": resolved.get("harness_name"),
                "immutable": list(resolved.get("immutable") or []), "amp_forced": forced,
                # 서비스 조사 옵션이 이번 배포에서 하는 일: None | "deploy" | "remove"
                "app_services_mode": (resolved.get("app_services") or {}).get("mode"),
                # Lambda 가 쓸 서브넷: 기존 Export 방식에서는 Export 의 값이다 (마법사가 읽기 전용 목록으로 보여 준다)
                "subnet_ids": [item for item in resolved.get("subnet_ids") or [] if isinstance(item, str)]}

    def _draft_reply(self, raw, view) -> dict:
        draft, inputs, facts, errors, _, _ = self._resolve(raw, view, refresh=False)
        return {"draft": draft, "derived": self._derived(inputs, facts), "errors": errors}

    @staticmethod
    def _has_value(draft: dict, field) -> bool:
        """초안의 이 경로에 값이 들어 있는지. 어느 입력에도 묶이지 않은 오류(field 없음)와 모르는 경로는 True."""
        if not isinstance(field, str) or not field:
            return True
        value = draft
        for key in field.split("."):
            if not isinstance(value, dict) or key not in value:
                return True
            value = value[key]

        def filled(item) -> bool:
            if isinstance(item, dict):
                return any(filled(inner) for inner in item.values())
            if isinstance(item, (str, list)):
                return len(item) > 0
            return item is not None
        return filled(value)

    def get_draft(self, req):
        view = self._view()
        raw = self._stored_draft(view)
        fresh = raw is None
        if fresh:
            facts = self._facts((view or {}).get("infra_prefix"))
            _, history = self._past(view, facts["stacks"], self._running())
            raw = self.model.default_draft(self.ctx, facts, history)
        reply = self._draft_reply(raw, view)
        if fresh:
            # 처음 여는 마법사: 아직 아무것도 넣지 않은 입력의 "고르세요" 오류는 첫 저장 전까지 보내지 않는다
            # (손대지 않은 칸이 빨갛게 보이지 않게). 값이 있는 입력의 오류와 저장한 초안의 오류는 그대로 보낸다
            reply["errors"] = [error for error in reply["errors"] if self._has_value(reply["draft"], error.get("field"))]
        return 200, reply

    def post_draft(self, req):
        routes.only_keys(req.body, ("draft",))
        if not isinstance(req.body.get("draft"), dict):
            raise Reply("bad_request")
        with self._lock:
            self._require_idle()
            draft, _ = self._validate(req.body["draft"])
            self.store.save_draft(draft)          # 항목 오류가 있어도 저장한다 (마법사가 오류를 보여 준다)
            view = self._view(running=None)
        return 200, self._draft_reply(draft, view)

    def get_inventory(self, req):
        view = self._view()
        stored = self._stored_draft(view)
        facts = self._facts((stored or {}).get("infra_prefix") or (view or {}).get("infra_prefix"))
        _, history = self._past(view, facts["stacks"], self._running())
        databases = facts.get("databases") or {}
        defaults = self.model.default_draft(self.ctx, facts, history)
        raw = stored or defaults
        chosen = dict(raw.get("databases") or {}) if isinstance(raw.get("databases"), dict) else {}
        # 쓰는 엔진: 마법사가 지금 화면의 선택을 ?engines=postgresql,mysql 로 보낸다. 없으면 저장된 초안(또는 기본값)의 것
        engines = contract.enabled_engines(raw)
        listed = req.one("engines")
        if listed is not None:
            names = [name for name in listed.split(",") if name]
            if len(set(names)) != len(names) or any(name not in contract.ENGINES for name in names):
                raise Reply("bad_request", "엔진 목록이 올바르지 않습니다.")
            engines = tuple(engine for engine in contract.ENGINES if engine in names)
        for engine in contract.ENGINES:
            value = req.one(engine)
            if value is None:
                continue
            if value not in [item.get("identifier") for item in databases.get(engine) or []]:
                raise Reply("bad_request", "목록에 없는 DB 입니다.")
            chosen[engine] = value
        chosen = {engine: value for engine, value in chosen.items() if engine in engines}
        # 쓰는 엔진만 들어 있다 (쓰지 않는 엔진은 접두사·서브넷 제안에 끼지 않는다)
        selected = {engine: next((item for item in databases.get(engine) or []
                                  if item.get("identifier") == chosen.get(engine)), None)
                    for engine in engines}
        candidates = {engine: [] for engine in contract.ENGINES}
        for secret in facts.get("secrets") or []:
            if secret.get("source") == "typed":
                continue
            for engine in contract.ENGINES:
                if secret.get("engine") not in (None, engine):
                    continue
                if secret.get("source") == "rds-managed":
                    managed = (selected.get(engine) or {}).get("managed_master_secret")
                    if not managed or managed not in (secret.get("name"), secret.get("arn")):
                        continue      # RDS 가 관리하는 시크릿은 고른 DB 의 것만 보여 준다
                candidates[engine].append({"name": secret.get("name"), "source": secret.get("source"),
                                           "kms": secret.get("kms")})
        cognito = self.ctx.get("cognito") or None
        # 고른 DB 로 쓸 수 있는 접두사 (섹션 3.3): 기존 Export 를 쓰는 후보들과, 콘솔이 Export 를 게시할 때의 제안
        prefixes = self.model.prefix_options(chosen, facts, self.ctx, engines) or {}
        # "이 콘솔이 Export 게시" 방식에서 마법사가 기본으로 고를 서브넷 (고른 DB 의 보안 그룹이 받아 주는 것부터)
        complete = bool(selected) and all(selected.values())
        subnet_ids = list(self.model.default_subnets(selected, facts) or []) if complete else []
        # 서비스 조사 (선택): 고를 수 있는 환경과 서비스, 그리고 같은 이름의 도구 스택이 지금 누구 것인지
        record, _ = self._past(view, facts["stacks"], self._running())
        working = self._working(record, facts["stacks"])
        choices = self.model.service_choices(facts, self.ctx, working)
        app_error = facts.get("app_services_error")
        app_services = {
            "cluster": str(facts.get("own_cluster") or ""),
            "candidates": [{"environment": row["environment"], "namespace": row["namespace"],
                            "services": list(row["services"])} for row in choices or []],
            "readable": choices is not None,
            "error": app_error if isinstance(app_error, str) and choices is None else None,
            "stack": contract.optional_owner(facts["stacks"], self.env, working),
            "stack_name": contract.stack_name(self.env, contract.APPSIGNALS_KEY),
            "max_services": contract.MAX_APP_SERVICES,
        }
        return 200, {
            "databases": {engine: [{key: item.get(key) for key in ("identifier", "kind", "engine_version", "status",
                                                                     "port", "vpc_id", "eligible", "reason")}
                                   for item in databases.get(engine) or []] for engine in contract.ENGINES},
            "master_secret_candidates": candidates,
            "amp_workspaces": [{**{key: item.get(key) for key in ("id", "alias", "status")},
                                **({"mirror_of": item["mirror_of"]} if item.get("mirror_of") else {})}
                               for item in facts.get("amp_workspaces") or []],
            "own_cluster": str(facts.get("own_cluster") or ""),
            "app_services": app_services,
            # 이 콘솔이 모니터링하는 DB = AI 조사 대상 (주소와 시크릿은 넣지 않는다)
            "monitoring": {"status": facts["monitoring"]["status"], "reason": facts["monitoring"]["reason"],
                           "usable": facts["monitoring"]["usable"],
                           "targets": list(facts["monitoring"]["summary"]["targets"]),
                           "excluded": list(facts["monitoring"]["summary"]["excluded"]),
                           "subnet_ids": list(facts["monitoring"]["subnet_ids"]), "vpc_id": facts["monitoring"]["vpc_id"],
                           "collectors": dict(facts["monitoring"].get("collectors") or {})},
            "prefixes": {"existing": list(prefixes.get("existing") or []),
                         "suggested_published": str(prefixes.get("suggested_published") or "")},
            "defaults": {"db_users": dict(defaults.get("db_users") or {}),
                         "approval": {"cognito": cognito is not None,
                                      "approver_group": (cognito or {}).get("approver_group")},
                         "subnet_ids": subnet_ids},
        }

    def get_network(self, req):
        vpc_id = req.one("vpc_id", "")
        if not VPC_RE.fullmatch(vpc_id):
            raise Reply("bad_request", "vpc_id 형식이 올바르지 않습니다.")
        return 200, self.discovery.network(vpc_id)

    def _deploy_preview(self, view, *, refresh: bool):
        """저장된 초안과 지금의 AWS 상태로 미리보기와 사전 확인을 만든다. 부작용 없음."""
        if view is not None and view.get("inputs") is None:
            # 입력 없이 가져온 배포: 스택이 남아 있는 동안은 다시 실행할 수 없다 (연결과 제거만 된다)
            if any(exists(info) for key, info in self._stacks(refresh=True).items() if key in contract.MANAGED_KEYS):
                raise Reply("state_conflict", REASONS["no_inputs"])
            view = None
        raw = self._stored_draft(view)
        if raw is None:
            raise Reply("bad_request", "저장된 배포 입력이 없습니다. 배포 마법사를 먼저 진행하세요.")
        draft, inputs, facts, errors, record, history = self._resolve(raw, view, refresh=refresh)
        if errors or inputs is None:
            raise Reply("bad_request", "배포 입력에 고칠 항목이 있습니다.", {"errors": errors})
        working = self._working(record, facts["stacks"])
        plan = self.plan.build_plan(inputs, facts, self.ctx, working)
        checks = list(self.preflight.run(inputs, facts, self.ctx, working, history, probes=self.probes))
        return {"draft": draft, "inputs": inputs, "facts": facts, "record": working, "history": history,
                "plan": plan, "checks": checks, "digest": self.plan.plan_digest(plan, facts),
                "blocking": any(check.get("severity") == "error" for check in checks)}

    def _removal_preview(self, view, *, refresh: bool):
        if view is None:
            raise Reply("state_conflict", REASONS["nothing"])
        facts = self._facts(view.get("infra_prefix"), refresh=refresh)
        record, _ = self._past(view, facts["stacks"], self._running())
        if record is None:              # 이 기록의 스택은 이미 없다 (지난 배포로 센다)
            raise Reply("state_conflict", REASONS["nothing"])
        plan = self.plan.build_removal_plan(facts, self.ctx, record)
        checks = list(self.preflight.run_removal(facts, self.ctx, record, probes=self.probes))
        return {"facts": facts, "record": record, "plan": plan, "checks": checks,
                "digest": self.plan.plan_digest(plan, facts),
                "blocking": any(check.get("severity") == "error" for check in checks)}

    @staticmethod
    def _preview_reply(preview: dict) -> dict:
        plan = preview["plan"]
        if isinstance(plan.get("retained"), dict):      # 제거 계획: DB 호스트 이름은 보내지 않는다 (지문은 원래 계획으로 만든다)
            plan = {**plan, "retained": public_retained(plan["retained"], _databases(preview.get("record")))}
        return {"digest": preview["digest"], "blocking": preview["blocking"], "checks": preview["checks"], "plan": plan}

    def get_plan(self, req):
        return 200, self._preview_reply(self._deploy_preview(self._view(), refresh=True))

    def get_removal_plan(self, req):
        return 200, self._preview_reply(self._removal_preview(self._view(), refresh=True))

    # ───────────────────────────── 배포 · 제거 ─────────────────────────────

    @staticmethod
    def _confirmation(body: dict):
        routes.only_keys(body, ("confirm", "digest"))
        confirm, digest = body.get("confirm"), body.get("digest")
        if not isinstance(confirm, str) or not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
            raise Reply("bad_request")
        return confirm, digest

    def _check_preview(self, preview: dict, confirm: str, digest: str, allowed_states) -> None:
        state = self._state(preview["facts"]["stacks"], preview["record"], None)
        if state not in allowed_states:
            raise Reply("state_conflict")
        if confirm != preview["plan"].get("confirm_text"):
            raise Reply("confirm_mismatch")
        if preview["digest"] != digest:
            raise Reply("plan_changed")
        if preview["blocking"]:
            raise Reply("preflight_failed", extra={"checks": preview["checks"]})

    def _start(self, action: str, record: dict, request: dict, by: str) -> dict:
        """기록 → 요청 파일 → 작업 순서로 쓰고 시작한다. 시작하지 못하면 기록에 실패를 남긴다."""
        self.store.save_record(record)
        path = self.store.write_request(request)
        request_id = request["request_id"]
        meta = {"action": action, "by": by, "deployment_id": record["deployment_id"], "request_id": request_id,
                "plan_digest": record.get("plan_digest"), "env_name": self.env,
                "infra_prefix": record.get("infra_prefix"), "infra_mode": record.get("infra_mode")}
        try:
            job = self._ensure_jobs().start(
                contract.JOB_KINDS[action], TITLES[action],
                [self.ctx["python"], "-u", "-m", "aideploy.runner", "--request", str(path)],
                meta=meta, secret_values=(record.get("account_id") or "",),
                on_exit=lambda code: self._job_exit(action, request_id, code))
        except (jobs_mod.JobBusy, jobs_mod.JobStartFailed) as error:
            record["phase"] = "failed"
            self.store.save_record(record)
            if isinstance(error, jobs_mod.JobBusy):
                raise Reply("job_running") from None
            raise Reply("job_start_failed") from None
        record["last_job"] = job["id"]
        self.store.save_record(record)
        self._stacks_cache, self._facts_stale = None, True
        return job

    def post_deploy(self, req):
        confirm, digest = self._confirmation(req.body)
        with self._lock:
            self._require_idle()
            if confirm != self.env:
                raise Reply("confirm_mismatch")
            preview = self._deploy_preview(self._store_merged(), refresh=True)
            self._check_preview(preview, confirm, digest, DEPLOYABLE)
            facts, inputs, history = preview["facts"], preview["inputs"], preview["history"]
            resolved = inputs.get("resolved") or {}
            by, now = self.who(req.handler, facts), self._now()
            record = copy.deepcopy(preview["record"])
            if record is None:
                record = {"schema": contract.SCHEMA,
                          "deployment_id": datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                          + "-" + secrets.token_hex(3),
                          "generation": resolved.get("generation") or len(history) + 1,
                          "created": {"at": now, "by": by},
                          "stack_ids": {key: None for key in contract.MANAGED_KEYS}, "started": [], "tokens": [],
                          "role_arn": None, "last_job": None, "retained_buckets": [],
                          "connection": {"ready": False, "targets": 0, "checked_at": None}, "recovered": False}
            request_id = secrets.token_hex(16)
            bound_repo = policy_bundle.bound_workspace(self.ctx["state_dir"], self.ctx.get("central_workspace"),
                                                       self.ctx.get("installer_data"))
            previous = record or {}
            bundled_before = bool(previous.get("activity_policy_bundle")) or \
                ((facts["stacks"].get("executor") or {}).get("parameters") or {}).get("ActivityPolicyBundled") == "yes"
            policy_bytes = None
            if bound_repo is None and bundled_before:
                raise Reply("policy_bundle_invalid", "기존 실행기 정책 번들이 있으나 중앙 바인딩을 확인할 수 없습니다.")
            if bound_repo is None:
                database = Path(self.ctx["state_dir"]).resolve().parent / "central" / "console.sqlite3"
                journal_hash, journal_status = policy_bundle.latest_hash(None, self.ctx["state_dir"])
                if journal_hash is not None or (journal_status == "unavailable" and
                                                (database.exists() or database.is_symlink())):
                    raise Reply("policy_bundle_invalid", "중앙 승인 기록이 있으나 바인딩을 확인할 수 없습니다.")
            policy_repo = bound_repo or self.ctx.get("central_workspace")
            if policy_repo:
                try:
                    policy_bytes = policy_bundle.approved_bytes(policy_repo, self.ctx["state_dir"], bundled_before)
                except policy_bundle.PolicyBundleError as error:
                    raise Reply("policy_bundle_invalid", str(error)) from None
                if bound_repo is None and policy_bytes is not None:
                    raise Reply("policy_bundle_invalid", "저장된 승인 정책이 있으나 중앙 바인딩을 확인할 수 없습니다.")
            draft = {**preview["draft"], "rerun_db_bootstrap": False}      # "다시 실행" 표시는 이번 한 번만 쓴다
            record.update(env_name=self.env, region=self.region, account_id=(facts.get("identity") or {}).get("account_id"),
                          infra_prefix=resolved.get("infra_prefix"), infra_mode=resolved.get("infra_mode"),
                          phase="deploying", inputs=draft, run_version=resolved.get("run_version") or 1,
                          plan_digest=preview["digest"], updated={"at": now, "by": by}, last_request=request_id,
                          tokens=[*(record.get("tokens") or []), request_id][-MAX_TOKENS:])
            # 같은 엔진의 DB 를 더 조치 대상으로 쓴 적이 있으면 그 DB 를 적어 둔다 (제거 뒤에 남는 계정을 알려 준다).
            # 쓴 적이 없는 배포의 기록에는 이 항목이 없다
            known_extras = self.plan.merged_extra_rows(previous.get("extra_action_dbs"), self.plan.extra_rows(resolved))
            if known_extras:
                record["extra_action_dbs"] = known_extras
            try:
                request = self.plan.build_request(preview["plan"], inputs, facts, self.ctx, record,
                                                  request_id=request_id, requested_by=by, now=now)
                assert_request(request)
                if policy_bytes is not None:
                    digest = policy_bundle.save_snapshot(self.ctx["state_dir"], request_id, policy_bytes)
                    request["activity_policy"] = {"sha256": digest}
            except ValueError:      # 값 모양·허용 목록을 벗어났다: 아무것도 쓰지 않았다
                raise Reply("bad_request", "배포 요청을 만들 수 없습니다. 입력값과 콘솔 실행 환경을 확인하세요.") from None
            job = self._start("deploy", record, request, by)
            if preview["draft"].get("rerun_db_bootstrap") is True and self.store.load_draft() is not None:
                self.store.save_draft(draft)
        self._log_action("deploy", by, job["id"])
        return 202, {"job_id": job["id"], "deployment_id": record["deployment_id"]}

    def post_remove(self, req):
        confirm, digest = self._confirmation(req.body)
        with self._lock:
            self._require_idle()
            if confirm != "delete " + self.env:
                raise Reply("confirm_mismatch")
            preview = self._removal_preview(self._store_merged(), refresh=True)
            self._check_preview(preview, confirm, digest, REMOVABLE)
            facts = preview["facts"]
            by, now = self.who(req.handler, facts), self._now()
            record = copy.deepcopy(preview["record"])
            request_id = secrets.token_hex(16)
            record.update(phase="removing", plan_digest=preview["digest"], updated={"at": now, "by": by},
                          last_request=request_id, tokens=[*(record.get("tokens") or []), request_id][-MAX_TOKENS:])
            try:
                request = self.plan.build_removal_request(preview["plan"], facts, self.ctx, record,
                                                          request_id=request_id, requested_by=by, now=now)
                assert_request(request)
            except ValueError:
                raise Reply("bad_request", "제거 요청을 만들 수 없습니다.") from None
            job = self._start("remove", record, request, by)
            # 스택이 사라지는 동안 이 콘솔이 조사를 시작하지 않게 바로 끊는다
            self.link.reload(disconnect=True)
        self._log_action("remove", by, job["id"])
        return 202, {"job_id": job["id"], "deployment_id": record["deployment_id"]}

    def _job_exit(self, action: str, request_id: str, code) -> None:
        """작업 종료 콜백. 종료 코드와 결과 파일만 본다 (이 시점의 작업 기록은 아직 running 이다)."""
        try:
            with self._lock:
                self._stacks_cache, self._facts_stale = None, True
                result = self._result(request_id) or {}
                succeeded = result.get("status") == "succeeded"
                if action == "deploy":
                    succeeded = succeeded and code == 0
                # 제거는 결과 파일만 본다: 러너는 여섯 스택이 모두 사라진 것을 확인한 뒤에야 succeeded 를 적는다. 작업이
                # 끝나는 순간에 "취소" 가 들어오면 설치 콘솔의 Jobs 가 종료 코드 0 을 -15 로 바꿔 넘기는데, 그것을 실패로
                # 읽으면 기록이 history/ 로 가지 않아 남은 DB 계정 이름을 잃는다
                record = self.store.view_record()
                if not isinstance(record, dict) or record.get("last_request") != request_id:
                    return
                now = self._now()
                by = (record.get("updated") or {}).get("by")
                record["updated"] = {"at": now, "by": by}
                if action == "deploy":
                    record["phase"] = "deployed" if succeeded else "failed"
                    if succeeded:
                        self._sync_app_services(record)
                        if isinstance(result.get("activity_policy_bundle"), dict):
                            record["activity_policy_bundle"] = {**result["activity_policy_bundle"], "deployed_at": now}
                        else:
                            record.pop("activity_policy_bundle", None)
                        record["connection"] = self._connection_note(self.link.reload(record.get("infra_prefix")))
                    self.store.save_record(record)
                elif succeeded:
                    # 제거 작업은 스택에서 엔진마다 고른 DB 의 계정만 읽는다. 같은 엔진에 더 고른 DB 에 남은 계정을 더해 둔다:
                    # 다음 배포가 그 DB 에 같은 계정 이름을 쓰지 못하게 하고, "남은 것" 에도 보인다
                    earlier = store_mod.merge_retained(record.get("retained"),
                                                       {"db_users": self.plan.extra_account_rows(record)})
                    kept = store_mod.merge_retained(earlier, result.get("retained"),
                                                    record.get("retained_buckets") or ())
                    self.store.archive_record({**record, "removed": {"at": now, "by": by}, "retained": kept})
                    self.store.clear_app_services()
                    self.link.reload(disconnect=True)
                    self._next_generation_draft()
                else:
                    record["phase"] = "failed"
                    self.store.save_record(record)
                    self.link.reload(record.get("infra_prefix"))      # 스택이 남아 있으면 다시 연결된다
        except Exception as error:
            # 설치 콘솔의 Jobs 는 콜백 예외의 문장을 작업 기록에 적는다. 종류만 넘긴다
            raise RuntimeError(type(error).__name__) from None

    def _sync_app_services(self, record: dict) -> None:
        """배포가 끝난 뒤: 조사 대상 서비스 목록 파일을 방금 배포한 입력과 맞춘다 (상태 디렉터리).

        서비스 조사를 켠 배포면 그 서비스들을 적고, 아니면 이 콘솔이 적어 둔 파일을 지운다. 파일이 없으면 콘솔은
        릴리스 폴더의 app_services.json 을 읽는다 (다른 방법으로 켠 설치는 그 파일을 쓴다).
        """
        chosen = (record.get("inputs") or {}).get("app_services") if isinstance(record.get("inputs"), dict) else None
        chosen = chosen if isinstance(chosen, dict) else {}       # 파일에서 읽은 기록의 모양을 믿지 않는다
        environment = chosen.get("environment")
        listed = chosen.get("services") if isinstance(chosen.get("services"), list) else []
        names = [name for name in listed if isinstance(name, str) and contract.SERVICE_NAME_RE.fullmatch(name)]
        if chosen.get("enabled") is True and names \
                and isinstance(environment, str) and contract.APP_ENVIRONMENT_RE.fullmatch(environment):
            self.store.save_app_services(environment.split("/", 1)[1], names)
        else:
            self.store.clear_app_services()

    def _next_generation_draft(self) -> None:
        """제거가 끝나도 DB 계정은 남고, 같은 이름은 다음 배포에서 거부된다. 저장된 초안의 계정 이름을 다음 세대의
        기본 이름으로 바꿔 둔다. 못 해도 제거 결과에는 영향이 없다 (마법사가 이름을 바꾸라고 알려 준다)."""
        try:
            draft = self.store.load_draft()
            if not isinstance(draft, dict):
                return
            users = (self.model.default_draft(self.ctx, {}, self.store.history()) or {}).get("db_users")
            if isinstance(users, dict) and users:
                self.store.save_draft({**draft, "db_users": dict(users), "rerun_db_bootstrap": False})
        except Exception as error:
            self.log(f"[{datetime.now():%H:%M:%S}] ai-deploy draft update failed: {type(error).__name__}")

    @staticmethod
    def _connection_note(connection: dict) -> dict:
        return {key: connection.get(key) for key in ("ready", "targets", "checked_at")}

    # ───────────────────────────── 가져오기 · 연결 새로 고침 ─────────────────────────────

    def post_recover(self, req):
        routes.only_keys(req.body, ("confirm",))
        confirm = req.body.get("confirm")
        if not isinstance(confirm, str):
            raise Reply("bad_request")
        with self._lock:
            self._require_idle()
            if confirm != self.env:
                raise Reply("confirm_mismatch")
            record = self._store_merged()
            facts = self._facts((record or {}).get("infra_prefix"), refresh=True)
            if self._state(facts["stacks"], record, None) != "recoverable":
                raise Reply("state_conflict")
            deployer = facts["stacks"].get(contract.DEPLOYER_KEY) or {}
            # 배포 id 는 plan.adopted_record 와 같은 순서로 읽는다: 출력 → 파라미터 → 태그
            # (만들다 롤백된 배포 스택에는 출력이 없다. 그때도 같은 배포의 입력을 잃지 않게)
            deployed_id = (deployer.get("outputs") or {}).get(contract.OUT_DEPLOYMENT_ID) \
                or (deployer.get("parameters") or {}).get("DeploymentId") \
                or (deployer.get("tags") or {}).get(contract.TAG_DEPLOYMENT_ID)
            # 같은 배포 id 의 기록이 이 콘솔에 있으면 그 입력을 이어 쓴다. 아니면 입력 없이 가져온다
            previous = record if record is not None and deployed_id and record.get("deployment_id") == deployed_id else None
            by, now = self.who(req.handler, facts), self._now()
            try:
                adopted = self.plan.adopted_record(facts, self.ctx, previous, self.store.history(), now=now, by=by)
            except ValueError:      # 배포 스택에 배포 id·접두사·모드가 제대로 적혀 있지 않다
                raise Reply("state_conflict", "배포 스택에 적힌 정보로는 이 배포를 가져올 수 없습니다.") from None
            self.store.save_record(adopted)
            self._stacks_cache = None
            adopted["connection"] = self._connection_note(self.link.reload(adopted.get("infra_prefix")))
            self.store.save_record(adopted)
            body = self._status(True, refresh=True)
        self._log_action("recover", by, None)
        return 200, body

    def post_reconnect(self, req):
        routes.only_keys(req.body, ())
        with self._lock:
            self._require_idle()
            if self.link.skip_agent:
                raise Reply("agent_skipped")
            record = self._view(running=None)
            if record is None or self._state(self._stacks(refresh=True), record, None) not in REMOVABLE:
                raise Reply("state_conflict")
            self._monitoring_cache = None
            self.sync_targets()             # 모니터링 대상이 바뀌었으면 조사 대상 목록부터 다시 올린다
            connection = self.link.reload(record.get("infra_prefix"))
            record["connection"] = self._connection_note(connection)
            self.store.save_record(record)
        self._log_action("reconnect", self.who(req.handler), None)
        return 200, {"connection": {key: connection.get(key) for key in ("ready", "targets", "amp", "harness", "checked_at")}}

    # ───────────────────────────── 작업 ─────────────────────────────

    def get_jobs(self, req):
        if self._jobs is None:          # 아직 한 번도 작업을 시작하지 않았다. 디렉터리를 만들지 않는다
            return 200, {"jobs": []}
        return 200, {"jobs": [job_view(job) for job in self._jobs.list()[:jobs_mod.LIST_LIMIT]]}

    def _job(self, job_id: str) -> dict:
        job = self._jobs.get(job_id) if self._jobs is not None else None
        if not isinstance(job, dict):
            raise Reply("not_found")
        return job

    def get_job(self, req, job_id: str):
        job = self._job(job_id)
        view = job_view(job)
        result = self._result((job.get("meta") or {}).get("request_id"))
        if result is not None:
            view["result"] = public_result(result, self._job_databases(job))
        return 200, view

    def _job_databases(self, job: dict) -> dict:
        """그 작업이 다룬 배포의 {엔진: DB 식별자} (남은 DB 계정을 호스트 이름 대신 식별자로 보여 주려고)."""
        deployment_id = (job.get("meta") or {}).get("deployment_id")
        for item in [self.store.load_record(), *reversed(self.store.history())]:
            if isinstance(item, dict) and deployment_id and item.get("deployment_id") == deployment_id:
                return _databases(item)
        return {}

    def get_job_log(self, req, job_id: str):
        offset = req.one("offset", "0")
        if not OFFSET_RE.fullmatch(offset):
            raise Reply("bad_request", "offset 형식이 올바르지 않습니다.")
        self._job(job_id)
        chunk = self._jobs.log(job_id, int(offset))
        return 200, {"text": chunk.get("text", ""), "next": chunk.get("next", int(offset))}

    def post_cancel(self, req, job_id: str):
        routes.only_keys(req.body, ())
        self._job(job_id)
        try:
            job = self._jobs.cancel(job_id)
        except jobs_mod.JobNotRunning:
            raise Reply("state_conflict", "실행 중인 작업이 아닙니다.") from None
        self._log_action("cancel", self.who(req.handler), job_id)
        return 200, {**job_view(job), "message": CANCEL_NOTE}
