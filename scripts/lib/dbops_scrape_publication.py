"""Strict, reversible publication of approved scrape sources to one Helm ConfigMap.

No cloud/DB access. Only KubectlClient performs I/O; transform is pure except the
existing official merge_manual reader. Never adopt an existing job or drop rule.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import base64
from urllib.parse import urlsplit
from pathlib import Path
import re
import subprocess
import tempfile

import yaml
from yaml.events import AliasEvent


def _sibling_library(name):
    path = Path(__file__).resolve().with_name(name + ".py")
    if path.is_symlink() or not path.is_file():
        raise ImportError("scrape sibling library unavailable")
    spec = importlib.util.spec_from_file_location("_scrape_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


exclusions = _sibling_library("dbops_target_exclusions")
discovery = _sibling_library("dbops_discovery_settings")


def _cloudwatch_library():
    path = Path(__file__).resolve().parents[2] / 'installer/scripts/lib/dbops_cloudwatch_scope.py'
    if path.is_symlink() or not path.is_file():
        raise ImportError('CloudWatch scope library unavailable')
    spec = importlib.util.spec_from_file_location('_scrape_dbops_cloudwatch_scope', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cloudwatch_scope = _cloudwatch_library()

NAMESPACE = "db-monitoring"
NAME = "prometheus-server"
ANNOTATION = "dbops.amazon.com/central-scrape-publication"
OWNER = "dbops-central-scrape"
SCHEMA = "dbops.central.scrape-publication/v1"
DISCOVERY_SCHEMA = "dbops.central.discovery/v1"
DISCOVERY_PATH = "central-console/config/discovery-overrides.json"
FRAGMENTS = "central-console/manual-targets/generated/scrape"
REGISTRY = "central-console/manual-targets/registry.yaml"
VERSION_RE = re.compile(r"console-[0-9a-f]{32}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
MAX_BYTES = 1024 * 1024
PIN_ENV = "DBOPS_KUBE_PIN_FILE"
PIN_KEYS = ("KUBE_CONTEXT", "KUBE_SERVER", "KUBE_CA_SHA256")
FAMILIES = {
    "mysql": ("aurora_mysql", "rds_mysql", "mysql"),
    "postgresql": ("aurora_postgresql", "rds_postgresql", "postgresql"),
    "sqlserver": ("rds_sqlserver", "sqlserver"),
    "redis": ("elasticache_redis", "redis", "valkey"),
    "dynamodb": ("dynamodb",),
    # Oracle has no automatic discovery support in the central overlay.
    "oracle": ("rds_oracle", "oracle"),
}
NOTE_SCOPE = "현재 db-monitoring/prometheus-server의 DB 라벨 계약을 증명한 scrape job만 반영합니다. 다른 job/rules·CM data는 보존합니다."
NOTE_DB = ("Exporter·Secret·Deployment·Service를 삭제/수정하지 않습니다. 기존 readinessProbe /metrics와 별도 일일 수집의 DB 조회는 계속됩니다. "
           "수동 exporter는 TCP probe이나 자체 백그라운드 DB 조회 중단은 보장하지 않습니다.")
NOTE_PENDING = "ConfigMap readback만 확인했습니다. Prometheus reload와 실제 target up은 미검증이며 수집 완료로 표시하지 않습니다."
NOTE_ORACLE = "Oracle 토글은 정적·수동 Oracle scrape만 제어합니다. Oracle 자동 탐색은 지원하지 않습니다."
NOTE_DYNAMO = "DynamoDB는 CloudWatch 경유 job 단위만 끕니다. 계정·테이블별 제외와 CloudWatch exporter의 API 조회 중단은 보장하지 않습니다."


class PublicationError(ValueError):
    """Messages are constant codes, never raw source or kubectl output."""


def _fail(code):
    raise PublicationError(code)


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        _fail("invalid_document_values")


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            _fail("duplicate_json_key")
        out[key] = value
    return out


def _load_json(text):
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=lambda _: _fail("invalid_json_constant"))
    except (ValueError, TypeError, RecursionError):
        _fail("invalid_json_document")


class _Loader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(AliasEvent):
            _fail("yaml_alias_refused")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        try:
            if len(set(keys)) != len(keys):
                _fail("duplicate_yaml_key")
        except TypeError:
            _fail("invalid_yaml_key")
        return super().construct_mapping(node, deep=deep)


def _safe_yaml_load(text, loader_cls):
    """yaml.load(text, Loader=loader_cls) step for step; loader_cls must be a yaml.SafeLoader subclass."""
    if not issubclass(loader_cls, yaml.SafeLoader):
        raise TypeError("loader must derive from yaml.SafeLoader")
    loader = loader_cls(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _yaml(text):
    try:
        return _safe_yaml_load(text, _Loader)
    except (yaml.YAMLError, RecursionError, TypeError, ValueError):
        _fail("invalid_yaml_document")


def safe_path(repo, relative):
    root = Path(repo).resolve()
    if not isinstance(relative, str) or "\\" in relative or ":" in relative or "\x00" in relative:
        _fail("unsafe_source_path")
    parts = relative.split("/")
    if any(p in {"", ".", "..", ".git"} for p in parts):
        _fail("unsafe_source_path")
    target = root.joinpath(*parts)
    for path in [target, *target.parents]:
        if path == root:
            break
        if path.is_symlink():
            _fail("source_symlink_refused")
    if not target.resolve().is_relative_to(root):
        _fail("unsafe_source_path")
    return target


def _read(repo, relative):
    path = safe_path(repo, relative)
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        _fail("invalid_source_file")
    try:
        return path.read_bytes().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeError):
        _fail("source_unreadable")


def _editable(relative):
    if not isinstance(relative, str):
        return False
    return relative in {"config.yaml", exclusions.OVERLAY_RELPATH, DISCOVERY_PATH, REGISTRY} or (
        relative.startswith(FRAGMENTS + "/") and relative.count("/") == FRAGMENTS.count("/") + 1
        and relative.endswith(".yaml"))


def read_pin():
    """Only the integrated host supplies a pin; standalone CLI stays unchanged."""
    if PIN_ENV not in os.environ:
        return None
    raw = os.environ[PIN_ENV]
    if not isinstance(raw, str) or not raw or raw != raw.strip() or "\x00" in raw:
        _fail("kube_pin_invalid")
    path = Path(raw)
    try:
        if not path.is_absolute() or path.is_symlink():
            _fail("kube_pin_invalid")
        if not path.exists():
            _fail("kube_pin_missing")
        if not path.is_file() or path.stat().st_size > 4096:
            _fail("kube_pin_invalid")
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        _fail("kube_pin_invalid")
    rows = text[:-1].split("\n") if text.endswith("\n") and "\r" not in text else []
    if len(rows) != len(PIN_KEYS):
        _fail("kube_pin_invalid")
    values = {}
    for key, row in zip(PIN_KEYS, rows):
        if not row.startswith(key + "="):
            _fail("kube_pin_invalid")
        value = row[len(key) + 1:]
        if not value or any(ord(char) < 33 or ord(char) == 127 for char in value):
            _fail("kube_pin_invalid")
        values[key] = value
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@=+,-]{0,255}", values["KUBE_CONTEXT"]) \
            or not SHA_RE.fullmatch(values["KUBE_CA_SHA256"]):
        _fail("kube_pin_invalid")
    server = urlsplit(values["KUBE_SERVER"])
    if server.scheme != "https" or not server.hostname or server.username or server.password \
            or server.path not in ("", "/") or server.query or server.fragment:
        _fail("kube_pin_invalid")
    return {"context": values["KUBE_CONTEXT"], "server": values["KUBE_SERVER"],
            "ca_sha256": values["KUBE_CA_SHA256"]}


def kube_binding(installation):
    """Bind the host-provided *local* kubeconfig, no kubectl or network read.

    The unified host writes a dedicated KUBECONFIG via update-kubeconfig. A
    missing, merged, multi-context, non-EKS or rotating file fails closed. Never
    log raw CA, user/exec details or kubeconfig paths.
    """
    raw_path = os.environ.get("KUBECONFIG", "")
    if not raw_path or (os.pathsep in raw_path and not re.fullmatch(r"[A-Za-z]:[/\\].*", raw_path)):
        _fail("dedicated_kubeconfig_required")
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
        _fail("kubeconfig_unavailable")
    try:
        raw = path.read_bytes()
        doc = _yaml(raw.decode("utf-8"))
    except (OSError, UnicodeError):
        _fail("kubeconfig_unreadable")
    if not isinstance(doc, dict) or not isinstance(doc.get("clusters"), list) \
            or not isinstance(doc.get("contexts"), list) or not isinstance(doc.get("users"), list) \
            or len(doc["clusters"]) != 1 or len(doc["contexts"]) != 1 or len(doc["users"]) != 1:
        _fail("dedicated_kubeconfig_required")
    context, cluster, user = doc["contexts"][0], doc["clusters"][0], doc["users"][0]
    if not all(isinstance(row, dict) for row in (context, cluster, user)):
        _fail("kube_context_invalid")
    selected = doc.get("current-context")
    if not isinstance(selected, str) or not 1 <= len(selected) <= 512 or any(ord(c) < 32 for c in selected):
        _fail("kube_context_invalid")
    binding = context.get("context") if isinstance(context, dict) else None
    if not isinstance(binding, dict) or context.get("name") != selected \
            or binding.get("cluster") != cluster.get("name") or binding.get("user") != user.get("name") \
            or binding.get("namespace", NAMESPACE) != NAMESPACE:
        _fail("kube_context_invalid")
    cluster_arn = cluster.get("name")
    match = re.fullmatch(r"arn:(aws|aws-cn|aws-us-gov):eks:([a-z0-9-]+):([0-9]{12}):cluster/([A-Za-z0-9_-]+)", cluster_arn) if isinstance(cluster_arn, str) else None
    if not match or (match[2], match[3], match[4]) != (installation["region"], installation["account_id"], installation["cluster"]):
        _fail("kube_context_installation_mismatch")
    endpoint = cluster.get("cluster") if isinstance(cluster, dict) else None
    if not isinstance(endpoint, dict) or set(endpoint) != {"server", "certificate-authority-data"}:
        _fail("kube_server_invalid")
    server = endpoint.get("server")
    if not isinstance(server, str) or len(server) > 1024:
        _fail("kube_server_invalid")
    parsed = urlsplit(server)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password \
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment \
            or any(ord(c) < 32 for c in server):
        _fail("kube_server_invalid")
    encoded = endpoint.get("certificate-authority-data")
    try:
        ca = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
    except (ValueError, base64.binascii.Error):
        _fail("kube_ca_invalid")
    if not ca or len(ca) > 65536 or b"BEGIN CERTIFICATE" not in ca:
        _fail("kube_ca_invalid")
    user_data = user.get("user")
    if not isinstance(user_data, dict) or not user_data:
        _fail("kube_auth_invalid")
    # Context name is host-owned alias, cluster identity is the complete EKS ARN.
    # File SHA binds user/exec, endpoint, CA, and all unrelated config fields.
    current = {"context": selected, "server": server, "ca_sha256": hashlib.sha256(ca).hexdigest()}
    pin = read_pin()
    if pin is not None and pin != current:
        _fail("kube_pin_mismatch")
    return {**current, "cluster": cluster_arn,
            "file_sha256": hashlib.sha256(raw).hexdigest(), "path_sha256": hashlib.sha256(str(path.resolve()).encode()).hexdigest(),
            "pinned": pin is not None}


def source_binding(repo, files=None):
    """Digest normalized UTF-8 sources, including absent overlays and consumer code.

    files are approved before/after plans for a preview. Unrelated exporter manifests
    never enter the digest. A saved snapshot must match this preview before execution.
    """
    paths = {"config.yaml", exclusions.OVERLAY_RELPATH, DISCOVERY_PATH, REGISTRY,
             "scripts/central-scrape-sync.py", "scripts/lib/dbops_scrape_publication.py",
             "scripts/lib/dbops_target_exclusions.py", "scripts/lib/dbops_discovery_settings.py",
             "installer/scripts/lib/dbops_cloudwatch_scope.py", "scripts/cloudwatch-scope.py",
             "central-console/dbops_console/exclusion_publication.py",
             "scripts/dbops-manual-target.py", "central-console/dbops_console/target_registration.py",
             "central-console/dbops_console/target_publication.py",
             "central-console/dbops_console/worker.py", "central-console/dbops_console/service.py",
             "central-console/dbops_console/target_exclusions.py"}
    manual_lib = safe_path(repo, "scripts/lib/dbops_manual")
    if manual_lib.exists():
        paths.update(path.relative_to(Path(repo).resolve()).as_posix() for path in manual_lib.rglob("*.py"))
    directory = safe_path(repo, FRAGMENTS)
    if directory.exists():
        if not directory.is_dir():
            _fail("invalid_fragments_directory")
        for path in directory.iterdir():
            if path.name.startswith("."):
                _fail("hidden_fragment_refused")
            paths.add(path.relative_to(Path(repo).resolve()).as_posix())
    override = {}
    for item in files or []:
        rel = item.get("path")
        if _editable(rel):
            if rel in override or not isinstance(item.get("after_text"), (str, type(None))):
                _fail("invalid_source_override")
            safe_path(repo, rel)
            override[rel] = item["after_text"]
            paths.add(rel)
    sources = {}
    for rel in sorted(paths):
        # Reject paths even when a preview supplies an override.
        safe_path(repo, rel)
        text = override[rel] if rel in override else _read(repo, rel)
        if text is not None:
            if len(text.encode("utf-8")) > MAX_BYTES:
                _fail("source_too_large")
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        sources[rel] = hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None
    installation = _configuration(repo)
    kube = kube_binding(installation)
    return {"sha256": _hash({"sources": sources, "kube": kube}), "sources": sources, "kube": kube}


def _configuration(repo):
    text = _read(repo, "config.yaml")
    if text is None:
        _fail("production_config_required")
    doc = _yaml(text)
    try:
        installation = discovery.identity(doc)
    except (ValueError, TypeError, AttributeError):
        _fail("installation_binding_invalid")
    deployment = doc.get("deployment") or {}
    if not isinstance(deployment, dict) or deployment.get("namespace", NAMESPACE) != NAMESPACE:
        _fail("namespace_binding_mismatch")
    return installation


def _discovery(repo):
    text = _read(repo, DISCOVERY_PATH)
    if text is None:
        return None
    doc = _load_json(text)
    # Reuse the central overlay schema and installation identity validator.
    config = _yaml(_read(repo, "config.yaml"))
    try:
        return discovery.validate(doc, discovery.identity(config))["auto_discovery"]
    except (ValueError, TypeError, KeyError, AttributeError):
        _fail("invalid_discovery_overlay")


def _scope_guard(repo, node, jobs):
    """A contracted AWS scope cannot be proven using the installer's hub labels.

    Refuse rather than claim that stopping discovery stopped an existing exporter.
    Scope expansion changes discovery only and leaves existing scrape jobs alone.
    """
    if node is None:
        return
    config = _yaml(_read(repo, "config.yaml"))
    baseline = ((config.get("monitoring") or {}).get("auto_discovery") or {})
    accounts = baseline.get("accounts") or []
    pairs = {(a["account_id"], r) for a in accounts for r in a.get("regions", [])}
    if not pairs:
        pairs = {(str(config.get("aws_account_id")), config.get("aws_region"))}
    after = {(a["account_id"], r) for a in node["accounts"] for r in a["regions"]}
    if not after:
        after = {(str(config.get("aws_account_id")), config.get("aws_region"))}
    contracted = bool(pairs - after) or bool(set(node["excluded_identifiers"]) - set(baseline.get("excluded_identifiers") or []))
    aws_labels = exclusions.AWS_DB_ENGINE_VALUES | {"rds_mysql", "rds_postgresql"}
    if contracted and any(not exclusions._job_contract(j)["manual"] and
                          exclusions._job_contract(j)["engine"] in aws_labels for j in jobs):
        _fail("existing_exporter_scope_unprovable")


def _owned(cm):
    if not isinstance(cm, dict) or cm.get("apiVersion") != "v1" or cm.get("kind") != "ConfigMap":
        _fail("invalid_configmap")
    meta = cm.get("metadata")
    if not isinstance(meta, dict) or meta.get("name") != NAME or meta.get("namespace") != NAMESPACE \
            or meta.get("deletionTimestamp") or cm.get("immutable"):
        _fail("configmap_identity_refused")
    if not isinstance(meta.get("uid"), str) or not meta["uid"] or not isinstance(meta.get("resourceVersion"), str) \
            or not meta["resourceVersion"]:
        _fail("configmap_cas_identity_missing")
    labels, annotations = meta.get("labels"), meta.get("annotations")
    if not isinstance(labels, dict) or not isinstance(annotations, dict) \
            or labels.get("app.kubernetes.io/managed-by") != "Helm" \
            or annotations.get("meta.helm.sh/release-name") != "prometheus" \
            or annotations.get("meta.helm.sh/release-namespace") != NAMESPACE:
        _fail("configmap_ownership_refused")
    data = cm.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("prometheus.yml"), str) \
            or len(data["prometheus.yml"].encode("utf-8")) > MAX_BYTES:
        _fail("configmap_data_invalid")
    return meta


def _ledger(meta):
    raw = meta["annotations"].get(ANNOTATION)
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 200 * 1024:
        _fail("ownership_record_invalid")
    doc = _load_json(raw)
    if not isinstance(doc, dict) or set(doc) != {"schema", "owner", "uid", "version", "source_sha256", "records"} \
            or doc["schema"] != SCHEMA or doc["owner"] != OWNER or doc["uid"] != meta["uid"] \
            or not isinstance(doc["version"], str) or not VERSION_RE.fullmatch(doc["version"]) \
            or not isinstance(doc["source_sha256"], str) or not SHA_RE.fullmatch(doc["source_sha256"]) \
            or not isinstance(doc["records"], list):
        _fail("ownership_record_invalid")
    return doc


def _validate_jobs(jobs):
    if not isinstance(jobs, list) or not jobs:
        _fail("invalid_scrape_jobs")
    names = [j.get("job_name") if isinstance(j, dict) else None for j in jobs]
    if any(not isinstance(n, str) or not n for n in names) or len(set(names)) != len(names):
        _fail("invalid_job_identity")
    for job in jobs:
        rules = job.get("relabel_configs", [])
        if not isinstance(rules, list) or any(not isinstance(r, dict) for r in rules):
            _fail("invalid_job_rules")
    # deploy.sh renders `dynamodb` (if) or `cloudwatch` (elif), never both; both names together
    # cannot come from one installer run, so refuse before anything is classified or patched.
    if CLOUDWATCH_JOB in names and DYNAMODB_JOB in names:
        _fail("platform_cloudwatch_dynamodb_conflict")


def _strip_owned(jobs, ledger):
    by_name = {j["job_name"]: j for j in jobs}
    removed, restored = set(), {}
    seen = set()
    for row in ledger["records"] if ledger else []:
        if not isinstance(row, dict) or row.get("job") in seen:
            _fail("ownership_record_invalid")
        name = row.get("job")
        seen.add(name)
        job = by_name.get(name)
        if job is None or _hash(job) != row.get("sha256"):
            _fail("managed_job_drift")
        if row.get("kind") == "manual" and set(row) == {"job", "kind", "sha256"}:
            removed.add(name)
        elif row.get("kind") == "rules" and set(row) == {"job", "kind", "sha256", "base_sha256", "rules", "had_relabel"}:
            rules, added = job.get("relabel_configs", []), row["rules"]
            if not isinstance(added, list) or not added or type(row["had_relabel"]) is not bool \
                    or rules[-len(added):] != added:
                _fail("managed_rule_drift")
            clone = copy.deepcopy(job)
            clone["relabel_configs"] = rules[:-len(added)]
            if not row["had_relabel"]:
                if clone["relabel_configs"]:
                    _fail("managed_rule_drift")
                clone.pop("relabel_configs")
            if _hash(clone) != row["base_sha256"]:
                _fail("managed_rule_drift")
            restored[name] = clone
        else:
            _fail("ownership_record_invalid")
    return [restored.get(j["job_name"], j) for j in jobs if j["job_name"] not in removed]


# Exact installer/deploy.sh production scrape jobs. A db_engine constant alone never
# proves ownership; the complete SD/keep/relabel contract and generated fields do.
DYNAMODB_JOB = "dynamodb"
CLOUDWATCH_JOB = "cloudwatch"
CLOUDWATCH_TARGET = "cloudwatch-exporter:5000"
# deploy.sh appends `dbops_redis_scrape.py endpoints --indent 8` to the redis job (tail of 13 rules). The
# two rules are a literal contract here: that helper is not part of any digest-bound source, so it is never
# imported or executed to decide ownership. Tests pin this literal to both helper copies and deploy.sh.
_REDIS_TIMING_SOURCES = ["__meta_kubernetes_pod_annotation_dbops_aws_scrape_interval",
                         "__meta_kubernetes_pod_annotation_dbops_aws_scrape_timeout"]
_REDIS_TIMING_REGEX = "((?:[1-9]|[1-5][0-9]|60)s);((?:[1-9]|[1-5][0-9]|60)s)"
REDIS_TIMING_RULES = [
    {"source_labels": list(_REDIS_TIMING_SOURCES), "regex": _REDIS_TIMING_REGEX, "replacement": "$1",
     "target_label": "__scrape_interval__"},
    {"source_labels": list(_REDIS_TIMING_SOURCES), "regex": _REDIS_TIMING_REGEX, "replacement": "$2",
     "target_label": "__scrape_timeout__"},
]
PLATFORM_JOBS = {
    "mysql": ("aurora_mysql", "mysql", "metrics", None),
    "mysql-sqlexporter": ("aurora_mysql", "mysql", "sqlexp", "deploy-sh"),
    "mysql-sqlexporter-autodiscovery": ("aurora_mysql", "mysql", "sqlexp", "auto-discovery"),
    "postgresql": ("aurora_postgresql", "postgresql", "metrics", None),
    "mssql": ("rds_sqlserver", "sqlserver", "metrics", None),
    "mssql-sqlexporter": ("rds_sqlserver", "sqlserver", "sqlexp", "deploy-sh"),
    "mssql-sqlexporter-autodiscovery": ("rds_sqlserver", "sqlserver", "sqlexp", "auto-discovery"),
    "redis": ("elasticache_redis", "redis", "metrics", None),
    "oracle": ("rds_oracle", "oracle", "metrics", None),
    "dynamodb": ("dynamodb", None, None, None),
    # CloudWatch-only job deploy.sh renders when the exporter runs without DynamoDB targets.
    "cloudwatch": (None, None, None, None),
}


def _platform_rules(engine, exporter, port, managed):
    """Literal relabel shape rendered by deploy.sh, never inferred from a target label."""
    if managed is None:
        rules = [{"source_labels": [
            "__meta_kubernetes_namespace", "__meta_kubernetes_service_label_managed_by",
            "__meta_kubernetes_service_label_exporter_type", "__meta_kubernetes_endpoint_port_name",
            "__meta_kubernetes_service_label_db_instance"], "action": "keep",
            "regex": "[^;]+;(auto-discovery|deploy-sh);%s;%s;[^;]+" % (exporter, port)},
            {"source_labels": ["__meta_kubernetes_endpoint_ready"], "action": "keep", "regex": "true"}]
    else:
        rules = [
            {"source_labels": ["__meta_kubernetes_service_label_component"], "regex": "sql-exporter-sidecar", "action": "keep"},
            {"source_labels": ["__meta_kubernetes_service_label_exporter_type"], "regex": exporter, "action": "keep"},
            {"source_labels": ["__meta_kubernetes_service_label_managed_by"], "regex": managed, "action": "keep"},
            {"source_labels": ["__meta_kubernetes_endpoint_port_name"], "regex": port, "action": "keep"},
            {"source_labels": ["__meta_kubernetes_endpoint_ready"], "regex": "true", "action": "keep"},
            {"source_labels": ["__meta_kubernetes_service_label_db_instance"], "regex": "(.+)", "action": "keep"},
        ]
    for label in ("db_instance", "instance"):
        rule = {"source_labels": ["__meta_kubernetes_service_label_db_instance"], "target_label": label}
        if managed is None:
            rule["regex"] = "(.+)"
        rules.append(rule)
    rules.extend([
        {"target_label": "db_engine", "replacement": engine},
        {"source_labels": ["__meta_kubernetes_pod_name"], "target_label": "pod"},
        {"source_labels": ["__meta_kubernetes_namespace"], "target_label": "namespace"},
        {"source_labels": ["__meta_kubernetes_service_label_account_id"], "regex": "(.+)", "target_label": "account_id"},
        {"source_labels": ["__meta_kubernetes_service_label_region"], "regex": "(.+)", "target_label": "region"},
    ])
    if managed is None:
        for label in ("cache_cluster", "cache_shard"):
            rules.append({"source_labels": ["__meta_kubernetes_service_label_%s" % label],
                          "regex": "(.+)", "target_label": label})
    return rules


def _platform_owned(job, installation=None):
    name = job["job_name"]
    spec = PLATFORM_JOBS.get(name)
    if spec is None:
        return False
    engine, exporter, port, managed = spec
    if name == DYNAMODB_JOB:
        expected = {"job_name": name, "static_configs": [{"targets": [CLOUDWATCH_TARGET],
                                                           "labels": {"db_engine": "dynamodb"}}]}
    elif name == CLOUDWATCH_JOB:
        expected = {"job_name": name, "static_configs": [{"targets": [CLOUDWATCH_TARGET]}]}
    else:
        expected = {"job_name": name,
                    "kubernetes_sd_configs": [{"role": "endpoints", "namespaces": {"names": [NAMESPACE]}}],
                    "relabel_configs": _platform_rules(engine, exporter, port, managed)}
        if managed is not None or name == "oracle":
            expected.update(scrape_interval="30s", scrape_timeout="25s")
        base = expected["relabel_configs"]
        # Past installs rendered only the 11 base rules; current deploy.sh appends exactly the two timing rules.
        if name == "redis" and job != expected:
            expected["relabel_configs"] = base + copy.deepcopy(REDIS_TIMING_RULES)
    if name in (DYNAMODB_JOB, CLOUDWATCH_JOB) and "metric_relabel_configs" in job:
        rules = job["metric_relabel_configs"]
        if not isinstance(installation, dict) or not cloudwatch_scope.valid_metric_rules(
                rules, installation.get('account_id'), installation.get('region')):
            _fail("platform_job_ownership_unproven")
        expected["metric_relabel_configs"] = rules
    if job != expected:
        _fail("platform_job_ownership_unproven")
    return True


def _untracked_drop(jobs):
    for job in jobs:
        for rule in job.get("relabel_configs", []):
            if rule.get("action") == "drop" and rule.get("source_labels") in (
                    ["db_engine", "instance", "account_id", "region"], ["db_source", "instance"], ["db_engine"]):
                _fail("untracked_drop_refused")


def _engine_drop(jobs, disabled, manual_names):
    out, dropped = [], []
    for job in jobs:
        contract = exclusions._job_contract(job)
        values = set()
        if disabled and contract["engine_kind"] == "dynamic" and not (
                job["job_name"] in manual_names and contract["manual"] and job["job_name"] == "redis-manual"):
            _fail("engine_family_unprovable")
        static_engines = {c.get("labels", {}).get("db_engine") for c in job.get("static_configs", [])
                          if isinstance(c, dict) and isinstance(c.get("labels", {}), dict)}
        for family in disabled:
            if contract["engine"] in FAMILIES[family] or (contract["engine_kind"] == "missing" and static_engines.intersection(FAMILIES[family])):
                values.update(FAMILIES[family])
            elif family == "redis" and job["job_name"] in manual_names and contract["manual"] \
                    and contract["engine_kind"] == "dynamic":
                values.update(FAMILIES[family])
        if values:
            clone = copy.deepcopy(job)
            clone["relabel_configs"] = list(contract["rules"]) + [
                {"source_labels": ["db_engine"], "regex": "(" + "|".join(sorted(values)) + ")", "action": "drop"}]
            out.append(clone)
            dropped.append(job["job_name"])
        else:
            out.append(job)
    return out, sorted(dropped)


def transform(repo, cm, version, source_sha256):
    """Return (new prometheus.yml, ownership annotation, safe report), or raise."""
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version) \
            or not isinstance(source_sha256, str) or not SHA_RE.fullmatch(source_sha256):
        _fail("invalid_publication_identity")
    meta = _owned(cm)
    installation = _configuration(repo)
    cluster = installation["cluster"]
    overlay = _read(repo, exclusions.OVERLAY_RELPATH)
    if overlay is not None:
        _yaml(overlay)
    entries = exclusions.parse_overlay(overlay)
    discovery = _discovery(repo)
    disabled = ((set(discovery["explicit_off"]) | set(discovery["legacy_off"]))
                if discovery is not None and "explicit_off" in discovery else
                set(FAMILIES) - set(discovery["enabled_engines"])
                if discovery is not None and "enabled_engines" in discovery else set())
    doc = _yaml(cm["data"]["prometheus.yml"])
    if not isinstance(doc, dict) or "scrape_configs" not in doc:
        _fail("invalid_prometheus_document")
    jobs = doc["scrape_configs"]
    _validate_jobs(jobs)
    base = _strip_owned(jobs, _ledger(meta))
    _untracked_drop(base)
    platform_names = set()
    known = set().union(*map(set, FAMILIES.values()))
    for original in base:
        if _platform_owned(original, installation):
            platform_names.add(original["job_name"])
        else:
            contract = exclusions._job_contract(original)
            static = original.get("static_configs")
            if original["job_name"] in PLATFORM_JOBS or original["job_name"].endswith("-manual") \
                    or contract["engine"] in known or contract["engine_kind"] == "dynamic" \
                    or contract["manual"] or isinstance(static, list) and any(
                        isinstance(conf, dict) and isinstance(conf.get("labels"), dict)
                        and conf["labels"].get("db_engine") in known for conf in static):
                _fail("non_canonical_db_job")
    _scope_guard(repo, discovery, [j for j in base if j["job_name"] in platform_names])
    global_config = doc.get("global") or {}
    if not isinstance(global_config, dict):
        _fail("invalid_global_config")
    interval = global_config.get("scrape_interval", "1m")
    timeout = global_config.get("scrape_timeout", "10s")
    # The label-less CloudWatch hub job has no db_engine/account/region to scope; it is verified above
    # and then passed through byte-for-byte rather than offered to the exclusion/engine planners.
    managed_base = [j for j in base if j["job_name"] in platform_names and j["job_name"] != CLOUDWATCH_JOB]
    merged, manual_report = exclusions.merge_manual(
        managed_base, str(safe_path(repo, FRAGMENTS)), namespace=NAMESPACE, variant="production", interval=interval, timeout=timeout)
    manual_names = {row["job"] for row in manual_report["merged"]}
    new_jobs, report = exclusions.plan_jobs(merged, entries, cluster=cluster)
    # The deploy helper allows no_job; a live console publication must not call that success.
    if any(report[key] for key in ("ignored", "unverified", "no_job")):
        _fail("exclusion_scope_not_applied")
    new_jobs, dropped_jobs = _engine_drop(new_jobs, disabled, manual_names)
    changed_by_name = {j["job_name"]: j for j in new_jobs}
    new_jobs = [changed_by_name.pop(j["job_name"], j) for j in base] + [
        j for j in new_jobs if j["job_name"] in changed_by_name]
    base_by_name = {j["job_name"]: j for j in base}
    records = []
    for job in new_jobs:
        name = job["job_name"]
        if name in manual_names:
            records.append({"job": name, "kind": "manual", "sha256": _hash(job)})
        elif job != base_by_name[name]:
            before = base_by_name[name]
            prior = before.get("relabel_configs", [])
            rules = job.get("relabel_configs", [])
            if rules[:len(prior)] != prior or not rules[len(prior):] \
                    or {k: v for k, v in before.items() if k != "relabel_configs"} != \
                    {k: v for k, v in job.items() if k != "relabel_configs"}:
                _fail("unapproved_job_mutation")
            records.append({"job": name, "kind": "rules", "sha256": _hash(job), "base_sha256": _hash(before),
                            "rules": rules[len(prior):], "had_relabel": "relabel_configs" in before})
    after = dict(doc, scrape_configs=new_jobs)
    if new_jobs == jobs:
        text = cm["data"]["prometheus.yml"]
    else:
        text = exclusions.dump_yaml(after, allow_unicode=True, sort_keys=False, width=4096)
        if _yaml(text) != after:
            _fail("prometheus_roundtrip_failed")
    ledger = {"schema": SCHEMA, "owner": OWNER, "uid": meta["uid"], "version": version,
              "source_sha256": source_sha256, "records": records}
    ledger_text = _json(ledger)
    if len(ledger_text.encode("utf-8")) > 200 * 1024:
        _fail("ownership_record_too_large")
    return text, ledger_text, {"manual_jobs": len(manual_names), "excluded_targets": len(entries),
                               "disabled_engines": sorted(disabled), "removed_job_count": len(dropped_jobs),
                               "removed_jobs": dropped_jobs[:50], "changed": text != cm["data"]["prometheus.yml"]}


def cas_patch(before, text, ledger_text):
    """Tests cover the full metadata/data view, not just a possibly reused name."""
    _owned(before)
    patch = [{"op": "test", "path": "/metadata/uid", "value": before["metadata"]["uid"]},
             {"op": "test", "path": "/metadata/resourceVersion", "value": before["metadata"]["resourceVersion"]},
             {"op": "test", "path": "/metadata/labels", "value": before["metadata"]["labels"]},
             {"op": "test", "path": "/metadata/annotations", "value": before["metadata"]["annotations"]},
             {"op": "test", "path": "/data", "value": before["data"]},
             {"op": "replace", "path": "/data/prometheus.yml", "value": text},
             {"op": "add", "path": "/metadata/annotations/" + ANNOTATION.replace("/", "~1"), "value": ledger_text}]
    return patch


def publish(repo, client, version, expected_sha256):
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version) \
            or not isinstance(expected_sha256, str) or not SHA_RE.fullmatch(expected_sha256):
        _fail("invalid_publication_identity")
    approved = source_binding(repo)
    if approved["sha256"] != expected_sha256:
        _fail("approved_sources_changed")
    client.bind(_configuration(repo), approved["kube"])
    before = client.get()
    text, ledger, report = transform(repo, before, version, expected_sha256)
    if source_binding(repo)["sha256"] != expected_sha256:
        _fail("approved_sources_changed")
    client.patch(cas_patch(before, text, ledger))
    observed = client.get()
    _owned(observed)
    expected_data = dict(before["data"], **{"prometheus.yml": text})
    expected_annotations = dict(before["metadata"]["annotations"], **{ANNOTATION: ledger})
    if observed["metadata"]["uid"] != before["metadata"]["uid"] \
            or observed["metadata"]["labels"] != before["metadata"]["labels"] \
            or observed["metadata"]["annotations"] != expected_annotations \
            or observed["data"] != expected_data \
            or observed.get("binaryData") != before.get("binaryData"):
        _fail("publication_readback_mismatch")
    return {"schema": SCHEMA, "status": "verified", "namespace": NAMESPACE, "configmap": NAME,
            "version": version, "source_sha256": expected_sha256,
            "config_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "collector_verified": False,
            "readback_verified": True, "report": report,
            "notes": [NOTE_SCOPE, NOTE_DB, NOTE_PENDING, NOTE_ORACLE, NOTE_DYNAMO]}


class KubectlClient:
    """Single fixed ConfigMap, with approved local context/server/CA binding."""
    def __init__(self):
        self.context = None
        self.bound = None

    def bind(self, installation, approved):
        if self.context is not None or not isinstance(approved, dict):
            _fail("kube_context_already_bound")
        current = kube_binding(installation)
        if current != approved:
            _fail("kube_binding_changed")
        self.context = current["context"]
        self.bound = current
        self.installation = installation

    def _check_binding(self):
        if not self.bound or self.bound != kube_binding(self.installation):
            _fail("kube_binding_changed")

    def _call(self, args):
        if not self.context:
            _fail("kube_context_not_bound")
        self._check_binding()
        try:
            proc = subprocess.run(["kubectl", "--context", self.context, "-n", NAMESPACE, *args], capture_output=True,
                                  text=True, encoding="utf-8", errors="strict", timeout=60, shell=False)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            _fail("kubectl_unavailable")
        if proc.returncode != 0 or len(proc.stdout.encode("utf-8")) > 2 * MAX_BYTES:
            _fail("kubectl_operation_failed")
        return _load_json(proc.stdout)

    def get(self):
        return self._call(["get", "configmap", NAME, "-o", "json"])

    def patch(self, operations):
        # TemporaryDirectory and mkstemp defaults are owner-only; no raw output is retained.
        with tempfile.TemporaryDirectory(prefix="dbops-scrape-") as directory:
            path = Path(directory) / "patch.json"
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(_json(operations))
            path.chmod(0o600)
            return self._call(["patch", "configmap", NAME, "--type=json", "--patch-file", str(path), "-o", "json"])
