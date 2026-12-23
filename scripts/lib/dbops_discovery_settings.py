"""Installation-scoped central discovery overrides; pure file reads, no cloud clients."""
from copy import deepcopy
import json
from pathlib import Path
import re

REL = "central-console/config/discovery-overrides.json"
SCHEMA = "dbops.central.discovery/v1"
ENGINES = ("mysql", "postgresql", "sqlserver", "redis", "dynamodb", "oracle")
MAX_BYTES = 262144


def identity(config):
    value = {"cluster": (config.get("eks") or {}).get("cluster_name"),
             "account_id": str(config.get("aws_account_id") or ""),
             "region": config.get("aws_region")}
    patterns = {"cluster": r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", "account_id": r"[0-9]{12}",
                "region": r"[a-z]{2}(?:-[a-z]+)+-[0-9]"}
    if any(not isinstance(value[k], str) or not re.fullmatch(patterns[k], value[k]) for k in patterns):
        raise ValueError("discovery override installation identity is unknown")
    return value


def validate(value, installation):
    if not isinstance(value, dict) or set(value) != {"schema", "installation", "auto_discovery"} or value["schema"] != SCHEMA:
        raise ValueError("invalid central discovery override schema")
    if value["installation"] != installation:
        raise ValueError("central discovery override belongs to a different installation")
    node = value["auto_discovery"]
    off_fields = {"explicit_off", "legacy_off", "confirmed_off", "confirmed_on"}
    if (not isinstance(node, dict) or not {"excluded_identifiers", "accounts"} <= set(node)
            or set(node) - ({"enabled_engines", "excluded_identifiers", "accounts"} | off_fields)):
        raise ValueError("invalid central discovery override fields")
    if set(node) & off_fields and (set(node) & off_fields != off_fields or "enabled_engines" not in node):
        raise ValueError("incomplete central discovery engine intent")
    for field in ("enabled_engines", "explicit_off", "legacy_off", "confirmed_off", "confirmed_on"):
        if field in node:
            engines = node[field]
            if (not isinstance(engines, list) or any(not isinstance(e, str) or e not in ENGINES for e in engines)
                    or len(set(engines)) != len(engines)):
                raise ValueError("invalid central discovery engines")
    if off_fields <= set(node):
        enabled, explicit, legacy = (set(node[field]) for field in ("enabled_engines", "explicit_off", "legacy_off"))
        if (enabled & (explicit | legacy) or explicit & legacy or
                set(node["confirmed_off"]) != explicit or not set(node["confirmed_on"]) <= enabled or
                set(node["confirmed_on"]) & (explicit | legacy)):
            raise ValueError("conflicting central discovery engine intent")
    excluded = node["excluded_identifiers"]
    if not isinstance(excluded, list) or len(excluded) > 200 or any(not isinstance(e, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", e) for e in excluded) or len(set(excluded)) != len(excluded):
        raise ValueError("invalid central discovery exclusion identifiers")
    accounts = node["accounts"]
    if not isinstance(accounts, list) or len(accounts) > 50:
        raise ValueError("invalid central discovery accounts")
    seen = set()
    for account in accounts:
        if not isinstance(account, dict) or set(account) != {"account_id", "role_arn", "regions", "description"}:
            raise ValueError("invalid central discovery account fields")
        aid, role, regions, name = (account[k] for k in ("account_id", "role_arn", "regions", "description"))
        if not isinstance(aid, str) or not re.fullmatch(r"[0-9]{12}", aid) or aid in seen:
            raise ValueError("invalid or duplicate central discovery account")
        seen.add(aid)
        if not isinstance(role, str) or (role and not re.fullmatch(r"arn:aws:iam::" + aid + r":role/[A-Za-z0-9+=,.@_/-]{1,512}", role)) or (not role and aid != installation["account_id"]):
            raise ValueError("central discovery cross-account role is required or invalid")
        if not isinstance(regions, list) or not regions or len(regions) > 30 or any(not isinstance(r, str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]", r) for r in regions) or len(set(regions)) != len(regions):
            raise ValueError("invalid central discovery account regions")
        if not isinstance(name, str) or len(name) > 100 or any(ord(c) < 32 or ord(c) == 127 or c in chr(34) + chr(92) for c in name):
            raise ValueError("invalid central discovery account description")
    return deepcopy(value)


def load(repo, installation=None):
    path = Path(repo).resolve() / REL
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("central discovery override must be a bounded ordinary file")
    def unique_keys(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate central discovery override field")
            value[key] = item
        return value

    def reject_constant(_value):
        raise ValueError("invalid central discovery value")

    value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys,
                       parse_constant=reject_constant)
    if installation is None:
        import yaml
        installation = identity(yaml.safe_load((Path(repo) / "config.yaml").read_text(encoding="utf-8")) or {})
    return validate(value, installation)


def effective(repo, config, installation=None):
    value = load(repo, installation or identity(config)) if (Path(repo) / REL).exists() else None
    if value is None:
        return deepcopy(config)
    out = deepcopy(config)
    out.setdefault("monitoring", {}).setdefault("auto_discovery", {}).update(value["auto_discovery"])
    return out


def render(config, node):
    value = {"schema": SCHEMA, "installation": identity(config), "auto_discovery": node}
    return json.dumps(validate(value, value["installation"]), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
