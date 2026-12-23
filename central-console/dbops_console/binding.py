"""Which installation this workspace manages.

The unified host assembles the workspace from the installation that its own
설치 마법사 deployed and records that in central-console/config/
installation-binding.json (unified-console/central_workspace.py). This module
only reads that record. Without the record (a plain checkout, the tests, the
stand-alone console) nothing here changes any behaviour.

What the record means for a change:
  not bound yet  — nothing is deployed, so changes to what a deployment would
                   consume are refused instead of being saved for nobody.
  bound          — config.yaml is a copy of what the wizard deployed. The wizard
                   regenerates it from its own draft on every action, so a change
                   saved here would be overwritten; such changes are refused and
                   the screen that owns the value is named.
"""
import json

from .collection import ConfigError, read_text, safe_repo_path
from .errors import ConsoleError

BINDING_REL = "central-console/config/installation-binding.json"
CONFIG_YAML = "config.yaml"

#: Sections whose saved files are consumed by a deployment.
NEEDS_INSTALLATION = frozenset({"environment", "intervals", "scripts", "script_registration",
                                "target_registration", "target_exclusions", "targets", "settings"})
#: environment kinds whose source is the wizard's own configuration.
WIZARD_KINDS = {
    "monitoring": "자동 발견 대상 엔진과 제외 식별자는 [설치 · 배포] > 애드온 설정의 자동 발견에서 관리합니다. "
                  "이 화면은 배포된 값을 보여주며 여기서 저장할 수 없습니다.",
    "scope": "수집 계정·리전은 [설치 · 배포] > 애드온 설정의 자동 발견(멀티 계정)에서 관리합니다. "
             "이 화면은 배포된 값을 보여주며 여기서 저장할 수 없습니다.",
}
#: Sections that would save a file no step of the wizard's deployment reads.
TARGETS_OWNED = ("감시 대상(DB)의 추가·변경·제외는 [설치 · 배포] > 기본 배포 마법사의 DB 선택에서 하고 다시 배포하세요. "
                 "이 배포에는 중앙 관리의 수동 등록부와 감시 제외 설정을 수집에 연결하는 단계가 없어, "
                 "여기서 저장해도 수집에 반영되지 않으므로 저장하지 않습니다.")
WIZARD_SECTIONS = {"target_registration": TARGETS_OWNED, "targets": TARGETS_OWNED,
                   "target_exclusions": TARGETS_OWNED}
NOT_BOUND = ("설치 마법사의 기본 배포가 아직 없습니다. [설치 · 배포] > 기본 배포 마법사를 마치면 "
             "그 배포가 중앙 관리의 관리 대상으로 연결됩니다.")
CONFIG_OWNED = ("config.yaml 은 설치 마법사가 배포한 구성의 사본입니다. 값은 [설치 · 배포] 메뉴에서 바꾸고 "
                "다시 배포하세요. 이 화면에서 저장하면 다음 동기화에서 덮어쓰므로 저장하지 않습니다.")


def read(repo):
    """The binding record, or None when this workspace is not assembled by the unified host."""
    try:
        path = safe_repo_path(repo, BINDING_REL)
        if not path.is_file():
            return None
        value = json.loads(read_text(path))
    except (ConfigError, OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("schema") != "dbops.central.binding/v1" \
            or not isinstance(value.get("bound"), bool):
        return None
    return value


def describe(repo):
    """Fields added to /api/config managed_source. Empty without a record."""
    record = read(repo)
    if record is None:
        return {}
    if not record["bound"]:
        return {"bound": False, "name": "설치 대기", "namespace": record.get("namespace"), "note": NOT_BOUND
                + " 그 전까지 배포에 쓰이는 설정(수집 주기·수집 스크립트·감시 대상 등)은 릴리스 기본값을 보여주며 저장할 수 없습니다."}
    backend = "EKS 안 Prometheus" if record.get("backend") == "eks" else "Amazon Managed Service for Prometheus"
    basis = "검증까지 끝난 배포 설정" if record.get("config_source") == "applied" else "마지막으로 생성한 배포 설정(배포 검증 전)"
    return {"bound": True, "name": record.get("cluster"), "cluster": record.get("cluster"),
            "project": record.get("project"), "region": record.get("region"),
            "namespace": record.get("namespace"), "backend": record.get("backend"),
            "config_source": record.get("config_source"),
            "note": "설치 마법사가 배포한 %s (%s, 네임스페이스 %s, %s)의 구성입니다. 기준: %s. "
                    "저장은 이 호스트의 관리 작업공간 파일을 바꿉니다. 수집 주기와 수집 스크립트는 저장 뒤 "
                    "운영 반영으로 클러스터에 게시하고, 그 밖의 화면은 각 화면에 적힌 반영 방법을 따릅니다."
                    % (record.get("cluster"), record.get("region"), record.get("namespace"), backend, basis)}


def central_targets(repo):
    record = read(repo)
    return bool(record and record.get("bound") and record.get("central_targets") is True)


def gate(repo, section, payload):
    """Refuse a draft that no deployment would consume. No record, no gate."""
    record = read(repo)
    if record is None:
        return
    if not record["bound"] and section in NEEDS_INSTALLATION:
        raise ConsoleError("installation_required", NOT_BOUND, 409)
    if central_targets(repo) and (section in WIZARD_SECTIONS or section == "environment" and isinstance(payload, dict) and payload.get("kind") in WIZARD_KINDS):
        return
    if section == "environment" and isinstance(payload, dict) and payload.get("kind") in WIZARD_KINDS:
        raise ConsoleError("managed_by_installer", WIZARD_KINDS[payload["kind"]], 409)
    if section == "settings":
        raise ConsoleError("managed_by_installer", CONFIG_OWNED, 409)
    if section in WIZARD_SECTIONS:
        raise ConsoleError("managed_by_installer", WIZARD_SECTIONS[section], 409)


def gate_files(repo, files):
    """A change may not write the wizard's configuration copy, whatever section produced it."""
    if read(repo) is not None and any(entry.get("path") == CONFIG_YAML for entry in files):
        raise ConsoleError("managed_by_installer", CONFIG_OWNED, 409)


def annotate_environment(repo, data):
    """Mark what /api/environment shows as read-only where the wizard owns the value."""
    record = read(repo)
    if record is None or not isinstance(data, dict):
        return data
    if central_targets(repo):
        # 중앙 관리가 엔진 범위·계정·감시 대상을 직접 저장한다: 읽기 전용 표시는 하지 않는다. 운영 반영으로 게시하는
        # 수집 주기·수집 스크립트 화면만 그 화면에 맞는 안내로 바꾸고, 엔진별 모니터링·계정·리전은 일반 안내를 그대로 쓴다.
        notes = _section_notes(repo, True)
        return dict(data, section_notes={kind: notes[kind] for kind in ("schedules", "assignments")})
    out = dict(data)
    for kind, reason in WIZARD_KINDS.items():
        node = out.get(kind)
        if not isinstance(node, dict):
            continue
        node = dict(node, supported=False, reason=reason if record["bound"] else NOT_BOUND)
        if kind == "monitoring":
            node["engines"] = [dict(row, supported=False) for row in node.get("engines") or []]
            node["excluded_identifiers"] = dict(node.get("excluded_identifiers") or {}, supported=False,
                                                reason=node["reason"])
            node.pop("scope_effect", None)
        out[kind] = node
    out["installation"] = {"bound": record["bound"], "note": None if record["bound"] else NOT_BOUND}
    out["section_notes"] = _section_notes(repo, record["bound"])
    return out


def _section_notes(repo, bound):
    """Footnotes per settings screen for a wizard-managed workspace.

    The general notes of /api/environment say every change needs a redeploy and nothing is applied live. Here that is
    wrong for 수집 주기 and 수집 스크립트 (they are published with '운영 반영') and beside the point for the screens
    that cannot be saved at all, so each screen gets the notes that are true for it.
    """
    from . import publication
    notes = {kind: [] for kind in WIZARD_KINDS}
    if bound and publication.variant(repo) == "production":
        notes["schedules"] = [publication.NOTE_SAVED, publication.NOTE_DAILY]
        notes["assignments"] = [publication.NOTE_SAVED]
    else:
        notes["schedules"] = notes["assignments"] = []
    return notes
