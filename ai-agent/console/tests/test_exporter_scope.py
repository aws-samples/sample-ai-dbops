import sys
import json
import re
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


def backend(mode):
    instance = server.Backend.__new__(server.Backend)
    instance.amp_label_mode = mode
    instance.redis_job = "redis-exporter"
    instance.targets = [
        {"target_id": "owned-postgresql-cluster", "engine": "postgresql", "kind": "cluster"},
        {"target_id": "owned-valkey-cluster", "engine": "valkey", "kind": "replication_group"},
    ]
    instance.rds = Mock()
    instance.rds.describe_db_clusters.return_value = {"DBClusters": [{"DBClusterMembers": [
        {"DBInstanceIdentifier": "owned-postgresql-writer", "IsClusterWriter": False},
        {"DBInstanceIdentifier": "owned-postgresql-reader-2", "IsClusterWriter": True},
    ]}]}
    instance.ec = Mock()
    instance.ec.describe_replication_groups.return_value = {
        "ReplicationGroups": [{"MemberClusters": ["owned-valkey-cluster-001", "owned-valkey-cluster-002"]}]}
    return instance


def test_per_instance_exporter_tracks_current_writer_after_failover():
    _, context = backend("per_instance").health_ctx("owned-postgresql-cluster")
    assert context["W"] == "owned-postgresql-reader-2"
    assert context["reader_count"] == 1
    assert context["L"] == 'db_instance="owned-postgresql-reader-2"'


def test_cluster_endpoint_exporter_keeps_its_fixed_alias():
    _, context = backend("cluster_endpoint").health_ctx("owned-postgresql-cluster")
    assert context["W"] == "owned-postgresql-reader-2"
    assert context["L"] == 'db_instance="owned-postgresql-writer"'


def test_valkey_selector_is_bound_to_current_cluster_nodes():
    _, context = backend("per_instance").health_ctx("owned-valkey-cluster")
    assert context["L"].startswith('job="redis-exporter",db_instance=~')
    pattern = json.loads(context["L"].split(",db_instance=~", 1)[1])
    assert re.fullmatch(pattern, "owned-valkey-cluster-001")
    assert re.fullmatch(pattern, "owned-valkey-cluster-002")
    assert not re.fullmatch(pattern, "another-cluster-001")
    assert context["CACHE"] == "owned-valkey-cluster-001|owned-valkey-cluster-002"
