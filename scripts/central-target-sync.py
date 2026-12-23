#!/usr/bin/env python3
"""Publish approved central discovery settings through the existing official db-discovery CronJob.

Fixed CLI (exactly these five arguments, no others):
    python3 scripts/central-target-sync.py discovery --version console-<32hex> --expected-sha256 <64hex>

Contract
- Sources: installer-owned config.yaml (read only) and the bound overlay
  central-console/config/discovery-overrides.json, merged by scripts/lib/dbops_discovery_settings.py.
  Both file hashes, the kubeconfig binding (context name, cluster server URL, CA SHA-256) and the
  CLI/library code are part of the approved digest. Any drift stops before the first cluster write.
- Optional integrated-host pin: when DBOPS_KUBE_PIN_FILE is set (even empty) the file must exist and hold
  exactly KUBE_CONTEXT / KUBE_SERVER / KUBE_CA_SHA256, and all three must equal the local kubeconfig
  binding; a missing, corrupt or different pin stops before any cluster call. Without the variable the
  standalone behaviour is unchanged. The pin state is part of the approved digest.
- Only the existing official CronJob db-discovery and its ConfigMap db-discovery-config in namespace
  db-monitoring are reused. A missing CronJob/ConfigMap is never "fixed": the result is not_executed.
- kubectl verbs are limited to get/patch/create (never delete/scale/replace/apply/exec). Every call is
  pinned with --context and -n. No AWS or database call is made by this CLI itself; the Jobs run the
  official discovery.sh inside the cluster.
- Running exporters, Secrets and service databases are never deleted, scaled or restarted here.
  enabled_engines=[] is published as the explicit token "none" (an empty value means "all" for the
  installer config and is deliberately not used). Oracle has no automatic discovery and is dropped
  from the published list (manual/static scrape control only).
- stdout is one JSON line (schema dbops-discovery-publication-result/1). kubectl output, source text,
  Secret data and exception messages are never printed.
Exit codes: 0 published_pending, 2 not_executed, 1 failed.
"""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

import yaml

NAMESPACE = "db-monitoring"
PIN_ENV = "DBOPS_KUBE_PIN_FILE"
PIN_KEYS = ("KUBE_CONTEXT", "KUBE_SERVER", "KUBE_CA_SHA256")
MAX_PIN_FILE = 4096
CRONJOB = "db-discovery"
CONFIG_CM = "db-discovery-config"
SCRIPT_CM = "db-discovery-script"
OWNER_LABELS = {"app": "db-discovery", "component": "auto-discovery", "managed-by": "auto-discovery"}
EXPORTER_SELECTOR = "managed-by in (auto-discovery,deploy-sh)"
PLAN_SCHEMA = "dbops-discovery-publication/1"
RESULT_SCHEMA = "dbops-discovery-publication-result/1"
OVERLAY_REL = "central-console/config/discovery-overrides.json"
CONFIG_REL = "config.yaml"
SETTINGS_REL = "scripts/lib/dbops_discovery_settings.py"
SELF_REL = "scripts/central-target-sync.py"
CONSOLE_REL = "central-console/dbops_console/discovery_publication.py"
VERSION_RE = re.compile(r"console-[0-9a-f]{32}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
JOB_RE = re.compile(r"db-discovery-(?:validate|apply)-[0-9]{10,}")
NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
CONTEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@=+,-]{0,255}")
ENGINE_ORDER = ("mysql", "postgresql", "sqlserver", "redis", "dynamodb")
KEYS = ("enabled_engines", "accounts.yaml", "excluded_identifiers")
NO_ENGINES_WORD = "none"   # enabled_engines value meaning "no engine" (a keyword, not a credential)
NONE_TOKEN = NO_ENGINES_WORD
NONE_MARKER = "enabled-engines-none/1"
ACCOUNT_EXCLUDE_MARKER = "ACCOUNT_EXCLUDED_IDENTIFIERS"
PLAIN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
SCOPED_ID_RE = re.compile(r"([0-9]{12}):([a-z]{2}(?:-[a-z]+)+-[0-9]):([A-Za-z0-9][A-Za-z0-9_.-]{0,126})")
DEFAULT_DESCRIPTION = "Hub Account (rendered from config: current account/region)"
MAX_FILE = 1024 * 1024
MAX_KUBECTL_OUTPUT = 8 * 1024 * 1024
TOTAL_SECONDS = 570
VALIDATE_SECONDS = 240
ACTIVE_WAIT_SECONDS = 60
RECONCILE_SECONDS = 300
JOB_TTL_SECONDS = 86400
CENTRAL_ENGINES = ("mysql", "postgresql", "sqlserver", "redis")


class PubError(Exception):
    """Messages are constant codes only; never raw kubectl output or source text."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _canon(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def argv_for(version, digest):
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version) \
            or not isinstance(digest, str) or not SHA_RE.fullmatch(digest):
        raise PubError("invalid_publication_identity")
    return ["python3", SELF_REL, "discovery", "--version", version, "--expected-sha256", digest]


def _safe_path(repo, relative):
    root = Path(repo).resolve()
    parts = relative.split("/")
    if "\\" in relative or ":" in relative or "\x00" in relative or any(p in {"", ".", "..", ".git"} for p in parts):
        raise PubError("unsafe_source_path")
    target = root.joinpath(*parts)
    for path in [target, *target.parents]:
        if path == root:
            break
        if path.is_symlink():
            raise PubError("source_symlink_refused")
    if not target.resolve().is_relative_to(root):
        raise PubError("unsafe_source_path")
    return target


def _read(repo, relative):
    path = _safe_path(repo, relative)
    if not path.exists():
        return None
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE:
            raise PubError("invalid_source_file")
        return path.read_bytes().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeError):
        raise PubError("source_unreadable") from None


def _strict_json(text):
    def pairs(rows):
        out = {}
        for key, value in rows:
            if key in out:
                raise ValueError("duplicate key")
            out[key] = value
        return out
    return json.loads(text, object_pairs_hook=pairs, parse_constant=lambda _c: (_ for _ in ()).throw(ValueError("constant")))


def _settings(repo):
    path = _safe_path(repo, SETTINGS_REL)
    if not path.is_file():
        raise PubError("settings_library_missing")
    spec = importlib.util.spec_from_file_location("_dbops_discovery_settings_" + _sha(str(path))[:12], path)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:
        raise PubError("settings_library_invalid") from None
    return module


# --- kubeconfig binding -------------------------------------------------------------------------
def _kubeconfig_paths(env):
    value = (env or {}).get("KUBECONFIG")
    if isinstance(value, str) and value.strip():
        return [Path(p) for p in value.split(os.pathsep) if p.strip()]
    home = (env or {}).get("HOME") or (env or {}).get("USERPROFILE")
    if not home:
        raise PubError("kubeconfig_missing")
    return [Path(home) / ".kube" / "config"]


def _valid_server(server):
    if not isinstance(server, str) or not server or len(server) > 512 or any(ord(c) < 33 or ord(c) == 127 for c in server):
        return False
    parsed = urlsplit(server)
    return parsed.scheme == "https" and bool(parsed.hostname) and not (parsed.username or parsed.password
                                                                     or parsed.query or parsed.fragment)


def read_pin(env):
    """The integrated host's pin (DBOPS_KUBE_PIN_FILE) or None when the variable is not set at all.

    A variable that is set but empty, relative, a link, unreadable, not exactly the three LF-terminated
    KEY=value lines in order, or carrying an invalid value fails closed. Only a local file is read.
    """
    if PIN_ENV not in env:
        return None
    value = env[PIN_ENV]
    if not isinstance(value, str) or not value or value != value.strip() or "\x00" in value:
        raise PubError("kube_pin_invalid")
    path = Path(value)
    if not path.is_absolute():
        raise PubError("kube_pin_invalid")
    try:
        if path.is_symlink():
            raise PubError("kube_pin_invalid")
        if not path.exists():
            raise PubError("kube_pin_missing")
        if not path.is_file() or path.stat().st_size > MAX_PIN_FILE:
            raise PubError("kube_pin_invalid")
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        raise PubError("kube_pin_invalid") from None
    lines = text[:-1].split("\n") if text.endswith("\n") and "\r" not in text else []
    if len(lines) != len(PIN_KEYS):
        raise PubError("kube_pin_invalid")
    values = []
    for key, line in zip(PIN_KEYS, lines):
        item = line[len(key) + 1:] if line.startswith(key + "=") else ""
        if not item or any(ord(c) < 33 or ord(c) == 127 for c in item):
            raise PubError("kube_pin_invalid")
        values.append(item)
    context, server, ca_sha = values
    if not CONTEXT_RE.fullmatch(context) or not _valid_server(server) or not SHA_RE.fullmatch(ca_sha):
        raise PubError("kube_pin_invalid")
    return {"context": context, "server": server, "ca_sha256": ca_sha}


def resolve_kube(env=None):
    """Return {context, server, ca_sha256, pinned} from local files only (no cluster/AWS call).

    kubectl merge rules: the first file that names a thing wins. An explicit, existing
    current-context is required; nothing is inferred from "the only context". When the host pin is
    configured the three values must also equal the pin; "pinned" records that in the approved digest.
    """
    env = os.environ if env is None else env
    pin = read_pin(env)
    paths = _kubeconfig_paths(env)[:10]
    docs = []
    for path in paths:
        try:
            if not path.is_file() or path.stat().st_size > MAX_FILE:
                continue
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            raise PubError("kubeconfig_invalid") from None
        if not isinstance(doc, dict):
            raise PubError("kubeconfig_invalid")
        docs.append((path, doc))
    if not docs:
        raise PubError("kubeconfig_missing")
    current = next((d.get("current-context") for _p, d in docs if d.get("current-context")), None)
    if not isinstance(current, str) or not current:
        raise PubError("kube_context_not_explicit")
    if not CONTEXT_RE.fullmatch(current):
        raise PubError("kube_context_invalid")
    context = cluster = None
    for _path, doc in docs:
        for row in doc.get("contexts") or []:
            if isinstance(row, dict) and row.get("name") == current and context is None and isinstance(row.get("context"), dict):
                context = row["context"]
    if context is None or not isinstance(context.get("cluster"), str):
        raise PubError("kube_context_invalid")
    for path, doc in docs:
        for row in doc.get("clusters") or []:
            if isinstance(row, dict) and row.get("name") == context["cluster"] and cluster is None \
                    and isinstance(row.get("cluster"), dict):
                cluster = (path, row["cluster"])
    if cluster is None:
        raise PubError("kube_cluster_invalid")
    base, node = cluster
    server = node.get("server")
    if not isinstance(server, str) or not server or len(server) > 512 or any(ord(c) < 33 or ord(c) == 127 for c in server):
        raise PubError("kube_server_invalid")
    parsed = urlsplit(server)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise PubError("kube_server_invalid")
    if node.get("insecure-skip-tls-verify") is True:
        raise PubError("kube_tls_verification_disabled")
    try:
        if isinstance(node.get("certificate-authority-data"), str) and node["certificate-authority-data"].strip():
            ca = base64.b64decode(node["certificate-authority-data"], validate=True)
        elif isinstance(node.get("certificate-authority"), str) and node["certificate-authority"]:
            ca_path = Path(node["certificate-authority"])
            ca_path = ca_path if ca_path.is_absolute() else base.parent / ca_path
            if not ca_path.is_file() or ca_path.stat().st_size > 256 * 1024:
                raise PubError("kube_ca_missing")
            ca = ca_path.read_bytes()
        else:
            raise PubError("kube_ca_missing")
    except (ValueError, OSError):
        raise PubError("kube_ca_invalid") from None
    if not ca:
        raise PubError("kube_ca_missing")
    found = {"context": current, "server": server, "ca_sha256": hashlib.sha256(ca).hexdigest()}
    if pin is not None and pin != found:
        raise PubError("kube_pin_mismatch")
    return dict(found, pinned=pin is not None)


# --- desired state ------------------------------------------------------------------------------
def _render_accounts(rows):
    return yaml.safe_dump({"accounts": rows}, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _desired(node, installation):
    requested = list(node["enabled_engines"])
    published = [e for e in ENGINE_ORDER if e in requested]
    dropped = [e for e in requested if e not in ENGINE_ORDER]
    token = " ".join(published) if published else NONE_TOKEN
    configured = node["accounts"]
    if configured:
        rows = [{"account_id": a["account_id"], "role_arn": a["role_arn"], "regions": list(a["regions"]),
                 "description": a["description"]} for a in configured]
    else:
        rows = [{"account_id": installation["account_id"], "role_arn": "", "regions": [installation["region"]],
                 "description": DEFAULT_DESCRIPTION}]
    plain, scoped = [], 0
    by_account = {row["account_id"]: row for row in rows}
    for item in node["excluded_identifiers"]:
        if ":" not in item:
            if not PLAIN_ID_RE.fullmatch(item):
                raise PubError("invalid_exclusion_identifier")
            plain.append(item)
            continue
        match = SCOPED_ID_RE.fullmatch(item)
        if not match:
            raise PubError("invalid_exclusion_identifier")
        account, region, ident = match.groups()
        row = by_account.get(account)
        if row is None or region not in row["regions"]:
            raise PubError("scoped_exclusion_unmatched")
        # discovery.sh can only exclude by account; refuse anything it could not honour exactly.
        if row["regions"] != [region]:
            raise PubError("scoped_exclusion_not_exact")
        row.setdefault("excluded_identifiers", [])
        if ident not in row["excluded_identifiers"]:
            row["excluded_identifiers"].append(ident)
        scoped += 1
    data = {"enabled_engines": token, "accounts.yaml": _render_accounts(rows),
            "excluded_identifiers": ("\n".join(plain) + "\n") if plain else ""}
    return {"requested": requested, "published": published, "dropped": dropped, "token": token, "data": data,
            "accounts": len(rows), "excluded_plain": len(plain), "excluded_scoped": scoped,
            "needs_account_exclusions": scoped > 0}


def build_desired(repo, files=None):
    """Pure content plan (no kubeconfig): local file reads only.

    Raises PubError(code) for content that discovery.sh could not honour, e.g. scoped exclusions.
    """
    root = Path(repo).resolve()
    override = {}
    for item in files or []:
        if isinstance(item, dict) and item.get("path") == OVERLAY_REL:
            if not isinstance(item.get("after_text"), str):
                raise PubError("overlay_missing")
            override[OVERLAY_REL] = item["after_text"].replace("\r\n", "\n").replace("\r", "\n")
    config_text = _read(root, CONFIG_REL)
    if config_text is None:
        raise PubError("config_required")
    try:
        config = yaml.safe_load(config_text)
    except yaml.YAMLError:
        raise PubError("config_invalid") from None
    if not isinstance(config, dict):
        raise PubError("config_invalid")
    lib = _settings(root)
    try:
        installation = lib.identity(config)
    except (ValueError, TypeError, AttributeError):
        raise PubError("installation_binding_invalid") from None
    deployment = config.get("deployment") or {}
    if not isinstance(deployment, dict) or deployment.get("namespace", NAMESPACE) != NAMESPACE:
        raise PubError("namespace_binding_mismatch")
    overlay_text = override[OVERLAY_REL] if OVERLAY_REL in override else _read(root, OVERLAY_REL)
    if overlay_text is None:
        raise PubError("overlay_missing")
    try:
        overlay = lib.validate(_strict_json(overlay_text), installation)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise PubError("overlay_invalid") from None
    node = ((config.get("monitoring") or {}).get("auto_discovery") or {})
    if not isinstance(node, dict):
        raise PubError("config_invalid")
    requested = overlay["auto_discovery"].get("enabled_engines", node.get("enabled_engines", ["mysql", "postgresql"]))
    if (not isinstance(requested, list)
            or any(not isinstance(engine, str) or engine not in lib.ENGINES for engine in requested)
            or len(requested) != len(set(requested))):
        raise PubError("config_invalid")
    desired = _desired(dict(overlay["auto_discovery"], enabled_engines=requested), installation)
    sources = {}
    for rel in (CONFIG_REL, OVERLAY_REL, SELF_REL, SETTINGS_REL, CONSOLE_REL):
        text = override[rel] if rel in override else _read(root, rel)
        sources[rel] = _sha(text) if text is not None else None
    sources_sha = _sha(_canon({"schema": PLAN_SCHEMA, "namespace": NAMESPACE, "installation": installation,
                               "sources": sources,
                               "desired": {"token": desired["token"], "dropped": desired["dropped"],
                                           "accounts_sha256": _sha(desired["data"]["accounts.yaml"]),
                                           "excluded_sha256": _sha(desired["data"]["excluded_identifiers"])}}))
    return {"installation": installation, "desired": desired, "sources_sha256": sources_sha}


# Content problems a draft must refuse before approval (never silently ineffective).
CONTENT_ERRORS = frozenset({"overlay_missing", "overlay_invalid", "invalid_exclusion_identifier",
                            "scoped_exclusion_unmatched", "scoped_exclusion_not_exact"})


def build_plan(repo, files=None, env=None):
    """Content plan plus the local kubeconfig binding (context, server URL, CA SHA-256)."""
    content = build_desired(repo, files)
    kube = resolve_kube(env)
    kube_sha = _sha(_canon(kube))
    digest = _sha(_canon({"schema": PLAN_SCHEMA, "sources": content["sources_sha256"], "kube": kube_sha}))
    return {"digest": digest, "version": "console-" + digest[:32], "sources_sha256": content["sources_sha256"],
            "kube_sha256": kube_sha, "kube": kube, "installation": content["installation"],
            "desired": content["desired"], "argv": argv_for("console-" + digest[:32], digest)}


# --- kubectl ------------------------------------------------------------------------------------
def _run_subprocess(argv, stdin_text, timeout):
    run_args = [argv]  # the single positional argument: the caller's exec-form argv list (shell=False)
    try:
        proc = subprocess.run(*run_args, input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, shell=False)
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    out = proc.stdout or ""
    return proc.returncode, (out if len(out) <= MAX_KUBECTL_OUTPUT else "")


def _check_args(args):
    n = len(args)
    if args[0] == "get":
        if n == 6 and args[1] in {"cronjob", "configmap", "job"} and NAME_RE.fullmatch(args[2]) \
                and args[3:] == ["--ignore-not-found=true", "-o", "json"]:
            return True
        if n == 6 and args[1] in {"deployment", "service"} and args[2:] == ["-l", EXPORTER_SELECTOR, "-o", "json"]:
            return True
        return args == ["get", "configmap", "-o", "name"]
    if args[0] == "patch":
        return n == 6 and args[1:5] == ["configmap", CONFIG_CM, "--type=json", "-p"]
    if args[0] == "create":
        if n == 7 and args[1] == "job" and JOB_RE.fullmatch(args[2]) \
                and args[3:] == ["--from=cronjob/" + CRONJOB, "--dry-run=client", "-o", "json"]:
            return True
        return args == ["create", "-f", "-"]
    return False


class Kubectl:
    """One pinned context, one fixed namespace, three verbs. kubectl stderr is never kept."""

    def __init__(self, context, runner, clock, deadline):
        self.context, self.runner, self.clock, self.deadline = context, runner, clock, deadline
        self.calls = []

    def call(self, args, stdin_text=None, timeout=60):
        if not isinstance(args, list) or not args or not all(isinstance(a, str) and "\x00" not in a for a in args) \
                or not _check_args(args):
            raise PubError("kubectl_refused")
        remaining = self.deadline - self.clock()
        if remaining < 2:
            raise PubError("deadline_exceeded")
        argv = ["kubectl", "--context", self.context, "-n", NAMESPACE, *args]
        self.calls.append(list(argv))
        try:
            code, out = self.runner(argv, stdin_text, int(max(1, min(timeout, remaining))))
        except Exception:
            raise PubError("kubectl_unavailable") from None
        return code, out if isinstance(out, str) else ""

    def json(self, args, stdin_text=None, timeout=60, allow_empty=False):
        code, out = self.call(args, stdin_text, timeout)
        if code != 0:
            raise PubError("kubectl_operation_failed")
        if not out.strip():
            if allow_empty:
                return None
            raise PubError("kubectl_empty_output")
        try:
            doc = json.loads(out)
        except ValueError:
            raise PubError("kubectl_output_invalid") from None
        if not isinstance(doc, dict):
            raise PubError("kubectl_output_invalid")
        return doc

    def get(self, kind, name):
        return self.json(["get", kind, name, "--ignore-not-found=true", "-o", "json"], allow_empty=True)

    def exporters(self):
        rows = {}
        for kind in ("deployment", "service"):
            doc = self.json(["get", kind, "-l", EXPORTER_SELECTOR, "-o", "json"])
            items = doc.get("items")
            if not isinstance(items, list):
                raise PubError("kubectl_output_invalid")
            for item in items:
                meta = item.get("metadata") if isinstance(item, dict) else None
                if not isinstance(meta, dict) or not isinstance(meta.get("name"), str) or not isinstance(meta.get("uid"), str):
                    raise PubError("kubectl_output_invalid")
                replicas = (item.get("spec") or {}).get("replicas") if kind == "deployment" else None
                rows[kind + "/" + meta["name"]] = {"uid": meta["uid"], "replicas": replicas}
        return rows

    def configmap_names(self):
        code, out = self.call(["get", "configmap", "-o", "name"])
        if code != 0:
            raise PubError("kubectl_operation_failed")
        return {line.split("/", 1)[1].strip() for line in out.splitlines() if line.startswith("configmap/")}


def central_configmaps(engine):
    names = [engine + "-exporter-params", engine + "-exporter-env"]
    names += ["%s-custom-queries-%s" % (engine, tier) for tier in ("realtime", "standard", "deep")]
    if engine == "postgresql":
        names += ["postgresql-custom-queries-" + grade for grade in ("gold", "silver", "bronze", "none")]
    names += {"sqlserver": ["mssql-collectors"], "mysql": ["mysql-collectors"], "redis": ["redis-custom-lua"]}.get(engine, [])
    return names


# --- publication ----------------------------------------------------------------------------------
class _State:
    def __init__(self, version, digest):
        self.version = version if isinstance(version, str) and VERSION_RE.fullmatch(version) else None
        self.digest = digest if isinstance(digest, str) and SHA_RE.fullmatch(digest) else None
        self.wrote = False
        self.stages, self.notes = [], []
        self.readback, self.engines, self.observed = {}, None, None
        self.jobs = {"validate": None, "reconcile": None}
        self.exporters_preserved, self.config_restored = None, None
        self.missing, self.changed, self.missing_cms = [], [], []

    def stage(self, name, ok=True):
        self.stages.append({"id": name, "ok": bool(ok)})


def _labels_ok(meta):
    labels = meta.get("labels") if isinstance(meta, dict) else None
    return isinstance(labels, dict) and all(labels.get(k) == v for k, v in OWNER_LABELS.items())


def _check_cronjob(cron):
    meta = cron.get("metadata") if isinstance(cron.get("metadata"), dict) else {}
    spec = cron.get("spec") if isinstance(cron.get("spec"), dict) else {}
    if cron.get("kind") not in (None, "CronJob") or meta.get("name") != CRONJOB \
            or meta.get("namespace") not in (None, NAMESPACE) or not _labels_ok(meta):
        raise PubError("cronjob_not_official")
    try:
        pod = spec["jobTemplate"]["spec"]["template"]["spec"]
        volumes = {(v.get("configMap") or {}).get("name") for v in pod.get("volumes") or [] if isinstance(v, dict)}
        containers = pod["containers"]
    except (KeyError, TypeError, AttributeError):
        raise PubError("cronjob_not_official") from None
    if not isinstance(containers, list) or not containers or not {CONFIG_CM, SCRIPT_CM} <= volumes:
        raise PubError("cronjob_not_official")
    if spec.get("suspend") is True:
        raise PubError("cronjob_suspended")
    if (cron.get("status") or {}).get("active"):
        raise PubError("discovery_job_active")
    return meta.get("uid")


def _config_state(cm):
    meta = cm.get("metadata") if isinstance(cm.get("metadata"), dict) else {}
    if meta.get("name") != CONFIG_CM or meta.get("namespace") not in (None, NAMESPACE) or not _labels_ok(meta):
        raise PubError("configmap_not_official")
    data = cm.get("data") if cm.get("data") is not None else {}
    if not isinstance(data, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in data.items()):
        raise PubError("configmap_not_official")
    if not isinstance(meta.get("uid"), str) or not isinstance(meta.get("resourceVersion"), str):
        raise PubError("configmap_not_official")
    return meta, data


def _job_manifest(client, name, env_set, version):
    doc = client.json(["create", "job", name, "--from=cronjob/" + CRONJOB, "--dry-run=client", "-o", "json"])
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    try:
        spec = doc["spec"]
        containers = spec["template"]["spec"]["containers"]
    except (KeyError, TypeError):
        raise PubError("job_manifest_invalid") from None
    if doc.get("kind") != "Job" or meta.get("name") != name or meta.get("namespace") not in (None, NAMESPACE) \
            or not isinstance(containers, list) or not containers:
        raise PubError("job_manifest_invalid")
    for container in containers:
        if not isinstance(container, dict) or not isinstance(container.get("env") or [], list):
            raise PubError("job_manifest_invalid")
        # Replace by name; the env is injected into the object that is created, never set afterwards.
        container["env"] = [e for e in (container.get("env") or []) if not (isinstance(e, dict) and e.get("name") in env_set)] \
            + [{"name": k, "value": v} for k, v in sorted(env_set.items())]
    meta["namespace"] = NAMESPACE
    meta["labels"] = dict(meta.get("labels") or {}, **{"dbops.amazon.com/central-discovery": version})
    doc["metadata"] = meta
    spec.setdefault("ttlSecondsAfterFinished", JOB_TTL_SECONDS)
    return _canon(doc)


def _job_state(doc, early_fail):
    status = doc.get("status") if isinstance(doc.get("status"), dict) else {}

    def count(key):
        try:
            return int(status.get(key) or 0)
        except (TypeError, ValueError):
            return 0
    if count("succeeded") >= 1:
        return "succeeded"
    for cond in status.get("conditions") or []:
        if isinstance(cond, dict) and cond.get("type") == "Failed" and cond.get("status") == "True":
            return "failed"
    return "failed" if early_fail and count("failed") >= 1 else "running"


def _wait_job(client, name, seconds, early_fail, clock, sleep):
    end = min(clock() + seconds, client.deadline - 20)
    while True:
        doc = client.get("job", name)
        if doc is None:
            return "missing"
        state = _job_state(doc, early_fail)
        if state != "running":
            return state
        if clock() >= end:
            return "timeout"
        sleep(max(0, min(5, end - clock())))


def _configmap_readback(client, before_meta, before_data, desired_data):
    observed = client.get("configmap", CONFIG_CM)
    if observed is None:
        return False, False
    try:
        meta, data = _config_state(observed)
    except PubError:
        return False, False
    uid_same = meta["uid"] == before_meta["uid"]
    others = {k: v for k, v in before_data.items() if k not in KEYS}
    exact = uid_same and meta.get("labels") == before_meta.get("labels") \
        and all(data.get(k) == desired_data[k] for k in KEYS) \
        and {k: v for k, v in data.items() if k not in KEYS} == others \
        and observed.get("binaryData") == before_meta.get("_binary")
    return bool(exact), uid_same


def _cas_patch(meta, data, desired):
    return ([{"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
             {"op": "test", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]},
             {"op": "test", "path": "/metadata/labels", "value": meta["labels"]},
             {"op": "test", "path": "/data", "value": data}]
            + [{"op": "add" if key not in data else "replace", "path": "/data/" + key,
                "value": desired.get(key)} if key in desired else {"op": "remove", "path": "/data/" + key}
               for key in KEYS if data.get(key) != desired.get(key)])


def _restore(client, before_meta, before_data, published_meta, published_data):
    if published_meta is None or published_data is None:
        return False
    try:
        code, _out = client.call(["patch", "configmap", CONFIG_CM, "--type=json", "-p",
                                  _canon(_cas_patch(published_meta, published_data, before_data))])
        if code != 0:
            return False
        observed = client.get("configmap", CONFIG_CM)
        if observed is None:
            return False
        meta, data = _config_state(observed)
        return (meta["uid"] == before_meta["uid"]
                and all(data.get(k) == before_data.get(k) for k in KEYS)
                and {k: v for k, v in data.items() if k not in KEYS}
                == {k: v for k, v in published_data.items() if k not in KEYS})
    except PubError:
        return False


def _publish(repo, runner, version, expected_sha256, env, clock, sleep, wall, state):
    argv_for(version, expected_sha256)
    plan = build_plan(repo, None, env)
    desired = plan["desired"]
    state.engines = {"requested": desired["requested"], "published": desired["published"],
                     "token": desired["token"], "dropped": desired["dropped"]}
    if desired["dropped"]:
        state.notes.append("oracle_not_auto_discovered")
    if desired["token"] == NONE_TOKEN:
        state.notes.append("none_published")
    if plan["digest"] != expected_sha256 or plan["version"] != version:
        state.observed = {"sources_sha256": plan["sources_sha256"], "kube_sha256": plan["kube_sha256"]}
        raise PubError("approved_binding_changed")
    state.stage("plan_bound")
    deadline = clock() + TOTAL_SECONDS
    client = Kubectl(plan["kube"]["context"], runner or _run_subprocess, clock, deadline)

    def recheck():
        if resolve_kube(env) != plan["kube"]:
            raise PubError("kube_binding_changed")

    cron = client.get("cronjob", CRONJOB)
    if cron is None:
        raise PubError("cronjob_missing")
    cron_uid = _check_cronjob(cron)
    state.stage("cronjob_checked")
    cm = client.get("configmap", CONFIG_CM)
    if cm is None:
        raise PubError("configmap_missing")
    before_meta, before_data = _config_state(cm)
    before_meta = dict(before_meta, _binary=cm.get("binaryData"))
    state.stage("configmap_checked")
    need = [name for engine in desired["published"] if engine in CENTRAL_ENGINES for name in central_configmaps(engine)]
    if need:
        missing = sorted(set(need) - client.configmap_names())
        if missing:
            state.missing_cms = missing[:50]
            raise PubError("central_configmaps_missing")
    state.stage("central_configmaps_checked")
    script = client.get("configmap", SCRIPT_CM)
    text = ((script or {}).get("data") or {}).get("discovery.sh") if script else None
    if script is None or not isinstance(text, str):
        raise PubError("discovery_script_missing")
    if (desired["token"] == NONE_TOKEN and NONE_MARKER not in text) \
            or (desired["needs_account_exclusions"] and ACCOUNT_EXCLUDE_MARKER not in text):
        raise PubError("discovery_script_outdated")
    state.stage("script_checked")
    exporters_before = client.exporters()
    state.stage("exporters_snapshot")

    recheck()
    current = build_plan(repo, None, env)
    if current["digest"] != expected_sha256 or current["version"] != version:
        state.observed = {"sources_sha256": current["sources_sha256"], "kube_sha256": current["kube_sha256"]}
        raise PubError("approved_binding_changed")
    patch = _cas_patch(before_meta, before_data, desired["data"])
    state.wrote = True
    try:
        code, _out = client.call(["patch", "configmap", CONFIG_CM, "--type=json", "-p", _canon(patch)])
    except PubError:
        raise PubError("configmap_state_unknown") from None
    if code != 0:
        try:
            observed = client.get("configmap", CONFIG_CM)
            meta, data = _config_state(observed) if observed else (None, None)
        except PubError:
            meta, data = None, None
        if (meta and meta["uid"] == before_meta["uid"] and data == before_data
                and meta["labels"] == before_meta["labels"]
                and observed.get("binaryData") == before_meta.get("_binary")):
            state.wrote = False
            raise PubError("configmap_patch_rejected")
        raise PubError("configmap_state_unknown")
    state.stage("configmap_patched")

    observed = client.get("configmap", CONFIG_CM)
    published_meta = published_data = None
    if observed is not None:
        try:
            published_meta, published_data = _config_state(observed)
        except PubError:
            pass
    others = {k: v for k, v in before_data.items() if k not in KEYS}
    exact = (published_meta is not None
             and published_meta["uid"] == before_meta["uid"]
             and published_meta["labels"] == before_meta["labels"]
             and all(published_data.get(k) == desired["data"][k] for k in KEYS)
             and {k: v for k, v in published_data.items() if k not in KEYS} == others
             and observed.get("binaryData") == before_meta.get("_binary"))
    state.readback.update({"configmap_exact": bool(exact), "uid_same": bool(published_meta and published_meta["uid"] == before_meta["uid"])})
    if not exact:
        raise PubError("configmap_readback_mismatch")
    state.stage("configmap_readback")

    def restore_then(code_):
        state.config_restored = _restore(client, before_meta, before_data, published_meta, published_data)
        raise PubError(code_ if state.config_restored else "config_restore_failed")

    job = "db-discovery-validate-%d" % int(wall())
    state.jobs["validate"] = {"name": job, "state": "created"}
    try:
        recheck()
        manifest = _job_manifest(client, job, {"DISCOVERY_VALIDATE_ONLY": "true"}, version)
    except PubError as exc:
        restore_then(exc.code)
    code, _out = client.call(["create", "-f", "-"], stdin_text=manifest)
    if code != 0:
        state.jobs["validate"]["state"] = "create_failed"
        restore_then("validate_job_create_failed")
    outcome = _wait_job(client, job, VALIDATE_SECONDS, True, clock, sleep)
    state.jobs["validate"]["state"] = outcome
    state.stage("validate_job", outcome == "succeeded")
    if outcome != "succeeded":
        restore_then("validate_job_" + outcome)
    state.config_restored = None

    reconcile = {"name": None, "state": "not_run"}
    state.jobs["reconcile"] = reconcile
    if desired["token"] == NONE_TOKEN:
        reconcile["state"] = "skipped_none"
    else:
        active_end = clock() + ACTIVE_WAIT_SECONDS
        while True:
            current = client.get("cronjob", CRONJOB)
            if current is None:
                raise PubError("cronjob_missing_after_config")
            if not (current.get("status") or {}).get("active"):
                break
            if clock() >= active_end:
                reconcile["state"] = "skipped_active_job"
                break
            sleep(5)
        if clock() > deadline - 60 and reconcile["state"] == "not_run":
            reconcile["state"] = "skipped_deadline"
        if reconcile["state"] == "not_run":
            recheck()
            name = "db-discovery-apply-%d" % int(wall())
            reconcile.update(name=name, state="created")
            manifest = _job_manifest(client, name, {"AUTO_CLEANUP": "false"}, version)
            code, _out = client.call(["create", "-f", "-"], stdin_text=manifest)
            if code != 0:
                reconcile["state"] = "create_failed"
                raise PubError("reconcile_job_create_failed")
            outcome = _wait_job(client, name, RECONCILE_SECONDS, False, clock, sleep)
            reconcile["state"] = outcome
            state.stage("reconcile_job", outcome == "succeeded")
            if outcome != "succeeded":
                raise PubError("reconcile_job_" + outcome)
            state.notes.append("auto_cleanup_disabled_for_reconcile")
    if reconcile["state"].startswith("skipped"):
        state.notes.append("reconcile_" + reconcile["state"])

    exact, uid_same = _configmap_readback(client, before_meta, before_data, desired["data"])
    after_cron = client.get("cronjob", CRONJOB)
    cron_same = after_cron is not None and (after_cron.get("metadata") or {}).get("uid") == cron_uid \
        and bool((after_cron.get("spec") or {}).get("suspend")) is False
    state.readback.update({"configmap_exact": exact, "uid_same": uid_same, "cronjob_unchanged": bool(cron_same)})
    state.stage("final_readback", exact and cron_same)
    exporters_after = client.exporters()
    state.missing = sorted(k for k in exporters_before if k not in exporters_after)
    state.changed = sorted(k for k, v in exporters_before.items() if k in exporters_after and (
        exporters_after[k]["uid"] != v["uid"]
        or (k.startswith("deployment/") and (v["replicas"] or 0) > 0 and exporters_after[k]["replicas"] == 0)))
    state.exporters_preserved = not state.missing and not state.changed
    state.stage("exporters_preserved", state.exporters_preserved)
    if not state.exporters_preserved:
        raise PubError("exporters_changed_after_publication")
    if not exact or not cron_same:
        raise PubError("final_readback_mismatch")


def publish(repo, runner=None, version=None, expected_sha256=None, env=None,
            clock=time.monotonic, sleep=time.sleep, wall=time.time):
    """Never raises. Returns the result document; status is derived from whether a cluster write began."""
    state = _State(version, expected_sha256)
    reason = None
    try:
        _publish(repo, runner, version, expected_sha256, env, clock, sleep, wall, state)
        status = "published_pending"
        state.notes.append("pending_unverified")
    except PubError as exc:
        reason = exc.code
        status = "failed" if state.wrote else "not_executed"
    except Exception:
        reason = "internal_error"
        status = "failed" if state.wrote else "not_executed"
    if status == "failed" and state.config_restored is False:
        state.notes.append("config_restore_failed")
    return {"schema": RESULT_SCHEMA, "status": status, "reason": reason, "version": state.version,
            "digest": state.digest, "namespace": NAMESPACE, "engines": state.engines, "stages": state.stages,
            "readback": state.readback, "jobs": state.jobs, "exporters_preserved": state.exporters_preserved,
            "exporters_missing": state.missing, "exporters_changed": state.changed,
            "config_restored": state.config_restored, "missing_configmaps": state.missing_cms,
            "observed": state.observed, "kube_pinned": status != "not_executed" or state.stages != [],
            "notes": ["no_delete_scale_restart"] + state.notes}


EXIT = {"published_pending": 0, "not_executed": 2, "failed": 1}


def main(argv=None, runner=None, env=None, repo=None, **kwargs):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 5 or argv[0] != "discovery" or argv[1] != "--version" or argv[3] != "--expected-sha256" \
            or not VERSION_RE.fullmatch(argv[2]) or not SHA_RE.fullmatch(argv[4]):
        print(json.dumps({"schema": RESULT_SCHEMA, "status": "not_executed", "reason": "invalid_arguments"}))
        return 2
    result = publish(repo or Path(__file__).resolve().parents[1], runner, argv[2], argv[4], env=env, **kwargs)
    print(json.dumps(result, sort_keys=True, ensure_ascii=True))
    return EXIT[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
