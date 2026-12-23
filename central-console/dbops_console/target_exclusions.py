"""Console adapter for per-target real-time monitoring exclusions (section ``target_exclusions``).

Pure read/plan over ``scripts/lib/dbops_target_exclusions.py``: nothing is written here and no
cluster, AWS or database call happens. The approved overlay is consumed by the deploy script
(deploy.sh, or installer/deploy.sh in a root without one) at the next deployment, never live, and
only when that script carries the apply hook; it only drops the target from the scrape jobs
that script renders: exporters keep querying the DB (readinessProbe /metrics) and annotation-based
scrape paths are untouched, which the notes shown with every plan say.
"""
import hashlib
import importlib.util
from pathlib import Path

from .errors import ConsoleError

SECTION = "target_exclusions"
OPERATIONS = ("exclude", "include")
LIBRARY_RELPATH = "scripts/lib/dbops_target_exclusions.py"
_HOOK_MARKER = 'scripts/lib/dbops_target_exclusions.py" apply'
HOOK_TOKEN = _HOOK_MARKER


def _library(repo):
    path = Path(repo).resolve() / LIBRARY_RELPATH
    if not path.is_file():
        raise ConsoleError("exclusions_unavailable", "감시 제외 라이브러리가 없습니다: %s" % LIBRARY_RELPATH, 503)
    name = "dbops_target_exclusions_" + hashlib.sha256(str(path).encode()).hexdigest()[:16]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _read_overlay(repo, lib):
    path = Path(repo).resolve() / lib.OVERLAY_RELPATH
    if not path.exists():
        return None
    raw = path.read_bytes()
    if len(raw) > lib.MAX_OVERLAY_BYTES:
        raise lib.ExclusionError("제외 설정 파일이 너무 큽니다.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise lib.ExclusionError("제외 설정 파일이 UTF-8 이 아닙니다.") from None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _hook_present(raw):
    """A comment that mentions the consumer is not a consumer: only an executed line counts."""
    text = raw.decode("utf-8", "replace")
    return any(HOOK_TOKEN in line and not line.lstrip().startswith("#") for line in text.splitlines())


def _deploy_binding(repo, lib):
    root = Path(repo).resolve()
    script = "deploy.sh" if (root / "deploy.sh").exists() else "installer/deploy.sh"
    path = root / script
    try:
        raw = path.read_bytes() if path.is_file() else b""
        library = (root / LIBRARY_RELPATH).read_bytes()
    except OSError:
        raw, library = b"", b""
    binding = {"deploy_script": script, "deploy_script_sha256": _sha(raw) if raw else None,
               "wired": _hook_present(raw), "library_sha256": _sha(library) if library else None}
    binding["variant"] = "production"
    binding["deploy_cluster"] = None
    config = root / "config.yaml"
    if config.is_file():
        import yaml
        try:
            doc = yaml.safe_load(config.read_text(encoding="utf-8"))
            value = ((doc or {}).get("eks") or {}).get("cluster_name")
            if isinstance(value, str) and lib.CLUSTER_RE.fullmatch(value):
                binding["deploy_cluster"] = value
        except (yaml.YAMLError, AttributeError, OSError, UnicodeDecodeError):
            pass
    return binding


def read(repo):
    lib = _library(repo)
    out = {"schema": lib.SCHEMA, "path": lib.OVERLAY_RELPATH, "status": "invalid", "entries": [],
           "error": None, "effect": lib.EFFECT, "notes": list(lib.NOTES),
           "consumer": _deploy_binding(repo, lib)}
    try:
        entries = lib.parse_overlay(_read_overlay(repo, lib))
    except (lib.ExclusionError, OSError) as exc:
        out["error"] = str(exc)[:1000] if isinstance(exc, lib.ExclusionError) else "제외 설정 파일을 읽지 못했습니다."
        return out
    out["status"] = "ok" if entries else "empty"
    out["entries"] = [{"key": lib.key(e), "selector": e} for e in entries]
    return out


def _manual_ids(repo):
    from . import targets
    try:
        rows = targets.list_targets(repo)
    except ValueError as exc:
        raise ConsoleError("manual_registry_unavailable",
                           "수동 대상 등록부를 읽지 못해 제외 범위를 확인할 수 없습니다: %s" % str(exc)[:300], 409) from None
    return {(r.get("engine"), r.get("id")) for r in rows}


REDIS_FAMILY = ("redis", "valkey")


def _registered_manual(repo, selector):
    """The selector bound to the registry's exact engine. Inventory reports Valkey under the
    redis family; the manual job labels it db_engine=valkey, so the stored scope must too."""
    ids = _manual_ids(repo)
    if (selector["engine"], selector["instance"]) in ids:
        return selector
    if selector["engine"] in REDIS_FAMILY:
        matches = [e for e in REDIS_FAMILY if (e, selector["instance"]) in ids]
        if len(matches) == 1:
            return dict(selector, engine=matches[0])
    raise ConsoleError("target_not_found", "수동 등록부에 같은 engine/id 대상이 없습니다.", 404)


def plan(repo, payload):
    lib = _library(repo)
    if not isinstance(payload, dict) or set(payload) != {"operation", "selector"} \
            or payload.get("operation") not in OPERATIONS:
        raise ConsoleError("invalid_exclusion_operation", "operation(exclude|include)과 selector 만 입력하세요.")
    try:
        selector = lib.normalize_selector(payload["selector"])
    except lib.ExclusionError as exc:
        raise ConsoleError("invalid_selector", str(exc)[:1000]) from None
    try:
        before = _read_overlay(repo, lib)
        entries = lib.parse_overlay(before)
    except (lib.ExclusionError, OSError) as exc:
        raise ConsoleError("exclusions_invalid", "기존 제외 설정이 손상되어 변경하지 않습니다: %s" % str(exc)[:900], 409) from None
    binding = _deploy_binding(repo, lib)
    if not binding["wired"]:
        raise ConsoleError("exclusions_unwired", "%s 에 감시 제외 적용 단계가 없어 저장해도 반영되지 않습니다." % binding["deploy_script"], 409)
    k = lib.key(selector)
    current = {lib.key(e): e for e in entries}
    operation = payload["operation"]
    if operation == "exclude":
        if k in current:
            raise ConsoleError("exclusion_exists", "이미 감시 제외된 대상입니다.", 409)
        if selector["source"] == lib.SOURCE_AWS and binding["variant"] == "production":
            if binding["deploy_cluster"] is None:
                raise ConsoleError("deploy_cluster_unknown", "config.yaml eks.cluster_name 을 확인할 수 없어 범위를 판정할 수 없습니다.", 409)
            if selector["cluster"] != binding["deploy_cluster"]:
                raise ConsoleError("cluster_mismatch", "이 배포의 클러스터(%s)가 아닌 대상입니다." % binding["deploy_cluster"], 409)
        if selector["source"] == lib.SOURCE_MANUAL:
            selector = _registered_manual(repo, selector)
            k = lib.key(selector)
            if k in current:
                raise ConsoleError("exclusion_exists", "이미 감시 제외된 대상입니다.", 409)
        after_entries = entries + [selector]
    else:
        if k not in current:
            raise ConsoleError("exclusion_not_found", "감시 제외 목록에 없는 대상입니다.", 404)
        after_entries = [e for e in entries if lib.key(e) != k]
    after = lib.render_overlay(after_entries)
    files = [{"path": lib.OVERLAY_RELPATH, "before_text": before, "after_text": after}]
    previous = {"operation": "include" if operation == "exclude" else "exclude", "selector": selector}
    meta = {"live_supported": False, "requires_redeploy": True, "effect": lib.EFFECT, "operation": operation,
            "key": k, "selector": selector, "notes": list(lib.NOTES),
            "source_bindings": {k2: binding[k2] for k2 in ("deploy_script", "deploy_script_sha256", "wired",
                                                           "library_sha256", "variant", "deploy_cluster")}}
    return files, previous, meta
