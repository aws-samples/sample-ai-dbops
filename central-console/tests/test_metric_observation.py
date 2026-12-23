"""Registered metric observations never write state or infer a metric from job-level up."""
import copy
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console import metric_observation as M
from dbops_console.collection import ConfigError

SCOPE = {"account_id": "111122223333", "region": "ap-northeast-2",
         "cluster": "dbops-test", "db_engine": "aurora_postgresql",
         "db_instance": "pg-test", "namespace": "db-monitoring"}
NAME = "aki_test_value"


class Client:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = {"resultType": "vector", "result": []} if result is None else result
        self.error = error

    def instant(self, query, at):
        self.calls.append((query, at))
        if self.error:
            raise self.error
        return self.result


def vector(stamp=995, labels=None):
    return {"resultType": "vector", "result": [{
        "metric": SCOPE if labels is None else labels,
        "value": [1000, str(stamp)]}]}


@pytest.mark.parametrize("kind,want", [("present", "observed"),
                                      ("empty", "pending"),
                                      ("denied", "unavailable")])
def test_three_states_and_exact_timestamp_selector(kind, want):
    client = Client(vector() if kind == "present" else None,
                    PermissionError("secret token") if kind == "denied" else None)
    report = M.observe(client, [NAME], SCOPE, SCOPE, now=1000, published_at=900)
    row = report["items"][0]
    assert row["status"] == want
    assert row["last_sample_epoch"] == (995 if want == "observed" else None)
    assert "secret token" not in str(report)
    assert len(client.calls) == 1
    query, at = client.calls[0]
    assert at == 1000 and query.startswith("timestamp(aki_test_value{")
    for key, value in SCOPE.items():
        assert key + '="' + value + '"' in query
    assert "3600" in str(report) and "10분" in str(report)
    assert report["read_only"] is True
    assert "선언된 aurora_postgresql" in str(report["notes"])
    if want == "observed":
        assert "scrape 표본" in row["reason"] and "새 쿼리 반영" in row["reason"]


@pytest.mark.parametrize("field", M.SCOPE_KEYS)
def test_scope_violation_refused_before_query(field):
    client = Client()
    with pytest.raises(ConfigError):
        M.observe(client, [NAME], dict(SCOPE, **{field: "other"}), SCOPE, now=1000)
    assert not client.calls


@pytest.mark.parametrize("name", ["up", "aki_test_value) or up",
                                  'aki_test_value{a="b"}', "aki_test_value\n"])
def test_query_injection_names_refused(name):
    client = Client()
    with pytest.raises(ConfigError):
        M.observe(client, [name], SCOPE, SCOPE, now=1000)
    assert not client.calls


@pytest.mark.parametrize("stamp,want", [(899, "pending"), (500, "pending"),
                                       (1001, "observed"), (1100, "unavailable"),
                                       ("nan", "unavailable")])
def test_prepublication_stale_and_bad_timestamps(stamp, want):
    row = M.observe(Client(vector(stamp)), [NAME], SCOPE, SCOPE,
                    now=1000, published_at=900)["items"][0]
    assert row["status"] == want


def test_out_of_scope_response_is_not_observed():
    report = M.observe(Client(vector(labels=dict(SCOPE, account_id="999999999999"))),
                       [NAME], SCOPE, SCOPE, now=1000)
    assert report["items"][0]["status"] == "unavailable"


@pytest.mark.parametrize("engine", ["aurora_postgresql", "mysql", "rds_sqlserver", "valkey"])
def test_core_is_engine_independent(engine):
    scope = dict(SCOPE, db_engine=engine)
    row = M.observe(Client(vector(labels=scope)), [NAME], scope, scope, now=1000)["items"][0]
    assert row["status"] == "observed"


def test_publication_status_not_changed_when_read_connection_unavailable():
    change = {"live_status": "published_pending", "plan": {"engine": "postgresql",
             "version": "console-test"}}
    before = copy.deepcopy(change)
    report = M.published_pg(ROOT, change, None, now=1000)
    assert change == before
    assert "확인 불가" in str(report)
    assert report["read_only"]


def test_get_change_only_adds_observation_and_does_not_write_store():
    from dbops_console.service import Service
    store = Mock()
    store.get.return_value = {"live_status": "published_pending", "id": "x"}
    store.public.side_effect = lambda change: dict(change)
    service = Service(ROOT, store)
    with patch.object(M, "published_pg", return_value={"items": [], "read_only": True}) as read:
        result = service.get_change({"name": "viewer", "role": "viewer"}, "x")
    assert result["live_status"] == "published_pending"
    assert result["metric_observation"]["read_only"]
    assert read.call_count == 1
    store.put.assert_not_called()
    store.finish_deploy.assert_not_called()


def test_deadline_refuses_queries_without_misreporting_empty_result():
    client = Client(vector())
    with patch.object(M.time, "monotonic", return_value=31):
        row = M.observe(client, [NAME], SCOPE, SCOPE, now=1000, deadline=30)["items"][0]
    assert row["status"] == "unavailable"
    assert row["label"] == "확인 불가"
    assert not client.calls


def test_missing_publish_timestamp_never_calls_read_client():
    from dbops_console import apply_config, collection
    from types import SimpleNamespace
    change = {"live_status": "published_pending", "plan": {"engine": "postgresql",
              "version": "console-test", "namespace": "db-monitoring"}}
    health = SimpleNamespace(_gate=lambda: None, cluster_name="dbops-test",
                             prometheus_single_cluster=False)
    guard = SimpleNamespace(check_sources=lambda *_: {"postgresql/standard.yaml": {NAME: {
        "metrics": [{"value": {"usage": "GAUGE"}}]}}})
    assignments = SimpleNamespace(TIERS=("standard",), pg_blocks=lambda *args, **kwargs: (
        [(NAME, guard.check_sources()["postgresql/standard.yaml"][NAME], "standard")], []))
    with patch.object(apply_config, "source_bindings", return_value={}), \
         patch.object(apply_config, "plan_version", return_value="console-test"), \
         patch.object(collection, "load_repo_module", side_effect=(guard, assignments)), \
         patch("dbops_console.target_inventory.read", return_value={"items": [{
             "engine_family": "postgresql", "source": "declared", "cluster": "dbops-test",
             "account_id": SCOPE["account_id"], "region": SCOPE["region"],
             "engine": SCOPE["db_engine"], "id": SCOPE["db_instance"]}]}):
        report = M.published_pg(ROOT, change, health, now=1000)
    assert report["items"] == []
    assert "게시 완료 시각" in str(report["notes"])


def test_unversioned_pending_change_is_unavailable_not_verified():
    report = M.published_pg(ROOT, {"live_status": "published_pending", "plan": {}}, None)
    assert report["items"] == []
    assert "확인 불가" in str(report["notes"])
