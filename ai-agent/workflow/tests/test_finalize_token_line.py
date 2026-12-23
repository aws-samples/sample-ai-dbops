"""
E2E4-m2: 리포트 토큰 줄이 합계와 캐시 토큰을 숨기지 않는지 고정하는 시험 (AWS 호출 없음).

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests/test_finalize_token_line.py
"""

import sys
from pathlib import Path

WF = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WF / "src"), str(WF), str(WF / "tests" / "fixtures_app")]

import app_testkit as kit  # noqa: E402

kit.set_test_env()

import finalize  # noqa: E402


def test_cache_keys_absent_shows_remainder_as_cache():
    # 검증 환경 실측 형태: 입력 16 / 출력 17,261 / 합계 208,721 → 남는 191,444 가 캐시 등으로 보인다
    line = finalize._token_line({"InputTokens": 16, "OutputTokens": 17261, "TotalTokens": 208721})
    assert line == "- 토큰: 합계 208,721 (입력 16 / 출력 17,261 / 캐시 등(합계−입력−출력) 191,444)"


def test_total_equal_to_input_plus_output_adds_nothing():
    line = finalize._token_line({"InputTokens": 123456, "OutputTokens": 7890, "TotalTokens": 131346})
    assert line == "- 토큰: 합계 131,346 (입력 123,456 / 출력 7,890)"


def test_cache_keys_present_are_listed_by_kind():
    usage = {"InputTokens": 10, "OutputTokens": 20, "TotalTokens": 330,
             "CacheReadInputTokens": 200, "CacheWriteInputTokens": 100}
    assert finalize._token_line(usage) == "- 토큰: 합계 330 (입력 10 / 출력 20 / 캐시 읽기 200 / 캐시 쓰기 100)"


def test_partial_cache_keys_do_not_hide_the_rest():
    usage = {"InputTokens": 10, "OutputTokens": 20, "TotalTokens": 330, "CacheReadInputTokens": 200}
    line = finalize._token_line(usage)
    assert line == "- 토큰: 합계 330 (입력 10 / 출력 20 / 캐시 읽기 200 / 기타(합계−입력−출력−캐시) 100)"


def test_missing_total_keeps_old_shape_and_negative_rest_is_not_shown():
    assert finalize._token_line({"InputTokens": 5, "OutputTokens": 7}) == "- 토큰: 입력 5 / 출력 7"
    assert finalize._token_line({"InputTokens": 5, "OutputTokens": 7, "TotalTokens": 3}) == "- 토큰: 합계 3 (입력 5 / 출력 7)"
    assert finalize._token_line({}) == "- 토큰: 입력 0 / 출력 0"


def test_sum_usage_adds_cache_keys_and_ignores_non_numbers():
    outputs = [
        {"Usage": {"InputTokens": 1, "OutputTokens": 2, "TotalTokens": 10, "CacheReadInputTokens": 7}},
        {"Usage": {"InputTokens": 3, "OutputTokens": 4, "TotalTokens": 20, "CacheReadInputTokens": 13,
                   "CacheWriteInputTokens": True, "cacheNote": "x"}},
        {"Usage": None}, None, {},
    ]
    total = finalize._sum_usage(outputs)
    assert total == {"InputTokens": 4, "OutputTokens": 6, "TotalTokens": 30, "CacheReadInputTokens": 20}
    assert finalize._token_line(total) == "- 토큰: 합계 30 (입력 4 / 출력 6 / 캐시 읽기 20)"


def test_sum_usage_checks_repeated_cache_keys_too():
    # 같은 캐시 키가 뒤 응답에 bool·문자열로 와도 더하지 않고 예외도 내지 않는다
    outputs = [{"Usage": {"InputTokens": 1, "OutputTokens": 1, "TotalTokens": 9, "CacheReadInputTokens": 7}},
               {"Usage": {"CacheReadInputTokens": True}},
               {"Usage": {"CacheReadInputTokens": "invalid"}},
               {"Usage": {"CacheReadInputTokens": 3}}]
    assert finalize._sum_usage(outputs) == {"InputTokens": 1, "OutputTokens": 1, "TotalTokens": 9, "CacheReadInputTokens": 10}
