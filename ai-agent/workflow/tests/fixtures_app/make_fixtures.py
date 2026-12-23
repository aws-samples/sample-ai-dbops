"""
test_app_db_pinned.py 가 쓰는 기준 파일 생성기.

애플리케이션 서비스 대상을 추가한 뒤에도 DB 대상의 결과가 그대로인지 보려면 "추가 전" 결과가 필요하다.
이 스크립트는 기준 커밋(BASE_COMMIT)의 workflow/src 를 임시 디렉터리에 꺼내(git show, 읽기 전용) 그 코드로
아래 시나리오를 돌려 결과를 이 디렉터리에 쓴다. 시험은 같은 시나리오 함수를 지금 코드로 돌려 파일과 비교한다.

  checks_db.json    : DB 엔진 4종의 Health Check 정의 (checks.CHECKS)
  report_pg.md      : 합성 PostgreSQL 인시던트의 리포트 (finalize._markdown)
  target_lines.json : 대상 종류별 리포트 첫 줄 (finalize._target_line)
  intake_pg.json    : Aurora PostgreSQL 대상의 Intake 결과 중 target / window / ctx (RDS 는 스텁)

입력은 모두 합성 값이다 (계정 111122223333, example-postgresql-cluster). 실제 Journal 에서 가져온 값은 없다.

  cd ai-agent/workflow
  ../gateway/.venv/bin/python tests/fixtures_app/make_fixtures.py            # 기준 커밋 코드로 다시 만든다
  ../gateway/.venv/bin/python tests/fixtures_app/make_fixtures.py --check    # 다시 만든 결과가 파일과 같은지만 본다
"""

import contextlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
SRC_IN_REPO = "ai-agent/workflow/src"
BASE_COMMIT = "7be0d31"

ACCOUNT = "111122223333"
REGION = "ap-northeast-2"
PG = "example-postgresql-cluster"
WRITER = "example-postgresql-writer"
READER = "example-postgresql-reader-1"
INCIDENT = "INC-20261118T010000Z-0a1b2c3d"
NOW = datetime(2026, 11, 18, 1, 0, 0, tzinfo=timezone.utc)
DB_ENGINES = ("postgresql", "mysql", "sqlserver", "valkey")
FILES = ("checks_db.json", "report_pg.md", "target_lines.json", "intake_pg.json")
FAKE_AWS_CREDENTIAL = "test"  # 더미 자격 증명 값 (실제 키가 아니다)


@contextlib.contextmanager
def _patched(module, **attrs):
    """모듈 속성을 잠시 바꾼다 (생성기와 pytest 양쪽에서 같은 방식으로 쓰려고 monkeypatch 를 쓰지 않는다)."""
    missing = object()
    saved = {k: getattr(module, k, missing) for k in attrs}
    try:
        for k, v in attrs.items():
            setattr(module, k, v)
        yield
    finally:
        for k, v in saved.items():
            if v is missing:
                delattr(module, k)
            else:
                setattr(module, k, v)


@contextlib.contextmanager
def _env(**values):
    saved = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def dump_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1) + "\n"


# ───────────────────────────── 시나리오 (기준 코드와 지금 코드에 똑같이 적용) ─────────────────────────────

def checks_snapshot(checks_mod) -> dict:
    """DB 엔진 4종의 점검 정의. JSON 을 거치므로 튜플 임계값은 배열이 된다."""
    return json.loads(json.dumps({e: checks_mod.CHECKS[e] for e in DB_ENGINES}, ensure_ascii=False))


PG_TARGET = {"target_id": PG, "engine": "postgresql", "server_id": f"{ACCOUNT}/{REGION}/{PG}",
             "amp_instance_label": "example-postgresql-writer", "grade": "gold", "grade_basis": "WORKSHOP_GRADE=gold",
             "cluster_id": PG, "writer_instance": WRITER, "reader_instances": [READER], "status": "available",
             "engine_version": "16.4", "dbi_resource_id": "db-EXAMPLEEXAMPLEEXAMPLE", "role": "writer"}

TARGET_SHAPES = {
    "aurora_cluster": PG_TARGET,
    "aurora_cluster_no_reader": {**PG_TARGET, "reader_instances": []},
    "replication_group": {"target_id": "example-valkey-cluster", "engine": "valkey",
                          "server_id": f"{ACCOUNT}/{REGION}/example-valkey-cluster",
                          "replication_group_id": "example-valkey-cluster", "primary_node": "example-valkey-001",
                          "nodes": ["example-valkey-001", "example-valkey-002"], "role": "replication_group"},
    "rds_instance": {"target_id": "example-sqlserver", "engine": "sqlserver",
                     "server_id": f"{ACCOUNT}/{REGION}/example-sqlserver", "instance_id": "example-sqlserver",
                     "writer_instance": "example-sqlserver", "engine_version": "15.00", "role": "single"},
}


def target_lines(finalize_mod) -> dict:
    return {name: finalize_mod._target_line(t) for name, t in TARGET_SHAPES.items()}


_REPORT_META = {"incident_id": INCIDENT, "status": "INVESTIGATING", "target": PG_TARGET,
                "signal": {"source": "console", "symptom": "배치 이후 응답 지연"},
                "started_at": "2026-11-18T01:00:00Z"}
_REPORT_HC = {"counts": {"ABNORMAL": 1, "UNKNOWN": 1, "OK": 1},
              "results": [
                  {"id": "HC-PG-BLOCKING", "title": "lock 대기(blocked) 세션 수", "status": "ABNORMAL", "value": 4.0,
                   "unit": "sessions", "baseline_1h": 0.0, "baseline_1w": None, "note": "임계 >= 1"},
                  {"id": "HC-PG-TOPSQL", "title": "Top SQL (Performance Insights)", "status": "UNKNOWN",
                   "note": "pi_disabled: Performance Insights 비활성"},
                  {"id": "HC-PG-CPU", "title": "writer CPU 사용률(CloudWatch)", "status": "OK", "value": 12.3456,
                   "unit": "%", "baseline_1h": 11.25, "baseline_1w": 10.0, "note": "최신 데이터포인트 60초 전"}]}
_REPORT_DOC = {
    "incident_id": INCIDENT, "verdict": "root_cause_found",
    "symptom_summary": "주문 테이블 잠금 대기로 응답이 지연됐습니다.",
    "root_cause": {"hypothesis_id": "H1", "confidence": "high", "basis": "two_tools"},
    "hypotheses": [
        {"id": "H1", "status": "supported", "role": "root_cause", "case_id": "PG-TS-006",
         "statement": "장시간 트랜잭션이 orders 행 잠금을 잡고 있다",
         "evidence_for": [{"tool": "get_pg_locks", "observation": "blocking pid 123; waiters 4"},
                          {"tool": "get_pg_stat_activity", "observation": "pid 123 idle in transaction 12분"}],
         "evidence_against_checked": [
             {"tool": "get_pg_locks", "check": "다른 테이블 잠금인가", "if_wrong": "orders 외 테이블 대기",
              "observed": "orders 만 대기 4", "outcome": "holds"},
             {"tool": "get_top_sql", "check": "CPU 포화인가", "if_wrong": "CPU 대기 우세", "observed": "Lock 대기 우세",
              "outcome": "unclear", "outcome_note": "[워크플로] 판단 불가"}],
         "reason": "지지 근거 2개, 반증 조회 유지",
         "children": [{"id": "H1a", "status": "inconclusive", "role": "open", "case_id": None,
                       "statement": "배치 작업이 트랜잭션을 닫지 않았다", "evidence_for": [],
                       "evidence_against_checked": []}]},
        {"id": "H2", "status": "refuted", "role": "rejected", "case_id": "PG-TS-030", "statement": "테이블 bloat",
         "evidence_for": [], "evidence_against_checked": [{"check": "dead tuple 비율", "result": "2% 로 낮음"}]}],
    "recommendations": [{"action_id": "PG-TS-006-A01", "title": "차단 세션 종료 검토", "risk": "MEDIUM",
                         "detail": "pid 123 종료 전 소유자 확인\n승인 | 필요"}],
    "investigation_gaps": [{"area": "Performance Insights", "reason": "비활성"}],
    "additional_checks": ["배치 스케줄 확인"],
}
_REPORT_PLAN = {"state": "valid", "summary": "차단 세션 1개를 종료한다.",
                "executable_steps": [{"step_id": "S1", "title": "차단 세션 종료", "action": "PG_TERMINATE_BACKEND",
                                      "params": {"pid": 123}, "risk": "MEDIUM",
                                      "gate": {"class": "approval_required", "reason": "승인 필요 | 쓰기"}}],
                "human_steps": [], "blocked_steps": []}


class _ReportTable:
    """finalize._mitigation_lines 가 읽는 Journal 항목 (PLAN 만 있음)."""

    def get_item(self, Key):
        return {"Item": _REPORT_PLAN} if Key == {"pk": INCIDENT, "sk": "PLAN"} else {}


def report_markdown(finalize_mod) -> str:
    usage = {"InputTokens": 123456, "OutputTokens": 7890, "TotalTokens": 131346}
    with _patched(finalize_mod, now_iso=lambda: "2026-11-18T01:07:30Z", table=lambda: _ReportTable()):
        return finalize_mod._markdown(json.loads(json.dumps(_REPORT_META)), json.loads(json.dumps(_REPORT_HC)),
                                      json.loads(json.dumps(_REPORT_DOC)), "Recommendation only", usage, 450.0,
                                      note="실행 수단이 있는 조치가 없어 사람 절차만 제시합니다.")


class _Rds:
    """Aurora PostgreSQL 클러스터 하나만 아는 RDS 스텁."""

    def describe_db_clusters(self, DBClusterIdentifier):
        assert DBClusterIdentifier == PG
        return {"DBClusters": [{"DBClusterIdentifier": PG, "Status": "available", "EngineVersion": "16.4",
                                "DBClusterMembers": [{"DBInstanceIdentifier": READER, "IsClusterWriter": False},
                                                     {"DBInstanceIdentifier": WRITER, "IsClusterWriter": True}]}]}

    def describe_db_instances(self, DBInstanceIdentifier):
        assert DBInstanceIdentifier == WRITER
        return {"DBInstances": [{"DBInstanceIdentifier": WRITER, "DbiResourceId": "db-EXAMPLEEXAMPLEEXAMPLE"}]}


PG_SPEC = {"kind": "aurora_cluster", "engine": "postgresql", "amp_label": "example-postgresql-writer",
           "grade": "gold", "grade_basis": "WORKSHOP_GRADE=gold"}
INTAKE_EVENT = {"target_id": PG, "symptom": "배치 이후 응답 지연", "source": "console",
                "requested_by": "operator", "execution_arn": "execution-example",
                "incident_time": "2026-11-18T00:40:00Z",
                "lab": {"scenario": "PG01", "case": "PG-TS-006", "started_at": "2026-11-18T00:38:00Z",
                        "expires_at": "2026-11-18T00:53:00Z"}}


def intake_result(intake_mod, window_mod) -> dict:
    """intake.handler 를 스텁으로 돌린 결과 중 target / window / ctx 와 META 에 남는 키 목록."""
    journal = {}
    with _env(AMP_LABEL_MODE=None, REDIS_JOB=None), _patched(
            intake_mod, _rds=_Rds(), ACCOUNT_ID=ACCOUNT, REGION=REGION,
            load_targets=lambda: {PG: dict(PG_SPEC)},
            _acquire_or_merge=lambda *a, **k: None,
            journal_put=lambda incident_id, sk, data: journal.setdefault(sk.split("#")[0], data),
            step_log=lambda *a, **k: None,
            build_window=lambda event: window_mod.build_window(event, now=NOW)):
        out = intake_mod.handler(dict(INTAKE_EVENT))
    assert out["outcome"] == "STARTED", out
    ctx = out["checks"][0]["ctx"]
    assert all(c["ctx"] == ctx for c in out["checks"])
    return {"target": out["target"], "window": out["window"], "ctx": ctx,
            "check_ids": [c["check_id"] for c in out["checks"]],
            "meta_keys": sorted(journal["META"]), "meta_target": journal["META"]["target"],
            "meta_window": journal["META"]["window"], "meta_lab": journal["META"].get("lab")}


def render_all(mods: dict) -> dict:
    """{파일 이름: 내용}. mods = {"checks", "finalize", "intake", "window"} 모듈."""
    return {
        "checks_db.json": dump_json(checks_snapshot(mods["checks"])),
        "report_pg.md": report_markdown(mods["finalize"]),
        "target_lines.json": dump_json(target_lines(mods["finalize"])),
        "intake_pg.json": dump_json(intake_result(mods["intake"], mods["window"])),
    }


# ───────────────────────────── 기준 커밋 코드로 생성 ─────────────────────────────

def _base_sources(out_dir: Path) -> None:
    """BASE_COMMIT 의 workflow/src/*.py 를 out_dir 에 꺼낸다. git 은 읽기 전용 명령만 쓴다."""
    names = subprocess.run(["git", "-C", str(REPO), "ls-tree", "--name-only", f"{BASE_COMMIT}:{SRC_IN_REPO}"],
                           check=True, capture_output=True, text=True).stdout.split()
    for name in names:
        if name.endswith(".py"):
            body = subprocess.run(["git", "-C", str(REPO), "show", f"{BASE_COMMIT}:{SRC_IN_REPO}/{name}"],
                                  check=True, capture_output=True).stdout
            (out_dir / name).write_bytes(body)


def base_outputs() -> dict:
    """기준 커밋 코드로 만든 {파일 이름: 내용}. 이 프로세스에 workflow 모듈이 이미 올라와 있으면 안 된다."""
    loaded = [m for m in ("checks", "finalize", "intake", "window", "common", "actions") if m in sys.modules]
    if loaded:
        raise RuntimeError(f"이미 불러온 모듈이 있어 기준 코드를 따로 불러올 수 없습니다: {loaded}")
    os.environ.update({"AWS_ACCESS_KEY_ID": FAKE_AWS_CREDENTIAL, "AWS_SECRET_ACCESS_KEY": FAKE_AWS_CREDENTIAL, "AWS_REGION": REGION,
                       "AWS_DEFAULT_REGION": REGION, "ACCOUNT_ID": ACCOUNT})
    for key in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
        os.environ.pop(key, None)
    sys.dont_write_bytecode = True
    with tempfile.TemporaryDirectory(prefix="wf-base-") as tmp:
        _base_sources(Path(tmp))
        sys.path.insert(0, tmp)
        try:
            mods = {name: importlib.import_module(name) for name in ("checks", "finalize", "intake", "window")}
            assert all(Path(m.__file__).resolve().parent == Path(tmp).resolve() for m in mods.values()), \
                "기준 코드가 아닌 모듈을 불러왔습니다"
            return render_all(mods)
        finally:
            sys.path.remove(tmp)


def main(argv: list[str]) -> int:
    outputs = base_outputs()
    if "--check" in argv:
        stale = [name for name, text in outputs.items()
                 if not (HERE / name).exists() or (HERE / name).read_text(encoding="utf-8") != text]
        print(f"fixtures_app: {len(outputs) - len(stale)}/{len(outputs)} 파일이 {BASE_COMMIT} 코드의 결과와 같음"
              + (f", 다름: {stale}" if stale else ""))
        return 1 if stale else 0
    for name, text in outputs.items():
        (HERE / name).write_text(text, encoding="utf-8")
        print(f"wrote {name} ({len(text.encode('utf-8'))} bytes) from {BASE_COMMIT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
