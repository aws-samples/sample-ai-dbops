"""The explicit runner. Nothing here runs unless a caller injects a runner and says so.

Three gates, all required for a cluster mutation: an injected runner object, ``approve=True``
(a human decision), and ``enable_live=True`` with ``enable_live_writes=True`` (the server/CLI
startup decision). Missing any of them raises before a single call is made.

Deletion never goes through a plain ``kubectl delete``: it reuses
``dbops_retirement.kube.KubectlClient.delete_precondition``, which sends DeleteOptions with the
UID (and resourceVersion) preconditions so the apiserver itself refuses to delete a replaced
object. Secrets and the source database are never deleted by any path here.
"""
from __future__ import annotations

import json

from . import registry
from .errors import ManualTargetError, REASON_INVALID_INPUT

MAX_RESOURCES = 8
APPLY_ACTIONS = ("apply",)
DELETE_ACTIONS = ("delete",)


class ApplyBlocked(RuntimeError):
    """A gate was not satisfied. Raised before anything is called."""


class BlockedRunner(object):
    """The safe default: refuses every operation, known or unknown.

    It exists so a caller that forgets to inject a real runner gets a refusal instead of a
    silently skipped apply, and so an unknown operation name can never fall through to a live
    call.
    """

    live = False

    def __getattr__(self, name):
        def _blocked(*_args, **_kwargs):
            raise ApplyBlocked("operation %r is blocked: this is the default runner, which never "
                              "performs an apply, a delete or any other cluster call" % name)
        return _blocked


class LiveRunner(object):
    """Adapter over the retirement kubectl client plus a kubectl server-side apply.

    ``kube`` must be a ``dbops_retirement.kube.KubectlClient`` (or an object with the same read,
    marker and ``delete_precondition`` methods). ``lease`` must be a
    ``dbops_retirement.locks.DeploymentLease`` when a removal is applied; reads and applies do not
    need it.
    """

    live = True

    def __init__(self, kube, *, lease=None, owner: str = "", kubectl: str = "kubectl",
                 command_runner=None, timeout: int = 60, publication_binding=None):
        if kube is None:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "LiveRunner needs an explicit kubectl client")
        self.publication_binding = publication_binding
        self.kube = kube
        self.lease = lease
        self.owner = owner or "dbops-manual-target"
        self._kubectl = kubectl
        self._timeout = timeout
        if command_runner is None:
            from dbops_retirement.kube import default_runner
            command_runner = default_runner
        self._command_runner = command_runner

    # ------------------------------------------------------------- reads
    def snapshot(self, namespace: str) -> dict:
        from . import snapshot as snap
        return snap.discover(self.kube, namespace=namespace)

    # ------------------------------------------------------------- writes
    def apply_manifest(self, manifest: dict) -> dict:
        """Server-side apply of one object we own. Field ownership makes the conflict visible."""
        argv = [self._kubectl, "apply", "--server-side", "--field-manager=dbops-manual-target",
                "-f", "-", "-o", "json"]
        rc, out, err = self._command_runner(argv, stdin=json.dumps(manifest),
                                            timeout=self._timeout)
        if rc != 0:
            from dbops_retirement.errors import ApiError
            raise ApiError("api_error", "apply rc=%d: %s" % (rc, (err or out).strip()[:200]))
        return json.loads(out) if out.strip() else {}

    def prepare_registration(self, plan: dict) -> dict:
        """Fresh exact reads, including Oracle's ConfigMap. Secret data never leaves this frame."""
        import base64
        from . import render
        live = self.snapshot(plan["namespace"])
        if not live.get("complete") or live.get("namespace") != plan["namespace"]:
            raise ApplyBlocked("registration snapshot is incomplete or belongs to another namespace")
        objects = list(live.get("objects") or [])
        for kind, manifest in render.manifests(plan["target"], namespace=plan["namespace"]):
            meta = manifest["metadata"]
            obj = self.kube.get(kind, meta["name"], plan["namespace"])
            objects = [row for row in objects if not (row.get("kind_plural") == kind and
                       (row.get("metadata") or {}).get("name") == meta["name"])]
            if obj is not None:
                observed = obj.get("metadata") or {}
                if observed.get("name") != meta["name"] or observed.get("namespace") != plan["namespace"]:
                    raise ApplyBlocked("registration object identity does not match the exact read")
                objects.append(dict(obj, kind_plural=kind))
        target = plan["target"]
        secret = target.get("secret") or {}
        name = secret.get("name")
        if not name:
            raise ApplyBlocked("saved publication requires a pre-existing Secret, including noauth")
        obj = self.kube.get("secrets", name, plan["namespace"])
        meta = (obj or {}).get("metadata") or {}
        if meta.get("name") != name or meta.get("namespace") != plan["namespace"]:
            raise ApplyBlocked("the pre-existing Secret could not be verified")
        data = obj.get("data") or {}
        def decode(key):
            try:
                return base64.b64decode(data[key], validate=True)
            except Exception:
                raise ApplyBlocked("the pre-existing Secret key contract is invalid") from None
        for key in secret.get("keys", {}).values():
            value = decode(key)
            if target["engine"] not in ("redis", "valkey") and not value:
                raise ApplyBlocked("the pre-existing Secret key contract is invalid")
        if target["engine"] in ("redis", "valkey"):
            if target["tls"]["mode"] == "plaintext":
                raise ApplyBlocked("saved Redis/Valkey publication requires TLS")
            password = decode(secret["keys"]["auth_token"])
            auth_mode = decode("auth_mode") if "auth_mode" in data else None
            if not password and auth_mode != b"noauth":
                raise ApplyBlocked("an empty Redis/Valkey password requires auth_mode=noauth")
            if auth_mode == b"noauth" and password:
                raise ApplyBlocked("Redis/Valkey noauth must carry an empty password")
        live = dict(live, objects=objects)
        return live

    def check_redis_lua(self, plan: dict) -> None:
        from dbops_retirement.errors import ApiError
        from dbops_retirement.identity import UID_RE
        from . import render
        namespace = plan["namespace"]
        try:
            obj = self.kube.get("configmaps", render.REDIS_LUA_CONFIGMAP, namespace)
        except ApiError:
            raise ApplyBlocked("Redis Lua ConfigMap could not be verified") from None
        if not isinstance(obj, dict):
            raise ApplyBlocked("Redis Lua ConfigMap identity or script key is not verified")
        meta = obj.get("metadata")
        data = obj.get("data")
        if (not isinstance(meta, dict) or not isinstance(data, dict) or
                meta.get("name") != render.REDIS_LUA_CONFIGMAP or
                meta.get("namespace") != namespace or
                not UID_RE.fullmatch(str(meta.get("uid") or "")) or
                meta.get("deletionTimestamp") or
                not isinstance(data.get(render.REDIS_LUA_KEY), str) or
                not data[render.REDIS_LUA_KEY].strip()):
            raise ApplyBlocked("Redis Lua ConfigMap identity or script key is not verified")

    def apply_manifest_checked(self, kind: str, manifest: dict, resource: dict) -> dict:
        """Create cannot adopt. Updating checks both UID and resourceVersion in the apiserver."""
        from copy import deepcopy
        meta = manifest["metadata"]
        if resource.get("uid"):
            patch = [{"op": "test", "path": "/metadata/uid", "value": resource["uid"]},
                     {"op": "test", "path": "/metadata/resourceVersion",
                      "value": resource["resource_version"]}]
            for section in ("labels", "annotations"):
                for key, value in meta.get(section, {}).items():
                    pointer = key.replace("~", "~0").replace("/", "~1")
                    patch.append({"op": "add", "path": "/metadata/" + section + "/" + pointer,
                                  "value": value})
            if kind == "services":
                # Preserve clusterIP(s), IP family and every other server-assigned Service field.
                for key in ("selector", "ports"):
                    patch.append({"op": "add", "path": "/spec/" + key,
                                  "value": manifest["spec"][key]})
            else:
                key = "data" if kind == "configmaps" else "spec"
                patch.append({"op": "add", "path": "/" + key, "value": manifest[key]})
            argv = [self._kubectl, "patch", kind, meta["name"], "-n", meta["namespace"],
                    "--type=json", "--patch-file=/dev/stdin", "-o", "json"]
            stdin = json.dumps(patch)
        else:
            argv = [self._kubectl, "create", "-f", "-", "-o", "json"]
            stdin = json.dumps(deepcopy(manifest))
        rc, out, _err = self._command_runner(argv, stdin=stdin, timeout=self._timeout)
        if rc != 0:
            raise ApplyBlocked("manual object create/update was refused; inspect live state before retry")
        try:
            result = json.loads(out)
        except Exception:
            raise ApplyBlocked("manual object write returned an invalid receipt") from None
        observed = result.get("metadata") or {}
        if observed.get("name") != meta["name"] or observed.get("namespace") != meta["namespace"] \
                or not observed.get("uid"):
            raise ApplyBlocked("manual object write receipt identity does not match")
        if resource.get("uid") and observed["uid"] != resource["uid"]:
            raise ApplyBlocked("manual object write receipt UID changed")
        return result

    def delete_owned(self, kind: str, name: str, namespace: str, *, uid: str,
                     resource_version: str) -> str:
        return self.kube.delete_precondition(kind, name, namespace, uid=uid,
                                             resource_version=resource_version,
                                             propagation="Foreground")

    def write_marker(self, manifest: dict) -> dict:
        return self.kube.create_configmap(manifest)


def _normalize_newlines(raw: bytes) -> str:
    """``registry.read_text`` 가 돌려주는 것과 같은 텍스트(universal newlines)."""
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _original_newline(raw: bytes, relative: str) -> str:
    """원본이 쓰던 개행 바이트 하나.

    섞여 있으면 어느 줄이 어느 개행이었는지 계획의 정규화된 텍스트만으로는 증명할 수 없어
    거부한다. 개행이 아예 없으면(새 파일, 한 줄 파일) 지울 개행도 없으므로 LF 를 쓴다 —
    OS 기본 변환(Windows=CRLF, Linux=LF)과 달리 어디서 돌려도 같은 바이트가 나온다.
    """
    crlf = raw.count(b"\r\n")
    kinds = [newline for newline, count in (("\r\n", crlf),
                                            ("\n", raw.count(b"\n") - crlf),
                                            ("\r", raw.count(b"\r") - crlf)) if count]
    if len(kinds) > 1:
        raise ApplyBlocked("%s mixes newline styles (%s) on disk; this writer cannot prove which "
                           "line had which newline, so it refuses instead of rewriting them all"
                           % (relative, ", ".join(name.encode("unicode_escape").decode()
                                                  for name in kinds)))
    return kinds[0] if kinds else "\n"


def write_files(plan: dict, *, repo=None, yes: bool = False) -> dict:
    """Write the plan's file_plans to disk. Local only; this is the file -> runtime path.

    Nothing is written without ``yes=True``, and every path is re-resolved under the repository
    root so a crafted path cannot escape it.

    Every file is checked against the ``before_text`` the plan was built from: if the file on disk
    changed since planning, the write is refused instead of silently clobbering someone else's
    edit. Re-plan and review again.

    The bytes outside the plan's own change stay put: the file is written with the newline the
    file on disk already used (LF for a new file), never with the host OS newline, and mixed
    newlines are refused rather than rewritten.
    """
    from . import plan as planner
    repo_root = registry.repo_root(repo or plan.get("repo")).resolve()
    if not yes:
        raise ApplyBlocked("writing files needs an explicit confirmation (--yes / an approved "
                           "console change)")
    written = []
    for item in plan.get("file_plans") or []:
        relative = str(item.get("path") or "")
        if not relative or relative.startswith("/") or ".." in relative.replace("\\", "/").split("/"):
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "refusing a file plan with path %r" % relative)
        path = (repo_root / relative).resolve()
        try:
            path.relative_to(repo_root)
        except ValueError:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "file plan %r resolves outside the repository" % relative) from None
        # registry.read_text 는 경로 거부(정규 파일이 아님)와 부재 계약(None)을 위해 그대로
        # 쓰되, 비교할 텍스트는 쓰기에 쓸 그 바이트에서 만든다. 두 번 읽어 비교 근거와 개행
        # 지도가 서로 다른 바이트에서 나오면 그 사이의 외부 변경이 조용히 섞인다.
        raw = b""
        current = registry.read_text(path)
        if current is not None:
            raw = path.read_bytes()
            current = _normalize_newlines(raw)
        if current != item.get("before_text"):
            raise ApplyBlocked("%s changed on disk since this plan was built (the plan expected "
                               "%s); re-plan and review the new diff"
                               % (relative,
                                  "no file" if item.get("before_text") is None
                                  else "%d bytes" % len(item["before_text"])))
        after = item.get("after_text")
        action = str(item.get("action") or planner.FILE_WRITE)
        if action not in (planner.FILE_WRITE, planner.FILE_DELETE):
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "file plan %r has unknown action %r" % (relative, action))
        if not isinstance(after, str):
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "file plan %r has no after_text" % relative)
        # Deletion is the plan's declared action, never an inference from an empty after_text: a
        # store that can only write text writes the object-free tombstone document instead.
        if action == planner.FILE_DELETE:
            if path.exists():
                path.unlink()
            written.append({"path": relative, "action": "removed"})
            continue
        # 계획의 텍스트는 정규화된 LF 다(registry.read_text). write_text 의 기본 개행 변환은
        # 그 LF 를 호스트 OS 의 개행으로 바꿔서, 고치지 않은 줄의 개행까지 전부 갈아치운다
        # (Windows 에선 LF 파일이 CRLF 로, Linux 에선 CRLF 파일이 LF 로). 원본 개행으로 되돌려
        # 변환 없이 바이트로 쓴다. 끝 개행의 유무는 after_text 를 따른다(계획이 정한 내용).
        if "\r" in after:
            raise ManualTargetError(REASON_INVALID_INPUT,
                                    "file plan %r carries CR in after_text; plan text is "
                                    "normalized to LF and a CR here cannot be mapped back to a "
                                    "line" % relative)
        data = after.replace("\n", _original_newline(raw, relative)).encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        written.append({"path": relative, "action": "written", "bytes": len(data)})
    return {"written": written, "repo": str(repo_root)}


def _gate(plan: dict, runner, approve: bool, enable_live: bool, enable_live_writes: bool) -> None:
    if runner is None:
        raise ApplyBlocked("an apply needs an explicitly injected runner; this module never "
                           "constructs one")
    if not getattr(runner, "live", False):
        raise ApplyBlocked("the injected runner is not a live runner; it refuses every operation")
    if not approve:
        raise ApplyBlocked("an apply needs approve=True, a human decision recorded per operation")
    if not (enable_live and enable_live_writes):
        raise ApplyBlocked("an apply needs both enable_live and enable_live_writes; the console "
                           "and the CLI default both to off")
    if not plan.get("applyable"):
        raise ApplyBlocked("this plan is not applyable: %s"
                           % "; ".join(item["message"] for item in plan.get("refusals") or [])
                           or "it has blocking checks")
    if plan.get("schema") != "dbops-manual-plan/1":
        raise ManualTargetError(REASON_INVALID_INPUT, "unknown plan schema")
    resources = plan.get("resources") or []
    if len(resources) > MAX_RESOURCES:
        raise ApplyBlocked("a single manual-target apply never touches more than %d objects"
                           % MAX_RESOURCES)
    from dbops_retirement import identity
    namespace = str(plan.get("namespace") or "")
    if not identity.DNS1123_LABEL.fullmatch(namespace) or namespace in identity.DENIED_NAMESPACES:
        raise ApplyBlocked("namespace %r is not a dedicated monitoring namespace" % namespace)
    for item in resources:
        protected = identity.protected_reason(item["name"])
        if protected and item["action"] != "preserve":
            raise ApplyBlocked("%s/%s is protected (%s) and must stay preserved"
                               % (item["kind"], item["name"], protected))
        if item["action"] in DELETE_ACTIONS:
            if item["kind"] not in ("deployments", "services", "poddisruptionbudgets"):
                raise ApplyBlocked("deletion of kind %r is never planned here" % item["kind"])
            if not identity.UID_RE.fullmatch(str(item.get("uid") or "")) \
                    or not str(item.get("resource_version") or "").isdigit():
                raise ApplyBlocked("%s/%s has no UID+resourceVersion precondition"
                                   % (item["kind"], item["name"]))


def apply_plan(plan: dict, *, runner=None, approve: bool = False, enable_live: bool = False,
               enable_live_writes: bool = False, write_local: bool = False, repo=None) -> dict:
    """Execute a plan against a cluster. Every gate must be satisfied explicitly.

    ``write_local`` is kept in the signature only to refuse it loudly: local file writes are a
    separate approved step, never a side effect of an apply.
    """
    # Writing files from inside an apply would commit the repository BEFORE the live read-back
    # has had a chance to refuse, leaving edited files behind for an apply that never happened.
    # The local write is therefore a separate, explicitly approved step (write_files / the CLI
    # "write" subcommand) that runs before an apply, not inside it.
    if write_local:
        raise ApplyBlocked("write_local is not supported here: run write_files (CLI: write --yes) "
                           "as its own approved step before the apply, so a refused live "
                           "read-back never leaves written files behind")
    _gate(plan, runner, approve, enable_live, enable_live_writes)
    results = {"operation": plan["operation"], "target_id": plan["target_id"],
               "namespace": plan["namespace"], "stages": [], "resources": [], "files": None}
    if plan["operation"] == "register":
        return _apply_register(plan, runner, results)
    if plan["operation"] == "remove":
        return _apply_remove(plan, runner, results)
    raise ManualTargetError(REASON_INVALID_INPUT,
                            "operation %r cannot be applied" % plan["operation"])


def _apply_register(plan: dict, runner, results: dict) -> dict:
    state = {"writing": False}
    try:
        return _apply_register_steps(plan, runner, results, state)
    except Exception as error:
        if not state["writing"]:
            # Every refusal before the first owned write: nothing in the cluster was written.
            _attach_progress(error, {"stage": "before_apply", "applied": [], "uncertain": None,
                                     "not_attempted": []})
        raise


def _apply_register_steps(plan: dict, runner, results: dict, state: dict) -> dict:
    strict = bool(plan.get("publication_digest"))
    if strict:
        from . import api
        approved = api.saved_publication_plan(plan["repo"], plan["target_id"], plan["publication_digest"],
                                              kube_binding=getattr(runner, "publication_binding", None))
        if plan.get("target") != approved["target"] or plan.get("namespace") != approved["namespace"]:
            raise ApplyBlocked("in-memory registration differs from the approved saved target")
        prepare = getattr(runner, "prepare_registration", None)
        if not callable(prepare):
            raise ApplyBlocked("saved publication requires an exact-read registration runner")
        live = prepare(plan)
    else:
        live = runner.snapshot(plan["namespace"])
    results["stages"].append({"name": "discover_snapshot", "complete": live.get("complete")})
    if not live.get("complete") or (strict and live.get("namespace") != plan["namespace"]):
        raise ApplyBlocked("the read-back snapshot is incomplete; nothing is applied on a "
                           "partial read")
    from . import plan as planner
    recheck = planner.plan_register(plan["repo"], plan["target"],
                                    reason=plan.get("reason", ""), snapshot=live)
    if not recheck["applyable"]:
        raise ApplyBlocked("the live read-back changed the verdict: %s"
                           % "; ".join(item["message"] for item in recheck["refusals"]))
    if strict:
        from dbops_retirement import identity, target as retire_target
        from . import render
        # Exclude only workloads whose UID chain proves they belong to this Deployment.
        # Oracle config/shared Service mutations must not affect an unrelated workload.
        deployment = planner._find(live, "deployments", recheck["names"]["deployment"])
        owned_uids = {str((deployment or {}).get("metadata", {}).get("uid") or "")}
        owned_uids.discard("")
        workloads = list(live.get("workloads") or [])
        changed = True
        while changed:
            changed = False
            for obj in workloads:
                meta = obj.get("metadata") or {}
                uid = meta.get("uid")
                if uid and uid not in owned_uids and any(ref.get("uid") in owned_uids
                        for ref in meta.get("ownerReferences") or [] if ref.get("controller") is True):
                    owned_uids.add(uid)
                    changed = True
        others = [obj for obj in workloads if (obj.get("metadata") or {}).get("uid") not in owned_uids]
        for row in recheck["resources"]:
            if row.get("uid") and (not identity.UID_RE.fullmatch(row["uid"]) or
                                   not row.get("resource_version", "").isdigit()):
                raise ApplyBlocked("owned manual object has no UID/resourceVersion precondition")
            obj = planner._find(live, row["kind"], row["name"])
            if obj is not None and not row.get("uid"):
                raise ApplyBlocked("owned manual object has no UID precondition")
            if obj is not None:
                meta = obj.get("metadata") or {}
                if meta.get("ownerReferences") or meta.get("deletionTimestamp"):
                    raise ApplyBlocked("manual object is controlled by another owner or is terminating")
            desired = next(manifest for kind, manifest in _manifests_of(recheck)
                           if kind == row["kind"] and manifest["metadata"]["name"] == row["name"])
            for candidate in ([obj, desired] if obj is not None else [desired]):
                shared = retire_target.shared_by_reference(row["kind"], row["name"],
                    deployment=recheck["names"]["deployment"], other_workloads=others,
                    selector_objects=[dict(candidate, kind_plural=row["kind"])],
                    pod_label_values=render.labels(recheck["target"], deployment=recheck["names"]["deployment"]))
                if shared:
                    raise ApplyBlocked("manual object is shared by another workload")
        api.saved_publication_plan(plan["repo"], plan["target_id"], plan["publication_digest"],
                                              kube_binding=getattr(runner, "publication_binding", None))
    if recheck["target"]["engine"] in ("redis", "valkey"):
        check = getattr(runner, "check_redis_lua", None)
        if not callable(check):
            raise ApplyBlocked("Redis/Valkey publication requires a Lua ConfigMap preflight")
        check(recheck)
    manifests = _manifests_of(recheck)
    state["writing"] = True
    for index, (kind, manifest) in enumerate(manifests):
        try:
            if strict:
                resource = next(row for row in recheck["resources"] if row["kind"] == kind and
                                row["name"] == manifest["metadata"]["name"])
                runner.apply_manifest_checked(kind, manifest, resource)
            else:
                runner.apply_manifest(manifest)
        except Exception as error:
            _record_progress(error, results["resources"], (kind, manifest), manifests[index + 1:])
            raise
        results["resources"].append({"kind": kind, "name": manifest["metadata"]["name"],
                                     "outcome": "applied"})
    results["stages"].append({"name": "apply_owned", "count": len(results["resources"])})
    scrape = recheck.get("scrape") or {}
    results["scrape_wired"] = bool(scrape.get("wired"))
    results["scrape_wiring_required"] = not scrape.get("wired")
    results["scrape_evidence"] = scrape.get("wired_evidence")
    return results


def _record_progress(error, applied, failed, remaining) -> None:
    """Keep which owned objects this run already wrote when a later write fails.

    Only kind/name pairs are attached: never manifest bodies, Secret data or runner output.
    The failing object's live state is unknown (the apiserver may have accepted the write
    before the receipt check failed), so it is reported apart from the applied ones.
    Nothing is rolled back or retried here.
    """
    _attach_progress(error, {
        "stage": "apply_owned",
        "applied": [{"kind": row["kind"], "name": row["name"]} for row in applied],
        "uncertain": {"kind": failed[0], "name": failed[1]["metadata"]["name"]},
        "not_attempted": [{"kind": kind, "name": manifest["metadata"]["name"]}
                          for kind, manifest in remaining]})


def _attach_progress(error, progress) -> None:
    # Always this run's progress: a runner that re-raises one exception instance must not
    # carry a previous run's stage into this result.
    try:
        error.publication_progress = progress
    except (AttributeError, TypeError):
        pass


def _manifests_of(plan: dict) -> list:
    from . import render
    target = plan.get("target")
    if not target:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "the plan carries no normalized target to render")
    return render.manifests(target, namespace=plan["namespace"])


def _apply_remove(plan: dict, runner, results: dict) -> dict:
    marker = plan.get("marker") or {}
    if marker.get("error") or not marker.get("manifest"):
        raise ApplyBlocked("a removal without a valid retirement marker is never applied")
    if runner.lease is None:
        raise ApplyBlocked("a removal needs the shared DynamoDB lease that the retirement engine "
                           "uses; refusing to delete without coordination")
    from dbops_retirement import locks
    lock_key = locks.deployment_lock_key(plan["namespace"], plan["names"]["deployment"])
    runner.lease.acquire(lock_key, owner=runner.owner,
                         target_key="%s/%s" % (plan["namespace"], plan["names"]["deployment"]),
                         ttl_seconds=900)
    try:
        runner.write_marker(marker["manifest"])
        results["stages"].append({"name": "write_marker", "name_of": marker["name"]})
        for item in plan["resources"]:
            if item["action"] != "delete":
                results["resources"].append({"kind": item["kind"], "name": item["name"],
                                             "outcome": "preserved", "detail": item["detail"]})
                continue
            runner.lease.verify(lock_key, owner=runner.owner)
            outcome = runner.delete_owned(item["kind"], item["name"], plan["namespace"],
                                          uid=item["uid"],
                                          resource_version=item["resource_version"])
            results["resources"].append({"kind": item["kind"], "name": item["name"],
                                         "outcome": outcome})
        results["stages"].append({"name": "delete_owned"})
    finally:
        runner.lease.release(lock_key, owner=runner.owner)
    return results
