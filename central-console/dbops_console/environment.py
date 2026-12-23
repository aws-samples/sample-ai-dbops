"""environment — 모니터링 대상(엔진/제외), 멀티계정·리전, 수집 주기, 인스턴스 등급 규칙의 백엔드 도메인.

읽기: read(repo)  /  변경안: plan(repo, payload) -> (file_changes, previous_payload, plan)
payload = {"kind": "monitoring|scope|schedules|assignments", ...}. 파일은 쓰지 않는다.
저장(로컬 파일) != 배포: 모든 plan 은 requires_redeploy=True, live_supported=False.

각 항목은 실제 소비 경로가 확인된 것만 supported=True 로 노출한다.
  monitoring  config.yaml monitoring.auto_discovery.{enabled_engines,excluded_identifiers}
              -> deploy.sh -> ConfigMap db-discovery-config -> auto-discovery/discovery.sh
  scope       config.yaml monitoring.auto_discovery.accounts -> deploy.sh(accounts.yaml) -> discovery.sh
  (Workshop)  monitoring/scope: auto-discovery/discovery-scope.json -> scripts/lib/dbops_discovery_scope.py
              -> 워크숍 배포 스크립트 deploy-all.sh(db-discovery-config DISCOVERY_*, 이 트리에는 없음)
              -> scripts/db-discovery.sh
  schedules   custom-metrics/monitoring-config.yaml tiers / engine_tiers / daily,
              config.yaml monitoring.auto_discovery.schedule(CronJob)
  assignments custom-metrics/monitoring-config.yaml instances(deploy-custom-metrics.sh resolve_grade)
              + script_assignments(별도 모듈, 있을 때만)
"""
import json
import re

from . import collection as C
from . import settings as S
from .collection import ConfigError

CONFIG_YAML = "config.yaml"
DISCOVERY_OVERRIDE = "central-console/config/discovery-overrides.json"
DISCOVERY_SETTINGS_LIB = "scripts/lib/dbops_discovery_settings.py"
MONITORING_CONFIG = C.CONFIG_REL
DISCOVERY_ENGINES = ("mysql", "postgresql", "sqlserver", "redis", "dynamodb")
OVERRIDE_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "redis")
GRADES = ("gold", "silver", "bronze", "none")
KINDS = ("monitoring", "scope", "schedules", "assignments")
MAX_ACCOUNTS = 50
MAX_EXCLUDED = 200
MAX_RULES = 100

_ACCOUNT_RE = re.compile(r"^[0-9]{12}$")
_ROLE_RE = re.compile(r"^arn:aws:iam::([0-9]{12}):role/[A-Za-z0-9+=,.@_/-]{1,512}$")
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]$")
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PATTERN_RE = re.compile(r"^[A-Za-z0-9_.*?-]{1,120}$")
_CRON_EVERY = re.compile(r"^\*/([1-9]|[1-5][0-9]) \* \* \* \*$")
_CRON_HOURLY = re.compile(r"^([0-9]|[1-5][0-9]) \* \* \* \*$")
_CRON_DAILY = re.compile(r"^([0-9]|[1-5][0-9]) ([0-9]|1[0-9]|2[0-3]) \* \* \*$")
_NAME_RE = re.compile(r"^[^\x00-\x1f\x7f\"\\]{0,100}$")

WS_SCOPE_LIB = "scripts/lib/dbops_discovery_scope.py"
PRODUCTION_UNSUPPORTED_ENGINES = {
    "oracle": "RDS Oracle 은 auto-discovery 대상이 아닙니다. config.yaml databases.rds_oracle 또는 scripts/add-manual-target.sh 로만 등록됩니다.",
}
SCOPE_EFFECT = {
    "new_discovery": True,
    "running_exporters": False,
    "static_targets": False,
    "cloudwatch": False,
    "reason": "엔진 끄기/제외 식별자는 자동 발견이 새 수집기를 만들지 않게 할 뿐입니다. 이미 실행 중인 수집기는 삭제하지 않으며"
              "(DB가 실제로 없어졌을 때만 자동 정리) 계속 수집될 수 있습니다. 기본 배포에서 만든 정적 수집기와 CloudWatch 수집 경로에는 적용되지 않습니다.",
}

NOTE_DEPLOY = "저장은 관리 작업공간 파일의 변경일 뿐 운영 배포가 아닙니다. 별도 재배포가 필요합니다."


# ─────────────────────────────────────────────────────────────────────────────
# 공통
# ─────────────────────────────────────────────────────────────────────────────
def _variant(repo):
    return S.variant(repo)


def _doc(repo, rel):
    path = C.safe_repo_path(repo, rel)
    if not path.is_file():
        return None, None
    text = C.read_text(path)
    return text, C.safe_yaml(text, rel) or {}


def _auto_discovery(repo):
    text, doc = _doc(repo, CONFIG_YAML)
    if doc is None:
        return None, None, {}
    if C.safe_repo_path(repo, DISCOVERY_OVERRIDE).exists():
        lib = C.load_repo_module(repo, DISCOVERY_SETTINGS_LIB, "central_discovery_settings")
        try:
            doc = lib.effective(C.repo_root(repo), doc)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
    node = ((doc.get("monitoring") or {}).get("auto_discovery")) or {}
    if not isinstance(node, dict):
        raise ConfigError("monitoring.auto_discovery must be a mapping")
    return text, doc, node


def _unsupported(reason):
    return {"supported": False, "reason": reason}


def _string_list(value, label, limit):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError("%s must be a list" % label)
    if len(value) > limit:
        raise ConfigError("%s: at most %d items" % (label, limit))
    for item in value:
        if not isinstance(item, str):
            raise ConfigError("%s items must be strings" % label)
    return list(value)


def _reject_unknown(payload, allowed, label):
    unknown = set(payload) - set(allowed)
    if unknown:
        raise ConfigError("unknown %s keys: %s" % (label, ", ".join(sorted(unknown))))


class _Work(object):
    """경로별 작업 텍스트. 같은 파일을 여러 편집이 순차로 고친다."""

    def __init__(self, repo):
        self.repo = repo
        self.original = {}
        self.text = {}

    def get(self, rel):
        if rel not in self.text:
            path = C.safe_repo_path(self.repo, rel)
            if not path.is_file():
                raise ConfigError("%s not found" % rel)
            self.original[rel] = C.read_text(path)
            self.text[rel] = self.original[rel]
        return self.text[rel]

    def put(self, rel, text):
        self.get(rel)
        self.text[rel] = text

    def changes(self):
        out = []
        for rel in sorted(self.text):
            change = C.file_change(self.repo, rel, self.text[rel])
            if change:
                out.append(change)
        return out


# ─────────────────────────────────────────────────────────────────────────────
# 텍스트 편집(주석 보존 한 구역 치환)
# ─────────────────────────────────────────────────────────────────────────────
def _lf(func):
    """CRLF 파일을 LF 로 정규화해 편집한 뒤 CRLF 로 되돌린다(혼합 개행 방지)."""
    def wrapper(text, *args):
        crlf = "\r\n" in text
        out = func(text.replace("\r\n", "\n") if crlf else text, *args)
        return out.replace("\n", "\r\n") if crlf else out
    wrapper.__name__ = func.__name__
    return wrapper


def _quote(value):
    return json.dumps(value, ensure_ascii=False)


def _find_key_line(lines, indent, key, start=0, stop=None):
    pattern = re.compile(r"^%s%s\s*:(.*)$" % (" " * indent, re.escape(key)))
    for idx in range(start, len(lines) if stop is None else stop):
        if pattern.match(lines[idx]):
            return idx
    return None


def _block_end(lines, index, indent):
    """index 의 키 다음부터, 들여쓰기 > indent 인 줄(또는 중간 빈 줄)까지."""
    end = index + 1
    last = index + 1
    while end < len(lines):
        line = lines[end]
        if line.strip():
            cur = len(line) - len(line.lstrip())
            if cur <= indent:
                break
            last = end + 1
        end += 1
    return last


def _auto_discovery_range(lines):
    mon = _find_key_line(lines, 0, "monitoring")
    if mon is None:
        raise ConfigError("monitoring section not found in config.yaml")
    ad = _find_key_line(lines, 2, "auto_discovery", mon + 1)
    if ad is None:
        raise ConfigError("monitoring.auto_discovery not found in config.yaml")
    return ad, _block_end(lines, ad, 2)


def _render_accounts(accounts):
    if not accounts:
        return ["    accounts: []"]
    out = ["    accounts:"]
    for item in accounts:
        out.append("      - account_id: %s" % _quote(item["account_id"]))
        out.append("        role_arn: %s" % _quote(item["role_arn"]))
        out.append("        regions:")
        for region in item["regions"]:
            out.append("          - %s" % _quote(region))
        out.append("        description: %s" % _quote(item["name"]))
    return out


@_lf
def _set_accounts(text, accounts):
    lines = text.split("\n")
    ad, ad_end = _auto_discovery_range(lines)
    idx = _find_key_line(lines, 4, "accounts", ad + 1, ad_end)
    rendered = _render_accounts(accounts)
    if idx is None:
        # 키가 없던 레포: auto_discovery 블록 끝에 추가한다.
        return "\n".join(lines[:ad_end] + rendered + lines[ad_end:])
    end = _block_end(lines, idx, 4)
    return "\n".join(lines[:idx] + rendered + lines[end:])


@_lf
def _set_ad_value(text, key, value):
    """auto_discovery.<key> 스칼라/리스트 치환. 키 없으면 블록 끝에 추가."""
    lines = text.split("\n")
    ad, ad_end = _auto_discovery_range(lines)
    if _find_key_line(lines, 4, key, ad + 1, ad_end) is None:
        if isinstance(value, list):
            add = ["    %s: []" % key]
        else:
            add = ["    %s: %s" % (key, _quote(value))]
        text = "\n".join(lines[:ad_end] + add + lines[ad_end:])
    return S.set_yaml_value(text, "monitoring.auto_discovery.%s" % key, value)


@_lf
def _set_top_block(text, key, rendered):
    """최상위 key 블록을 rendered(줄 목록)로 치환(없으면 `instances:` 앞/파일 끝에 삽입)."""
    lines = text.split("\n")
    idx = _find_key_line(lines, 0, key)
    if idx is None:
        anchor = _find_key_line(lines, 0, "instances")
        pos = anchor if anchor is not None else len(lines)
        return "\n".join(lines[:pos] + rendered + [""] + lines[pos:])
    end = idx + 1
    last = idx + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.startswith((" ", "\t")):
            break
        if line.strip() and not line.lstrip().startswith("#"):
            last = end + 1
        end += 1
    return "\n".join(lines[:idx] + rendered + lines[last:])


# ─────────────────────────────────────────────────────────────────────────────
# read
# ─────────────────────────────────────────────────────────────────────────────
def _ws_scope_lib(repo):
    return C.load_repo_module(repo, WS_SCOPE_LIB, "discovery_scope")


def _ws_scope(repo):
    lib = _ws_scope_lib(repo)
    try:
        return lib, lib.load(C.repo_root(repo))
    except ValueError as exc:
        raise ConfigError(str(exc))


WS_APPLIES_WHEN = ("워크숍 배포 스크립트(deploy-all.sh)를 WORKSHOP_AUTO_DISCOVERY=true 로 실행할 때 db-discovery CronJob 에 "
                   "반영됩니다(콘솔에서 켜지지 않음). 이 저장소에는 그 스크립트가 없어 저장만으로는 반영되지 않습니다.")


def _read_monitoring_workshop(repo):
    lib, doc = _ws_scope(repo)
    engines = [{"engine": e, "enabled": e in doc["engines"], "supported": True, "reason": None} for e in lib.ENGINES]
    engines += [{"engine": e, "enabled": False, "supported": False, "reason": r} for e, r in lib.UNSUPPORTED_ENGINES.items()]
    return {
        "supported": True,
        "engines": engines,
        "excluded_identifiers": {
            "supported": True,
            "items": list(doc["excluded_identifiers"]),
            "reason": None,
            "format": "'<식별자>'(모든 대상) 또는 '<12자리계정>:<리전>:<식별자>'(그 대상만). DB instance/cluster/ElastiCache cluster id 정확 일치.",
        },
        "scope_effect": dict(SCOPE_EFFECT),
        "applies_when": WS_APPLIES_WHEN,
        "source": lib.SCOPE_REL,
        "consumers": [WS_SCOPE_LIB, "scripts/db-discovery.sh"],
    }


def _monitoring_engines(repo, doc, node):
    engines = node.get("enabled_engines", ["mysql", "postgresql"])
    allowed = DISCOVERY_ENGINES + ("oracle",)
    if (not isinstance(engines, list) or any(not isinstance(e, str) or e not in allowed for e in engines)
            or len(engines) != len(set(engines))):
        raise ConfigError("monitoring.auto_discovery.enabled_engines must be a unique list of supported engines")
    engines = list(engines)
    if C.safe_repo_path(repo, DISCOVERY_OVERRIDE).exists():
        lib = C.load_repo_module(repo, DISCOVERY_SETTINGS_LIB, "central_discovery_settings")
        try:
            override = lib.load(C.repo_root(repo), lib.identity(doc))
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if override is not None and "enabled_engines" in override["auto_discovery"]:
            return list(override["auto_discovery"]["enabled_engines"])
    from . import binding
    if binding.central_targets(repo):
        from . import targets
        oracle = bool((doc.get("databases") or {}).get("rds_oracle")) or any(t.get("engine") == "oracle" for t in targets.list_targets(repo))
        if oracle and "oracle" not in engines:
            engines.append("oracle")
    return engines


def _read_monitoring(repo, variant):
    if variant != "production":
        return _read_monitoring_workshop(repo)
    _, doc, node = _auto_discovery(repo)
    enabled = _monitoring_engines(repo, doc, node)
    engines = []
    from . import binding
    central = binding.central_targets(repo)
    legacy_off = set()
    explicit_off = set()
    if central:
        lib = C.load_repo_module(repo, DISCOVERY_SETTINGS_LIB, "central_discovery_settings")
        try:
            prior = lib.load(C.repo_root(repo), lib.identity(doc))
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if prior:
            prior_node = prior["auto_discovery"]
            explicit_off = set(prior_node.get("explicit_off", []))
            legacy_off = (set(prior_node.get("legacy_off", [])) if "explicit_off" in prior_node else
                          set(DISCOVERY_ENGINES + ("oracle",)) - set(prior_node["enabled_engines"])
                          if "enabled_engines" in prior_node else set())
    for name in DISCOVERY_ENGINES:
        engines.append({
            "engine": name,
            "enabled": name in enabled,
            "supported": True,
            "legacy_off": name in legacy_off,
            "explicit_off": name in explicit_off,
            "setting_scope": "discovery_and_scrape" if central else "discovery_only",
            "reason": None if name in ("mysql", "postgresql") else
            "discovery.sh 가 엔진 토큰을 인식하지만 검증 범위는 mysql/postgresql(Aurora 포함) 입니다.",
        })
    for name, reason in PRODUCTION_UNSUPPORTED_ENGINES.items():
        engines.append({"engine": name, "enabled": name in enabled if central else False, "supported": central,
                        "legacy_off": name in legacy_off,
                        "explicit_off": name in explicit_off,
                        "setting_scope": "manual_static_scrape" if central else "discovery_only",
                        "reason": "Oracle은 수동/정적 등록의 스크레이프만 제어합니다. 자동발견은 지원하지 않습니다." if central else reason})
    excluded = node.get("excluded_identifiers") or []
    scope_effect = dict(SCOPE_EFFECT)
    if central:
        scope_effect.update(static_targets=True, scrape_jobs="verified_db_jobs_only",
                            reason="엔진 선택은 자동발견과 증명된 DB scrape job에만 적용됩니다. 이미 실행 중인 Exporter는 삭제하지 않으며, Prometheus 재적재·실제 수집 여부와 CloudWatch API 조회 중단은 별도로 확인해야 합니다.")
    return {
        "supported": True,
        "engines": engines,
        "excluded_identifiers": {"supported": True, "items": list(excluded), "reason": None},
        "auto_discovery_enabled": bool(node.get("enabled", False)),
        "scope_effect": scope_effect,
        "source": "config.yaml monitoring.auto_discovery.enabled_engines / excluded_identifiers",
    }


def _read_scope_workshop(repo):
    lib, doc = _ws_scope(repo)
    return {
        "supported": True,
        "accounts": [dict(a, enabled=True) for a in doc["accounts"]],
        "empty_means": "accounts 가 비어 있으면 기존과 같이 배포 계정/AWS_REGION 단일 대상입니다.",
        "enabled_semantics": "개별 계정 enabled 소비 경로가 없습니다. 목록에서 제거 = 비활성(기존 Exporter 는 보존).",
        "hub": "허브 계정은 배포 스크립트 실행 계정(ACCOUNT_ID)입니다. 렌더 시 허브 외 계정은 role_arn 필수이며, CronJob 활성화 전 검증 Job 이 대상별 AssumeRole·호출자 계정·describe 를 확인합니다.",
        "isolation": "허브 계정·허브 리전 외 대상의 Exporter 자원명/db_instance 에 대상별 접미사(-t<8hex>)를 붙여 같은 식별자의 DB 를 분리합니다.",
        "limits": [
            "대상 DB 도 Name 태그(ElastiCache 는 cluster id)에 WORKSHOP_NAME 이 포함돼야 발견됩니다(허브와 같은 규칙).",
            "대상 역할은 multi-account/cross-account-role-cfn.yaml 로 사전 구성(HubEksRoleName=<WORKSHOP_NAME>-db-discovery-role, ExternalId 기본값)해야 합니다.",
            "대상 계정/리전 DB 로의 네트워크 경로(multi-account/network-connectivity-guide.md)는 이 도구가 만들지 않습니다.",
            "지표의 account_id/region 라벨은 Prometheus 정적값(허브)입니다. 대상 구분은 db_instance 접미사로 합니다.",
        ],
        "applies_when": WS_APPLIES_WHEN,
        "source": lib.SCOPE_REL,
    }


def _read_scope(repo, variant):
    if variant != "production":
        return _read_scope_workshop(repo)
    _, doc, node = _auto_discovery(repo)
    raw = node.get("accounts") or []
    accounts = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        accounts.append({
            "account_id": str(item.get("account_id", "")),
            "name": str(item.get("description", "")),
            "role_arn": str(item.get("role_arn", "") or ""),
            "regions": [str(r) for r in (item.get("regions") or [])],
            "enabled": True,
        })
    return {
        "supported": True,
        "accounts": accounts,
        "empty_means": "수집 계정을 따로 지정하지 않으면 배포 시 현재 계정/리전(%s)만 대상으로 설정합니다." % (doc.get("aws_region") or "미지정"),
        "enabled_semantics": "계정별 사용 스위치는 지원하지 않습니다. 목록에서 제거하면 이 계정의 수집이 중지됩니다.",
        "source": "자동 발견 수집 계정 설정",
    }


def _engine_tiers(repo):
    _, doc = _doc(repo, MONITORING_CONFIG)
    block = (doc or {}).get("engine_tiers") or {}
    return block if isinstance(block, dict) else {}


def _engine_daily():
    try:
        from . import engine_daily  # 엔진별 daily 시각(별도 담당 모듈, 있을 때만)
        return engine_daily
    except ImportError:
        return None


def _read_schedules(repo, variant):
    base = C.read(repo)
    engine_daily = _engine_daily()
    daily_items = engine_daily.read(repo)["engines"] if engine_daily else {}
    tiers = {}
    _, doc = C._document(repo)
    for tier in C.TIERS:
        spec = C.TIER_SPEC[tier]
        lo, hi = C._effective_range(C._tier_node(doc, tier), tier)
        tiers[tier] = {"value": base[tier], "unit": spec["unit"], "min": lo, "max": hi}
    overrides = _engine_tiers(repo)
    per_engine = []
    daily_reason = (
        "daily 는 time/timezone 1세트이며 대상(targets[].engine)만 엔진을 가진다(scripts/lib/dbops_daily/config.py). 엔진별 시각은 소비 경로가 없다."
    )
    for engine in OVERRIDE_ENGINES:
        supported = engine in OVERRIDE_ENGINES
        own = overrides.get(engine) or {}
        etiers = {}
        for tier in C.TIERS:
            override = own.get(tier) if supported else None
            etiers[tier] = dict(
                tiers[tier],
                value=override if override is not None else (None if engine == "redis" else tiers[tier]["value"]),
                override=override,
                inherited=override is None,
                supported=engine != "redis" or tier == "realtime",
                reason="Valkey / Redis는 매 수집에 INFO와 Lua 전 항목을 읽어 tier를 나누지 않습니다." if engine == "redis" and tier != "realtime" else None,
            )
        per_engine.append({
            "engine": engine,
            "supported": supported,
            "reason": "Valkey / Redis 초 단위는 실제 Prometheus scrape 주기입니다(INFO + Lua 전체). 빈 값은 배포된 scrape 기본값이며 분·시간 tier 분리는 없습니다. 새 relabel 및 propagate 설치가 필요합니다." if engine == "redis" else None,
            "tiers": etiers,
            "daily": dict(daily_items[engine]) if engine in daily_items else dict(
                supported=False, reason=daily_reason, shared=True,
                enabled=base["daily"]["enabled"], time=base["daily"]["time"],
                timezone=base["daily"]["timezone"], ready=base["daily_ready"], blockers=base["daily_blockers"],
            ),
        })
    result = {
        "tiers": tiers,
        "collection": {"engines": base["engines"], "notes": base["notes"]},
        "per_engine": {
            "supported": True,
            "items": per_engine,
            "engines": per_engine,
            "semantics": "SQL 엔진은 비어 있으면 공통 주기를 쓰고 초 단위 주기는 공통값 이상입니다. Valkey/Redis 초 단위는 실제 수집 주기이며 미설정이면 배포된 수집 작업 기본값을 사용합니다(여기서는 확인되지 않음).",
            "consumers": ["수집 주기 설정 생성기", "엔진별 수집기 배포"],
        },
        "daily": {
            "enabled": base["daily"]["enabled"],
            "time": base["daily"]["time"],
            "timezone": base["daily"]["timezone"],
            "ready": base["daily_ready"],
            "blockers": base["daily_blockers"],
            "per_engine": {
                "supported": True,
                "source": engine_daily.SOURCE,
                "consumers": list(engine_daily.CONSUMERS),
                "semantics": "엔진별 time/timezone 덮어쓰기(null=공통 상속). enabled 는 공통. 요청은 {kind, engine, daily} 단독.",
            } if engine_daily else _unsupported(
                "daily 는 time/timezone 1세트이며 대상(targets[].engine)만 엔진을 가진다(scripts/lib/dbops_daily/config.py). 엔진별 시각은 소비 경로가 없다."
            ),
        },
        "source": MONITORING_CONFIG,
    }
    if variant == "production":
        _, _, node = _auto_discovery(repo)
        result["discovery_schedule"] = {
            "supported": True,
            "value": node.get("schedule", "*/5 * * * *"),
            "allowed": ["*/N * * * * (N 1~59)", "M * * * *", "M H * * *"],
            "applies_when": "auto_discovery.enabled=true 로 배포될 때(CronJob 은 suspended 로 apply 후 활성화 단계에서 해제)",
        }
    else:
        result["discovery_schedule"] = _unsupported(
            "Workshop 의 WORKSHOP_AUTO_DISCOVERY_SCHEDULE 는 콘솔 환경변수 허용목록에 연결되어 있지 않습니다."
        )
    return result


def _read_instance_rules(repo):
    _, doc = _doc(repo, MONITORING_CONFIG)
    items = []
    for rule in (doc or {}).get("instances") or []:
        if isinstance(rule, dict):
            items.append({"pattern": str(rule.get("pattern", "")), "grade": str(rule.get("grade", ""))})
    return items


def _script_assignments():
    try:
        from . import script_assignments  # 별도 담당 모듈(있을 때만)
        return script_assignments
    except ImportError:
        return None


def _read_assignments(repo):
    result = {
        "instance_rules": {
            "supported": True,
            "items": _read_instance_rules(repo),
            "source": "custom-metrics/monitoring-config.yaml instances (resolve_grade: fnmatch 첫 매칭)",
        },
    }
    module = _script_assignments()
    if module is None:
        result["scripts"] = _unsupported("script_assignments 모듈이 이 레포에 없습니다.")
    else:
        result["scripts"] = module.read(repo)
    return result


def read(repo):
    variant = _variant(repo)
    return {
        "variant": variant,
        "monitoring": _read_monitoring(repo, variant),
        "scope": _read_scope(repo, variant),
        "schedules": _read_schedules(repo, variant),
        "assignments": _read_assignments(repo),
        "catalog": {"engines": list(DISCOVERY_ENGINES), "override_engines": list(OVERRIDE_ENGINES), "grades": list(GRADES)},
        "notes": [NOTE_DEPLOY, "저장만으로 운영에 반영되지 않습니다. 별도 배포가 필요하며 이 화면에서는 즉시 적용을 지원하지 않습니다."],
    }


# ─────────────────────────────────────────────────────────────────────────────
# plan
# ─────────────────────────────────────────────────────────────────────────────
def _plan_meta(notes=None, commands=None):
    return {
        "live_supported": False,
        "requires_redeploy": True,
        "notes": [NOTE_DEPLOY] + list(notes or []),
        "manual_commands": list(commands or []),
    }


def _require_production(variant, kind):
    if variant != "production":
        raise ConfigError("%s 는 이 레포(Workshop)에서 지원하지 않습니다(read().%s.reason 참조)" % (kind, kind))


def _ws_scope_change(repo, lib, doc, previous, notes):
    try:
        text = lib.dump(doc)
    except ValueError as exc:
        raise ConfigError(str(exc))
    change = C.file_change(repo, lib.SCOPE_REL, text)
    notes = list(notes) + [WS_APPLIES_WHEN]
    return ([change] if change else []), previous, _plan_meta(notes)


def _plan_monitoring_workshop(repo, payload):
    _reject_unknown(payload, ("kind", "engines", "excluded_identifiers"), "monitoring")
    lib, doc = _ws_scope(repo)
    previous = {"kind": "monitoring", "engines": list(doc["engines"]), "excluded_identifiers": list(doc["excluded_identifiers"])}
    wanted = dict(doc)
    if "engines" in payload:
        wanted["engines"] = payload["engines"]
    if "excluded_identifiers" in payload:
        wanted["excluded_identifiers"] = payload["excluded_identifiers"]
    try:
        wanted = lib.validate(wanted)
    except ValueError as exc:
        raise ConfigError(str(exc))
    return _ws_scope_change(repo, lib, wanted, previous, [SCOPE_EFFECT["reason"]])


def _plan_scope_workshop(repo, payload):
    _reject_unknown(payload, ("kind", "accounts"), "scope")
    if "accounts" not in payload:
        raise ConfigError("scope: accounts 필요(빈 목록 = 배포 계정/AWS_REGION 단일)")
    lib, doc = _ws_scope(repo)
    previous = {"kind": "scope", "accounts": [dict(a) for a in doc["accounts"]]}
    try:
        wanted = lib.validate(dict(doc, accounts=payload["accounts"]))
    except ValueError as exc:
        raise ConfigError(str(exc))
    notes = ["허브 외 계정의 role_arn 필수 여부는 배포 계정(ACCOUNT_ID)이 정해지는 배포 스크립트 렌더에서 다시 검증합니다.",
             "대상 역할의 신뢰정책/권한과 네트워크 경로는 이 도구가 만들지 않습니다(사전 구성 필요)."]
    if doc["accounts"] and not wanted["accounts"]:
        notes.append("accounts 를 비우면 배포 계정/AWS_REGION 단일 대상으로 돌아갑니다. 다른 대상의 기존 Exporter 는 삭제하지 않습니다.")
    return _ws_scope_change(repo, lib, wanted, previous, notes)


def _plan_monitoring(repo, payload, variant):
    if variant != "production":
        return _plan_monitoring_workshop(repo, payload)
    _reject_unknown(payload, ("kind", "engines", "excluded_identifiers", "confirm_off", "confirm_on"), "monitoring")
    from . import binding
    if not binding.central_targets(repo) and ("confirm_off" in payload or "confirm_on" in payload):
        raise ConfigError("중앙 바인딩 없이 엔진 확인을 저장할 수 없습니다")
    text, doc, node = _auto_discovery(repo)
    prev_engines = _monitoring_engines(repo, doc, node)
    prev_excl = list(node.get("excluded_identifiers") or [])
    previous = {"kind": "monitoring", "engines": prev_engines, "excluded_identifiers": prev_excl}
    work = _Work(repo)
    new_engines, new_excl = prev_engines, prev_excl
    if "engines" in payload:
        from . import binding
        allowed_engines = DISCOVERY_ENGINES + (("oracle",) if binding.central_targets(repo) else ())
        new_engines = _string_list(payload["engines"], "engines", len(allowed_engines))
        if not new_engines and not binding.central_targets(repo):
            raise ConfigError("engines: 최소 1개 필요(빈 목록은 discovery 가 '전체 활성'으로 해석하므로 저장하지 않음)")
        unsupported = [e for e in new_engines if e in PRODUCTION_UNSUPPORTED_ENGINES and e not in allowed_engines]
        if unsupported:
            raise ConfigError("engines: %s 는 지원하지 않습니다 — %s" % (unsupported[0], PRODUCTION_UNSUPPORTED_ENGINES[unsupported[0]]))
        bad = [e for e in new_engines if e not in allowed_engines]
        if bad or len(set(new_engines)) != len(new_engines):
            raise ConfigError("engines: %s 중 허용값(%s)이 아니거나 중복" % (bad or new_engines, "|".join(DISCOVERY_ENGINES)))
        new_engines = [e for e in allowed_engines if e in new_engines]
    if "excluded_identifiers" in payload:
        new_excl = _string_list(payload["excluded_identifiers"], "excluded_identifiers", MAX_EXCLUDED)
        for item in new_excl:
            if not _IDENT_RE.match(item):
                raise ConfigError("excluded_identifiers: 허용되지 않는 식별자 %r" % item)
        if len(set(new_excl)) != len(new_excl):
            raise ConfigError("excluded_identifiers: 중복")
    from . import binding
    if binding.central_targets(repo):
        if "engines" not in payload and ("confirm_off" in payload or "confirm_on" in payload):
            raise ConfigError("엔진 전환 없는 확인은 허용되지 않습니다")
        return _discovery_override_change(repo, doc, dict(node, excluded_identifiers=new_excl), previous,
                                          engines=new_engines if "engines" in payload else None, payload=payload)
    cfg = work.get(CONFIG_YAML)
    if new_engines != prev_engines:
        cfg = _set_ad_value(cfg, "enabled_engines", new_engines)
    if new_excl != prev_excl:
        cfg = _set_ad_value(cfg, "excluded_identifiers", new_excl)
    work.put(CONFIG_YAML, cfg)
    parsed = C.safe_yaml(cfg, CONFIG_YAML)["monitoring"]["auto_discovery"]
    if list(parsed.get("enabled_engines") or []) != new_engines or list(parsed.get("excluded_identifiers") or []) != new_excl:
        raise ConfigError("rewrite verification failed for monitoring")
    notes = ["제외 식별자는 DB instance/cluster identifier 정확 일치입니다(discovery.sh grep -qx)."]
    if not node.get("enabled", False):
        notes.append("auto_discovery.enabled=false 이므로 이 설정은 자동발견을 켠 배포부터 효력이 있습니다.")
    return work.changes(), previous, _plan_meta(notes, ["./deploy.sh  # auto-discovery 단계가 db-discovery-config 를 재렌더"])


def _discovery_override_change(repo, doc, node, previous, engines=None, payload=None):
    lib = C.load_repo_module(repo, DISCOVERY_SETTINGS_LIB, "central_discovery_settings")
    wanted = {"excluded_identifiers": list(node.get("excluded_identifiers") or []),
              "accounts": list(node.get("accounts") or [])}
    try:
        prior = lib.load(C.repo_root(repo), lib.identity(doc))
        stored = prior["auto_discovery"] if prior else {}
        unchanged_unset_engines = (engines is not None and "enabled_engines" not in stored
                                   and set(engines) == set(previous["engines"]))
        if unchanged_unset_engines:
            if "confirm_off" in (payload or {}) or "confirm_on" in (payload or {}):
                raise ConfigError("엔진 전환 없는 확인은 허용되지 않습니다")
            if prior is None and wanted["excluded_identifiers"] == previous["excluded_identifiers"]:
                raise ConfigError("변경된 값이 없습니다.")
        elif engines is not None:
            wanted["enabled_engines"] = list(engines)
        elif "enabled_engines" in stored:
            wanted["enabled_engines"] = list(stored["enabled_engines"])
        if "enabled_engines" in wanted:
            if "explicit_off" in stored:
                explicit = set(stored["explicit_off"])
                legacy = set(stored["legacy_off"])
            else:
                explicit = set()
                legacy = (set(DISCOVERY_ENGINES + ("oracle",)) - set(stored["enabled_engines"])
                          if "enabled_engines" in stored else set())
            if engines is not None:
                def confirmed(field):
                    value = (payload or {}).get(field, [])
                    if (not isinstance(value, list) or any(not isinstance(e, str) or e not in lib.ENGINES for e in value)
                            or len(value) != len(set(value))):
                        raise ConfigError("%s: 중복 없는 엔진 목록이 필요합니다" % field)
                    return set(value)
                off = set(previous["engines"]) - set(engines)
                on = (explicit | legacy) & set(engines)
                confirmed_on = confirmed("confirm_on")
                if not off and not on and ("confirm_off" in (payload or {}) or "confirm_on" in (payload or {})):
                    raise ConfigError("엔진 전환 없는 확인은 허용되지 않습니다")
                if confirmed("confirm_off") != off or confirmed_on != on:
                    raise ConfigError("엔진 OFF/재포함은 해당 엔진과 수집 중단·재개를 명시적으로 확인해야 합니다")
                explicit = (explicit | off) - set(engines)
                legacy -= set(engines)
            else:
                confirmed_on = set(stored.get("confirmed_on", []))
            if engines is not None or "explicit_off" in stored:
                wanted.update(explicit_off=sorted(explicit), legacy_off=sorted(legacy),
                              confirmed_off=sorted(explicit), confirmed_on=sorted(confirmed_on))
        elif payload and ("confirm_off" in payload or "confirm_on" in payload):
            raise ConfigError("엔진 전환 없는 확인은 허용되지 않습니다")
        text = lib.render(doc, wanted)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    change = C.file_change(repo, DISCOVERY_OVERRIDE, text)
    notes = ["설치기 config.yaml은 바꾸지 않습니다. 현재 설치 식별자에 묶인 중앙 관리 덮어쓰기를 저장합니다.",
             "운영 반영은 기존 db-discovery CronJob에 게시합니다. 기존 수집 중단은 별도 스크레이프 게시가 필요하며 Exporter/Secret/서비스 DB는 삭제하지 않습니다."]
    if "enabled_engines" in wanted:
        disabled = (sorted(set(wanted["explicit_off"]) | set(wanted["legacy_off"])) if "explicit_off" in wanted
                    else sorted(set(DISCOVERY_ENGINES + ("oracle",)) - set(wanted["enabled_engines"])))
        notes.append("명시 OFF 또는 이전 설정의 OFF 엔진: %s. 확인된 관리 job만 별도 게시에서 제외합니다. 현재 live job의 정확한 목록·건수는 저장 전 미리볼 수 없으며 게시 결과에 표시됩니다." % (", ".join(disabled) if disabled else "없음"))
    if node.get("excluded_identifiers"):
        notes.append("설치기 기준보다 식별자 제외로 범위를 좁히면 기존 AWS 플랫폼 job이 있는 동안 이후의 무관한 스크레이프 게시도 existing_exporter_scope_unprovable로 거부됩니다. 제외를 복원하고 새 변경을 승인하거나 별도 승인된 설치기 이행 절차가 필요합니다.")
    return ([change] if change else []), previous, _plan_meta(notes)


def _normalize_accounts(raw, hub_account):
    if not isinstance(raw, list):
        raise ConfigError("accounts 는 목록이어야 합니다(빈 목록 = 현재 계정/리전 단일 허브 대상)")
    if len(raw) > MAX_ACCOUNTS:
        raise ConfigError("accounts: 최대 %d개" % MAX_ACCOUNTS)
    seen, out = set(), []
    for pos, item in enumerate(raw):
        label = "accounts[%d]" % pos
        if not isinstance(item, dict):
            raise ConfigError("%s must be an object" % label)
        _reject_unknown(item, ("account_id", "name", "role_arn", "regions", "enabled"), label)
        if item.get("enabled", True) is not True:
            raise ConfigError("%s.enabled=false 는 지원하지 않습니다(목록에서 제거하세요)" % label)
        account_id = item.get("account_id")
        if not isinstance(account_id, str) or not _ACCOUNT_RE.match(account_id):
            raise ConfigError("%s.account_id 는 12자리 숫자 문자열" % label)
        if account_id in seen:
            raise ConfigError("%s.account_id 중복: %s" % (label, account_id))
        seen.add(account_id)
        role = item.get("role_arn", "") or ""
        if not isinstance(role, str):
            raise ConfigError("%s.role_arn must be a string" % label)
        if role:
            m = _ROLE_RE.match(role)
            if not m or m.group(1) != account_id:
                raise ConfigError("%s.role_arn 은 arn:aws:iam::%s:role/... 형식이어야 합니다" % (label, account_id))
        elif hub_account and account_id != hub_account:
            raise ConfigError("%s: 허브 계정(%s) 외 계정은 role_arn 이 필요합니다" % (label, hub_account))
        regions = _string_list(item.get("regions"), label + ".regions", 30)
        if not regions or len(set(regions)) != len(regions) or any(not _REGION_RE.match(r) for r in regions):
            raise ConfigError("%s.regions: 최소 1개, 중복 없는 리전 코드" % label)
        name = item.get("name", "")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ConfigError("%s.name: 100자 이하, 제어문자/따옴표/역슬래시 금지" % label)
        out.append({"account_id": account_id, "name": name, "role_arn": role, "regions": regions})
    return out


def _plan_scope(repo, payload, variant):
    if variant != "production":
        return _plan_scope_workshop(repo, payload)
    _reject_unknown(payload, ("kind", "accounts"), "scope")
    if "accounts" not in payload:
        raise ConfigError("scope: accounts 필요")
    text, doc, node = _auto_discovery(repo)
    current = _read_scope(repo, variant)["accounts"]
    previous = {"kind": "scope", "accounts": [dict((k, v) for k, v in a.items() if k != "enabled") for a in current]}
    hub = str(doc.get("aws_account_id") or "")
    accounts = _normalize_accounts(payload["accounts"], hub if _ACCOUNT_RE.match(hub) else "")
    from . import binding
    if binding.central_targets(repo):
        rendered = [{"account_id": a["account_id"], "role_arn": a["role_arn"], "regions": a["regions"], "description": a["name"]} for a in accounts]
        return _discovery_override_change(repo, doc, dict(node, accounts=rendered), previous)
    work = _Work(repo)
    cfg = _set_accounts(work.get(CONFIG_YAML), accounts)
    work.put(CONFIG_YAML, cfg)
    parsed = C.safe_yaml(cfg, CONFIG_YAML)["monitoring"]["auto_discovery"].get("accounts") or []
    if [(a["account_id"], a["role_arn"], a["regions"], a["description"]) for a in parsed] != [
        (a["account_id"], a["role_arn"], a["regions"], a["name"]) for a in accounts
    ]:
        raise ConfigError("rewrite verification failed for scope")
    notes = ["accounts 는 deploy.sh 가 accounts.yaml 로 그대로 렌더하고 discovery.sh 가 계정별 AssumeRole/리전 반복에 사용합니다.",
             "대상 계정의 역할 신뢰정책/권한은 이 도구가 만들지 않습니다(사전 구성 필요)."]
    if not accounts:
        notes.append("accounts 가 비어 있으면 deploy.sh 가 실행 시점의 AWS_ACCOUNT_ID/AWS_REGION 단일 허브 대상(role_arn 없음)으로 accounts.yaml 을 렌더합니다.")
    if not hub:
        notes.append("config.yaml aws_account_id 가 비어 있어 허브 계정 판별 없이 role_arn 형식만 검증했습니다.")
    return work.changes(), previous, _plan_meta(notes, ["./deploy.sh  # auto-discovery 단계가 accounts.yaml 을 재렌더"])


def _validate_cron(value):
    if not isinstance(value, str) or not (_CRON_EVERY.match(value) or _CRON_HOURLY.match(value) or _CRON_DAILY.match(value)):
        raise ConfigError("discovery_schedule: '*/N * * * *'(N 1~59) | 'M * * * *' | 'M H * * *' 만 허용")
    return value


def _engine_tiers_payload(repo, raw, new_tiers):
    if not isinstance(raw, dict):
        raise ConfigError("engine_tiers must be an object")
    _, doc = C._document(repo)
    result = {}
    for engine, per in raw.items():
        if engine not in OVERRIDE_ENGINES:
            raise ConfigError("engine_tiers.%s 는 지원하지 않습니다(허용: %s)" % (engine, "|".join(OVERRIDE_ENGINES)))
        if per is None:
            continue
        if not isinstance(per, dict):
            raise ConfigError("engine_tiers.%s must be an object" % engine)
        _reject_unknown(per, C.TIERS, "engine_tiers.%s" % engine)
        for tier, value in per.items():
            if engine == "redis" and tier != "realtime":
                raise ConfigError("Valkey / Redis는 실제 scrape 주기(realtime)만 설정합니다. standard/deep tier 분리는 없습니다.")
            if value is None:
                continue
            number = C._as_int(value, "engine_tiers.%s.%s" % (engine, tier))
            lo, hi = C._effective_range(C._tier_node(doc, tier), tier)
            if number < lo or number > hi:
                raise ConfigError("engine_tiers.%s.%s: %d 는 허용 범위 %d-%d %s 를 벗어납니다" % (engine, tier, number, lo, hi, C.TIER_SPEC[tier]["unit"]))
            if engine != "redis" and tier == "realtime" and number < new_tiers["realtime"]:
                raise ConfigError(
                    "engine_tiers.%s.realtime=%d 는 공통 realtime(%d, Prometheus scrape 주기)보다 짧을 수 없습니다" % (engine, number, new_tiers["realtime"])
                )
            result.setdefault(engine, {})[tier] = number
    return result


def _render_engine_tiers(value):
    if not value:
        return ["engine_tiers: {}"]
    out = ["engine_tiers:"]
    for engine in OVERRIDE_ENGINES:
        if engine in value:
            out.append("  %s:" % engine)
            for tier in C.TIERS:
                if tier in value[engine]:
                    out.append("    %s: %d" % (tier, value[engine][tier]))
    return out


def _plan_schedules(repo, payload, variant):
    _reject_unknown(payload, ("kind", "engine", "tiers", "engine_tiers", "daily", "discovery_schedule"), "schedules")
    base = C.read(repo)
    payload = dict(payload)
    engine = payload.pop("engine", None)
    engine_daily_payload = None
    if engine is not None and "daily" in payload:
        # 엔진별 daily 시각은 tiers 없이 단독 요청만 받는다(공통 daily 경로와 분리).
        engine_daily = _engine_daily()
        if engine_daily is None:
            raise ConfigError("엔진별 daily 는 이 레포에서 지원하지 않습니다(engine_daily 모듈 없음)")
        if set(payload) - {"kind"} != {"daily"}:
            raise ConfigError("engine + daily 요청에는 다른 필드(tiers/engine_tiers/discovery_schedule)를 함께 보낼 수 없습니다")
        engine_daily_payload = payload.pop("daily")
    elif engine is not None:
        # 엔진 지정: tiers 는 그 엔진의 덮어쓰기(null=제거)이며 다른 엔진 값은 보존한다. daily/discovery 는 엔진별이 아니다.
        if engine not in OVERRIDE_ENGINES:
            raise ConfigError("engine: %s 는 엔진별 주기를 지원하지 않습니다(허용: %s)" % (engine, "|".join(OVERRIDE_ENGINES)))
        if "engine_tiers" in payload or "daily" in payload or "discovery_schedule" in payload:
            raise ConfigError("engine 지정 시에는 tiers 만 허용(daily/discovery_schedule 은 엔진별이 아님)")
        given = payload.pop("tiers", None)
        if not isinstance(given, dict):
            raise ConfigError("engine 지정 시 tiers 객체 필요")
        _reject_unknown(given, C.TIERS, "tiers")
        merged = dict((e, dict(per)) for e, per in _engine_tiers(repo).items() if per)
        merged.setdefault(engine, {}).update(given)
        payload["engine_tiers"] = merged
    previous = {
        "kind": "schedules",
        "tiers": dict((t, base[t]) for t in C.TIERS),
        "engine_tiers": dict((e, dict((t, v) for t, v in per.items() if v is not None)) for e, per in _engine_tiers(repo).items() if per),
        "daily": dict((f, base["daily"][f]) for f in C.DAILY_FIELDS),
    }
    work = _Work(repo)
    if engine_daily_payload is not None:
        engine_daily = _engine_daily()
        override = engine_daily.read(repo)["engines"].get(engine, {}).get("override") or {}
        # 그대로 재요청하면 복원된다(null = 덮어쓰기 제거).
        previous = {"kind": "schedules", "engine": engine,
                    "daily": {"time": override.get("time"), "timezone": override.get("timezone")}}
        work.put(MONITORING_CONFIG, engine_daily.rewrite(repo, work.get(MONITORING_CONFIG), engine, engine_daily_payload))
        return work.changes(), previous, _plan_meta(
            ["엔진별 daily 시각(time/timezone)만 바꿉니다. enabled 는 공통 daily 설정입니다.",
             "CronJob 은 dbops_daily apply --approve(사람 실행) 때 엔진별 schedule/timeZone 으로 교체됩니다."],
            ["python3 scripts/daily-collection.py apply --approve  # 사람 실행: 엔진별 daily CronJob 교체"])
    core = {}
    if "tiers" in payload:
        if not isinstance(payload["tiers"], dict):
            raise ConfigError("tiers must be an object")
        _reject_unknown(payload["tiers"], C.TIERS, "tiers")
        core.update(payload["tiers"])
    if "daily" in payload:
        core["daily"] = payload["daily"]
    changes = C.build_changes(repo, core) if core else []
    if changes:
        work.put(MONITORING_CONFIG, changes[0]["after_text"])
    new_tiers = dict((t, int(core.get(t, base[t]))) for t in C.TIERS)
    if "engine_tiers" in payload:
        wanted = _engine_tiers_payload(repo, payload["engine_tiers"], new_tiers)
        text = work.get(MONITORING_CONFIG)
        work.put(MONITORING_CONFIG, _set_top_block(text, "engine_tiers", _render_engine_tiers(wanted)))
        parsed = C.safe_yaml(work.get(MONITORING_CONFIG), MONITORING_CONFIG).get("engine_tiers") or {}
        if parsed != wanted:
            raise ConfigError("rewrite verification failed for engine_tiers")
    elif MONITORING_CONFIG in work.text:
        pass
    if "discovery_schedule" in payload:
        _require_production(variant, "discovery_schedule")
        schedule = _validate_cron(payload["discovery_schedule"])
        _, _, node = _auto_discovery(repo)
        previous["discovery_schedule"] = node.get("schedule", "*/5 * * * *")
        cfg = _set_ad_value(work.get(CONFIG_YAML), "schedule", schedule)
        work.put(CONFIG_YAML, cfg)
        if C.safe_yaml(cfg, CONFIG_YAML)["monitoring"]["auto_discovery"].get("schedule") != schedule:
            raise ConfigError("rewrite verification failed for discovery_schedule")
    notes = [
        "공통 수집 주기와 엔진별 설정은 운영 반영 시 수집기 설정에 게시됩니다. 표본 저장 주기는 별도로 확인하세요.",
    ]
    if _engine_daily() is None:
        notes.append("일일 수집은 시각과 시간대 한 쌍으로 설정합니다. 엔진마다 다른 일일 수집 시각은 지원하지 않습니다.")
    if "daily" in core and not C.safe_repo_path(repo, "scripts/daily-collection.py").is_file():
        notes.append("일일 수집 실행 연결을 찾지 못했습니다. 저장만으로 예약 수집이 시작되지 않으며 별도 배포 연결이 필요합니다.")
    return work.changes(), previous, _plan_meta(notes, ["./scripts/central-sync.sh publish <engine> --version <v>  # tier 주기 반영"])


def _plan_instance_rules(repo, items):
    if not isinstance(items, list) or len(items) > MAX_RULES:
        raise ConfigError("instance_rules: 최대 %d개의 목록" % MAX_RULES)
    rules = []
    for pos, item in enumerate(items):
        if not isinstance(item, dict):
            raise ConfigError("instance_rules[%d] must be an object" % pos)
        _reject_unknown(item, ("pattern", "grade"), "instance_rules[%d]" % pos)
        pattern, grade = item.get("pattern"), item.get("grade")
        if not isinstance(pattern, str) or not _PATTERN_RE.match(pattern):
            raise ConfigError("instance_rules[%d].pattern: [A-Za-z0-9_.*?-] 1~120자" % pos)
        if grade not in GRADES:
            raise ConfigError("instance_rules[%d].grade: %s" % (pos, "|".join(GRADES)))
        rules.append({"pattern": pattern, "grade": grade})
    return rules


def _plan_assignments(repo, payload, variant):
    if "items" in payload or "source_hash" in payload:
        # UI 스크립트 배치 계약 {kind, items, source_hash[, engine]} 는 script_assignments 에 그대로 위임한다.
        if "instance_rules" in payload or "scripts" in payload:
            raise ConfigError("assignments: items/source_hash 와 instance_rules/scripts 는 한 요청에 함께 보낼 수 없습니다")
        module = _script_assignments()
        if module is None:
            raise ConfigError("scripts: script_assignments 모듈이 없어 지원하지 않습니다")
        changes, previous, meta = module.plan(repo, payload)
        merged = _plan_meta((meta or {}).get("notes", []), (meta or {}).get("manual_commands")
                            or ["./scripts/deploy-custom-metrics.sh  # 스크립트 배치 반영"])
        for key, value in (meta or {}).items():
            merged.setdefault(key, value)
        return list(changes or []), previous, merged
    _reject_unknown(payload, ("kind", "instance_rules", "scripts"), "assignments")
    previous = {"kind": "assignments"}
    work = _Work(repo)
    notes = []
    if "instance_rules" in payload:
        rules = _plan_instance_rules(repo, payload["instance_rules"])
        previous["instance_rules"] = _read_instance_rules(repo)
        rendered = ["instances:"]
        for rule in rules:
            rendered.append("  - pattern: %s" % _quote(rule["pattern"]))
            rendered.append("    grade: %s" % rule["grade"])
        if not rules:
            rendered = ["instances: []"]
        work.put(MONITORING_CONFIG, _set_top_block(work.get(MONITORING_CONFIG), "instances", rendered))
        parsed = C.safe_yaml(work.get(MONITORING_CONFIG), MONITORING_CONFIG).get("instances") or []
        if parsed != rules:
            raise ConfigError("rewrite verification failed for instance_rules")
        if not rules or rules[-1]["pattern"] != "*":
            notes.append("마지막 규칙이 '*' 가 아니라서 어느 규칙에도 맞지 않는 DB 는 기본 등급(deployment 설정)으로 처리됩니다.")
        notes.append("등급(grade)이 포함하는 tier 는 settings 섹션의 grades.<grade>.tiers 에서 편집합니다.")
    extra_changes = []
    if "scripts" in payload:
        module = _script_assignments()
        if module is None:
            raise ConfigError("scripts: script_assignments 모듈이 없어 지원하지 않습니다")
        changes, prev_scripts, meta = module.plan(repo, payload["scripts"])
        previous["scripts"] = prev_scripts
        extra_changes = list(changes or [])
        notes.extend((meta or {}).get("notes", []))
    own = work.changes()
    paths = set(c["path"] for c in own)
    for change in extra_changes:
        if change["path"] in paths:
            raise ConfigError("파일 충돌: %s 를 두 편집이 동시에 수정합니다" % change["path"])
    return own + extra_changes, previous, _plan_meta(notes, ["./scripts/deploy-custom-metrics.sh  # 등급 규칙·tier 반영"])


def plan(repo, payload):
    if not isinstance(payload, dict):
        raise ConfigError("environment payload must be an object")
    kind = payload.get("kind")
    if kind not in KINDS:
        raise ConfigError("environment payload.kind 는 %s 중 하나" % "|".join(KINDS))
    variant = _variant(repo)
    handler = {
        "monitoring": _plan_monitoring,
        "scope": _plan_scope,
        "schedules": _plan_schedules,
        "assignments": _plan_assignments,
    }[kind]
    changes, previous, meta = handler(repo, payload, variant)
    meta = dict(meta)
    meta["changed_paths"] = [c["path"] for c in changes]
    meta["noop"] = not changes
    return changes, previous, meta
