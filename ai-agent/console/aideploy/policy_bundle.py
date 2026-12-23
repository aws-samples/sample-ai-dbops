"""Approved activity-policy snapshot for explicit, bound AI executor deployments."""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

POLICY_REL = "central-console/config/activity-policies.json"
MARKER = "central-binding.json"
SHA256 = re.compile(r"[0-9a-f]{64}")


class PolicyBundleError(Exception):
    pass


def bound_workspace(state_dir, expected_workspace=None, installer_data=None):
    if not expected_workspace:
        return None
    state = Path(state_dir).resolve()
    root = state.parent
    if state.name != "ai-deploy" or not installer_data or Path(installer_data).resolve() != root / "installer":
        return None
    marker = Path(installer_data) / MARKER
    if marker.is_symlink() or not marker.is_file():
        return None
    try:
        doc = json.loads(marker.read_text(encoding="utf-8"))
        workspace = Path(doc["workspace"])
        if doc["version"] != 1 or set(doc) != {"version", "workspace"} or not workspace.is_absolute():
            return None
        if workspace.resolve() != Path(expected_workspace).resolve():
            return None
        return workspace.resolve()
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _release_root():
    return Path(__file__).resolve().parents[3]


def _policy_module():
    release = _release_root()
    base = release / "central-console" / "dbops_console"
    name = "_ai_deploy_console_" + hashlib.sha256(str(release).encode()).hexdigest()[:16]
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, base / "__init__.py", submodule_search_locations=[str(base)])
        if spec is None or spec.loader is None:
            raise PolicyBundleError("중앙 정책 검증 모듈을 읽을 수 없습니다.")
        package = importlib.util.module_from_spec(spec)
        sys.modules[name] = package
        spec.loader.exec_module(package)
    return importlib.import_module(name + ".activity_policies")


def approved_bytes(repo, state_dir, previous_bundled=False):
    """An approved, validated byte snapshot or None only when no policy has ever been approved/bundled."""
    database = Path(state_dir).resolve().parent / "central" / "console.sqlite3"
    source = Path(repo) / POLICY_REL
    if database.is_symlink() or (database.exists() and not database.is_file()):
        raise PolicyBundleError("중앙 승인 기록을 확인할 수 없습니다.")
    if source.is_symlink():
        raise PolicyBundleError("중앙 정책 파일이 일반 파일이 아닙니다.")
    if not database.exists():
        if previous_bundled or source.exists():
            raise PolicyBundleError("기존 번들 또는 저장 정책의 중앙 승인 기록이 없습니다.")
        return None
    try:
        with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True, timeout=5) as db:
            approved_hash = _policy_module().latest_approved_hash(db)
    except (sqlite3.Error, ValueError, OSError) as error:
        raise PolicyBundleError("중앙 정책 승인 기록 재검증에 실패했습니다.") from error
    if approved_hash is None:
        if previous_bundled or source.exists():
            raise PolicyBundleError("기존 번들 또는 저장 정책의 승인 해시가 없습니다.")
        return None
    try:
        if source.is_symlink() or not source.is_file():
            raise ValueError("not an ordinary file")
        module = _policy_module()
        raw = source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != approved_hash:
            raise ValueError("approved hash differs")
        release = _release_root()
        for env_name in (module.DC.DATA_ENV, module.OVERLAY_ENV):
            configured = os.environ.get(env_name)
            if configured and not Path(configured).resolve().is_relative_to(release):
                raise ValueError("external policy dependency override")
        snapshot, catalog, _, _, decisions, _, release_orphans = module._evaluate(release)
        if release_orphans:
            raise ValueError("release activity policy is invalid")
        validated = {**snapshot, "config_raw": raw}
        workspace_orphans = []
        module._config(release, validated, catalog["_index"], decisions, workspace_orphans)
        if workspace_orphans:
            raise ValueError("unrecognized policy records")
        module._confirm(release, snapshot)
        module.ai_bridge.console_policy_module(release).load_activity_modes(source)
        if hashlib.sha256(source.read_bytes()).hexdigest() != approved_hash:
            raise ValueError("file changed during validation")
        with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True, timeout=5) as db:
            if module.latest_approved_hash(db) != approved_hash:
                raise ValueError("approval changed during validation")
    except Exception as error:
        raise PolicyBundleError("승인된 정책 파일 재검증에 실패했습니다. 실행기 갱신을 거부합니다.") from error
    return raw


def save_snapshot(state_dir, request_id, raw):
    if not re.fullmatch(r"[0-9a-f]{32}", request_id) or not isinstance(raw, bytes):
        raise PolicyBundleError("정책 스냅샷 요청 형식이 올바르지 않습니다.")
    folder = Path(state_dir).resolve() / "policy-requests"
    if folder.is_symlink():
        raise PolicyBundleError("정책 스냅샷 폴더가 심볼릭 링크입니다.")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    destination = folder / f"{request_id}.json"
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    return hashlib.sha256(raw).hexdigest()


def latest_hash(repo, state_dir):
    database = Path(state_dir).resolve().parent / "central" / "console.sqlite3"
    if database.is_symlink() or not database.is_file():
        return None, "unavailable"
    try:
        with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True, timeout=5) as db:
            result = _policy_module().latest_approved_hash(db)
        if result is not None and not SHA256.fullmatch(result):
            return None, "unavailable"
        return result, "ok"
    except (Exception, SystemExit):
        return None, "unavailable"


def bundle_status(repo, state_dir, executor, record, owned, active=False):
    unavailable = {"status": "unavailable", "sha256": None, "deployed_at": None}
    try:
        root = Path(state_dir).resolve().parent
        if bound_workspace(state_dir, repo, root / "installer") is None:
            return unavailable
        approved_hash, journal_status = latest_hash(repo, state_dir)
        source = Path(repo) / POLICY_REL
        recorded_bundle = (record or {}).get("activity_policy_bundle")
        live_bundle = (executor or {}).get("parameters", {}).get("ActivityPolicyBundled") == "yes"
        if journal_status != "ok":
            database = Path(state_dir).resolve().parent / "central" / "console.sqlite3"
            if not database.exists() and not database.is_symlink() and not source.exists() and not source.is_symlink() \
                    and not recorded_bundle and not live_bundle:
                return {"status": "none", "sha256": None, "deployed_at": None}
            return unavailable
        if approved_hash is None:
            if source.exists() or source.is_symlink() or recorded_bundle or live_bundle:
                return unavailable
            return {"status": "none", "sha256": None, "deployed_at": None}
        if hashlib.sha256(approved_bytes(repo, state_dir, previous_bundled=True)).hexdigest() != approved_hash:
            return unavailable
        if latest_hash(repo, state_dir) != (approved_hash, "ok") or \
                hashlib.sha256(source.read_bytes()).hexdigest() != approved_hash:
            return unavailable
        waiting = {"status": "redeploy_required", "sha256": approved_hash, "deployed_at": None}
        if executor is None or executor.get("parameters", {}).get("ActivityPolicyBundled") in (None, "", "no"):
            if (record or {}).get("activity_policy_bundle"):
                return unavailable
            return waiting
        if executor.get("parameters", {}).get("ActivityPolicyBundled") != "yes":
            return unavailable
        bundle = (record or {}).get("activity_policy_bundle")
        if not isinstance(bundle, dict):
            return unavailable
        code_key = bundle.get("code_key")
        if not isinstance(code_key, str) or not re.fullmatch(r"executor/code/dbops-executor-[0-9a-f]{32}-[0-9a-f]{12}\.zip", code_key):
            return unavailable
        if not owned or active or record.get("phase") != "deployed" or \
                (record.get("stack_ids") or {}).get("executor") != executor.get("stack_id") or \
                (executor.get("parameters") or {}).get("CodeKey") != code_key or \
                not isinstance(bundle.get("deployed_at"), str) or not bundle["deployed_at"]:
            return unavailable
        if not isinstance(bundle.get("sha256"), str) or not SHA256.fullmatch(bundle["sha256"]):
            return unavailable
        if bundle["sha256"] != approved_hash:
            return waiting
        return {"status": "deployed", "sha256": approved_hash, "deployed_at": bundle["deployed_at"]}
    except (Exception, SystemExit):
        return unavailable
