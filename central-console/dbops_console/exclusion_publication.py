"""Approved console adapter for the single-resource scrape publication CLI.

Only hashes and fixed argv enter a public plan/result. Raw sources, Kubernetes
objects and command stdout/stderr never become audit/UI messages.
"""
import hashlib
import importlib.util
from pathlib import Path

from .errors import ConsoleError

LIBRARY = "scripts/lib/dbops_scrape_publication.py"
CLI = "scripts/central-scrape-sync.py"


def _library(repo):
    path = Path(__file__).resolve().parents[2] / LIBRARY
    try:
        if path.is_symlink() or not path.is_file():
            raise ImportError()
        name = "dbops_scrape_publication_" + hashlib.sha256(str(path).encode()).hexdigest()[:16]
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:
        raise ConsoleError("scrape_tool_load_failed", "중앙 scrape 게시 도구 로드에 실패했습니다. 설치 릴리스를 확인하세요.", 503) from None
    return module


def attach(repo, payload, files, plan):
    """Deterministic preview binding of the exact post-save sources, no network."""
    if not files or not isinstance(payload, dict) or payload.get("operation") not in {"exclude", "include"}:
        return plan
    # Preserve legacy installer/deploy-only behavior in non-production workspaces.
    if not (Path(repo).resolve() / "config.yaml").is_file():
        return plan
    lib = _library(repo)
    try:
        binding = lib.source_binding(repo, files)
        lib._configuration(repo)
    except Exception:
        out = dict(plan, live_supported=False, requires_redeploy=True)
        out["notes"] = list(plan.get("notes") or []) + ["로컬 kubeconfig·설치 결속을 확인하지 못해 저장만 허용합니다. 게시 불가이며 검증된 전용 kubeconfig에서 새 초안을 작성하세요."]
        return out
    selector = payload.get("selector") or {}
    engine = selector.get("engine")
    engine = "redis" if engine == "valkey" else engine
    out = dict(plan)
    out["live_supported"] = True
    out["requires_redeploy"] = False
    out["source_bindings"] = dict(plan.get("source_bindings") or {}, scrape=binding)
    out["publish"] = {"engines": [engine], "namespace": lib.NAMESPACE,
                      "source_sha256": binding["sha256"],
                      "commands": ["python3 scripts/central-scrape-sync.py publish (승인 버전 및 소스 SHA-256 결속)"],
                      "verify": ["db-monitoring/prometheus-server UID·소유 기록·prometheus.yml CAS readback"]}
    notes = [note for note in plan.get("notes") or []
             if "로컬 저장만으로는 운영에 반영되지 않습니다" not in note]
    out["notes"] = notes + [lib.NOTE_SCOPE, lib.NOTE_DB, lib.NOTE_PENDING, lib.NOTE_ORACLE, lib.NOTE_DYNAMO]
    return out


def _run(repo, runner, version, expected_sha256):
    lib = _library(repo)
    notes = [lib.NOTE_SCOPE, lib.NOTE_DB, lib.NOTE_PENDING, lib.NOTE_ORACLE, lib.NOTE_DYNAMO]
    if not isinstance(version, str) or not lib.VERSION_RE.fullmatch(version) \
            or not isinstance(expected_sha256, str) or not lib.SHA_RE.fullmatch(expected_sha256):
        raise ConsoleError("scrape_identity_invalid", "게시 버전과 승인 소스 SHA-256 형식이 올바르지 않습니다.", 409)
    argv = ["python3", CLI, "publish", "--version", version, "--expected-sha256", expected_sha256]
    try:
        output = runner(argv, cwd=str(Path(repo).resolve()), timeout=180)
    except Exception:
        return {"status": "failed", "steps": [{"id": "scrape-publish", "argv": argv, "ok": False}],
                "readback": [], "collector_verified": False, "notes": notes + ["게시 도구를 실행하지 못했습니다. 실제 상태 확인 전 자동 재시도하지 마세요."]}
    code = output.get("returncode") if isinstance(output, dict) else None
    step = {"id": "scrape-publish", "argv": argv, "returncode": code, "ok": code == 0}
    try:
        raw = output.get("stdout")
        if code != 0 or not isinstance(raw, str) or len(raw.encode("utf-8")) > 65536:
            raise ValueError()
        doc = lib._load_json(raw)
        if not isinstance(doc, dict) or doc.get("schema") != lib.SCHEMA or doc.get("status") != "verified" \
                or doc.get("namespace") != lib.NAMESPACE or doc.get("configmap") != lib.NAME \
                or doc.get("version") != version or doc.get("source_sha256") != expected_sha256 \
                or doc.get("readback_verified") is not True or doc.get("collector_verified") is not False \
                or not isinstance(doc.get("config_sha256"), str) or not lib.SHA_RE.fullmatch(doc["config_sha256"]):
            raise ValueError()
        report = doc.get("report")
        jobs = report.get("removed_jobs") if isinstance(report, dict) else None
        count = report.get("removed_job_count") if isinstance(report, dict) else None
        if (not isinstance(jobs, list) or len(jobs) > 50 or len(jobs) != len(set(jobs))
                or any(not isinstance(name, str) or not name or len(name) > 128
                       or not name.isascii() or not all(c.isalnum() or c in "_-" for c in name)
                       for name in jobs)
                or jobs != sorted(jobs) or not isinstance(count, int) or isinstance(count, bool)
                or count < len(jobs) or (count <= 50 and count != len(jobs))):
            raise ValueError()
        notes.append("확인된 엔진 OFF 관리 job %d건: %s%s" % (
            count, ", ".join(jobs) if jobs else "없음", " 외 추가 항목" if count > len(jobs) else ""))
    except Exception:
        step["ok"] = False
        return {"status": "failed", "steps": [step], "readback": [], "collector_verified": False,
                "notes": notes + ["게시 또는 readback 확인에 실패했습니다. 실제 상태 확인 전 자동 재시도하지 마세요."]}
    return {"status": "verified", "steps": [step], "readback": [
                {"id": "scrape-configmap-readback", "ok": True, "namespace": lib.NAMESPACE,
                 "configmap": lib.NAME, "version": version, "source_sha256": expected_sha256,
                 "config_sha256": doc["config_sha256"], "collector_verified": False}],
            "collector_verified": False, "notes": notes}


def publish_current(repo, runner, version, expected_sha256=None):
    """Manual exporter publication calls this after its approved sources were saved.

    The caller must revalidate its own approved full source binding before exporter
    apply and pass its approved SHA. A mismatch is refused before the CLI is run.
    """
    lib = _library(repo)
    try:
        current = lib.source_binding(repo)["sha256"]
        if expected_sha256 is not None and (not isinstance(expected_sha256, str)
                                           or not lib.SHA_RE.fullmatch(expected_sha256)
                                           or current != expected_sha256):
            raise ValueError()
        expected = current if expected_sha256 is None else expected_sha256
        lib._configuration(repo)
    except Exception:
        raise ConsoleError("scrape_sources_invalid", "저장된 scrape 소스와 설치 결속을 확인하지 못했습니다.", 409) from None
    return _run(repo, runner, version, expected)


def execute(repo, change, runner):
    """Revalidate the approved post-save source binding before any command."""
    lib = _library(repo)
    plan = change.get("plan") or {}
    if not plan.get("live_supported") or not plan.get("publish"):
        raise ConsoleError("scrape_publish_unavailable", "검증된 kubeconfig와 승인된 게시 계획이 없습니다. 새 초안을 작성하세요.", 409)
    approved = (plan.get("source_bindings") or {}).get("scrape")
    publish = plan.get("publish") or {}
    try:
        current = lib.source_binding(repo)
        if not approved or approved != current or publish.get("namespace") != lib.NAMESPACE \
                or publish.get("source_sha256") != current["sha256"]:
            raise ValueError()
        lib._configuration(repo)
    except Exception:
        raise ConsoleError("plan_changed", "승인된 scrape 게시 소스가 달라졌습니다. 새 초안을 작성하세요.", 409) from None
    version = "console-" + approved["sha256"][:32]
    return _run(repo, runner, version, approved["sha256"])


# Engine OFF/re-include saved from the environment screen. The discovery publication alone only
# changes what auto-discovery creates next; the managed scrape jobs that are already collecting are
# dropped/re-included only by this scrape publication. Both run under the same approval.
DISCOVERY_REL = "central-console/config/discovery-overrides.json"
NOTE_ENGINE_CHAIN = ("엔진 수집 OFF/재포함 변경은 운영 반영 한 번에 자동 발견 게시 뒤 같은 승인 소스로 scrape 게시(prometheus-server)를 "
                     "이어서 실행해 확인된 관리 job을 제외/재포함합니다. 자동 발견 CronJob이 없는 설치에서는 scrape 게시만 실행하고 "
                     "결과를 '일부만 확인됨'으로 표시합니다.")
NOTE_ENGINE_SET = ("이 운영 반영의 scrape 게시는 이번에 바꾼 엔진만이 아니라 저장 후 비활성 엔진 전체(이전 설정 OFF 포함)를 기준으로 "
                   "관리 job을 제외합니다. 비활성 전체: %s · 이번 OFF: %s · 이번 재포함: %s. 정확한 job 목록·건수는 실제 "
                   "prometheus-server ConfigMap에서만 판명되며 게시 결과에 표시됩니다.")
NOTE_ENGINE_LOCAL = ("엔진 수집 OFF/재포함에 필요한 scrape 게시 결속(kubeconfig·설치 식별자·소스)을 확인하지 못해 저장만 허용합니다. "
                     "운영 반영은 실행할 수 없으며 조건을 해결한 뒤 새 초안이 필요합니다.")
NOTE_CHAIN_SKIPPED = "자동 발견 게시가 성공하지 않아 scrape 게시는 실행하지 않았습니다. 기존 수집 job은 바뀌지 않았습니다."
NOTE_CHAIN_NO_DISCOVERY = ("이 클러스터에는 자동 발견 CronJob이 없어 신규 발견 설정은 게시하지 않았고, "
                           "기존 관리 job 제외/재포함(scrape 게시)만 실행했습니다.")
NOTE_CHAIN_CHANGED = "승인 뒤 scrape 게시 소스 또는 kubeconfig 결속이 달라져 scrape 게시를 실행하지 않았습니다. 새 초안을 작성하세요."


def _disabled_engines(lib, text):
    """Same disabled-family rule as dbops_scrape_publication.transform, on one overlay text."""
    if text is None:
        return set()
    node = lib._load_json(text)["auto_discovery"]
    if "explicit_off" in node:
        return set(node["explicit_off"]) | set(node["legacy_off"])
    if "enabled_engines" in node:
        return set(lib.FAMILIES) - set(node["enabled_engines"])
    return set()


def _engine_local_only(plan):
    out = {key: value for key, value in plan.items() if key != "publish"}
    out["live_supported"] = False
    out["requires_redeploy"] = True
    out["notes"] = list(plan.get("notes") or []) + [NOTE_ENGINE_LOCAL]
    return out


def attach_engine_scope(repo, payload, files, plan):
    """Bind the scrape publication to an engine OFF/re-include draft whose discovery plan is publishable.

    Identifier/account edits and drafts that do not change the effective disabled engine set stay
    discovery-only. No network or kubectl call happens here.
    """
    if not isinstance(payload, dict) or payload.get("kind") != "monitoring" or "engines" not in payload:
        return plan
    publish = plan.get("publish")
    if not plan.get("live_supported") or not isinstance(publish, dict) or publish.get("kind") != "discovery":
        return plan
    rows = [row for row in files or [] if isinstance(row, dict) and row.get("path") == DISCOVERY_REL]
    if len(rows) != 1 or not (Path(repo).resolve() / "config.yaml").is_file():
        return plan
    lib = _library(repo)
    try:
        before = _disabled_engines(lib, rows[0].get("before_text"))
        after = _disabled_engines(lib, rows[0].get("after_text"))
    except Exception:
        return _engine_local_only(plan)
    if before == after:
        return plan
    try:
        binding = lib.source_binding(repo, files)
        lib._configuration(repo)
    except Exception:
        return _engine_local_only(plan)
    out = dict(plan)
    out["source_bindings"] = dict(plan.get("source_bindings") or {}, scrape=binding)
    argv = ["python3", CLI, "publish", "--version", "console-" + binding["sha256"][:32],
            "--expected-sha256", binding["sha256"]]
    out["scrape_publish"] = {"engines_off": sorted(after - before), "engines_on": sorted(before - after),
                             "disabled_after": sorted(after), "namespace": lib.NAMESPACE,
                             "source_sha256": binding["sha256"], "argv": argv,
                             "commands": [" ".join(argv)],
                             "verify": ["kubectl -n %s get configmap %s -o jsonpath={.metadata.annotations}" % (lib.NAMESPACE, lib.NAME)]}
    scope_note = NOTE_ENGINE_SET % (", ".join(sorted(after)) or "없음", ", ".join(sorted(after - before)) or "없음",
                                    ", ".join(sorted(before - after)) or "없음")
    out["notes"] = list(plan.get("notes") or []) + [NOTE_ENGINE_CHAIN, scope_note, lib.NOTE_SCOPE, lib.NOTE_DB,
                                                   lib.NOTE_PENDING]
    return out


def _scrape_binding_ok(repo, plan):
    approved = (plan.get("source_bindings") or {}).get("scrape")
    scrape = plan.get("scrape_publish") or {}
    try:
        lib = _library(repo)
        current = lib.source_binding(repo)
        if not approved or approved != current or scrape.get("namespace") != lib.NAMESPACE \
                or scrape.get("source_sha256") != current["sha256"] \
                or scrape.get("argv") != ["python3", CLI, "publish", "--version", "console-" + current["sha256"][:32],
                                          "--expected-sha256", current["sha256"]]:
            raise ValueError()
        lib._configuration(repo)
    except Exception:
        return None
    return approved


def execute_engine_scope(repo, change, runner, discover):
    """Run discovery, then the bound scrape publication of the same approved change.

    The scrape binding is re-checked before discovery runs, so a scrape-only source change after
    approval refuses the whole deploy instead of leaving a stuck partial result. The scrape step
    runs only when discovery published, or when the cluster has no db-discovery CronJob at all.
    Any other discovery outcome stops the chain.
    """
    plan = change.get("plan") or {}
    if _scrape_binding_ok(repo, plan) is None:
        return {"status": "not_executed", "reason": "approved_sources_mismatch", "steps": [], "readback": [],
                "discovery": {"status": "not_run", "reason": None}, "scrape": {"status": "not_executed"},
                "notes": [NOTE_CHAIN_CHANGED], "collector_verified": False}
    first = discover()
    status, reason = first.get("status"), first.get("reason")
    out = dict(first)
    out["discovery"] = {"status": status, "reason": reason}
    steps, readback = list(first.get("steps") or []), list(first.get("readback") or [])
    notes = list(first.get("notes") or [])
    if not (status == "published_pending" or (status == "not_executed" and reason == "cronjob_missing")):
        out.update(scrape={"status": "not_run"}, steps=steps, readback=readback, notes=notes + [NOTE_CHAIN_SKIPPED])
        return out
    approved = _scrape_binding_ok(repo, plan)
    if approved is None:
        second = {"status": "not_executed", "steps": [], "readback": [], "notes": [NOTE_CHAIN_CHANGED]}
    else:
        second = _run(repo, runner, "console-" + approved["sha256"][:32], approved["sha256"])
    done = second.get("status")
    out["scrape"] = {"status": done}
    steps += second.get("steps") or []
    readback += second.get("readback") or []
    notes += second.get("notes") or []
    if done == "verified" and status == "published_pending":
        combined = "published_pending"
    elif done == "verified":
        combined = "partial"
        notes.append(NOTE_CHAIN_NO_DISCOVERY)
    elif status == "published_pending":
        combined = "partial"
    else:
        combined = "failed" if done == "failed" else "not_executed"
    out.update(status=combined, steps=steps, readback=readback, notes=notes, collector_verified=False)
    return out
