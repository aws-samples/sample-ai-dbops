"""The language an investigation is written in travels from the request to every message the model gets.

A request may carry `language` ("ko" | "en"; the console sends the screen language). Intake keeps it with the
incident (META.language) and returns it; the state machine hands it to the steps that build model messages, and each
message has a top-level `language` that the prompts' output rule refers to. Without it the deployment default
(DBOPS_LANGUAGE) applies, and Korean when that is not set either.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
import statemachine  # noqa: E402

PROMPTS = ROOT.parent / "harness-project" / "prompts"
RULE = "문자열은 입력 `language` 의 언어로 씁니다(`en` 은 영어, 그 밖은 한국어)."


@pytest.mark.parametrize("value, env, expected", [
    ("en", None, "en"), ("ko", None, "ko"), (" EN ", None, "en"),
    ("", None, "ko"), (None, None, "ko"), ("fr", None, "ko"), (7, None, "ko"),
    ("", "en", "en"), ("fr", "en", "en"), ("ko", "en", "ko"), ("", "xx", "ko"),
])
def test_request_language_then_deployment_default_then_korean(monkeypatch, value, env, expected):
    monkeypatch.delenv("DBOPS_LANGUAGE", raising=False)
    if env is not None:
        monkeypatch.setenv("DBOPS_LANGUAGE", env)
    assert common.output_language(value) == expected


def test_state_machine_hands_the_language_from_the_request_to_the_message_builders():
    prompts = {name: (PROMPTS / f"{name}.md").read_text(encoding="utf-8") for name in ("hypothesize", "verify", "judge", "planner", "postcheck")}
    app_prompts = {name: (PROMPTS / "application" / f"{name}.md").read_text(encoding="utf-8") for name in statemachine.APP_PROMPT_NAMES}
    states = statemachine.build_with_app(prompts, app_prompts)["States"]
    intake = json.dumps(states["Intake"], ensure_ascii=False)
    assert "$exists($states.input.language) ? $states.input.language : ''" in intake
    # both the DB rule and the application rule keep it as a variable of the run
    for rule in states["RouteIntake"]["Choices"]:
        if rule.get("Next") in ("HealthCheck", "AppHealthCheck"):
            assert rule["Assign"]["language"] == "{% $states.input.language %}"
    # …and the steps that build a message from scratch get it (the others read it from the first message)
    builders = [name for name, state in states.items() if '"language": "{% $language %}"' in json.dumps(state, ensure_ascii=False)]
    assert {"Summarize", "PostcheckInput"} <= set(builders), builders
    assert any(name.startswith("App") for name in builders), builders


@pytest.mark.parametrize("name", ["hypothesize", "verify", "judge", "planner", "postcheck", "investigator",
                                   "application/hypothesize", "application/verify", "application/judge"])
def test_workflow_prompts_take_the_output_language_from_the_input(name):
    text = (PROMPTS / f"{name}.md").read_text(encoding="utf-8")
    assert text.count(RULE) == 1
    assert "한국어로 씁니다" not in text


@pytest.mark.parametrize("name", ["ask", "application/ask"])
def test_ask_prompts_answer_in_the_input_language(name):
    text = (PROMPTS / f"{name}.md").read_text(encoding="utf-8")
    assert "언어는 입력의 `language` 를 따릅니다: `en` 이면 영어" in text
    assert "한국어 Markdown" not in text


def test_an_english_investigation_carries_the_instruction_in_the_message_and_a_korean_one_is_unchanged(monkeypatch):
    # The prompts and their examples are Korean: with "language": "en" alone some strings came out in Korean
    # (live 2026-12-15: hypotheses and recommendations of a service investigation, a phrase of a rollback plan).
    monkeypatch.delenv("DBOPS_LANGUAGE", raising=False)
    english = common.language_fields("en")
    assert english["language"] == "en" and english["output_language"] == common.ENGLISH_OUTPUT
    assert "in English" in common.ENGLISH_OUTPUT and not __import__("re").search("[가-힣]", common.ENGLISH_OUTPUT)
    assert common.language_fields("ko") == {"language": "ko"} and common.language_fields(None) == {"language": "ko"}
    # every message a step builds takes its language from this one place
    sources = {name: (ROOT / "src" / f"{name}.py").read_text(encoding="utf-8") for name in ("healthcheck", "reasoning", "finalize", "mitigation")}
    assert all("**language_fields(" in text and '"language": output_language(' not in text for text in sources.values()), sorted(sources)

