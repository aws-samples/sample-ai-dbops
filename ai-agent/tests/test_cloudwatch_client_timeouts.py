"""Offline CloudWatch/PI/RDS client tests: fake SDK only, no socket/child calls."""
import ast
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import pytest

SOURCE = Path(__file__).resolve().parents[1] / "tools/cloudwatch_tools.py"

@pytest.fixture
def loaded(monkeypatch):
    calls = []
    api_calls = []
    class FakeConfig:
        def __init__(self, **kwargs): self.__dict__.update(kwargs)
    class FakeClient:
        def __init__(self, service): self.service = service
        def describe_db_clusters(self, **kwargs):
            api_calls.append((self.service, "describe_db_clusters", kwargs))
            return {"DBClusters": [{"DBClusterMembers": [{"IsClusterWriter": True, "DBInstanceIdentifier": "fixture-writer"}]}]}
        def describe_db_instances(self, **kwargs):
            api_calls.append((self.service, "describe_db_instances", kwargs))
            return {"DBInstances": [{"DbiResourceId": "db-ABCDEFGHIJ"}]}
        def get_metric_statistics(self, **kwargs):
            api_calls.append((self.service, "get_metric_statistics", kwargs));return {"Datapoints": []}
        def get_resource_metrics(self, **kwargs):
            api_calls.append((self.service, "get_resource_metrics", kwargs));return {"MetricList": []}
        def describe_dimension_keys(self, **kwargs):
            api_calls.append((self.service, "describe_dimension_keys", kwargs));return {"Keys": []}
    def client(service, **kwargs):
        cfg = kwargs["config"]
        assert cfg.connect_timeout == 3 and cfg.read_timeout == 8
        assert cfg.retries == {"total_max_attempts": 2, "mode": "standard"}
        calls.append((service, kwargs));return FakeClient(service)
    boto = ModuleType("boto3");boto.client = client
    core = ModuleType("botocore");core.__path__ = []
    config = ModuleType("botocore.config");config.Config = FakeConfig;core.config = config
    strands = ModuleType("strands");strands.tool = lambda f: f
    log = ModuleType("structlog");log.get_logger = lambda *a: SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    for name, module in {"boto3":boto,"botocore":core,"botocore.config":config,"strands":strands,"structlog":log}.items():
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("cw_timeout_fixture", SOURCE)
    module = importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    assert calls == [], "module import must not create SDK clients"
    return module, calls, api_calls


def test_all_sdk_client_sites_have_timeout_config():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    sites = [n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and isinstance(n.func.value,ast.Name) and n.func.value.id=="boto3" and n.func.attr=="client"]
    assert sites
    for n in sites:
        kw = next(k for k in n.keywords if k.arg == "config")
        assert isinstance(kw.value,ast.Call) and kw.value.func.id == "_aws_client_config"


def test_dimension_lookup_has_bounded_rds_client(loaded, monkeypatch):
    mod,calls,api = loaded
    monkeypatch.setenv("AWS_REGION","us-east-2")
    assert mod._resolve_cw_dim("fixture-db") == "DBClusterIdentifier"
    assert len(calls) == 1 and calls[0][0] == "rds"
    assert calls[0][1]["region_name"] == "us-east-2"
    assert len(api) == 1


def test_metric_and_pi_paths_use_bounded_clients_without_new_calls(loaded, monkeypatch):
    mod,calls,api = loaded
    monkeypatch.setenv("AWS_REGION","us-east-2")
    if hasattr(mod,"get_database_insight_metrics"):
        result = mod.get_database_insight_metrics("fixture-db",metric_group="cpu")
        assert result["datapoints"] == []
        assert [c[0] for c in calls] == ["pi","cloudwatch","rds"]
        calls.clear();api.clear()
        result = mod.get_top_sql("db-ABCDEFGHIJ")
        assert result["sql_count"] == 0
        assert [c[0] for c in calls] == ["pi"]
        assert len(api) == 1
    else:
        result = mod.get_metric_statistics("fixture-db","CPUUtilization",region="us-east-2")
        assert result["datapoints"] == []
        assert [c[0] for c in calls] == ["cloudwatch","rds"]
        calls.clear();api.clear()
        result = mod.get_performance_insights("db-ABCDEFGHIJ",region="us-east-2")
        assert result["top_sql"] == [] and result["wait_events"] == []
        assert [c[0] for c in calls] == ["pi"]
        assert len(api) == 2


def test_client_errors_are_not_fabricated_as_success(loaded, monkeypatch):
    mod,_,_ = loaded
    def fail(*a, **kwargs): raise TimeoutError("synthetic SDK timeout")
    monkeypatch.setattr(mod.boto3, "client", fail)
    with pytest.raises(TimeoutError, match="synthetic SDK timeout"):
        if hasattr(mod,"_get_pi_client"):
            mod._get_pi_client()
        else:
            mod.get_performance_insights("db-ABCDEFGHIJ")
