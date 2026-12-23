"""
애플리케이션 서비스 대상을 추가한 뒤에도 DB 대상 경로가 그대로인지 고정하는 시험 (AWS 호출 없음).

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests

범위
  - DB 엔진 4종의 도구 허용 목록(ALLOWED_TOOLS)과 Health Check 정의가 추가 전과 같다
  - APP_SIGNALS_ENVIRONMENT 없이 만든 상태 머신 정의와 대상 목록이 추가 전 빌드와 같다
  - 분기를 붙여도 기존 상태는 RouteIntake 의 규칙 하나 삽입 말고는 같다
  - reasoning._tool_name / _successful 이 appsignals___ 가 아닌 입력에 대해 추가 전 구현과 같은 값을 낸다
  - DB 대상의 리포트·Intake 결과가 기준 커밋 코드로 만든 파일(fixtures_app/)과 같다
  - 같은 패키지를 쓰는 승인·세션 조회 Lambda 모듈이 빌드된 zip 에서 그대로 불러와진다
"""

import ast
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

WF = Path(__file__).resolve().parents[1]
AGENT = WF.parent
FIXTURES = WF / "tests" / "fixtures_app"
sys.path[:0] = [str(WF / "src"), str(WF), str(FIXTURES)]

import app_testkit as kit  # noqa: E402

kit.set_test_env()

import build  # noqa: E402
import checks  # noqa: E402
import finalize  # noqa: E402
import intake  # noqa: E402
import make_fixtures as fx  # noqa: E402
import reasoning  # noqa: E402
import statemachine  # noqa: E402
import window  # noqa: E402

DB_ENGINES = ("postgresql", "mysql", "sqlserver", "valkey")
_COMMON = ["get_database_insight_metrics", "get_top_sql", "get_wait_events", "get_os_metrics", "capture_baseline",
           "query_prometheus", "get_prometheus_engine_metrics", "analyze_log_error_trend"]
EXPECTED_ALLOWED = {
    "postgresql": _COMMON + ["get_pg_*", "explain_pg_query", "get_postgresql_*", "get_window_top_sql"],
    "mysql": _COMMON + ["*mysql*", "get_window_top_sql"],
    "sqlserver": _COMMON + ["*sqlserver*"],
    "valkey": _COMMON + ["*elasticache*"],
}


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ── 도구 허용 목록 ──
def test_db_allowed_tools_are_the_same_literals():
    expected = {engine: [f"@dbops/diag___{t}" for t in tools] for engine, tools in EXPECTED_ALLOWED.items()}
    assert statemachine.ALLOWED_TOOLS == expected
    assert list(statemachine.ALLOWED_TOOLS) == list(DB_ENGINES)      # application 은 이 표에 없다 (분기가 따로 목록을 가짐)
    packed = json.dumps(expected)
    assert statemachine._ALLOWED_EXPR == ("{% $exists($lookup(" + packed + ", $target.engine)) ? $lookup("
                                          + packed + ", $target.engine) : ['@dbops'] %}")
    assert not any("appsignals" in p for tools in statemachine.ALLOWED_TOOLS.values() for p in tools)


# ── Health Check 정의 ──
def test_db_checks_equal_base_snapshot():
    # 의도한 차이는 PostgreSQL 점검 두 개뿐이다 (서버의 모든 데이터베이스를 본다, 2026-12-05):
    #   HC-PG-DEADTUP: 테이블을 datname 까지 묶는다 (이름이 같은 테이블이 다른 데이터베이스에도 있을 수 있다).
    #   HC-PG-CACHE  : postgres 데이터베이스 하나가 아니라 데이터베이스마다 계산한 값의 최솟값.
    #   둘 다 비정상일 때 가리키는 대상(subject: 데이터베이스 · 테이블)을 한 번 더 조회한다.
    # 그 밖의 점검은 기준 커밋의 정의와 같아야 한다.
    now, base = fx.checks_snapshot(checks), json.loads(_fixture("checks_db.json"))
    changed = {"HC-PG-CACHE", "HC-PG-DEADTUP"}
    for engine in DB_ENGINES:
        assert [c["id"] for c in now[engine]] == [c["id"] for c in base[engine]]
        for new, old in zip(now[engine], base[engine]):
            if engine == "postgresql" and new["id"] in changed:
                assert {k: new[k] for k in ("id", "kind", "unit", "abnormal")} == {k: old[k] for k in ("id", "kind", "unit", "abnormal")}
                assert set(new) - set(old) == {"subject"}
            else:
                assert new == old, new["id"]
    pg_now, pg_base = ({c["id"]: c for c in side["postgresql"]} for side in (now, base))
    dead = pg_now["HC-PG-DEADTUP"]
    assert dead["title"] == pg_base["HC-PG-DEADTUP"]["title"]
    assert dead["expr"] == pg_base["HC-PG-DEADTUP"]["expr"].replace("by (schemaname, relname)", "by (datname, schemaname, relname)")
    assert dead["expr"].count("by (datname, schemaname, relname)") == 4
    assert dead["subject"][1] == ["datname", "schemaname", "relname"] and dead["subject"][0].startswith("topk(1, ")
    cache = pg_now["HC-PG-CACHE"]
    assert 'datname="postgres"' in pg_base["HC-PG-CACHE"]["expr"] and "postgres" not in cache["expr"]
    assert cache["expr"].count('datname!~"|template[01]|rdsadmin"') == 3 and cache["expr"].count("by (pod, datname)") == 3
    assert cache["subject"][1] == ["datname"] and cache["subject"][0].startswith("bottomk(1, ")
    assert not [c["id"] for e in DB_ENGINES for c in now[e] if "subject" in c and c["id"] not in changed]
    assert set(checks.CHECKS) == {*DB_ENGINES, "application"}
    assert [checks.CHECKS[e] for e in DB_ENGINES] == [checks.PG, checks.MYSQL, checks.SQLSERVER, checks.VALKEY]


def test_checks_module_stays_self_contained():
    """콘솔이 checks.py 를 파일 경로로 불러온다 (workflow/src 가 sys.path 에 없음) → 표준 라이브러리 re 만 쓴다."""
    tree = ast.parse((WF / "src" / "checks.py").read_text(encoding="utf-8"))
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert imported == {"re"}


# ── 상태 머신: 분기를 켜지 않으면 추가 전과 같은 출력 ──
def test_write_without_app_is_exactly_build(tmp_path):
    prompts_dir = kit.make_prompts_dir(tmp_path / "prompts", with_app=True)
    expected = json.dumps(statemachine.build(kit.db_prompts()), ensure_ascii=False, indent=1)
    out = tmp_path / "asl.json"
    statemachine.write(out, prompts_dir)
    assert out.read_text(encoding="utf-8") == expected
    statemachine.write(out, prompts_dir, app_enabled=False)        # application/ 디렉터리가 있어도 읽지 않는다
    assert out.read_text(encoding="utf-8") == expected
    shutil.rmtree(prompts_dir / "application")
    statemachine.write(out, prompts_dir)
    assert out.read_text(encoding="utf-8") == expected


def test_write_without_app_with_real_prompts_is_exactly_build(tmp_path):
    real = AGENT / "harness-project" / "prompts"
    prompts = {n: (real / f"{n}.md").read_text(encoding="utf-8") for n in kit.DB_PROMPT_NAMES}
    out = tmp_path / "asl.json"
    statemachine.write(out, real)
    assert out.read_bytes() == json.dumps(statemachine.build(prompts), ensure_ascii=False, indent=1).encode("utf-8")


def test_existing_states_equal_except_one_inserted_route_rule():
    base = statemachine.build(kit.db_prompts())
    with_app = statemachine.build_with_app(kit.db_prompts(), kit.app_prompts())
    assert list(with_app["States"])[:len(base["States"])] == list(base["States"])      # 기존 상태의 순서도 같다
    assert {k: v for k, v in with_app.items() if k != "States"} == {k: v for k, v in base.items() if k != "States"}
    for name, state in base["States"].items():
        if name != "RouteIntake":
            assert with_app["States"][name] == state, name
    old, new = base["States"]["RouteIntake"], with_app["States"]["RouteIntake"]
    assert set(new) == set(old)
    assert new["Choices"][1:] == old["Choices"] and new["Default"] == old["Default"] and new["Type"] == old["Type"]
    assert len(new["Choices"]) == len(old["Choices"]) + 1
    # 분기를 만든 뒤에도 build() 는 추가 전과 같은 결과를 낸다 (공유 객체를 고치지 않음)
    assert statemachine.build(kit.db_prompts()) == base
    assert statemachine._CATCH_TO_FAIL == [{"ErrorEquals": ["States.ALL"], "Next": "FailReport",
                                           "Assign": {"error": "{% $states.errorOutput %}"}}]


# ── 빌드: 환경변수가 없으면 대상 목록·정의가 추가 전과 같다 ──
def test_build_without_environment_has_db_targets_and_plain_definition(tmp_path, monkeypatch):
    out = kit.run_build(build, monkeypatch, tmp_path, environment=None)
    assert (out / "package" / "config" / "targets.json").read_text(encoding="utf-8") == \
        json.dumps({"targets": kit.DB_TARGETS}, indent=1)
    expected = json.dumps(statemachine.build(kit.db_prompts()), ensure_ascii=False, indent=1)
    assert (out / "statemachine.asl.json").read_text(encoding="utf-8") == expected
    assert not any(n.startswith("App") for n in json.loads(expected)["States"])


def test_blank_environment_counts_as_unset(tmp_path, monkeypatch):
    out = kit.run_build(build, monkeypatch, tmp_path, environment="  ")
    assert json.loads((out / "package" / "config" / "targets.json").read_text(encoding="utf-8")) == \
        {"targets": kit.DB_TARGETS}
    assert "AppHealthCheck" not in json.loads((out / "statemachine.asl.json").read_text(encoding="utf-8"))["States"]


# ── reasoning: appsignals___ 가 아닌 입력은 추가 전 구현과 같은 값 ──
def _tool_name_before(tool) -> str:
    """기준 커밋의 reasoning._tool_name (그대로 옮김)."""
    raw = re.sub(r"^already_observed\s*:\s*", "", str(tool or "").strip())
    return re.split(r"[\s(:]", raw.removeprefix("diag___"), maxsplit=1)[0]


def _successful_before(row: dict) -> bool:
    """기준 커밋의 reasoning._successful (그대로 옮김)."""
    return row.get("status") == "done" and not row.get("result_has_error") and not row.get("error")


def _diag_names() -> list[str]:
    sys.path.insert(0, str(AGENT / "gateway" / "src"))
    import tool_registry  # noqa: PLC0415
    return sorted(tool_registry.TOOLS)


def test_tool_name_unchanged_for_diag_names_in_every_citation_form():
    names = _diag_names()
    assert len(names) == 54
    forms = ("{n}", "diag___{n}", "already_observed:{n}", "already_observed: diag___{n}", "already_observed :diag___{n}",
             "{n}(throughput)", "diag___{n}(db_identifier=pg)", "{n}: 대기 없음", "diag___{n} 결과", "  diag___{n}  ")
    for name in names:
        for form in forms:
            cited = form.format(n=name)
            assert reasoning._tool_name(cited) == _tool_name_before(cited) == name, cited


def test_tool_name_unchanged_for_random_inputs_not_naming_an_appsignals_tool():
    rng = random.Random(20261118)
    pieces = ["diag___", "already_observed:", "already_observed : ", "appsignals", "___", "_", " ", "(", ")", ":",
              "get_pg_locks", "find_traces", "HC-PG-CPU", "health_check", "조사 결과", "a", "B", "7", "-", "."]
    checked = 0
    while checked < 1000:
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 8)))
        # 새 동작이 달라지도록 의도한 입력(접두사 정리 뒤 appsignals___ 로 시작)만 제외한다
        if re.sub(r"^already_observed\s*:\s*", "", text.strip()).startswith("appsignals___"):
            continue
        assert reasoning._tool_name(text) == _tool_name_before(text), repr(text)
        checked += 1
    for value in (None, "", 0, 12, ["diag___x"], {"tool": "x"}):
        assert reasoning._tool_name(value) == _tool_name_before(value)


def test_successful_unchanged_for_rows_of_other_tools():
    statuses = ("done", "error", "running", "denied", None)
    flags = (None, False, True)
    errors = (None, "", "AccessDenied")
    tools = (None, "", "diag___get_pg_locks", "get_pg_locks", "query_prometheus", "diag___appsignals___x", "appsignals")
    previews = (None, "", "ok", "APPSIGNALS_TOOL_ERROR: refused", {"error": "x"})
    count = 0
    for status, flag, error, tool, preview in itertools.product(statuses, flags, errors, tools, previews):
        row = {"status": status, "result_has_error": flag, "error": error, "tool": tool, "result_preview": preview}
        row = {k: v for k, v in row.items() if v is not None}
        assert reasoning._successful(row) == _successful_before(row), row
        assert isinstance(reasoning._successful(row), bool)
        count += 1
    assert count == 5 * 3 * 3 * 7 * 5


# ── 리포트·Intake: 기준 커밋 코드의 결과와 같다 ──
def test_db_report_equals_base_fixture():
    # E2E4-m2: 토큰 줄만 의도적으로 바꿨다(합계와 캐시 토큰을 함께 표시). 나머지 줄은 기준 커밋 결과와 같아야 한다.
    before, after = "- 토큰: 입력 123,456 / 출력 7,890\n", "- 토큰: 합계 131,346 (입력 123,456 / 출력 7,890)\n"
    base = _fixture("report_pg.md")
    assert base.count(before) == 1
    assert fx.report_markdown(finalize) == base.replace(before, after)
    assert fx.target_lines(finalize) == json.loads(_fixture("target_lines.json"))


def test_db_intake_equals_base_fixture():
    # 의도한 추가 두 가지만 다르다: 점검 목록을 대상의 종류에 맞추려고 ctx 에 kind · role 을 더했다 (checks.for_target —
    # 클러스터가 아닌 RDS 인스턴스 대상). Aurora 클러스터의 나머지 값은 기준 커밋 결과와 같아야 한다.
    result = fx.intake_result(intake, window)
    added = {key: result["ctx"].pop(key) for key in ("kind", "role")}
    assert added == {"kind": "aurora_cluster", "role": "writer"}
    # 2026-12-15 의 의도한 추가 하나 더: 조사 결과를 쓰는 언어를 META 에 남긴다 (요청에 없으면 배포 기본값, 그것도 없으면 ko)
    result["meta_keys"].remove("language")
    assert result == json.loads(_fixture("intake_pg.json"))


def test_fixtures_were_produced_by_the_base_commit():
    """fixtures_app 의 파일이 지금 코드가 아니라 기준 커밋 코드의 결과임을 다시 만들어 확인한다 (git 이력이 있을 때만)."""
    repo = fx.REPO
    if shutil.which("git") is None or subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{fx.BASE_COMMIT}^{{commit}}"], capture_output=True).returncode:
        pytest.skip(f"기준 커밋 {fx.BASE_COMMIT} 을 읽을 수 없음")
    done = kit.run_argv([sys.executable, str(FIXTURES / "make_fixtures.py"), "--check"], capture_output=True,
                        text=True, timeout=120, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"{len(fx.FILES)}/{len(fx.FILES)}" in done.stdout


# ── DB 대상 경로는 app_service 모듈을 불러오지 않는다 ──
def test_db_path_never_imports_app_service():
    code = """
import sys
import handler, intake, finalize, window, context
assert "app_service" not in sys.modules, "handler import 가 app_service 를 불러옴"
import make_fixtures as fx
fx.intake_result(intake, window)
fx.report_markdown(finalize)
assert "app_service" not in sys.modules, "DB 대상 처리 중 app_service 를 불러옴"
print("ok")
"""
    done = kit.run_python(code, [WF / "src", FIXTURES])
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stdout + done.stderr


# ── 같은 패키지를 쓰는 다른 Lambda ──
@pytest.mark.parametrize("environment", [None, kit.ENVIRONMENT])
def test_built_package_imports_approval_and_session_read(tmp_path, monkeypatch, environment):
    out = kit.run_build(build, monkeypatch, tmp_path, environment=environment)
    pkg = kit.unzip(out / "dbops-steps.zip", tmp_path / "unzipped")
    names = {p.relative_to(pkg).as_posix() for p in pkg.rglob("*") if p.is_file()}
    assert {f.name for f in (WF / "src").glob("*.py")} <= names and "app_service.py" in names
    assert "app_services.json" not in names and "config/app_services.json" not in names
    code = """
import sys
import approval, session_read
assert approval.lambda_handler and session_read.lambda_handler
assert "app_service" not in sys.modules
import handler
assert set(handler.STEPS) >= {"intake", "context", "parse", "report"}
print("ok")
"""
    done = kit.run_python(code, [pkg], APPROVAL_TABLE="approvals", JOURNAL_TABLE="journal", DIAG_FUNCTION="diag")
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stdout + done.stderr
