"""
설치 마법사가 만든 지표(AMP) 미러와 그 수집기의 라벨 방식(target_id)을 AI 스택 배포·콘솔이 알아보는지 시험한다.
AWS 호출 없음: 사실(Facts)은 tests/fixtures_aideploy 의 합성 데이터다.

  cd ai-agent/console && python -m pytest -q -p no:cacheprovider tests/test_aideploy_metrics_mirror.py
"""

import copy
import json
import re
import sys
from pathlib import Path
from unittest.mock import Mock

CONSOLE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures_aideploy"
for _path in (str(CONSOLE), str(FIXTURES)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import aws_fakes  # noqa: E402
import model_kit  # noqa: E402
import agent_api  # noqa: E402
import server  # noqa: E402
from aideploy import discovery, model, preflight  # noqa: E402

PREFIX = model_kit.PREFIX
NAMED = {"id": model_kit.WORKSPACE, "alias": f"{PREFIX}-amp", "status": "ACTIVE"}
MIRROR = {"id": "ws-mirror-example", "alias": "mon-eks-metrics", "status": "ACTIVE", "mirror_of": "mon-eks"}
SECOND = {"id": "ws-mirror-second", "alias": "other-eks-metrics", "status": "ACTIVE", "mirror_of": "other-eks"}


def facts_with(*workspaces):
    facts = model_kit.facts()
    facts["amp_workspaces"] = [copy.deepcopy(w) for w in workspaces]
    return facts


def resolve(draft, facts):
    return model.resolve(draft, facts, model_kit.ctx(), None, [])


# ───────────────────────────── 어느 워크스페이스를 쓰는가 ─────────────────────────────
def test_mirror__a_single_mirror_wins_over_the_alias_rule_and_several_force_nothing():
    assert model.forced_amp_workspace(facts_with(NAMED), PREFIX) == NAMED["id"]                  # 지금까지의 규칙 그대로
    assert model.forced_amp_workspace(facts_with(NAMED, MIRROR), PREFIX) == MIRROR["id"]
    assert model.forced_amp_workspace(facts_with(MIRROR), PREFIX) == MIRROR["id"]
    assert model.forced_amp_workspace(facts_with(NAMED, MIRROR, SECOND), PREFIX) == ""           # 운영자가 고른다
    assert model.forced_amp_workspace(facts_with(NAMED, dict(MIRROR, status="CREATING")), PREFIX) == NAMED["id"]
    assert model.forced_amp_workspace(facts_with(NAMED, MIRROR), "") == ""
    assert [w["id"] for w in model.metrics_mirrors(facts_with(NAMED, MIRROR, dict(SECOND, status="DELETING")))] == [MIRROR["id"]]


def test_mirror__console_backend_and_deployer_pick_the_same_workspace():
    def api_shape(ws):
        return {"workspaceId": ws["id"], "alias": ws["alias"], "status": {"statusCode": ws["status"]},
                **({"tags": {"MetricsMirrorOf": ws["mirror_of"]}} if ws.get("mirror_of") else {})}
    for rows in ([NAMED], [NAMED, MIRROR], [MIRROR], [NAMED, MIRROR, SECOND], [NAMED, dict(MIRROR, status="CREATING")], []):
        want = model.forced_amp_workspace(facts_with(*rows), PREFIX) or None
        assert agent_api.console_workspace([api_shape(w) for w in rows], PREFIX) == want, rows


def test_mirror__resolve_connects_the_mirror_and_refuses_another_workspace():
    facts = facts_with(NAMED, MIRROR)
    inputs, errors = resolve(model_kit.draft(metrics={"amp_workspace_id": ""}), facts)
    assert errors == [] and inputs["resolved"]["amp_workspace_id"] == MIRROR["id"] and inputs["resolved"]["amp_forced"]
    assert model.step_variables(inputs, model_kit.ctx())["gateway"]["AMP_WORKSPACE_ID"] == MIRROR["id"]
    two = facts_with(NAMED, MIRROR, SECOND)
    inputs, errors = resolve(model_kit.draft(metrics={"amp_workspace_id": SECOND["id"]}), two)
    assert errors == [] and inputs["resolved"]["amp_workspace_id"] == SECOND["id"] and not inputs["resolved"]["amp_forced"]


# ───────────────────────────── 라벨 방식 ─────────────────────────────
def test_mirror__default_draft_uses_the_wizard_label_mode_only_with_a_mirror():
    assert model.WIZARD_LABEL_MODE in model.LABEL_MODES
    plain = model.default_draft(model_kit.ctx(), facts_with(NAMED), [])
    assert plain["metrics"] == {"amp_workspace_id": NAMED["id"], "label_mode": "cluster_endpoint", "redis_job": "redis"}
    mirrored = model.default_draft(model_kit.ctx(), facts_with(NAMED, MIRROR), [])
    assert mirrored["metrics"] == {"amp_workspace_id": MIRROR["id"], "label_mode": "target_id", "redis_job": "redis"}


def test_mirror__target_id_label_mode_reaches_the_workflow_and_its_template_accepts_it():
    inputs, errors = resolve(model_kit.draft(metrics={"amp_workspace_id": "", "label_mode": "target_id"}), facts_with(NAMED, MIRROR))
    assert errors == []
    assert model.step_variables(inputs, model_kit.ctx())["workflow"]["AMP_LABEL_MODE"] == "target_id"
    template = (CONSOLE.parent / "workflow" / "template.yaml").read_text(encoding="utf-8")
    allowed = re.search(r"AmpLabelMode:\n(?:.*\n){1,3}?\s+AllowedValues: \[([^\]]+)\]", template).group(1)
    assert tuple(v.strip() for v in allowed.split(",")) == model.LABEL_MODES


def test_mirror__console_health_check_selects_by_the_registered_identifier():
    backend = server.Backend.__new__(server.Backend)
    backend.amp_label_mode, backend.redis_job = "target_id", "redis"
    backend.targets = [{"target_id": "owned-mysql-cluster", "engine": "mysql", "kind": "cluster"},
                       {"target_id": "owned-sqlserver", "engine": "sqlserver", "kind": "instance"}]
    backend.rds = Mock()
    backend.rds.describe_db_clusters.return_value = {"DBClusters": [{"DBClusterMembers": [
        {"DBInstanceIdentifier": "owned-mysql-instance-1", "IsClusterWriter": True}]}]}
    backend.rds.describe_db_instances.return_value = {"DBInstances": [{"DbiResourceId": "db-EXAMPLE"}]}
    _, context = backend.health_ctx("owned-mysql-cluster")
    assert context["L"] == 'db_instance="owned-mysql-cluster"' and context["W"] == "owned-mysql-instance-1"
    assert context["reader_count"] == 0
    _, context = backend.health_ctx("owned-sqlserver")
    assert context["L"] == 'db_instance="owned-sqlserver"'
    backend.targets.append({"target_id": "owned-valkey", "engine": "valkey", "kind": "replication_group"})
    backend.ec = Mock()
    backend.ec.describe_replication_groups.return_value = {"ReplicationGroups": [{"MemberClusters": ["owned-valkey-001"]}]}
    _, context = backend.health_ctx("owned-valkey")                                              # 등록 이름 또는 노드 ID
    pattern = re.compile(json.loads(context["L"].split(",db_instance=~", 1)[1]))
    assert context["L"].startswith('job="redis",db_instance=~')
    assert pattern.fullmatch("owned-valkey") and pattern.fullmatch("owned-valkey-001") and not pattern.fullmatch("another-valkey")
    backend.amp_label_mode = "cluster_endpoint"                                                  # 기존 방식은 그대로
    assert backend.health_ctx("owned-mysql-cluster")[1]["L"] == 'db_instance="owned-mysql-writer"'
    assert backend.health_ctx("owned-sqlserver")[1]["L"] == 'db_instance="owned-sqlserver"'
    assert backend.health_ctx("owned-valkey")[1]["L"] == 'job="redis"'


def test_mirror__label_is_the_name_the_installer_wizard_derives_from_the_identifier():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "installer_inventory_for_label", CONSOLE.parents[1] / "installer" / "console" / "lib" / "inventory.py")
    inventory = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inventory)
    long_id = "payments-production-aurora-postgresql-cluster-ap-northeast-2"
    for identifier in ("owned-mysql-cluster", "Owned-MySQL", long_id, "a" * 63, "x"):
        assert agent_api.wizard_label(identifier) == inventory.suggest_name(identifier), identifier
    assert agent_api.wizard_label("") == ""


# ───────────────────────────── 발견 · 화면에 넘기는 값 ─────────────────────────────
def test_mirror__discovery_reads_the_installer_tag():
    world = aws_fakes.World()
    world.workspaces = [{"workspaceId": "ws-1", "alias": "plain", "status": {"statusCode": "ACTIVE"}, "tags": {"Project": "x"}},
                        {"workspaceId": "ws-2", "alias": "mon-eks-metrics", "status": {"statusCode": "ACTIVE"},
                         "tags": {"MetricsMirrorOf": "mon-eks", "ManagedBy": "db-monitoring-platform"}},
                        {"workspaceId": "ws-3", "alias": "odd", "status": {"statusCode": "ACTIVE"},
                         "tags": {"MetricsMirrorOf": "not a cluster name!"}}]
    disco, _, _ = world.discovery(discovery)
    rows = disco.facts(aws_fakes.ENV, aws_fakes.PREFIX)["amp_workspaces"]
    assert rows == [{"id": "ws-1", "alias": "plain", "status": "ACTIVE"},
                    {"id": "ws-2", "alias": "mon-eks-metrics", "status": "ACTIVE", "mirror_of": "mon-eks"},
                    {"id": "ws-3", "alias": "odd", "status": "ACTIVE"}]


# ───────────────────────────── 배포 전 확인 P13 ─────────────────────────────
def p13(choice, workspaces, label_mode="target_id"):
    inputs, facts = aws_fakes.good_inputs(), aws_fakes.good_facts()
    inputs["metrics"]["amp_workspace_id"] = inputs["resolved"]["amp_workspace_id"] = choice
    inputs["metrics"]["label_mode"] = label_mode
    facts["amp_workspaces"] = [copy.deepcopy(w) for w in workspaces]
    checks = preflight.run(inputs, facts, aws_fakes.context(), None, [], probes=aws_fakes.FakeProbes())
    return next(c for c in checks if c["id"] == "P13")


def test_mirror__P13_requires_the_mirror_and_names_the_cluster():
    check = p13(MIRROR["id"], [NAMED, MIRROR])
    assert check["severity"] == "ok" and "mon-eks" in check["detail"] and "지표 미러" in check["detail"]
    check = p13(NAMED["id"], [NAMED, MIRROR])                      # 별칭이 맞는 워크스페이스보다 미러가 먼저다
    assert check["severity"] == "error" and "지표 미러" in check["detail"] and check["field"] == "metrics.amp_workspace_id"
    assert p13("", [NAMED, MIRROR])["severity"] == "error"
    assert p13(NAMED["id"], [NAMED])["severity"] == "ok"           # 미러가 없으면 지금까지와 같다


def test_mirror__P13_warns_when_the_label_mode_cannot_match_wizard_collectors():
    check = p13(MIRROR["id"], [NAMED, MIRROR], label_mode="cluster_endpoint")
    assert check["severity"] == "warning" and check["field"] == "metrics.label_mode" and "설치 마법사 수집기" in check["detail"]
    assert p13(NAMED["id"], [NAMED], label_mode="cluster_endpoint")["severity"] == "ok"


def test_mirror__P13_several_mirrors_leave_the_choice_but_say_what_the_console_shows():
    check = p13(SECOND["id"], [NAMED, MIRROR, SECOND])
    assert check["severity"] == "warning" and "둘 이상" in check["detail"] and "비어 있습니다" in check["detail"]
    assert p13("", [NAMED, MIRROR, SECOND])["severity"] == "warning"


def test_mirror__with_several_mirrors_the_one_of_this_hosts_own_cluster_is_used(tmp_path, monkeypatch):
    """Found live: a second console in the same account created a second mirror, and both consoles then
    offered "사용 안 함" with the endpoint label mode. Each console knows which cluster its installer deployed."""
    facts = facts_with(NAMED, MIRROR, SECOND)
    assert model.forced_amp_workspace(facts, PREFIX) == ""
    facts["own_cluster"] = "other-eks"
    assert model.forced_amp_workspace(facts, PREFIX) == SECOND["id"]
    facts["own_cluster"] = "unknown-eks"                                   # a cluster without a mirror forces nothing
    assert model.forced_amp_workspace(facts, PREFIX) == ""
    listed = [{"workspaceId": w["id"], "alias": w["alias"], "status": {"statusCode": w["status"]},
               "tags": {"MetricsMirrorOf": w["mirror_of"]} if w.get("mirror_of") else {}} for w in (NAMED, MIRROR, SECOND)]
    assert agent_api.console_workspace(listed, PREFIX) is None
    assert agent_api.console_workspace(listed, PREFIX, cluster="other-eks") == SECOND["id"]
    # The record the unified host points at
    (tmp_path / "deployed.json").write_text(json.dumps({"project_name": "p", "cluster_name": "other-eks"}))
    monkeypatch.setenv("DBOPS_INSTALLER_DATA", str(tmp_path))
    assert discovery.own_cluster() == "other-eks" and agent_api._own_cluster() == "other-eks"
    monkeypatch.setenv("DBOPS_INSTALLER_DATA", str(tmp_path / "missing"))
    assert discovery.own_cluster() == "" and agent_api._own_cluster() == ""


def test_mirror__console_reads_the_workspace_its_deployed_stack_is_connected_to():
    """Once the AI stack is deployed, the console shows the same workspace the diagnosis tools read,
    whatever other mirrors appear in the account later."""
    listed = [{"workspaceId": w["id"], "alias": w["alias"], "status": {"statusCode": w["status"]},
               "tags": {"MetricsMirrorOf": w["mirror_of"]} if w.get("mirror_of") else {}} for w in (NAMED, MIRROR, SECOND)]
    assert agent_api.console_workspace(listed, PREFIX, deployed=MIRROR["id"]) == MIRROR["id"]
    assert agent_api.console_workspace(listed, PREFIX, deployed=NAMED["id"], cluster="other-eks") == NAMED["id"]
    assert agent_api.console_workspace(listed, PREFIX, deployed="ws-deleted", cluster="other-eks") == SECOND["id"]
