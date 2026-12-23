"""Live-state snapshot: the only input that lets a plan prove ownership or delete anything.

``build`` is pure and takes already-fetched Kubernetes objects, so tests and the console can
construct a snapshot without touching a cluster. ``discover`` performs read-only reads through an
explicitly injected client (``dbops_retirement.kube.KubectlClient`` or anything with the same
read methods); it is never called at import time and no client is constructed here.
"""
from __future__ import annotations

from .errors import ManualTargetError, REASON_INVALID_INPUT

KINDS = ("deployments", "services", "poddisruptionbudgets", "configmaps", "secrets")


def build(*, namespace: str, objects=None, workloads=None, complete: bool = True,
          reserved_db_instances=None, recorded_deployment_uid: str = "", errors=None,
          markers_read: bool = False) -> dict:
    """Assemble a snapshot from objects already read.

    ``objects`` entries are plain Kubernetes objects with an extra ``kind_plural`` key, which is
    how the planner knows what it is looking at without guessing from the name.

    ``markers_read`` must be set only when retirement markers were actually listed. It defaults to
    False so a caller that never looked cannot be mistaken for one that looked and found nothing.
    """
    rows = []
    for obj in (objects or []):
        if not isinstance(obj, dict):
            raise ManualTargetError(REASON_INVALID_INPUT, "a snapshot object must be a mapping")
        kind = str(obj.get("kind_plural") or "")
        if kind not in KINDS:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "snapshot object kind_plural %r is not one of %s"
                                    % (kind, ", ".join(KINDS)))
        rows.append(obj)
    return {"namespace": str(namespace), "objects": rows, "markers_read": bool(markers_read),
            "workloads": list(workloads or []), "complete": bool(complete),
            "reserved_db_instances": sorted(set(str(name) for name
                                                in (reserved_db_instances or []))),
            "recorded_deployment_uid": str(recorded_deployment_uid or ""),
            "errors": list(errors or [])}


def discover(client, *, namespace: str) -> dict:
    """Read-only discovery through an injected client. Never constructs one.

    Every read failure degrades ``complete`` to False instead of being mistaken for absence, which
    is what makes 'this resource is exclusively ours' refusable rather than assumed.
    """
    if client is None:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "snapshot discovery needs an explicitly injected read-only "
                                "client; none is created by default")
    from dbops_retirement.errors import ApiError
    objects = []
    errors = []
    complete = True
    readers = (("deployments", lambda: client.list_deployments(namespace)),
               ("services", lambda: client.list_services(namespace)),
               ("poddisruptionbudgets", lambda: client.list_pod_disruption_budgets(namespace)))
    for kind, reader in readers:
        try:
            for item in reader():
                objects.append(dict(item, kind_plural=kind))
        except ApiError as error:
            complete = False
            errors.append("%s: %s" % (kind, error.detail or error.code))
    # Retirement markers are read as part of discovery: a registration must be able to see that
    # the id it is about to reuse is still marked retiring. ``markers_read`` is false unless this
    # read actually succeeded, so 'no marker' is never inferred from a failed or missing read.
    markers_read = False
    if hasattr(client, "list_markers"):
        try:
            for item in client.list_markers(namespace):
                objects.append(dict(item, kind_plural="configmaps"))
            markers_read = True
        except ApiError as error:
            complete = False
            errors.append("markers: %s" % (error.detail or error.code))
    else:
        errors.append("markers: the injected client cannot list retirement markers")
    workloads = {"items": [], "complete": True, "errors": []}
    try:
        workloads = client.list_workloads(namespace)
    except ApiError as error:
        complete = False
        errors.append("workloads: %s" % (error.detail or error.code))
    if not workloads.get("complete", True):
        complete = False
        errors.extend(workloads.get("errors") or [])
    reserved = []
    for obj in objects:
        if obj["kind_plural"] != "services":
            continue
        value = ((obj.get("metadata") or {}).get("labels") or {}).get("db-instance")
        if value:
            reserved.append(str(value))
    return build(namespace=namespace, objects=objects, workloads=workloads.get("items") or [],
                 complete=complete, reserved_db_instances=reserved, errors=errors,
                 markers_read=markers_read)
