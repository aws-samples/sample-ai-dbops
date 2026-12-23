"""Publish an approved saved manual target through the official, fixed CLI only."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import targets
from .collection import safe_repo_path

DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
ID_RE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?\Z")
NOTE_PENDING = "Exporter와 스크레이프 구성을 게시했습니다. 실제 up·인증·TLS 연결은 아직 검증하지 않았습니다."
NOTE_FAILED = "운영 반영 또는 읽기 검증 실패. 부분 반영 가능성이 있으므로 실제 상태를 확인하기 전 자동 재시도하지 마세요."
KINDS = ("configmaps", "deployments", "services", "poddisruptionbudgets")
NAME_RE = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?\Z")
STAGES = ("preflight", "apply_owned", "apply_unknown")


def _resource(row):
    if isinstance(row, dict) and row.get("kind") in KINDS and isinstance(row.get("name"), str) \
            and NAME_RE.fullmatch(row["name"]):
        return {"kind": row["kind"], "name": row["name"]}
    return None


def _resources(rows):
    """CLI 결과의 객체 목록은 kind/name 형식 검사를 모두 통과할 때만 남긴다(출력 원문 저장 금지)."""
    if not isinstance(rows, list) or len(rows) > 16:
        return None
    clean = [_resource(row) for row in rows]
    return None if any(row is None for row in clean) else clean


def _names(rows):
    return ", ".join("%s/%s" % (row["kind"], row["name"]) for row in rows) or "없음"


def _progress(body):
    """실패한 게시가 어디까지 썼는지: 확인된 형식만 표시하고, 모르면 모른다고 적는다."""
    if not isinstance(body, dict) or body.get("schema") != "dbops-manual-publication-result/1" \
            or body.get("status") != "failed" or body.get("failed_stage") not in STAGES:
        return {"failed_stage": "apply_unknown"}, \
            "Exporter 객체 반영 범위를 확인할 수 없습니다. 클러스터에서 직접 확인하세요."
    stage = body["failed_stage"]
    if stage == "preflight":
        if body.get("applied_resources") == []:
            return {"failed_stage": stage, "applied_resources": []}, \
                "이번 시도는 Exporter 객체를 쓰기 전에 거부됐습니다. 이번 시도로 클러스터에 쓴 객체는 없습니다."
    elif stage == "apply_owned":
        applied = _resources(body.get("applied_resources"))
        rest = _resources(body.get("not_attempted_resources"))
        uncertain = _resource(body.get("uncertain_resource"))
        if applied is not None and rest is not None and uncertain is not None:
            fields = {"failed_stage": stage, "applied_resources": applied,
                      "uncertain_resource": uncertain, "not_attempted_resources": rest}
            if not applied:
                return fields, "첫 Exporter 객체 쓰기에서 실패했습니다. 확인된 반영: 없음 · 상태 불확실(실패): %s · 시도 안 함: %s" % (
                    _names([uncertain]), _names(rest))
            return fields, "Exporter 객체 일부만 반영됐습니다. 반영됨: %s · 상태 불확실(실패): %s · 시도 안 함: %s" % (
                _names(applied), _names([uncertain]), _names(rest))
    return {"failed_stage": "apply_unknown"}, \
        "Exporter 객체 반영 범위를 확인할 수 없습니다. 클러스터에서 직접 확인하세요."


def argv_for(target_id, digest):
    if not isinstance(target_id, str) or not ID_RE.fullmatch(target_id) \
            or not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ValueError("수동 대상 게시 식별자가 올바르지 않습니다.")
    return ["python3", "scripts/dbops-manual-target.py", "publish-saved", "--id", target_id,
            "--digest", digest, "--approve", "--enable-live", "--enable-live-writes"]


def attach(repo, payload, files, meta, raw_plan):
    # The uninstalled checkout keeps its existing local-only plan contract.
    if not safe_repo_path(repo, "config.yaml").is_file():
        return meta
    api = targets._library(repo)
    if api.publication_context(repo).get("status") != "bound":
        return dict(meta, live_supported=False, requires_redeploy=True,
                    notes=list(meta.get("notes") or []) + [
                        "명시된 설치 kubeconfig·context·서버·CA를 확인하지 못해 로컬 저장만 가능합니다. 접속 설정을 만든 뒤 새 초안을 작성하세요."])
    from . import exclusion_publication
    lib = exclusion_publication._library(repo)
    binding = lib.source_binding(repo, files)
    lib._configuration(repo)
    if raw_plan["namespace"] != lib.NAMESPACE:
        raise ValueError("수동 대상과 스크레이프 게시 네임스페이스가 다릅니다.")
    api.publication_installation(repo)
    digest = api.publication_digest(raw_plan)
    out = dict(meta, live_supported=True, requires_redeploy=False)
    out["source_bindings"] = {"scrape": binding}
    out["publish"] = {"schema": "dbops-manual-publication/1", "target_id": raw_plan["target_id"],
                      "engine": raw_plan["engine"], "namespace": raw_plan["namespace"],
                      "digest": digest, "argv": argv_for(raw_plan["target_id"], digest),
                      "engines": [raw_plan["engine"]],
                      "commands": [" ".join(argv_for(raw_plan["target_id"], digest))],
                      "verify": ["정확 소유권·UID/resourceVersion 확인 후 쓰기, 스크레이프 게시·읽기 검증"]}
    out["notes"] = list(out.get("notes") or []) + [
        "운영 반영은 승인 저장한 대상 하나의 Exporter만 변경하고 기존 Secret은 수정하지 않습니다.",
        "이후 저장된 전체 수동 대상·제외 설정의 스크레이프 구성을 별도 게시합니다."]
    return out


def _check_saved(repo, change):
    publish = (change.get("plan") or {}).get("publish") or {}
    if change.get("section") != "target_registration" or change.get("status") != "saved_local" \
            or not change.get("approved_by") or not change.get("approved_at") \
            or publish.get("schema") != "dbops-manual-publication/1":
        raise ValueError("승인 후 저장 완료된 수동 등록만 게시할 수 있습니다.")
    argv = argv_for(publish.get("target_id"), publish.get("digest"))
    if argv != publish.get("argv"):
        raise ValueError("승인된 고정 실행 명령이 다릅니다.")
    api = targets._library(repo)
    plan = api.saved_publication_plan(repo, publish["target_id"], publish["digest"])
    if plan["engine"] != publish.get("engine") or plan["namespace"] != publish.get("namespace"):
        raise ValueError("승인된 엔진 또는 네임스페이스가 다릅니다.")
    if not change.get("files"):
        raise ValueError("승인된 생성 파일이 없습니다.")
    expected = {row["path"]: row["after_text"] for row in plan["file_plans"]}
    actual = {row["path"]: row["after_text"] for row in change["files"]}
    if expected != actual:
        raise ValueError("승인된 생성 파일 집합이 다릅니다.")
    for relative, text in actual.items():
        path = safe_repo_path(repo, relative)
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            raise ValueError("저장 후 생성 파일이 달라졌습니다.")
    from . import exclusion_publication
    lib = exclusion_publication._library(repo)
    approved = (change["plan"].get("source_bindings") or {}).get("scrape")
    if not approved or approved != lib.source_binding(repo):
        raise ValueError("승인된 스크레이프 소스가 달라졌습니다.")
    lib._configuration(repo)
    api.publication_installation(repo)
    return publish, argv


def execute(repo, change, runner):
    """The Service calls this only after its own live gate and Store.begin_deploy."""
    try:
        publish, argv = _check_saved(repo, change)
    except Exception:
        return {"status": "not_executed", "steps": [], "readback": [],
                "notes": ["승인 저장된 대상·생성 파일과 현재 소스가 달라 실행하지 않았습니다."]}
    steps, readback = [], []
    applied, exporter_note = None, None
    try:
        result = runner(argv, cwd=str(Path(repo).resolve()), timeout=300)
        code = result.get("returncode") if isinstance(result, dict) else None
        try:
            body = json.loads(result.get("stdout") or "") if isinstance(result, dict) else {}
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        ok = code == 0 \
            and body.get("schema") == "dbops-manual-publication-result/1" \
            and body.get("status") == "published_pending" \
            and body.get("target_id") == publish["target_id"] \
            and body.get("digest") == publish["digest"] \
            and body.get("exporter_applied") is True
        step = {"id": "manual-exporter", "kind": "publish", "argv": argv, "returncode": code, "ok": ok}
        steps.append(step)
        if not ok:
            progress, note = _progress(body if code != 0 else {})
            step["detail"] = note
            return {"status": "failed", "steps": steps, "readback": readback,
                    "notes": [NOTE_FAILED, note], **progress}
        applied = _resources(body.get("applied_resources"))
        exporter_note = "Exporter 객체 반영됨: %s" % _names(applied) if applied else None
        if exporter_note:
            step["detail"] = exporter_note
        # Revalidate again after the exporter command, before publishing shared scrape sources.
        _check_saved(repo, change)
        from . import exclusion_publication
        scrape = exclusion_publication.publish_current(repo, runner, "console-" + publish["digest"][:32],
            expected_sha256=change["plan"]["source_bindings"]["scrape"]["sha256"])
        # Never persist stdout/stderr, arbitrary runner error detail, target DSNs or Secret data.
        for group in ("steps", "readback"):
            for row in scrape.get(group) or []:
                clean = {key: row[key] for key in ("id", "kind", "argv", "returncode", "ok") if key in row}
                (steps if group == "steps" else readback).append(clean)
        if scrape.get("status") not in ("verified", "published_pending"):
            raise ValueError("scrape publication failed")
        return {"status": "published_pending", "steps": steps, "readback": readback,
                "target_id": publish["target_id"], "exporter_applied": True,
                "scrape_published": True, "collector_verified": False, "notes": [NOTE_PENDING],
                **({"applied_resources": applied} if applied else {})}
    except Exception:
        exporter_done = bool(steps) and steps[0].get("ok") is True
        notes = [NOTE_FAILED]
        if exporter_done:
            notes.append("Exporter 게시는 끝났고 그 뒤 스크레이프 게시 또는 재검증에서 실패했습니다. "
                         + (exporter_note if exporter_note else "Exporter 객체 목록은 CLI 결과에 없습니다."))
        else:
            notes.append("Exporter 객체 반영 범위를 확인할 수 없습니다. 클러스터에서 직접 확인하세요.")
        return {"status": "failed", "steps": steps, "readback": readback, "notes": notes,
                **({"exporter_applied": True} if exporter_done else {"failed_stage": "apply_unknown"}),
                **({"applied_resources": applied} if exporter_done and applied else {})}
