"""The manual-target registry: path resolution, normalization and validation.

The registry is a local YAML (or JSON) file an operator edits or the console writes through a
change. This module never writes it: callers get ``{path, before_text, after_text}`` file plans.

Normalization accepts the console's flat form ``{id, engine, host, port, database, secret_name,
grade}`` and the structured advanced form side by side. Credentials are refused outright: only a
reference to a pre-existing Kubernetes Secret is accepted.
"""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath

from . import engines
from .errors import (ManualTargetError, REASON_CREDENTIAL_INLINE,
                     REASON_CUSTOM_TIER_UNSUPPORTED, REASON_DUPLICATE, REASON_INVALID_INPUT,
                     REASON_PATH_REFUSED)

SCHEMA_VERSION = 1
REGISTRY_RELPATH = "central-console/manual-targets/registry.yaml"
GENERATED_RELDIR = "central-console/manual-targets/generated"

DNS1123_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\Z")
DNS1123_SUBDOMAIN = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?\Z")
HOST_RE = re.compile(r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,251}[A-Za-z0-9])?\Z")
LABEL_KEY_RE = re.compile(r"([a-z0-9A-Z]([-a-z0-9A-Z_.]{0,251}[a-z0-9A-Z])?/)?"
                          r"[a-z0-9A-Z]([-a-z0-9A-Z_.]{0,61}[a-z0-9A-Z])?\Z")
LABEL_VALUE_RE = re.compile(r"([a-z0-9A-Z]([-a-z0-9A-Z_.]{0,61}[a-z0-9A-Z])?)?\Z")
IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_$#.]{1,128}\Z")

# Custom metric tiers (MySQL/SQL Server sql_exporter collectors, the PostgreSQL extend-queries
# ConfigMap mount) are NOT rendered by a manual registration. A payload that asks for one is
# refused outright: accepting it would record a promise the rendered Deployment does not keep.
# When the sidecar path is implemented these keys become real instead of refused.
CUSTOM_TIER_KEYS = ("custom_metrics", "custom_queries", "custom_tier", "collectors", "tiers",
                    "sql_exporter", "sidecar", "extend_queries", "deep_metrics", "queries")

GRADES = ("gold", "silver", "bronze", "none")
MAX_TARGETS = 200
MAX_LABELS = 12

# A value that looks like a credential never belongs in this file.
CREDENTIAL_KEYS = ("password", "passwd", "pwd", "secret_value", "secretstring", "auth_token",
                   "token", "dsn", "data_source_name", "connection_string", "my_cnf_content",
                   "credentials", "auth", "apikey", "api_key", "access_key", "secret_key",
                   "private_key", "session_token")
SECRET_SCHEME_RE = re.compile(r"(?i)\b[a-z0-9+]+://[^/\s:@]+:[^/\s@]+@")

# target.secret.keys maps a ROLE to the NAME of a key inside the operator's Secret, so
# ``keys: {password: password}`` is the canonical schema, not an inline credential. The recursive
# credential deny must therefore read that one subtree as key names - a Kubernetes Secret key is
# [-._a-zA-Z0-9]{1,253} - while every other field keeps the strict deny. Anything that cannot be a
# Secret key name is refused there too, so a real password still cannot hide in this position.
_KEYS_SUBTREE_TRAIL = "target.secret.keys"   # a field path, not a credential
CANONICAL_SECRET_KEYS_TRAIL = _KEYS_SUBTREE_TRAIL
SECRET_KEY_NAME_RE = re.compile(r"[-._a-zA-Z0-9]{1,253}\Z")

# Labels this tool owns; an operator cannot override them from the registry file.
RESERVED_LABEL_KEYS = ("app", "target", "component", "exporter-type", "managed-by", "db-engine",
                       "db-instance", "db-source", "dbops-source", "dbops-target-id",
                       "dbops-deployment", "monitoring-grade", "account-id", "region",
                       "app.kubernetes.io/part-of", "secret-scope")

VARIANT_PRODUCTION = "production"
VARIANT_WORKSHOP = "workshop"
DEFAULT_NAMESPACE = {VARIANT_PRODUCTION: "db-monitoring", VARIANT_WORKSHOP: "observability"}
# A root without deploy.sh keeps the installer's script under installer/: that is the only
# deploy script in such a tree that renders a Prometheus scrape config.
DEPLOY_SCRIPT = {VARIANT_PRODUCTION: "deploy.sh", VARIANT_WORKSHOP: "installer/deploy.sh"}
WORKSHOP_MARKER = "scripts/central-sync.sh"


def repo_root(repo) -> Path:
    if repo is None:
        raise ManualTargetError(REASON_INVALID_INPUT, "a repository root path is required")
    root = Path(repo)
    if not root.is_absolute():
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "the repository root must be an absolute path, never the cwd")
    return root


def variant(repo) -> str:
    """Which repo flavour this root is, decided by what it actually contains."""
    root = repo_root(repo)
    if (root / "deploy.sh").exists():
        return VARIANT_PRODUCTION
    if (root / WORKSHOP_MARKER).exists():
        return VARIANT_WORKSHOP
    raise ManualTargetError(REASON_INVALID_INPUT,
                            "the repository root contains neither deploy.sh nor %s; "
                            "it is not an AWS_AI_DBOPS checkout" % WORKSHOP_MARKER)


def namespace_for(repo, override=None) -> str:
    name = str(override or "").strip() or DEFAULT_NAMESPACE[variant(repo)]
    if not DNS1123_LABEL.fullmatch(name) or name in ("default", "kube-system", "kube-public",
                                                     "kube-node-lease"):
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "namespace %r must be a dedicated monitoring namespace" % name)
    return name


def registry_path(repo, registry=None) -> Path:
    """Resolve the registry file, refusing anything outside the repository root."""
    root = repo_root(repo).resolve()
    relative = str(registry or REGISTRY_RELPATH).replace("\\", "/").strip()
    if not relative:
        raise ManualTargetError(REASON_INVALID_INPUT, "an empty registry path is not usable")
    candidate = Path(relative)
    resolved = (candidate if candidate.is_absolute() else root / candidate)
    try:
        resolved = resolved.resolve()
    except OSError:
        raise ManualTargetError(REASON_PATH_REFUSED, "the registry path cannot be resolved") from None
    try:
        resolved.relative_to(root)
    except ValueError:
        raise ManualTargetError(REASON_PATH_REFUSED,
                                "the registry file must live inside the repository root") from None
    if resolved.suffix.lower() not in (".yaml", ".yml", ".json"):
        raise ManualTargetError(REASON_PATH_REFUSED,
                                "the registry file must be .yaml, .yml or .json")
    return resolved


def relpath(repo, path) -> str:
    root = repo_root(repo).resolve()
    return str(PurePosixPath(Path(path).resolve().relative_to(root).as_posix()))


# ---------------------------------------------------------------- reading
def _parse(text: str, path: Path) -> dict:
    if not str(text or "").strip():
        return {"version": SCHEMA_VERSION, "targets": []}
    if path.suffix.lower() == ".json":
        try:
            body = json.loads(text)
        except ValueError as exc:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "the registry is not valid JSON: %s" % exc) from None
    else:
        try:
            import yaml
        except ImportError:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "PyYAML is required to read a YAML registry") from None
        try:
            body = yaml.safe_load(text)
        except Exception as exc:                                        # noqa: BLE001
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "the registry is not valid YAML: %s"
                                    % str(exc).splitlines()[0][:200]) from None
    if body is None:
        return {"version": SCHEMA_VERSION, "targets": []}
    if not isinstance(body, dict):
        raise ManualTargetError(REASON_INVALID_INPUT, "the registry must be a mapping")
    if int(body.get("version") or SCHEMA_VERSION) != SCHEMA_VERSION:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "unsupported registry version %r" % body.get("version"))
    targets = body.get("targets") or []
    if not isinstance(targets, list):
        raise ManualTargetError(REASON_INVALID_INPUT, "registry.targets must be a list")
    if len(targets) > MAX_TARGETS:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "the registry holds more than %d targets" % MAX_TARGETS)
    return {"version": SCHEMA_VERSION, "targets": targets}


def load(repo, registry=None) -> dict:
    """Read the registry. A missing file is an empty registry, not an error.

    The repository flavour is resolved first: a root that is not an AWS_AI_DBOPS checkout is
    refused rather than silently reported as "no targets registered".
    """
    flavour = variant(repo)
    path = registry_path(repo, registry)
    text = read_text(path)
    body = _parse(text or "", path)
    normalized = []
    seen = {}
    for index, entry in enumerate(body["targets"]):
        target = normalize(entry, repo=repo)
        where = seen.get(target["id"])
        if where is not None:
            raise ManualTargetError(REASON_DUPLICATE,
                                    "target id %r appears twice in the registry (entries %d and "
                                    "%d)" % (target["id"], where, index))
        seen[target["id"]] = index
        normalized.append(target)
    _refuse_duplicate_endpoints(normalized)
    return {"version": SCHEMA_VERSION, "path": path, "relpath": relpath(repo, path),
            "variant": flavour, "text": text, "exists": text is not None,
            "targets": normalized}


def read_text(path):
    path = Path(path)
    if not path.exists():
        return None
    if not path.is_file():
        raise ManualTargetError(REASON_PATH_REFUSED, "the registry path is not a regular file")
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------- normalizing
def _refuse_bad_secret_key_names(keys: dict, trail: str) -> None:
    """``secret.keys`` holds key NAMES. Accept a key name; refuse anything that cannot be one."""
    for role, value in sorted(keys.items()):
        here = "%s.%s" % (trail, role)
        if not isinstance(value, str) or not SECRET_KEY_NAME_RE.fullmatch(value.strip()):
            raise ManualTargetError(REASON_CREDENTIAL_INLINE,
                                    "%s must be the NAME of a key inside the operator's Secret "
                                    "(letters, digits, '-', '_', '.'), never a credential value"
                                    % here)
        if SECRET_SCHEME_RE.search(value):                              # pragma: no cover
            raise ManualTargetError(REASON_CREDENTIAL_INLINE,
                                    "%s looks like a connection string" % here)


def _refuse_credentials(entry: dict, trail: str = "target") -> None:
    for key, value in sorted(entry.items()):
        lowered = str(key).strip().lower().replace("-", "_")
        here = trail + "." + str(key)
        if isinstance(value, dict):
            if here == CANONICAL_SECRET_KEYS_TRAIL:
                _refuse_bad_secret_key_names(value, here)
            else:
                _refuse_credentials(value, here)
            continue
        if lowered in CREDENTIAL_KEYS and str(value or "").strip():
            raise ManualTargetError(REASON_CREDENTIAL_INLINE,
                                    "%s must not carry a credential value; reference a "
                                    "pre-existing Kubernetes Secret by name instead" % here)
        if isinstance(value, str) and SECRET_SCHEME_RE.search(value):
            raise ManualTargetError(REASON_CREDENTIAL_INLINE,
                                    "%s looks like a connection string with embedded credentials"
                                    % here)


def _text(entry: dict, *names, default="") -> str:
    for name in names:
        if name in entry and entry[name] is not None:
            return str(entry[name]).strip()
    return default


def _clean(value: str, field: str, *, pattern, hint: str) -> str:
    text = str(value or "").strip()
    if not pattern.fullmatch(text):
        raise ManualTargetError(REASON_INVALID_INPUT, "%s %r is invalid: %s" % (field, text, hint))
    return text


def _refuse_custom_tier(entry: dict) -> None:
    """Refuse a request for a custom metric tier instead of silently not delivering it."""
    asked = sorted(key for key in CUSTOM_TIER_KEYS
                   if key in entry and entry[key] not in (None, "", False, [], {}))
    if asked:
        raise ManualTargetError(REASON_CUSTOM_TIER_UNSUPPORTED,
                                "a manual registration renders the base exporter only: %s is not "
                                "supported because no sql_exporter sidecar and no extend-queries "
                                "mount are rendered. Remove the field; the custom tiers that "
                                "monitoring-grade names are not collected for manual targets."
                                % ", ".join(asked))


def normalize(entry, *, repo=None) -> dict:
    """Flat console form or structured form in, canonical structured target out."""
    if not isinstance(entry, dict):
        raise ManualTargetError(REASON_INVALID_INPUT, "a target must be a mapping")
    _refuse_credentials(entry)
    _refuse_custom_tier(entry)
    engine_spec = engines.spec(_text(entry, "engine"))
    target_id = _clean(_text(entry, "id", "name", "target_id"), "target id",
                       pattern=DNS1123_LABEL,
                       hint="use a DNS-1123 label (lowercase letters, digits and hyphens)")
    host = _clean(_text(entry, "host", "endpoint", "address"), "host", pattern=HOST_RE,
                  hint="use a bare IP or DNS name without a scheme, port, space or control "
                       "character")
    port = _port(entry, engine_spec)
    grade = _text(entry, "grade", default="silver").lower()
    if grade not in GRADES:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "grade %r is invalid (allowed: %s)" % (grade, ", ".join(GRADES)))
    target = {
        "id": target_id,
        "engine": engine_spec["engine"],
        "host": host,
        "port": port,
        "database": _database(entry, engine_spec),
        "service_name": _service_name(entry, engine_spec),
        "username": _username(entry, engine_spec),
        "grade": grade,
        "tls": _tls(entry, engine_spec),
        "secret": _secret(entry, engine_spec),
        "labels": _labels(entry),
        "topology_key": _text(entry, "topology_key", default="kubernetes.io/hostname"),
        "reason": _text(entry, "reason"),
    }
    if not LABEL_KEY_RE.fullmatch(target["topology_key"]):
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "topology_key %r is not a valid label key" % target["topology_key"])
    if repo is not None:
        target["namespace"] = namespace_for(repo, _text(entry, "namespace"))
    elif _text(entry, "namespace"):
        target["namespace"] = _text(entry, "namespace")
    return target


def _port(entry: dict, engine_spec: dict) -> int:
    raw = _text(entry, "port", default="")
    if not raw:
        return int(engine_spec["default_db_port"])
    if not raw.isdigit():
        raise ManualTargetError(REASON_INVALID_INPUT, "port %r must be a plain integer" % raw)
    port = int(raw)
    if not (1 <= port <= 65535):
        raise ManualTargetError(REASON_INVALID_INPUT, "port %d is out of range 1..65535" % port)
    return port


def _database(entry: dict, engine_spec: dict) -> str:
    value = _text(entry, "database", "dbname")
    if not engine_spec.get("database_field"):
        if value and engine_spec.get("service_name_field"):
            return ""                       # consumed by _service_name as the Oracle service name
        if value:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "engine %r takes no database field" % engine_spec["engine"])
        return ""
    if not value:
        return str(engine_spec.get("default_database") or "")
    return _clean(value, "database", pattern=IDENTIFIER_RE,
                  hint="use a plain identifier (letters, digits, _ $ # .)")


def _service_name(entry: dict, engine_spec: dict) -> str:
    # The console's flat form has a "database" field and no "service_name" field, so for an engine
    # that identifies the instance by service name (Oracle) the flat "database" IS the service
    # name. Accepting both at once would be ambiguous, so that is refused.
    value = _text(entry, "service_name", "service")
    if engine_spec.get("service_name_field"):
        flat = _text(entry, "database", "dbname")
        if flat and value and flat != value:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "engine %r identifies the instance by service name: supply "
                                    "either service_name or database, not two different values"
                                    % engine_spec["engine"])
        value = value or flat
    if not engine_spec.get("service_name_field"):
        if value:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "engine %r takes no service_name field" % engine_spec["engine"])
        return ""
    if not value:
        return str(engine_spec.get("default_service_name") or "")
    return _clean(value, "service_name", pattern=IDENTIFIER_RE,
                  hint="use a plain Oracle service name")


def _username(entry: dict, engine_spec: dict) -> str:
    """Only engines whose exporter takes the user as a non-secret argument accept one here."""
    value = _text(entry, "username", "user")
    if not value:
        return ""
    if engine_spec["engine"] not in ("oracle",):
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "engine %r reads the monitoring user from the Secret, so a "
                                "username field is refused here" % engine_spec["engine"])
    return _clean(value, "username", pattern=IDENTIFIER_RE, hint="use a plain database user name")


def _tls(entry: dict, engine_spec: dict) -> dict:
    raw = entry.get("tls")
    if raw is None or isinstance(raw, str):
        raw = {"mode": _text(entry, "tls", default="") or engine_spec["tls_default"]}
    if not isinstance(raw, dict):
        raise ManualTargetError(REASON_INVALID_INPUT, "target.tls must be a mapping or a mode string")
    _refuse_credentials(raw, "target.tls")
    mode = str(raw.get("mode") or engine_spec["tls_default"]).strip()
    assessment = engines.tls_assessment(engine_spec["engine"], mode)
    ack = str(raw.get("insecure_ack") or "").strip()
    if len(ack) > 500:
        raise ManualTargetError(REASON_INVALID_INPUT, "tls.insecure_ack is too long")
    declared_by = str(raw.get("enforced_by") or assessment["enforced_by"]).strip()
    if declared_by != assessment["enforced_by"]:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "tls.enforced_by %r disagrees with engine %r, where it is %r"
                                % (declared_by, engine_spec["engine"], assessment["enforced_by"]))
    return {"mode": assessment["mode"], "enforced_by": assessment["enforced_by"],
            "insecure_ack": ack}


def _secret(entry: dict, engine_spec: dict) -> dict:
    raw = entry.get("secret")
    if raw is None:
        raw = {}
    if isinstance(raw, str):
        raw = {"name": raw}
    if not isinstance(raw, dict):
        raise ManualTargetError(REASON_INVALID_INPUT, "target.secret must be a mapping or a name")
    _refuse_credentials(raw, "target.secret")
    name = str(raw.get("name") or _text(entry, "secret_name", "secretName")).strip()
    if not name:
        if engine_spec.get("secret_optional"):
            return {"name": "", "keys": {}, "absent_ack": str(raw.get("absent_ack") or "").strip()}
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "engine %r needs secret.name, the name of a Kubernetes Secret "
                                "that already exists in the monitoring namespace"
                                % engine_spec["engine"])
    name = _clean(name, "secret.name", pattern=DNS1123_SUBDOMAIN,
                  hint="use the DNS-1123 name of a Secret that already exists")
    keys = raw.get("keys") or {}
    if not isinstance(keys, dict):
        raise ManualTargetError(REASON_INVALID_INPUT, "target.secret.keys must be a mapping")
    resolved = {}
    for role, default in sorted(engine_spec["secret_keys"].items()):
        value = str(keys.get(role) or default).strip()
        if not value or len(value) > 253 or any(ch in value for ch in "\n\r\t \"'$`\\/"):
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "secret.keys.%s %r is not a usable Secret key" % (role, value))
        resolved[role] = value
    unknown = sorted(set(keys) - set(engine_spec["secret_keys"]))
    if unknown:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "secret.keys has unknown roles for engine %r: %s"
                                % (engine_spec["engine"], ", ".join(unknown)))
    return {"name": name, "keys": resolved, "absent_ack": ""}


def _labels(entry: dict) -> dict:
    raw = entry.get("labels") or {}
    if not isinstance(raw, dict):
        raise ManualTargetError(REASON_INVALID_INPUT, "target.labels must be a mapping")
    if len(raw) > MAX_LABELS:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "at most %d extra labels are accepted" % MAX_LABELS)
    labels = {}
    for key in sorted(raw):
        name = str(key).strip()
        value = str(raw[key] if raw[key] is not None else "").strip()
        if not LABEL_KEY_RE.fullmatch(name):
            raise ManualTargetError(REASON_INVALID_INPUT, "label key %r is invalid" % name)
        if not LABEL_VALUE_RE.fullmatch(value):
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "label value %r for %r is invalid" % (value, name))
        if name in RESERVED_LABEL_KEYS:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "label %r is owned by this tool and cannot be overridden"
                                    % name)
        labels[name] = value
    return labels


def _refuse_duplicate_endpoints(targets: list) -> None:
    endpoints = {}
    for target in targets:
        key = (target["engine"], target["host"].lower(), target["port"])
        other = endpoints.get(key)
        if other:
            raise ManualTargetError(REASON_DUPLICATE,
                                    "targets %r and %r both point at %s:%d for engine %r; one "
                                    "endpoint must be collected once"
                                    % (other, target["id"], target["host"], target["port"],
                                       target["engine"]))
        endpoints[key] = target["id"]


def deploy_script(repo) -> dict:
    """The deploy script that owns the Prometheus scrape config for this repo flavour."""
    name = DEPLOY_SCRIPT[variant(repo)]
    path = repo_root(repo) / name
    return {"relpath": name, "path": path, "text": read_text(path)}


def scrape_wiring_evidence(repo, job_name: str, *, fragment_relpath: str = "",
                           fragment_pending: bool = False) -> dict:
    """Is the manual scrape job actually reaching Prometheus? Evidence from the deploy script.

    Two wirings are recognised, because both are real:

    * ``job_literal`` - the script spells out ``job_name: <job>`` itself.
    * ``fragment_include`` - the script appends every fragment under
      ``central-console/manual-targets/generated/scrape/`` (this is what deploy.sh does,
      injecting the current DBOPS_DB_SCRAPE_INTERVAL/TIMEOUT per job). Then the
      job is collected when its fragment file exists; ``fragment_pending`` says the plan being
      built writes that fragment itself, which is reported as ``wired_on_write``.

    A missing or unreadable script is ``unknown``, never wired, so "deployed" is never mistaken
    for "collected".
    """
    script = deploy_script(repo)
    include_token = GENERATED_RELDIR + "/scrape"
    evidence = {"file": script["relpath"], "job": job_name, "wired": False, "status": "unknown",
                "mechanism": "", "line": 0, "matched": "", "fragment": fragment_relpath,
                "fragment_exists": False, "detail": ""}
    if fragment_relpath:
        evidence["fragment_exists"] = (repo_root(repo) / fragment_relpath).exists()
    text = script["text"]
    if text is None:
        evidence["detail"] = ("%s could not be read from this repository root, so whether the "
                              "manual scrape job is wired is unknown" % script["relpath"])
        return evidence
    needles = ("job_name: '%s'" % job_name, 'job_name: "%s"' % job_name,
               "job_name: %s" % job_name)
    include_line = 0
    include_matched = ""
    for number, line in enumerate(text.splitlines(), start=1):
        if any(needle in line for needle in needles):
            evidence.update(wired=True, status="wired", mechanism="job_literal", line=number,
                            matched=line.strip(),
                            detail="%s declares job_name %s at line %d"
                                   % (script["relpath"], job_name, number))
            return evidence
        if not include_line and include_token in line:
            include_line = number
            include_matched = line.strip()
    if include_line:
        evidence.update(mechanism="fragment_include", line=include_line, matched=include_matched)
        if evidence["fragment_exists"]:
            evidence.update(wired=True, status="wired",
                            detail="%s appends every fragment under %s/ (line %d) and %s exists, "
                                   "so this job is collected on the next deploy"
                                   % (script["relpath"], include_token, include_line,
                                      fragment_relpath))
        elif fragment_pending:
            evidence.update(wired=True, status="wired_on_write",
                            detail="%s appends every fragment under %s/ (line %d); this plan "
                                   "writes %s, so the job is collected once those files are "
                                   "written and the deploy script runs"
                                   % (script["relpath"], include_token, include_line,
                                      fragment_relpath or "the fragment"))
        else:
            evidence.update(status="absent",
                            detail="%s appends every fragment under %s/ (line %d), but %s does "
                                   "not exist yet, so nothing of this engine is collected"
                                   % (script["relpath"], include_token, include_line,
                                      fragment_relpath or "its fragment"))
        return evidence
    evidence.update(status="absent",
                    detail="%s neither declares job_name %s nor appends the fragments under %s/, "
                           "so a manual exporter of this engine would be deployed but not "
                           "collected until that wiring lands"
                           % (script["relpath"], job_name, include_token))
    return evidence


def upsert_text(registry: dict, target: dict) -> str:
    """Registry text with ``target`` added or replaced. Pure; writes nothing."""
    targets = [dict(item) for item in registry["targets"] if item["id"] != target["id"]]
    targets.append(dict(target))
    targets.sort(key=lambda item: item["id"])
    _refuse_duplicate_endpoints(targets)
    return dump({"version": SCHEMA_VERSION, "targets": targets}, registry["path"])


def remove_text(registry: dict, target_id: str) -> str:
    targets = [dict(item) for item in registry["targets"] if item["id"] != target_id]
    return dump({"version": SCHEMA_VERSION, "targets": targets}, registry["path"])


def dump(body: dict, path) -> str:
    body = {"version": SCHEMA_VERSION,
            "targets": [serializable(item) for item in body.get("targets") or []]}
    if Path(path).suffix.lower() == ".json":
        return json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        import yaml
    except ImportError:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "PyYAML is required to write a YAML registry") from None
    header = ("# Manual (self-managed) monitoring targets. Secret references only - this file\n"
              "# must never contain a credential value. Rendered by scripts/dbops-manual-target.py.\n")
    return header + yaml.safe_dump(body, default_flow_style=False, sort_keys=True,
                                   allow_unicode=True)


def serializable(target: dict) -> dict:
    item = dict(target)
    item.pop("namespace", None)
    return dict((key, value) for key, value in sorted(item.items())
                if value not in ("", {}, None))
