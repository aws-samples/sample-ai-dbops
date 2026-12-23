"""Validation and planning. Pure: no kubectl, no AWS, no database, no file writes.

A plan is a serializable dict. ``file_plans`` entries are ``{path, before_text, after_text}``
with repo-relative POSIX paths, so the console can diff and store a change without anything being
written yet. ``resources`` entries describe exactly which Kubernetes objects an explicit apply
would create or delete, with the UID/resourceVersion preconditions that deletion requires.

Removal reuses the existing retirement primitives (same marker name hash, same marker document
schema, same UID precondition contract, same shared lease) instead of inventing a second
destructive path. Secrets, engine-wide collector ConfigMaps and the source database are never
deleted.
"""
from __future__ import annotations

import datetime

from . import engines, registry, render
from .errors import (ManualTargetError, REASON_DUPLICATE, REASON_INVALID_INPUT,
                     REASON_LIVE_STATE_UNVERIFIED, REASON_MARKER_PRESENT,
                     REASON_OWNERSHIP_UNPROVEN, REASON_PROTECTED_RESOURCE,
                     REASON_REPLACEMENT_PRESENT, REASON_SHARED_RESOURCE, REASON_TARGET_ABSENT,
                     REASON_TLS_UNPROVEN, REASON_UID_MISMATCH)

SEVERITY_OK = "ok"
SEVERITY_WARN = "warning"
SEVERITY_BLOCK = "blocking"

DELETE_KINDS = ("deployments", "services", "poddisruptionbudgets")

# A file plan says what to do with the file, so a store never has to infer deletion from an empty
# after_text. after_text stays a valid document in both cases.
FILE_WRITE = "write"
FILE_DELETE = "delete"

# How the fragment reaches Prometheus. Wiring it is a one-line change in a file this module does
# not own, so it is reported, never performed.
SCRAPE_WIRING_NOTE = (
    "The rendered job fragment is a real file, but nothing scrapes a manual exporter until it is "
    "appended to the Prometheus additional scrape configs. That is a one-line change in "
    "the deploy script (update_prometheus_scrape_config), outside this module's "
    "ownership: coordinate it with the owner of that script. Until then a manual target is "
    "deployed but NOT collected, and this plan says so instead of implying collection.")

DAILY_EXCLUSION_NOTE = (
    "The daily collection path (scripts/lib/dbops_daily check_target) does not recognise "
    "managed-by=dbops-manual, so manual targets are excluded from daily snapshots. That gap is "
    "documented, not silently covered.")

CUSTOM_TIER_NOTE = (
    "A manual registration renders the BASE exporter only: no sql_exporter sidecar (MySQL, SQL "
    "Server) and no PostgreSQL extend-queries ConfigMap mount. The custom metric tiers that "
    "monitoring-grade names elsewhere (realtime/standard/deep) are therefore NOT collected for a "
    "manual target, whatever grade is recorded. The grade is stored and published as a label for "
    "consistency and future use; it does not wire a tier today. Asking for a custom tier is "
    "refused outright rather than accepted and silently not delivered.")

AWS_IDENTITY_NOTE = (
    "A self-managed instance is not an AWS resource, so a manual target publishes no account_id "
    "or region label; the scrape job keeps the relabel rules as optional no-ops. Any dashboard, "
    "recording rule or action that groups strictly by account_id/region will not show a manual "
    "target until those labels are provided by other means.")

TLS_CA_NOTE = (
    "Verifying a server certificate needs the CA to be trusted inside the exporter container. "
    "These manifests mount no extra CA bundle: a verify mode works only when the server "
    "certificate chains to a CA already in the image's trust store (and the host in the "
    "connection string matches the certificate for verify-full / VERIFY_IDENTITY / tcps). A "
    "private CA therefore requires a CA bundle mount that this version does not render, which is "
    "a stated limitation, not an assumed success.")

RETIREMENT_EXCLUSION_NOTE = (
    "Automatic AWS retirement intentionally refuses manual objects (dbops_retirement.target."
    "resolve -> manual_target), so a manual target is never garbage-collected by the discovery "
    "sweep. Removal happens only through this explicit plan.")


def _identity():
    from dbops_retirement import identity
    return identity


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check(checks: list, name: str, ok: bool, detail: str, severity: str = SEVERITY_BLOCK) -> bool:
    checks.append({"name": name, "ok": bool(ok), "detail": detail,
                   "severity": SEVERITY_OK if ok else severity})
    return bool(ok)


def _file_plan(path: str, before_text, after_text: str, *, action: str = FILE_WRITE) -> dict:
    return {"path": path, "before_text": before_text, "after_text": after_text, "action": action}


def _retirement_marker_state(snapshot: dict, *, namespace: str, deployment: str) -> dict:
    """Is a retirement marker standing in the way of registering this id again?

    The marker name is a deterministic hash of namespace/deployment, so re-registering a removed
    id lands on the SAME marker. Registering on top of a ``retiring`` marker would resurrect an
    object the retirement engine still believes is going away, and a ``retired`` marker would be
    silently contradicted. Both are refused here; the operator deletes the marker deliberately
    (the retirement engine's own clearing path) and re-plans.
    """
    from dbops_retirement import identity, marker as retire_marker
    from dbops_retirement.errors import RetirementError
    name = identity.marker_name(namespace, deployment)
    if not snapshot:
        return {"status": "no_snapshot", "name": name,
                "detail": "no snapshot was supplied, so marker presence was not read"}
    if not snapshot.get("markers_read", False):
        return {"status": "unknown", "name": name,
                "detail": "the snapshot did not read retirement markers, so whether %s still "
                          "exists for %s/%s is unknown; registering on top of a retiring marker "
                          "would resurrect an object the retirement engine is removing"
                          % (name, namespace, deployment)}
    live = _find(snapshot, "configmaps", name)
    if live is None:
        return {"status": "absent", "name": name,
                "detail": "no retirement marker %s exists for %s/%s, so this id is free to "
                          "register again" % (name, namespace, deployment)}
    try:
        parsed = retire_marker.parse(live)
        state = parsed.get("state") or parsed.get("data", {}).get("state") or "unparsed"
    except RetirementError as exc:
        state = "unparsable (%s)" % (exc.detail or exc.code)
    return {"status": "present", "name": name, "state": state,
            "detail": "retirement marker %s exists for %s/%s in state %r; the marker name is a "
                      "hash of namespace/deployment, so re-registering this id reuses it. Clear "
                      "the marker through the retirement path first, then re-plan."
                      % (name, namespace, deployment, state)}


def _meta(obj: dict) -> dict:
    return (obj.get("metadata") or {})


def _labels(obj: dict) -> dict:
    return (_meta(obj).get("labels") or {})


# ---------------------------------------------------------------- validation
def validate_target(repo, target, *, existing=None, snapshot=None, namespace=None) -> dict:
    """Normalize and check one target. Raises ValueError for input that cannot be a target."""
    normalized = registry.normalize(target, repo=repo)
    namespace = registry.namespace_for(repo, namespace or normalized.get("namespace"))
    normalized["namespace"] = namespace
    spec = engines.spec(normalized["engine"])
    resource_names = render.names(normalized)
    checks = []
    refusals = []

    tls = engines.tls_assessment(normalized["engine"], normalized["tls"]["mode"])
    tls["insecure_ack"] = normalized["tls"]["insecure_ack"]
    if tls["proven_server_verified"]:
        _check(checks, "tls_verified", True,
               "the exporter argument this tool renders enforces %s, so encryption and server "
               "certificate verification are proven here" % tls["mode"])
    else:
        # The acknowledgement is the only thing that turns this from a refusal into a recorded,
        # accepted risk; without it the plan stays blocking.
        acknowledged = bool(normalized["tls"]["insecure_ack"])
        _check(checks, "tls_verified", False,
               "TLS is NOT proven: mode %s is enforced by %s and this tool cannot read it. %s"
               % (tls["mode"], tls["enforced_by"], tls["detail"]),
               SEVERITY_WARN if acknowledged else SEVERITY_BLOCK)
        if acknowledged:
            _check(checks, "tls_risk_accepted", True,
                   "the operator accepted the unproven TLS state in writing: %s. This is an "
                   "accepted risk, not a TLS guarantee, and live verification is still required"
                   % normalized["tls"]["insecure_ack"], SEVERITY_WARN)
        else:
            refusals.append({"reason": REASON_TLS_UNPROVEN,
                             "message": "TLS for engine %r in mode %r is enforced by %s, which "
                                        "this tool cannot verify. Supply a live verification, or "
                                        "record tls.insecure_ack with the reason you accept an "
                                        "unverified transport."
                                        % (normalized["engine"], tls["mode"], tls["enforced_by"])})

    if normalized["secret"].get("name"):
        protected = _identity().protected_reason(normalized["secret"]["name"])
        _check(checks, "secret_reference_only", not protected,
               ("the Secret %r is referenced, never created, read or deleted by this tool"
                % normalized["secret"]["name"]) if not protected else
               ("Secret %r is a protected shared object (%s) and must not be bound to a manual "
                "target" % (normalized["secret"]["name"], protected)))
        if protected:
            refusals.append({"reason": REASON_PROTECTED_RESOURCE,
                             "message": "secret.name %r is protected: %s"
                                        % (normalized["secret"]["name"], protected)})
    elif spec.get("secret_optional"):
        ok = bool(normalized["secret"].get("absent_ack"))
        _check(checks, "secret_absent_acknowledged", ok,
               "no Secret is referenced; the instance must have no AUTH and the operator "
               "acknowledged it" if ok else
               "engine %r without a Secret reference needs secret.absent_ack explaining that the "
               "instance has no AUTH" % normalized["engine"])
        if not ok:
            refusals.append({"reason": REASON_INVALID_INPUT,
                             "message": "secret.absent_ack is required when no Secret is "
                                        "referenced"})

    for name in sorted(set(resource_names.values())):
        protected = _identity().protected_reason(name)
        if protected:
            refusals.append({"reason": REASON_PROTECTED_RESOURCE,
                             "message": "the rendered name %r collides with a protected shared "
                                        "resource (%s); choose another target id"
                                        % (name, protected)})
    _check(checks, "names_not_protected",
           not any(item["reason"] == REASON_PROTECTED_RESOURCE for item in refusals),
           "rendered names %s do not collide with any protected shared resource"
           % ", ".join(sorted(set(resource_names.values()))))

    others = [item for item in (existing or []) if item.get("id") != normalized["id"]]
    duplicate_endpoint = next(
        (item for item in others
         if item.get("engine") == normalized["engine"]
         and str(item.get("host", "")).lower() == normalized["host"].lower()
         and int(item.get("port", 0)) == normalized["port"]), None)
    _check(checks, "endpoint_unique", duplicate_endpoint is None,
           ("no other registry entry collects %s:%d" % (normalized["host"], normalized["port"]))
           if duplicate_endpoint is None else
           ("target %r already collects %s:%d for engine %r"
            % (duplicate_endpoint["id"], normalized["host"], normalized["port"],
               normalized["engine"])))
    if duplicate_endpoint is not None:
        refusals.append({"reason": REASON_DUPLICATE,
                         "message": "endpoint %s:%d is already registered as %r"
                                    % (normalized["host"], normalized["port"],
                                       duplicate_endpoint["id"])})

    snapshot = snapshot or {}
    reserved = set(str(name) for name in (snapshot.get("reserved_db_instances") or []))
    # Our own Service carries db-instance=<id>, so re-registering a target we already own must
    # read as an update, not as a collision with somebody else's time series.
    live_service = _find(snapshot, "services", resource_names["service"]) if snapshot else None
    ours = live_service is not None and not _ownership_failure(
        live_service, target_id=normalized["id"], deployment=resource_names["deployment"])
    unique = normalized["id"] not in reserved or ours
    _check(checks, "db_instance_unique", unique,
           ("db-instance=%s is already in use by the exporter this registration owns, so this is "
            "an update of our own target" % normalized["id"]) if ours else
           ("db-instance=%s is not already used by a discovered or static target"
            % normalized["id"]) if unique else
           ("db-instance=%s is already in use; two targets sharing it would merge into one time "
            "series" % normalized["id"]))
    if not unique:
        refusals.append({"reason": REASON_DUPLICATE,
                         "message": "db-instance %r is already used by another collected target"
                                    % normalized["id"]})

    return {"target": normalized, "namespace": namespace, "names": resource_names,
            "checks": checks, "refusals": refusals, "tls": tls, "valid": not refusals}


# ---------------------------------------------------------------- snapshot reading
def _find(snapshot: dict, kind: str, name: str):
    for obj in (snapshot.get("objects") or []):
        if str(obj.get("kind_plural") or "") == kind and str(_meta(obj).get("name") or "") == name:
            return obj
    return None


def _ownership_failure(obj: dict, *, target_id: str, deployment: str) -> str:
    ident = _identity()
    labels = _labels(obj)
    if labels.get(ident.LABEL_MANAGED_BY) != render.MANAGED_BY:
        return "managed-by=%r is not %r" % (labels.get(ident.LABEL_MANAGED_BY), render.MANAGED_BY)
    if labels.get(ident.LABEL_SOURCE) != render.SOURCE:
        return "dbops-source=%r is not %r" % (labels.get(ident.LABEL_SOURCE), render.SOURCE)
    if labels.get(ident.LABEL_TARGET_ID) != target_id:
        return "dbops-target-id=%r is not %r" % (labels.get(ident.LABEL_TARGET_ID), target_id)
    if labels.get(ident.LABEL_DEPLOYMENT_BINDING) != deployment:
        return ("dbops-deployment=%r binds this object to a different exporter than %r"
                % (labels.get(ident.LABEL_DEPLOYMENT_BINDING), deployment))
    return ""


# ---------------------------------------------------------------- register
def plan_register(repo, target, *, reason="", snapshot=None, registry_file=None) -> dict:
    """Plan a registration. Writes nothing and calls nothing."""
    loaded = registry.load(repo, registry_file)
    validated = validate_target(repo, target, existing=loaded["targets"], snapshot=snapshot)
    normalized = validated["target"]
    namespace = validated["namespace"]
    checks = list(validated["checks"])
    refusals = list(validated["refusals"])
    snapshot = snapshot or {}

    previous = next((item for item in loaded["targets"] if item["id"] == normalized["id"]), None)
    mode = "update" if previous is not None else "create"
    _check(checks, "registry_entry_is_new", previous is None,
           "target %r is not in %s yet" % (normalized["id"], loaded["relpath"])
           if previous is None else
           "target %r already exists in %s and this plan REPLACES that entry; review the diff "
           "before approving" % (normalized["id"], loaded["relpath"]),
           SEVERITY_WARN)
    file_plans = [_file_plan(loaded["relpath"], loaded["text"],
                             registry.upsert_text(loaded, normalized))]
    resources = []
    for kind, manifest in render.manifests(normalized, namespace=namespace):
        name = manifest["metadata"]["name"]
        path = render.manifest_relpath(normalized, kind)
        file_plans.append(_file_plan(path, registry.read_text(registry.repo_root(repo) / path),
                                     render.to_yaml(manifest)))
        live = _find(snapshot, kind, name)
        entry = {"kind": kind, "name": name, "action": "apply", "uid": "", "resource_version": "",
                 "outcome": "planned", "detail": "rendered by this registration"}
        if live is not None:
            failure = _ownership_failure(live, target_id=normalized["id"],
                                         deployment=validated["names"]["deployment"])
            entry["uid"] = str(_meta(live).get("uid") or "")
            entry["resource_version"] = str(_meta(live).get("resourceVersion") or "")
            if failure:
                entry.update(action="preserve", outcome="preserved",
                             detail="a live %s/%s is not ours: %s" % (kind, name, failure))
                refusals.append({"reason": REASON_OWNERSHIP_UNPROVEN,
                                 "message": "%s/%s already exists and is not owned by this "
                                            "registration (%s); refusing to overwrite it"
                                            % (kind, name, failure)})
            else:
                entry["detail"] = "replaces the live object we already own"
        resources.append(entry)

    variant = registry.variant(repo)
    fragment = render.scrape_fragment(normalized["engine"], namespace=namespace, variant=variant)
    scrape_path = render.scrape_relpath(normalized["engine"])
    file_plans.append(_file_plan(scrape_path,
                                 registry.read_text(registry.repo_root(repo) / scrape_path),
                                 fragment))

    _check(checks, "exporter_ha", True,
           "2 replicas, required pod anti-affinity on %s and a PodDisruptionBudget with "
           "minAvailable=1" % normalized["topology_key"])
    _check(checks, "scrape_label_contract", True,
           "the rendered job sets %s, so existing recording rules, alerts and dashboards treat a "
           "manual target like any other" % ", ".join(render.SCRAPE_LABEL_CONTRACT))
    wiring = registry.scrape_wiring_evidence(repo, render.scrape_job_name(normalized["engine"]),
                                             fragment_relpath=scrape_path, fragment_pending=True)
    _check(checks, "scrape_wired", wiring["wired"],
           "%s %s" % (wiring["detail"], "" if wiring["wired"] else SCRAPE_WIRING_NOTE),
           SEVERITY_WARN)
    _check(checks, "scrape_grade_policy", True,
           "%s; the job keeps grades %s and refuses an object whose monitoring-grade label is "
           "something else" % (render.SCRAPE_GRADE_POLICY, "/".join(render.SCRAPE_GRADE_KEEP)))
    _check(checks, "probe_does_not_query", True, engines.PROBE_POLICY)
    _check(checks, "custom_tier_limitation_declared", True, CUSTOM_TIER_NOTE)
    _check(checks, "aws_identity_labels_absent", True, AWS_IDENTITY_NOTE)
    _check(checks, "tls_ca_trust_prerequisite", True, TLS_CA_NOTE)
    marker_state = _retirement_marker_state(snapshot, namespace=namespace,
                                            deployment=validated["names"]["deployment"])
    if snapshot:
        if marker_state["status"] == "present":
            _check(checks, "no_retirement_marker", False, marker_state["detail"], SEVERITY_BLOCK)
            refusals.append({"reason": REASON_MARKER_PRESENT, "message": marker_state["detail"]})
        elif marker_state["status"] == "unknown":
            _check(checks, "no_retirement_marker", False, marker_state["detail"], SEVERITY_BLOCK)
            refusals.append({"reason": REASON_LIVE_STATE_UNVERIFIED,
                             "message": marker_state["detail"]})
        else:
            _check(checks, "no_retirement_marker", True, marker_state["detail"])
    clean = _no_credentials(file_plans)
    _check(checks, "no_credential_rendered", clean,
           "no rendered file contains a credential value; credentials reach the exporter only "
           "through references to the operator's Secret")
    if not clean:
        refusals.append({"reason": REASON_INVALID_INPUT,
                         "message": "a rendered artifact would contain a credential-looking value"})
    if not snapshot:
        _check(checks, "live_state_verified", False,
               "no live snapshot was supplied, so ownership of any pre-existing object could not "
               "be read back; an apply must discover the snapshot first", SEVERITY_WARN)

    plan = _plan("register", repo, normalized, namespace, validated, checks, refusals, file_plans,
                 resources, fragment, scrape_path, reason, snapshot,
                 stages=[{"name": "write_files",
                          "detail": "write the registry and the rendered manifests locally"},
                         {"name": "discover_snapshot",
                          "detail": "read back the namespace (read-only) to prove nothing of this "
                                    "name exists that is not ours"},
                         {"name": "apply_owned",
                          "detail": "server-side apply of the Deployment, Service and PDB only"},
                         {"name": "wire_scrape",
                          "detail": "hand the job fragment to the owner of the deploy script; not "
                                    "performed here"}])
    plan["mode"] = mode
    plan["previous"] = registry.serializable(previous) if previous is not None else None
    return plan


def _no_credentials(file_plans: list) -> bool:
    for item in file_plans:
        if registry.SECRET_SCHEME_RE.search(str(item.get("after_text") or "")):
            return False
    return True


# ---------------------------------------------------------------- remove
def plan_remove(repo, target_id, *, reason="", snapshot=None, defer=False, registry_file=None,
                operator="") -> dict:
    """Plan a removal: marker first, then delete only the exact objects we own.

    Nothing is deleted without a UID (and resourceVersion) precondition read from the live
    snapshot, so a replaced object of the same name can never be deleted by this plan.
    """
    loaded = registry.load(repo, registry_file)
    target_id = str(target_id or "").strip()
    if not registry.DNS1123_LABEL.fullmatch(target_id):
        raise ManualTargetError(REASON_INVALID_INPUT, "target id %r is invalid" % target_id)
    found = next((item for item in loaded["targets"] if item["id"] == target_id), None)
    if found is None:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "target %r is not in the registry %s"
                                % (target_id, loaded["relpath"]))
    namespace = registry.namespace_for(repo, found.get("namespace"))
    normalized = dict(found, namespace=namespace)
    resource_names = render.names(normalized)
    deployment = resource_names["deployment"]
    owned_labels = render.labels(normalized, deployment=deployment)
    checks = []
    refusals = []
    snapshot = snapshot or {}

    live_deployment = _find(snapshot, "deployments", deployment)
    if not snapshot:
        _check(checks, "live_state_verified", False,
               "no live snapshot was supplied, so no UID precondition exists; this plan can be "
               "reviewed but never applied", SEVERITY_BLOCK)
        refusals.append({"reason": REASON_LIVE_STATE_UNVERIFIED,
                         "message": "a removal needs a live snapshot to read the UID and "
                                    "resourceVersion of every object it would delete"})
    elif not snapshot.get("complete", False):
        _check(checks, "live_state_complete", False,
               "the snapshot is incomplete, so shared references could not be proven; nothing is "
               "deleted on an incomplete read", SEVERITY_BLOCK)
        refusals.append({"reason": REASON_LIVE_STATE_UNVERIFIED,
                         "message": "the live snapshot is incomplete; exclusivity of a resource "
                                    "cannot be proven and deletion is refused"})

    deployment_uid = ""
    if snapshot and live_deployment is None:
        _check(checks, "exporter_present", False,
               "no Deployment %s exists; there is nothing to delete" % deployment, SEVERITY_WARN)
        refusals.append({"reason": REASON_TARGET_ABSENT,
                         "message": "Deployment %s is already absent" % deployment})
    elif live_deployment is not None:
        failure = _ownership_failure(live_deployment, target_id=target_id, deployment=deployment)
        _check(checks, "ownership_proven", not failure,
               ("Deployment %s carries this registration's ownership labels" % deployment)
               if not failure else
               ("Deployment %s does not prove our ownership: %s" % (deployment, failure)))
        if failure:
            refusals.append({"reason": REASON_OWNERSHIP_UNPROVEN,
                             "message": "refusing to delete %s: %s" % (deployment, failure)})
        deployment_uid = str(_meta(live_deployment).get("uid") or "")
        recorded = str(snapshot.get("recorded_deployment_uid") or "")
        if recorded and deployment_uid and recorded != deployment_uid:
            _check(checks, "no_concurrent_replacement", False,
                   "Deployment %s now has UID %s, not the %s this plan was built from; it was "
                   "replaced concurrently" % (deployment, deployment_uid, recorded))
            refusals.append({"reason": REASON_REPLACEMENT_PRESENT,
                             "message": "%s was replaced while this removal was being planned; "
                                        "re-plan against the new object" % deployment})
        else:
            _check(checks, "no_concurrent_replacement", True,
                   "the Deployment UID matches the object this plan was built from")

    resources = []
    for kind in DELETE_KINDS:
        name = {"deployments": resource_names["deployment"],
                "services": resource_names["service"],
                "poddisruptionbudgets": resource_names["pdb"]}[kind]
        live = _find(snapshot, kind, name) if snapshot else None
        protected = _identity().protected_reason(name)
        entry = {"kind": kind, "name": name, "action": "delete", "uid": "", "resource_version": "",
                 "outcome": "planned", "detail": "owned by this registration"}
        if protected:
            entry.update(action="preserve", outcome="preserved",
                         detail="protected shared resource: %s" % protected)
            refusals.append({"reason": REASON_PROTECTED_RESOURCE,
                             "message": "%s/%s is protected (%s)" % (kind, name, protected)})
            resources.append(entry)
            continue
        if live is None:
            entry.update(outcome="already_absent" if snapshot else "planned",
                         action="preserve" if snapshot else "delete",
                         detail="not present in the snapshot" if snapshot
                                else "no snapshot was supplied")
            resources.append(entry)
            continue
        failure = _ownership_failure(live, target_id=target_id, deployment=deployment)
        entry["uid"] = str(_meta(live).get("uid") or "")
        entry["resource_version"] = str(_meta(live).get("resourceVersion") or "")
        if failure:
            entry.update(action="preserve", outcome="preserved",
                         detail="ownership not proven: %s" % failure)
            refusals.append({"reason": REASON_OWNERSHIP_UNPROVEN,
                             "message": "refusing to delete %s/%s: %s" % (kind, name, failure)})
        elif not entry["uid"] or not entry["resource_version"].isdigit():
            entry.update(action="preserve", outcome="preserved",
                         detail="the snapshot has no UID/resourceVersion for this object")
            refusals.append({"reason": REASON_UID_MISMATCH,
                             "message": "%s/%s cannot be deleted without a UID and "
                                        "resourceVersion precondition" % (kind, name)})
        shared = _shared_reason(snapshot, kind, name, deployment=deployment,
                                pod_label_values=owned_labels)
        if shared and entry["action"] == "delete":
            entry.update(action="preserve", outcome="preserved", detail=shared)
            refusals.append({"reason": REASON_SHARED_RESOURCE,
                             "message": "%s/%s is shared: %s" % (kind, name, shared)})
        resources.append(entry)

    # Never deleted, ever: the operator's Secret, referenced ConfigMaps, the database itself.
    if normalized["secret"].get("name"):
        resources.append({"kind": "secrets", "name": normalized["secret"]["name"],
                          "action": "preserve", "uid": "", "resource_version": "",
                          "outcome": "preserved",
                          "detail": "operator-owned credential reference; manual registration "
                                    "never created it and never deletes it"})
    for name in sorted(_referenced_configmaps(snapshot, deployment)):
        resources.append({"kind": "configmaps", "name": name, "action": "preserve", "uid": "",
                          "resource_version": "", "outcome": "preserved",
                          "detail": "referenced ConfigMap preserved: shared collector or central "
                                    "content is never removed with a target"})

    _check(checks, "source_database_untouched", True,
           "this plan contains no database statement of any kind; the monitored instance, its "
           "data and its monitoring user are never modified")
    _check(checks, "shared_objects_preserved", True,
           "Secrets, ConfigMaps and every object whose ownership is not proven are marked "
           "preserve, not delete")

    marker = _marker(normalized, namespace=namespace, deployment=deployment,
                     deployment_uid=deployment_uid, reason=reason, operator=operator,
                     resources=resources)
    if marker.get("error"):
        _check(checks, "marker_buildable", False, marker["error"], SEVERITY_BLOCK)
        refusals.append({"reason": REASON_UID_MISMATCH, "message": marker["error"]})
    else:
        _check(checks, "marker_reuses_retirement", True,
               "the tombstone is a retirement marker ConfigMap named %s, built and parsed by "
               "dbops_retirement.marker, written before any deletion" % marker["name"])

    # The registry always keeps a valid document (version + targets), never an empty file, even
    # when the last target goes away.
    file_plans = [_file_plan(loaded["relpath"], loaded["text"],
                             registry.remove_text(loaded, target_id))]
    for kind, _manifest in render.manifests(normalized, namespace=namespace):
        path = render.manifest_relpath(normalized, kind)
        before = registry.read_text(registry.repo_root(repo) / path)
        if before is not None:
            # action="delete" is the intent; after_text is a valid object-free document so a store
            # that can only write text (an empty after_text means "empty file", not "delete")
            # still leaves nothing applyable behind.
            file_plans.append(_file_plan(path, before,
                                         render.tombstone_text(normalized, kind),
                                         action=FILE_DELETE))

    stages = [{"name": "require_coordination",
               "detail": "dbops_retirement.config.require_write_coordination plus the shared "
                         "DynamoDB lease for this namespace/deployment"},
              {"name": "write_marker",
               "detail": "create the retirement marker ConfigMap (state=retiring) before "
                         "anything is deleted"},
              {"name": "delete_owned",
               "detail": "delete only the objects marked action=delete, each with its "
                         "UID+resourceVersion precondition"},
              {"name": "confirm_absent",
               "detail": "read back; a same-named object with a different UID leaves the marker "
                         "at retiring for operator review"},
              {"name": "finalize_marker", "detail": "marker state=retired with the deleted list"}]
    if defer:
        stages = [stages[0], stages[1],
                  {"name": "defer",
                   "detail": "stop after the marker: the target stays marked retiring and the "
                             "deletion stage is completed later from this same plan. "
                             + RETIREMENT_EXCLUSION_NOTE}]

    plan = _plan("remove", repo, normalized, namespace,
                 {"names": resource_names, "tls": None}, checks, refusals, file_plans, resources,
                 "", "", reason, snapshot, stages=stages)
    plan["marker"] = marker
    plan["defer"] = bool(defer)
    return plan


def _shared_reason(snapshot: dict, kind: str, name: str, *, deployment: str,
                   pod_label_values: dict) -> str:
    if not snapshot:
        return ""
    from dbops_retirement import target as retire_target
    others = [obj for obj in (snapshot.get("workloads") or [])
              if str((obj.get("metadata") or {}).get("name") or "") != deployment]
    selectors = [obj for obj in (snapshot.get("objects") or [])
                 if str(obj.get("kind_plural") or "") == kind]
    return retire_target.shared_by_reference(kind, name, deployment=deployment,
                                             other_workloads=others, selector_objects=selectors,
                                             pod_label_values=pod_label_values)


def _referenced_configmaps(snapshot: dict, deployment: str) -> set:
    live = _find(snapshot, "deployments", deployment) if snapshot else None
    if live is None:
        return set()
    from dbops_retirement import target as retire_target
    return set(retire_target.referenced_objects(live)["configmaps"])


def _marker(target: dict, *, namespace: str, deployment: str, deployment_uid: str, reason: str,
            operator: str, resources: list) -> dict:
    """Build the retirement marker with the shared schema, or report why it cannot be built."""
    from dbops_retirement import identity, marker as retire_marker
    from dbops_retirement.errors import RetirementError
    if not identity.UID_RE.fullmatch(deployment_uid or ""):
        return {"error": "the marker needs the live Deployment UID of %s; supply a snapshot that "
                         "contains it" % deployment}
    labels = render.labels(target, deployment=deployment)
    rows = [{"kind": item["kind"], "name": item["name"], "uid": item["uid"],
             "resource_version": item["resource_version"], "detail": item["detail"],
             "outcome": item["outcome"], "action": item["action"]}
            for item in resources if item["kind"] in identity.DELETABLE_KINDS]
    inventory = {"version": 1,
                 "resolved": {"namespace": namespace, "deployment": deployment,
                              "deployment_uid": deployment_uid, "engine": target["engine"],
                              "db_identity": target["id"], "account_id": "", "region": "",
                              "resource_kind": "", "labels": labels, "pod_labels": labels},
                 "resources": rows}
    try:
        data = retire_marker.build(source=identity.SOURCE_MANUAL, state=identity.STATE_RETIRING,
                                   namespace=namespace, deployment=deployment,
                                   deployment_uid=deployment_uid, engine=target["engine"],
                                   db_identity=target["id"],
                                   requested_by=operator or "dbops-manual-target",
                                   requested_at=_now(), reason=reason or "manual target removal",
                                   coordination=identity.COORDINATION_DDB,
                                   target_id=target["id"],
                                   target_key="%s/%s" % (namespace, deployment),
                                   cleanup_inventory=inventory)
        manifest = retire_marker.manifest(data)
        retire_marker.parse(dict(manifest,
                                 metadata=dict(manifest["metadata"], resourceVersion="1",
                                               uid="00000000-0000-0000-0000-000000000000")))
    except RetirementError as exc:
        return {"error": "the retirement marker could not be built: %s" % (exc.detail or exc.code)}
    return {"name": manifest["metadata"]["name"], "manifest": manifest, "data": data}


# ---------------------------------------------------------------- shared plan shape
def _plan(operation, repo, target, namespace, validated, checks, refusals, file_plans, resources,
          fragment, scrape_path, reason, snapshot, *, stages) -> dict:
    blocking = [item for item in checks if not item["ok"] and item["severity"] == SEVERITY_BLOCK]
    plan = {
        "schema": "dbops-manual-plan/1",
        "operation": operation,
        "target_id": target["id"],
        "target": dict(target),
        "engine": target["engine"],
        "namespace": namespace,
        "variant": registry.variant(repo),
        "repo": str(registry.repo_root(repo)),
        "names": validated.get("names") or {},
        "reason": str(reason or ""),
        "created_at": _now(),
        "checks": checks,
        "refusals": refusals,
        "applyable": not refusals and not blocking,
        "file_plans": file_plans,
        "resources": resources,
        "stages": stages,
        "tls": validated.get("tls"),
        "custom_metrics": {"wired": False, "tiers": [], "sidecar": None, "mount": None,
                           "grade_recorded": target.get("grade", ""),
                           "grade_effect": "label only; it wires no tier for a manual target",
                           "note": CUSTOM_TIER_NOTE},
        "probes": {"policy": engines.PROBE_POLICY, "queries_database": False},
        "snapshot_supplied": bool(snapshot),
        "notes": [SCRAPE_WIRING_NOTE, DAILY_EXCLUSION_NOTE, RETIREMENT_EXCLUSION_NOTE,
                  CUSTOM_TIER_NOTE, AWS_IDENTITY_NOTE, TLS_CA_NOTE],
        "requires": {
            "file_write": "explicit --yes on the CLI, or an approved console change",
            "cluster_mutation": "an explicitly injected runner plus --approve, --enable-live and "
                                "--enable-live-writes; no runner is ever constructed by default",
            "coordination": ("DBOPS_RECOVERY_COORDINATION=dynamodb with the shared state table, "
                             "exactly as the retirement engine requires")
            if operation == "remove" else "none for a local plan",
        },
    }
    if fragment:
        job = render.scrape_job_name(target["engine"])
        wiring = registry.scrape_wiring_evidence(repo, job, fragment_relpath=scrape_path,
                                                 fragment_pending=operation == "register")
        plan["scrape"] = {"job_name": job,
                          "relpath": scrape_path, "fragment": fragment,
                          "label_contract": list(render.SCRAPE_LABEL_CONTRACT),
                          "optional_labels": list(render.SCRAPE_LABELS_OPTIONAL),
                          "grade_policy": render.SCRAPE_GRADE_POLICY,
                          "grades_collected": list(render.SCRAPE_GRADE_KEEP),
                          "interval_injection": render.SCRAPE_INTERVAL_INJECTION,
                          "wired": bool(wiring["wired"]),
                          "wired_status": wiring["status"],
                          "wired_evidence": wiring,
                          "wiring": SCRAPE_WIRING_NOTE}
    return plan


def rollback_payload(repo, target_id, *, registry_file=None) -> dict:
    """The console change payload that restores a target exactly as the registry has it now."""
    loaded = registry.load(repo, registry_file)
    found = next((item for item in loaded["targets"] if item["id"] == str(target_id)), None)
    if found is None:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "target %r is not in %s, so there is nothing to restore"
                                % (target_id, loaded["relpath"]))
    return {"operation": "register", "target": registry.serializable(found)}
