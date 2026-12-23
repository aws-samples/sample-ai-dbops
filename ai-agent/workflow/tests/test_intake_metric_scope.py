"""Intake selects metrics using the configured exporter topology."""
import importlib.util
import json
import os
import re
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))


@pytest.fixture
def intake_module():
    spec = importlib.util.spec_from_file_location("scope_intake", SRC / "intake.py")
    module = importlib.util.module_from_spec(spec)
    with patch("boto3.client"), patch.dict(os.environ, {"ACCOUNT_ID": "123456789012", "AWS_REGION": "us-east-1"}):
        spec.loader.exec_module(module)
    return module


@pytest.fixture
def intake_scope(intake_module):
    return intake_module.metric_scope


def test_live_writer_and_legacy_alias_are_both_supported(intake_scope, monkeypatch):
    spec = {"kind": "aurora_cluster", "amp_label": "old-writer"}
    live = {"writer_instance": "former-reader"}
    monkeypatch.setenv("AMP_LABEL_MODE", "per_instance")
    assert intake_scope(spec, live) == ("former-reader", 'db_instance="former-reader"')
    monkeypatch.setenv("AMP_LABEL_MODE", "cluster_endpoint")
    assert intake_scope(spec, live) == ("old-writer", 'db_instance="old-writer"')


def test_wizard_collectors_are_selected_by_the_registered_identifier(intake_scope, monkeypatch):
    """설치 마법사의 수집기는 등록한 식별자(Aurora 는 클러스터 식별자)를 db_instance 라벨로 붙인다."""
    monkeypatch.setenv("AMP_LABEL_MODE", "target_id")
    cluster = {"kind": "aurora_cluster", "amp_label": "owned-mysql-writer"}
    assert intake_scope(cluster, {"cluster_id": "owned-mysql-cluster", "writer_instance": "owned-mysql-instance-1"}) == (
        "owned-mysql-cluster", 'db_instance="owned-mysql-cluster"')
    instance = {"kind": "rds_instance", "amp_label": "owned-sqlserver"}
    assert intake_scope(instance, {"instance_id": "owned-sqlserver"}) == ("owned-sqlserver", 'db_instance="owned-sqlserver"')
    # Valkey: 마법사로 등록하면 db_instance = 등록 이름, 자동 발견이면 노드 ID — 둘 다 받고 다른 복제 그룹은 받지 않는다
    label, selector = intake_scope({"kind": "replication_group", "amp_label": ""},
                                   {"replication_group_id": "owned-valkey", "nodes": ["owned-valkey-001", "owned-valkey-002"]})
    assert not label and selector.startswith('job="redis",db_instance=~')
    pattern = re.compile(json.loads(selector.split(",db_instance=~", 1)[1]))
    assert all(pattern.fullmatch(name) for name in ("owned-valkey", "owned-valkey-001", "owned-valkey-002"))
    assert not pattern.fullmatch("another-valkey") and not pattern.fullmatch("another-valkey-001")


def test_wizard_label_follows_the_installer_naming_rule(intake_module):
    """라벨 = 설치 마법사가 식별자에서 만드는 이름 (installer/console/lib/inventory.py suggest_name)."""
    installer = importlib.util.spec_from_file_location(
        "installer_inventory", SRC.parents[2] / "installer" / "console" / "lib" / "inventory.py")
    inventory = importlib.util.module_from_spec(installer)
    installer.loader.exec_module(inventory)
    long_id = "payments-production-aurora-postgresql-cluster-ap-northeast-2"
    for identifier in ("owned-mysql-cluster", "Owned-MySQL", long_id, "a" * 63, "x"):
        assert intake_module.wizard_label(identifier) == inventory.suggest_name(identifier), identifier
    assert len(intake_module.wizard_label(long_id)) <= 40 and intake_module.wizard_label("") == ""


def test_redis_job_and_node_scope_match_deployment(intake_scope, monkeypatch):
    monkeypatch.setenv("AMP_LABEL_MODE", "per_instance")
    monkeypatch.setenv("REDIS_JOB", "redis-exporter")
    label, selector = intake_scope({"kind": "replication_group"}, {"nodes": ["cache-001", "cache-002"]})
    assert not label
    assert selector.startswith('job="redis-exporter",db_instance=~')
    assert "cache" in selector
