"""The callable surface other code uses. Importing this performs no side effect."""
from __future__ import annotations

from pathlib import Path

from . import engines, plan as planner, registry, render


def catalog(repo, *, registry_file=None) -> dict:
    """Engines, paths and the standing limitations, with nothing read from the cluster."""
    path = registry.registry_path(repo, registry_file)
    return {
        "schema": "dbops-manual-catalog/1",
        "repo": str(registry.repo_root(repo)),
        "variant": registry.variant(repo),
        "namespace": registry.namespace_for(repo),
        "registry_relpath": registry.relpath(repo, path),
        "registry_exists": Path(path).exists(),
        "generated_reldir": registry.GENERATED_RELDIR,
        "scrape_reldir": render.SCRAPE_RELDIR,
        "engines": engines.catalog(),
        "grades": list(registry.GRADES),
        "limits": {"max_targets": registry.MAX_TARGETS, "max_extra_labels": registry.MAX_LABELS,
                   "replicas": render.REPLICAS},
        "ownership_labels": {"managed-by": render.MANAGED_BY, "dbops-source": render.SOURCE},
        "custom_metrics": {"supported": False, "tiers": [], "refused_fields":
                           list(registry.CUSTOM_TIER_KEYS),
                           "note": planner.CUSTOM_TIER_NOTE},
        "grade_effect": {"base_collection": "every grade, including 'none', is collected",
                         "custom_tiers": "not wired for manual targets",
                         "policy": render.SCRAPE_GRADE_POLICY},
        "probes": {"policy": engines.PROBE_POLICY},
        "scrape": {"label_contract": list(render.SCRAPE_LABEL_CONTRACT),
                   "optional_labels": list(render.SCRAPE_LABELS_OPTIONAL),
                   "interval_injection": render.SCRAPE_INTERVAL_INJECTION,
                   "jobs": dict((name, render.scrape_job_name(name))
                                for name in engines.SUPPORTED),
                   "wiring": dict((name, registry.scrape_wiring_evidence(
                       repo, render.scrape_job_name(name),
                       fragment_relpath=render.scrape_relpath(name)))
                       for name in engines.SUPPORTED)},
        "tls_prerequisites": planner.TLS_CA_NOTE,
        "notes": [planner.SCRAPE_WIRING_NOTE, planner.DAILY_EXCLUSION_NOTE,
                  planner.RETIREMENT_EXCLUSION_NOTE, planner.CUSTOM_TIER_NOTE,
                  planner.AWS_IDENTITY_NOTE, planner.TLS_CA_NOTE],
    }


def list_targets(repo, *, registry_file=None) -> list:
    """Registry entries in the console's flat section shape."""
    loaded = registry.load(repo, registry_file)
    rows = []
    for target in loaded["targets"]:
        names = render.names(target)
        rows.append({"id": target["id"], "engine": target["engine"], "host": target["host"],
                     "port": target["port"], "database": target.get("database") or "",
                     "secret_name": (target.get("secret") or {}).get("name") or "",
                     "grade": target["grade"], "status": "registered_local",
                     "exporter_deployment": names["deployment"]})
    return rows


def validate_target(repo, target, *, registry_file=None, snapshot=None) -> dict:
    loaded = registry.load(repo, registry_file)
    return planner.validate_target(repo, target, existing=loaded["targets"], snapshot=snapshot)


def plan_register(repo, target, *, reason="", snapshot=None, registry_file=None) -> dict:
    return planner.plan_register(repo, target, reason=reason, snapshot=snapshot,
                                 registry_file=registry_file)


def plan_remove(repo, target_id, *, reason="", snapshot=None, defer=False, registry_file=None,
                operator="") -> dict:
    return planner.plan_remove(repo, target_id, reason=reason, snapshot=snapshot, defer=defer,
                               registry_file=registry_file, operator=operator)


def rollback_payload(repo, target_id, *, registry_file=None) -> dict:
    return planner.rollback_payload(repo, target_id, registry_file=registry_file)


def plan(repo, payload, *, reason="", snapshot=None, registry_file=None, operator="") -> dict:
    """Dispatch the console's targets change payload."""
    from .errors import ManualTargetError, REASON_INVALID_INPUT
    if not isinstance(payload, dict):
        raise ManualTargetError(REASON_INVALID_INPUT, "the targets payload must be a mapping")
    operation = str(payload.get("operation") or "").strip()
    if operation == "register":
        return plan_register(repo, payload.get("target"), reason=reason, snapshot=snapshot,
                             registry_file=registry_file)
    if operation == "remove":
        target = payload.get("target")
        target_id = target if isinstance(target, str) else (target or {}).get("id")
        return plan_remove(repo, target_id or payload.get("id"), reason=reason, snapshot=snapshot,
                           defer=bool(payload.get("defer")), registry_file=registry_file,
                           operator=operator)
    raise ManualTargetError(REASON_INVALID_INPUT,
                            "operation %r is not supported (register or remove)" % operation)


def apply_plan(plan_dict, *, runner=None, approve: bool = False, enable_live: bool = False,
               enable_live_writes: bool = False, write_local: bool = False, repo=None) -> dict:
    """Apply a plan through an injected runner. No runner is ever constructed here.

    With ``runner=None`` this raises ``ApplyBlocked`` before any call, which is why the default
    path of every caller - console, CLI, Service.deploy - is a plan, not an apply.
    """
    from . import apply as applier
    return applier.apply_plan(plan_dict, runner=runner, approve=approve,
                              enable_live=enable_live, enable_live_writes=enable_live_writes,
                              write_local=write_local, repo=repo)


def write_plan_files(plan_dict, *, repo=None, yes: bool = False) -> dict:
    """Write a plan's file_plans locally. ``yes`` must be an explicit, recorded approval."""
    from . import apply as applier
    return applier.write_files(plan_dict, repo=repo, yes=yes)


# A saved publication binds the canonical target AND every generated artifact to the approval.
# It deliberately excludes timestamps, before_text and create/update mode: after saving, the
# same target is an update in the registry even when the approved operation was create.
def publication_digest(plan_dict, *, kube_binding=None) -> str:
    import hashlib
    import json
    if plan_dict.get("schema") != "dbops-manual-plan/1" or plan_dict.get("operation") != "register":
        raise ValueError("not a manual registration plan")
    files = [{"path": row["path"], "after_text": row["after_text"],
              "action": row.get("action", "write")} for row in plan_dict["file_plans"]]
    body = {"target": plan_dict["target"], "namespace": plan_dict["namespace"],
            "files": sorted(files, key=lambda row: row["path"]),
            "kube": publication_context(plan_dict["repo"]) if kube_binding is None else kube_binding}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def saved_publication_plan(repo, target_id, digest, *, kube_binding=None) -> dict:
    """Read only approved, saved artifacts. No arbitrary plan/path or cluster client is accepted."""
    import re
    if not isinstance(target_id, str) or not registry.DNS1123_LABEL.fullmatch(target_id):
        raise ValueError("invalid saved target id")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid saved publication digest")
    loaded = registry.load(repo)
    target = next((row for row in loaded["targets"] if row["id"] == target_id), None)
    if target is None:
        raise ValueError("saved manual target is absent")
    result = plan_register(repo, target)
    if not result["applyable"] or publication_digest(result, kube_binding=kube_binding) != digest:
        raise ValueError("saved manual target differs from the approved publication")
    root = registry.repo_root(repo).resolve()
    for row in result["file_plans"]:
        path = root / row["path"]
        for parent in (path, *path.parents):
            if parent == root:
                break
            if parent.is_symlink():
                raise ValueError("saved publication symlinks are refused")
        try:
            path.resolve().relative_to(root)
        except ValueError:
            raise ValueError("saved publication artifact escapes the repository") from None
        if not path.is_file() or path.read_text(encoding="utf-8") != row["after_text"]:
            raise ValueError("saved publication artifacts differ from the approval")
    result["publication_digest"] = digest
    return result


def publication_installation(repo) -> dict:
    """Exact EKS identity from the saved installer config, not an ambient AWS default."""
    import re
    import yaml
    root = registry.repo_root(repo).resolve()
    path = root / "config.yaml"
    if path.is_symlink() or not path.is_file():
        raise ValueError("saved installer configuration is required")
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        value = {"cluster": config["eks"]["cluster_name"],
                 "region": config["aws_region"], "account_id": config["aws_account_id"]}
        patterns = {"cluster": r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}",
                    "region": r"[a-z]{2}(?:-[a-z]+)+-[0-9]", "account_id": r"[0-9]{12}"}
        if any(not isinstance(value[k], str) or not re.fullmatch(patterns[k], value[k]) for k in value):
            raise ValueError()
    except Exception:
        raise ValueError("saved installer cluster/account/region identity is invalid") from None
    return value


def publication_context(repo) -> dict:
    """Reuse the shared local-only kubeconfig identity validator. Missing proof never enables live."""
    import importlib.util
    import hashlib
    import sys
    path = registry.repo_root(repo).resolve() / "scripts/lib/dbops_scrape_publication.py"
    if not (registry.repo_root(repo) / "config.yaml").is_file():
        return {"status": "unavailable"}
    try:
        spec = importlib.util.spec_from_file_location("_manual_scrape_" + hashlib.sha256(str(path).encode()).hexdigest()[:16], path)
        module = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(path.parent))
        try:
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(path.parent))
        result = module.kube_binding(publication_installation(repo))
        return dict(result, status="bound")
    except Exception:
        return {"status": "unavailable"}
