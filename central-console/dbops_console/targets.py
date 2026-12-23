"""Console adapter for manual (self-managed) monitoring targets.

Pure delegation to ``scripts/lib/dbops_manual``: catalog, validation and planning only. No
Kubernetes, AWS or database call happens here, nothing is written, and importing this module has
no side effect. Every path is resolved from the ``repo`` argument the caller passes; the current
working directory is never consulted.

Invalid input surfaces as ``ValueError`` with a message that is safe to show, exactly as the
console contract expects. A live apply is not reachable from this module at all: it lives in
``scripts/lib/dbops_manual/apply.py`` behind an injected runner plus explicit approval and
enable-live-writes flags.
"""
from __future__ import annotations

import sys
from pathlib import Path

SECTION = "targets"
OPERATIONS = ("register", "remove")


# Packages this adapter imports out of a repository's scripts/lib. They are plain directories on
# sys.path, so a process that already imported them from ANOTHER root - a temporary fixture repo in
# a test run, a second checkout - keeps that first copy in sys.modules. When that root is a temp
# directory that has since been deleted, every later submodule import fails with
# "cannot import name apply from dbops_manual". Binding is therefore re-checked on every call.
LIBRARY_PACKAGES = ("dbops_manual", "dbops_retirement")


def _cached_package_dir(name):
    module = sys.modules.get(name)
    if module is None:
        return None
    for entry in (getattr(module, "__path__", None) or []):
        return Path(entry).resolve()
    source = getattr(module, "__file__", None)
    return Path(source).resolve().parent if source else None


def _purge_stale_library(lib):
    """Drop a cached library that came from another root, or whose root no longer exists."""
    for name in LIBRARY_PACKAGES:
        cached = _cached_package_dir(name)
        if cached is None:
            continue
        if cached == (lib / name) and cached.is_dir():
            continue
        for module in [key for key in list(sys.modules)
                       if key == name or key.startswith(name + ".")]:
            del sys.modules[module]
    # A sys.path entry pointing at a deleted fixture would shadow this repo's library again.
    for entry in list(sys.path):
        try:
            candidate = Path(entry)
        except (TypeError, ValueError):                                 # pragma: no cover
            continue
        if candidate.name == "lib" and candidate.parent.name == "scripts" \
                and not candidate.is_dir():
            sys.path.remove(entry)


def _library(repo):
    """Import the domain library for ``repo``, adding only that repo's scripts/lib to sys.path.

    Re-binds if a previous call (or another test) left a different - possibly deleted - copy of
    the library in ``sys.modules``, so the adapter always serves the repository it was asked about.
    """
    root = Path(repo)
    if not root.is_absolute():
        raise ValueError("the repository root must be an absolute path")
    lib = (root / "scripts" / "lib").resolve()
    if not (lib / "dbops_manual").is_dir():
        raise ValueError("the manual target library is unavailable: %s/dbops_manual is missing, "
                         "so %s is not an AWS_AI_DBOPS checkout" % (lib, root))
    _purge_stale_library(lib)
    if str(lib) in sys.path:
        sys.path.remove(str(lib))
    sys.path.insert(0, str(lib))
    import importlib
    return importlib.import_module("dbops_manual.api")


def _safe(callable_, *args, **kwargs):
    try:
        return callable_(*args, **kwargs)
    except ValueError:
        raise
    except ImportError as exc:
        raise ValueError("the manual target library is unavailable: %s" % exc) from None


def catalog(repo, *, registry_file=None) -> dict:
    """Supported engines, refused engines with reasons, registry path and standing limitations."""
    api = _library(repo)
    return _safe(api.catalog, repo, registry_file=registry_file)


def list_targets(repo, *, registry_file=None) -> list:
    """``sections.targets`` rows: {id,engine,host,port,database,secret_name,grade,status,
    exporter_deployment}."""
    api = _library(repo)
    return _safe(api.list_targets, repo, registry_file=registry_file)


def validate_target(repo, target, *, registry_file=None, snapshot=None) -> dict:
    """Accepts the flat console form or the structured advanced form."""
    api = _library(repo)
    return _safe(api.validate_target, repo, target, registry_file=registry_file,
                 snapshot=snapshot)


def plan_register(repo, target, *, reason="", snapshot=None, registry_file=None) -> dict:
    api = _library(repo)
    return _safe(api.plan_register, repo, target, reason=reason, snapshot=snapshot,
                 registry_file=registry_file)


def plan_remove(repo, target_id, *, reason="", snapshot=None, defer=False, registry_file=None,
                operator="") -> dict:
    api = _library(repo)
    return _safe(api.plan_remove, repo, target_id, reason=reason, snapshot=snapshot, defer=defer,
                 registry_file=registry_file, operator=operator)


def plan(repo, payload, *, reason="", snapshot=None, registry_file=None, operator="") -> dict:
    """Dispatch the ``/api/changes`` targets payload: {operation, target|id}."""
    api = _library(repo)
    return _safe(api.plan, repo, payload, reason=reason, snapshot=snapshot,
                 registry_file=registry_file, operator=operator)


def rollback_payload(repo, target_id, *, registry_file=None) -> dict:
    """The payload that restores a target as the registry currently has it, for a rollback draft."""
    api = _library(repo)
    return _safe(api.rollback_payload, repo, target_id, registry_file=registry_file)


def file_plans(plan_dict) -> list:
    """The store's file-plan view: [{path, before_text, after_text, action}].

    ``action`` is "write" or "delete" and is the only statement of intent. ``after_text`` is never
    empty: a removal carries a valid object-free tombstone document, so a store that treats an
    empty ``after_text`` as "write an empty file" (rather than "delete") still ends up with
    nothing applyable on disk. A store that honours ``action`` deletes the file instead.
    """
    if not isinstance(plan_dict, dict) or plan_dict.get("schema") != "dbops-manual-plan/1":
        raise ValueError("not a manual target plan")
    rows = []
    for item in plan_dict.get("file_plans") or []:
        after = item.get("after_text", "")
        action = str(item.get("action") or "write")
        if action not in ("write", "delete"):
            raise ValueError("file plan %r has an unknown action %r" % (item.get("path"), action))
        if not after:
            raise ValueError("file plan %r has an empty after_text; a manual target plan always "
                             "renders a valid document" % item.get("path"))
        rows.append({"path": item["path"], "before_text": item.get("before_text"),
                     "after_text": after, "action": action})
    return rows


# ---------------------------------------------------------------- Service.deploy
# Service.deploy needs one call that plans and, only with an injected runner plus every gate,
# applies. Nothing here constructs a runner, imports kubectl or starts a client: with runner=None
# the result says live is disabled and why, instead of pretending an apply happened.
LIVE_DISABLED_DETAIL = (
    "live apply is disabled: this adapter never constructs a runner. A caller that wants one must "
    "build dbops_manual.apply.LiveRunner itself (an explicit kubectl client, plus a "
    "dbops_retirement.locks.DeploymentLease for a removal) and pass it in together with "
    "approve=True, enable_live=True and enable_live_writes=True. Until then the plan is the "
    "deliverable and nothing in the cluster changes.")


def deploy(repo, payload, *, runner=None, approve: bool = False, enable_live: bool = False,
           enable_live_writes: bool = False, write_local: bool = False, reason: str = "",
           operator: str = "", snapshot=None, registry_file=None) -> dict:
    """Plan a targets change and apply it only through an explicitly injected runner.

    Returns a result dict in every case. ``applied`` is False whenever anything is missing, with
    ``blocked`` carrying the reason; invalid input still raises ``ValueError`` per the contract.
    A register apply re-discovers the live snapshot and re-plans inside the library, so an apply
    is always bound to a fresh snapshot rather than to the reviewed plan's older read.
    """
    api = _library(repo)
    plan_dict = _safe(api.plan, repo, payload, reason=reason, snapshot=snapshot,
                      registry_file=registry_file, operator=operator)
    result = {"operation": plan_dict["operation"], "target_id": plan_dict["target_id"],
              "plan": plan_dict, "applyable": bool(plan_dict["applyable"]),
              "applied": False, "live_enabled": False, "blocked": "",
              "live_detail": LIVE_DISABLED_DETAIL, "files": None, "result": None,
              "gates": {"runner_injected": runner is not None, "approve": bool(approve),
                        "enable_live": bool(enable_live),
                        "enable_live_writes": bool(enable_live_writes)}}
    if write_local:
        if not approve:
            result["blocked"] = ("writing the plan's files needs approve=True, the same recorded "
                                 "decision the console change carries")
            return result
        result["files"] = _safe(api.write_plan_files, plan_dict, repo=repo, yes=True)
    if runner is None or not (approve and enable_live and enable_live_writes):
        missing = [name for name, ok in result["gates"].items() if not ok]
        result["blocked"] = "%s (missing: %s)" % (LIVE_DISABLED_DETAIL, ", ".join(missing))
        return result
    if not plan_dict["applyable"]:
        result["blocked"] = ("the plan is not applyable: "
                             + "; ".join(item["message"]
                                         for item in plan_dict.get("refusals") or [])
                             or "it has blocking checks")
        return result
    result["live_enabled"] = True
    try:
        result["result"] = api.apply_plan(plan_dict, runner=runner, approve=approve,
                                         enable_live=enable_live,
                                         enable_live_writes=enable_live_writes,
                                         write_local=False, repo=repo)
    except ValueError:
        raise
    except Exception as exc:                      # ApplyBlocked and runner-level refusals
        result["blocked"] = "%s: %s" % (type(exc).__name__, exc)
        return result
    result["applied"] = True
    return result


def deploy_register(repo, target, **kwargs) -> dict:
    """Service.deploy entry point for a registration."""
    return deploy(repo, {"operation": "register", "target": target}, **kwargs)


def deploy_remove(repo, target_id, *, defer: bool = False, **kwargs) -> dict:
    """Service.deploy entry point for a removal."""
    return deploy(repo, {"operation": "remove", "id": target_id, "defer": bool(defer)}, **kwargs)


def scrape_wired(repo, plan_dict=None, *, engine: str = "") -> dict:
    """Is the manual scrape job actually in this repo's deploy script? Evidence, not a guess.

    Reads the deploy script that owns the Prometheus scrape config (deploy.sh, or
    installer/deploy.sh in a root without one) and reports the matching line. ``wired`` is False unless the job name is
    really there, and ``status`` is "unknown" when the script could not be read, so "deployed"
    is never shown as "collected".
    """
    api = _library(repo)                           # re-binds the library before importing from it
    if plan_dict is not None:
        if not isinstance(plan_dict, dict) or plan_dict.get("schema") != "dbops-manual-plan/1":
            raise ValueError("not a manual target plan")
        engine = engine or plan_dict.get("engine") or ""
        evidence = (plan_dict.get("scrape") or {}).get("wired_evidence")
        if evidence:
            return dict(evidence)
    if not engine:
        raise ValueError("an engine (or a plan to take it from) is required")
    from dbops_manual import registry as manual_registry, render as manual_render
    return _safe(manual_registry.scrape_wiring_evidence, repo,
                 manual_render.scrape_job_name(engine),
                 fragment_relpath=manual_render.scrape_relpath(engine))


def summary(plan_dict) -> dict:
    """What the UI needs to show without inferring anything the plan did not state."""
    if not isinstance(plan_dict, dict) or plan_dict.get("schema") != "dbops-manual-plan/1":
        raise ValueError("not a manual target plan")
    return {
        "operation": plan_dict["operation"],
        "target_id": plan_dict["target_id"],
        "engine": plan_dict["engine"],
        "namespace": plan_dict["namespace"],
        "applyable": bool(plan_dict["applyable"]),
        "live_applyable": False,
        "live_detail": "a live apply needs an injected runner plus approve, enable-live and "
                       "enable-live-writes; this adapter cannot perform one",
        "blocking": [item for item in plan_dict["checks"]
                     if not item["ok"] and item["severity"] == "blocking"],
        "warnings": [item for item in plan_dict["checks"]
                     if not item["ok"] and item["severity"] == "warning"],
        "refusals": list(plan_dict.get("refusals") or []),
        "resources": list(plan_dict.get("resources") or []),
        "stages": list(plan_dict.get("stages") or []),
        "tls": plan_dict.get("tls"),
        "scrape": plan_dict.get("scrape"),
        "scrape_wired": bool((plan_dict.get("scrape") or {}).get("wired")),
        "custom_metrics": plan_dict.get("custom_metrics"),
        "probes": plan_dict.get("probes"),
        "notes": list(plan_dict.get("notes") or []),
    }
