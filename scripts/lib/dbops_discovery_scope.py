#!/usr/bin/env python3
"""Workshop auto-discovery scope: engine on/off, excluded identifiers, account/region targets.

Stored in auto-discovery/discovery-scope.json (console change pipeline writes it; this module
never writes). The workshop deploy script (deploy-all.sh, not shipped in this tree) renders it
into db-discovery-config env literals that scripts/db-discovery.sh consumes. stdlib only, no cloud calls.

A missing file or an empty `accounts` list keeps the legacy single account/AWS_REGION run.
"""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

SCOPE_REL = "auto-discovery/discovery-scope.json"
VERSION = 1
ENGINES = ("mysql", "postgresql", "sqlserver", "redis")
UNSUPPORTED_ENGINES = {
    "oracle": "Workshop db-discovery.sh 에 Oracle exporter 매핑이 없습니다(deploy_exporter 미지원 엔진). Oracle 은 수동 대상으로만 수집합니다.",
    "dynamodb": "DynamoDB 는 db-discovery 가 아니라 CloudWatch(배포 계정/AWS_REGION) 경로로 수집되어 이 설정이 적용되지 않습니다.",
}
DEFAULT_EXTERNAL_ID = "db-monitoring-cross-account"
MAX_ACCOUNTS = 50
MAX_REGIONS = 30
MAX_EXCLUDED = 200

_ACCOUNT_RE = re.compile(r"^[0-9]{12}$")
_ROLE_RE = re.compile(r"^arn:aws:iam::([0-9]{12}):role/[A-Za-z0-9+=,.@_/-]{1,512}$")
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]$")
# RDS/ElastiCache identifiers: letters, digits, hyphens (no ':' or ','), so the scoped form is unambiguous.
_DB_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,62}$")
_NAME_RE = re.compile(r"^[^\x00-\x1f\x7f\"\\]{0,100}$")


class ScopeError(ValueError):
    pass


def default():
    return {"version": VERSION, "engines": list(ENGINES), "excluded_identifiers": [], "accounts": []}


def _reject_unknown(obj, allowed, label):
    unknown = set(obj) - set(allowed)
    if unknown:
        raise ScopeError("%s: 알 수 없는 키 %s" % (label, ", ".join(sorted(unknown))))


def _list(value, label, limit):
    if not isinstance(value, list):
        raise ScopeError("%s 는 목록이어야 합니다" % label)
    if len(value) > limit:
        raise ScopeError("%s: 최대 %d개" % (label, limit))
    if any(not isinstance(v, str) for v in value):
        raise ScopeError("%s 항목은 문자열이어야 합니다" % label)
    if len(set(value)) != len(value):
        raise ScopeError("%s: 중복 항목" % label)
    return list(value)


def validate_engines(value):
    engines = _list(value, "engines", len(ENGINES) + len(UNSUPPORTED_ENGINES))
    if not engines:
        raise ScopeError("engines: 최소 1개 필요(모두 끄려면 WORKSHOP_AUTO_DISCOVERY=false 사용)")
    for engine in engines:
        if engine in UNSUPPORTED_ENGINES:
            raise ScopeError("engines: %s 는 지원하지 않습니다 — %s" % (engine, UNSUPPORTED_ENGINES[engine]))
        if engine not in ENGINES:
            raise ScopeError("engines: %r 는 허용값(%s)이 아닙니다" % (engine, "|".join(ENGINES)))
    return [e for e in ENGINES if e in engines]


def parse_excluded(entry):
    """'<id>' (all targets) or '<account>:<region>:<id>' (one target) -> (account, region, id)."""
    parts = entry.split(":")
    if len(parts) == 1:
        account, region, ident = "", "", parts[0]
    elif len(parts) == 3:
        account, region, ident = parts
        if not _ACCOUNT_RE.match(account) or not _REGION_RE.match(region):
            raise ScopeError("excluded_identifiers: %r — 범위 지정은 <12자리계정>:<리전>:<식별자>" % entry)
    else:
        raise ScopeError("excluded_identifiers: %r — '<식별자>' 또는 '<계정>:<리전>:<식별자>'" % entry)
    if not _DB_ID_RE.match(ident):
        raise ScopeError("excluded_identifiers: %r — DB 식별자는 영문 시작, 영숫자/하이픈 63자 이하" % entry)
    return account, region, ident


def validate_excluded(value):
    items = _list(value, "excluded_identifiers", MAX_EXCLUDED)
    for item in items:
        parse_excluded(item)
    return items


def validate_accounts(value, hub_account=""):
    items = value if value is not None else []
    if not isinstance(items, list):
        raise ScopeError("accounts 는 목록이어야 합니다")
    if len(items) > MAX_ACCOUNTS:
        raise ScopeError("accounts: 최대 %d개" % MAX_ACCOUNTS)
    seen, out = set(), []
    for pos, item in enumerate(items):
        label = "accounts[%d]" % pos
        if not isinstance(item, dict):
            raise ScopeError("%s 는 객체여야 합니다" % label)
        _reject_unknown(item, ("account_id", "name", "role_arn", "regions", "enabled"), label)
        if item.get("enabled", True) is not True:
            raise ScopeError("%s.enabled=false 는 지원하지 않습니다(목록에서 제거하세요)" % label)
        account = item.get("account_id")
        if not isinstance(account, str) or not _ACCOUNT_RE.match(account):
            raise ScopeError("%s.account_id 는 12자리 숫자 문자열" % label)
        if account in seen:
            raise ScopeError("%s.account_id 중복: %s(리전은 regions 에 함께 나열)" % (label, account))
        seen.add(account)
        role = item.get("role_arn") or ""
        if not isinstance(role, str):
            raise ScopeError("%s.role_arn 은 문자열" % label)
        if role:
            match = _ROLE_RE.match(role)
            if not match or match.group(1) != account:
                raise ScopeError("%s.role_arn 은 arn:aws:iam::%s:role/<이름> 형식이어야 합니다(다른 계정 역할 금지)" % (label, account))
        elif hub_account and account != hub_account:
            raise ScopeError("%s: 배포(허브) 계정 %s 외 계정 %s 는 role_arn 이 필요합니다" % (label, hub_account, account))
        regions = _list(item.get("regions"), label + ".regions", MAX_REGIONS)
        if not regions or any(not _REGION_RE.match(r) for r in regions):
            raise ScopeError("%s.regions: 최소 1개의 리전 코드(예: ap-northeast-2)" % label)
        name = item.get("name", "")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ScopeError("%s.name: 100자 이하, 제어문자/따옴표/역슬래시 금지" % label)
        out.append({"account_id": account, "name": name, "role_arn": role, "regions": regions})
    return out


def validate(doc, hub_account=""):
    if not isinstance(doc, dict):
        raise ScopeError("discovery scope 는 객체여야 합니다")
    _reject_unknown(doc, ("version", "engines", "excluded_identifiers", "accounts"), "discovery scope")
    if doc.get("version", VERSION) != VERSION:
        raise ScopeError("discovery scope version 은 %d 이어야 합니다" % VERSION)
    if hub_account and not _ACCOUNT_RE.match(hub_account):
        raise ScopeError("허브 계정 ID 형식 오류: %r" % hub_account)
    return {
        "version": VERSION,
        "engines": validate_engines(doc.get("engines", list(ENGINES))),
        "excluded_identifiers": validate_excluded(doc.get("excluded_identifiers", [])),
        "accounts": validate_accounts(doc.get("accounts", []), hub_account),
    }


def load(repo, hub_account=""):
    path = Path(repo) / SCOPE_REL
    if not path.is_file():
        return default()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScopeError("%s 를 읽을 수 없습니다: %s" % (SCOPE_REL, str(exc)[:200]))
    return validate(doc, hub_account)


def dump(doc):
    return json.dumps(validate(doc), ensure_ascii=False, indent=2) + "\n"


def target_suffix(account, region):
    return "-t" + hashlib.sha256(("%s|%s" % (account, region)).encode("ascii")).hexdigest()[:8]


def targets(doc, hub_account, hub_region):
    """Flattened (account, region, role_arn, suffix). The hub account in the hub region keeps the
    legacy resource names (empty suffix); every other target gets a stable suffix so same-named
    DBs in different accounts/regions never share an exporter."""
    out, suffixes = [], set()
    for item in doc["accounts"]:
        for region in item["regions"]:
            legacy = item["account_id"] == hub_account and region == hub_region
            suffix = "" if legacy else target_suffix(item["account_id"], region)
            if suffix in suffixes:
                raise ScopeError("대상 접미사 충돌: %s/%s" % (item["account_id"], region))
            suffixes.add(suffix)
            out.append((item["account_id"], region, item["role_arn"], suffix))
    return out


def render_env(doc, hub_account, hub_region):
    if not _ACCOUNT_RE.match(hub_account or ""):
        raise ScopeError("render: 허브 계정 ID(12자리)가 필요합니다")
    if not _REGION_RE.match(hub_region or ""):
        raise ScopeError("render: 허브 리전 코드가 필요합니다")
    doc = validate(doc, hub_account)
    rows = targets(doc, hub_account, hub_region)
    return [
        ("DISCOVERY_HUB_ACCOUNT", hub_account),
        ("DISCOVERY_ENABLED_ENGINES", ",".join(doc["engines"])),
        ("DISCOVERY_EXCLUDED_IDENTIFIERS", ",".join(doc["excluded_identifiers"])),
        ("DISCOVERY_EXTERNAL_ID", DEFAULT_EXTERNAL_ID),
        ("DISCOVERY_TARGETS", ";".join("|".join(row) for row in rows)),
    ]


def assume_role_policy(doc):
    roles = sorted(set(a["role_arn"] for a in validate(doc)["accounts"] if a["role_arn"]))
    if not roles:
        return None
    return {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "AssumeConfiguredDiscoveryTargets",
            "Effect": "Allow",
            "Action": "sts:AssumeRole",
            "Resource": roles,
        }],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("validate", "render-env", "assume-role-policy"))
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--hub-account", default="")
    parser.add_argument("--hub-region", default="")
    args = parser.parse_args(argv)
    try:
        doc = load(args.repo, args.hub_account)
        if args.command == "render-env":
            for key, value in render_env(doc, args.hub_account, args.hub_region):
                if any(ord(c) < 32 for c in value):
                    raise ScopeError("unsafe value for %s" % key)
                print("%s=%s" % (key, value))
        elif args.command == "assume-role-policy":
            policy = assume_role_policy(doc)
            if policy:
                print(json.dumps(policy, indent=2))
        else:
            print("OK engines=%s excluded=%d accounts=%d" % (
                ",".join(doc["engines"]), len(doc["excluded_identifiers"]), len(doc["accounts"])))
    except ScopeError as exc:
        print("Invalid discovery scope: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
