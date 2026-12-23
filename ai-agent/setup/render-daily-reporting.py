#!/usr/bin/env python3
"""Render (never apply) the grouped daily reporting runner manifests.

Offline: reads daily-reporting.yaml and ai-daily.yaml, validates them with the runtime validator
and prints multi-document YAML (ServiceAccount, PVC, ConfigMap, Deployment). It makes no AWS or
cluster call; applying the output is a separate, explicitly approved ``kubectl apply -f``.

Safety: one replica, Recreate, one RWO state volume (the runner owns a SQLite outbox), a
digest-pinned image, the legacy per-server runner must be proven disabled, and an enabled:false
configuration is refused unless --allow-disabled. installer/deploy.sh always passes it: the pod then
waits without any AWS client, re-reads the ConfigMap every POLL_SECONDS, keeps /state/heartbeat
fresh (readiness) and writes the reason to /state/runner-status.json until the central console
publishes an enabled configuration.
"""
import argparse
import hashlib
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from daily import reporting_config as rc  # noqa: E402

NAME = "ai-daily-reporting"
LABELS = {"app": NAME, "component": "daily-reporting", "app.kubernetes.io/part-of": "db-monitoring"}
K8S_NAME = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,200}@sha256:[0-9a-f]{64}")
ROLE = re.compile(r"arn:aws:iam::\d{12}:role/[A-Za-z0-9+=,.@_/-]{1,256}")


class RenderError(ValueError):
    pass


def render(args):
    config_dir = Path(args.config_dir)
    reporting_text = (config_dir / rc.CONFIG_FILENAME).read_text(encoding="utf-8")
    legacy_path = config_dir / "ai-daily.yaml"
    if not legacy_path.is_file():
        raise RenderError("ai-daily.yaml not found: the runner needs proof that the legacy daily runner is disabled")
    legacy_text = legacy_path.read_text(encoding="utf-8")
    legacy = rc.parse_yaml(legacy_text)
    if not isinstance(legacy, dict) or legacy.get("enabled") is not False:
        raise RenderError("ai-daily.yaml must have enabled: false")
    cfg = rc.validate(rc.parse_yaml(reporting_text))
    if not cfg["enabled"] and not args.allow_disabled:
        raise RenderError("daily-reporting.yaml is disabled; enable it through the console first (or --allow-disabled)")
    if not K8S_NAME.fullmatch(args.namespace) or not K8S_NAME.fullmatch(args.storage_class):
        raise RenderError("invalid namespace or storage class name")
    if not IMAGE.fullmatch(args.image):
        raise RenderError("image must be digest pinned (repo@sha256:...)")
    if not ROLE.fullmatch(args.role_arn):
        raise RenderError("role arn must be an IAM role ARN")
    topics = {g["topic_arn"].split(":")[3] for g in cfg["recipient_groups"] if g["enabled"] and g["topic_arn"]}
    region = args.region or (sorted(topics)[0] if topics else None)
    if not region or (topics and topics != {region}):
        raise RenderError("a single AWS region is required and must match every active topic")
    digest = hashlib.sha256((reporting_text + "\0" + legacy_text).encode()).hexdigest()[:16]
    meta = lambda kind, extra=None: {"name": NAME, "namespace": args.namespace, "labels": dict(LABELS), **(extra or {})}
    objects = [
        {"apiVersion": "v1", "kind": "ServiceAccount",
         "metadata": meta("sa", {"annotations": {"eks.amazonaws.com/role-arn": args.role_arn}})},
        {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
         "metadata": meta("pvc", {"name": NAME + "-state", "annotations": {
             "helm.sh/resource-policy": "keep", "dbops.aws/delete-policy": "never-auto-delete"}}),
         "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": args.storage_class,
                  "resources": {"requests": {"storage": args.state_size}}}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta("cm", {"name": NAME + "-config"}),
         "data": {rc.CONFIG_FILENAME: reporting_text, "ai-daily.yaml": legacy_text}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta("dep"),
         "spec": {"replicas": 1, "revisionHistoryLimit": 3, "strategy": {"type": "Recreate"},
                  "selector": {"matchLabels": {"app": NAME}},
                  "template": {"metadata": {"labels": dict(LABELS), "annotations": {
                      "prometheus.io/scrape": "false", "dbops.aws/config-hash": digest}},
                      "spec": {
                          "serviceAccountName": NAME, "automountServiceAccountToken": True,
                          "terminationGracePeriodSeconds": 120,
                          "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001,
                                              "fsGroup": 10001, "fsGroupChangePolicy": "OnRootMismatch",
                                              "seccompProfile": {"type": "RuntimeDefault"}},
                          "containers": [{
                              "name": "reporting", "image": args.image, "imagePullPolicy": "IfNotPresent",
                              "command": ["python3", "-m", "daily.reporting_service"],
                              "args": ["run", "--config", "/config", "--state", "/state"],
                              "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                  "privileged": False, "capabilities": {"drop": ["ALL"]}},
                              "env": [{"name": "AWS_REGION", "value": region},
                                      {"name": "AWS_DEFAULT_REGION", "value": region}],
                              "volumeMounts": [{"name": "config", "mountPath": "/config", "readOnly": True},
                                               {"name": "state", "mountPath": "/state"},
                                               {"name": "tmp", "mountPath": "/tmp"}],
                              "resources": {"requests": {"cpu": "100m", "memory": "256Mi"},
                                            "limits": {"cpu": "1", "memory": "1Gi"}},
                              "readinessProbe": {"exec": {"command": ["python3", "-c", (
                                  "import os,sys,time\n"
                                  "try:\n age=time.time()-float(open('/state/heartbeat').read().strip())\n"
                                  "except (OSError,ValueError):\n sys.exit(1)\n"
                                  "sys.exit(0 if 0<=age<600 else 1)")]},
                                  "initialDelaySeconds": 20, "periodSeconds": 60, "timeoutSeconds": 10,
                                  "failureThreshold": 3}}],
                          "volumes": [{"name": "config", "configMap": {"name": NAME + "-config"}},
                                      {"name": "state", "persistentVolumeClaim": {"claimName": NAME + "-state"}},
                                      {"name": "tmp", "emptyDir": {"sizeLimit": "256Mi"}}]}}}},
    ]
    if getattr(args, "without_configmap", False):
        # The installer keeps a ConfigMap the central console has already published.
        objects = [o for o in objects if o["kind"] != "ConfigMap"]
    if getattr(args, "without_pvc", False):
        # The installer never re-applies an existing state volume: its data, class and size stay as they are.
        objects = [o for o in objects if o["kind"] != "PersistentVolumeClaim"]
    return objects


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config-dir", default=str(ROOT / "config"))
    parser.add_argument("--image", required=True)
    parser.add_argument("--role-arn", required=True)
    parser.add_argument("--namespace", default="db-monitoring")
    parser.add_argument("--storage-class", default="gp3")
    parser.add_argument("--state-size", default="1Gi")
    parser.add_argument("--region")
    parser.add_argument("--allow-disabled", action="store_true")
    parser.add_argument("--without-configmap", action="store_true",
                        help="leave the existing ConfigMap untouched (installer redeploy)")
    parser.add_argument("--without-pvc", action="store_true",
                        help="leave the existing state PersistentVolumeClaim untouched (installer redeploy)")
    args = parser.parse_args(argv)
    try:
        objects = render(args)
    except (RenderError, ValueError, OSError) as exc:
        print("render refused: " + str(exc)[:300], file=sys.stderr)
        return 2
    print(yaml.safe_dump_all(objects, sort_keys=False, allow_unicode=True), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
