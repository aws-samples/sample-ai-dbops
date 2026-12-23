"""fleet(관리 중 전체 DB) 진단 테스트 — 네트워크/실 AWS/실 DB 없이 전부 주입으로 검증한다.

하네스는 이 파일에 자체 포함한다(test_manual_diagnosis.py 의 단일 대상 하네스와 독립).
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dbops_console import diagnosis as mod  # noqa: E402
from dbops_console.diagnosis import (  # noqa: E402
    BusyError,
    DiagnosisService,
    RateLimitError,
)
from dbops_console.errors import ConsoleError  # noqa: E402
from dbops_console.service import Service  # noqa: E402
from dbops_console.store import Store  # noqa: E402

ACCOUNT = "123456789012"
REGION = "ap-northeast-2"
WORKSPACE = "ws-11111111-2222-3333-4444-555555555555"
MODEL = "anthropic.claude-sonnet-4-5-20250929-v1:0"
NOW = 1_700_000_000.0
CW_STAMP = NOW - 300.0          # 5분 집계 구간 시작 시각(허용 나이 안)
AMP_STAMP = NOW - 20.0
REPO = Path(__file__).resolve().parents[2]

CPU_QUESTION = "지금 CPU 사용량이 30% 넘는 서버 중에서 조치를 검토해 볼 만한 서버와 근거를 알려줘."
SLOW_QUESTION = ("MySQL 서버 중에서 slow query가 초당 1개 이상 발생하는 곳이 있나? "
                 "최근 5분 평균 발생률과 추가 확인 사항을 알려줘.")


# ── 다중 타깃 fixture ───────────────────────────────────────────────────
def _target(identifier, engine, job, *, cloudwatch=None):
    target = {
        "id": identifier,
        "engine": engine,
        "labels": {"namespace": "dbops", "job": job,
                   "db_instance": identifier, "db_engine": engine},
    }
    if cloudwatch:
        target["cloudwatch_db_instance_identifier"] = cloudwatch
    return target


def fleet_config(**overrides):
    """mysql 4대 + postgresql 1대 + redis 1대 + oracle 1대."""
    config = {
        "account_id": ACCOUNT,
        "region": REGION,
        "amp_workspace_id": WORKSPACE,
        "model_id": MODEL,
        "label_allowlist": {
            "namespace": ["dbops"],
            "job": ["mysql-exporter", "postgres-exporter", "redis-exporter",
                    "oracle-exporter"],
            "db_instance": ["mysql-a", "mysql-b", "mysql-c", "mysql-d",
                            "pg-a", "redis-a", "ora-a"],
            "db_engine": ["mysql", "postgresql", "redis", "oracle"],
        },
        "targets": [
            _target("mysql-a", "mysql", "mysql-exporter", cloudwatch="rds-mysql-a"),
            _target("mysql-b", "mysql", "mysql-exporter", cloudwatch="rds-mysql-b"),
            _target("mysql-c", "mysql", "mysql-exporter", cloudwatch="rds-mysql-c"),
            _target("mysql-d", "mysql", "mysql-exporter"),
            _target("pg-a", "postgresql", "postgres-exporter", cloudwatch="rds-pg-a"),
            _target("redis-a", "redis", "redis-exporter"),
            _target("ora-a", "oracle", "oracle-exporter"),
        ],
        "fleet_detail_targets": 0,
    }
    config.update(overrides)
    return config


# ── 가짜 AWS ────────────────────────────────────────────────────────────
FAKE_SIGNING_KEY = "fake-secret-key-for-signing-only"   # fake SigV4 signing material, never a real key


class FakeCredentials:
    access_key = "AKIAFAKEFAKEFAKEFAKE"
    secret_key = FAKE_SIGNING_KEY
    token = None

    def get_frozen_credentials(self):
        return self


class FakeSession:
    def get_credentials(self):
        return FakeCredentials()


def vector(*samples):
    """samples: (labels, timestamp, value)"""
    return {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [{"metric": dict(labels), "value": [ts, str(value)]}
                       for labels, ts, value in samples],
        },
    }


EMPTY = {"status": "success", "data": {"resultType": "vector", "result": []}}


class FakeTransport:
    def __init__(self, rules=None, default=EMPTY):
        self.rules = list(rules or [])
        self.default = default
        self.queries: list[str] = []

    def request(self, method, url, headers, timeout):
        assert method == "GET"
        query = parse_qs(urlsplit(url).query)["query"][0]
        self.queries.append(query)
        for needle, payload in self.rules:
            if needle in query:
                return 200, json.dumps(payload)
        return 200, json.dumps(self.default)


class FakeBedrock:
    def __init__(self, text="후보 서버 요약(보고 전용)."):
        self.text = text
        self.calls: list[dict] = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "output": {"message": {"content": [{"text": self.text}]}},
            "usage": {"inputTokens": 120, "outputTokens": 60, "totalTokens": 180},
            "stopReason": "end_turn",
        }


class FakeCloudWatch:
    """GetMetricData 한 번 호출만 받는다. values: DBInstanceIdentifier -> 값."""

    def __init__(self, values=None, *, timestamps=None, status="Complete",
                 next_token=None, error=None, mutate=None):
        self.values = dict(values or {})
        self.timestamps = dict(timestamps or {})
        self.status = status
        self.next_token = next_token
        self.error = error
        self.mutate = mutate
        self.calls: list[dict] = []

    def get_metric_data(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        results = []
        for query in kwargs["MetricDataQueries"]:
            identifier = query["MetricStat"]["Metric"]["Dimensions"][0]["Value"]
            entry = {"Id": query["Id"], "StatusCode": self.status,
                     "Values": [], "Timestamps": []}
            if identifier in self.values:
                entry["Values"] = [self.values[identifier]]
                entry["Timestamps"] = [self.timestamps.get(identifier, CW_STAMP)]
            results.append(entry)
        if callable(self.mutate):
            results = self.mutate(results)
        response = {"MetricDataResults": results}
        if self.next_token:
            response["NextToken"] = self.next_token
        return response


def service(config=None, *, transport=None, bedrock=None, cloudwatch=None, clock=None):
    return DiagnosisService(
        config or fleet_config(),
        transport=transport if transport is not None else FakeTransport(),
        session=FakeSession(),
        bedrock_client=bedrock if bedrock is not None else FakeBedrock(),
        cloudwatch_client=cloudwatch,
        clock=clock or (lambda: NOW),
    )


CPU_VALUES = {"rds-mysql-a": 42.0, "rds-mysql-b": 91.5, "rds-mysql-c": 12.0,
              "rds-pg-a": 55.25}


def cpu_service(values=None, **kwargs):
    cw = FakeCloudWatch(CPU_VALUES if values is None else values, **kwargs)
    return service(cloudwatch=cw), cw


def slow_rules(samples, *, observed=AMP_STAMP, extra=()):
    """samples: db_instance -> rate 값. observed 가 None 이면 observed_at 계열 없음."""
    value_samples = [({"account_id": ACCOUNT, "region": REGION,
                       "db_instance": name, "db_engine": "mysql"}, NOW, value)
                     for name, value in samples.items()]
    observed_samples = [({"account_id": ACCOUNT, "region": REGION,
                          "db_instance": name, "db_engine": "mysql"}, NOW, observed)
                        for name in samples] if observed is not None else []
    rules = list(extra)
    rules.append((":observed_at", vector(*observed_samples) if observed_samples else EMPTY))
    rules.append((":rate5m", vector(*value_samples) if value_samples else EMPTY))
    return rules


def slow_service(samples=None, *, observed=AMP_STAMP, extra=(), config=None):
    samples = {"mysql-a": 3.5, "mysql-b": 0.2, "mysql-c": 1.0} if samples is None else samples
    transport = FakeTransport(slow_rules(samples, observed=observed, extra=extra))
    return service(config or fleet_config(), transport=transport), transport


# ── 조건 해석(결정적 규칙 파서) ─────────────────────────────────────────
def test_required_cpu_question_uses_strict_greater_than():
    backend, _ = cpu_service()
    result = backend.diagnose_fleet(CPU_QUESTION)
    criteria = result["criteria"]
    assert criteria["condition_id"] == "rds_cpu_pct"
    assert (criteria["operator"], criteria["threshold"]) == (">", 30.0)
    assert criteria["data_source"] == "cloudwatch"
    assert criteria["source"] == "rule_parser"
    assert criteria["arbitrary_promql"] is False
    assert criteria["engine_filter"] == "all"


def test_required_slow_query_question_uses_at_least():
    backend, _ = slow_service()
    result = backend.diagnose_fleet(SLOW_QUESTION)
    criteria = result["criteria"]
    assert criteria["condition_id"] == "mysql_slow_queries_rate"
    assert (criteria["operator"], criteria["threshold"]) == (">=", 1.0)
    assert criteria["unit"] == "per_second"
    assert criteria["engine_filter"] == "mysql"
    assert criteria["engine_filter_source"] == "question"


@pytest.mark.parametrize("question, operator", [
    ("cpu 사용률이 30% 넘는 서버 알려줘", ">"),
    ("cpu 사용률이 30%를 초과하는 서버 알려줘", ">"),
    ("cpu 사용률이 30%를 넘어가는 서버 알려줘", ">"),
    ("cpu usage greater than 30% 서버 알려줘", ">"),
    ("cpu 사용률이 30% 이상인 서버 알려줘", ">="),
    ("cpu usage at least 30% 서버 알려줘", ">="),
    ("cpu 사용률이 >= 30% 인 서버 알려줘", ">="),
])
def test_operator_words_map_deterministically(question, operator):
    backend, _ = cpu_service()
    result = backend.diagnose_fleet(question)
    assert result["status"] != "clarification_needed", result.get("clarification")
    assert result["criteria"]["operator"] == operator
    assert result["criteria"]["threshold"] == 30.0


@pytest.mark.parametrize("question", [
    "slow qeury가 초당 1개 이상인 mysql 알려줘",
    "slow querry가 초당 1개 이상인 mysql 알려줘",
    "슬로우 쿼리가 1초에 1개 이상인 mysql 알려줘",
    "느린 쿼리가 초당 1개 이상 발생하는 mysql 알려줘",
])
def test_slow_query_typos_and_time_units(question):
    backend, _ = slow_service()
    result = backend.diagnose_fleet(question)
    assert result["status"] != "clarification_needed", result.get("clarification")
    criteria = result["criteria"]
    assert criteria["condition_id"] == "mysql_slow_queries_rate"
    assert (criteria["operator"], criteria["threshold"]) == (">=", 1.0)


@pytest.mark.parametrize("question, reason", [
    ("cpu 사용률이 30% 인 서버 알려줘", "operator_missing"),
    ("cpu 사용률이 30% 미만인 서버 알려줘", "lower_bound_unsupported"),
    ("cpu 사용률이 30% 이하인 서버 알려줘", "lower_bound_unsupported"),
    ("cpu 사용률이 30% 초과이고 40% 이상인 서버", "operator_ambiguous"),
    ("cpu 사용률이 30% 넘는 서버 그리고 슬로우 쿼리 많은 서버", "composite_condition"),
    ("cpu 와 슬로우 쿼리가 30% 넘는 서버", "composite_condition"),
    ("디스크 사용량이 30% 넘는 서버 알려줘", "condition_not_recognised"),
    ("cpu 사용률이 넘는 서버 알려줘", "threshold_missing"),
    ("cpu 사용률이 30% 넘고 50% 넘는 서버", "multiple_thresholds"),
    ("cpu 사용률이 900% 넘는 서버", "threshold_out_of_range"),
])
def test_ambiguous_questions_ask_back_instead_of_guessing(question, reason):
    backend, cw = cpu_service()
    result = backend.diagnose_fleet(question)
    assert result["status"] == "clarification_needed"
    assert result["clarification"]["reason_code"] == reason
    assert result["criteria"] is None
    assert result["summary"]["model_called"] is False
    assert result["candidates"] == [] and result["undetermined"] == []
    assert result["clarification"]["supported"], "지원 조건 목록을 함께 돌려줘야 한다"
    assert cw.calls == [], "확정 전에는 AWS 를 호출하지 않는다"


def test_engine_request_outside_catalog_asks_back():
    backend, _ = cpu_service()
    result = backend.diagnose_fleet(CPU_QUESTION, engine="mongodb")
    assert result["clarification"]["reason_code"] == "engine_unsupported"


@pytest.mark.parametrize("condition, reason", [
    ({"id": "disk_pct"}, "condition_unknown"),
    ({"id": "rds_cpu_pct", "threshold": "30"}, "threshold_invalid"),
    ({"id": "rds_cpu_pct", "threshold": float("nan")}, "threshold_invalid"),
    ({"id": "rds_cpu_pct", "threshold": 900.0}, "threshold_out_of_range"),
    ({"id": "rds_cpu_pct", "extra": 1}, "condition_invalid"),
])
def test_explicit_condition_is_validated(condition, reason):
    backend, _ = cpu_service()
    result = backend.diagnose_fleet(CPU_QUESTION, condition=condition)
    assert result["clarification"]["reason_code"] == reason


def test_explicit_condition_overrides_parsed_threshold():
    backend, _ = cpu_service()
    result = backend.diagnose_fleet(CPU_QUESTION,
                                    condition={"id": "rds_cpu_pct", "threshold": 50.0})
    criteria = result["criteria"]
    assert criteria["source"] == "explicit"
    assert (criteria["operator"], criteria["threshold"]) == (">", 50.0)
    assert [row["target_id"] for row in result["candidates"]] == ["mysql-b", "pg-a"]


def test_supported_conditions_are_a_fixed_catalog():
    backend, _ = cpu_service()
    conditions = backend.fleet_conditions()
    assert {item["condition_id"] for item in conditions} == set(mod.FLEET_CONDITIONS)
    for item in conditions:
        assert item["requires"] in (None, "cloudwatch_db_instance_identifier")
        assert item["unit"] in ("percent", "per_second", "percent_of_one_core")
    assert "fleet_conditions" in backend.status()
