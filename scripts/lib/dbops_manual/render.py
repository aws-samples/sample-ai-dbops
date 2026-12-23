"""Manifest and scrape rendering for a manual target.

Every rendered object is labelled as manually owned (``managed-by=dbops-manual``,
``dbops-source=manual_selfmanaged``, ``dbops-target-id``, ``dbops-deployment``) so the automatic
AWS retirement sweep keeps skipping it and so removal can prove ownership before deleting
anything. Exporters are rendered with two replicas, required anti-affinity on a separate node and
a PodDisruptionBudget, matching the platform's EXPORTER-HA contract.

No credential value is ever rendered: credentials reach the exporter only through
``secretKeyRef``/``secret`` volume references to a Secret the operator already created.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

from . import engines, registry
from .errors import ManualTargetError, REASON_INVALID_INPUT

REPLICAS = 2
MANAGED_BY = "dbops-manual"
SOURCE = "manual_selfmanaged"
DB_SOURCE_LABEL = "manual-selfmanaged"
SCRAPE_RELDIR = registry.GENERATED_RELDIR + "/scrape"
REDIS_LUA_CONFIGMAP = "redis-custom-lua"
REDIS_LUA_KEY = "redis-custom-metrics.lua"


def deployment_name(target: dict) -> str:
    spec = engines.spec(target["engine"])
    name = "%s-%s" % (spec["app"], target["id"])
    if not registry.DNS1123_SUBDOMAIN.fullmatch(name) or len(name) > 63:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "target id %r makes the resource name %r unusable (keep the id "
                                "short enough that '%s-<id>' is a <=63 character DNS-1123 name)"
                                % (target["id"], name, spec["app"]))
    return name


# Kubernetes name constraints this renderer must respect, asserted rather than assumed.
# A Service name is an RFC-1035 label (<=63); Deployment, PDB and ConfigMap names are DNS-1123
# subdomains (<=253). The derived "-pdb" and "-config" names therefore have room, while the
# Service forces the 63-character ceiling that deployment_name() enforces.
NAME_LIMITS = {"deployment": 253, "service": 63, "pdb": 253, "configmap": 253}


def names(target: dict) -> dict:
    deployment = deployment_name(target)
    resolved = {"deployment": deployment, "service": deployment, "pdb": deployment + "-pdb",
                "configmap": deployment + "-config"}
    for role, name in resolved.items():
        limit = NAME_LIMITS[role]
        pattern = registry.DNS1123_LABEL if limit == 63 else registry.DNS1123_SUBDOMAIN
        if len(name) > limit or not pattern.fullmatch(name):
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "target id %r makes the %s name %r invalid (%d characters, "
                                    "limit %d)" % (target["id"], role, name, len(name), limit))
    return resolved


def labels(target: dict, *, deployment: str) -> dict:
    spec = engines.spec(target["engine"])
    base = {
        "app": spec["app"],
        "target": target["id"],
        "component": "database-exporter",
        "exporter-type": spec["exporter_type"],
        "managed-by": MANAGED_BY,
        "dbops-source": SOURCE,
        "dbops-target-id": target["id"],
        "dbops-deployment": deployment,
        "db-engine": spec["db_engine"],
        "db-instance": target["id"],
        "db-source": DB_SOURCE_LABEL,
        "app.kubernetes.io/part-of": "db-monitoring",
        "monitoring-grade": target["grade"],
    }
    base.update(target.get("labels") or {})
    return base


def selector(target: dict) -> dict:
    return {"app": engines.spec(target["engine"])["app"], "target": target["id"]}


def _secret_env(target: dict, role: str, variable: str) -> dict:
    secret = target["secret"]
    if not secret.get("name"):
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "engine %r needs a Secret reference for %s"
                                % (target["engine"], variable))
    return {"name": variable,
            "valueFrom": {"secretKeyRef": {"name": secret["name"], "key": secret["keys"][role]}}}


def _container(target: dict, spec: dict) -> dict:
    engine = spec["engine"]
    container = {"name": spec["container"], "image": spec["image"],
                 "imagePullPolicy": "IfNotPresent",
                 "ports": [{"containerPort": spec["port"], "name": spec["port_name"]}],
                 "resources": {"requests": {"cpu": "50m", "memory": "64Mi"},
                               "limits": {"cpu": "200m", "memory": "128Mi"}},
                 "securityContext": {"allowPrivilegeEscalation": False,
                                     "readOnlyRootFilesystem": True,
                                     "capabilities": {"drop": ["ALL"]}}}
    address = "%s:%d" % (target["host"], target["port"])
    if engine == "mysql":
        container["args"] = ["--config.my-cnf=/etc/mysql/.my.cnf",
                             "--collect.info_schema.innodb_metrics",
                             "--mysqld.address=" + address,
                             "--no-collect.perf_schema.eventsstatements",
                             "--no-collect.perf_schema.tablelocks"]
        container["volumeMounts"] = [{"name": "mysql-config", "mountPath": "/etc/mysql",
                                      "readOnly": True}]
    elif engine == "postgresql":
        container["env"] = [
            {"name": "DATA_SOURCE_URI",
             "value": "%s/%s?sslmode=%s" % (address, target["database"], target["tls"]["mode"])},
            _secret_env(target, "username", "DATA_SOURCE_USER"),
            _secret_env(target, "password", "DATA_SOURCE_PASS"),
            {"name": "PG_EXPORTER_AUTO_DISCOVER_DATABASES", "value": "true"},
            {"name": "PG_EXPORTER_EXCLUDE_DATABASES", "value": "template0,template1"}]
    elif engine == "sqlserver":
        container["env"] = [{"name": "SERVER", "value": target["host"]},
                            {"name": "PORT", "value": str(target["port"])},
                            _secret_env(target, "username", "USERNAME"),
                            _secret_env(target, "password", "PASSWORD")]
    elif engine == "oracle":
        container["args"] = ["--config.file=/etc/oracle-exporter/config.yaml"]
        container["env"] = [_secret_env(target, "password", "DB_PASSWORD")]
        if not target["username"]:
            container["env"].append(_secret_env(target, "username", "DB_USERNAME"))
        container["volumeMounts"] = [{"name": "exporter-config",
                                     "mountPath": "/etc/oracle-exporter/config.yaml",
                                     "subPath": "config.yaml", "readOnly": True}]
    elif engine in ("redis", "valkey"):
        mode = target["tls"]["mode"]
        scheme = "redis" if mode == "plaintext" else "rediss"
        container["args"] = ["--redis.addr=%s://%s" % (scheme, address),
                             "--script=/etc/redis-exporter/" + REDIS_LUA_KEY,
                             "--ping-on-connect"]
        container["volumeMounts"] = [{"name": REDIS_LUA_CONFIGMAP,
                                      "mountPath": "/etc/redis-exporter", "readOnly": True}]
        if mode == "rediss-skip-verify":
            container["args"].append("--skip-tls-verification")
        if target["secret"].get("name"):
            container["env"] = [_secret_env(target, "auth_token", "REDIS_PASSWORD")]
        else:
            container["env"] = []
    else:                                                               # pragma: no cover
        raise ManualTargetError(REASON_INVALID_INPUT, "engine %r has no renderer" % engine)
    # engines.PROBE_POLICY: a /metrics probe is a scrape, and a scrape queries the database. Both
    # probes are TCP connects so the configured scrape interval stays the only collection cadence.
    if spec["liveness_path"]:                                           # pragma: no cover
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "engine %r declares an HTTP probe path %r; probes must not request "
                                "an exporter endpoint that queries the database"
                                % (engine, spec["liveness_path"]))
    container["livenessProbe"] = {"tcpSocket": {"port": spec["port_name"]},
                                  "initialDelaySeconds": 30, "periodSeconds": 30,
                                  "timeoutSeconds": 3, "failureThreshold": 3}
    container["readinessProbe"] = {"tcpSocket": {"port": spec["port_name"]},
                                   "initialDelaySeconds": 10, "periodSeconds": 30,
                                   "timeoutSeconds": 3, "failureThreshold": 3}
    return container


def _volumes(target: dict, spec: dict, resource_names: dict) -> list:
    engine = spec["engine"]
    if engine == "mysql":
        return [{"name": "mysql-config",
                 "secret": {"secretName": target["secret"]["name"],
                            "items": [{"key": target["secret"]["keys"]["my_cnf"],
                                       "path": ".my.cnf"}]}}]
    if engine == "oracle":
        return [{"name": "exporter-config",
                 "configMap": {"name": resource_names["configmap"],
                               "items": [{"key": "config.yaml", "path": "config.yaml"}]}}]
    if engine in ("redis", "valkey"):
        return [{"name": REDIS_LUA_CONFIGMAP,
                 "configMap": {"name": REDIS_LUA_CONFIGMAP,
                               "items": [{"key": REDIS_LUA_KEY, "path": REDIS_LUA_KEY}]}}]
    return []


def deployment_manifest(target: dict, *, namespace: str) -> dict:
    spec = engines.spec(target["engine"])
    resource_names = names(target)
    object_labels = labels(target, deployment=resource_names["deployment"])
    volumes = _volumes(target, spec, resource_names)
    pod_spec = {
        # EXPORTER-HA: required anti-affinity keyed on this exporter's own replicas only, so the
        # two replicas land on separate nodes without blocking other targets' exporters.
        "affinity": {"podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [
            {"labelSelector": {"matchLabels": selector(target)},
             "topologyKey": target["topology_key"]}]}},
        "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "fsGroup": 65534},
        "containers": [_container(target, spec)],
        "terminationGracePeriodSeconds": 30,
    }
    if volumes:
        pod_spec["volumes"] = volumes
    return {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": resource_names["deployment"], "namespace": namespace,
                     "labels": dict(object_labels),
                     "annotations": {"dbops.db-monitoring/manual-host": target["host"],
                                     "dbops.db-monitoring/manual-port": str(target["port"]),
                                     "dbops.db-monitoring/manual-secret-ref":
                                         target["secret"].get("name") or "",
                                     "dbops.db-monitoring/manual-tls-mode": target["tls"]["mode"],
                                     "dbops.db-monitoring/manual-tls-enforced-by":
                                         target["tls"]["enforced_by"],
                                     "dbops.db-monitoring/registered-by":
                                         "scripts/dbops-manual-target.py"}},
        "spec": {"replicas": REPLICAS,
                 "selector": {"matchLabels": selector(target)},
                 "strategy": {"type": "RollingUpdate",
                              "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}},
                 # No prometheus.io/* pod annotation: the chart's default pod job would scrape the
                 # same endpoint a second time without db_instance, producing duplicate series.
                 "template": {"metadata": {"labels": dict(object_labels)}, "spec": pod_spec}},
    }


def service_manifest(target: dict, *, namespace: str) -> dict:
    spec = engines.spec(target["engine"])
    resource_names = names(target)
    object_labels = labels(target, deployment=resource_names["deployment"])
    return {"apiVersion": "v1", "kind": "Service",
            "metadata": {"name": resource_names["service"], "namespace": namespace,
                         "labels": dict(object_labels)},
            "spec": {"type": "ClusterIP", "selector": selector(target),
                     "ports": [{"name": spec["port_name"], "port": spec["port"],
                                "targetPort": spec["port"], "protocol": "TCP"}]}}


def pdb_manifest(target: dict, *, namespace: str) -> dict:
    resource_names = names(target)
    object_labels = labels(target, deployment=resource_names["deployment"])
    return {"apiVersion": "policy/v1", "kind": "PodDisruptionBudget",
            "metadata": {"name": resource_names["pdb"], "namespace": namespace,
                         "labels": dict(object_labels)},
            "spec": {"minAvailable": 1, "selector": {"matchLabels": selector(target)}}}


def oracle_config_manifest(target: dict, *, namespace: str) -> dict:
    """Oracle's exporter needs a per-target config file; the password stays a ${DB_PASSWORD} ref."""
    resource_names = names(target)
    object_labels = labels(target, deployment=resource_names["deployment"])
    url = "%s:%d/%s" % (target["host"], target["port"], target["service_name"])
    if target["tls"]["mode"] == "tcps":
        url = "tcps://" + url
    body = ("databases:\n"
            "  default:\n"
            "    username: %s\n"
            "    password: ${DB_PASSWORD}\n"
            "    url: %s\n"
            "    queryTimeout: 10\n"
            "    maxOpenConns: 2\n"
            "    maxIdleConns: 1\n"
            "metrics:\n"
            "  default: /default-metrics.toml\n"
            # No invented default user: without an explicit non-secret username the exporter
            # expands ${DB_USERNAME} from the operator's Secret, exactly as it does the password.
            "  custom: []\n" % (target["username"] or "${DB_USERNAME}", url))
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": resource_names["configmap"], "namespace": namespace,
                         "labels": dict(object_labels)},
            "data": {"config.yaml": body}}


def manifests(target: dict, *, namespace: str) -> list:
    """Every object this registration owns, in apply order."""
    rendered = []
    if engines.spec(target["engine"])["engine"] == "oracle":
        rendered.append(("configmaps", oracle_config_manifest(target, namespace=namespace)))
    rendered.append(("deployments", deployment_manifest(target, namespace=namespace)))
    rendered.append(("services", service_manifest(target, namespace=namespace)))
    rendered.append(("poddisruptionbudgets", pdb_manifest(target, namespace=namespace)))
    return rendered


# ---------------------------------------------------------------- scrape
SCRAPE_LABEL_CONTRACT = ("db_instance", "instance", "db_engine", "pod", "namespace", "db_source")

# Emitted only when the discovered object actually carries them. A self-managed instance is not an
# AWS resource, so it has no account_id/region identity to publish: the two rules below mirror the
# engine jobs and stay no-ops for a manual target instead of inventing an account or a region.
SCRAPE_LABELS_OPTIONAL = ("monitoring_grade", "account_id", "region")

# Grades accepted by the keep rule. Base collection is grade-independent, exactly like the engine
# jobs: grade selects custom query tiers (sql_exporter collectors / PG extend queries), and a
# manual target has no custom tier at all, so no grade may silently stop base collection. The rule
# exists to fail closed on an object whose monitoring-grade label was hand-edited to junk.
SCRAPE_GRADE_KEEP = ("gold", "silver", "bronze", "none")
SCRAPE_GRADE_POLICY = ("every grade including 'none' is collected, as with the engine jobs; grade "
                       "selects custom query tiers only, and a manual exporter renders none, so "
                       "grade changes nothing about what is collected today")

# deploy.sh injects scrape_interval and scrape_timeout from
# DBOPS_DB_SCRAPE_INTERVAL / DBOPS_DB_SCRAPE_TIMEOUT right after the job_name line. The fragment
# deliberately hardcodes neither, so a manual job cannot drift from the operator's cadence.
SCRAPE_INTERVAL_INJECTION = ("scrape_interval/scrape_timeout are injected at wiring time from "
                             "DBOPS_DB_SCRAPE_INTERVAL / DBOPS_DB_SCRAPE_TIMEOUT, exactly as the "
                             "deploy script does for every engine job; this fragment hardcodes "
                             "no cadence")


def scrape_job_name(engine: str) -> str:
    return "%s-manual" % engines.spec(engine)["exporter_type"]


def scrape_fragment(engine: str, *, namespace: str, variant: str) -> str:
    """A real Prometheus job for manual exporters, with the platform's label contract.

    The engine jobs the deploy scripts render keep only ``managed-by=(auto-discovery|deploy-sh)``;
    manual objects are truthfully ``managed-by=dbops-manual``, so they need their own job rather
    than a label that lies. The relabel output is identical to the engine job
    (instance = db_instance = target id, db_engine, pod, namespace), plus ``db_source`` so a
    dashboard or action can tell a self-managed target apart.
    """
    spec = engines.spec(engine)
    job = scrape_job_name(engine)
    if variant == registry.VARIANT_WORKSHOP:
        discovery = ("      kubernetes_sd_configs:\n"
                     "        - role: pod\n"
                     "          namespaces:\n"
                     "            names: ['%s']\n" % namespace)
        keep = ("        - source_labels: [__meta_kubernetes_pod_label_managed_by,"
                " __meta_kubernetes_pod_label_dbops_source,"
                " __meta_kubernetes_pod_container_port_number]\n"
                "          action: keep\n"
                "          regex: '%s;%s;%d'\n"
                "        - source_labels: [__meta_kubernetes_pod_label_exporter_type]\n"
                "          action: keep\n"
                "          regex: '%s'\n"
                "        - source_labels: [__meta_kubernetes_pod_ready]\n"
                "          action: keep\n"
                "          regex: 'true'\n"
                "        - source_labels: [__meta_kubernetes_pod_label_db_instance]\n"
                "          action: keep\n"
                "          regex: '(.+)'\n"
                % (MANAGED_BY, SOURCE, spec["port"], spec["exporter_type"]))
        source = "__meta_kubernetes_pod_label_db_instance"
        grade_source = "__meta_kubernetes_pod_label_monitoring_grade"
        meta_prefix = "__meta_kubernetes_pod_label"
    else:
        discovery = ("      kubernetes_sd_configs:\n"
                     "        - role: endpoints\n"
                     "          namespaces:\n"
                     "            names: ['%s']\n" % namespace)
        keep = ("        - source_labels: [__meta_kubernetes_namespace,"
                " __meta_kubernetes_service_label_managed_by,"
                " __meta_kubernetes_service_label_dbops_source,"
                " __meta_kubernetes_service_label_exporter_type,"
                " __meta_kubernetes_endpoint_port_name,"
                " __meta_kubernetes_service_label_db_instance]\n"
                "          action: keep\n"
                "          regex: '[^;]+;%s;%s;%s;%s;[^;]+'\n"
                "        - source_labels: [__meta_kubernetes_endpoint_ready]\n"
                "          action: keep\n"
                "          regex: 'true'\n"
                % (MANAGED_BY, SOURCE, spec["exporter_type"], spec["port_name"]))
        source = "__meta_kubernetes_service_label_db_instance"
        grade_source = "__meta_kubernetes_service_label_monitoring_grade"
        meta_prefix = "__meta_kubernetes_service_label"
    # SCRAPE_GRADE_POLICY: declared, not implied. Collect every known grade; refuse only an
    # object whose grade label is not one of them.
    keep += ("        - source_labels: [%s]\n"
             "          action: keep\n"
             "          regex: '%s'\n" % (grade_source, "|".join(SCRAPE_GRADE_KEEP)))
    optional = ""
    for label in ("account_id", "region"):
        optional += ("        - source_labels: [%s_%s]\n"
                     "          regex: (.+)\n"
                     "          target_label: %s\n" % (meta_prefix, label, label))
    # Redis and Valkey intentionally share redis-manual. Read the actual object engine
    # rather than letting the last registered engine relabel every member of the job.
    if spec["exporter_type"] == "redis":
        engine_rule = ("        - source_labels: [%s_db_engine]\n"
                       "          regex: '(redis|valkey)'\n"
                       "          action: keep\n"
                       "        - source_labels: [%s_db_engine]\n"
                       "          regex: '(redis|valkey)'\n"
                       "          target_label: db_engine\n" % (meta_prefix, meta_prefix))
    else:
        engine_rule = ("        - target_label: db_engine\n"
                       "          replacement: '%s'\n" % spec["db_engine"])
    cadence_relabel = ""
    if spec["exporter_type"] == "redis":
        cadence_relabel = _redis_scrape_library().redis_scrape_relabel(
            "pod" if variant == registry.VARIANT_WORKSHOP else "endpoints", indent=8)
    return ("    - job_name: '%s'\n"
            "      # %s\n"
            "%s"
            "      relabel_configs:\n"
            "%s"
            "        - source_labels: [%s]\n"
            "          regex: (.+)\n"
            "          target_label: db_instance\n"
            "        - source_labels: [%s]\n"
            "          regex: (.+)\n"
            "          target_label: instance\n"
            "%s"
            "        - target_label: db_source\n"
            "          replacement: '%s'\n"
            "        - source_labels: [__meta_kubernetes_pod_name]\n"
            "          target_label: pod\n"
            "        - source_labels: [__meta_kubernetes_namespace]\n"
            "          target_label: namespace\n"
            "        - source_labels: [%s]\n"
            "          regex: (.+)\n"
            "          target_label: monitoring_grade\n"
            "%s"
            % (job, SCRAPE_INTERVAL_INJECTION, discovery, keep, source, source,
               engine_rule, DB_SOURCE_LABEL, grade_source, optional + cadence_relabel))


_REDIS_SCRAPE = None


def _redis_scrape_library():
    """Load scripts/lib/dbops_redis_scrape.py once (sibling of this package) and keep it.

    Caching keeps rendering independent of later changes to this module's source folder.
    """
    global _REDIS_SCRAPE
    if _REDIS_SCRAPE is None:
        path = Path(__file__).resolve().parents[1] / "dbops_redis_scrape.py"
        if path.is_symlink() or not path.is_file():
            raise ManualTargetError(REASON_INVALID_INPUT, "Redis scrape library unavailable")
        loader = importlib.util.spec_from_file_location("_manual_redis_scrape", path)
        module = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(module)
        _REDIS_SCRAPE = module
    return _REDIS_SCRAPE


try:
    _redis_scrape_library()
except Exception:  # rendering a Redis job raises later; other engines stay usable
    _REDIS_SCRAPE = None


def scrape_relpath(engine: str) -> str:
    return "%s/%s.yaml" % (SCRAPE_RELDIR, scrape_job_name(engine))


def manifest_relpath(target: dict, kind: str) -> str:
    stem = {"deployments": "deployment", "services": "service",
            "poddisruptionbudgets": "pdb", "configmaps": "configmap"}[kind]
    return "%s/%s/%s.yaml" % (registry.GENERATED_RELDIR, target["id"], stem)


# A removal's generated artifact carries action="delete" in its file plan, but a store that only
# knows how to write text must not turn that into a zero-byte file that still looks like a
# manifest. This text is a valid YAML document that declares no object, so either behaviour -
# delete the file, or write this - leaves nothing applyable behind.
def tombstone_text(target: dict, kind: str) -> str:
    """Valid, object-free YAML for a generated artifact whose target was removed.

    Deterministic on purpose: it carries no timestamp and nothing else that changes between two
    plans of the same removal, so a store that re-plans at approval time and compares file texts
    sees an identical plan however much later the approval happens.
    """
    stamp = ""
    return ("# dbops-manual: target %s was removed%s.\n"
            "# This %s artifact is intentionally empty: it is a valid YAML document that declares\n"
            "# no Kubernetes object, so re-applying this directory recreates nothing.\n"
            "# The live object is deleted by the removal plan itself, with a UID precondition.\n"
            "---\n" % (target["id"], stamp, kind))


def to_yaml(manifest: dict) -> str:
    try:
        import yaml
    except ImportError:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "PyYAML is required to render manifests") from None
    return yaml.safe_dump(manifest, default_flow_style=False, sort_keys=True, allow_unicode=True)
