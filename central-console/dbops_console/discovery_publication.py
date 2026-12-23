"""Publish approved central auto-discovery settings through the official fixed CLI only.

attach  -> adds plan.publish (engines/namespace/commands/verify + digest/argv/kubeconfig binding) for a
           bound production overlay change, or keeps the draft local-only when it cannot be published.
execute -> re-checks the saved change against the current sources and local kubeconfig binding, calls
           the fixed CLI once through the runner and keeps only a sanitized, contract-checked result.

The CLI (scripts/central-target-sync.py) is loaded by path so the digest and argv are computed by one
implementation. No kubectl/AWS/database call happens in this module. Nothing here deletes, scales or
restarts an exporter, Secret or service database.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from . import binding, environment, settings
from .collection import ConfigError, load_repo_module, safe_repo_path
from .errors import ConsoleError

CLI_REL = "scripts/central-target-sync.py"
OVERLAY_REL = environment.DISCOVERY_OVERRIDE
PLAN_SCHEMA = "dbops-discovery-publication/1"
RESULT_SCHEMA = "dbops-discovery-publication-result/1"
KINDS = frozenset({"monitoring", "scope"})
EXIT = {"published_pending": 0, "not_executed": 2, "failed": 1}
IDENT_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")
ENGINE_RE = re.compile(r"[a-z]{2,16}\Z")
JOB_RE = re.compile(r"db-discovery-(?:validate|apply)-[0-9]{10,}\Z")
CM_RE = re.compile(r"[a-z0-9][a-z0-9.-]{0,100}\Z")
RESOURCE_RE = re.compile(r"(?:deployment|service)/[a-z0-9][a-z0-9.-]{0,252}\Z")
HEX64_RE = re.compile(r"[0-9a-f]{64}\Z")

NOTE_SCOPE = ("변경 범위는 신규 발견 대상(엔진·계정·개별 제외)입니다. 이 게시는 Exporter·Secret·서비스 DB를 삭제·중지·재시작·"
              "scale-to-zero 하지 않으며 이미 실행 중인 Exporter와 수집은 그대로 계속됩니다. 이미 수집 중인 대상의 "
              "수집 중단은 별도 스크레이프 게시로만 제어합니다.")
NOTE_TARGET = ("승인 후 저장하면 기존 db-discovery CronJob의 ConfigMap db-discovery-config(엔진·계정·제외 3개 키)만 갱신하고 "
               "검증 전용 Job과 반영 Job으로 확인합니다. CronJob·ConfigMap이 없으면 새로 만들지 않고 not_executed 로 끝납니다.")
NOTE_KUBE = ("게시는 승인 시점의 kubeconfig context 이름·API 서버 URL·CA SHA-256과 실행 직전 값이 같을 때만 실행됩니다. "
             "다른 호스트·다른 kubeconfig에서는 실행하지 않으며 새 초안이 필요합니다.")
NOTE_NONE = ("모든 엔진을 끄면 enabled_engines 를 'none' 토큰으로 게시합니다(빈 값은 '전체'라서 쓰지 않습니다). "
             "클러스터의 discovery.sh가 none을 지원하지 않으면 실행하지 않습니다.")
NOTE_ORACLE = "Oracle은 자동발견을 지원하지 않아 발견 엔진 목록에서 제외합니다. Oracle 토글은 수동·정적 스크레이프 제어에만 쓰입니다."
NOTE_PENDING = ("ConfigMap readback과 검증 Job 성공까지만 확인했습니다. 신규 Exporter 기동·Prometheus up·실제 지표 수집은 "
                "검증하지 않았습니다.")
NOTE_FAILED = ("운영 반영 또는 읽기 검증 실패. 부분 반영 가능성이 있으므로 실제 상태를 확인하기 전 자동 재시도하지 마세요.")
NOTE_LOCAL = "로컬 파일 변경만 저장됩니다. 운영 게시는 이 변경에서 실행할 수 없으며 조건을 해결한 뒤 새 초안이 필요합니다."

REASONS = {
    "kubeconfig_missing": "kubeconfig 파일을 찾지 못했습니다.",
    "kubeconfig_invalid": "kubeconfig를 읽을 수 없습니다.",
    "kube_context_not_explicit": "kubeconfig current-context 가 명시되어 있지 않습니다.",
    "kube_context_invalid": "kubeconfig context 가 올바르지 않습니다.",
    "kube_cluster_invalid": "kubeconfig context 의 cluster 항목이 올바르지 않습니다.",
    "kube_server_invalid": "kubeconfig API 서버 주소가 https 형식이 아닙니다.",
    "kube_tls_verification_disabled": "kubeconfig가 TLS 검증을 끄고 있어 사용할 수 없습니다.",
    "kube_ca_missing": "kubeconfig에 클러스터 CA가 없습니다.",
    "kube_ca_invalid": "kubeconfig 클러스터 CA를 읽을 수 없습니다.",
    "kube_pin_missing": "설치 결속의 kube pin 파일을 찾지 못했습니다. 운영 게시를 실행하지 않습니다.",
    "kube_pin_invalid": "설치 결속의 kube pin 형식이 올바르지 않습니다. 운영 게시를 실행하지 않습니다.",
    "kube_pin_mismatch": "설치 결속의 kube pin이 kubeconfig와 다릅니다. 재바인딩 전에는 게시하지 않습니다.",
    "plan_unavailable": "게시 계획을 만들 수 없습니다.",
    "cli_unavailable": "게시 도구를 불러올 수 없습니다.",
    "config_required": "설치 config.yaml 이 필요합니다.",
    "config_invalid": "설치 config.yaml 을 해석할 수 없습니다.",
    "installation_binding_invalid": "설치 식별자(클러스터·계정·리전)를 확인할 수 없습니다.",
    "namespace_binding_mismatch": "배포 네임스페이스가 db-monitoring 이 아닙니다.",
    "overlay_missing": "중앙 discovery 덮어쓰기 파일이 없습니다.",
    "overlay_invalid": "중앙 discovery 덮어쓰기 파일이 올바르지 않습니다.",
    "invalid_exclusion_identifier": "제외 식별자 형식을 해석할 수 없습니다(평문 DB 식별자 또는 12자리계정:리전:식별자).",
    "scoped_exclusion_unmatched": "계정:리전:식별자 제외가 설정된 계정·리전과 맞지 않습니다. discovery.sh는 해당 제외를 적용할 수 없어 거부합니다.",
    "scoped_exclusion_not_exact": ("계정:리전:식별자 제외는 해당 계정이 그 리전 하나만 가질 때만 정확히 적용할 수 있습니다. "
                                 "discovery.sh는 계정별·전역 평문 식별자만 제외하므로 조용히 무효가 되지 않도록 거부합니다."),
    "approved_binding_changed": "승인 후 소스 또는 kubeconfig 바인딩이 달라졌습니다.",
    "sources_changed": "승인 후 설정 소스 또는 게시 코드가 달라졌습니다.",
    "kube_binding_changed": "승인 시점과 kubeconfig context·서버 URL·CA 해시가 다릅니다.",
    "cronjob_missing": "기존 db-discovery CronJob 이 없어 실행하지 않았습니다(새로 만들지 않음).",
    "cronjob_not_official": "db-discovery CronJob 이 공식 설치 형태가 아니어서 실행하지 않았습니다.",
    "cronjob_suspended": "db-discovery CronJob 이 중지(suspend) 상태라 활성화하지 않고 실행하지 않았습니다.",
    "discovery_job_active": "이미 실행 중인 자동 발견 Job 이 있어 실행하지 않았습니다.",
    "configmap_missing": "기존 db-discovery-config ConfigMap 이 없어 실행하지 않았습니다(새로 만들지 않음).",
    "configmap_not_official": "db-discovery-config 가 공식 소유 라벨·형태가 아니어서 실행하지 않았습니다.",
    "central_configmaps_missing": "활성화할 엔진의 중앙 수집기 ConfigMap 이 없어 실행하지 않았습니다.",
    "discovery_script_missing": "클러스터의 db-discovery-script 를 확인할 수 없어 실행하지 않았습니다.",
    "discovery_script_outdated": "클러스터의 discovery.sh 가 필요한 기능(none/계정별 제외)을 지원하지 않아 실행하지 않았습니다. 재설치가 필요합니다.",
    "configmap_patch_rejected": "ConfigMap 갱신이 거부되어(동시 변경 등) 아무것도 바꾸지 않았습니다.",
    "configmap_state_unknown": "ConfigMap 상태를 확인할 수 없습니다. 실제 값을 확인하세요.",
    "configmap_readback_mismatch": "ConfigMap 읽기 검증이 일치하지 않았습니다.",
    "validate_job_create_failed": "검증 Job 을 만들지 못했습니다.",
    "validate_job_failed": "검증 Job 이 실패했습니다.",
    "validate_job_timeout": "검증 Job 이 시간 안에 끝나지 않았습니다.",
    "validate_job_missing": "검증 Job 을 찾을 수 없습니다.",
    "config_restore_failed": "검증 실패 후 이전 설정 복원을 확인하지 못했습니다. ConfigMap 을 직접 확인하세요.",
    "reconcile_job_create_failed": "반영 Job 을 만들지 못했습니다.",
    "reconcile_job_failed": "반영 Job 이 실패했습니다. ConfigMap 은 검증된 새 값으로 유지됩니다.",
    "reconcile_job_timeout": "반영 Job 이 시간 안에 끝나지 않았습니다. ConfigMap 은 검증된 새 값으로 유지됩니다.",
    "reconcile_job_missing": "반영 Job 을 찾을 수 없습니다.",
    "exporters_changed_after_publication": "게시 뒤 기존 Exporter 변화(삭제·재생성·0 replicas)가 관찰되었습니다. 즉시 실제 상태를 확인하세요.",
    "final_readback_mismatch": "최종 읽기 검증이 일치하지 않았습니다.",
    "deadline_exceeded": "작업 시간 제한을 넘었습니다.",
    "kubectl_unavailable": "kubectl 을 실행할 수 없습니다.",
    "kubectl_operation_failed": "kubectl 조회 또는 쓰기가 실패했습니다.",
    "approved_sources_mismatch": "승인된 저장 파일과 현재 파일이 다릅니다.",
}
NOTE_CODES = {
    "oracle_not_auto_discovered": NOTE_ORACLE,
    "none_published": NOTE_NONE,
    "no_delete_scale_restart": "이 CLI는 삭제·scale·재시작을 하지 않습니다(kubectl get/patch/create 만 사용).",
    "pending_unverified": NOTE_PENDING,
    "auto_cleanup_disabled_for_reconcile": ("즉시 반영 Job에는 AUTO_CLEANUP=false 를 주입해 이 게시가 고아 Exporter 정리를 하지 않게 했습니다. "
                                            "정기 CronJob의 정리 설정과 공식 discovery.sh의 기본 중복 정리는 변경하지 않습니다."),
    "reconcile_skipped_none": "모든 엔진이 꺼져 즉시 반영 Job은 실행하지 않았습니다. 다음 정기 실행부터 none 이 적용됩니다.",
    "reconcile_skipped_active_job": "다른 자동 발견 Job이 실행 중이라 즉시 반영 Job을 실행하지 않았습니다. 다음 정기 실행에 적용됩니다.",
    "reconcile_skipped_deadline": "시간 제한이 부족해 즉시 반영 Job을 실행하지 않았습니다. 다음 정기 실행에 적용됩니다.",
    "config_restore_failed": REASONS["config_restore_failed"],
}


def _cli(repo):
    return load_repo_module(repo, CLI_REL, "central_target_sync")


def _reason_note(code):
    return REASONS.get(code, "게시 전제 조건을 확인하지 못했습니다.") if isinstance(code, str) else "게시 전제 조건을 확인하지 못했습니다."


def _local_only(meta, code):
    out = dict(meta)
    out["live_supported"] = False
    out["requires_redeploy"] = True
    out["discovery_publication"] = {"available": False, "reason": code if code in REASONS else "plan_unavailable"}
    out["notes"] = list(meta.get("notes") or []) + [NOTE_LOCAL, _reason_note(code)]
    return out


def attach(repo, payload, files, meta):
    """Only a bound production overlay change is publishable; everything else keeps its plan."""
    if not isinstance(payload, dict) or payload.get("kind") not in KINDS:
        return meta
    if not any(isinstance(row, dict) and row.get("path") == OVERLAY_REL for row in files or []):
        return meta
    if not binding.central_targets(repo) or settings.variant(repo) != "production":
        return meta
    try:
        cli = _cli(repo)
    except Exception:
        return _local_only(meta, "cli_unavailable")
    try:
        cli.build_desired(repo, files)
    except Exception as exc:
        code = getattr(exc, "code", None)
        # A draft whose exclusions discovery.sh cannot honour is refused before approval.
        if code in cli.CONTENT_ERRORS:
            raise ConfigError(_reason_note(code)) from None
        return _local_only(meta, code)
    try:
        plan = cli.build_plan(repo, files)
    except Exception as exc:
        return _local_only(meta, getattr(exc, "code", None))
    desired, kube = plan["desired"], plan["kube"]
    ns = cli.NAMESPACE
    prefix = "kubectl --context %s -n %s " % (kube["context"], ns)
    publish = {"schema": PLAN_SCHEMA, "kind": "discovery", "namespace": ns, "digest": plan["digest"],
               "version": plan["version"], "sources_sha256": plan["sources_sha256"], "kube_sha256": plan["kube_sha256"],
               "kube": dict(kube), "argv": plan["argv"], "engines": list(desired["published"]) or [cli.NONE_TOKEN],
               "requested_engines": list(desired["requested"]), "dropped_engines": list(desired["dropped"]),
               "enabled_engines_value": desired["token"], "accounts": desired["accounts"],
               "commands": [" ".join(plan["argv"])],
               "verify": [prefix + "get configmap " + cli.CONFIG_CM + " -o jsonpath={.data.enabled_engines}",
                          prefix + "get cronjob " + cli.CRONJOB + " -o jsonpath={.spec.suspend}"]}
    out = dict(meta, live_supported=True, requires_redeploy=False)
    out["publish"] = publish
    notes = [n for n in (meta.get("notes") or []) if n != environment.NOTE_DEPLOY]
    notes += [NOTE_TARGET, NOTE_SCOPE, NOTE_KUBE]
    if desired["token"] == cli.NONE_TOKEN:
        notes.append(NOTE_NONE)
    if desired["dropped"]:
        notes.append(NOTE_ORACLE)
    out["notes"] = notes
    return out


def _not_executed(reason, notes=None, **extra):
    return dict({"status": "not_executed", "reason": reason, "steps": [], "readback": [],
                 "notes": list(notes or []) + [_reason_note(reason)]}, **extra)


def _check_saved(repo, change):
    plan = change.get("plan") or {}
    publish = plan.get("publish") or {}
    if change.get("section") != "environment" or change.get("status") != "saved_local" \
            or not change.get("approved_by") or not change.get("approved_at") \
            or publish.get("schema") != PLAN_SCHEMA or publish.get("kind") != "discovery":
        raise ConfigError("approved_sources_mismatch")
    cli = _cli(repo)
    argv = cli.argv_for(publish.get("version"), publish.get("digest"))
    if argv != publish.get("argv") or publish.get("namespace") != cli.NAMESPACE:
        raise ConfigError("approved_sources_mismatch")
    rows = [row for row in change.get("files") or [] if isinstance(row, dict) and row.get("path") == OVERLAY_REL]
    path = safe_repo_path(repo, OVERLAY_REL)
    if len(rows) != 1 or not path.is_file() or path.read_text(encoding="utf-8") != rows[0].get("after_text"):
        raise ConfigError("approved_sources_mismatch")
    current = cli.build_plan(repo, None)
    if current["digest"] != publish["digest"]:
        if current["sources_sha256"] != publish.get("sources_sha256"):
            raise ConfigError("sources_changed")
        raise ConfigError("kube_binding_changed")
    return cli, publish, argv


def _ident(value, regex=IDENT_RE):
    return value if isinstance(value, str) and regex.fullmatch(value) else None


def _flag(value):
    return value if isinstance(value, bool) else None


def _clean(doc, argv, code):
    status = doc["status"]
    steps = [{"id": "discovery-publish", "kind": "publish", "argv": argv, "returncode": code,
              "ok": status == "published_pending"}]
    for row in doc.get("stages") or []:
        ident = _ident(row.get("id")) if isinstance(row, dict) else None
        if ident:
            steps.append({"id": ident, "kind": "stage", "ok": bool(row.get("ok"))})
    readback = []
    for key, value in sorted((doc.get("readback") or {}).items() if isinstance(doc.get("readback"), dict) else []):
        if _ident(key) and isinstance(value, bool):
            readback.append({"id": key.replace("_", "-"), "kind": "readback", "ok": value})
    if isinstance(doc.get("exporters_preserved"), bool):
        readback.append({"id": "exporters-preserved", "kind": "readback", "ok": doc["exporters_preserved"]})
    reason = _ident(doc.get("reason"))
    engines = doc.get("engines") if isinstance(doc.get("engines"), dict) else {}
    jobs = {}
    for key in ("validate", "reconcile"):
        row = (doc.get("jobs") or {}).get(key) if isinstance(doc.get("jobs"), dict) else None
        if isinstance(row, dict):
            jobs[key] = {"name": _ident(row.get("name"), JOB_RE), "state": _ident(row.get("state"))}
    notes = []
    for code_ in doc.get("notes") or []:
        if code_ in NOTE_CODES and NOTE_CODES[code_] not in notes:
            notes.append(NOTE_CODES[code_])
    if status == "failed":
        notes.insert(0, NOTE_FAILED)
    if reason:
        notes.append(_reason_note(reason))
    out = {"status": status, "reason": reason, "steps": steps, "readback": readback, "notes": notes,
           "version": doc.get("version"), "digest": doc.get("digest"), "jobs": jobs,
           "engines": {k: [e for e in (engines.get(k) or []) if _ident(e, ENGINE_RE)]
                       for k in ("requested", "published", "dropped") if isinstance(engines.get(k), list)},
           "exporters_preserved": _flag(doc.get("exporters_preserved")),
           "exporters_missing": [x for x in doc.get("exporters_missing") or [] if _ident(x, RESOURCE_RE)][:100],
           "exporters_changed": [x for x in doc.get("exporters_changed") or [] if _ident(x, RESOURCE_RE)][:100],
           "config_restored": _flag(doc.get("config_restored")),
           "missing_configmaps": [x for x in doc.get("missing_configmaps") or [] if _ident(x, CM_RE)][:50]}
    observed = doc.get("observed")
    if isinstance(observed, dict):
        out["observed"] = {k: v for k, v in observed.items() if k in {"sources_sha256", "kube_sha256"} and _ident(v, HEX64_RE)}
    return out


def execute(repo, change, runner):
    """The Service calls this only after its own live gate and Store.begin_deploy."""
    plan = change.get("plan") or {}
    publish = plan.get("publish")
    if not isinstance(publish, dict) or publish.get("schema") != PLAN_SCHEMA:
        reason = (plan.get("discovery_publication") or {}).get("reason")
        notes = [NOTE_LOCAL] + ([_reason_note(reason)] if reason else [])
        return {"status": "requires_redeploy", "reason": reason if reason in REASONS else None,
                "steps": [], "readback": [], "notes": notes}
    try:
        cli, publish, argv = _check_saved(repo, change)
    except ConfigError as exc:
        return _not_executed(str(exc) if str(exc) in REASONS else "approved_sources_mismatch")
    except Exception as exc:
        code = getattr(exc, "code", None)
        return _not_executed(code if code in REASONS else "approved_sources_mismatch")
    try:
        result = runner(argv, cwd=str(Path(repo).resolve()), timeout=600)
    except ConsoleError:
        return _not_executed("approved_sources_mismatch", ["실행 도구가 거부되어 아무것도 실행하지 않았습니다."])
    except Exception:
        return {"status": "failed", "reason": None, "steps": [{"id": "discovery-publish", "kind": "publish", "argv": argv,
                "returncode": None, "ok": False}], "readback": [], "notes": [NOTE_FAILED]}
    code = result.get("returncode") if isinstance(result, dict) else None
    try:
        stdout = result.get("stdout") if isinstance(result, dict) else None
        doc = json.loads(stdout) if isinstance(stdout, str) and 0 < len(stdout) <= 262144 else None
        valid = isinstance(doc, dict) and doc.get("schema") == RESULT_SCHEMA and doc.get("status") in EXIT \
            and doc.get("version") == publish["version"] and doc.get("digest") == publish["digest"] \
            and EXIT[doc["status"]] == code
    except ValueError:
        valid = False
    if not valid:
        return {"status": "failed", "reason": None, "steps": [{"id": "discovery-publish", "kind": "publish", "argv": argv,
                "returncode": code if isinstance(code, int) else None, "ok": False}], "readback": [], "notes": [NOTE_FAILED]}
    return _clean(doc, argv, code)
