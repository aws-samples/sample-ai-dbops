"""
aideploy/link.py 오프라인 시험: 콘솔의 AI 연결(server.BE)을 그 자리에서 바꾸는 단 하나의 곳. AWS 호출 없음.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_link.py
"""

import os
import re
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import server  # noqa: E402
import app_kit as kit  # noqa: E402
from aideploy import link as link_mod  # noqa: E402

SERVER_GLOBALS = ("BE", "AGENT_ERROR", "INFRA_PREFIX", "AIDEPLOY", "MODULES")


@pytest.fixture
def state(monkeypatch):
    """server.py 의 globals() 와 같은 모양의 dict. Backend 는 만들 때의 접두사를 기억하는 대역."""
    monkeypatch.setenv("INFRA_PREFIX", kit.CONSOLE_PREFIX)
    backend = type("Backend", (kit.FakeBackend,), {"made": 0, "fail": None})
    values = {"INFRA_PREFIX": kit.CONSOLE_PREFIX, "BE": None, "AGENT_ERROR": link_mod.FAILED}
    values["Backend"] = lambda: backend(values)
    values["backend_class"] = backend
    return values


def make(state, **options):
    return link_mod.Link(state, skip_agent=options.pop("skip_agent", False), clock=lambda: kit.NOW, **options)


def test_link__reload_success_swaps_the_backend_and_clears_the_error(state):
    link = make(state)
    assert link.console_prefix == kit.CONSOLE_PREFIX and link.backend() is None
    assert link.connection() == {"ready": False, "targets": 0, "amp": False, "harness": False, "checked_at": None}
    out = link.reload()
    assert isinstance(state["BE"], kit.FakeBackend) and link.backend() is state["BE"] and state["AGENT_ERROR"] is None
    assert out == {"ready": True, "targets": 2, "amp": True, "harness": False, "checked_at": "2026-11-18T11:06:40Z"}
    assert state["backend_class"].made == 1


def test_link__reload_switches_the_prefix_in_the_global_and_the_environment_before_building(state):
    link = make(state)
    link.reload(kit.PREFIX)
    assert state["INFRA_PREFIX"] == kit.PREFIX and os.environ["INFRA_PREFIX"] == kit.PREFIX
    assert state["BE"].prefix == kit.PREFIX                  # Backend 는 만들 때 새 접두사를 읽었다
    assert link.console_prefix == kit.CONSOLE_PREFIX         # 시작할 때의 값은 그대로 기억한다
    link.reload()                                            # 접두사를 주지 않으면 콘솔의 값으로 돌아간다
    assert state["INFRA_PREFIX"] == kit.CONSOLE_PREFIX and os.environ["INFRA_PREFIX"] == kit.CONSOLE_PREFIX
    assert state["BE"].prefix == kit.CONSOLE_PREFIX


@pytest.mark.parametrize("error", [SystemExit("에이전트 스택 Export 가 없습니다: 'example-env-StateMachineArn'"),
                                   RuntimeError("AccessDenied for " + kit.CALLER)])
def test_link__reload_failure_without_a_backend_reports_the_type_only(state, error):
    """main() 과 같이 SystemExit 도 받는다. 문장은 남기지 않는다."""
    state["backend_class"].fail = error
    link = make(state)
    out = link.reload(kit.PREFIX)
    assert out["ready"] is False and out["targets"] == 0 and out["error"] == type(error).__name__
    assert state["BE"] is None and state["AGENT_ERROR"] == link_mod.FAILED + link_mod.HINT
    assert not kit.leaks(out) and "Export" not in str(out)
    assert state["INFRA_PREFIX"] == kit.PREFIX               # 접두사는 정해진 대로 둔다 (다음 시도가 같은 값을 쓴다)


def test_link__reload_failure_keeps_an_already_connected_backend(state):
    link = make(state)
    link.reload()
    connected = state["BE"]
    state["backend_class"].fail = SystemExit("no exports")
    out = link.reload(kit.PREFIX)
    assert state["BE"] is connected and state["AGENT_ERROR"] is None
    assert out["ready"] is True and out["targets"] == 2 and out["error"] == "SystemExit"


def test_link__disconnect_drops_the_backend_and_points_to_the_page(state):
    link = make(state)
    link.reload(kit.PREFIX)
    made = state["backend_class"].made
    out = link.reload(disconnect=True)
    assert state["BE"] is None and state["AGENT_ERROR"] == link_mod.NOT_DEPLOYED + link_mod.HINT
    assert out == {"ready": False, "targets": 0, "amp": False, "harness": False, "checked_at": "2026-11-18T11:06:40Z"}
    assert state["INFRA_PREFIX"] == kit.CONSOLE_PREFIX and os.environ["INFRA_PREFIX"] == kit.CONSOLE_PREFIX
    assert state["backend_class"].made == made               # 끊을 때는 연결을 만들지 않는다


def test_link__skip_agent_changes_nothing(state):
    state["AGENT_ERROR"] = "AI 연결을 시작하지 않았습니다. 설치 후 --skip-agent 없이 다시 시작하세요."
    before = dict(state)
    link = make(state, skip_agent=True)
    for call in (lambda: link.reload(kit.PREFIX), lambda: link.reload(disconnect=True), link.reload):
        out = call()
        assert out["error"] == "agent_skipped" and out["ready"] is False
    link.add_hint()
    assert state == before and os.environ["INFRA_PREFIX"] == kit.CONSOLE_PREFIX
    assert state["backend_class"].made == 0 and link.checked_at is None


def test_link__hint_text_is_appended_once_and_only_without_a_backend(state):
    link = make(state)
    link.add_hint()
    link.add_hint()
    assert state["AGENT_ERROR"] == link_mod.FAILED + " 'AI 장애 대응 › AI 스택 배포' 화면에서 배포 상태를 확인하세요."
    state["AGENT_ERROR"] = None                              # 문장이 없으면 서버의 기본 문장에 붙인다
    link.add_hint()
    assert state["AGENT_ERROR"] == link_mod.NOT_CONFIGURED + link_mod.HINT
    link.reload()
    link.add_hint()
    assert state["AGENT_ERROR"] is None                      # 연결되어 있으면 붙이지 않는다


def test_link__connection_reads_any_backend_shape_without_raising(state):
    link = make(state)
    for backend, expected in ((object(), (True, 0, False, False)),
                              (type("B", (), {"targets": None, "agent": None})(), (True, 0, False, False)),
                              (type("B", (), {"targets": 7})(), (True, 0, False, False)),
                              (type("B", (), {"targets": [1], "agent": type("A", (), {"harness_arn": "x"})()})(),
                               (True, 1, False, True))):
        state["BE"] = backend
        out = link.connection()
        assert (out["ready"], out["targets"], out["amp"], out["harness"]) == expected


def test_link__real_server_globals_are_swapped_and_restored(monkeypatch):
    """server.py 의 실제 globals() 로: 요청 처리기가 읽는 전역이 바뀐다. 시험이 끝나면 모든 전역이 원래대로다."""
    before = {name: getattr(server, name) for name in SERVER_GLOBALS}
    before_env = os.environ.get("INFRA_PREFIX")
    with monkeypatch.context() as patch:
        patch.setenv("INFRA_PREFIX", kit.CONSOLE_PREFIX)
        patch.setattr(server, "INFRA_PREFIX", kit.CONSOLE_PREFIX)
        patch.setattr(server, "BE", None)
        patch.setattr(server, "AGENT_ERROR", link_mod.FAILED)
        patch.setattr(server, "Backend", lambda: kit.FakeBackend(vars(server)))
        link = link_mod.Link(vars(server), skip_agent=False)
        out = link.reload(kit.PREFIX)
        assert out["ready"] is True and server.BE.prefix == kit.PREFIX and server.INFRA_PREFIX == kit.PREFIX
        assert server.AGENT_ERROR is None and os.environ["INFRA_PREFIX"] == kit.PREFIX
        link.reload(disconnect=True)
        assert server.BE is None and "AI 스택 배포" in server.AGENT_ERROR and server.INFRA_PREFIX == kit.CONSOLE_PREFIX
    assert {name: getattr(server, name) for name in SERVER_GLOBALS} == before
    assert os.environ.get("INFRA_PREFIX") == before_env


def test_link__only_link_assigns_the_server_globals():
    """BE, AGENT_ERROR, INFRA_PREFIX, os.environ["INFRA_PREFIX"] 를 대입하는 코드는 이 패키지에서 link.py 뿐이다."""
    assign = re.compile(r"""\[\s*["'](BE|AGENT_ERROR)["']\s*\]\s*=[^=]|os\.environ\[\s*["']INFRA_PREFIX["']\s*\]\s*=[^=]"""
                        r"""|state\[\s*["']INFRA_PREFIX["']\s*\]\s*=[^=]|\.update\([^)]*\b(BE|AGENT_ERROR)\s*=""")
    found = {}
    for path in sorted((CONSOLE / "aideploy").glob("*.py")):
        hits = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if assign.search(line)]
        if hits:
            found[path.name] = hits
    assert set(found) == {"link.py"}, found
    source = (CONSOLE / "aideploy" / "link.py").read_text(encoding="utf-8")
    for name in ('state["BE"]', 'state["AGENT_ERROR"]', 'state["INFRA_PREFIX"]', 'os.environ["INFRA_PREFIX"]'):
        assert name in source
