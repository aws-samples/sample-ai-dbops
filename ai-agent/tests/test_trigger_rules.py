"""
T1 트리거 규칙 엔진(:mod:`trigger.rules`) 단위 테스트.

DB/네트워크 접속 없음. 순수 함수 판정과 설정 검증만 검사한다.

실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from trigger.rules import (  # noqa: E402
    REASON_ABSOLUTE,
    REASON_DECREASE,
    REASON_INCREASE,
    RuleConfigError,
    evaluate,
    is_deep_dive,
    is_excluded,
    validate_rule,
    validate_schedules,
)

UTC = timezone.utc
KST = timezone(timedelta(hours=9))

# 설명용 수치(기본값 확정 아님): min=10, absolute=50, increase=30, decrease=30.
CPU_RULE = {"min": 10, "absolute": 50, "increase_percent": 30, "cooldown_seconds": 3600}
QPS_RULE = {"min": 100, "increase_percent": 50, "decrease_percent": 30}


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


class TestValidateRule(unittest.TestCase):
    def test_minimal_rules_accepted(self):
        for rule in (
            {"absolute": 50},
            {"increase_percent": 30},
            {"decrease_percent": 30},
            {"max": 70},
            CPU_RULE,
            QPS_RULE,
        ):
            validate_rule(rule)

    def test_unknown_key_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_rule({"absolute": 50, "increase_pct": 30})

    def test_rule_without_any_trigger_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_rule({"min": 10, "cooldown_seconds": 3600})

    def test_non_dict_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_rule([("absolute", 50)])

    def test_bool_value_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_rule({"absolute": True})

    def test_non_finite_value_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(RuleConfigError):
                validate_rule({"absolute": bad})

    def test_non_numeric_value_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_rule({"absolute": "50"})

    def test_negative_min_and_cooldown_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_rule({"absolute": 50, "min": -1})
        with self.assertRaises(RuleConfigError):
            validate_rule({"absolute": 50, "cooldown_seconds": -1})

    def test_non_positive_percent_rejected(self):
        for value in (0, -5):
            with self.assertRaises(RuleConfigError):
                validate_rule({"increase_percent": value})
            with self.assertRaises(RuleConfigError):
                validate_rule({"decrease_percent": value})

    def test_zero_min_and_zero_cooldown_allowed(self):
        validate_rule({"absolute": 50, "min": 0, "cooldown_seconds": 0})

    def test_negative_absolute_and_max_rejected(self):
        # 대상 메트릭은 음수를 갖지 않으므로 음수 임계치는 설정 오류다.
        with self.assertRaises(RuleConfigError):
            validate_rule({"absolute": -5})
        with self.assertRaises(RuleConfigError):
            validate_rule({"max": -1})

    def test_zero_absolute_and_max_allowed(self):
        validate_rule({"absolute": 0, "max": 0})

    def test_evaluate_propagates_rule_error(self):
        with self.assertRaises(RuleConfigError):
            evaluate({"bogus": 1}, 10, 5)


class TestEvaluateUserConfirmedCases(unittest.TestCase):
    """사용자가 '완전 정확함'이라고 확인한 CPU 예제 3건."""

    def test_low_level_noise_below_min_is_skipped(self):
        # 3% -> 5%: 상대 66% 상승이지만 min(10) 미만이라 제외.
        self.assertEqual(evaluate(CPU_RULE, 5, 3), [])

    def test_relative_increase_triggers_below_absolute(self):
        # 직전 1분 평균 30 -> 현재 39: 정확히 30% 상승, 절대 50 미만.
        self.assertEqual(evaluate(CPU_RULE, 39, 30), [REASON_INCREASE])

    def test_absolute_triggers_regardless_of_increase(self):
        # 현재 55: 증가율 미충족(54 -> 55)이어도 절대 임계치로 발동.
        self.assertEqual(evaluate(CPU_RULE, 55, 54), [REASON_ABSOLUTE])

    def test_or_semantics_can_report_both_reasons(self):
        self.assertEqual(
            evaluate(CPU_RULE, 60, 30), [REASON_ABSOLUTE, REASON_INCREASE]
        )

    def test_min_gate_blocks_absolute_when_min_above_absolute(self):
        # 모순된 설정(min > absolute)은 금지하지 않는다. min 이 게이트로 동작함을 고정.
        # 기준값은 유효해야 하므로(무효 기준값은 판정 전체 skip) 명시적으로 준다.
        self.assertEqual(evaluate({"min": 80, "absolute": 50}, 55, 50), [])


class TestEvaluateBoundaries(unittest.TestCase):
    def test_absolute_boundary_is_inclusive(self):
        # 절대 판정에도 유효한 기준값이 전제이므로 seed 기준값을 명시한다.
        self.assertEqual(evaluate({"absolute": 50}, 50, 50), [REASON_ABSOLUTE])
        self.assertEqual(evaluate({"absolute": 50}, 49.999, 50), [])

    def test_min_boundary_is_inclusive(self):
        rule = {"min": 10, "increase_percent": 30}
        self.assertEqual(evaluate(rule, 10, 5), [REASON_INCREASE])
        self.assertEqual(evaluate(rule, 9.999, 5), [])

    def test_exact_threshold_survives_float_error(self):
        # (9.1 - 7) / 7 * 100 == 29.999999999999996 인 사례도 30% 로 인정한다.
        rule = {"increase_percent": 30}
        self.assertEqual(evaluate(rule, 9.1, 7), [REASON_INCREASE])
        self.assertEqual(evaluate(rule, 39, 30), [REASON_INCREASE])
        self.assertEqual(evaluate(rule, 130, 100), [REASON_INCREASE])

    def test_just_below_threshold_does_not_trigger(self):
        self.assertEqual(evaluate({"increase_percent": 30}, 38.9, 30), [])

    def test_decrease_boundary_is_inclusive(self):
        self.assertEqual(evaluate({"decrease_percent": 30}, 70, 100), [REASON_DECREASE])
        self.assertEqual(evaluate({"decrease_percent": 30}, 70.1, 100), [])


class TestEvaluateDecrease(unittest.TestCase):
    """감소형: 현재값 min 게이트를 적용하지 않는다(사용자 확정)."""

    def test_large_drop_to_zero_is_detected_below_min(self):
        self.assertEqual(evaluate(QPS_RULE, 0, 1000), [REASON_DECREASE])

    def test_drop_below_min_is_detected(self):
        self.assertEqual(evaluate(QPS_RULE, 50, 1000), [REASON_DECREASE])

    def test_low_activity_drop_still_detected_without_baseline_min(self):
        # baseline_min 은 미승인 제안이므로 3 -> 0 도 감지한다.
        self.assertEqual(evaluate(QPS_RULE, 0, 3), [REASON_DECREASE])

    def test_increase_still_requires_min(self):
        self.assertEqual(evaluate(QPS_RULE, 90, 50), [])
        self.assertEqual(evaluate(QPS_RULE, 150, 100), [REASON_INCREASE])

    def test_increase_and_decrease_are_mutually_exclusive(self):
        rule = {"increase_percent": 10, "decrease_percent": 10}
        self.assertEqual(evaluate(rule, 200, 100), [REASON_INCREASE])
        self.assertEqual(evaluate(rule, 50, 100), [REASON_DECREASE])
        self.assertEqual(evaluate(rule, 100, 100), [])


class TestEvaluateInvalidInputs(unittest.TestCase):
    def test_missing_current_skips_everything(self):
        self.assertEqual(evaluate(CPU_RULE, None, 30), [])

    def test_non_finite_current_skips_everything(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            self.assertEqual(evaluate(CPU_RULE, bad, 30), [])

    def test_bool_current_skips_everything(self):
        self.assertEqual(evaluate({"absolute": 0.5}, True, 0.4), [])

    def test_non_numeric_current_skips_everything(self):
        self.assertEqual(evaluate(CPU_RULE, "55", 30), [])

    def test_zero_baseline_skips_entire_metric_including_absolute(self):
        # 사용자 최종 확정(2026-10-18): 기준값 0 -> 절대 분기까지 포함해 전체 skip.
        self.assertEqual(evaluate(CPU_RULE, 39, 0), [])
        self.assertEqual(evaluate(CPU_RULE, 55, 0), [])
        self.assertEqual(evaluate(CPU_RULE, 999, 0), [])

    def test_missing_baseline_skips_entire_metric_including_absolute(self):
        self.assertEqual(evaluate(CPU_RULE, 39, None), [])
        self.assertEqual(evaluate(CPU_RULE, 55, None), [])

    def test_non_finite_baseline_skips_entire_metric_including_absolute(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            self.assertEqual(evaluate(CPU_RULE, 39, bad), [])
            self.assertEqual(evaluate(CPU_RULE, 55, bad), [])

    def test_bool_baseline_skips_entire_metric(self):
        self.assertEqual(evaluate({"increase_percent": 10}, 39, True), [])
        self.assertEqual(evaluate({"absolute": 10}, 39, True), [])

    def test_absolute_only_rule_also_requires_valid_baseline(self):
        # 기준 데이터가 없는 첫 샘플(워밍업)은 절대 임계치만 설정된 규칙도 발동 안 함.
        # 상한 통지가 필요한 값은 디스패처의 SNS ``max`` 경로가 독립 처리한다.
        rule = {"absolute": 50, "max": 70}
        self.assertEqual(evaluate(rule, 90, None), [])
        self.assertEqual(evaluate(rule, 90, 0), [])
        self.assertEqual(evaluate(rule, 90, 80), [REASON_ABSOLUTE])

    def test_negative_baseline_skips_entire_metric(self):
        self.assertEqual(evaluate(QPS_RULE, 500, -1000), [])
        self.assertEqual(evaluate({"absolute": 50}, 500, -1000), [])

    def test_decrease_rule_skipped_when_baseline_invalid(self):
        for bad in (None, 0, -1, float("nan")):
            self.assertEqual(evaluate({"decrease_percent": 30}, 0, bad), [])

    def test_negative_current_skips_relative(self):
        self.assertEqual(evaluate(QPS_RULE, -5, 1000), [])

    def test_measured_zero_current_differs_from_zero_baseline(self):
        rule = {"decrease_percent": 30}
        self.assertEqual(evaluate(rule, 0, 1000), [REASON_DECREASE])  # 100% 감소
        self.assertEqual(evaluate(rule, 0, 0), [])                    # 기준 0 -> 전체 무시

    def test_max_and_cooldown_are_never_reasons(self):
        rule = {"max": 70, "absolute": 50, "cooldown_seconds": 60}
        self.assertEqual(evaluate(rule, 90, 10), [REASON_ABSOLUTE])


DEEP_DIVE_CONFIG = {
    "timezone": "Asia/Seoul",
    "servers": [
        {
            "server_id": "mysql-prod-1",
            "periods": [
                {"start": "2026-10-18T02:00:00", "end": "2026-10-18T06:00:00"},
                {"start": "2026-10-20T00:00:00", "end": "2026-10-21T00:00:00"},
            ],
        }
    ],
}


class TestIsDeepDive(unittest.TestCase):
    def test_inside_period(self):
        self.assertTrue(
            is_deep_dive("mysql-prod-1", utc(2026, 10, 17, 18, 0), DEEP_DIVE_CONFIG)
        )  # KST 2026-10-18 03:00

    def test_half_open_boundaries(self):
        start = datetime(2026, 10, 18, 2, 0, tzinfo=KST)
        end = datetime(2026, 10, 18, 6, 0, tzinfo=KST)
        self.assertTrue(is_deep_dive("mysql-prod-1", start, DEEP_DIVE_CONFIG))
        self.assertFalse(is_deep_dive("mysql-prod-1", end, DEEP_DIVE_CONFIG))
        self.assertFalse(
            is_deep_dive(
                "mysql-prod-1", start - timedelta(microseconds=1), DEEP_DIVE_CONFIG
            )
        )

    def test_expired_period_returns_to_normal_mode(self):
        self.assertFalse(
            is_deep_dive("mysql-prod-1", utc(2026, 10, 25, 0, 0), DEEP_DIVE_CONFIG)
        )

    def test_other_server_not_affected(self):
        self.assertFalse(
            is_deep_dive("mysql-prod-2", utc(2026, 10, 17, 18, 0), DEEP_DIVE_CONFIG)
        )

    def test_naive_now_rejected(self):
        with self.assertRaises(RuleConfigError):
            is_deep_dive("mysql-prod-1", datetime(2026, 10, 18, 3, 0), DEEP_DIVE_CONFIG)

    def test_duplicate_server_entries_are_unioned(self):
        config = {
            "timezone": "Asia/Seoul",
            "servers": [
                {"server_id": "a", "periods": [
                    {"start": "2026-10-18T00:00:00", "end": "2026-10-18T01:00:00"}]},
                {"server_id": "a", "periods": [
                    {"start": "2026-10-19T00:00:00", "end": "2026-10-19T01:00:00"}]},
            ],
        }
        self.assertTrue(is_deep_dive("a", datetime(2026, 10, 19, 0, 30, tzinfo=KST), config))


EXCLUSION_CONFIG = {
    "timezone": "Asia/Seoul",
    "servers": [
        {
            "server_id": "mysql-prod-1",
            "windows": [
                {"start": "02:00", "end": "03:00", "days": ["mon", "wed"]},
                {"start": "23:00", "end": "01:00", "days": ["fri"]},
                {"start_at": "2026-11-01T22:00:00", "end_at": "2026-11-02T02:00:00"},
            ],
        },
        {
            "server_id": "mysql-prod-2",
            "windows": [{"start": "04:00", "end": "04:30", "days": ["daily"]}],
        },
    ],
}


class TestIsExcluded(unittest.TestCase):
    def test_recurring_weekday_window(self):
        mon = datetime(2026, 10, 19, 2, 30, tzinfo=KST)  # 월요일
        self.assertTrue(is_excluded("mysql-prod-1", mon, EXCLUSION_CONFIG))
        tue = datetime(2026, 10, 20, 2, 30, tzinfo=KST)
        self.assertFalse(is_excluded("mysql-prod-1", tue, EXCLUSION_CONFIG))

    def test_recurring_half_open_boundaries(self):
        self.assertTrue(
            is_excluded("mysql-prod-1", datetime(2026, 10, 19, 2, 0, tzinfo=KST),
                        EXCLUSION_CONFIG)
        )
        self.assertFalse(
            is_excluded("mysql-prod-1", datetime(2026, 10, 19, 3, 0, tzinfo=KST),
                        EXCLUSION_CONFIG)
        )

    def test_overnight_window_belongs_to_start_day(self):
        fri_late = datetime(2026, 10, 23, 23, 30, tzinfo=KST)   # 금 23:30
        sat_early = datetime(2026, 10, 24, 0, 30, tzinfo=KST)   # 토 00:30 (금 창의 연장)
        sat_late = datetime(2026, 10, 24, 23, 30, tzinfo=KST)   # 토 23:30 (대상 아님)
        fri_early = datetime(2026, 10, 23, 0, 30, tzinfo=KST)   # 금 00:30 (목 창 없음)
        self.assertTrue(is_excluded("mysql-prod-1", fri_late, EXCLUSION_CONFIG))
        self.assertTrue(is_excluded("mysql-prod-1", sat_early, EXCLUSION_CONFIG))
        self.assertFalse(is_excluded("mysql-prod-1", sat_late, EXCLUSION_CONFIG))
        self.assertFalse(is_excluded("mysql-prod-1", fri_early, EXCLUSION_CONFIG))

    def test_overnight_end_boundary_exclusive(self):
        self.assertFalse(
            is_excluded("mysql-prod-1", datetime(2026, 10, 24, 1, 0, tzinfo=KST),
                        EXCLUSION_CONFIG)
        )

    def test_daily_window_matches_every_weekday(self):
        for day in range(19, 26):
            now = datetime(2026, 10, day, 4, 15, tzinfo=KST)
            self.assertTrue(is_excluded("mysql-prod-2", now, EXCLUSION_CONFIG), day)

    def test_one_shot_maintenance_window(self):
        inside = datetime(2026, 11, 1, 23, 0, tzinfo=KST)
        self.assertTrue(is_excluded("mysql-prod-1", inside, EXCLUSION_CONFIG))
        before = datetime(2026, 11, 1, 21, 59, tzinfo=KST)
        self.assertFalse(is_excluded("mysql-prod-1", before, EXCLUSION_CONFIG))

    def test_one_shot_end_boundary_exclusive(self):
        # 2026-11-02 는 월요일이라 02:00-03:00 반복 창과 겹친다. 경계만 보기 위해
        # 반복 창이 없는 전용 설정을 쓴다.
        config = {"timezone": "Asia/Seoul", "servers": [
            {"server_id": "a", "windows": [
                {"start_at": "2026-11-01T22:00:00", "end_at": "2026-11-02T02:00:00"}]}]}
        self.assertTrue(
            is_excluded("a", datetime(2026, 11, 2, 1, 59, 59, tzinfo=KST), config))
        self.assertFalse(
            is_excluded("a", datetime(2026, 11, 2, 2, 0, tzinfo=KST), config))

    def test_server_scoped(self):
        now = datetime(2026, 10, 19, 2, 30, tzinfo=KST)
        self.assertFalse(is_excluded("mysql-prod-2", now, EXCLUSION_CONFIG))
        self.assertFalse(is_excluded("unknown-server", now, EXCLUSION_CONFIG))

    def test_utc_input_is_converted_to_config_timezone(self):
        # KST 월 02:30 == UTC 일 17:30. UTC 기준 요일(일요일)로 보면 매칭되지 않는다.
        self.assertTrue(
            is_excluded("mysql-prod-1", utc(2026, 10, 18, 17, 30), EXCLUSION_CONFIG)
        )

    def test_overlapping_windows_are_unioned(self):
        config = {
            "timezone": "Asia/Seoul",
            "servers": [
                {
                    "server_id": "a",
                    "windows": [
                        {"start": "01:00", "end": "03:00", "days": ["mon"]},
                        {"start": "02:00", "end": "05:00", "days": ["mon"]},
                        {"start_at": "2026-10-19T04:30:00",
                         "end_at": "2026-10-19T06:00:00"},
                    ],
                }
            ],
        }
        for hour, expected in ((0, False), (1, True), (3, True), (4, True),
                               (5, True), (6, False)):
            now = datetime(2026, 10, 19, hour, 30, tzinfo=KST)
            self.assertEqual(is_excluded("a", now, config), expected, hour)

    def test_naive_now_rejected(self):
        with self.assertRaises(RuleConfigError):
            is_excluded("mysql-prod-1", datetime(2026, 10, 19, 2, 30), EXCLUSION_CONFIG)


class TestDaylightSavingTime(unittest.TestCase):
    """DST 가 있는 타임존에서도 벽시계 기준으로 판정되는지."""

    SPRING = {
        "timezone": "America/New_York",
        "servers": [
            {"server_id": "pg-1",
             "windows": [{"start": "01:30", "end": "03:30", "days": ["daily"]}]}
        ],
    }

    def test_spring_forward_skips_nonexistent_local_hour(self):
        # 2026-03-08 02:00 EST -> 03:00 EDT. 01:30 EST = 06:30 UTC.
        self.assertTrue(is_excluded("pg-1", utc(2026, 3, 8, 6, 30), self.SPRING))
        # 07:30 UTC = 03:30 EDT -> 종료 경계(배타적).
        self.assertFalse(is_excluded("pg-1", utc(2026, 3, 8, 7, 30), self.SPRING))
        # 07:00 UTC = 03:00 EDT -> 창 안.
        self.assertTrue(is_excluded("pg-1", utc(2026, 3, 8, 7, 0), self.SPRING))

    def test_fall_back_ambiguous_local_hour_matches_both_passes(self):
        config = {
            "timezone": "America/New_York",
            "servers": [
                {"server_id": "pg-1",
                 "windows": [{"start": "01:00", "end": "02:00", "days": ["daily"]}]}
            ],
        }
        # 2026-11-01 01:30 은 EDT(05:30 UTC)와 EST(06:30 UTC) 두 번 발생한다.
        self.assertTrue(is_excluded("pg-1", utc(2026, 11, 1, 5, 30), config))
        self.assertTrue(is_excluded("pg-1", utc(2026, 11, 1, 6, 30), config))

    def test_deep_dive_period_uses_fold_zero_on_ambiguous_hour(self):
        config = {
            "timezone": "America/New_York",
            "servers": [
                {"server_id": "pg-1",
                 "periods": [{"start": "2026-11-01T01:00:00",
                              "end": "2026-11-01T01:45:00"}]}
            ],
        }
        # fold=0(EDT) 해석 -> 05:00~05:45 UTC 구간. 두 번째 통과(EST 01:30 = 06:30 UTC)는
        # 같은 벽시계지만 다른 순간이므로 구간 밖이다.
        self.assertTrue(is_deep_dive("pg-1", utc(2026, 11, 1, 5, 30), config))
        self.assertFalse(is_deep_dive("pg-1", utc(2026, 11, 1, 6, 30), config))
        self.assertFalse(is_deep_dive("pg-1", utc(2026, 11, 1, 7, 0), config))

    def test_nonexistent_local_time_in_period_rejected(self):
        # 2026-03-08 02:30 America/New_York 은 존재하지 않는다(02:00 -> 03:00).
        config = {
            "timezone": "America/New_York",
            "servers": [
                {"server_id": "pg-1",
                 "periods": [{"start": "2026-03-08T02:30:00",
                              "end": "2026-03-08T04:00:00"}]}
            ],
        }
        with self.assertRaises(RuleConfigError):
            validate_schedules(config, deep_dive=True)
        with self.assertRaises(RuleConfigError):
            is_deep_dive("pg-1", utc(2026, 3, 8, 8, 0), config)

    def test_nonexistent_local_time_in_one_shot_window_rejected(self):
        config = {
            "timezone": "America/New_York",
            "servers": [
                {"server_id": "pg-1",
                 "windows": [{"start_at": "2026-03-08T01:30:00",
                              "end_at": "2026-03-08T02:30:00"}]}
            ],
        }
        with self.assertRaises(RuleConfigError):
            validate_schedules(config)

    def test_one_shot_window_across_dst_gap_uses_instants(self):
        # 01:30 EST(06:30 UTC) ~ 03:30 EDT(07:30 UTC) = 실제 1시간.
        config = {
            "timezone": "America/New_York",
            "servers": [
                {"server_id": "pg-1",
                 "windows": [{"start_at": "2026-03-08T01:30:00",
                              "end_at": "2026-03-08T03:30:00"}]}
            ],
        }
        self.assertTrue(is_excluded("pg-1", utc(2026, 3, 8, 6, 30), config))
        self.assertTrue(is_excluded("pg-1", utc(2026, 3, 8, 7, 0), config))
        self.assertFalse(is_excluded("pg-1", utc(2026, 3, 8, 7, 30), config))
        self.assertFalse(is_excluded("pg-1", utc(2026, 3, 8, 6, 0), config))


class TestValidateSchedules(unittest.TestCase):
    def test_valid_configs(self):
        validate_schedules(DEEP_DIVE_CONFIG, deep_dive=True)
        validate_schedules(EXCLUSION_CONFIG)

    def test_timezone_required_and_must_be_iana(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules({"servers": []})
        for bad in ("KST", "UTC+9", "", 9):
            with self.assertRaises(RuleConfigError):
                validate_schedules({"timezone": bad, "servers": []})

    def test_servers_required_and_must_be_list(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules({"timezone": "UTC"})
        with self.assertRaises(RuleConfigError):
            validate_schedules({"timezone": "UTC", "servers": {}})

    def test_empty_servers_list_allowed(self):
        validate_schedules({"timezone": "UTC", "servers": []})

    def test_unknown_top_level_key_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules({"timezone": "UTC", "servers": [], "tz": "UTC"})

    def test_wrong_entry_key_for_mode_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules(DEEP_DIVE_CONFIG, deep_dive=False)
        with self.assertRaises(RuleConfigError):
            validate_schedules(EXCLUSION_CONFIG, deep_dive=True)

    def test_server_id_required_non_empty(self):
        for bad in (None, "", "  ", 1):
            config = {"timezone": "UTC",
                      "servers": [{"server_id": bad, "windows": [
                          {"start": "01:00", "end": "02:00", "days": ["mon"]}]}]}
            if bad is None:
                config["servers"][0].pop("server_id")
            with self.assertRaises(RuleConfigError):
                validate_schedules(config)

    def test_empty_entry_list_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules({"timezone": "UTC",
                                "servers": [{"server_id": "a", "windows": []}]})

    def test_period_requires_start_before_end(self):
        config = {"timezone": "UTC", "servers": [{"server_id": "a", "periods": [
            {"start": "2026-10-18T06:00:00", "end": "2026-10-18T02:00:00"}]}]}
        with self.assertRaises(RuleConfigError):
            validate_schedules(config, deep_dive=True)

    def test_period_rejects_offset_bearing_string(self):
        config = {"timezone": "UTC", "servers": [{"server_id": "a", "periods": [
            {"start": "2026-10-18T02:00:00+09:00", "end": "2026-10-18T06:00:00"}]}]}
        with self.assertRaises(RuleConfigError):
            validate_schedules(config, deep_dive=True)

    def test_period_unknown_and_missing_keys_rejected(self):
        base = {"timezone": "UTC", "servers": [{"server_id": "a", "periods": [{}]}]}
        base["servers"][0]["periods"] = [{"start": "2026-10-18T02:00:00"}]
        with self.assertRaises(RuleConfigError):
            validate_schedules(base, deep_dive=True)
        base["servers"][0]["periods"] = [{"start": "2026-10-18T02:00:00",
                                          "end": "2026-10-18T03:00:00",
                                          "days": ["mon"]}]
        with self.assertRaises(RuleConfigError):
            validate_schedules(base, deep_dive=True)

    def _window_config(self, window: dict) -> dict:
        return {"timezone": "UTC", "servers": [{"server_id": "a", "windows": [window]}]}

    def test_window_must_be_recurring_or_one_shot(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules(self._window_config({}))

    def test_window_mixed_shapes_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules(self._window_config(
                {"start": "01:00", "end": "02:00", "days": ["mon"],
                 "start_at": "2026-10-18T01:00:00"}))

    def test_recurring_missing_days_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules(self._window_config({"start": "01:00", "end": "02:00"}))

    def test_recurring_unknown_key_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules(self._window_config(
                {"start": "01:00", "end": "02:00", "days": ["mon"], "tz": "UTC"}))

    def test_recurring_bad_days_rejected(self):
        for bad in ([], "mon", ["monday"], [1], ["daily", "mon"]):
            with self.assertRaises(RuleConfigError):
                validate_schedules(self._window_config(
                    {"start": "01:00", "end": "02:00", "days": bad}))

    def test_recurring_equal_start_end_rejected(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules(self._window_config(
                {"start": "01:00", "end": "01:00", "days": ["mon"]}))

    def test_recurring_bad_clock_rejected(self):
        for bad in ("25:00", "1pm", "01:00:00+09:00", 100):
            with self.assertRaises(RuleConfigError):
                validate_schedules(self._window_config(
                    {"start": bad, "end": "02:00", "days": ["mon"]}))

    def test_recurring_seconds_precision_allowed(self):
        validate_schedules(self._window_config(
            {"start": "01:00:30", "end": "02:00", "days": ["mon"]}))

    def test_one_shot_requires_both_ends_and_order(self):
        with self.assertRaises(RuleConfigError):
            validate_schedules(self._window_config({"start_at": "2026-11-01T22:00:00"}))
        with self.assertRaises(RuleConfigError):
            validate_schedules(self._window_config(
                {"start_at": "2026-11-02T02:00:00", "end_at": "2026-11-01T22:00:00"}))

    def test_case_insensitive_day_names(self):
        config = self._window_config({"start": "01:00", "end": "02:00",
                                      "days": ["MON", "Tue"]})
        validate_schedules(config)
        self.assertTrue(is_excluded("a", utc(2026, 10, 19, 1, 30), config))

    def test_predicates_reject_malformed_config(self):
        bad = {"timezone": "Asia/Seoul",
               "servers": [{"server_id": "a", "windows": [{"start": "01:00"}]}]}
        with self.assertRaises(RuleConfigError):
            is_excluded("a", utc(2026, 10, 19, 1, 30), bad)
        with self.assertRaises(RuleConfigError):
            is_deep_dive("a", utc(2026, 10, 19, 1, 30), bad)


if __name__ == "__main__":
    unittest.main()
