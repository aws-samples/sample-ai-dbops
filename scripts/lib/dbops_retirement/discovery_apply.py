"""Serialize discovery apply against retirement using the same Deployment lease.

Input is the discovery script's rendered manifest, never echoed into errors/logs.
An unconfigured default (retirement disabled) keeps ordinary discovery working.
When retirement is enabled or coordination is supplied, no lock bypass is allowed.
"""
from __future__ import annotations

import sys
import uuid

from . import config, identity
from .errors import RetirementError
from .kube import KubectlClient, default_runner
from .locks import DeploymentLease, deployment_lock_key

APPLY_TIMEOUT = 60
LEASE_MARGIN = 120


def apply_manifest(deployment, manifest, *, settings=None, kube=None, lease=None, runner=None):
    settings = settings or config.load()
    if not identity.DNS1123_SUBDOMAIN.fullmatch(deployment or ""):
        raise RetirementError("identity_unresolved", "invalid Deployment name")
    if not manifest.strip() or len(manifest.encode("utf8")) > 2_000_000:
        raise RetirementError("api_error", "empty or oversized discovery manifest")
    kube = kube or KubectlClient()
    runner = runner or default_runner
    coordinated = bool(settings.enabled or settings.coordination or settings.state_table or settings.lease_region)
    lock = deployment_lock_key(settings.namespace, deployment)
    owner = "discovery-" + uuid.uuid4().hex
    acquired = False
    try:
        if coordinated:
            config.require_write_coordination(settings)
            lease = lease or DeploymentLease(settings.state_table, settings.lease_region)
            lease.acquire(lock, owner=owner, target_key=settings.namespace + "/" + deployment,
                          ttl_seconds=max(settings.lease_seconds, 300), action="discovery_apply")
            acquired = True
        # Existence alone is sufficient to block; malformed tombstones cannot reactivate targets.
        marker = kube.get("configmaps", identity.marker_name(settings.namespace, deployment), settings.namespace)
        if marker is not None:
            raise RetirementError("protected_resource", "retirement marker blocks discovery apply")
        if acquired:
            lease.verify(lock, owner=owner, margin_seconds=LEASE_MARGIN)
        rc, out, err = runner(["kubectl", "apply", "-n", settings.namespace, "-f", "-"],
                              stdin=manifest, timeout=APPLY_TIMEOUT)
        if rc != 0:
            # kubectl error bodies can contain Secret content. Never echo either output stream.
            raise RetirementError("api_error", "guarded discovery apply failed (output suppressed)")
        return {"status": "applied", "deployment": deployment, "coordinated": coordinated}
    finally:
        if acquired:
            lease.release(lock, owner=owner)


def main(argv=None):
    import argparse
    import json
    from .errors import exit_code
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", required=True)
    args = parser.parse_args(argv)
    try:
        result = apply_manifest(args.deployment, sys.stdin.read(2_000_001))
        print(json.dumps(result))
        return 0
    except RetirementError as exc:
        print(json.dumps({"status": "blocked", "code": exc.code, "detail": exc.detail}), file=sys.stderr)
        return exit_code(exc.code)
