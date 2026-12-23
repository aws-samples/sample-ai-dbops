"""Pure Kubernetes object rendering for daily collection. No cluster/network/file access.

Every object is a plain dict; the CLI serialises them. Nothing here reads the cluster, so
``render`` is deterministic: the same cfg always yields byte-identical objects, which is what
makes ``apply`` diffable and re-runnable.

Contract with the CLI (dbops_daily.cli):
  * state ConfigMap name is ``resource_id(target)+"-state"`` and is **create-only** — apply skips
    it when it already exists, so the initial data below is only ever the first-write value.
  * per-target config ConfigMap names are stable (``<resource_id>-config``), not content
    addressed. Apply has no delete path, so versioned names would accumulate orphans; instead the
    document checksum lands in the Pod template annotation. A Job created before an apply and
    started after it therefore reads the NEW document, which is the operator's current intent —
    and still safe, because the pod re-validates the document and the state ConfigMap's
    fingerprint/exporter_uid must match before anything is collected.
  * the container ENTRYPOINT is the daily CLI itself, so workloads set ``args`` (not ``command``)
    and the subcommands match cli.main's argparse: ``run --config ... --target ...`` /
    ``serve --config ... --port ...``.
  * ``exporter_uid`` is pinned by apply before render. Rendering an enabled config whose target is
    not bound to a live exporter UID is refused: runtime.state_data() would reject such a state
    anyway, and a manifest that can never collect is worse than an error at render time.
"""
from __future__ import annotations

import hashlib
import json

from .config import ConfigError, fingerprint, resource_id, schedule

OWNER = "dbops-daily-collection"
COMPONENT = "daily-collection"
CACHE_NAME = "dbops-daily-cache"
CACHE_PORT = 9398

LABEL_MANAGED_BY = "managed-by"
LABEL_COMPONENT = "dbops-component"
LABEL_APP = "app"
LABEL_TARGET = "dbops-daily-target"
ANNOTATION_STATE_POLICY = "daily.db-monitoring/state-write-policy"
# Mounted ConfigMaps update in place without restarting a pod; the long-lived cache would keep
# serving the old target list. The checksum changes the Pod template, so apply rolls it.
ANNOTATION_CONFIG_CHECKSUM = "daily.db-monitoring/config-checksum"

# Same identifier as dbops_retirement.identity.marker_name and runtime.check_target: the daily job
# is only allowed to GET this one name, so the three spellings must never diverge.
MARKER_PREFIX = "dbops-retire-"
MARKER_HASH_LENGTH = 12

CONFIG_PATH = "/config/config.json"
CREDENTIALS_PATH = "/credentials"
# 0440, not 0400: the files are owned by root and made group-readable through fsGroup, so an
# owner-only mode depends on kubelet behaviour that differs between runtimes.
CREDENTIAL_MODE = 0o440
STATE_SCHEMA_VERSION = "1"

# CronJob names are limited to 52 characters (the controller appends a timestamp suffix to the
# Job name, which must still be a valid DNS-1123 label).
CRONJOB_NAME_LIMIT = 52

REQUESTS = {"cpu": "50m", "memory": "64Mi"}
LIMITS = {"cpu": "250m", "memory": "256Mi"}

POD_SECURITY_CONTEXT = {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001,
                        "fsGroup": 10001, "seccompProfile": {"type": "RuntimeDefault"}}
CONTAINER_SECURITY_CONTEXT = {"allowPrivilegeEscalation": False, "privileged": False,
                              "readOnlyRootFilesystem": True, "runAsNonRoot": True,
                              "runAsUser": 10001, "capabilities": {"drop": ["ALL"]}}
# Only the OS is constrained. Pinning an instance family or nodegroup here would make the daily
# job unschedulable on any cluster whose nodegroup is named differently.
NODE_SELECTOR = {"kubernetes.io/os": "linux"}


def marker_name(namespace: str, deployment: str) -> str:
    """Retirement marker ConfigMap name: sha256("<namespace>/<deployment>") truncated to 12 hex."""
    if not namespace or not deployment:
        raise ValueError("namespace and deployment are both required")
    digest = hashlib.sha256((namespace + "/" + deployment).encode("utf-8")).hexdigest()
    return MARKER_PREFIX + digest[:MARKER_HASH_LENGTH]


def state_name(target: dict) -> str:
    return resource_id(target) + "-state"


def config_name(target: dict) -> str:
    return resource_id(target) + "-config"


def require_bound(target: dict) -> str:
    uid = target.get("exporter_uid")
    if not uid:
        raise ConfigError("live exporter UID binding required for runnable manifests")
    return uid


def _labels(app: str, target_id: str = "") -> dict:
    labels = {LABEL_MANAGED_BY: OWNER, LABEL_COMPONENT: COMPONENT, LABEL_APP: app}
    if target_id:
        labels[LABEL_TARGET] = target_id
    return labels


def _meta(name: str, namespace: str, labels: dict, annotations: dict = None) -> dict:
    metadata = {"name": name, "namespace": namespace, "labels": dict(labels)}
    if annotations:
        metadata["annotations"] = dict(annotations)
    return metadata


def config_document(cfg: dict, targets: list) -> dict:
    """The document runtime/cli re-validate inside the pod.

    ``namespace`` is deliberately absent from ``daily`` — config.validate() rejects it there and
    takes it from ``deployment.namespace`` — so the rendered document round-trips through the
    same validator that produced cfg.
    """
    daily = {key: value for key, value in cfg.items() if key not in ("namespace", "targets")}
    # Only overrides for engines present here: another engine's change must not roll this pod.
    engines = {t["engine"] for t in targets}
    daily["engine_schedules"] = {engine: dict(entry)
                                 for engine, entry in cfg.get("engine_schedules", {}).items()
                                 if engine in engines}
    daily["targets"] = [dict(t) for t in targets]
    return {"daily": daily, "deployment": {"namespace": cfg["namespace"]}}


def config_payload(document: dict) -> str:
    return json.dumps(document, sort_keys=True, indent=2) + "\n"


def checksum(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _config_map(name: str, namespace: str, labels: dict, document: dict,
                annotations: dict = None) -> dict:
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": _meta(name, namespace, labels, annotations),
            "data": {"config.json": config_payload(document)}}


def state_config_map(cfg: dict, target: dict) -> dict:
    """Initial per-target state. Apply never overwrites an existing one (cli.apply skips it)."""
    labels = _labels(resource_id(target), target["id"])
    annotations = {ANNOTATION_STATE_POLICY: "create-only"}
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": _meta(state_name(target), cfg["namespace"], labels, annotations),
            "data": {"schema_version": STATE_SCHEMA_VERSION,
                     "fingerprint": fingerprint(target),
                     "last_date": "",
                     "phase": "never",
                     "metrics": "",
                     "last_success": "0",
                     "last_attempt": "0",
                     "exporter_uid": require_bound(target)}}


def service_account(name: str, namespace: str, labels: dict) -> dict:
    # No IRSA annotation: daily collection talks to the Kubernetes API only, never to AWS.
    return {"apiVersion": "v1", "kind": "ServiceAccount",
            "metadata": _meta(name, namespace, labels)}


def target_role(cfg: dict, target: dict) -> dict:
    """Three named-resource rules only: own state, own retirement marker, own exporter.

    No list/watch (a job that cannot enumerate cannot touch another target's state), no secrets
    (credentials arrive as a mounted volume), no create/delete/patch anywhere.
    """
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
            "metadata": _meta(resource_id(target), cfg["namespace"],
                              _labels(resource_id(target), target["id"])),
            "rules": [
                {"apiGroups": [""], "resources": ["configmaps"],
                 "resourceNames": [state_name(target)], "verbs": ["get", "update"]},
                {"apiGroups": [""], "resources": ["configmaps"],
                 "resourceNames": [marker_name(cfg["namespace"], target["exporter_deployment"])],
                 "verbs": ["get"]},
                {"apiGroups": ["apps"], "resources": ["deployments"],
                 "resourceNames": [target["exporter_deployment"]], "verbs": ["get"]}]}


def role_binding(name: str, namespace: str, labels: dict, role: str, account: str) -> dict:
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
            "metadata": _meta(name, namespace, labels),
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": role},
            "subjects": [{"kind": "ServiceAccount", "name": account, "namespace": namespace}]}


def _credential_items(target: dict) -> list:
    # username/password are listed without `optional`, so a Secret missing either one keeps the
    # pod from starting instead of letting the collector connect anonymously.
    items = [{"key": "username", "path": "username", "mode": CREDENTIAL_MODE},
             {"key": "password", "path": "password", "mode": CREDENTIAL_MODE}]
    if target.get("tls", {}).get("ca_file"):
        items.append({"key": "ca.crt", "path": "ca.crt", "mode": CREDENTIAL_MODE})
    return items


def _volumes(target: dict, config_map: str) -> list:
    volumes = [{"name": "config", "configMap": {"name": config_map,
                                                "items": [{"key": "config.json",
                                                           "path": "config.json"}]}},
               {"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "16Mi"}}]
    if target is not None:
        volumes.insert(0, {"name": "credentials",
                           "secret": {"secretName": target["secret_name"],
                                      "items": _credential_items(target),
                                      "defaultMode": CREDENTIAL_MODE, "optional": False}})
    return volumes


def _mounts(with_credentials: bool) -> list:
    mounts = [{"name": "config", "mountPath": "/config", "readOnly": True},
              {"name": "tmp", "mountPath": "/tmp"}]
    if with_credentials:
        mounts.insert(0, {"name": "credentials", "mountPath": CREDENTIALS_PATH, "readOnly": True})
    return mounts


def cron_job(cfg: dict, target: dict) -> dict:
    name = resource_id(target)
    if len(name) > CRONJOB_NAME_LIMIT:
        raise ValueError("CronJob name exceeds {0} characters".format(CRONJOB_NAME_LIMIT))
    require_bound(target)
    slot = schedule(cfg, target["engine"])
    hour, minute = slot["time"].split(":")
    labels = _labels(name, target["id"])
    pod_labels = dict(labels)
    digest = checksum(config_payload(config_document(cfg, [target])))
    return {
        "apiVersion": "batch/v1", "kind": "CronJob",
        "metadata": _meta(name, cfg["namespace"], labels,
                          {ANNOTATION_CONFIG_CHECKSUM: digest}),
        "spec": {
            "schedule": "{0} {1} * * *".format(int(minute), int(hour)),
            "timeZone": slot["timezone"],
            # Forbid + backoffLimit 0 + a same-day claim in the state ConfigMap: three
            # independent guards against a second collection for one calendar day.
            "concurrencyPolicy": "Forbid",
            "suspend": False,
            "startingDeadlineSeconds": cfg["starting_deadline_seconds"],
            "successfulJobsHistoryLimit": 3,
            "failedJobsHistoryLimit": 3,
            "jobTemplate": {
                "metadata": {"labels": dict(labels)},
                "spec": {
                    "backoffLimit": 0,
                    "completions": 1,
                    "parallelism": 1,
                    "activeDeadlineSeconds": cfg["active_deadline_seconds"],
                    "ttlSecondsAfterFinished": 86400,
                    "template": {
                        # No prometheus.io/* annotations: the job's metrics are published by the
                        # cache Service, and a scraped short-lived pod would churn series.
                        "metadata": {"labels": pod_labels,
                                     "annotations": {ANNOTATION_CONFIG_CHECKSUM: digest}},
                        "spec": {
                            "restartPolicy": "Never",
                            "serviceAccountName": name,
                            "automountServiceAccountToken": True,
                            "enableServiceLinks": False,
                            "nodeSelector": dict(NODE_SELECTOR),
                            "securityContext": dict(POD_SECURITY_CONTEXT),
                            "containers": [{
                                "name": "collector",
                                "image": cfg["image"],
                                "imagePullPolicy": "IfNotPresent",
                                "args": ["run", "--config", CONFIG_PATH,
                                         "--target", target["id"]],
                                "resources": {"requests": dict(REQUESTS),
                                              "limits": dict(LIMITS)},
                                "securityContext": dict(CONTAINER_SECURITY_CONTEXT),
                                "volumeMounts": _mounts(True)}],
                            "volumes": _volumes(target, config_name(target))}}}}}}


def cache_deployment(cfg: dict) -> dict:
    labels = _labels(CACHE_NAME)
    digest = checksum(config_payload(config_document(cfg, cfg["targets"])))
    return {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": _meta(CACHE_NAME, cfg["namespace"], labels),
        "spec": {
            "replicas": 2,
            "revisionHistoryLimit": 3,
            "selector": {"matchLabels": {LABEL_APP: CACHE_NAME}},
            "strategy": {"type": "RollingUpdate",
                         "rollingUpdate": {"maxUnavailable": 1, "maxSurge": 1}},
            "template": {
                "metadata": {"labels": dict(labels),
                             "annotations": {ANNOTATION_CONFIG_CHECKSUM: digest}},
                "spec": {
                    "serviceAccountName": CACHE_NAME,
                    "automountServiceAccountToken": True,
                    "enableServiceLinks": False,
                    "nodeSelector": dict(NODE_SELECTOR),
                    "securityContext": dict(POD_SECURITY_CONTEXT),
                    # Hard, not preferred: two replicas on one node would make the cache fail
                    # together with that node, which is the only failure HA is here to cover.
                    "affinity": {"podAntiAffinity": {
                        "requiredDuringSchedulingIgnoredDuringExecution": [{
                            "labelSelector": {"matchLabels": {LABEL_APP: CACHE_NAME}},
                            "topologyKey": "kubernetes.io/hostname"}]}},
                    "containers": [{
                        "name": "cache",
                        "image": cfg["image"],
                        "imagePullPolicy": "IfNotPresent",
                        "args": ["serve", "--config", CONFIG_PATH,
                                 "--port", str(CACHE_PORT)],
                        "ports": [{"name": "metrics", "containerPort": CACHE_PORT,
                                   "protocol": "TCP"}],
                        "livenessProbe": {"httpGet": {"path": "/healthz", "port": CACHE_PORT},
                                          "initialDelaySeconds": 10, "periodSeconds": 20,
                                          "timeoutSeconds": 5, "failureThreshold": 3},
                        "readinessProbe": {"httpGet": {"path": "/readyz", "port": CACHE_PORT},
                                           "initialDelaySeconds": 5, "periodSeconds": 10,
                                           "timeoutSeconds": 5, "failureThreshold": 3},
                        "resources": {"requests": dict(REQUESTS), "limits": dict(LIMITS)},
                        "securityContext": dict(CONTAINER_SECURITY_CONTEXT),
                        "volumeMounts": _mounts(False)}],
                    "volumes": _volumes(None, CACHE_NAME + "-config")}}}}


def cache_role(cfg: dict) -> dict:
    """Read-only, name-by-name. The cache never writes state and never sees a credential.

    Bound Deployments and retirement markers are readable too: the cache re-checks them before
    exposing a cached series, so a retired or replaced exporter disappears from /metrics at once
    instead of lingering for the freshness window.
    """
    markers = []
    for t in cfg["targets"]:
        name = marker_name(cfg["namespace"], t["exporter_deployment"])
        if name not in markers:
            markers.append(name)
    deployments = []
    for t in cfg["targets"]:
        if t["exporter_deployment"] not in deployments:
            deployments.append(t["exporter_deployment"])
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
            "metadata": _meta(CACHE_NAME, cfg["namespace"], _labels(CACHE_NAME)),
            "rules": [{"apiGroups": [""], "resources": ["configmaps"],
                       "resourceNames": [state_name(t) for t in cfg["targets"]] + markers,
                       "verbs": ["get"]},
                      {"apiGroups": ["apps"], "resources": ["deployments"],
                       "resourceNames": deployments, "verbs": ["get"]}]}


def cache_service(cfg: dict) -> dict:
    return {"apiVersion": "v1", "kind": "Service",
            "metadata": _meta(CACHE_NAME, cfg["namespace"], _labels(CACHE_NAME)),
            "spec": {"type": "ClusterIP",
                     "selector": {LABEL_APP: CACHE_NAME},
                     "ports": [{"name": "metrics", "port": CACHE_PORT,
                                "targetPort": CACHE_PORT, "protocol": "TCP"}]}}


def cache_pdb(cfg: dict) -> dict:
    return {"apiVersion": "policy/v1", "kind": "PodDisruptionBudget",
            "metadata": _meta(CACHE_NAME, cfg["namespace"], _labels(CACHE_NAME)),
            "spec": {"minAvailable": 1,
                     "selector": {"matchLabels": {LABEL_APP: CACHE_NAME}}}}


def render(cfg: dict) -> list:
    """All objects for the daily collection deployment, in apply order (RBAC before workloads).

    Disabled configuration renders nothing and does not stop an existing installation.
    Stopping installed schedules requires the explicit suspend command.
    """
    if not cfg.get("enabled"):
        return []
    for target in cfg["targets"]:
        require_bound(target)
    namespace = cfg["namespace"]
    objects = []
    for target in cfg["targets"]:
        name = resource_id(target)
        labels = _labels(name, target["id"])
        objects.extend([
            state_config_map(cfg, target),
            _config_map(config_name(target), namespace, labels,
                        config_document(cfg, [target])),
            service_account(name, namespace, labels),
            target_role(cfg, target),
            role_binding(name, namespace, labels, name, name),
            cron_job(cfg, target)])
    cache_labels = _labels(CACHE_NAME)
    objects.extend([
        _config_map(CACHE_NAME + "-config", namespace, cache_labels,
                    config_document(cfg, cfg["targets"])),
        service_account(CACHE_NAME, namespace, cache_labels),
        cache_role(cfg),
        role_binding(CACHE_NAME, namespace, cache_labels, CACHE_NAME, CACHE_NAME),
        cache_deployment(cfg),
        cache_service(cfg),
        cache_pdb(cfg)])
    return objects


def scrape_config(cfg: dict) -> list:
    """Per-Pod cache scrape. Frequency is independent of DB queries (once daily)."""
    if not cfg.get("enabled"):
        return []
    return [{"job_name": CACHE_NAME, "scrape_interval": "30s", "scrape_timeout": "5s",
             "kubernetes_sd_configs": [{"role": "endpoints", "namespaces": {"names": [cfg["namespace"]]}}],
             "relabel_configs": [
                 {"source_labels": ["__meta_kubernetes_service_label_managed_by"], "regex": OWNER, "action": "keep"},
                 {"source_labels": ["__meta_kubernetes_service_label_app"], "regex": CACHE_NAME, "action": "keep"},
                 {"source_labels": ["__meta_kubernetes_endpoint_port_name"], "regex": "metrics", "action": "keep"},
                 {"source_labels": ["__meta_kubernetes_endpoint_ready"], "regex": "true", "action": "keep"},
                 {"source_labels": ["__meta_kubernetes_pod_name"], "target_label": "pod"},
                 {"source_labels": ["__meta_kubernetes_namespace"], "target_label": "namespace"},
                 {"source_labels": ["__meta_kubernetes_pod_name"], "target_label": "instance"}],
             "honor_labels": True}]
