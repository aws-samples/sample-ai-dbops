"""AI 스택 배포(aideploy): 마법사 초안의 검증과 해석.

순수 함수만 있다 (표준 라이브러리, 파일·AWS 호출 없음). 브라우저가 보내는 것은 목록에서 고른 이름과 ID 뿐이고,
여기서 그 이름을 엔드포인트·시크릿 ARN·승인자 접두사로 바꾼다. 배포 스크립트의 환경 변수나 스택 파라미터로
넘어갈 값은 모두 contract.VALUE_RE 와 contract.STEP_ENV 로 확인한 뒤에만 돌려준다.

  default_draft   발견한 사실에서 만든 기본 초안
  validate_draft  모양과 패턴 (모양이 틀리면 DraftShapeError, 값이 틀리면 오류 목록)
  resolve         초안 + 사실 → inputs (초안 + "resolved")
  step_variables  단계별 스크립트 변수 (SPEC 5.2)
"""
from __future__ import annotations

import copy
import ipaddress
import re

from . import contract as c

# ── 패턴 (ASCII, fullmatch 로만 쓴다. \w 는 쓰지 않는다: 비 ASCII 글자를 받아들인다) ──
PREFIX_RE = re.compile(r"[a-z][a-z0-9-]{2,39}", re.ASCII)
DB_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,62}", re.ASCII)
SUBNET_RE = re.compile(r"subnet-[0-9a-f]{8,17}", re.ASCII)
VPC_RE = re.compile(r"vpc-[0-9a-f]{8,17}", re.ASCII)
WORKSPACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
REDIS_JOB_RE = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)
HARNESS_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,39}", re.ASCII)
# deployer-stack.yaml 의 엔드포인트 파라미터 AllowedPattern 과 같다 (DNS 이름, 최대 253자)
HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", re.ASCII)
APP_ENVIRONMENT_RE = re.compile(r"eks:[A-Za-z0-9_-]{1,100}/[a-z0-9-]{1,63}", re.ASCII)
ACCOUNT_RE = re.compile(r"[0-9]{12}", re.ASCII)
PARTITION_RE = re.compile(r"aws(?:-[a-z]{2,10}){0,2}", re.ASCII)
MASTER_USER_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}", re.ASCII)
CIDR_RE = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){3}/[0-9]{1,2}", re.ASCII)
COGNITO_GROUP_RE = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)      # 워크플로 템플릿의 AllowedPattern 과 같다
# Secrets Manager 의 시크릿 ARN: …:secret:<이름>-<임의의 6자>
SECRET_ARN_RE = re.compile(r"arn:aws(?:-[a-z]{2,10}){0,2}:secretsmanager:[a-z0-9-]{1,32}:[0-9]{12}:secret:"
                           r"([A-Za-z0-9/_+=.@!-]{1,512})-[A-Za-z0-9]{6}", re.ASCII)

# target_id: 설치 마법사의 수집기 — db_instance 라벨이 등록한 식별자(Aurora 는 클러스터 식별자) 그대로다
LABEL_MODES = ("cluster_endpoint", "per_instance", "target_id")
WIZARD_LABEL_MODE = "target_id"
ALARM_STATES = ("DISABLED", "ENABLED")
# 여섯 스택 가운데 하나라도 있는 동안에는 바꿀 수 없는 입력 (SPEC 3.2 의 "Imm.")
IMMUTABLE_FIELDS = ("engines", "databases", "infra_mode", "infra_prefix", "master_secrets", "db_users", "network")
CANDIDATE_SOURCES = ("rds-managed", "rds-owned", "named")
USABLE_KMS = ("default", "aws-managed")          # Facts 의 secrets[].kms 가운데 쓸 수 있는 것 (SPEC 13.3)
ENDPOINT_EXPORT_SUFFIX = {"postgresql": "-postgresql-cluster-endpoint", "mysql": "-mysql-cluster-endpoint",
                          "sqlserver": "-sqlserver-endpoint"}
MASTER_SECRET_ENV = {"postgresql": "POSTGRESQL_MASTER_SECRET_ARN", "mysql": "MYSQL_MASTER_SECRET_ARN",
                     "sqlserver": "SQLSERVER_MASTER_SECRET_ARN"}
# 비어 있으면 안 되는 변수. 나머지는 선택이고, 빈 값은 넘기지 않는다 (스크립트의 "기존 값 유지" 규칙).
# 엔진별 마스터 시크릿 ARN 은 DB_ENGINES 에 든 엔진의 것만 있어야 한다 (assert_variables 가 따로 본다)
REQUIRED_STEP_ENV = {
    "bootstrap": ("VPC_CIDR", "DB_ENGINES", "READONLY_USERNAME", "ACTION_USERNAME", "RUN_VERSION"),
    "gateway": (), "harness": ("HARNESS_NAME",), "executor": (),
    "workflow": ("ALARM_TRIGGER_STATE", "ALLOWED_APPROVER_PREFIXES", "AMP_LABEL_MODE", "REDIS_JOB"),
}
WEB_REQUIRED_WORKFLOW_ENV = ("COGNITO_USER_POOL_ID", "COGNITO_CLIENT_ID")

MAX_TEXT = 1024
MAX_TOKENS = 50              # 배포 기록의 tokens: 이 콘솔이 이 배포에 낸 요청 id (새것이 뒤, SPEC 13.8)
MAX_SUBNETS = 6
MAX_ROLES = 5
MAX_LIST = 20

_MSG_TYPE = "값의 형식이 올바르지 않습니다."
_MSG_DB_USER = "소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다."
_MSG_COMMA = "쉼표가 들어간 역할 이름은 승인자 목록에 쓸 수 없습니다"
_MSG_HOST_ROLE = "콘솔 호스트 역할은 승인자로 지정할 수 없습니다."
_MSG_IMMUTABLE = "AI 스택이 있는 동안에는 바꿀 수 없는 값입니다. 바꾸려면 먼저 제거하세요."
_MSG_ADOPTED = "가져온 배포는 입력 값 기록이 없어 다시 실행할 수 없습니다. 제거한 뒤 새로 배포하세요."


# ───────────────────────────── 작은 도구 ─────────────────────────────

class DraftShapeError(ValueError):
    """초안의 구조가 틀렸다 (객체가 아님, 모르는 키, 다른 타입, 불리언이 아닌 플래그). API 는 400 으로 답한다.

    errors 는 [{field, message}] 이고, 문장에는 값이 들어가지 않는다.
    """

    def __init__(self, errors: list[dict]):
        super().__init__("draft shape: " + ", ".join(sorted({e["field"] or "(draft)" for e in errors}))[:300])
        self.errors = errors


def _err(field: str, message: str) -> dict:
    return {"field": field, "message": message}


def empty_draft() -> dict:
    return {
        # 쓰는 엔진. false 로 둔 엔진은 DB · 마스터 시크릿을 고르지 않고, 그 엔진의 계정 · 시크릿 · Export 를 만들지 않는다
        "engines": {engine: True for engine in c.ENGINES},
        "databases": {engine: "" for engine in c.ENGINES},
        # 조사 대상을 정하는 곳. prefix: 접두사로 시작하는 DB (예전 방식). monitoring: 이 콘솔이 모니터링하는 DB —
        # 그때 위의 engines · databases 는 "조치 계정을 만들 DB" 이고, 하나도 고르지 않아도 된다 (진단만 한다)
        "target_source": c.TARGET_SOURCES[0],
        "infra_mode": "", "infra_prefix": "",
        "master_secrets": {engine: "" for engine in c.ENGINES},
        "db_users": {"readonly": "", "action": ""},
        "network": {"subnet_ids": []},
        "metrics": {"amp_workspace_id": "", "label_mode": LABEL_MODES[0], "redis_job": "redis"},
        "approval": {"iam_role_names": []},
        "alarm_trigger": ALARM_STATES[0], "notify_email": "", "rerun_db_bootstrap": False,
        # 서비스 조사 (선택): 켜면 이 배포가 서비스 조사 도구 스택을 만들고 워크플로에 애플리케이션 분기를 넣는다.
        # environment 는 eks:<클러스터>/<네임스페이스> 하나, services 는 그 환경에서 조사할 서비스 이름이다
        "app_services": {"enabled": False, "environment": "", "services": []},
        # 같은 엔진의 DB 를 더 조치 대상으로 (모니터링 대상 방식에서만). 두 목록은 같은 순서다: DB 식별자와 그 DB 의
        # 마스터 시크릿 이름. 엔진마다 하나인 위의 databases 와 달리 배포한 뒤에도 더하거나 뺄 수 있다
        # (그 DB 의 계정 시크릿은 부트스트랩 Lambda 가 만들고 지운다)
        "more_action_dbs": {"databases": [], "master_secrets": []},
    }


def enabled_engines(draft: dict | None) -> tuple:
    """초안이 쓰기로 한 엔진 (contract.ENGINES 순서). engines 항목이 없는 예전 초안과 기록은 세 엔진 모두다."""
    return c.enabled_engines(draft)


def draft_of(inputs: dict | None) -> dict | None:
    """inputs (초안 + "resolved") 에서 초안 부분만. 기록과 브라우저에는 이것만 둔다 (ARN 이 없다)."""
    if not isinstance(inputs, dict):
        return None
    return {key: copy.deepcopy(value) for key, value in inputs.items() if key != "resolved"}


def env_snake(env_name: str) -> str:
    return env_name.replace("-", "_")


def harness_name(env_name: str) -> str:
    """HARNESS_NAME: 템플릿 기본값 dbops_agent 는 모든 환경이 함께 쓰므로 항상 환경 이름에서 만든다."""
    base = env_snake(env_name)
    return base if base[:1].isascii() and base[:1].isalpha() else "h_" + base


def default_db_users(env_name: str, generation: int) -> dict:
    """<env_snake>_ro / <env_snake>_act. 두 번째 세대부터 _g<N> 이 붙는다 (이전 계정이 DB 에 남아 있다)."""
    suffix = f"_g{generation}" if generation > 1 else ""
    base = env_snake(env_name)
    if not (base[:1].isascii() and base[:1].isalpha()):
        base = "a_" + base
    base = base[:max(1, min(24, 32 - len("_act") - len(suffix)))]
    return {"readonly": f"{base}_ro{suffix}", "action": f"{base}_act{suffix}"}


def host_role_name(env_name: str) -> str:
    """워크플로 템플릿이 승인 금지 목록에 고정해 둔 콘솔 호스트 역할 이름."""
    return f"{env_name}-console-web"


def scrub(value, account_id: str):
    """문자열 안의 계정 ID 를 *** 로 바꾼다 (dict·list 를 따라 내려간다). 브라우저로 나가는 모든 응답에 쓴다."""
    if not account_id or not isinstance(account_id, str):
        return value
    if isinstance(value, str):
        return value.replace(account_id, "***")
    if isinstance(value, dict):
        return {(k.replace(account_id, "***") if isinstance(k, str) else k): scrub(v, account_id)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, account_id) for v in value]
    return value


def stack_exists(stack: dict | None) -> bool:
    return bool(stack) and c.status_group(stack.get("status")) != "absent"


def recorded_extra_ids(record: dict | None) -> list[str]:
    """이 배포가 지금까지 추가 조치 대상으로 쓴 DB 의 식별자 (기록의 extra_action_dbs). 모양이 다른 항목은 버린다."""
    rows = (record or {}).get("extra_action_dbs")
    names: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        name = row.get("identifier") if isinstance(row, dict) else None
        if isinstance(name, str) and DB_ID_RE.fullmatch(name) and name not in names:
            names.append(name)
    return names


def any_stack_exists(facts: dict | None) -> bool:
    stacks = (facts or {}).get("stacks") or {}
    return any(stack_exists(stacks.get(key)) for key in c.MANAGED_KEYS)


def _export_value(facts: dict, name: str):
    entry = ((facts or {}).get("exports") or {}).get(name)
    if isinstance(entry, dict):
        return entry.get("value")
    return entry if isinstance(entry, str) else None


def _find_database(facts: dict, engine: str, identifier: str) -> dict | None:
    for db in ((facts or {}).get("databases") or {}).get(engine) or []:
        if isinstance(db, dict) and db.get("identifier") == identifier:
            return db
    return None


def _find_secret(facts: dict, name: str) -> dict | None:
    """이름이 같은 시크릿. 후보 목록에 있는 것을 직접 입력한 것보다 먼저 본다."""
    found = None
    for entry in (facts or {}).get("secrets") or []:
        if isinstance(entry, dict) and entry.get("name") == name:
            if entry.get("source") in CANDIDATE_SOURCES:
                return entry
            found = found or entry
    return found


def _valid_prefix(value) -> bool:
    return isinstance(value, str) and bool(PREFIX_RE.fullmatch(value)) and not value.endswith("-")


valid_prefix = _valid_prefix


def default_ai_prefix(env_name: str) -> str:
    """모니터링 대상을 조사하는 배포의 기본 접두사 (기반 Export 의 이름에만 쓴다): 환경 이름."""
    return env_name if _valid_prefix(env_name) else f"ai-{env_name}"[:40].rstrip("-")


def monitoring_of(facts: dict | None) -> dict:
    """facts["monitoring"] (app 이 targets.py 로 만든 요약). 없으면 빈 값."""
    found = (facts or {}).get("monitoring")
    return found if isinstance(found, dict) else {}


def common_prefix(names: list[str]) -> str:
    if not names:
        return ""
    low, high = min(names), max(names)
    size = 0
    while size < len(low) and size < len(high) and low[size] == high[size]:
        size += 1
    return low[:size]


def _taken_exports(prefix: str, facts: dict) -> list[str]:
    exports = (facts or {}).get("exports") or {}
    return [prefix + suffix for suffix in c.BASE_EXPORT_SUFFIXES if prefix + suffix in exports]


def existing_prefixes(selected: dict, facts: dict) -> list[str]:
    """"기존 인프라" 로 쓸 수 있는 접두사: 고른 식별자의 공통 접두사이고, 그 이름의 네트워크 Export 둘과 고른 엔진의
    endpoint Export 가 모두 있으며 값이 선택한 엔드포인트·VPC 와 같다. 긴 것부터. selected 의 키가 쓰는 엔진이다."""
    engines = [engine for engine in c.ENGINES if engine in selected]
    if not engines or any(not selected.get(engine) for engine in engines):
        return []
    vpcs = {selected[engine].get("vpc_id") for engine in engines}
    if len(vpcs) != 1 or None in vpcs:
        return []
    vpc_id = next(iter(vpcs))
    base = common_prefix([selected[engine].get("identifier") or "" for engine in engines])[:40]
    found = []
    for size in range(len(base), 2, -1):
        prefix = base[:size]
        if not _valid_prefix(prefix):
            continue
        if _export_value(facts, prefix + "-VpcId") != vpc_id or not _export_value(facts, prefix + "-PrivateSubnets"):
            continue
        if all(_export_value(facts, prefix + ENDPOINT_EXPORT_SUFFIX[engine]) == selected[engine].get("endpoint")
               and selected[engine].get("endpoint") for engine in engines):
            found.append(prefix)
    return found


def suggested_published(selected: dict, facts: dict, ctx: dict) -> str:
    """"이 콘솔이 Export 게시" 로 바꿀 때 제안할 접두사. 콘솔의 접두사가 공통 접두사이고 비어 있으면 그것,
    아니면 Export 이름이 하나도 없는 가장 긴 공통 접두사 (구분자에서 자른 것을 먼저 본다). 없으면 ""."""
    engines = [engine for engine in c.ENGINES if engine in selected]
    if not engines or any(not selected.get(engine) for engine in engines):
        return ""
    identifiers = [selected[engine].get("identifier") or "" for engine in engines]
    base = common_prefix(identifiers)[:40]
    own = ctx.get("console_infra_prefix")
    if _valid_prefix(own) and all(i.startswith(own) for i in identifiers) and not _taken_exports(own, facts):
        return own
    at_separator = [base[:i] for i in range(len(base), 2, -1) if i == len(base) or base[i] in "-_"]
    at_separator = [p.rstrip("-_") for p in at_separator]
    others = [base[:i] for i in range(len(base), 2, -1)]
    for prefix in [*at_separator, *others]:
        if _valid_prefix(prefix) and not _taken_exports(prefix, facts):
            return prefix
    return ""


def admits(rules, port: int, cidr: str) -> bool:
    """보안 그룹 인바운드 규칙들이 이 CIDR 전체를 이 TCP 포트로 받는지. 기본 서브넷 제안과 사전 확인 P10 이 함께 쓴다.

    tcp 규칙은 포트 범위가 포트를 포함해야 하고, 모든 프로토콜 규칙은 포트를 가리지 않는다. 보안 그룹을 참조하는
    규칙은 세지 않는다 (Lambda 의 보안 그룹은 배포할 때 새로 만들어진다). 규칙 여러 개의 CIDR 은 합쳐서 본다."""
    try:
        target = ipaddress.ip_network(str(cidr), strict=False)
    except ValueError:
        return False
    if target.version != 4:
        return False
    allowed = []
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        if rule.get("protocol") == "tcp":
            low, high = rule.get("from"), rule.get("to")
            if not isinstance(low, int) or not isinstance(high, int) or not low <= port <= high:
                continue
        elif rule.get("protocol") != "all":
            continue
        for source in rule.get("cidrs") or []:
            try:
                network = ipaddress.ip_network(str(source), strict=False)
            except ValueError:
                continue
            if network.version == 4:
                allowed.append(network)
    return any(target.subnet_of(network) for network in ipaddress.collapse_addresses(allowed))


def default_subnets(selected: dict, facts: dict) -> list[str]:
    """"이 콘솔이 Export 게시" 방식에서 기본으로 고를 Lambda 서브넷 (최대 MAX_SUBNETS 개).

    DB VPC 의, NAT 기본 경로가 있는 프라이빗 서브넷 가운데 고른 DB 의 보안 그룹이 이미 받아 주는 것을 먼저 고른다
    (콘솔은 보안 그룹을 바꾸지 않으므로, 받아 주지 않는 서브넷을 고르면 사전 확인 P10 이 배포를 막는다).
    받아 주는 서브넷이 하나도 없을 때만 NAT 경로 서브넷을 기존 ID 순으로 고른다:
    허용되지 않은 서브넷은 사전 확인 P10 이 알려 주고 배포를 막는다.
    """
    facts = facts or {}
    engines = [engine for engine in c.ENGINES if engine in selected] if isinstance(selected, dict) else []
    chosen = [selected.get(engine) for engine in engines]
    if not chosen or not all(isinstance(db, dict) for db in chosen):
        return []
    vpcs = {db.get("vpc_id") for db in chosen}
    if len(vpcs) != 1 or not isinstance(next(iter(vpcs)), str):
        return []
    vpc_id = next(iter(vpcs))
    private = [s for s in facts.get("subnets") or []
               if isinstance(s, dict) and s.get("vpc_id") == vpc_id and s.get("route") == "nat"
               and SUBNET_RE.fullmatch(s.get("id") or "")]
    groups = facts.get("security_groups") or {}

    def admitted(subnet: dict) -> bool:
        for engine in engines:
            db = selected[engine]
            rules = [rule for group in db.get("security_group_ids") or []
                     for rule in ((groups.get(group) or {}).get("ingress") or [])]
            if not admits(rules, c.ENGINE_PORTS[engine], subnet.get("cidr")):
                return False
        return True

    preferred = sorted((s for s in private if admitted(s)), key=lambda s: s["id"])
    candidates = preferred or sorted(private, key=lambda s: s["id"])
    if preferred and preferred[0].get("az"):
        second = next((s for s in preferred[1:] if s.get("az") and s["az"] != preferred[0]["az"]), None)
        if second:
            candidates = [preferred[0], second, *(s for s in preferred[1:] if s is not second)]
    return [s["id"] for s in candidates[:MAX_SUBNETS]]


def prefix_options(databases: dict, facts: dict, ctx: dict, engines=None) -> dict:
    """인벤토리 응답의 "prefixes" (SPEC 4.2): {"existing": [...], "suggested_published": "..."}.

    engines 는 쓰는 엔진이다 (주지 않으면 세 엔진). 쓰는 엔진의 DB 가 모두 정해져야 후보가 나온다."""
    engines = [engine for engine in c.ENGINES if engine in (c.ENGINES if engines is None else engines)]
    selected = {engine: _find_database(facts, engine, (databases or {}).get(engine) or "") for engine in engines}
    return {"existing": existing_prefixes(selected, facts),
            "suggested_published": suggested_published(selected, facts, ctx)}


def metrics_mirrors(facts: dict) -> list[dict]:
    """설치 마법사가 EKS 백엔드의 지표 미러로 표시한(태그 MetricsMirrorOf) ACTIVE 워크스페이스."""
    return [ws for ws in (facts or {}).get("amp_workspaces") or []
            if isinstance(ws, dict) and ws.get("id") and ws.get("mirror_of") and ws.get("status") == "ACTIVE"]


def forced_amp_workspace(facts: dict, infra_prefix: str) -> str:
    """콘솔이 쓰는 워크스페이스 (agent_api.console_workspace 와 같은 규칙). 있으면 배포도 그것을 쓴다.

    지표 미러 가운데 이 콘솔의 설치 마법사가 배포한 EKS(facts["own_cluster"])의 것이 있으면 그것, 아니면 미러가
    하나일 때 그것, 여럿이면 강제하지 않는다(운영자가 고른다). 미러가 없으면 별칭이 접두사로 시작하는 첫 워크스페이스.
    """
    if not infra_prefix:
        return ""
    mirrors = metrics_mirrors(facts)
    if mirrors:
        own = [ws for ws in mirrors if ws.get("mirror_of") == ((facts or {}).get("own_cluster") or None)]
        if len(own) == 1:
            return own[0]["id"]
        return mirrors[0]["id"] if len(mirrors) == 1 else ""
    for ws in (facts or {}).get("amp_workspaces") or []:
        if isinstance(ws, dict) and (ws.get("alias") or "").startswith(infra_prefix) and ws.get("id"):
            return ws["id"]
    return ""


def app_signals_state(facts: dict) -> dict:
    """워크플로의 애플리케이션 분기를 이번 배포가 어떻게 다룰지 (SPEC 2.9).

    → {"mcp_stack": <ENV>-appsignals-mcp 스택이 있는지,
       "case": "no_stack" | "first_deploy" | "absent" | "kept" | "unpreservable" | "unknown",
       "environment": 워크플로 단계에 넘길 APP_SIGNALS_ENVIRONMENT 또는 None,
       "blocked": 여기서 워크플로를 다시 배포하면 안 되는지}

    기준은 지금 배포된 워크플로다 (Facts 의 workflow_app_branch: 상태 머신 정의에 분기가 있는지). MCP 스택의
    파라미터만 보고 정하지 않는다: 다른 팀의 절차에는 "Gateway 대상은 켰지만 워크플로에는 아직(또는 더는) 분기가
    없어야 하는" 구간이 있고, 그때 변수를 넘기면 그쪽의 게이트를 거치지 않고 분기가 켜진다.
      no_stack       MCP 스택이 없다: 변수를 넘기지 않는다
      first_deploy   workflow 스택을 처음 만든다: 넘기지 않는다 (분기는 워크스테이션 절차로 켠다)
      absent         배포된 워크플로에 분기가 없다: 넘기지 않는다
      kept           분기가 있고, MCP 스택이 Gateway 대상을 켠 채 환경을 정확히 하나 (eks:<cluster>/<namespace>) 허용한다:
                     그 환경을 넘겨 분기를 그대로 둔다
      unpreservable  분기가 있는데 넘길 환경을 정할 수 없다: 막는다 (다시 배포하면 분기가 빠진다)
      unknown        분기가 있는지 확인하지 못했다: 막는다
    """
    stacks = (facts or {}).get("stacks") or {}
    stack = stacks.get(c.APPSIGNALS_KEY)
    out = {"mcp_stack": stack_exists(stack), "case": "no_stack", "environment": None, "blocked": False}
    if not out["mcp_stack"]:
        return out
    if not stack_exists(stacks.get("workflow")):
        return {**out, "case": "first_deploy"}
    branch = (facts or {}).get("workflow_app_branch")
    if branch is False:
        return {**out, "case": "absent"}
    if branch is not True:
        return {**out, "case": "unknown", "blocked": True}
    params = stack.get("parameters") or {}
    allowed = params.get("AllowedEnvironments")
    if params.get("EnableGatewayTarget") == "true" and isinstance(allowed, str) and APP_ENVIRONMENT_RE.fullmatch(allowed):
        return {**out, "case": "kept", "environment": allowed}
    return {**out, "case": "unpreservable", "blocked": True}


def service_candidates(facts: dict) -> list[dict] | None:
    """조사 대상으로 고를 수 있는 것: [{"environment", "namespace", "services": [이름]}] (환경 이름순).

    Facts 의 app_services (이 콘솔이 설치한 클러스터에서 Application Signals 에 보고된 서비스) 에서 대상 ID 로 쓸 수 있는
    이름만 남긴다. 조회하지 못했으면 None.
    """
    rows = (facts or {}).get("app_services")
    if not isinstance(rows, list):
        return None
    out = []
    for row in rows:
        environment = row.get("environment") if isinstance(row, dict) else None
        if not isinstance(environment, str) or not c.APP_ENVIRONMENT_RE.fullmatch(environment):
            continue
        names = sorted({name for name in row.get("services") or []
                        if isinstance(name, str) and c.SERVICE_NAME_RE.fullmatch(name)})
        if names:
            out.append({"environment": environment, "namespace": environment.split("/", 1)[1], "services": names})
    return sorted(out, key=lambda row: row["environment"])


def service_choices(facts: dict, ctx: dict, record: dict | None) -> list[dict] | None:
    """마법사가 보여 주고 배포가 받아들이는 조사 대상: 보고된 서비스 + 이 배포가 이미 쓰고 있는 서비스.

    이미 조사 대상으로 쓰고 있는 서비스는 지금 보고가 없어도 그대로 둘 수 있다 (요청이 한동안 없던 서비스가 목록에서
    빠졌다고 다른 까닭의 재배포가 막히면 안 된다). 이 콘솔의 도구 스택이 있을 때만 기록의 선택을 더한다.
    """
    candidates = service_candidates(facts)
    owner = c.optional_owner((facts or {}).get("stacks") or {}, ctx["env_name"], record)
    kept = (draft_of((record or {}).get("inputs")) or {}).get("app_services") if owner == c.OWNED else None
    if not isinstance(kept, dict) or kept.get("enabled") is not True \
            or not c.APP_ENVIRONMENT_RE.fullmatch(str(kept.get("environment") or "")):
        return candidates
    names = [name for name in kept.get("services") or [] if isinstance(name, str) and c.SERVICE_NAME_RE.fullmatch(name)]
    merged = {row["environment"]: set(row["services"]) for row in candidates or []}
    merged.setdefault(kept["environment"], set()).update(names)
    return [{"environment": environment, "namespace": environment.split("/", 1)[1], "services": sorted(found)}
            for environment, found in sorted(merged.items()) if found]


MSG_APP_FOREIGN = ("{name} 스택이 이미 있고 이 콘솔이 만든 것이 아닙니다. 그 스택을 만든 쪽에서 먼저 지운 뒤에 "
                   "서비스 조사를 켜세요.")
MSG_APP_NONE = ("Application Signals 에 보고된 서비스가 없습니다. '설치 · 배포 › 애드온 설치' 에서 Application Signals 를 "
                "설치하고 '앱 등록' 에서 서비스를 등록한 뒤, 요청이 몇 건 들어온 다음에 다시 여세요.")
MSG_APP_UNREAD = "Application Signals 에 보고된 서비스를 읽지 못했습니다. 잠시 뒤에 다시 시도하세요."


def service_option(draft: dict, facts: dict, ctx: dict, record: dict | None) -> dict:
    """서비스 조사 옵션이 이번 배포에서 하는 일.

    → {"mode": None | "deploy" | "remove", "owner": 도구 스택의 소유 판정, "environment", "namespace", "services",
       "errors": [{field, message}]}
      deploy  옵션이 켜져 있고 도구 스택이 없거나 이 콘솔의 것이다: 만들거나 고치고 워크플로에 분기를 넣는다
      remove  옵션이 꺼져 있는데 이 콘솔이 만든 도구 스택이 있다: 분기를 뺀 워크플로를 배포한 뒤 그 스택을 지운다
      None    옵션이 꺼져 있고 이 콘솔의 도구 스택도 없다. 다른 방법으로 만든 스택은 예전 규칙(app_signals_state)대로 읽기만 한다
    옵션을 켰지만 쓸 수 없으면 mode 는 None 이고 errors 에 까닭이 있다.
    """
    env_name = ctx["env_name"]
    stacks = (facts or {}).get("stacks") or {}
    owner = c.optional_owner(stacks, env_name, record)
    chosen = (draft or {}).get("app_services") or {}
    out = {"mode": None, "owner": owner, "environment": None, "namespace": None, "services": [], "errors": []}
    if chosen.get("enabled") is not True:
        if owner == c.OWNED:
            out["mode"] = "remove"
        return out
    if owner in (c.EXTERNAL, c.UNCLAIMED):
        out["errors"].append(_err("app_services.enabled",
                                  MSG_APP_FOREIGN.format(name=c.stack_name(env_name, c.APPSIGNALS_KEY))))
        return out
    candidates = service_choices(facts, ctx, record)
    if candidates is None:
        out["errors"].append(_err("app_services.enabled", MSG_APP_UNREAD))
        return out
    if not candidates:
        out["errors"].append(_err("app_services.enabled", MSG_APP_NONE))
        return out
    environment, names = chosen.get("environment") or "", list(chosen.get("services") or [])
    row = next((item for item in candidates if item["environment"] == environment), None)
    if row is None:
        out["errors"].append(_err("app_services.environment",
                                  "이 환경에서 보고된 서비스가 없습니다. 목록에서 다시 고르세요."))
        return out
    missing = [name for name in names if name not in row["services"]]
    if missing or not names:
        out["errors"].append(_err("app_services.services",
                                  "이 환경에서 보고되지 않은 서비스가 있습니다. 목록에서 다시 고르세요." if missing
                                  else "조사할 서비스를 하나 이상 고르세요."))
        return out
    out.update(mode="deploy", environment=environment, namespace=row["namespace"], services=names)
    return out


def frozen_split(value: str) -> list[str]:
    """고정된 워크플로 파서(workflow/src/identity.py 의 parse_prefixes)와 같은 방식으로 나눈다."""
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def approver_prefixes(role_names: list[str], partition: str, account_id: str) -> list[str]:
    """역할 이름 → ALLOWED_APPROVER_PREFIXES 항목. 만든 값이 고정 파서를 거쳐도 그대로인지 확인한다."""
    if not ACCOUNT_RE.fullmatch(account_id or "") or not PARTITION_RE.fullmatch(partition or ""):
        raise ValueError("approver prefixes: account or partition is not usable")
    if not role_names:
        raise ValueError("approver prefixes: the list must not be empty")
    prefixes = []
    for name in role_names:
        if not isinstance(name, str) or not c.ROLE_NAME_RE.fullmatch(name):
            raise ValueError("approver prefixes: role name outside the allowed pattern")
        prefixes.append(f"arn:{partition}:sts::{account_id}:assumed-role/{name}/")
    value = ",".join(prefixes)
    if frozen_split(value) != prefixes or not c.VALUE_RE.fullmatch(value):
        raise ValueError("approver prefixes: the value does not survive the frozen parser")
    for name, prefix in zip(role_names, prefixes):
        if not prefix.endswith("/") or f":assumed-role/{name}/" not in prefix or prefix.count("/") != 2:
            raise ValueError("approver prefixes: malformed entry")
    return prefixes


# ───────────────────────────── 초안 검증 ─────────────────────────────

def _shape(raw, template, path: str, errors: list[dict]):
    """template 과 같은 모양으로 맞춘 사본. 맞지 않는 부분은 기본값으로 두고 errors 에 적는다."""
    if isinstance(template, dict):
        out = copy.deepcopy(template)
        if not isinstance(raw, dict):
            errors.append(_err(path, _MSG_TYPE))
            return out
        for key in raw:
            if key not in template and not (path == "" and key == "resolved"):
                errors.append(_err(path or "(draft)", "알 수 없는 항목이 있습니다."))
        for key, default in template.items():
            if key in raw:
                out[key] = _shape(raw[key], default, f"{path}.{key}" if path else key, errors)
        return out
    if isinstance(template, bool):
        if type(raw) is not bool:
            errors.append(_err(path, "true 또는 false 여야 합니다."))
            return template
        return raw
    if isinstance(template, list):
        if not isinstance(raw, list) or len(raw) > MAX_LIST \
                or any(not isinstance(item, str) or len(item) > MAX_TEXT for item in raw):
            errors.append(_err(path, _MSG_TYPE))
            return []
        return list(raw)
    if not isinstance(raw, str) or len(raw) > MAX_TEXT:
        errors.append(_err(path, _MSG_TYPE))
        return template
    return raw


def validate_draft(raw: object, ctx: dict) -> tuple[dict, list[dict]]:
    """모양과 패턴 → (모양을 갖춘 초안, [{field, message}]).

    구조가 틀리면 (객체가 아님, 모르는 키, 다른 타입, 불리언이 아닌 플래그) DraftShapeError(ValueError) 를 던진다:
    API 는 400 으로 답하고 아무것도 저장하지 않는다. 값이 틀린 초안은 오류 목록과 함께 돌려준다: 저장은 되지만
    (마법사가 오류를 보여 준다) 계획은 만들 수 없다 (SPEC 4.3). 빠진 항목은 빈 값으로 채운다.
    """
    errors: list[dict] = []
    draft = _shape(raw, empty_draft(), "", errors)
    if errors:
        raise DraftShapeError(errors)
    broken: set = set()
    env_name = (ctx or {}).get("env_name") or ""

    def check(field: str, ok: bool, message: str) -> None:
        if field not in broken and not ok:      # 항목마다 첫 오류 하나만 남긴다
            errors.append(_err(field, message))
            broken.add(field)

    engines = enabled_engines(draft)
    check("target_source", draft["target_source"] in c.TARGET_SOURCES, "prefix 또는 monitoring 이어야 합니다.")
    monitoring = draft["target_source"] == c.TARGET_SOURCE_MONITORING
    # 모니터링 대상을 조사하는 배포는 조치 계정을 만들 엔진이 없어도 된다 (모니터링 계정으로 진단만 한다)
    check("engines", bool(engines) or monitoring, "엔진을 하나 이상 써야 합니다. 쓰는 엔진의 DB 를 고르세요.")
    for engine in c.ENGINES:
        value = draft["databases"][engine]
        if engine not in engines:
            # 쓰지 않는 엔진: DB 를 고를 수 없다 (고른 채로 저장하면 무엇을 배포하는지 알 수 없게 된다)
            check(f"databases.{engine}", not value, "사용 안 함으로 둔 엔진에는 DB 를 고를 수 없습니다.")
            continue
        check(f"databases.{engine}", bool(value), "DB 를 선택하세요.")
        if value:
            check(f"databases.{engine}", bool(DB_ID_RE.fullmatch(value)), "DB 식별자 형식이 아닙니다.")
    check("infra_mode", draft["infra_mode"] in ("", *c.INFRA_MODES), "existing 또는 published 여야 합니다.")
    check("infra_prefix", draft["infra_prefix"] == "" or _valid_prefix(draft["infra_prefix"]),
          "소문자로 시작하는 3~40자의 소문자·숫자·하이픈이어야 하고 하이픈으로 끝날 수 없습니다.")
    for engine in c.ENGINES:
        value, field = draft["master_secrets"][engine], f"master_secrets.{engine}"
        if engine not in engines:
            check(field, not value, "사용 안 함으로 둔 엔진에는 마스터 시크릿을 고를 수 없습니다.")
            continue
        check(field, bool(value), "마스터 시크릿을 선택하세요.")
        if value and not c.SECRET_NAME_RE.fullmatch(value):
            check(field, False, "시크릿 이름 형식이 아닙니다 (영문·숫자와 /_+=.@!- 1~512자).")
        elif value:
            check(field, c.secret_name_allowed(value, env_name),
                  "에이전트 계정 시크릿이나 다른 용도의 시크릿은 마스터 시크릿으로 쓸 수 없습니다.")
    more, field = draft["more_action_dbs"], "more_action_dbs"
    more_ids, more_secrets = more["databases"], more["master_secrets"]
    check(field, not (more_ids or more_secrets) or monitoring,
          "같은 엔진의 DB 를 더 고르는 것은 '이 콘솔이 모니터링하는 DB' 방식에서만 됩니다.")
    check(field, len(more_ids) == len(more_secrets), "추가로 고른 DB 마다 마스터 시크릿을 하나씩 골라야 합니다.")
    check(field, len(more_ids) <= c.MAX_EXTRA_ACTION_TARGETS,
          f"추가로 고를 수 있는 DB 는 {c.MAX_EXTRA_ACTION_TARGETS}개까지입니다.")
    check(field, all(DB_ID_RE.fullmatch(value) for value in more_ids), "DB 식별자 형식이 아닙니다.")
    check(field, len(set(more_ids)) == len(more_ids)
          and not set(more_ids) & {draft["databases"][engine] for engine in engines},
          "같은 DB 가 두 번 들어 있습니다.")
    check(field, all(c.SECRET_NAME_RE.fullmatch(value) for value in more_secrets),
          "시크릿 이름 형식이 아닙니다 (영문·숫자와 /_+=.@!- 1~512자).")
    check(field, all(c.secret_name_allowed(value, env_name) for value in more_secrets),
          "에이전트 계정 시크릿이나 다른 용도의 시크릿은 마스터 시크릿으로 쓸 수 없습니다.")
    readonly, action = draft["db_users"]["readonly"], draft["db_users"]["action"]
    check("db_users.readonly", bool(c.DB_USER_RE.fullmatch(readonly)), _MSG_DB_USER)
    check("db_users.action", bool(c.DB_USER_RE.fullmatch(action)), _MSG_DB_USER)
    if c.DB_USER_RE.fullmatch(readonly) and readonly == action:
        check("db_users.action", False, "읽기 전용 계정과 조치 계정의 이름이 달라야 합니다.")
    subnets = draft["network"]["subnet_ids"]
    check("network.subnet_ids", len(subnets) <= MAX_SUBNETS, f"서브넷은 {MAX_SUBNETS}개까지 고를 수 있습니다.")
    check("network.subnet_ids", all(SUBNET_RE.fullmatch(s) for s in subnets), "서브넷 ID 형식이 아닙니다.")
    check("network.subnet_ids", len(set(subnets)) == len(subnets), "같은 서브넷이 두 번 들어 있습니다.")
    metrics = draft["metrics"]
    check("metrics.amp_workspace_id",
          metrics["amp_workspace_id"] == "" or bool(WORKSPACE_RE.fullmatch(metrics["amp_workspace_id"])),
          "AMP 워크스페이스 ID 형식이 아닙니다.")
    check("metrics.label_mode", metrics["label_mode"] in LABEL_MODES,
          "cluster_endpoint, per_instance, target_id 가운데 하나여야 합니다.")
    check("metrics.redis_job", bool(REDIS_JOB_RE.fullmatch(metrics["redis_job"])),
          "영문·숫자·밑줄·하이픈 1~128자여야 합니다.")
    roles = draft["approval"]["iam_role_names"]
    field = "approval.iam_role_names"
    # 쉼표가 먼저다: 고정된 워크플로 파서가 쉼표로 나누므로 "," 나 "x," 같은 이름은 승인을 모두에게 열어 버린다
    check(field, not any("," in role for role in roles), _MSG_COMMA)
    check(field, all(c.ROLE_NAME_RE.fullmatch(role) for role in roles),
          "IAM 역할 이름 형식이 아닙니다 (영문·숫자와 +=.@_- 1~64자).")
    check(field, len(roles) <= MAX_ROLES, f"역할 이름은 {MAX_ROLES}개까지 넣을 수 있습니다.")
    check(field, len(set(roles)) == len(roles), "같은 역할 이름이 두 번 들어 있습니다.")
    check(field, host_role_name(env_name) not in roles, _MSG_HOST_ROLE)
    check("alarm_trigger", draft["alarm_trigger"] in ALARM_STATES, "DISABLED 또는 ENABLED 여야 합니다.")
    check("notify_email", draft["notify_email"] == "" or bool(c.EMAIL_RE.fullmatch(draft["notify_email"])),
          "이메일 주소 형식이 아닙니다 (영문·숫자와 ._+- 만 쓸 수 있습니다).")
    app = draft["app_services"]
    names = app["services"]
    # 꺼 둔 동안에도 저장된 값의 모양은 본다 (다시 켰을 때 그대로 쓰인다). 비어 있어도 되는 것은 꺼져 있을 때뿐이다
    if app["enabled"] or app["environment"]:
        check("app_services.environment", bool(c.APP_ENVIRONMENT_RE.fullmatch(app["environment"])),
              "조사할 환경(클러스터와 네임스페이스)을 고르세요." if not app["environment"]
              else "eks:<클러스터>/<네임스페이스> 형식이 아닙니다.")
    if app["enabled"]:
        check("app_services.services", bool(names), "조사할 서비스를 하나 이상 고르세요.")
    check("app_services.services", len(names) <= c.MAX_APP_SERVICES,
          f"서비스는 {c.MAX_APP_SERVICES}개까지 고를 수 있습니다.")
    check("app_services.services", all(c.SERVICE_NAME_RE.fullmatch(name) for name in names),
          "조사 대상으로 쓸 수 없는 서비스 이름이 있습니다 (영문·숫자·하이픈 59자까지).")
    check("app_services.services", len(set(names)) == len(names), "같은 서비스가 두 번 들어 있습니다.")
    return draft, errors


# ───────────────────────────── 기본 초안 ─────────────────────────────

def _default_master_secret(engine: str, db: dict | None, facts: dict) -> str:
    """RDS 가 관리하는 마스터 시크릿이 있으면 그것, 아니면 하나뿐인 <prefix>/<engine>/master 후보."""
    entries = [s for s in (facts or {}).get("secrets") or [] if isinstance(s, dict) and s.get("engine") == engine]
    managed = (db or {}).get("managed_master_secret")
    if isinstance(managed, dict):
        managed = managed.get("name") or managed.get("arn")
    if managed:
        for entry in entries:
            if entry.get("source") == "rds-managed" and managed in (entry.get("name"), entry.get("arn")):
                return entry.get("name") or ""
        only = [e for e in entries if e.get("source") == "rds-managed"]
        if len(only) == 1:
            return only[0].get("name") or ""
    named = [e for e in entries if e.get("source") == "named"]
    return (named[0].get("name") or "") if len(named) == 1 else ""


def default_draft(ctx: dict, facts: dict, history: list[dict]) -> dict:
    """발견한 사실로 채운 기본 초안. 후보가 하나뿐인 엔진은 미리 고른다.

    계정·리전에 DB 가 하나도 없는 엔진은 "사용 안 함" 으로 시작한다 (다른 엔진에 DB 가 있을 때만: 아무 DB 도 없으면
    세 엔진을 그대로 두어 무엇이 없는지 보이게 한다).
    """
    facts = facts or {}
    env_name = ctx["env_name"]
    draft = empty_draft()
    monitoring = monitoring_of(facts)
    if monitoring.get("usable") and not any_stack_exists(facts):
        # 이 콘솔이 모니터링하는 DB 가 있다: 그 DB 가 조사 대상이다. 조치 계정을 만들 DB 는 운영자가 고른다
        # (기본은 엔진마다 "사용 안 함" = 모니터링 계정으로 진단만).
        draft["target_source"] = c.TARGET_SOURCE_MONITORING
        draft["engines"] = {engine: False for engine in c.ENGINES}
        draft["infra_mode"], draft["infra_prefix"] = "published", default_ai_prefix(env_name)
        draft["network"]["subnet_ids"] = [s for s in monitoring.get("subnet_ids") or [] if SUBNET_RE.fullmatch(s)][:MAX_SUBNETS]
        draft["db_users"] = default_db_users(env_name, len(history or []) + 1)
        draft["metrics"]["amp_workspace_id"] = forced_amp_workspace(facts, draft["infra_prefix"])
        draft["metrics"]["label_mode"] = WIZARD_LABEL_MODE
        if (ctx.get("mode") or "web") == "local":
            own = (facts.get("identity") or {}).get("role_name")
            if isinstance(own, str) and c.ROLE_NAME_RE.fullmatch(own) and own != host_role_name(env_name):
                draft["approval"]["iam_role_names"] = [own]
        return draft
    listed = {engine: [db for db in (facts.get("databases") or {}).get(engine) or [] if isinstance(db, dict)]
              for engine in c.ENGINES}
    if any(listed.values()):
        for engine in c.ENGINES:
            draft["engines"][engine] = bool(listed[engine])
    selected = {}
    for engine in enabled_engines(draft):
        usable = [db for db in listed[engine]
                  if db.get("eligible", True) and DB_ID_RE.fullmatch(db.get("identifier") or "")]
        selected[engine] = usable[0] if len(usable) == 1 else None
        if selected[engine]:
            draft["databases"][engine] = selected[engine]["identifier"]
            name = _default_master_secret(engine, selected[engine], facts)
            if c.secret_name_allowed(name, env_name):
                draft["master_secrets"][engine] = name
    if selected and all(selected.values()):
        candidates = existing_prefixes(selected, facts)
        fixed_mode, fixed_prefix = _recorded_infra(facts, None)
        if fixed_mode:
            # 이 환경의 ai-deployer 스택이 이미 있다 (콘솔이 기록을 잃었거나 다른 콘솔이 배포했다): resolve() 가
            # 고정하는 값과 같은 것을 기본값으로 낸다. 그 스택이 게시한 Export 를 "기존 인프라" 로 보면 안 된다
            draft["infra_mode"], draft["infra_prefix"] = fixed_mode, fixed_prefix
            if fixed_mode == "published":
                deployer = (facts.get("stacks") or {}).get(c.DEPLOYER_KEY) or {}
                listed = str((deployer.get("parameters") or {}).get("PrivateSubnetIds") or "").split(",")
                draft["network"]["subnet_ids"] = [s for s in listed if SUBNET_RE.fullmatch(s)][:MAX_SUBNETS]
        elif candidates:
            draft["infra_mode"], draft["infra_prefix"] = "existing", candidates[0]
        else:
            draft["infra_mode"], draft["infra_prefix"] = "published", suggested_published(selected, facts, ctx)
            draft["network"]["subnet_ids"] = default_subnets(selected, facts)
    draft["db_users"] = default_db_users(env_name, len(history or []) + 1)
    draft["metrics"]["amp_workspace_id"] = forced_amp_workspace(facts, draft["infra_prefix"])
    if any(ws["id"] == draft["metrics"]["amp_workspace_id"] for ws in metrics_mirrors(facts)):
        draft["metrics"]["label_mode"] = WIZARD_LABEL_MODE      # 미러에 들어오는 지표는 설치 마법사 수집기의 것이다
    if (ctx.get("mode") or "web") == "local":
        own = (facts.get("identity") or {}).get("role_name")
        if isinstance(own, str) and c.ROLE_NAME_RE.fullmatch(own) and own != host_role_name(env_name):
            draft["approval"]["iam_role_names"] = [own]
    return draft


def typed_secret_names(draft: dict, facts: dict) -> list[str]:
    """후보 목록에 없는 (직접 입력한) 마스터 시크릿 이름. Discovery.facts 가 이 이름만 따로 조회한다.

    금지 목록에 걸리는 이름은 돌려주지 않는다: 콘솔은 그런 시크릿을 조회조차 하지 않는다.
    """
    candidates = {s.get("name") for s in (facts or {}).get("secrets") or []
                  if isinstance(s, dict) and s.get("source") in CANDIDATE_SOURCES}
    names = set()
    secrets = (draft or {}).get("master_secrets") if isinstance(draft, dict) else None
    wanted = [(secrets or {}).get(engine) if isinstance(secrets, dict) else None for engine in enabled_engines(draft)]
    more = (draft or {}).get("more_action_dbs") if isinstance(draft, dict) else None
    listed = more.get("master_secrets") if isinstance(more, dict) else None
    wanted += [name for name in listed if isinstance(name, str)] if isinstance(listed, list) else []
    for name in wanted:
        if isinstance(name, str) and name and name not in candidates and c.SECRET_NAME_RE.fullmatch(name) \
                and not any(rx.fullmatch(name) for rx in c.SECRET_DENY_RES):
            names.add(name)
    return sorted(names)


# ───────────────────────────── 해석 ─────────────────────────────

def _recorded_infra(facts: dict, record: dict | None) -> tuple[str | None, str | None]:
    """스택이 있을 때 고정되는 모드와 접두사: 기록, 없으면 ai-deployer 스택이 적어 둔 값."""
    if record and record.get("infra_mode") in c.INFRA_MODES and _valid_prefix(record.get("infra_prefix")):
        return record["infra_mode"], record["infra_prefix"]
    deployer = ((facts or {}).get("stacks") or {}).get(c.DEPLOYER_KEY)
    if stack_exists(deployer):
        outputs, params = deployer.get("outputs") or {}, deployer.get("parameters") or {}
        mode = outputs.get(c.OUT_INFRA_MODE)
        if mode not in c.INFRA_MODES and params.get("PublishInfraExports") in ("true", "false"):
            mode = "published" if params["PublishInfraExports"] == "true" else "existing"
        prefix = outputs.get(c.OUT_INFRA_PREFIX) or params.get("InfraPrefix")
        if mode in c.INFRA_MODES and _valid_prefix(prefix):
            return mode, prefix
    return None, None


def _subnet_of(inner: str, outer: str) -> bool:
    try:
        a, b = ipaddress.ip_network(inner, strict=False), ipaddress.ip_network(outer, strict=False)
        return a.version == b.version and a.subnet_of(b)
    except (ValueError, TypeError):
        return False


def retained_users(history: list[dict], endpoints: dict, identifiers: dict | None = None) -> list[tuple[str, str]]:
    """이전 배포가 같은 DB 에 남긴 계정: [(엔진, 계정 이름)]. 새 배포는 이 이름을 쓸 수 없다.

    같은 DB 인지는 그 엔진의 엔드포인트 또는 DB 식별자로 본다 (제거가 끝났는데 기록을 옮기지 못한 배포를 지난 배포로
    셀 때는 엔드포인트를 모른다. 같은 계정·리전에서 식별자가 같으면 엔드포인트도 같다). 엔진이 적히지 않은 항목은
    어느 엔진의 엔드포인트와 같아도 같은 DB 로 본다 (막는 쪽).
    """
    hosts = {engine: str(value).lower() for engine, value in (endpoints or {}).items() if value}
    names = {engine: value for engine, value in (identifiers or {}).items() if value}
    found: list[tuple[str, str]] = []
    for entry in history or []:
        retained = entry.get("retained") if isinstance(entry, dict) else None
        rows = retained.get("db_users") if isinstance(retained, dict) else None
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict):
                continue
            engine = item.get("engine")
            host, identifier = str(item.get("endpoint") or "").lower(), item.get("identifier")
            if engine in c.ENGINES:
                same = (bool(host) and host == hosts.get(engine)) or (bool(identifier) and identifier == names.get(engine))
            else:
                same = bool(host) and host in hosts.values()
            if not same:
                continue
            for user in item.get("users") or []:
                if isinstance(user, str) and (engine, user) not in found:
                    found.append((engine, user))
    return found


def retained_user_names(history: list[dict], endpoints: dict, identifiers: dict | None = None) -> list[str]:
    """이전 배포가 같은 DB 에 남긴 계정 이름 (엔진을 가리지 않고, 처음 나온 순서)."""
    names: list[str] = []
    for _, user in retained_users(history, endpoints, identifiers):
        if user not in names:
            names.append(user)
    return names


def resolve(draft: dict, facts: dict, ctx: dict, record: dict | None, history: list[dict]) -> tuple[dict, list[dict]]:
    """초안 + 발견한 사실 → (inputs, 오류). inputs = 초안 + "resolved".

    오류가 없을 때는 스크립트 변수와 ai-deployer 스택의 파라미터를 모두 만들어 contract.STEP_ENV / VALUE_RE 로
    확인하고, 벗어나면 ValueError 를 던진다 (기록이나 요청 파일을 쓰기 전이다).
    """
    draft, errors = validate_draft(draft, ctx)
    facts = facts or {}
    history = history or []
    env_name = ctx["env_name"]
    mode = ctx.get("mode") or "web"
    broken = {e["field"] for e in errors}
    recorded = draft_of((record or {}).get("inputs")) or {}
    locked = any_stack_exists(facts)

    def fail(field: str, message: str) -> None:
        errors.append(_err(field, message))
        broken.add(field)

    # ── 대상 DB (쓰는 엔진만. selected · endpoints · secret_arns 의 키가 곧 쓰는 엔진이다) ──
    engines = enabled_engines(draft)
    selected: dict = {}
    endpoints: dict = {}
    for engine in engines:
        field = f"databases.{engine}"
        selected[engine] = None
        if field in broken:
            continue
        db = _find_database(facts, engine, draft["databases"][engine])
        if db is None:
            fail(field, "선택한 DB 를 찾을 수 없습니다. 목록에서 다시 고르세요.")
            continue
        selected[engine] = db
        if db.get("eligible") is False:
            fail(field, str(db.get("reason") or "이 DB 는 AI 스택의 대상으로 쓸 수 없습니다.")[:300])
        endpoint = db.get("endpoint")
        if isinstance(endpoint, str) and HOST_RE.fullmatch(endpoint):
            endpoints[engine] = endpoint
        else:
            fail(field, "DB 엔드포인트를 확인할 수 없습니다.")
    # 모니터링 대상을 조사하는 배포: 위에서 고른 DB 는 "조치 계정을 만들 DB" 다. 하나도 없어도 된다.
    monitoring = draft["target_source"] == c.TARGET_SOURCE_MONITORING
    found = monitoring_of(facts)
    if monitoring and "target_source" not in broken and not found.get("usable"):
        fail("target_source", str(found.get("reason") or "이 콘솔이 모니터링하는 DB 가 없습니다. 먼저 '설치 · 배포' 에서 "
                                                           "모니터링할 DB 를 등록하세요.")[:300])
    able: set = set()
    if monitoring and found.get("usable"):
        # 조치 계정은 조사 대상(모니터링하는 DB)에만 만든다. 읽기 복제본 · PostgreSQL 17 미만처럼 조치할 수 없는 대상도 막는다
        able = {row.get("id") for row in (found.get("summary") or {}).get("targets") or [] if row.get("actions_possible")
                or row.get("engine") == "sqlserver"}
        for engine in engines:
            field = f"databases.{engine}"
            if field not in broken and selected.get(engine) and selected[engine]["identifier"] not in able:
                fail(field, "모니터링하는 DB 가운데 조치 계정을 만들 수 있는 DB 가 아닙니다. 조사 대상 표에서 확인하세요.")
    # ── 같은 엔진의 DB 를 더 (추가 조치 대상). 엔진마다 고른 DB 가 있을 때만 더할 수 있다 ──
    more_field = "more_action_dbs"
    extras: list = []                                   # [(엔진, DB)] — 초안의 순서
    if more_field not in broken:
        for identifier in draft["more_action_dbs"]["databases"]:
            located = next(((engine, db) for engine in c.EXTRA_ACTION_ENGINES
                            for db in [_find_database(facts, engine, identifier)] if db), None)
            if located is None:
                fail(more_field, f"{identifier}: DB 를 찾을 수 없습니다. 목록에서 다시 고르세요.")
                break
            engine, db = located
            endpoint, port = db.get("endpoint"), db.get("port")
            if engine not in engines or not selected.get(engine):
                fail(more_field, f"{identifier}: 이 엔진의 '조치 계정을 만들 DB' 를 먼저 고르세요. 추가 DB 는 그 다음에 더합니다.")
            elif identifier not in able:
                fail(more_field, f"{identifier}: 모니터링하는 DB 가운데 조치 계정을 만들 수 있는 DB 가 아닙니다. "
                                 "조사 대상 표에서 확인하세요.")
            elif db.get("eligible") is False:
                fail(more_field, f"{identifier}: " + str(db.get("reason") or "이 DB 는 AI 스택의 대상으로 쓸 수 없습니다.")[:300])
            elif not isinstance(endpoint, str) or not HOST_RE.fullmatch(endpoint) or endpoint != endpoint.lower() \
                    or type(port) is not int or not 1 <= port <= 65535:
                fail(more_field, f"{identifier}: DB 엔드포인트를 확인할 수 없습니다.")
            else:
                extras.append((engine, db))
                continue
            break
        if more_field in broken:
            extras = []
    complete = (bool(selected) or monitoring) and all(selected.values())
    known = {s.get("id"): s for s in facts.get("subnets") or [] if isinstance(s, dict)}
    vpc_id = None
    if complete and selected:
        vpcs = {db.get("vpc_id") for db in selected.values()} | {db.get("vpc_id") for _, db in extras}
        if len(vpcs) == 1 and isinstance(next(iter(vpcs)), str) and VPC_RE.fullmatch(next(iter(vpcs))):
            vpc_id = next(iter(vpcs))
        else:
            fail("databases", "고른 DB 가 모두 같은 VPC 에 있어야 합니다.")
    elif complete:
        # 조치 계정을 만들 DB 가 없다: Lambda 를 둘 VPC 는 고른 서브넷의 VPC, 없으면 모니터링 대상이 가장 많은 VPC 다
        vpcs = {(known.get(s) or {}).get("vpc_id") for s in draft["network"]["subnet_ids"]} - {None}
        candidate = next(iter(vpcs)) if len(vpcs) == 1 else found.get("vpc_id")
        if isinstance(candidate, str) and VPC_RE.fullmatch(candidate):
            vpc_id = candidate
        else:
            fail("network.subnet_ids", "Lambda 를 둘 서브넷을 고르세요 (모니터링하는 DB 와 같은 VPC 의 프라이빗 서브넷).")

    # ── 접두사와 모드 (SPEC 3.3) ──
    candidates = existing_prefixes(selected, facts) if complete and not monitoring else []
    suggestion = default_ai_prefix(env_name) if monitoring else (suggested_published(selected, facts, ctx) if complete else "")
    infra_mode, infra_prefix = draft["infra_mode"], draft["infra_prefix"]
    prefix_fields_ok = "infra_mode" not in broken and "infra_prefix" not in broken
    fixed_mode, fixed_prefix = _recorded_infra(facts, record) if locked else (None, None)
    if fixed_mode:
        # 스택이 하나라도 있으면 기록된 값으로 고정한다
        if prefix_fields_ok and infra_mode not in ("", fixed_mode):
            fail("infra_mode", _MSG_IMMUTABLE)
        if prefix_fields_ok and infra_prefix not in ("", fixed_prefix):
            fail("infra_prefix", _MSG_IMMUTABLE)
        infra_mode, infra_prefix = fixed_mode, fixed_prefix
    elif monitoring and prefix_fields_ok:
        # 접두사는 기반 Export 의 이름에만 쓴다 (대상을 접두사로 찾지 않는다): DB 식별자와 맞출 필요가 없다
        if infra_mode not in ("", "published"):
            fail("infra_mode", "모니터링하는 DB 를 조사하는 배포는 '이 콘솔이 Export 게시' 방식만 씁니다.")
        infra_mode, infra_prefix = "published", infra_prefix or suggestion
        if not _valid_prefix(infra_prefix):
            fail("infra_prefix", "소문자로 시작하는 3~40자의 소문자·숫자·하이픈이어야 하고 하이픈으로 끝날 수 없습니다.")
        else:
            taken = _taken_exports(infra_prefix, facts)
            if taken:
                fail("infra_prefix", "이 접두사로 이미 Export 가 있습니다 (" + ", ".join(taken) + "). 다른 접두사를 쓰세요.")
    elif complete and prefix_fields_ok:
        # 기본값은 기본값일 뿐이다: 스택이 없는 동안에는 운영자가 모드와 접두사를 바꿀 수 있다.
        # (스택은 있는데 기록도 ai-deployer 스택도 없는 경우 = 외부에서 배포한 스택. 여기서는 같은 계산을 하고
        #  배포는 사전 확인 P04 가 막는다)
        identifiers = [db["identifier"] for db in selected.values()]
        if not infra_mode and not infra_prefix:
            infra_mode, infra_prefix = ("existing", candidates[0]) if candidates else ("published", suggestion)
        elif not infra_mode:
            infra_mode = "existing" if infra_prefix in candidates else "published"
        elif not infra_prefix:
            infra_prefix = (candidates[0] if candidates else "") if infra_mode == "existing" else suggestion
        if len(common_prefix(identifiers).rstrip("-_")) < 3:
            fail("databases", "고른 DB 식별자에 3자 이상의 공통 접두사가 없습니다. 고정된 배포 코드는 접두사로 대상을 찾습니다.")
        elif infra_mode == "existing":
            wanted_exports = len(c.base_export_suffixes(engines))
            if not candidates:
                fail("infra_mode", f"선택한 DB 와 일치하는 기존 인프라 Export {wanted_exports}개가 없습니다. "
                                   "'이 콘솔이 Export 게시' 를 고르세요.")
            elif infra_prefix not in candidates:
                fail("infra_prefix", f"이 접두사의 Export {wanted_exports}개가 선택한 DB 의 엔드포인트·VPC 와 일치하지 않습니다.")
        elif not _valid_prefix(infra_prefix) or not all(i.startswith(infra_prefix) for i in identifiers):
            fail("infra_prefix", "고른 DB 식별자의 공통 접두사(3자 이상)여야 합니다.")
        else:
            taken = _taken_exports(infra_prefix, facts)
            if taken:
                fail("infra_prefix", "이 접두사로 이미 Export 가 있습니다 (" + ", ".join(taken) + "). 다른 접두사를 쓰거나 "
                                     "'기존 인프라 Export 사용' 을 고르세요.")
    prefix_ok = infra_mode in c.INFRA_MODES and _valid_prefix(infra_prefix) \
        and "infra_mode" not in broken and "infra_prefix" not in broken

    # ── 바꿀 수 없는 입력 (스택이 있는 동안) ──
    if locked and record is not None and record.get("inputs") is None:
        # 입력 없이 가져온 배포: 무엇으로 만들었는지 모르므로 바꿀 수 없는 입력을 대조할 수 없다. 다시 실행하면
        # 다른 DB · 다른 계정 이름으로 부트스트랩이 돌 수 있으니 여기서도 막는다 (연결과 제거만 된다, SPEC 1.3)
        fail("databases", _MSG_ADOPTED)
    if locked and recorded and "target_source" not in broken \
            and (recorded.get("target_source") or c.TARGET_SOURCES[0]) == c.TARGET_SOURCE_MONITORING and not monitoring:
        # 접두사 방식의 배포는 모니터링 대상 방식으로 바꿀 수 있지만 (같은 스택에 대상 목록을 더한다), 되돌릴 수는 없다:
        # 접두사 방식은 DB 식별자가 접두사로 시작해야 한다
        fail("target_source", _MSG_IMMUTABLE)
    if locked and recorded:
        # 쓰는 엔진도 고정이다. 기록에 engines 가 없으면 (엔진을 고르기 전의 배포) 세 엔진으로 배포한 것이다
        for engine in c.ENGINES:
            path = f"engines.{engine}"
            if path not in broken and (engine in engines) != (engine in enabled_engines(recorded)):
                fail(path, _MSG_IMMUTABLE)
        for field in ("databases", "master_secrets", "db_users"):
            for key, value in (recorded.get(field) or {}).items():
                path = f"{field}.{key}"
                if path not in broken and draft[field].get(key) != value:
                    fail(path, _MSG_IMMUTABLE)
        if infra_mode == "published" and "network.subnet_ids" not in broken \
                and sorted(draft["network"]["subnet_ids"]) != sorted((recorded.get("network") or {}).get("subnet_ids") or []):
            fail("network.subnet_ids", _MSG_IMMUTABLE)

    # ── 네트워크 ──
    subnet_ids: list[str] = []
    vpc_cidr = None
    if prefix_ok and vpc_id and "network.subnet_ids" not in broken:
        if infra_mode == "existing":
            exported = _export_value(facts, infra_prefix + "-PrivateSubnets")
            subnet_ids = exported.split(",") if isinstance(exported, str) and exported else []
            if not subnet_ids or not all(SUBNET_RE.fullmatch(s) for s in subnet_ids):
                fail("network.subnet_ids", f"Export {infra_prefix}-PrivateSubnets 의 값이 서브넷 ID 목록이 아닙니다.")
        else:
            subnet_ids = list(draft["network"]["subnet_ids"])
            if not subnet_ids:
                fail("network.subnet_ids", f"Lambda 가 쓸 프라이빗 서브넷을 1~{MAX_SUBNETS}개 고르세요.")
        if "network.subnet_ids" not in broken:
            outside = [s for s in subnet_ids if (known.get(s) or {}).get("vpc_id") != vpc_id]
            if outside:
                fail("network.subnet_ids", "선택한 DB 의 VPC 에 없는 서브넷입니다: " + ", ".join(outside[:MAX_SUBNETS]))
        if "network.subnet_ids" not in broken:
            wanted = [known[s].get("cidr") for s in subnet_ids]
            for db in [*selected.values(), *[db for _, db in extras]]:
                wanted += [known[s].get("cidr") for s in db.get("subnet_ids") or [] if s in known]
            blocks = [b for b in ((facts.get("vpcs") or {}).get(vpc_id) or {}).get("cidrs") or []
                      if isinstance(b, str) and CIDR_RE.fullmatch(b)]
            holding = [b for b in blocks if all(_subnet_of(w, b) for w in wanted)]
            if holding:
                vpc_cidr = holding[0]
            else:
                fail("network.subnet_ids", "Lambda 서브넷과 DB 서브넷을 모두 담는 VPC CIDR 블록이 하나여야 합니다 "
                                           "(여러 CIDR 에 걸친 구성은 지원하지 않습니다).")

    # ── 마스터 시크릿 ──
    secret_arns: dict = {}
    typed: list[str] = []

    def master_secret(name: str, engine: str) -> tuple:
        """고른 이름의 마스터 시크릿 → (ARN, 오류 문장). 직접 입력한 이름이면 typed 에 적는다."""
        entry = _find_secret(facts, name)
        if entry is None:
            return None, "시크릿을 찾을 수 없습니다. 이름을 정확히 입력했는지 확인하세요."
        if entry.get("deleted"):
            return None, "삭제가 예약된 시크릿입니다."
        if entry.get("kms") not in USABLE_KMS:
            # default · aws-managed 만 받는다. 고객 관리형 키와, 어떤 키인지 확인하지 못한 경우를 모두 막는다
            return None, "고객 관리형 KMS 키로 암호화한 시크릿은 지원하지 않습니다."
        arn = entry.get("arn")
        shaped = SECRET_ARN_RE.fullmatch(arn) if isinstance(arn, str) else None
        if not shaped or shaped.group(1) != name or not c.VALUE_RE.fullmatch(arn):
            return None, "시크릿의 ARN 을 확인할 수 없습니다."      # 고른 이름의 시크릿을 가리키는 ARN 이어야 한다
        if (entry.get("source") not in CANDIDATE_SOURCES or entry.get("engine") not in (None, engine)) \
                and name not in typed:
            typed.append(name)
        return arn, None

    for engine in engines:
        field = f"master_secrets.{engine}"
        if field in broken:
            continue
        arn, problem = master_secret(draft["master_secrets"][engine], engine)
        if problem:
            fail(field, problem)
        else:
            secret_arns[engine] = arn
    # 추가 조치 대상: 그 DB 의 마스터 시크릿으로 부트스트랩 Lambda 가 접속한다
    extra_targets: list[dict] = []
    if more_field not in broken:
        for (engine, db), name in zip(extras, draft["more_action_dbs"]["master_secrets"]):
            arn, problem = master_secret(name, engine)
            if problem:
                fail(more_field, f"{db['identifier']}: {problem}")
                break
            extra_targets.append({"engine": engine, "kind": str(db.get("kind") or ""), "id": db["identifier"],
                                  "host": db["endpoint"], "port": db["port"], "master_secret_arn": arn})
        if more_field not in broken and extra_targets:
            joined = ",".join(f"{t['engine']}!{t['kind']}!{t['id']}!{t['host']}!{t['port']}" for t in extra_targets)
            if len(joined) > 1024 or len(",".join(t["master_secret_arn"] for t in extra_targets)) > 1024 \
                    or any(not c.EXTRA_ACTION_TARGET_RE.fullmatch(part) for part in joined.split(",")):
                fail(more_field, "추가로 고른 DB 의 이름·주소·시크릿 ARN 이 너무 깁니다. 추가 DB 의 수를 줄이세요.")
        if more_field in broken:
            extra_targets = []
    # 전에 추가 대상이었다가 목록에서 빠진 DB. 그 DB 에는 계정이, 기반 스택에는 그 계정의 시크릿이 남아 있다:
    # 부트스트랩 Lambda 가 스택을 지울 때 지울 수 있게 식별자를 넘긴다 (기반 스택이 없으면 남은 시크릿도 없다)
    retired_targets: list[str] = []
    if monitoring and stack_exists(((facts or {}).get("stacks") or {}).get("bootstrap")):
        active = {t["id"] for t in extra_targets}
        retired_targets = [name for name in recorded_extra_ids(record) if name not in active]
        if more_field not in broken and len(",".join(retired_targets)) > 1024:
            fail(more_field, "이 배포에서 조치 대상으로 썼던 DB 가 너무 많습니다. AI 스택을 제거한 뒤 새로 배포하세요.")

    # ── DB 계정 이름: 이전 제거가 같은 엔드포인트에 남긴 이름은 쓸 수 없다 ──
    retained = retained_user_names(history, endpoints, draft["databases"])
    for target in extra_targets:        # 추가 대상도 같다: 이전 제거가 그 DB 에 남긴 이름은 쓸 수 없다
        for user in retained_user_names(history, {target["engine"]: target["host"]}, {target["engine"]: target["id"]}):
            if user not in retained:
                retained.append(user)
    for key in ("readonly", "action"):
        if f"db_users.{key}" not in broken and draft["db_users"][key] in retained:
            fail(f"db_users.{key}", "이전 배포가 DB 에 남긴 계정 이름입니다. 다른 이름을 쓰세요.")

    # ── 지표 ──
    amp_id, amp_forced = "", False
    if prefix_ok:
        forced = forced_amp_workspace(facts, infra_prefix)
        if forced:
            amp_id, amp_forced = forced, True
        elif "metrics.amp_workspace_id" not in broken and draft["metrics"]["amp_workspace_id"]:
            amp_id = draft["metrics"]["amp_workspace_id"]
            listed = {ws.get("id") for ws in facts.get("amp_workspaces") or [] if isinstance(ws, dict)}
            if amp_id not in listed:
                fail("metrics.amp_workspace_id", "목록에 없는 AMP 워크스페이스입니다.")
        if amp_id and not WORKSPACE_RE.fullmatch(amp_id):
            fail("metrics.amp_workspace_id", "AMP 워크스페이스 ID 형식이 아닙니다.")

    # ── 승인 ──
    identity = facts.get("identity") or {}
    prefixes: list[str] = []
    field = "approval.iam_role_names"
    if field not in broken:
        names = list(draft["approval"]["iam_role_names"])
        if mode == "web" and identity.get("role_name") and identity["role_name"] in names:
            fail(field, _MSG_HOST_ROLE)
        elif mode != "web" and not names:
            fail(field, "로컬 모드에서는 승인할 IAM 역할 이름이 하나 이상 필요합니다.")
        elif not ACCOUNT_RE.fullmatch(str(identity.get("account_id") or "")) \
                or not PARTITION_RE.fullmatch(str(identity.get("partition") or "aws")):
            fail(field, "계정 정보를 확인할 수 없어 승인자 목록을 만들 수 없습니다.")
        else:
            # 빈 목록은 "계정의 모든 주체" 라는 뜻이므로 절대 비우지 않는다. 웹 모드의 빈 목록은 콘솔 호스트 역할
            # 하나로 채운다: 템플릿이 같은 역할을 금지 목록에 두므로 STS 승인 경로가 닫히고 Cognito 승인만 남는다.
            prefixes = approver_prefixes(names or [host_role_name(env_name)], identity.get("partition") or "aws",
                                         identity["account_id"])

    # ── Application Signals 분기 (SPEC 2.9): 지금 배포된 워크플로에 분기가 있을 때만 환경을 넘긴다 ──
    app = app_signals_state(facts)
    app_environment, app_blocked, app_case = app["environment"], app["blocked"], app["case"]
    # 서비스 조사 옵션 (이 콘솔이 도구 스택을 만들고 지운다). 옵션이 이 배포를 맡으면 위의 판단을 쓰지 않는다
    option = {"mode": None, "owner": c.ABSENT, "environment": None, "namespace": None, "services": [], "errors": []}
    if not broken & {"app_services.environment", "app_services.services"}:
        option = service_option(draft, facts, ctx, record)
        for error in option["errors"]:
            fail(error["field"], error["message"])
    if option["mode"] == "deploy":
        app_environment, app_blocked, app_case = option["environment"], False, "console"
    elif option["mode"] == "remove":
        app_environment, app_blocked, app_case = None, False, "console_remove"

    master_names = {db.get("master_username") for db in selected.values()} if complete else set()
    master_username = next(iter(master_names)) if len(master_names) == 1 else None
    if not isinstance(master_username, str) or not MASTER_USER_RE.fullmatch(master_username):
        master_username = None

    run_version = (record or {}).get("run_version")
    run_version = run_version if type(run_version) is int and 1 <= run_version < 10 ** 6 else 1
    if record and draft["rerun_db_bootstrap"]:
        run_version += 1
    generation = (record or {}).get("generation")
    generation = generation if type(generation) is int and generation >= 1 else len(history) + 1

    inputs = copy.deepcopy(draft)
    inputs["resolved"] = {
        "infra_mode": infra_mode, "infra_prefix": infra_prefix, "prefix_locked": locked,
        "existing_prefixes": candidates, "suggested_published": suggestion,
        "harness_name": harness_name(env_name),
        "engines": list(engines),
        # 조사 대상을 정하는 곳과, 에이전트 계정을 만드는 DB (엔진 · 종류 · 식별자). 모니터링 대상 방식에서만 스크립트로 넘긴다
        "target_source": draft["target_source"],
        # 이미 모니터링 대상 방식으로 배포한 스택이다: 접두사 방식으로 되돌릴 수 없다 (마법사가 그 선택을 잠근다)
        "target_source_locked": bool(locked and recorded
                                     and (recorded.get("target_source") or c.TARGET_SOURCES[0]) == c.TARGET_SOURCE_MONITORING),
        # 엔진마다 고른 DB 가 먼저, 추가 대상이 그 뒤다 (빌드는 엔진마다 첫 항목을 엔진 단위 계정 시크릿의 DB 로 본다)
        "action_targets": [{"engine": engine, "kind": str(selected[engine].get("kind") or ""),
                            "id": selected[engine]["identifier"]} for engine in engines if selected.get(engine)]
        + [{"engine": t["engine"], "kind": t["kind"], "id": t["id"]} for t in extra_targets],
        # 추가 조치 대상 (같은 엔진의 다른 DB): 부트스트랩 Lambda 가 계정 시크릿을 만들고 계정을 만든다
        "extra_action_targets": extra_targets,
        # 전에 추가 대상이었던 DB (계정 시크릿이 남아 있다)
        "retired_extra_targets": retired_targets,
        "monitoring_secret_arns": [arn for arn in (found.get("extra_secret_arns") or [])
                                   if isinstance(arn, str) and SECRET_ARN_RE.fullmatch(arn)] if monitoring else [],
        "targets_digest": (found.get("summary") or {}).get("digest") if monitoring else None,
        "vpc_id": vpc_id, "vpc_cidr": vpc_cidr, "subnet_ids": subnet_ids,
        "endpoints": endpoints, "master_secret_arns": secret_arns, "typed_secrets": typed,
        "master_username": master_username, "approver_prefixes": prefixes,
        "amp_workspace_id": amp_id, "amp_forced": amp_forced,
        "app_signals_environment": app_environment, "app_signals_blocked": app_blocked,
        "app_signals_case": app_case,
        "app_services": {"mode": option["mode"], "environment": option["environment"],
                         "namespace": option["namespace"], "services": list(option["services"])},
        "run_version": run_version, "generation": generation,
        "immutable": list(IMMUTABLE_FIELDS) if locked else [],
        "retained_user_names": retained,
    }
    if not errors:
        assert_variables(step_variables(inputs, ctx), mode=mode, strict=False)
        # 값 검사만 하는 자리다: 실제 배포 id · 작업 토큰은 아직 없으므로 빈 값으로 채운다
        placeholder = ""
        assert_values(deployer_parameters(inputs, ctx, deployment_id=placeholder, job_token=placeholder))
    return inputs, errors


# ───────────────────────────── 스크립트 변수 ─────────────────────────────

def step_variables(inputs: dict, ctx: dict) -> dict:
    """단계별 스크립트 변수 (SPEC 5.2). 빈 값은 넣지 않는다. MODEL_ID · INFERENCE_PROFILE_MODEL_NAME ·
    WORKSHOP_GRADE 는 만들지 않는다 (고정 템플릿의 기본값을 쓴다)."""
    resolved = inputs["resolved"]
    arns = resolved.get("master_secret_arns") or {}
    engines = enabled_engines(inputs)
    common = {"ENV_NAME": ctx["env_name"], "INFRA_PREFIX": resolved.get("infra_prefix")}
    # 모니터링 대상을 조사하는 배포에서만 넘기는 변수. 접두사 방식의 배포는 예전과 같은 변수만 받는다
    monitoring = resolved.get("target_source") == c.TARGET_SOURCE_MONITORING
    source = c.TARGET_SOURCE_MONITORING if monitoring else None
    action_targets = ",".join(f"{t['engine']}:{t['kind']}:{t['id']}" for t in resolved.get("action_targets") or []) \
        if monitoring else None
    extra = (resolved.get("extra_action_targets") or []) if monitoring else []
    cognito = ctx.get("cognito") if (ctx.get("mode") or "web") == "web" else None
    steps = {
        "bootstrap": {
            "VPC_CIDR": resolved.get("vpc_cidr"),
            # 쓰는 엔진. 기반 스택의 EnablePostgreSQL / EnableMySQL / EnableSQLServer 가 되고, 뒤의 스택은 기반 스택을 따른다
            "DB_ENGINES": ",".join(engines) or (c.NO_ENGINES if monitoring else ""),
            "TARGET_SOURCE": source,
            **{MASTER_SECRET_ENV[engine]: arns.get(engine) for engine in engines},
            "READONLY_USERNAME": inputs["db_users"]["readonly"], "ACTION_USERNAME": inputs["db_users"]["action"],
            "RUN_VERSION": str(resolved.get("run_version") or 1),
            "MASTER_USERNAME": resolved.get("master_username"),
            # 같은 엔진의 DB 를 더 조치 대상으로: 두 목록은 같은 순서다 (없으면 넘기지 않는다)
            "EXTRA_ACTION_TARGETS": ",".join(f"{t['engine']}!{t['kind']}!{t['id']}!{t['host']}!{t['port']}" for t in extra),
            "EXTRA_MASTER_SECRET_ARNS": ",".join(t["master_secret_arn"] for t in extra),
            "EXTRA_RETIRED_TARGETS": ",".join(resolved.get("retired_extra_targets") or []) if monitoring else None,
        },
        "gateway": {"AMP_WORKSPACE_ID": resolved.get("amp_workspace_id"), "TARGET_SOURCE": source,
                    "ACTION_TARGETS": action_targets,
                    "MONITORING_SECRET_ARNS": ",".join(resolved.get("monitoring_secret_arns") or []) if monitoring else None},
        "harness": {"HARNESS_NAME": resolved.get("harness_name")},
        "executor": {"TARGET_SOURCE": source, "ACTION_TARGETS": action_targets},
        "workflow": {
            # 템플릿 기본값이 ENABLED 이므로 항상 보낸다
            "ALARM_TRIGGER_STATE": inputs["alarm_trigger"],
            "ALLOWED_APPROVER_PREFIXES": ",".join(resolved.get("approver_prefixes") or []),
            "AMP_LABEL_MODE": inputs["metrics"]["label_mode"], "REDIS_JOB": inputs["metrics"]["redis_job"],
            "COGNITO_USER_POOL_ID": (cognito or {}).get("user_pool_id"),
            "COGNITO_CLIENT_ID": (cognito or {}).get("client_id"),
            "COGNITO_APPROVER_GROUP": (cognito or {}).get("approver_group"),
            "NOTIFY_EMAIL": inputs["notify_email"],
            "APP_SIGNALS_ENVIRONMENT": resolved.get("app_signals_environment"),
            "TARGET_SOURCE": source,
            # 조사 흐름의 계획 게이트가 "조치 계정이 있는 대상" 을 안다: 그 밖의 대상에는 실행 단계를 만들지 않는다
            "ACTION_TARGETS": action_targets,
        },
    }
    option = resolved.get("app_services") or {}
    keys = list(c.STACK_KEYS)
    if option.get("mode") == "deploy":
        steps[c.APPSIGNALS_KEY] = {"APP_SIGNALS_ENVIRONMENT": option.get("environment"),
                                   "APP_SIGNALS_SERVICES": ",".join(option.get("services") or [])}
        keys.append(c.APPSIGNALS_KEY)
    elif option.get("mode") == "remove":
        steps[c.APPSIGNALS_KEY] = {}          # 지우기만 한다: 공통 변수 말고는 넘기지 않는다
        keys.append(c.APPSIGNALS_KEY)
    out = {}
    for step in keys:
        merged = {**common, **steps[step]}
        out[step] = {name: value for name, value in merged.items() if value not in (None, "")}
    return out


def assert_values(values: dict) -> None:
    """스택 파라미터·태그처럼 이름이 고정된 값 묶음: 값이 모두 VALUE_RE 에 맞는 문자열인지."""
    for name, value in values.items():
        if not isinstance(name, str) or not isinstance(value, str) or not c.VALUE_RE.fullmatch(value):
            raise ValueError(f"value outside the allowed pattern: {str(name)[:60]}")


def assert_variables(variables: dict, *, mode: str = "web", strict: bool = True) -> None:
    """단계별 변수가 contract.STEP_ENV 의 이름뿐이고 값이 contract.VALUE_RE 에 맞는지. 아니면 ValueError.

    strict=False 는 웹 모드의 Cognito 설정이 없는 경우만 넘어간다 (그 경우는 사전 확인 P15 가 막는다).
    오류 문장에는 변수 이름만 넣는다 (값은 넣지 않는다).
    """
    if set(variables) - set(c.OPTIONAL_KEYS) != set(c.STACK_KEYS):
        raise ValueError("step variables: unexpected step list")
    _assert_optional_variables(variables)
    for step in c.STACK_KEYS:
        allowed = set(c.COMMON_STEP_ENV) | set(c.STEP_ENV[step])
        env = variables[step]
        for name, value in env.items():
            if name not in allowed:
                raise ValueError(f"step variable not allowed for {step}: {str(name)[:60]}")
            if not isinstance(value, str) or not value or not c.VALUE_RE.fullmatch(value):
                raise ValueError(f"step variable value outside the allowed pattern: {step}.{name}")
        required = [*c.COMMON_STEP_ENV, *REQUIRED_STEP_ENV[step]]
        if strict and step == "workflow" and mode == "web":
            required += WEB_REQUIRED_WORKFLOW_ENV
        for name in required:
            if name not in env:
                raise ValueError(f"step variable missing: {step}.{name}")
    workflow = variables["workflow"]
    if workflow["ALARM_TRIGGER_STATE"] not in ALARM_STATES or workflow["AMP_LABEL_MODE"] not in LABEL_MODES:
        raise ValueError("step variable value outside the allowed set: workflow")
    prefixes = frozen_split(workflow["ALLOWED_APPROVER_PREFIXES"])
    if not prefixes or ",".join(prefixes) != workflow["ALLOWED_APPROVER_PREFIXES"] \
            or any(not p.endswith("/") or ":assumed-role/" not in p for p in prefixes):
        raise ValueError("step variable value is not a list of approver prefixes: workflow.ALLOWED_APPROVER_PREFIXES")
    for step in c.STACK_KEYS:
        if not c.ENV_NAME_RE.fullmatch(variables[step]["ENV_NAME"]) or not _valid_prefix(variables[step]["INFRA_PREFIX"]):
            raise ValueError(f"step variable value outside the allowed pattern: {step}.ENV_NAME or INFRA_PREFIX")
    if not HARNESS_RE.fullmatch(variables["harness"]["HARNESS_NAME"]):
        raise ValueError("step variable value outside the allowed pattern: harness.HARNESS_NAME")
    if not COGNITO_GROUP_RE.fullmatch(workflow.get("COGNITO_APPROVER_GROUP", "x")) \
            or not REDIS_JOB_RE.fullmatch(workflow["REDIS_JOB"]):
        raise ValueError("step variable value outside the template pattern: workflow")
    # 조사 대상을 정하는 곳: 네 단계가 같은 값을 받아야 한다 (없으면 접두사 방식)
    sources = {variables[step].get("TARGET_SOURCE", c.TARGET_SOURCES[0]) for step in ("bootstrap", "gateway", "executor", "workflow")}
    if len(sources) != 1 or not sources <= set(c.TARGET_SOURCES):
        raise ValueError("step variable value differs between steps: TARGET_SOURCE")
    monitoring = sources == {c.TARGET_SOURCE_MONITORING}
    raw_engines = variables["bootstrap"]["DB_ENGINES"]
    engines = [] if monitoring and raw_engines == c.NO_ENGINES else raw_engines.split(",")
    if (not engines and raw_engines != c.NO_ENGINES) or len(set(engines)) != len(engines) \
            or [e for e in c.ENGINES if e in engines] != engines:
        raise ValueError("step variable value is not a list of engines: bootstrap.DB_ENGINES")
    listed = variables["gateway"].get("ACTION_TARGETS", "")
    if listed != variables["executor"].get("ACTION_TARGETS", "") or listed != variables["workflow"].get("ACTION_TARGETS", "") \
            or (listed and not monitoring):
        raise ValueError("step variable not allowed or differs between steps: ACTION_TARGETS")
    items = [part for part in listed.split(",") if part]
    for item in items:
        if not c.ACTION_TARGET_RE.fullmatch(item) or item.split(":")[0] not in engines:
            raise ValueError("step variable value is not a list of action targets: ACTION_TARGETS")
    if len({item.split(":")[2] for item in items}) != len(items):
        raise ValueError("step variable value lists a target twice: ACTION_TARGETS")
    # 추가 조치 대상: ACTION_TARGETS 에서 엔진마다 첫 항목 뒤에 오는 항목과 정확히 같아야 한다 (순서까지)
    first: set = set()
    later = [item for item in items if item.split(":")[0] in first or first.add(item.split(":")[0])]
    extra_items = [part for part in variables["bootstrap"].get("EXTRA_ACTION_TARGETS", "").split(",") if part]
    extra_arns = [part for part in variables["bootstrap"].get("EXTRA_MASTER_SECRET_ARNS", "").split(",") if part]
    shaped = [c.EXTRA_ACTION_TARGET_RE.fullmatch(item) for item in extra_items]
    if len(extra_items) != len(extra_arns) or len(extra_items) > c.MAX_EXTRA_ACTION_TARGETS or not all(shaped) \
            or not all(SECRET_ARN_RE.fullmatch(arn) for arn in extra_arns) \
            or any(not 1 <= int(match.group(5)) <= 65535 for match in shaped) \
            or [f"{match.group(1)}:{match.group(2)}:{match.group(3)}" for match in shaped] != later:
        raise ValueError("step variable value does not match the action targets: bootstrap.EXTRA_ACTION_TARGETS")
    retired = [part for part in variables["bootstrap"].get("EXTRA_RETIRED_TARGETS", "").split(",") if part]
    if retired and (not monitoring or any(not DB_ID_RE.fullmatch(name) for name in retired) or len(set(retired)) != len(retired)
                    or set(retired) & {match.group(3) for match in shaped}):
        raise ValueError("step variable value is not a list of earlier extra targets: bootstrap.EXTRA_RETIRED_TARGETS")
    extra = variables["gateway"].get("MONITORING_SECRET_ARNS", "")
    if extra and (not monitoring or not all(SECRET_ARN_RE.fullmatch(arn) for arn in extra.split(","))):
        raise ValueError("step variable value is not a list of secret ARNs: gateway.MONITORING_SECRET_ARNS")
    for engine in c.ENGINES:
        name = MASTER_SECRET_ENV[engine]
        if engine not in engines:
            if name in variables["bootstrap"]:      # 쓰지 않는 엔진의 마스터 시크릿은 넘기지 않는다
                raise ValueError(f"step variable not allowed for an unused engine: bootstrap.{name}")
        elif name not in variables["bootstrap"]:
            raise ValueError(f"step variable missing: bootstrap.{name}")
        elif not SECRET_ARN_RE.fullmatch(variables["bootstrap"][name]):
            raise ValueError(f"step variable value is not a secret ARN: bootstrap.{name}")
    if not CIDR_RE.fullmatch(variables["bootstrap"]["VPC_CIDR"]):
        raise ValueError("step variable value outside the allowed pattern: bootstrap.VPC_CIDR")
    for name in ("READONLY_USERNAME", "ACTION_USERNAME"):
        if not c.DB_USER_RE.fullmatch(variables["bootstrap"][name]):
            raise ValueError(f"step variable value outside the allowed pattern: bootstrap.{name}")


def _assert_optional_variables(variables: dict) -> None:
    """서비스 조사 도구 단계의 변수. 그 단계가 환경을 받으면 (배포) 워크플로도 같은 환경을 받아야 한다."""
    key = c.APPSIGNALS_KEY
    if key not in variables:
        return
    env = variables[key]
    allowed = set(c.COMMON_STEP_ENV) | set(c.STEP_ENV[key])
    for name, value in env.items():
        if name not in allowed:
            raise ValueError(f"step variable not allowed for {key}: {str(name)[:60]}")
        if not isinstance(value, str) or not value or not c.VALUE_RE.fullmatch(value):
            raise ValueError(f"step variable value outside the allowed pattern: {key}.{name}")
    for name in c.COMMON_STEP_ENV:
        if name not in env:
            raise ValueError(f"step variable missing: {key}.{name}")
    if not c.ENV_NAME_RE.fullmatch(env["ENV_NAME"]) or not _valid_prefix(env["INFRA_PREFIX"]):
        raise ValueError(f"step variable value outside the allowed pattern: {key}.ENV_NAME or INFRA_PREFIX")
    workflow_environment = (variables.get("workflow") or {}).get("APP_SIGNALS_ENVIRONMENT")
    if set(env) == set(c.COMMON_STEP_ENV):          # 지우는 단계
        if workflow_environment:
            raise ValueError("step variable not allowed while the service investigation stack is removed: "
                             "workflow.APP_SIGNALS_ENVIRONMENT")
        return
    environment, joined = env.get("APP_SIGNALS_ENVIRONMENT") or "", env.get("APP_SIGNALS_SERVICES") or ""
    names = joined.split(",") if joined else []
    if not c.APP_ENVIRONMENT_RE.fullmatch(environment) or not 1 <= len(names) <= c.MAX_APP_SERVICES \
            or len(set(names)) != len(names) or any(not c.SERVICE_NAME_RE.fullmatch(name) for name in names):
        raise ValueError(f"step variable value outside the allowed pattern: {key}")
    if workflow_environment != environment:
        raise ValueError("step variable differs from the service investigation step: workflow.APP_SIGNALS_ENVIRONMENT")


def deployer_parameters(inputs: dict, ctx: dict, *, deployment_id: str, job_token: str) -> dict:
    """<ENV>-ai-deployer 스택의 파라미터 (SPEC 2.5). Export 를 게시하지 않을 때 네트워크·엔드포인트 값은 비운다.
    쓰지 않는 엔진의 엔드포인트도 비운다 (스택은 값이 있는 엔진의 endpoint 만 게시한다)."""
    resolved = inputs["resolved"]
    publish = resolved.get("infra_mode") == "published"
    endpoints = resolved.get("endpoints") or {}
    return {
        "EnvName": ctx["env_name"], "DeploymentId": deployment_id, c.PARAM_JOB_TOKEN: job_token,
        "InfraPrefix": resolved.get("infra_prefix") or "",
        "PublishInfraExports": "true" if publish else "false",
        "VpcId": (resolved.get("vpc_id") or "") if publish else "",
        "PrivateSubnetIds": ",".join(resolved.get("subnet_ids") or []) if publish else "",
        "PostgreSQLEndpoint": (endpoints.get("postgresql") or "") if publish else "",
        "MySQLEndpoint": (endpoints.get("mysql") or "") if publish else "",
        "SQLServerEndpoint": (endpoints.get("sqlserver") or "") if publish else "",
        # 모니터링 대상을 조사하는 배포는 에이전트 계정을 만들 엔진이 없을 수 있다: 그때는 네트워크 값만 게시한다
        "AllowNoEngine": "true" if resolved.get("target_source") == c.TARGET_SOURCE_MONITORING and publish
        and not any(endpoints.values()) else "false",
    }
