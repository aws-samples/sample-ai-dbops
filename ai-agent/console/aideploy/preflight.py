"""AI 스택 배포(aideploy): 사전 확인 P01–P22 와 제거 확인 R01–R06.

Facts(discovery.py)와 입력(model.resolve 의 결과)만 보고 판정한다. 이 모듈은 AWS 를 직접 부르지 않는다.
호스트 도구, PyPI 연결, Export 를 가져가는 스택은 probes 객체에 묻는다 (DefaultProbes 또는 시험용 대역).

규칙
  - 확인 하나가 결과 하나다 (id 순서 고정). severity 는 그 확인에서 나온 가장 무거운 것이다
  - 확인하다가 예외가 나면 그 항목은 error 다 (막는 쪽). 예외 문장은 싣지 않고 종류만 적는다
  - 소유 판정은 contract.ownership / owners / status_group 만 쓴다
  - 초안을 해석할 때와 같은 규칙은 model 의 것을 그대로 쓴다 (보안 그룹 인바운드, 접두사 모양, Application Signals 분기,
    이전 배포가 남긴 계정 이름): 같은 질문에 두 곳이 다른 답을 내지 않게
  - detail 은 한국어, 600자 이내, 계정 ID 없음. 시크릿은 이름만 나온다
"""
from __future__ import annotations

import importlib.util
import ipaddress
import os
import re
import shutil
import subprocess
import urllib.request
from functools import cached_property

from . import contract, model

DETAIL_LIMIT = 600
PYPI_URL = "https://pypi.org/simple/pip/"
PYPI_TIMEOUT_S = 5
MIN_UNRESERVED_CONCURRENCY = 100        # Lambda 가 계정에 남겨 두는 최소 비예약 동시 실행 수
EXECUTOR_RESERVED_CONCURRENCY = 2       # executor/template.yaml 의 ReservedConcurrentExecutions
AGENT_SECRET_SUFFIXES = ("postgresql/readonly", "postgresql/action", "mysql/readonly", "mysql/action",
                         "sqlserver/readonly")     # bootstrap/template.yaml 이 만드는 시크릿 <ENV>/…
HOST_ROLE_SUFFIX = "-console-web"
BUILD_SCRIPTS = ("ai-agent/bootstrap/build.py", "ai-agent/gateway/build.py", "ai-agent/executor/build.py",
                 "ai-agent/workflow/build.py")
# 서비스 조사 도구 스택의 빌드·점검에 쓰는 파일 (ai-agent/appsignals-mcp/deploy-console.sh 가 부른다)
SERVICE_TOOL_FILES = tuple("ai-agent/appsignals-mcp/" + name for name in (
    "build.py", "requirements.txt", "main.py", "tool_policy.py", "trace_finder.py", "operation_filter.py",
    "smoke.py", "console_calls.py"))
REQUIRED_FILES = (*contract.SCRIPTS.values(),
                  *(path.rsplit("/", 1)[0] + "/template.yaml" for path in contract.SCRIPTS.values()),
                  *BUILD_SCRIPTS, *SERVICE_TOOL_FILES, "ai-agent/deploy-common.sh")
ENGINE_LABELS = {"postgresql": "PostgreSQL", "mysql": "MySQL", "sqlserver": "SQL Server"}
POSTGRESQL_MESSAGE = ("Aurora PostgreSQL 17 미만에서는 `pg_maintain` 권한이 없어 계정 부트스트랩이 실패하고, "
                      "실패 전에 만든 계정이 DB 에 남습니다")
APPSIGNALS_REMOVE_COMMAND = "bash ai-agent/appsignals-mcp/deploy.sh cleanup"

_SEVERITIES = ("ok", "info", "warning", "error")
_ACCOUNT_RE = re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z])")
_AWS_VERSION_RE = re.compile(r"aws-cli/(\d+(?:\.\d+){0,3})")
_AWS_ERROR_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,39}:[A-Za-z][A-Za-z0-9]{0,79}: [A-Za-z][A-Za-z0-9._]{0,79}",
                                re.ASCII)
_OWNERSHIP_TEXT = {contract.EXTERNAL: "이 기능으로 만든 스택이 아닙니다",
                   contract.UNCLAIMED: "이 콘솔의 기록에 없습니다 ('이 콘솔로 가져오기'가 먼저 필요합니다)"}


# ───────────────────────────── probes ─────────────────────────────
class DefaultProbes:
    """호스트에서 직접 보는 것들. tools() 와 pypi_reachable() 은 예외를 내지 않는다.

    tools() → {"bash": bool, "aws": bool, "aws_version": "2.x.y" | None, "zip": bool, "venv": bool,
               "missing_files": [릴리스 루트 기준 경로]}
    """

    def __init__(self, cfn, release_root: str, *, which=shutil.which, run=subprocess.run,
                 urlopen=urllib.request.urlopen, find_spec=importlib.util.find_spec):
        self.cfn, self.release_root = cfn, release_root
        self._which, self._run, self._urlopen, self._find_spec = which, run, urlopen, find_spec

    def tools(self) -> dict:
        aws = self._which("aws")
        return {"bash": bool(self._which("bash")), "aws": bool(aws), "aws_version": self._aws_version(aws),
                "zip": bool(self._which("zip")), "venv": self._has_venv(), "missing_files": self._missing_files()}

    def pypi_reachable(self) -> bool:
        try:
            request = urllib.request.Request(PYPI_URL, method="HEAD")
            with self._urlopen(request, timeout=PYPI_TIMEOUT_S) as response:
                return 200 <= int(getattr(response, "status", 0) or 0) < 400
        except Exception:
            return False

    def importers(self, export_name: str) -> list[str]:
        return list(self.cfn.importers(export_name))

    def _aws_version(self, aws: str | None) -> str | None:
        if not aws:
            return None
        try:
            done = self._run([aws, "--version"], capture_output=True, text=True, timeout=10, check=False)
            match = _AWS_VERSION_RE.search(f"{done.stdout or ''} {done.stderr or ''}")
            return match.group(1) if match else None
        except Exception:
            return None

    def _has_venv(self) -> bool:
        try:
            return bool(self._find_spec("venv")) and bool(self._find_spec("ensurepip"))
        except Exception:
            return False

    def _missing_files(self) -> list[str]:
        root = str(self.release_root or "")
        if not root or not os.path.isdir(root):
            return list(REQUIRED_FILES)
        return [path for path in REQUIRED_FILES if not os.path.isfile(os.path.join(root, path))]


# ───────────────────────────── 결과 하나 ─────────────────────────────
class _Check:
    def __init__(self, check_id: str, title: str):
        self.id, self.title = check_id, title
        self._notes: list[tuple[int, str, str | None]] = []

    def ok(self, text: str) -> None:
        self._notes.append((0, text, None))

    def info(self, text: str, field: str | None = None) -> None:
        self._notes.append((1, text, field))

    def warning(self, text: str, field: str | None = None) -> None:
        self._notes.append((2, text, field))

    def error(self, text: str, field: str | None = None) -> None:
        self._notes.append((3, text, field))

    @property
    def failed(self) -> bool:
        return any(level == 3 for level, _, _ in self._notes)

    def result(self, account_id: str = "") -> dict:
        level = max((n[0] for n in self._notes), default=0)
        notes = sorted(self._notes, key=lambda n: -n[0])            # 무거운 것부터, 같은 무게는 나온 순서
        if level >= 1:
            notes = [n for n in notes if n[0] > 0]                  # 할 말이 있으면 "정상" 문장은 뺀다
        detail = " ".join(text for _, text, _ in notes if text) or "확인했습니다."
        if account_id:
            detail = detail.replace(account_id, "***")
        detail = _ACCOUNT_RE.sub("***", detail)
        if len(detail) > DETAIL_LIMIT:
            detail = detail[:DETAIL_LIMIT - 1] + "…"
        field = next((f for lv, _, f in notes if f and lv == level), None)
        return {"id": self.id, "severity": _SEVERITIES[level], "title": self.title, "detail": detail, "field": field}


def _names(items, limit: int = 6) -> str:
    items = [str(item) for item in items]
    shown = ", ".join(items[:limit])
    return shown + (f" 외 {len(items) - limit}개" if len(items) > limit else "")


def _major(version) -> int | None:
    head = str(version or "").split(".", 1)[0]
    return int(head) if head.isdigit() else None


def _exists(stack) -> bool:
    return isinstance(stack, dict) and contract.status_group(stack.get("status")) != "absent"


def _network(cidr):
    try:
        return ipaddress.ip_network(str(cidr), strict=False)
    except ValueError:
        return None


admits = model.admits           # P10 과 마법사의 기본 서브넷 제안이 같은 규칙을 쓴다


# ───────────────────────────── 입력과 사실에서 뽑는 값 ─────────────────────────────
class _State:
    def __init__(self, inputs, facts, ctx, record, history, probes):
        self.inputs = inputs if isinstance(inputs, dict) else {}
        self.facts = facts if isinstance(facts, dict) else {}
        self.ctx = ctx if isinstance(ctx, dict) else {}
        self.record = record if isinstance(record, dict) else None
        self.history = [h for h in history or [] if isinstance(h, dict)]
        self.probes = probes if probes is not None else DefaultProbes(None, self.ctx.get("release_root"))
        self.env = str(self.ctx.get("env_name") or "")
        self.web = self.ctx.get("mode") == "web"

    @cached_property
    def resolved(self) -> dict:
        value = self.inputs.get("resolved")
        return value if isinstance(value, dict) else {}

    @cached_property
    def mode(self):
        return self.resolved.get("infra_mode") or self.inputs.get("infra_mode")

    @cached_property
    def prefix(self) -> str:
        return str(self.resolved.get("infra_prefix") or self.inputs.get("infra_prefix") or "")

    @cached_property
    def identity(self) -> dict:
        return self.facts.get("identity") or {}

    @cached_property
    def account_id(self) -> str:
        return str(self.identity.get("account_id") or "")

    @cached_property
    def stacks(self) -> dict:
        return self.facts.get("stacks") or {}

    @cached_property
    def owners(self) -> dict:
        return contract.owners(self.stacks, self.env, self.record)

    @cached_property
    def existing_keys(self) -> list[str]:
        return [key for key in contract.MANAGED_KEYS if _exists(self.stacks.get(key))]

    @cached_property
    def exports(self) -> dict:
        return self.facts.get("exports") or {}

    @cached_property
    def engines(self) -> tuple:
        """이 배포가 쓰는 엔진 (입력의 engines. 없으면 세 엔진)."""
        return model.enabled_engines(self.inputs)

    @cached_property
    def base_suffixes(self) -> tuple:
        """이 배포가 쓰는 기반 Export 의 접미사: 네트워크 둘과 쓰는 엔진의 endpoint."""
        return contract.base_export_suffixes(self.engines)

    @cached_property
    def selected(self) -> dict:
        """{engine: 고른 DB 의 Facts 행 | None}. 쓰는 엔진만 들어 있다."""
        chosen = self.inputs.get("databases") or {}
        listed = self.facts.get("databases") or {}
        out = {}
        for engine in self.engines:
            identifier = chosen.get(engine)
            out[engine] = next((db for db in listed.get(engine) or []
                                if identifier and db.get("identifier") == identifier), None)
        return out

    @cached_property
    def extras(self) -> list:
        """추가 조치 대상 (같은 엔진의 다른 DB, 초안의 more_action_dbs):
        [(엔진 | None, DB 의 Facts 행 | None, 식별자, 마스터 시크릿 이름)]. 찾지 못한 DB 는 엔진과 행이 None 이다."""
        more = self.inputs.get("more_action_dbs") or {}
        identifiers, names = more.get("databases") or [], more.get("master_secrets") or []
        listed = self.facts.get("databases") or {}
        out = []
        for index, identifier in enumerate(identifiers):
            engine, row = next(((engine, db) for engine in contract.EXTRA_ACTION_ENGINES
                                for db in listed.get(engine) or [] if db.get("identifier") == identifier), (None, None))
            out.append((engine, row, identifier, names[index] if index < len(names) else ""))
        return out

    @cached_property
    def identifiers(self) -> list[str]:
        return [db["identifier"] for db in self.selected.values() if db]

    @cached_property
    def monitoring(self) -> bool:
        """조사 대상이 이 콘솔이 모니터링하는 DB 인 배포 (inputs 의 target_source)."""
        return (self.inputs or {}).get("target_source") == contract.TARGET_SOURCE_MONITORING

    @cached_property
    def monitored(self) -> dict:
        """facts["monitoring"]: 모니터링하는 DB 의 요약 (app 이 targets.py 로 만든다)."""
        return model.monitoring_of(self.facts)

    @cached_property
    def db_vpc(self):
        vpcs = {db.get("vpc_id") for db in self.selected.values() if db}
        complete = bool(self.selected) and all(self.selected.values())
        if self.monitoring and not self.selected:
            # 조치 계정을 만들 DB 가 없다: Lambda 는 입력을 풀 때 정한 VPC (고른 서브넷의 VPC) 에 둔다
            return self.resolved.get("vpc_id")
        return next(iter(vpcs)) if len(vpcs) == 1 and None not in vpcs and complete else None

    @cached_property
    def subnets(self) -> dict:
        return {s.get("id"): s for s in self.facts.get("subnets") or []}

    @cached_property
    def own_deployer_id(self):
        """소유한 <ENV>-ai-deployer 스택의 id (없거나 소유가 아니면 None)."""
        if self.owners.get(contract.DEPLOYER_KEY) != contract.OWNED:
            return None
        return (self.stacks.get(contract.DEPLOYER_KEY) or {}).get("stack_id")

    def export_name(self, suffix: str) -> str:
        return self.prefix + suffix

    def own_export(self, name: str) -> bool:
        """이 이름의 Export 를 이 콘솔이 소유한 ai-deployer 스택이 내고 있는지."""
        export = self.exports.get(name)
        return isinstance(export, dict) and self.own_deployer_id is not None \
            and export.get("stack_id") == self.own_deployer_id

    @cached_property
    def lambda_subnet_ids(self) -> list[str]:
        """Lambda 가 놓일 서브넷. existing 은 템플릿이 가져오는 Export 값이 기준이다."""
        if self.mode == "existing":
            export = self.exports.get(self.export_name("-PrivateSubnets")) or {}
            return [part for part in str(export.get("value") or "").split(",") if part]
        chosen = self.resolved.get("subnet_ids") or (self.inputs.get("network") or {}).get("subnet_ids") or []
        return [str(item) for item in chosen]

    def expected_exports(self) -> dict:
        """이 배포가 쓰는 기반 Export 접미사 → 고른 값 (서브넷은 집합)."""
        out = {}
        for suffix in self.base_suffixes:
            if suffix == "-VpcId":
                out[suffix] = self.db_vpc
            elif suffix == "-PrivateSubnets":
                out[suffix] = None
            else:
                engine = next(e for e in contract.ENGINES if suffix.startswith("-" + e))
                out[suffix] = (self.selected.get(engine) or {}).get("endpoint") or None
        return out

    def existing_problems(self, prefix: str) -> list[str]:
        """existing 방식에서 이 접두사의 기반 Export 가 고른 VPC·엔드포인트와 맞지 않는 점들."""
        problems = []
        expected = self.expected_exports()
        for suffix in self.base_suffixes:
            name = prefix + suffix
            export = self.exports.get(name)
            if not isinstance(export, dict) or not export.get("value"):
                problems.append(f"{name} 가 없습니다.")
            elif suffix == "-PrivateSubnets":
                continue
            elif not expected[suffix] or export["value"] != expected[suffix]:
                what = "VPC" if suffix == "-VpcId" else "엔드포인트"
                problems.append(f"{name} 의 값이 고른 DB 의 {what}와 다릅니다.")
        return problems

    @cached_property
    def existing_prefixes(self) -> list[str]:
        if not self.engines or len(self.identifiers) != len(self.engines):
            return []
        found = []
        for name in self.exports:
            if not name.endswith("-VpcId"):
                continue
            prefix = name[:-len("-VpcId")]
            if len(prefix) >= 3 and all(i.startswith(prefix) for i in self.identifiers) \
                    and not self.existing_problems(prefix):
                found.append(prefix)
        return sorted(found, key=lambda p: (-len(p), p))


# ───────────────────────────── 배포 전 확인 ─────────────────────────────
def _p01(c: _Check, s: _State) -> None:
    if not s.account_id or not s.identity.get("arn"):
        c.error("STS 로 실행 자격 증명을 읽지 못했습니다.")
        return
    if s.web:
        expected = s.env + HOST_ROLE_SUFFIX
        role = s.identity.get("role_name")
        if role != expected:
            c.warning(f"콘솔이 역할 {expected} 이 아닌 {role or '역할이 아닌 주체'} 로 실행 중입니다. "
                      "배포 스크립트는 이 주체로 실행됩니다.")
        else:
            c.ok(f"콘솔 호스트 역할 {expected} 로 실행합니다.")
    elif not s.ctx.get("local_profile"):
        c.error("로컬 모드에서는 콘솔을 AWS_PROFILE 을 지정해 시작해야 합니다 (배포 스크립트가 프로필을 요구합니다).")
    else:
        c.ok(f"프로필 {s.ctx['local_profile']} 로 실행합니다.")


def _p02(c: _Check, s: _State) -> None:
    tools = s.probes.tools()
    if not isinstance(tools, dict):
        c.error("호스트 도구를 확인하지 못했습니다.")
        return
    for key, label in (("bash", "bash"), ("aws", "AWS CLI"), ("zip", "zip"), ("venv", "python -m venv")):
        if not tools.get(key):
            c.error(f"{label} 을(를) 찾지 못했습니다.")
    aws = tools.get("aws")
    version = tools.get("aws_version")
    if version is None and isinstance(aws, str):
        version = aws                           # "aws" 자리에 버전 문자열을 준 대역
    if aws:
        # 버전을 모르면 통과시키지 않는다: 배포 스크립트는 AWS CLI v2 의 출력·옵션에 맞춰져 있다
        version = version if isinstance(version, str) else None
        if (version or "").split(".", 1)[0] != "2":
            c.error(f"AWS CLI 버전 2 가 필요합니다 (확인한 버전: {(version or '알 수 없음')[:40]}).")
    missing = tools.get("missing_files")
    if not isinstance(missing, (list, tuple)):
        c.error("릴리스에 배포 스크립트·템플릿이 있는지 확인하지 못했습니다.")
    elif missing:
        c.error(f"릴리스에 배포 파일이 없습니다: {_names(missing, 4)}.")
    c.ok("bash, AWS CLI v2, zip, python -m venv 와 배포 스크립트·템플릿이 있습니다.")


def _p03(c: _Check, s: _State) -> None:
    if s.probes.pypi_reachable() is True:
        c.ok("PyPI 에 연결됩니다.")
    else:
        c.error("5초 안에 PyPI(pypi.org)에 연결하지 못했습니다. 빌드가 실행할 때마다 패키지를 내려받으므로 "
                "호스트에서 나가는 HTTPS 경로가 필요합니다.")


def _p04(c: _Check, s: _State) -> None:
    owners = s.owners
    for key in s.existing_keys:
        stack = s.stacks[key]
        name, status = contract.stack_name(s.env, key), stack.get("status")
        group = contract.status_group(status)
        if owners[key] != contract.OWNED:
            c.error(f"{name}: {_OWNERSHIP_TEXT[owners[key]]}.")
        elif group == "in_progress":
            c.error(f"{name}: 다른 작업이 진행 중입니다 ({status}).")
        elif group == "manual":
            c.error(f"{name}: {status} 상태입니다. CloudFormation 에서 먼저 복구해야 합니다.")
        elif group == "recreate":
            c.info(f"{name}: {status} 상태라서 삭제 후 다시 만듭니다.")
    if not s.existing_keys:
        c.ok("관리 대상 스택이 아직 없습니다. 모두 새로 만듭니다.")
    else:
        c.ok(f"있는 스택 {len(s.existing_keys)}개는 모두 이 콘솔이 배포했습니다.")


def _p05(c: _Check, s: _State) -> None:
    owners = s.owners
    if owners[contract.DEPLOYER_KEY] == contract.EXTERNAL:
        c.error(f"{contract.stack_name(s.env, contract.DEPLOYER_KEY)} 라는 이름의 스택이 이미 있고 이 기능으로 "
                "만든 것이 아닙니다.")
    present = set(s.facts.get("env_secrets") or [])
    taken = [name for name in (f"{s.env}/{suffix}" for suffix in AGENT_SECRET_SUFFIXES
                               if suffix.split("/")[0] in s.engines) if name in present]
    if taken and owners["bootstrap"] != contract.OWNED:
        c.error(f"에이전트 계정 시크릿 이름이 이미 쓰이고 있습니다: {_names(taken)}. 이 콘솔이 배포한 bootstrap "
                "스택의 것이 아니므로 지우거나(삭제 예약 중이면 기간이 끝난 뒤) 다른 환경 이름을 써야 합니다.")
    harness = s.resolved.get("harness_name")
    lister = getattr(s.probes, "harness_names", None)
    if not callable(lister):
        c.info(f"같은 이름의 Harness({harness or '이름 미정'})가 이미 있는지는 확인하지 않았습니다. 있으면 harness "
               "단계가 실패합니다.")
    elif harness and harness in set(lister()) and owners["harness"] != contract.OWNED:
        c.error(f"Harness 이름 {harness} 이 이미 쓰이고 있습니다.")
    c.ok("스택·시크릿 이름이 겹치지 않습니다.")


def _p06(c: _Check, s: _State) -> None:
    if s.monitoring:
        # 조사 대상을 접두사로 찾지 않는다: 접두사는 기반 Export 의 이름에만 쓰이고 DB 식별자와 맞출 필요가 없다
        prefix = s.prefix
        # 이미 있는 배포를 이 방식으로 바꿀 때는 기록의 Export 방식을 그대로 둔다 (스택이 있는 동안에는 바꿀 수 없다).
        # "이미 있는 Export 쓰기" 로 만든 배포도 바꿀 수 있어야 한다: 그 Export 는 처음 배포할 때 확인한 것이다.
        kept = bool(s.existing_keys and s.record and s.record.get("infra_mode") == s.mode)
        if s.mode != "published" and not kept:
            c.error("모니터링하는 DB 를 조사하는 배포는 '이 콘솔이 Export 게시' 방식만 씁니다.", "infra_mode")
        elif s.mode != "published":
            pass
        elif not model.valid_prefix(prefix):
            c.error("접두사는 소문자로 시작하는 3~40자의 소문자·숫자·하이픈이어야 하고 하이픈으로 끝날 수 없습니다.",
                    "infra_prefix")
        else:
            foreign = [s.export_name(suffix) for suffix in s.base_suffixes
                       if s.export_name(suffix) in s.exports and not s.own_export(s.export_name(suffix))]
            if foreign:
                c.error(f"접두사 {prefix} 아래에 다른 스택이 낸 Export 가 이미 있어 이 콘솔이 게시할 수 없습니다: "
                        f"{_names(foreign)}.", "infra_prefix")
        if s.existing_keys and s.record:
            recorded = (s.record.get("infra_mode"), s.record.get("infra_prefix"))
            if recorded[1] and recorded != (s.mode, prefix):
                c.error(f"스택이 있는 동안에는 Export 방식과 접두사를 바꿀 수 없습니다 (기록: {recorded[0]}, "
                        f"{recorded[1]}).", "infra_prefix")
        c.ok(f"조사 대상은 모니터링하는 DB 입니다 (접두사로 찾지 않습니다). 기반 Export 의 이름에 {prefix} 을(를) 씁니다.")
        return
    if not s.engines or len(s.identifiers) != len(s.engines):
        c.error("쓰는 엔진의 DB 를 모두 골라야 접두사를 정할 수 있습니다.", "databases")
        return
    common = os.path.commonprefix(s.identifiers)
    if len(common.rstrip("-_")) < 3:
        c.error("고른 DB 식별자에 3자 이상의 공통 접두사가 없습니다. 고정된 배포 코드는 접두사로 "
                "대상을 찾습니다.", "databases")
        return
    prefix = s.prefix
    if s.mode not in contract.INFRA_MODES:
        c.error("Export 방식을 정하지 않았습니다.", "infra_mode")
        return
    if not model.valid_prefix(prefix):
        c.error("접두사는 소문자로 시작하는 3~40자의 소문자·숫자·하이픈이어야 하고 하이픈으로 끝날 수 없습니다.",
                "infra_prefix")
        return
    if not all(identifier.startswith(prefix) for identifier in s.identifiers):
        c.error(f"접두사 {prefix} 가 고른 DB 식별자의 앞부분이 아닙니다.", "infra_prefix")
    elif s.mode == "existing" and prefix not in s.existing_prefixes:
        usable = f" 쓸 수 있는 접두사: {_names(s.existing_prefixes)}." if s.existing_prefixes else ""
        c.error(f"접두사 {prefix} 아래에는 고른 DB 와 맞는 기반 Export {len(s.base_suffixes)}개가 없어 '기존 인프라 Export 사용'을 "
                f"쓸 수 없습니다.{usable}", "infra_prefix")
    elif s.mode == "published":
        foreign = [s.export_name(suffix) for suffix in s.base_suffixes
                   if s.export_name(suffix) in s.exports and not s.own_export(s.export_name(suffix))]
        if foreign:
            c.error(f"접두사 {prefix} 아래에 다른 스택이 낸 Export 가 이미 있어 이 콘솔이 게시할 수 없습니다: "
                    f"{_names(foreign)}.", "infra_prefix")
    if s.existing_keys and s.record:
        recorded = (s.record.get("infra_mode"), s.record.get("infra_prefix"))
        if recorded[1] and recorded != (s.mode, prefix):
            c.error(f"스택이 있는 동안에는 Export 방식과 접두사를 바꿀 수 없습니다 (기록: {recorded[0]}, "
                    f"{recorded[1]}).", "infra_prefix")
    label = "기존 인프라 Export 사용" if s.mode == "existing" else "이 콘솔이 Export 게시"
    c.ok(f"접두사 {prefix}, {label}.")


def _p07(c: _Check, s: _State) -> None:
    if (not s.engines and not s.monitoring) or len(s.identifiers) != len(s.engines) or not s.prefix:
        c.error("DB 와 접두사가 정해져야 기반 Export 를 확인할 수 있습니다.", "infra_mode")
        return
    if s.mode == "existing":
        for problem in s.existing_problems(s.prefix):
            c.error(problem, "infra_mode")
        deployer_id = (s.stacks.get(contract.DEPLOYER_KEY) or {}).get("stack_id")
        if deployer_id and any((s.exports.get(s.export_name(suffix)) or {}).get("stack_id") == deployer_id
                               for suffix in s.base_suffixes):
            c.error("이 Export 는 이 환경의 ai-deployer 스택이 게시한 것입니다. 방식은 '이 콘솔이 Export 게시'여야 "
                    "합니다.", "infra_mode")
        chosen = s.resolved.get("subnet_ids")
        if chosen and not c.failed and set(chosen) != set(s.lambda_subnet_ids):
            c.error(f"{s.export_name('-PrivateSubnets')} 의 서브넷이 계획의 서브넷과 다릅니다.", "infra_mode")
        c.ok(f"기존 Export {len(s.base_suffixes)}개({s.prefix}-…)가 고른 VPC·엔드포인트와 같습니다.")
        return
    if s.mode != "published":
        c.error("Export 방식을 정하지 않았습니다.", "infra_mode")
        return
    expected = s.expected_exports()
    present = 0
    for suffix in s.base_suffixes:
        name = s.export_name(suffix)
        export = s.exports.get(name)
        if not isinstance(export, dict):
            continue
        present += 1
        value = str(export.get("value") or "")
        if not s.own_export(name):
            c.error(f"{name} 를 다른 스택이 이미 내고 있습니다.", "infra_prefix")
        elif suffix == "-PrivateSubnets":
            if set(value.split(",")) != set(s.lambda_subnet_ids):
                c.error(f"{name} 의 서브넷이 입력과 다릅니다 (스택이 있는 동안에는 바꿀 수 없습니다).",
                        "network.subnet_ids")
        elif value != expected[suffix]:
            c.error(f"{name} 의 값이 고른 DB 와 다릅니다 (스택이 있는 동안에는 바꿀 수 없습니다).",
                    "databases")
    # 쓰지 않는 엔진의 endpoint 를 이 접두사로 누가 이미 내고 있어도 상관없다: 이 배포는 그 Export 를 만들지도 읽지도 않는다
    if present:
        c.ok(f"이 콘솔이 게시한 Export {len(s.base_suffixes)}개가 입력과 같습니다.")
    else:
        c.ok(f"{contract.stack_name(s.env, contract.DEPLOYER_KEY)} 스택이 {s.prefix}-… Export "
             f"{len(s.base_suffixes)}개를 게시합니다.")


def _p08(c: _Check, s: _State) -> None:
    chosen = s.inputs.get("databases") or {}
    if not s.engines and s.monitoring:
        c.ok("조치 계정을 만들 DB 를 고르지 않았습니다. 모니터링 계정으로 진단만 하고, 조치는 하지 않습니다.")
        return
    if not s.engines:
        c.error("엔진을 하나 이상 써야 합니다. 쓰는 엔진의 DB 를 고르세요.", "engines")
    for engine in s.engines:
        label, field = ENGINE_LABELS[engine], f"databases.{engine}"
        db = s.selected[engine]
        if not chosen.get(engine):
            c.error(f"{label} DB 를 고르지 않았습니다. 이 엔진을 쓰지 않으면 '사용 안 함' 으로 두세요.", field)
            continue
        if not db:
            c.error(f"{label}: {chosen.get(engine)} 을(를) 찾지 못했습니다.", field)
            continue
        name = db["identifier"]
        if engine == "sqlserver":
            if db.get("kind") != "rds_instance":
                c.error(f"{name}: RDS SQL Server 인스턴스가 아닙니다.", field)
        elif db.get("kind") not in ("aurora_cluster", "rds_instance"):
            c.error(f"{name}: Aurora 가 아닌 다중 AZ DB 클러스터입니다. {label} 은 Aurora 클러스터와 RDS 인스턴스를 지원합니다.", field)
        if db.get("status") != "available":
            c.error(f"{name}: 상태가 available 이 아닙니다 ({db.get('status') or '알 수 없음'}).", field)
        if db.get("port") != contract.ENGINE_PORTS[engine]:
            c.error(f"{name}: 기본 포트 {contract.ENGINE_PORTS[engine]} 이 아닙니다 ({db.get('port')}).", field)
        if not db.get("endpoint"):
            c.error(f"{name}: 엔드포인트가 없습니다.", field)
        if engine == "postgresql" and db.get("kind") in ("aurora_cluster", "rds_instance"):
            major = _major(db.get("engine_version"))
            if major is None or major < contract.POSTGRESQL_MIN_MAJOR:
                c.error(f"{name} (버전 {db.get('engine_version') or '알 수 없음'}): {POSTGRESQL_MESSAGE}.", field)
    # 추가 조치 대상 (같은 엔진의 다른 DB): 엔진마다 고른 DB 와 같은 조건을 본다
    for engine, db, name, _ in s.extras:
        field = "more_action_dbs"
        if not db:
            c.error(f"추가로 고른 DB {name} 을(를) 찾지 못했습니다.", field)
            continue
        label = ENGINE_LABELS[engine]
        if db.get("kind") not in ("aurora_cluster", "rds_instance"):
            c.error(f"{name}: Aurora 가 아닌 다중 AZ DB 클러스터입니다. {label} 은 Aurora 클러스터와 RDS 인스턴스를 지원합니다.", field)
        if db.get("status") != "available":
            c.error(f"{name}: 상태가 available 이 아닙니다 ({db.get('status') or '알 수 없음'}).", field)
        if db.get("port") != contract.ENGINE_PORTS[engine]:
            c.error(f"{name}: 기본 포트 {contract.ENGINE_PORTS[engine]} 이 아닙니다 ({db.get('port')}).", field)
        if not db.get("endpoint"):
            c.error(f"{name}: 엔드포인트가 없습니다.", field)
        if engine == "postgresql":
            major = _major(db.get("engine_version"))
            if major is None or major < contract.POSTGRESQL_MIN_MAJOR:
                c.error(f"{name} (버전 {db.get('engine_version') or '알 수 없음'}): {POSTGRESQL_MESSAGE}.", field)
    extra_rows = [db for _, db, _, _ in s.extras if db]
    if s.selected and all(s.selected.values()):
        vpcs = sorted({str(db.get("vpc_id")) for db in [*s.selected.values(), *extra_rows]})
        if len(vpcs) != 1 or not s.db_vpc:
            c.error(f"고른 DB 가 한 VPC 에 있어야 합니다 (확인한 VPC: {_names(vpcs)}).", "databases")
    unused = [ENGINE_LABELS[engine] for engine in contract.ENGINES if engine not in s.engines]
    c.ok(f"고른 DB {len(s.selected) + len(s.extras)}개가 available 이고 기본 포트를 쓰며 한 VPC 에 있습니다."
         + (f" 그중 {len(s.extras)}개는 같은 엔진에 더 고른 DB 입니다." if s.extras else "")
         + (f" 쓰지 않는 엔진: {_names(unused)}." if unused else ""))


def _p09(c: _Check, s: _State) -> None:
    field = "network.subnet_ids"
    ids = s.lambda_subnet_ids
    if not s.db_vpc:
        c.error("DB 의 VPC 가 정해지지 않아 서브넷을 확인할 수 없습니다.", field)
        return
    if not ids:
        c.error("Lambda 를 둘 서브넷이 없습니다.", field)
        return
    rows = []
    for subnet_id in ids:
        subnet = s.subnets.get(subnet_id)
        if not subnet or subnet.get("vpc_id") != s.db_vpc:
            c.error(f"{subnet_id}: DB VPC({s.db_vpc})의 서브넷이 아닙니다.", field)
            continue
        rows.append(subnet)
        if subnet.get("route") == "igw":
            c.error(f"{subnet_id}: 기본 경로가 인터넷 게이트웨이입니다. 프라이빗 서브넷이어야 합니다.", field)
        elif subnet.get("route") not in ("nat", "other"):
            c.error(f"{subnet_id}: 기본 경로가 없습니다. NAT 게이트웨이로 나가는 경로가 필요합니다.", field)
    networks = [_network(row.get("cidr")) for row in rows]
    for engine, db in s.selected.items():
        for subnet_id in db.get("subnet_ids") or []:
            subnet = s.subnets.get(subnet_id)
            if not subnet:
                c.error(f"{ENGINE_LABELS[engine]} 의 DB 서브넷 {subnet_id} 을(를) 읽지 못했습니다.", field)
            else:
                networks.append(_network(subnet.get("cidr")))
    blocks = [_network(block) for block in (s.facts.get("vpcs") or {}).get(s.db_vpc, {}).get("cidrs") or []]
    holding = [str(block) for block in blocks if block is not None
               and all(n is not None and n.version == block.version and n.subnet_of(block) for n in networks)]
    wanted = s.resolved.get("vpc_cidr")
    if wanted and wanted not in holding:
        c.error(f"VPC CIDR {wanted} 이 Lambda 서브넷과 DB 서브넷을 모두 담지 않습니다. Lambda 의 DB 포트 아웃바운드는 "
                "이 CIDR 하나로 제한됩니다.", field)
    elif not wanted and not holding:
        c.error("Lambda 서브넷과 DB 서브넷을 모두 담는 VPC CIDR 블록이 없습니다. 여러 CIDR 블록에 걸친 배치는 "
                "지원하지 않습니다.", field)
    zones = {row.get("az") for row in rows}
    if rows and (len(rows) == 1 or len(zones) == 1):
        c.warning("Lambda 서브넷이 한 가용 영역에만 있습니다. 그 영역에 장애가 나면 조사와 조치가 멈춥니다.", field)
    c.ok(f"서브넷 {len(ids)}개가 DB VPC 의 프라이빗 서브넷입니다.")


def _p10(c: _Check, s: _State) -> None:
    field = "network.subnet_ids"
    cidrs = []
    for subnet_id in s.lambda_subnet_ids:
        subnet = s.subnets.get(subnet_id)
        if not subnet or not subnet.get("cidr"):
            c.error(f"서브넷 {subnet_id} 의 CIDR 을 읽지 못했습니다.", field)
        else:
            cidrs.append(subnet["cidr"])
    if not s.lambda_subnet_ids:
        c.error("Lambda 서브넷이 정해지지 않았습니다.", field)
    groups = s.facts.get("security_groups") or {}
    missing = []
    for engine in s.engines:
        db = s.selected[engine]
        if not db:
            c.error(f"{ENGINE_LABELS[engine]} DB 가 정해지지 않았습니다.", f"databases.{engine}")
            continue
        group_ids = db.get("security_group_ids") or []
        unread = [g for g in group_ids if g not in groups]
        if not group_ids or unread:
            c.error(f"{db['identifier']} 의 보안 그룹을 읽지 못했습니다.", f"databases.{engine}")
            continue
        rules = [rule for g in group_ids for rule in groups[g].get("ingress") or []]
        port = contract.ENGINE_PORTS[engine]
        for cidr in cidrs:
            if not admits(rules, port, cidr):
                missing.append(f"{' 또는 '.join(group_ids)} ← tcp {port} {cidr}")
    for engine, db, name, _ in s.extras:        # 추가 조치 대상: 부트스트랩 · 진단 · 조치 Lambda 가 이 DB 에도 접속한다
        if not db:
            continue                            # 찾지 못한 DB 는 '대상 DB' 점검이 알린다
        group_ids = db.get("security_group_ids") or []
        if not group_ids or [g for g in group_ids if g not in groups]:
            c.error(f"{name} 의 보안 그룹을 읽지 못했습니다.", "more_action_dbs")
            continue
        rules = [rule for g in group_ids for rule in groups[g].get("ingress") or []]
        port = contract.ENGINE_PORTS[engine]
        for cidr in cidrs:
            if not admits(rules, port, cidr):
                missing.append(f"{' 또는 '.join(group_ids)} ← tcp {port} {cidr}")
    if missing:
        c.error(f"DB 보안 그룹에 Lambda 서브넷을 받는 인바운드 규칙이 없습니다 (콘솔은 규칙을 추가하지 않습니다). "
                f"필요한 규칙 {len(missing)}개: {'; '.join(missing)}. 또는 2단계 네트워크에서 이 서브넷을 빼세요.", field)
    if not s.engines:
        c.ok("조치 계정을 만들 DB 가 없습니다. 모니터링하는 DB 의 보안 그룹은 '모니터링 대상' 점검이 봅니다.")
    elif s.extras:
        c.ok(f"고른 DB {len(s.engines) + len(s.extras)}개의 보안 그룹이 모두 Lambda 서브넷을 허용합니다.")
    elif len(s.engines) == 1:
        c.ok(f"{ENGINE_LABELS[s.engines[0]]} DB 의 보안 그룹이 Lambda 서브넷을 허용합니다.")
    else:
        c.ok(f"{len(s.engines)}개 엔진 모두 Lambda 서브넷을 허용합니다.")


def _p11(c: _Check, s: _State) -> None:
    chosen = s.inputs.get("master_secrets") or {}
    secrets = {row.get("name"): row for row in s.facts.get("secrets") or []}
    typed = set(s.resolved.get("typed_secrets") or [])
    for engine in s.engines:
        label, field = ENGINE_LABELS[engine], f"master_secrets.{engine}"
        name = chosen.get(engine)
        if not name:
            c.error(f"{label} 마스터 시크릿을 고르지 않았습니다.", field)
            continue
        if not contract.secret_name_allowed(name, s.env):
            c.error(f"{label}: 마스터 시크릿으로 쓸 수 없는 이름입니다 ({str(name)[:80]}). 에이전트 계정 시크릿과 "
                    "이 환경의 시크릿은 고를 수 없습니다.", field)
            continue
        row = secrets.get(name)
        if not row or not row.get("arn"):
            c.error(f"{label}: 시크릿 {name} 을(를) 찾지 못했습니다.", field)
            continue
        if row.get("deleted"):
            c.error(f"{label}: 시크릿 {name} 은(는) 삭제가 예약돼 있습니다.", field)
        if row.get("kms") not in ("default", "aws-managed"):
            c.error(f"{label}: 시크릿 {name} 이(가) 고객 관리 KMS 키로 암호화돼 있습니다. 부트스트랩 Lambda 역할에는 "
                    "그 키의 복호화 권한이 없습니다.", field)
        managed = (s.selected.get(engine) or {}).get("managed_master_secret")
        if row.get("source") == "typed" or name in typed:
            c.warning(f"부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: `{name}` (후보 목록에 없는, 직접 입력한 "
                      "이름입니다).", field)
        elif row.get("engine") not in (None, engine):
            c.warning(f"{label}: {name} 은(는) 다른 엔진의 마스터 시크릿으로 보입니다.", field)
        elif managed and managed != name:
            c.warning(f"{label}: 고른 DB 의 마스터 암호는 RDS 가 관리하는 시크릿 {managed} 에 있습니다. "
                      f"{name} 의 암호는 맞지 않을 수 있습니다.", field)
        elif row.get("source") in ("rds-managed", "rds-owned") and managed != name:
            c.warning(f"{label}: {name} 은(는) RDS 가 다른 DB 에 붙여 관리하는 시크릿입니다. 고른 "
                      "DB 의 암호가 아닐 수 있습니다.", field)
    for engine, db, identifier, name in s.extras:      # 추가 조치 대상의 마스터 시크릿: 같은 조건
        field = "more_action_dbs"
        if not name:
            c.error(f"{identifier}: 마스터 시크릿을 고르지 않았습니다.", field)
            continue
        if not contract.secret_name_allowed(name, s.env):
            c.error(f"{identifier}: 마스터 시크릿으로 쓸 수 없는 이름입니다 ({str(name)[:80]}). 에이전트 계정 시크릿과 "
                    "이 환경의 시크릿은 고를 수 없습니다.", field)
            continue
        row = secrets.get(name)
        if not row or not row.get("arn"):
            c.error(f"{identifier}: 시크릿 {name} 을(를) 찾지 못했습니다.", field)
            continue
        if row.get("deleted"):
            c.error(f"{identifier}: 시크릿 {name} 은(는) 삭제가 예약돼 있습니다.", field)
        if row.get("kms") not in ("default", "aws-managed"):
            c.error(f"{identifier}: 시크릿 {name} 이(가) 고객 관리 KMS 키로 암호화돼 있습니다. 부트스트랩 Lambda 역할에는 "
                    "그 키의 복호화 권한이 없습니다.", field)
        managed = (db or {}).get("managed_master_secret")
        if row.get("source") == "typed" or name in typed:
            c.warning(f"부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: `{name}` (후보 목록에 없는, 직접 입력한 "
                      "이름입니다).", field)
        elif engine and row.get("engine") not in (None, engine):
            c.warning(f"{identifier}: {name} 은(는) 다른 엔진의 마스터 시크릿으로 보입니다.", field)
        elif managed and managed != name:
            c.warning(f"{identifier}: 이 DB 의 마스터 암호는 RDS 가 관리하는 시크릿 {managed} 에 있습니다. "
                      f"{name} 의 암호는 맞지 않을 수 있습니다.", field)
        # 다른 DB 에도 고른 시크릿: 후보 목록에는 같은 엔진의 다른 DB 것이 함께 나온다 (실환경에서 이 실수로 계정 만들기가
        # "Access denied" 로 실패했다). 두 DB 의 마스터 계정과 암호가 같으면 맞는 선택이므로 막지는 않는다
        pairs = [((s.inputs.get("databases") or {}).get(e), (s.inputs.get("master_secrets") or {}).get(e)) for e in s.engines]
        pairs += [(other, chosen) for _, _, other, chosen in s.extras if other != identifier]
        shared = sorted({other for other, chosen in pairs if other and chosen == name})
        if shared:
            c.warning(f"{identifier}: 마스터 시크릿 {name} 은(는) {_names(shared)} 에도 골랐습니다. 두 DB 의 마스터 "
                      "계정과 암호가 같을 때만 맞습니다. 다르면 bootstrap 단계가 접속 거부로 실패합니다.", field)
    c.info("마스터 시크릿은 ARN 으로만 넘깁니다. 시크릿 값은 username 과 password 를 가진 JSON 이어야 합니다. 값은 열어 보지 않으므로 형식이 다르면 "
           "bootstrap 단계에서 실패합니다.")


def _p12(c: _Check, s: _State) -> None:
    users = s.inputs.get("db_users") or {}
    names = {}
    for role in ("readonly", "action"):
        name = users.get(role)
        if not isinstance(name, str) or not contract.DB_USER_RE.fullmatch(name):
            c.error("DB 계정 이름은 소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다.", f"db_users.{role}")
        else:
            names[role] = name
    if len(names) == 2 and names["readonly"] == names["action"]:
        c.error("읽기 전용 계정과 조치 계정의 이름이 같습니다.", "db_users.action")
    endpoints = {engine: db.get("endpoint") for engine, db in s.selected.items() if db}
    identifiers = {engine: db.get("identifier") for engine, db in s.selected.items() if db}
    # 이전 배포가 같은 DB 에 남긴 계정 (history: 제거된 배포들. 제거가 끝났는데 기록을 옮기지 못한 배포도 여기에 들어 있다)
    for engine, user in model.retained_users(s.history, endpoints, identifiers):
        for role, name in names.items():
            if name == user:
                c.error(f"계정 {name} 은(는) 이전 배포가 {ENGINE_LABELS.get(engine, 'DB')} 에 남겨 둔 계정입니다. "
                        "다른 이름을 쓰거나 남은 계정을 먼저 지우세요.", f"db_users.{role}")
    if not s.engines:
        c.ok("DB 계정을 만들지 않습니다 (조치 계정을 만들 DB 를 고르지 않았습니다).")
        return
    c.ok(f"DB 계정 {_names(names.values())} 을(를) {_names(ENGINE_LABELS[engine] for engine in s.engines)} 에 만듭니다.")


def _p13(c: _Check, s: _State) -> None:
    field = "metrics.amp_workspace_id"
    workspaces = s.facts.get("amp_workspaces") or []
    chosen = s.resolved.get("amp_workspace_id")
    if chosen is None:
        chosen = (s.inputs.get("metrics") or {}).get("amp_workspace_id") or ""
    # 콘솔이 쓰는 워크스페이스: 설치 마법사의 지표 미러(하나일 때) → 별칭이 접두사로 시작하는 첫 워크스페이스 (model.forced_amp_workspace)
    forced_id = model.forced_amp_workspace(s.facts, s.prefix)
    forced = next((w for w in workspaces if w.get("id") == forced_id), None) if forced_id else None
    selected = next((w for w in workspaces if w.get("id") == chosen), None) if chosen else None
    label_mode = (s.inputs.get("metrics") or {}).get("label_mode")
    if selected and selected.get("mirror_of") and label_mode != model.WIZARD_LABEL_MODE:
        c.warning(f"워크스페이스 {selected.get('alias') or chosen} 은(는) EKS {selected.get('mirror_of')} 의 설치 마법사 수집기 지표를 "
                  "받습니다. 그 수집기는 등록한 식별자를 라벨로 붙이므로 지표 라벨 방식을 '설치 마법사 수집기'로 고르지 않으면 "
                  "상태 점검과 조사가 지표를 찾지 못합니다.", "metrics.label_mode")
    if forced and chosen != forced.get("id") and forced.get("mirror_of"):
        c.error(f"설치 마법사가 EKS {forced.get('mirror_of')} 의 지표 미러로 만든 워크스페이스 {forced.get('alias') or forced_id} 가 "
                "있습니다. 콘솔이 그 워크스페이스를 쓰므로 같은 것을 연결해야 합니다.", field)
    elif forced and chosen != forced.get("id"):
        c.error(f"별칭이 접두사 {s.prefix} 로 시작하는 워크스페이스 {forced.get('alias')} 가 있습니다. 콘솔이 그 "
                "워크스페이스를 쓰므로 같은 것을 연결해야 합니다.", field)
    elif chosen and not selected:
        c.error("고른 AMP 워크스페이스를 찾지 못했습니다.", field)
    elif selected and selected.get("status") != "ACTIVE":
        c.error(f"AMP 워크스페이스 {selected.get('alias') or chosen} 의 상태가 ACTIVE 가 아닙니다 "
                f"({selected.get('status') or '알 수 없음'}).", field)
    elif not chosen:
        c.warning("AMP 워크스페이스를 연결하지 않습니다. PromQL 상태 점검과 AMP 도구는 데이터를 돌려주지 않고, "
                  "콘솔의 실시간 상태와 지표 그래프가 비어 있습니다.", field)
    elif not forced and len(model.metrics_mirrors(s.facts)) > 1:
        c.warning("설치 마법사의 지표 미러 워크스페이스가 둘 이상이라 콘솔이 하나를 고르지 못합니다. 고른 워크스페이스 "
                  f"{selected.get('alias') or chosen} 은(는) 진단 Lambda 에만 연결되고 콘솔의 실시간 상태와 지표 그래프는 "
                  "비어 있습니다.", field)
    elif not forced:
        c.warning(f"워크스페이스 {selected.get('alias') or chosen} 의 별칭이 접두사 {s.prefix} 로 시작하지 않습니다. "
                  "진단 Lambda 에만 연결되고 콘솔의 실시간 상태와 지표 그래프는 비어 있습니다.", field)
    elif selected.get("mirror_of"):
        c.ok(f"EKS {selected.get('mirror_of')} 의 지표 미러 워크스페이스 {selected.get('alias') or chosen} 을(를) 연결합니다 "
             "(콘솔도 이 워크스페이스를 씁니다).")
    else:
        c.ok(f"AMP 워크스페이스 {selected.get('alias') or chosen} 을(를) 연결합니다 (콘솔도 이 워크스페이스를 씁니다).")


def _p14(c: _Check, s: _State) -> None:
    if s.facts.get("agentcore_types_available") is True:
        c.ok("이 리전에서 AgentCore 리소스 유형(Gateway, GatewayTarget, Harness)을 쓸 수 있습니다.")
    else:
        c.error(f"리전 {s.facts.get('region') or s.ctx.get('region') or ''} 의 CloudFormation 에 "
                "AWS::BedrockAgentCore::Gateway, GatewayTarget, Harness 유형이 없습니다.")


def _p15(c: _Check, s: _State) -> None:
    field = "approval.iam_role_names"
    names = (s.inputs.get("approval") or {}).get("iam_role_names") or []
    host_role = s.env + HOST_ROLE_SUFFIX
    if s.web:
        cognito = s.ctx.get("cognito") or {}
        if not cognito.get("user_pool_id") or not cognito.get("client_id"):
            c.error("콘솔 설정에 Cognito 사용자 풀 ID 와 클라이언트 ID 가 없습니다. 웹 승인은 Cognito 승인자 "
                    "그룹으로 이루어집니다.")
    elif not names:
        c.error("로컬 모드에서는 승인할 수 있는 IAM 역할 이름이 하나 이상 필요합니다.", field)
    bad = [n for n in names if not isinstance(n, str) or not contract.ROLE_NAME_RE.fullmatch(n)]
    if bad:
        c.error("쉼표가 들어간 역할 이름은 승인자 목록에 쓸 수 없습니다. 역할 이름은 영문·숫자와 +=.@_- 만 씁니다.",
                field)
    forbidden = {host_role} | ({s.identity.get("role_name")} if s.web else set())
    if any(n in forbidden for n in names):
        c.error(f"콘솔 호스트 역할({host_role})은 승인자가 될 수 없습니다.", field)
    prefixes = s.resolved.get("approver_prefixes")
    if not isinstance(prefixes, list) or not prefixes or not all(isinstance(p, str) for p in prefixes):
        c.error("승인자 접두사 목록이 비어 있습니다. 비어 있으면 계정의 모든 주체가 승인할 수 있게 됩니다.", field)
    else:
        parsed = [p.strip() for p in ",".join(prefixes).split(",") if p.strip()]      # 고정 파서와 같은 분리
        shaped = all(p.endswith("/") and re.fullmatch(r"arn:[a-z0-9-]+:sts::\d{12}:assumed-role/"
                                                      + contract.ROLE_NAME_RE.pattern + "/", p) for p in prefixes)
        wanted = sorted({n for n in names if isinstance(n, str)}) or None
        roles = sorted({p.rstrip("/").rsplit("/", 1)[-1] for p in prefixes})
        closed = not names and s.web and len(roles) == 1 and roles[0] in forbidden      # 거부 목록에도 있는 호스트 역할
        # 이 계정의 역할만: 다른 계정·파티션의 접두사가 섞이면 그 계정의 같은 이름 역할이 승인자가 된다
        head = f"arn:{s.identity.get('partition') or 'aws'}:sts::{s.account_id}:assumed-role/"
        local = bool(s.account_id) and all(p.startswith(head) for p in prefixes)
        if parsed != prefixes or not shaped or not local or not (roles == wanted or closed):
            c.error("승인자 접두사 목록이 입력한 역할 이름과 맞지 않습니다. 각 항목은 이 계정의 "
                    "…:assumed-role/<역할 이름>/ 형태여야 합니다.", field)
    if names:
        c.ok(f"IAM 역할 {_names(names)} 과 Cognito 승인자 그룹이 승인합니다." if s.web
             else f"IAM 역할 {_names(names)} 이(가) 승인합니다.")
    else:
        c.ok("승인은 Cognito 승인자 그룹으로만 이루어집니다 (IAM 승인 경로는 닫혀 있습니다).")


def _p16(c: _Check, s: _State) -> None:
    others = s.facts.get("alarm_rules_enabled") or []
    if s.inputs.get("alarm_trigger") == "ENABLED" and others:
        c.warning(f"켜져 있는 다른 알람 규칙이 있습니다: {_names(others)}. 알람 하나가 조사를 두 번 시작할 수 "
                  "있습니다.", "alarm_trigger")
    elif s.inputs.get("alarm_trigger") == "ENABLED":
        c.ok("알람 자동 시작을 켭니다. 켜져 있는 다른 알람 규칙은 없습니다.")
    else:
        c.ok("알람 자동 시작은 꺼 둡니다.")


_REBUILD_NOTE = ("workflow 는 이 콘솔 릴리스의 소스로 다시 빌드해 배포합니다. 워크스테이션에서 더 새 소스로 배포했다면 "
                 "그 내용이 이 릴리스의 것으로 바뀝니다.")


def _p17_option(c: _Check, s: _State, name: str, planned: dict) -> None:
    """서비스 조사 옵션이 이 배포를 맡은 경우 (도구 스택을 이 콘솔이 만들거나 지운다)."""
    now = model.service_option(model.draft_of(s.inputs) or {}, s.facts, s.ctx, s.record)
    same = all(now.get(key) == planned.get(key) for key in ("mode", "environment", "services"))
    if now["errors"] or not same:
        c.error(f"{name} 스택이나 보고된 서비스의 상태가 입력을 확인한 뒤에 바뀌었습니다. 미리보기를 다시 만드세요.")
        return
    stack = s.stacks.get(contract.APPSIGNALS_KEY)
    group = contract.status_group((stack or {}).get("status")) if _exists(stack) else "absent"
    if group == "in_progress":
        c.error(f"{name}: 다른 작업이 진행 중입니다 ({stack.get('status')}).")
    elif group == "manual":
        c.error(f"{name}: {stack.get('status')} 상태입니다. CloudFormation 에서 먼저 복구해야 합니다.")
    elif planned["mode"] == "remove":
        c.warning("서비스 조사를 끕니다. 애플리케이션 분기를 뺀 workflow 를 배포한 뒤 "
                  f"{name} 스택을 지웁니다. 서비스 대상(svc-…)의 조사는 더 시작할 수 없습니다.")
    else:
        verb = "고치고" if group != "absent" else "만들고"
        c.ok(f"서비스 조사를 켭니다. {name} 스택을 {verb}, 점검을 통과하면 Gateway 에 붙인 뒤 workflow 에 "
             f"애플리케이션 분기를 넣습니다 ({planned['environment']}, 서비스 {len(planned['services'])}개).")


def _p17(c: _Check, s: _State) -> None:
    name = contract.stack_name(s.env, contract.APPSIGNALS_KEY)
    planned = s.resolved.get("app_services") if isinstance(s.resolved.get("app_services"), dict) else {}
    if planned.get("mode") in contract.OPTIONAL_MODES:
        _p17_option(c, s, name, planned)
        return
    if contract.optional_owner(s.stacks, s.env, s.record) == contract.OWNED:
        # 이 콘솔의 도구 스택이 있는데 계획이 그것을 다루지 않는다: 입력을 확인한 뒤에 생겼다
        c.error(f"{name} 스택의 상태가 입력을 확인한 뒤에 바뀌었습니다. 미리보기를 다시 만드세요.")
        return
    state = model.app_signals_state(s.facts)
    case = state["case"]
    if case == "unknown":
        c.error(f"{name} 스택이 있는데, 지금 배포된 workflow 에 애플리케이션 분기가 있는지 확인하지 못했습니다. 모르는 "
                "채로 다시 배포하면 분기가 빠지거나 켜질 수 있으므로 workflow 는 워크스테이션에서 배포하세요.")
        return
    if case == "unpreservable":
        c.error(f"{name} 스택이 있고 배포된 workflow 에 애플리케이션 분기가 있는데, 넘길 환경을 정할 수 없습니다 (Gateway "
                "대상이 꺼져 있거나 환경이 하나가 아닙니다). 여기서 다시 배포하면 분기가 빠지므로 workflow 는 "
                "워크스테이션에서 APP_SIGNALS_ENVIRONMENT 를 지정해 배포하세요.")
        return
    # 계획(입력을 해석한 결과)이 지금과 같은 판단으로 만들어졌는지: 그 사이 상태가 바뀌었으면 넘길 값이 다르다
    if s.resolved.get("app_signals_environment") != state["environment"]:
        c.error(f"{name} 스택이나 workflow 의 상태가 입력을 확인한 뒤에 바뀌었습니다. 미리보기를 다시 만드세요.")
    elif case == "no_stack":
        c.ok(f"{name} 스택이 없습니다. 애플리케이션 분기는 넣지 않습니다.")
    elif case == "first_deploy":
        c.info(f"{name} 스택이 있습니다 (워크스테이션에서 관리). workflow 스택은 처음 만들며 애플리케이션 분기는 넣지 "
               "않습니다. 분기는 워크스테이션의 Application Signals 배포 절차로 켭니다.")
    elif case == "kept":
        c.warning(f"배포된 workflow 에 애플리케이션 분기가 있어 APP_SIGNALS_ENVIRONMENT={state['environment']} 를 넘겨 "
                  f"분기를 그대로 둡니다. {_REBUILD_NOTE}")
    else:       # absent
        c.warning(f"{name} 스택이 있지만 배포된 workflow 에는 애플리케이션 분기가 없습니다. 분기를 넣지 않고 다시 "
                  f"배포합니다 (분기는 워크스테이션의 Application Signals 배포 절차로 켭니다). {_REBUILD_NOTE}")


def _p18(c: _Check, s: _State) -> None:
    unreserved = (s.facts.get("lambda") or {}).get("unreserved_concurrency")
    if not isinstance(unreserved, int) or isinstance(unreserved, bool):
        c.error("Lambda 계정 동시 실행 한도를 읽지 못했습니다.")
        return
    executor = s.stacks.get("executor")
    reserved_already = _exists(executor) and contract.status_group(executor.get("status")) == "complete"
    after = unreserved if reserved_already else unreserved - EXECUTOR_RESERVED_CONCURRENCY
    if after < MIN_UNRESERVED_CONCURRENCY:
        c.error(f"executor 함수에 동시 실행 {EXECUTOR_RESERVED_CONCURRENCY} 를 예약하면 비예약 동시 실행이 {after} 로 "
                f"{MIN_UNRESERVED_CONCURRENCY} 아래가 됩니다 (현재 {unreserved}). 계정 한도를 늘려야 합니다.")
    else:
        c.ok(f"예약 뒤 비예약 동시 실행 {after} (최소 {MIN_UNRESERVED_CONCURRENCY}).")


def _p19(c: _Check, s: _State) -> None:
    if s.monitoring:
        c.ok("조사 대상은 모니터링하는 DB 입니다. 접두사가 같은 다른 리소스는 대상에 들어가지 않습니다.")
        return
    matches = s.facts.get("prefix_matches") or {}
    chosen = set(s.identifiers)
    databases = [name for key in ("clusters", "instances") for name in matches.get(key) or [] if name not in chosen]
    others = list(matches.get("replication_groups") or [])
    # 쓰지 않는 엔진의 DB 는 접두사가 같아도 조사 대상이 아니다 (기반 스택이 그 엔진을 켜지 않으므로 빌드가 뺀다)
    engine_of = {db.get("identifier"): engine for engine in contract.ENGINES
                 for db in (s.facts.get("databases") or {}).get(engine) or [] if isinstance(db, dict)}
    left_out = [name for name in databases if engine_of.get(name) in contract.ENGINES
                and engine_of[name] not in s.engines]
    databases = [name for name in databases if name not in left_out]
    if databases:
        c.warning(f"접두사 {s.prefix} 로 시작하는 다른 DB 도 조사 대상에 들어갑니다: {_names(databases)}. "
                  "에이전트 계정은 고른 DB 에만 만들어지므로 이 대상의 조사는 접속에 실패합니다.")
    if left_out:
        c.info(f"접두사가 같지만 쓰지 않는 엔진의 DB 는 조사 대상에 넣지 않습니다: {_names(left_out)}.")
    if others:
        c.info(f"접두사가 같은 복제 그룹도 조사 대상에 들어갑니다: {_names(others)}.")
    c.ok(f"접두사 {s.prefix} 에 걸리는 다른 리소스가 없습니다.")


def _p20(c: _Check, s: _State) -> None:
    previous = (s.record or {}).get("inputs")
    if not s.existing_keys:
        c.ok("스택이 없어 모든 입력을 정할 수 있습니다.")
        return
    if not isinstance(previous, dict):
        # 스택은 있는데 대조할 입력 기록이 없다 (기록이 없거나 입력 없이 가져온 배포): 같다고 볼 근거가 없다
        c.error("스택이 있는데 이 콘솔에 배포 입력 기록이 없어 바꿀 수 없는 입력을 대조할 수 없습니다. 입력 없이 "
                "가져온 배포는 다시 실행할 수 없고 연결과 제거만 됩니다.")
        return
    changed = [f"engines.{engine}" for engine in contract.ENGINES
               if (engine in model.enabled_engines(previous)) != (engine in s.engines)]
    for group in ("databases", "master_secrets", "db_users"):
        before, now = previous.get(group) or {}, s.inputs.get(group) or {}
        changed += [f"{group}.{key}" for key in sorted(set(before) | set(now)) if before.get(key) != now.get(key)]
    recorded_mode = s.record.get("infra_mode") or previous.get("infra_mode")
    recorded_prefix = s.record.get("infra_prefix") or previous.get("infra_prefix")
    if recorded_mode != s.mode:
        changed.append("infra_mode")
    if recorded_prefix != s.prefix:
        changed.append("infra_prefix")
    if s.mode == "published":
        before = (previous.get("network") or {}).get("subnet_ids") or []
        now = (s.inputs.get("network") or {}).get("subnet_ids") or []
        if set(before) != set(now):
            changed.append("network.subnet_ids")
    if changed:
        c.error(f"스택이 있는 동안에는 바꿀 수 없는 입력이 기록과 다릅니다: {_names(changed)}. 바꾸려면 먼저 "
                "제거해야 합니다.", changed[0])
    else:
        c.ok("바꿀 수 없는 입력이 기록된 배포와 같습니다.")


def _p21(c: _Check, s: _State) -> None:
    running = s.facts.get("running_executions")
    if isinstance(running, int) and running > 0:
        c.warning(f"{s.env}-incident 에 실행 중인 조사가 {running}건 있습니다. 다시 배포하면 실행 중에 Lambda 코드와 "
                  "상태 머신이 바뀔 수 있습니다.")
    else:
        c.ok("실행 중인 조사가 없습니다.")


def _p22(c: _Check, s: _State) -> None:
    console_prefix = s.ctx.get("console_infra_prefix")
    if s.monitoring:
        # 조사 대상을 접두사로 찾지 않는다: 접두사가 콘솔을 시작할 때의 값과 달라도 대상은 같다
        c.ok("조사 대상을 접두사로 찾지 않으므로, 접두사가 콘솔을 시작할 때의 값과 달라도 조사 대상은 같습니다.")
        return
    if s.prefix and s.prefix != console_prefix:
        c.warning(f"접두사 {s.prefix} 가 콘솔을 시작할 때의 접두사({console_prefix or '없음'})와 다릅니다. 중앙 관리의 "
                  "인시던트 보기는 시작할 때의 접두사를 계속 쓰므로 대상이 보이지 않을 수 있습니다.")
    c.ok("접두사를 따로 읽는 화면(중앙 관리의 인시던트 보기)과 맞습니다.")


# ───────────────────────────── 제거 전 확인 ─────────────────────────────
def _r01(c: _Check, s: _State) -> None:
    for key in s.existing_keys:
        if s.owners[key] != contract.OWNED:
            c.error(f"{contract.stack_name(s.env, key)}: {_OWNERSHIP_TEXT[s.owners[key]]}.")
    if c.failed:
        c.error("이 콘솔이 배포하지 않은 스택이 섞여 있어 제거 전체를 하지 않습니다.")
    elif not s.existing_keys:
        c.ok("지울 스택이 없습니다.")
    else:
        # 여기서 세는 것은 배포마다 반드시 있는 스택(배포 전용 역할 + 다섯)이다. 서비스 조사 도구 스택은 고른 배포에만 있고
        # 삭제 순서에는 함께 나오므로, 숫자가 달라 보이지 않게 무엇을 센 것인지 적는다 (2026-12-06 워크샵 실습에서 6개 / 7개)
        tool = contract.optional_owner(s.stacks, s.env, s.record) == contract.OWNED
        c.ok(f"기본 스택 {len(s.existing_keys)}개는 모두 이 콘솔이 배포했습니다"
             + (" (이 콘솔이 만든 서비스 조사 도구 스택 1개도 함께 지웁니다)." if tool else "."))


def _r02(c: _Check, s: _State) -> None:
    running = s.facts.get("running_executions")
    if isinstance(running, int) and running > 0:
        c.error(f"{s.env}-incident 에 실행 중인 조사가 {running}건 있습니다. 끝나거나 중지된 뒤에 제거하세요.")
    else:
        c.ok("실행 중인 조사가 없습니다.")


def _r03(c: _Check, s: _State) -> None:
    removal = {contract.stack_name(s.env, key) for key in contract.MANAGED_KEYS}
    appsignals = contract.stack_name(s.env, contract.APPSIGNALS_KEY)
    flagged = set()
    if _exists(s.stacks.get(contract.APPSIGNALS_KEY)):
        owner = contract.optional_owner(s.stacks, s.env, s.record)
        if owner == contract.OWNED:
            removal.add(appsignals)          # 이 콘솔이 만든 도구 스택: 이번 제거가 맨 먼저 지운다
        elif owner == contract.UNCLAIMED:
            flagged.add(appsignals)
            c.error(f"{appsignals} 스택이 gateway 와 bootstrap 의 Export 를 가져가는데 "
                    f"{_OWNERSHIP_TEXT[contract.UNCLAIMED]}.")
        else:
            flagged.add(appsignals)
            c.error(f"{appsignals} 스택이 gateway 와 bootstrap 의 Export 를 가져갑니다. 이 콘솔이 만든 스택이 아니므로 "
                    f"만든 쪽(워크스테이션)에서 먼저 지우세요 ({APPSIGNALS_REMOVE_COMMAND}).")
    ids = {s.stacks[key].get("stack_id") for key in s.existing_keys} - {None}
    outside: dict[str, list[str]] = {}
    for name in sorted(n for n, export in s.exports.items()
                       if isinstance(export, dict) and export.get("stack_id") in ids):
        try:
            importers = s.probes.importers(name)
        except Exception as exc:
            text = getattr(exc, "text", None)       # discovery.AwsError 의 "<연산>: <오류 코드>" 모양일 때만 싣는다
            safe = isinstance(text, str) and _AWS_ERROR_TEXT_RE.fullmatch(text)
            c.error(f"Export {name} 를 가져가는 스택을 확인하지 못했습니다 ({text if safe else type(exc).__name__}).")
            return
        for importer in importers or []:
            if importer not in removal and importer not in flagged:
                outside.setdefault(str(importer), []).append(name)
    for importer, names in sorted(outside.items()):
        c.error(f"{importer} 스택이 Export {_names(names, 3)} 를 가져갑니다. 그 스택을 먼저 지워야 합니다.")
    c.ok("지울 스택의 Export 를 가져가는 다른 스택이 없습니다.")


def _r04(c: _Check, s: _State) -> None:
    for key in s.existing_keys:
        status = s.stacks[key].get("status")
        if contract.status_group(status) == "in_progress":
            c.error(f"{contract.stack_name(s.env, key)}: 다른 작업이 진행 중입니다 ({status}).")
    c.ok("진행 중인 스택 작업이 없습니다.")


def _r05(c: _Check, s: _State) -> None:
    for key in s.existing_keys:
        status = s.stacks[key].get("status")
        if contract.status_group(status) == "manual":
            c.error(f"{contract.stack_name(s.env, key)}: {status} 상태입니다. CloudFormation 에서 먼저 복구해야 합니다.")
    c.ok("수동 복구가 필요한 스택이 없습니다.")


def _r06(c: _Check, s: _State) -> None:
    rule = s.facts.get("alarm_rule")
    if not rule:
        c.ok("알람 자동 시작 규칙이 없습니다.")
    elif rule.get("state") == "DISABLED":
        c.ok(f"알람 규칙 {rule.get('name')} 은(는) 꺼져 있습니다.")
    else:
        # field: 고치는 곳은 배포 마법사의 알람 자동 시작이다 (제거 화면이 그 단계로 가는 링크를 붙인다)
        c.error(f"알람 규칙 {rule.get('name')} 이(가) 켜져 있습니다 ({rule.get('state') or '상태 알 수 없음'}). 스택을 "
                "지우는 동안 알람이 조사를 시작할 수 있으므로, 먼저 알람 자동 시작을 끄고 다시 배포한 뒤 제거하세요.",
                "alarm_trigger")


def _p23(c: _Check, s: _State) -> None:
    """조사 대상 (모니터링하는 DB): 무엇을 조사하는지, DB 에 직접 접속할 수 있는지."""
    found = s.monitored
    if not found.get("usable"):
        c.error(str(found.get("reason") or "이 콘솔이 모니터링하는 DB 가 없습니다. 먼저 '설치 · 배포' 에서 모니터링할 DB 를 "
                                           "등록하세요."), "target_source")
        return
    rows = (found.get("summary") or {}).get("targets") or []
    excluded = (found.get("summary") or {}).get("excluded") or []
    direct = [row["id"] for row in rows if row.get("direct_sql")]
    # 모니터링하는 DB 의 보안 그룹이 Lambda 서브넷을 받는지 (콘솔은 규칙을 추가하지 않는다). 받지 않으면 DB 직접 조회만 실패한다
    groups, entries = s.facts.get("security_groups") or {}, (found.get("doc") or {}).get("targets") or {}
    cidrs = [(s.subnets.get(subnet_id) or {}).get("cidr") for subnet_id in s.lambda_subnet_ids]
    closed = []
    for target_id in direct:
        entry = entries.get(target_id) or {}
        group_ids = [g for g in entry.get("security_group_ids") or [] if g in groups]
        rules = [rule for g in group_ids for rule in groups[g].get("ingress") or []]
        if entry.get("port") and group_ids and any(cidr and not admits(rules, entry["port"], cidr) for cidr in cidrs):
            closed.append(target_id)
    if closed:
        c.warning(f"보안 그룹이 Lambda 서브넷을 받지 않는 DB 가 있습니다: {_names(closed)}. 이 DB 는 AWS 지표 · 로그로만 조사합니다 "
                  "(DB 직접 조회는 실패합니다). 콘솔은 보안 그룹을 바꾸지 않습니다.", "network.subnet_ids")
    collectors = found.get("collectors") or {}
    if collectors.get("status") == "unreadable":
        kept = f"마지막으로 읽은 {collectors['count']}개를 목록에 넣었습니다" if collectors.get("count") else \
            "자동 발견으로 붙은 DB 는 이번 목록에 없습니다"
        c.warning(f"{collectors.get('reason') or '모니터링 클러스터에서 수집기 목록을 읽지 못했습니다.'} {kept}. "
                  "콘솔이 주기적으로 다시 읽어 목록을 고칩니다.")
    flagged = [row["id"] for row in rows if row.get("warnings") and row["id"] not in closed]
    if flagged:
        c.info(f"조사 방식에 제한이 있는 대상: {_names(flagged)}. 미리보기의 대상 표에 이유가 있습니다.")
    if excluded:
        c.info(f"모니터링에 등록돼 있지만 조사 대상이 아닌 것 {len(excluded)}개: {_names([item['name'] for item in excluded])}. "
               "미리보기에 이유가 있습니다.")
    c.ok(f"모니터링하는 DB {len(rows)}개가 조사 대상입니다 (DB 직접 조회 {len(direct)}개, AWS 지표 · 로그만 {len(rows) - len(direct)}개). "
         "모니터링 대상이 바뀌면 다시 배포하지 않아도 따라갑니다.")


_DEPLOY_CHECKS = (
    ("P01", "실행 자격 증명", _p01), ("P02", "호스트 도구와 배포 파일", _p02), ("P03", "PyPI 연결", _p03),
    ("P04", "스택 상태와 소유", _p04), ("P05", "이름 충돌", _p05), ("P06", "검색 접두사와 Export 방식", _p06),
    ("P07", "기반 Export", _p07), ("P08", "대상 DB", _p08), ("P09", "Lambda 서브넷", _p09),
    ("P10", "DB 보안 그룹 인바운드", _p10), ("P11", "마스터 시크릿", _p11), ("P12", "DB 계정 이름", _p12),
    ("P13", "지표 원본 (AMP)", _p13), ("P14", "AgentCore 리소스 유형", _p14), ("P15", "승인 설정", _p15),
    ("P16", "알람 자동 시작", _p16), ("P17", "서비스 조사 (Application Signals)", _p17),
    ("P18", "Lambda 동시 실행 한도", _p18),
    ("P19", "접두사에 걸리는 다른 리소스", _p19), ("P20", "바꿀 수 없는 입력", _p20), ("P21", "실행 중인 조사", _p21),
    ("P22", "접두사를 따로 읽는 화면", _p22),
)
_REMOVAL_CHECKS = (
    ("R01", "제거 대상 스택의 소유", _r01), ("R02", "실행 중인 조사", _r02), ("R03", "Export 를 가져가는 스택", _r03),
    ("R04", "진행 중인 스택 작업", _r04), ("R05", "수동 복구가 필요한 스택", _r05), ("R06", "알람 자동 시작 규칙", _r06),
)


def _evaluate(checks, state: _State) -> list[dict]:
    out = []
    for check_id, title, function in checks:
        check = _Check(check_id, title)
        try:
            function(check, state)
        except Exception as exc:        # 판정하지 못한 항목은 통과시키지 않는다
            check.error(f"이 항목을 확인하지 못했습니다 ({type(exc).__name__}).")
        try:
            account_id = state.account_id
        except Exception:
            account_id = ""
        out.append(check.result(account_id))
    return out


def run(inputs: dict, facts: dict, ctx: dict, record: dict | None, history: list[dict], *, probes=None) -> list[dict]:
    """배포 전 확인 P01–P22 (조사 대상이 모니터링하는 DB 이면 P23 까지). error 가 하나라도 있으면 배포를 시작하지 않는다."""
    state = _State(inputs, facts, ctx, record, history, probes)
    checks = (*_DEPLOY_CHECKS, ("P23", "조사 대상 (모니터링하는 DB)", _p23)) if state.monitoring else _DEPLOY_CHECKS
    return _evaluate(checks, state)


def run_removal(facts: dict, ctx: dict, record: dict, *, probes=None) -> list[dict]:
    """제거 전 확인 R01–R06."""
    return _evaluate(_REMOVAL_CHECKS, _State(None, facts, ctx, record, None, probes))
