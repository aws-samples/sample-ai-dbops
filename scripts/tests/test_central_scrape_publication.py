"""Offline fake-CAS regression for the central scrape publisher. No subprocess/network."""
import base64
import copy
import importlib.util
import json
import re
from pathlib import Path
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/lib"))
import dbops_scrape_publication as pub
import dbops_redis_scrape as redis_scrape
from dbops_manual import render

VERSION = "console-" + "a" * 32
ACCOUNT = "123456789012"
REGION = "ap-northeast-2"
ENTRY = {"source": "aws", "engine": "mysql", "instance": "orders.1", "account_id": ACCOUNT,
         "region": REGION, "cluster": "test-cluster"}
# Independent literal of the two rules deploy.sh appends to the redis job (dbops_redis_scrape.py endpoints).
REDIS_TIMING_RULES = [
    {"source_labels": ["__meta_kubernetes_pod_annotation_dbops_aws_scrape_interval",
                       "__meta_kubernetes_pod_annotation_dbops_aws_scrape_timeout"],
     "regex": "((?:[1-9]|[1-5][0-9]|60)s);((?:[1-9]|[1-5][0-9]|60)s)", "replacement": "$1",
     "target_label": "__scrape_interval__"},
    {"source_labels": ["__meta_kubernetes_pod_annotation_dbops_aws_scrape_interval",
                       "__meta_kubernetes_pod_annotation_dbops_aws_scrape_timeout"],
     "regex": "((?:[1-9]|[1-5][0-9]|60)s);((?:[1-9]|[1-5][0-9]|60)s)", "replacement": "$2",
     "target_label": "__scrape_timeout__"},
]
PROMETHEUS_JOB = {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}


def put(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    config = {"eks": {"cluster_name": "test-cluster"}, "aws_account_id": ACCOUNT, "aws_region": REGION,
              "monitoring": {"auto_discovery": {"enabled_engines": ["mysql", "postgresql", "sqlserver", "redis", "oracle"]}}}
    put(tmp_path, "config.yaml", yaml.safe_dump(config))
    ca = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nFAKE-OFFLINE\n-----END CERTIFICATE-----\n").decode()
    kube = {"apiVersion": "v1", "kind": "Config", "current-context": "test-cluster", "clusters": [
        {"name": "arn:aws:eks:ap-northeast-2:123456789012:cluster/test-cluster",
         "cluster": {"server": "https://test.invalid", "certificate-authority-data": ca}}],
        "contexts": [{"name": "test-cluster", "context": {"cluster": "arn:aws:eks:ap-northeast-2:123456789012:cluster/test-cluster", "user": "fake"}}],
        "users": [{"name": "fake", "user": {"exec": {"command": "false"}}}]}
    path = put(tmp_path, "fake-kubeconfig.yaml", yaml.safe_dump(kube))
    monkeypatch.setenv("KUBECONFIG", str(path))
    return tmp_path


def installer_job(name="mysql"):
    """Build a fixture from deploy.sh's literal scrape blocks, not publisher internals."""
    spec = {
        "mysql": ("_exporter_scrape_block", "mysql", "aurora_mysql", "metrics", None),
        "postgresql": ("_exporter_scrape_block", "postgresql", "aurora_postgresql", "metrics", None),
        "mssql": ("_exporter_scrape_block", "sqlserver", "rds_sqlserver", "metrics", None),
        "redis": ("_exporter_scrape_block", "redis", "elasticache_redis", "metrics", None),
        # Pre-timing-rule install: only the 11 base rules, no dbops_redis_scrape.py output.
        "redis-legacy": ("_exporter_scrape_block", "redis", "elasticache_redis", "metrics", None),
        "oracle": ("_exporter_scrape_block", "oracle", "rds_oracle", "metrics", None),
        "mysql-sqlexporter": ("_sidecar_scrape_block", "mysql", "aurora_mysql", "sqlexp", "deploy-sh"),
        "mysql-sqlexporter-autodiscovery": ("_sidecar_scrape_block", "mysql", "aurora_mysql", "sqlexp", "auto-discovery"),
        "mssql-sqlexporter": ("_sidecar_scrape_block", "sqlserver", "rds_sqlserver", "sqlexp", "deploy-sh"),
        "mssql-sqlexporter-autodiscovery": ("_sidecar_scrape_block", "sqlserver", "rds_sqlserver", "sqlexp", "auto-discovery"),
    }
    deploy = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    if name == "dynamodb":
        # The DynamoDB block is one double-quoted scrape_configs+= string; stop at its closing quote
        # (upstream follows it with an elif branch for the CloudWatch-only job, not a bare fi).
        match = re.search(r"- job_name: 'dynamodb'\n(.*?)\"\n", deploy, re.S)
        assert match
        return yaml.safe_load("    - job_name: 'dynamodb'\n" + match.group(1))[0]
    if name == "cloudwatch":
        # The `elif cloudwatch_exporter_expected` branch: a label-less job, rendered only without DynamoDB.
        match = re.search(r"- job_name: 'cloudwatch'\n(.*?)\"\n", deploy, re.S)
        assert match
        return yaml.safe_load("    - job_name: 'cloudwatch'\n" + match.group(1))[0]
    block, exporter, engine, port, managed = spec[name]
    match = re.search(r"(?m)^" + re.escape(block) + r"\(\) \{\n    cat <<RELEOF\n(.*?)\nRELEOF", deploy, re.S)
    assert match, block
    rendered = match.group(1).replace("${NAMESPACE}", pub.NAMESPACE)
    for token, value in (("${1}", exporter), ("${2}", engine), ("${3}", managed or port)):
        rendered = rendered.replace(token, value)
    if name == "redis":
        # deploy.sh appends the helper's stdout (`endpoints --indent 8`) right after the base block.
        assert re.search(r"- job_name: 'redis'\n\$\(_exporter_scrape_block redis elasticache_redis metrics\)\n"
                         r"\$\{redis_scrape_rules\}\"", deploy)
        assert 'python3 "${SCRIPT_DIR}/scripts/dbops_redis_scrape.py" endpoints --indent 8' in deploy
        rendered += "\n" + redis_scrape.redis_scrape_relabel("endpoints", 8)
    job_name = "redis" if name == "redis-legacy" else name
    result = {"job_name": job_name, **yaml.safe_load(rendered)}
    if managed or name == "oracle":
        result.update(scrape_interval="30s", scrape_timeout="25s")
    assert re.search(r"- job_name: '%s'" % re.escape(job_name), deploy)
    return result


def job(engine="aurora_mysql", name="mysql"):
    assert (engine, name) in {("aurora_mysql", "mysql"), ("aurora_postgresql", "postgresql"),
                               ("elasticache_redis", "redis"), ("rds_oracle", "oracle"),
                               ("rds_sqlserver", "mssql")}
    return installer_job(name)


def configmap(jobs=None):
    config = {"global": {"scrape_interval": "30s", "scrape_timeout": "25s"},
              "rule_files": ["/etc/config/alerts"], "alerting": {"alertmanagers": [{"static_configs": [{"targets": ["alertmanager:9093"]}]}]},
              "scrape_configs": jobs if jobs is not None else [job(), job("aurora_postgresql", "postgresql"),
                                       {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}]}
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
        "name": pub.NAME, "namespace": pub.NAMESPACE, "uid": "uid-1", "resourceVersion": "1",
        "labels": {"app.kubernetes.io/managed-by": "Helm", "user-owned": "preserve"},
        "annotations": {"meta.helm.sh/release-name": "prometheus", "meta.helm.sh/release-namespace": pub.NAMESPACE,
                        "operator-note": "preserve"}},
        "data": {"prometheus.yml": "# user comment\n" + yaml.safe_dump(config, sort_keys=False), "alerts": "user rules remain"},
        "binaryData": {"unused": "eA=="}}


def overlay(repo, entries):
    put(repo, pub.exclusions.OVERLAY_RELPATH, pub.exclusions.render_overlay(entries))


def discovery(repo, enabled, accounts=None, excluded=None):
    account = {"account_id": ACCOUNT, "regions": [REGION], "role_arn": "", "description": "hub"}
    put(repo, pub.DISCOVERY_PATH, json.dumps({"schema": pub.DISCOVERY_SCHEMA,
        "installation": {"cluster": "test-cluster", "account_id": ACCOUNT, "region": REGION},
        "auto_discovery": {"enabled_engines": enabled, "accounts": [account] if accounts is None else accounts,
                           "excluded_identifiers": excluded or []}}))


class FakeClient:
    def __init__(self, cm=None):
        self.cm = configmap() if cm is None else copy.deepcopy(cm)
        self.gets = 0
        self.patches = []
        self.before_patch = None
        self.after_patch = None

    def bind(self, installation, approved):
        if pub.kube_binding(installation) != approved:
            raise pub.PublicationError("fake_kube_binding_mismatch")

    def get(self):
        self.gets += 1
        return copy.deepcopy(self.cm)

    def patch(self, operations):
        self.patches.append(copy.deepcopy(operations))
        if self.before_patch:
            self.before_patch(self.cm)
        clone = copy.deepcopy(self.cm)
        for operation in operations:
            keys = [x.replace("~1", "/").replace("~0", "~") for x in operation["path"].split("/")[1:]]
            node = clone
            for key in keys[:-1]:
                node = node[key]
            if operation["op"] == "test":
                if node.get(keys[-1]) != operation["value"]:
                    raise pub.PublicationError("fake_cas_conflict")
            else:
                node[keys[-1]] = operation["value"]
        clone["metadata"]["resourceVersion"] = str(int(self.cm["metadata"]["resourceVersion"]) + 1)
        self.cm = clone
        if self.after_patch:
            self.after_patch(self.cm)


def publish(repo, client):
    return pub.publish(repo, client, VERSION, pub.source_binding(repo)["sha256"])


def jobs(cm):
    return yaml.safe_load(cm["data"]["prometheus.yml"])["scrape_configs"]



@pytest.mark.parametrize("name", list(pub.PLATFORM_JOBS))
def test_canonical_installer_jobs_are_recognized(repo, name):
    actual = installer_job(name)
    assert pub._platform_owned(actual)
    for key in ("kubernetes_sd_configs", "relabel_configs", "static_configs"):
        if key not in actual:
            continue
        broken = copy.deepcopy(actual)
        if key == "relabel_configs":
            broken[key][0]["regex"] = "user-owned"
        elif key == "kubernetes_sd_configs":
            broken[key][0]["namespaces"]["names"] = ["other-namespace"]
        else:
            broken[key][0]["targets"] = ["user-owned:5000"]
        with pytest.raises(pub.PublicationError, match="platform_job_ownership_unproven"):
            pub._platform_owned(broken)


@pytest.mark.parametrize("mutation", ["different_name", "different_namespace", "missing_keep", "managed_by", "port", "engine",
                                      "old_format", "extra_selector", "dynamic_engine"])
@pytest.mark.parametrize("mode", ["exact", "off"])
def test_noncanonical_db_jobs_fail_closed_before_patch(repo, mutation, mode):
    candidate = installer_job("mysql")
    first = candidate["relabel_configs"][0]
    if mutation == "different_name":
        candidate["job_name"] = "user-mysql"
    elif mutation == "different_namespace":
        candidate["kubernetes_sd_configs"][0]["namespaces"]["names"] = ["user-namespace"]
    elif mutation == "missing_keep":
        candidate["relabel_configs"].pop(0)
    elif mutation == "managed_by":
        first["regex"] = first["regex"].replace("auto-discovery|deploy-sh", "user-owned")
    elif mutation == "port":
        first["regex"] = first["regex"].replace(";metrics;", ";user-port;")
    elif mutation == "engine":
        candidate["relabel_configs"][4]["replacement"] = "mysql"
    elif mutation == "old_format":
        candidate["kubernetes_sd_configs"] = [{"role": "endpoints"}]
    elif mutation == "extra_selector":
        candidate["relabel_configs"].insert(1, {"source_labels": ["user_label"], "action": "keep", "regex": "user"})
    else:
        candidate["relabel_configs"][4] = {"source_labels": ["__meta_kubernetes_service_label_db_engine"], "target_label": "db_engine"}
    cm = configmap([candidate, {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}])
    client = FakeClient(cm)
    if mode == "exact":
        overlay(repo, [ENTRY])
    else:
        discovery(repo, [])
    with pytest.raises(pub.PublicationError, match="platform_job_ownership_unproven|non_canonical_db_job"):
        publish(repo, client)
    assert client.patches == [] and client.cm == cm


def test_unrelated_user_jobs_remain_equal_in_patch_and_readback(repo):
    unrelated = {"job_name": "prometheus", "scrape_interval": "10s",
                 "static_configs": [{"targets": ["localhost:9090"], "labels": {"team": "user"}}],
                 "relabel_configs": [{"target_label": "team", "replacement": "user"}]}
    baseline = configmap([installer_job("mysql"), unrelated])
    client = FakeClient(baseline)
    overlay(repo, [ENTRY])
    publish(repo, client)
    patch = client.patches[0]
    before = yaml.safe_load(baseline["data"]["prometheus.yml"])
    written = yaml.safe_load(next(op["value"] for op in patch if op["path"] == "/data/prometheus.yml"))
    observed = yaml.safe_load(client.cm["data"]["prometheus.yml"])
    for doc in (written, observed):
        assert yaml.safe_dump(doc["scrape_configs"][1], sort_keys=False).encode() == yaml.safe_dump(unrelated, sort_keys=False).encode()
        assert doc["rule_files"] == before["rule_files"]
    assert client.cm["data"]["alerts"] == baseline["data"]["alerts"]

def test_no_overlays_preserves_exact_prometheus_bytes(repo):
    client = FakeClient()
    before = copy.deepcopy(client.cm)
    result = publish(repo, client)
    assert client.cm["data"] == before["data"]
    assert result["status"] == "verified" and not result["collector_verified"]
    assert result["report"]["changed"] is False


def test_exact_exclude_include_is_reversible_and_preserves_other_jobs(repo):
    overlay(repo, [ENTRY])
    client = FakeClient()
    before = copy.deepcopy(client.cm)
    publish(repo, client)
    after_jobs = jobs(client.cm)
    assert after_jobs[0]["relabel_configs"][-1] == pub.exclusions.drop_rule(ENTRY)
    assert after_jobs[1:] == jobs(before)[1:]
    assert client.cm["data"]["alerts"] == before["data"]["alerts"]
    original_doc = yaml.safe_load(before["data"]["prometheus.yml"])
    changed_doc = yaml.safe_load(client.cm["data"]["prometheus.yml"])
    assert {k: v for k, v in original_doc.items() if k != "scrape_configs"} == {k: v for k, v in changed_doc.items() if k != "scrape_configs"}
    overlay(repo, [])
    publish(repo, client)
    assert jobs(client.cm) == jobs(before)
    assert json.loads(client.cm["metadata"]["annotations"][pub.ANNOTATION])["records"] == []


def test_idempotent_no_duplicate_drop(repo):
    overlay(repo, [ENTRY])
    client = FakeClient()
    publish(repo, client)
    first = copy.deepcopy(client.cm["data"])
    publish(repo, client)
    assert client.cm["data"] == first
    assert jobs(client.cm)[0]["relabel_configs"].count(pub.exclusions.drop_rule(ENTRY)) == 1


@pytest.mark.parametrize("mutate", [
    lambda cm: cm["metadata"].update(uid="recreated"),
    lambda cm: cm["data"].update(**{"prometheus.yml": cm["data"]["prometheus.yml"].replace("regex: 'true'", "regex: false")}),
    lambda cm: cm["metadata"]["annotations"].pop(pub.ANNOTATION),
])
def test_missing_ledger_uid_or_rule_drift_refused(repo, mutate):
    overlay(repo, [ENTRY])
    client = FakeClient()
    publish(repo, client)
    mutate(client.cm)
    overlay(repo, [])
    count = len(client.patches)
    with pytest.raises(pub.PublicationError):
        publish(repo, client)
    assert len(client.patches) == count


def test_unknown_user_drop_is_never_adopted(repo):
    cm = configmap()
    doc = yaml.safe_load(cm["data"]["prometheus.yml"])
    doc["scrape_configs"][0]["relabel_configs"].append(pub.exclusions.drop_rule(ENTRY))
    cm["data"]["prometheus.yml"] = yaml.safe_dump(doc)
    client = FakeClient(cm)
    with pytest.raises(pub.PublicationError, match="untracked_drop_refused"):
        publish(repo, client)
    assert client.patches == []


@pytest.mark.parametrize("mutate", [
    lambda cm: cm["metadata"].update(uid="new-uid"),
    lambda cm: cm["metadata"].update(resourceVersion="99"),
    lambda cm: cm["metadata"]["labels"].update(**{"user-owned": "changed"}),
    lambda cm: cm["metadata"]["annotations"].update(**{"operator-note": "changed"}),
    lambda cm: cm["data"].update(alerts="changed"),
])
def test_cas_conflicts_fail_without_overwriting_user_change(repo, mutate):
    overlay(repo, [ENTRY])
    client = FakeClient()
    client.before_patch = mutate
    with pytest.raises(pub.PublicationError, match="fake_cas_conflict"):
        publish(repo, client)
    assert pub.ANNOTATION not in client.cm["metadata"]["annotations"]


@pytest.mark.parametrize("mutate", [
    lambda cm: cm["metadata"].update(uid="new-uid"),
    lambda cm: cm["data"].update(alerts="new rules"),
    lambda cm: cm["metadata"]["annotations"].update(**{pub.ANNOTATION: "{}"}),
    lambda cm: cm["binaryData"].update(unused="eQ=="),
])
def test_readback_mismatch_not_success(repo, mutate):
    client = FakeClient()
    client.after_patch = mutate
    with pytest.raises(pub.PublicationError, match="publication_readback_mismatch"):
        publish(repo, client)


@pytest.mark.parametrize("field,value", [("namespace", "observability"), ("name", "user-prometheus"), ("uid", ""), ("resourceVersion", "")])
def test_fixed_identity_required(repo, field, value):
    client = FakeClient()
    client.cm["metadata"][field] = value
    with pytest.raises(pub.PublicationError):
        publish(repo, client)
    assert not client.patches


def test_user_owned_cm_refused(repo):
    client = FakeClient()
    client.cm["metadata"]["labels"]["app.kubernetes.io/managed-by"] = "user"
    with pytest.raises(pub.PublicationError, match="configmap_ownership_refused"):
        publish(repo, client)
    assert not client.patches


def test_changed_approved_source_fails_before_get(repo):
    expected = pub.source_binding(repo)["sha256"]
    overlay(repo, [ENTRY])
    client = FakeClient()
    with pytest.raises(pub.PublicationError, match="approved_sources_changed"):
        pub.publish(repo, client, VERSION, expected)
    assert client.gets == 0


def test_source_change_between_read_and_patch_refused(repo):
    client = FakeClient()
    original = client.get
    def changed():
        cm = original()
        overlay(repo, [ENTRY])
        return cm
    client.get = changed
    with pytest.raises(pub.PublicationError, match="approved_sources_changed"):
        publish(repo, client)
    assert not client.patches


@pytest.mark.parametrize("engine", ["mysql", "postgresql", "sqlserver", "redis", "valkey", "oracle"])
def test_official_manual_jobs_all_engines(repo, engine):
    put(repo, render.scrape_relpath(engine), render.scrape_fragment(engine, namespace=pub.NAMESPACE, variant="production"))
    client = FakeClient()
    result = publish(repo, client)
    assert result["report"]["manual_jobs"] == 1
    assert render.scrape_job_name(engine) in {j["job_name"] for j in jobs(client.cm)}
    assert json.loads(client.cm["metadata"]["annotations"][pub.ANNOTATION])["records"][-1]["kind"] == "manual"
    publish(repo, client)
    assert len(jobs(client.cm)) == 4


def test_manual_fragment_drift_and_name_collision_refused(repo):
    rel = render.scrape_relpath("oracle")
    put(repo, rel, render.scrape_fragment("oracle", namespace=pub.NAMESPACE, variant="production").replace("role: endpoints", "role: pod"))
    with pytest.raises(ValueError):
        publish(repo, FakeClient())
    put(repo, rel, render.scrape_fragment("oracle", namespace=pub.NAMESPACE, variant="production"))
    cm = configmap([{"job_name": "oracle-manual", "static_configs": [{"targets": ["localhost:9161"]}]}])
    with pytest.raises(ValueError):
        publish(repo, FakeClient(cm))


def test_only_recorded_manual_job_can_be_removed(repo):
    rel = render.scrape_relpath("oracle")
    path = put(repo, rel, render.scrape_fragment("oracle", namespace=pub.NAMESPACE, variant="production"))
    client = FakeClient()
    publish(repo, client)
    path.unlink()
    publish(repo, client)
    assert "oracle-manual" not in {j["job_name"] for j in jobs(client.cm)}


def test_engine_off_on_exact_families_including_dynamic_manual_valkey(repo):
    put(repo, render.scrape_relpath("valkey"), render.scrape_fragment("valkey", namespace=pub.NAMESPACE, variant="production"))
    cm = configmap([job(), job("elasticache_redis", "redis"), job("rds_oracle", "oracle"),
                    {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}])
    client = FakeClient(cm)
    discovery(repo, ["mysql", "postgresql", "sqlserver", "oracle", "dynamodb"])
    publish(repo, client)
    by = {j["job_name"]: j for j in jobs(client.cm)}
    for name in ("redis", "redis-manual"):
        assert by[name]["relabel_configs"][-1] == {"source_labels": ["db_engine"], "regex": "(elasticache_redis|redis|valkey)", "action": "drop"}
    assert by["mysql"] == jobs(cm)[0]
    assert by["oracle"] == jobs(cm)[2]
    assert by["prometheus"] == jobs(cm)[3]
    discovery(repo, ["mysql", "postgresql", "sqlserver", "redis", "oracle"])
    publish(repo, client)
    assert {j["job_name"]: j for j in jobs(client.cm)}["redis"] == jobs(cm)[1]


def test_all_off_including_oracle_dynamodb(repo):
    put(repo, render.scrape_relpath("oracle"), render.scrape_fragment("oracle", namespace=pub.NAMESPACE, variant="production"))
    discovery(repo, [])
    cm = configmap([job("rds_oracle", "oracle"), installer_job("dynamodb"),
                    {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}])
    client = FakeClient(cm)
    publish(repo, client)
    by = {j["job_name"]: j for j in jobs(client.cm)}
    for name in ("oracle", "dynamodb", "oracle-manual"):
        assert by[name]["relabel_configs"][-1]["action"] == "drop"
    assert by["oracle"]["relabel_configs"][-1]["regex"] == "(oracle|rds_oracle)"
    assert by["dynamodb"]["relabel_configs"][-1]["regex"] == "(dynamodb)"
    assert by["prometheus"] == jobs(cm)[-1]


def test_upstream_cloudwatch_only_job_is_preserved_by_all_off(repo):
    # Upstream installer/deploy.sh adds a CloudWatch-only job (no db_engine label) when the CloudWatch
    # exporter runs without DynamoDB (never together with the dynamodb job). Central publication must
    # recognise it as the installer's exact job and leave it byte-for-byte unchanged.
    cloudwatch = installer_job("cloudwatch")
    assert cloudwatch == {"job_name": "cloudwatch", "static_configs": [{"targets": ["cloudwatch-exporter:5000"]}]}
    assert pub._platform_owned(cloudwatch)
    discovery(repo, [])
    cm = configmap([installer_job("mysql"), cloudwatch, copy.deepcopy(PROMETHEUS_JOB)])
    client = FakeClient(cm)
    publish(repo, client)
    by = {j["job_name"]: j for j in jobs(client.cm)}
    assert by["mysql"]["relabel_configs"][-1]["action"] == "drop"
    assert by["cloudwatch"] == cloudwatch
    assert yaml.safe_dump(by["cloudwatch"], sort_keys=False) == yaml.safe_dump(cloudwatch, sort_keys=False)
    assert by["prometheus"] == jobs(cm)[-1]
    assert all(row["job"] != "cloudwatch" for row in
               json.loads(client.cm["metadata"]["annotations"][pub.ANNOTATION])["records"])


def test_cloudwatch_job_is_untouched_by_exact_exclusion(repo):
    cloudwatch = installer_job("cloudwatch")
    overlay(repo, [ENTRY])
    client = FakeClient(configmap([installer_job("mysql"), cloudwatch, copy.deepcopy(PROMETHEUS_JOB)]))
    publish(repo, client)
    after = jobs(client.cm)
    assert after[0]["relabel_configs"][-1] == pub.exclusions.drop_rule(ENTRY)
    assert after[1] == cloudwatch and after[2] == PROMETHEUS_JOB


@pytest.mark.parametrize("engine,present", [("mysql", "postgresql"), ("oracle", "mysql")])
def test_cloudwatch_job_never_satisfies_an_exclusion_for_an_engine_without_its_own_job(repo, engine, present):
    cloudwatch = installer_job("cloudwatch")
    assert pub._platform_owned(cloudwatch) and pub._platform_owned(installer_job(present))
    overlay(repo, [dict(ENTRY, engine=engine)])
    cm = configmap([installer_job(present), cloudwatch, copy.deepcopy(PROMETHEUS_JOB)])
    client = FakeClient(cm)
    with pytest.raises(pub.PublicationError, match=r"^exclusion_scope_not_applied$"):
        publish(repo, client)
    assert client.patches == [] and client.cm == cm


@pytest.mark.parametrize("mutation", ["target", "port", "extra_target", "dynamodb_label", "other_label", "empty_labels",
                                      "second_config", "no_static_configs", "empty_static_configs", "relabel", "sd",
                                      "interval"])
def test_cloudwatch_job_requires_the_exact_installer_shape(repo, mutation):
    broken = installer_job("cloudwatch")
    conf = broken["static_configs"][0]
    if mutation == "target":
        conf["targets"] = ["user-exporter:5000"]
    elif mutation == "port":
        conf["targets"] = ["cloudwatch-exporter:5001"]
    elif mutation == "extra_target":
        conf["targets"].append("other:5000")
    elif mutation == "dynamodb_label":
        conf["labels"] = {"db_engine": "dynamodb"}
    elif mutation == "other_label":
        conf["labels"] = {"team": "user"}
    elif mutation == "empty_labels":
        conf["labels"] = {}
    elif mutation == "second_config":
        broken["static_configs"].append({"targets": ["other:5000"]})
    elif mutation == "no_static_configs":
        del broken["static_configs"]
    elif mutation == "empty_static_configs":
        broken["static_configs"] = []
    elif mutation == "relabel":
        broken["relabel_configs"] = [{"target_label": "team", "replacement": "user"}]
    elif mutation == "sd":
        broken["kubernetes_sd_configs"] = [{"role": "endpoints"}]
    else:
        broken["scrape_interval"] = "30s"
    with pytest.raises(pub.PublicationError, match="platform_job_ownership_unproven"):
        pub._platform_owned(broken)
    cm = configmap([installer_job("mysql"), broken, copy.deepcopy(PROMETHEUS_JOB)])
    client = FakeClient(cm)
    overlay(repo, [ENTRY])
    with pytest.raises(pub.PublicationError, match="platform_job_ownership_unproven"):
        publish(repo, client)
    assert client.patches == [] and client.cm == cm


def test_cloudwatch_and_dynamodb_jobs_are_mutually_exclusive(repo):
    for only in ("dynamodb", "cloudwatch"):
        assert only in pub.PLATFORM_JOBS and pub._platform_owned(installer_job(only))
        alone = FakeClient(configmap([installer_job("mysql"), installer_job(only), copy.deepcopy(PROMETHEUS_JOB)]))
        assert publish(repo, alone)["status"] == "verified"
    overlay(repo, [ENTRY])
    cm = configmap([installer_job("mysql"), installer_job("dynamodb"), installer_job("cloudwatch"),
                    copy.deepcopy(PROMETHEUS_JOB)])
    client = FakeClient(cm)
    with pytest.raises(pub.PublicationError, match="platform_cloudwatch_dynamodb_conflict"):
        publish(repo, client)
    assert client.patches == [] and client.cm == cm
    # The same guard protects every consumer of _validate_jobs (redeploy preflight/render), by name.
    with pytest.raises(pub.PublicationError, match="platform_cloudwatch_dynamodb_conflict"):
        pub._validate_jobs([{"job_name": "dynamodb"}, {"job_name": "cloudwatch"}])
    pub._validate_jobs([{"job_name": "cloudwatch"}, {"job_name": "mysql"}])
    pub._validate_jobs([{"job_name": "dynamodb"}, {"job_name": "mysql"}])


def test_redis_current_13_rule_and_past_11_rule_shapes_are_both_owned(repo):
    current, past = installer_job("redis"), installer_job("redis-legacy")
    assert len(past["relabel_configs"]) == 11 and len(current["relabel_configs"]) == 13
    assert current["relabel_configs"][:11] == past["relabel_configs"]
    assert current["relabel_configs"][11:] == REDIS_TIMING_RULES
    assert yaml.safe_load(redis_scrape.redis_scrape_relabel("endpoints", 0)) == REDIS_TIMING_RULES
    assert {k: v for k, v in current.items() if k != "relabel_configs"} == \
        {k: v for k, v in past.items() if k != "relabel_configs"}
    assert pub._platform_owned(current) and pub._platform_owned(past)
    for name in pub.PLATFORM_JOBS:
        assert pub._platform_owned(installer_job(name))


@pytest.mark.parametrize("mutation", [
    "swap_timing_order", "interval_regex", "timeout_replacement", "target_label", "extra_key", "extra_rule",
    "one_timing_rule", "duplicate_timing_rule", "timing_rules_first", "base_rule_changed", "rule_inserted_in_middle",
    "timing_replaced_by_user_rule", "extra_job_key", "three_timing_rules"])
def test_redis_job_only_accepts_the_exact_11_or_13_rule_shapes(repo, mutation):
    broken = installer_job("redis")
    rules = broken["relabel_configs"]
    if mutation == "swap_timing_order":
        rules[11], rules[12] = rules[12], rules[11]
    elif mutation == "interval_regex":
        rules[11]["regex"] = rules[11]["regex"].replace("60", "90")
    elif mutation == "timeout_replacement":
        rules[12]["replacement"] = "$1"
    elif mutation == "target_label":
        rules[11]["target_label"] = "__scrape_timeout__"
    elif mutation == "extra_key":
        rules[12]["action"] = "replace"
    elif mutation == "extra_rule":
        rules.append({"target_label": "team", "replacement": "user"})
    elif mutation == "one_timing_rule":
        rules.pop()
    elif mutation == "duplicate_timing_rule":
        rules[12] = copy.deepcopy(rules[11])
    elif mutation == "timing_rules_first":
        broken["relabel_configs"] = rules[11:] + rules[:11]
    elif mutation == "base_rule_changed":
        rules[4]["replacement"] = "mysql"
    elif mutation == "rule_inserted_in_middle":
        rules.insert(5, {"target_label": "team", "replacement": "user"})
    elif mutation == "timing_replaced_by_user_rule":
        rules[12] = {"target_label": "team", "replacement": "user"}
    elif mutation == "extra_job_key":
        broken["scrape_interval"] = "30s"
    else:
        rules.append(copy.deepcopy(rules[12]))
    with pytest.raises(pub.PublicationError, match="platform_job_ownership_unproven"):
        pub._platform_owned(broken)
    cm = configmap([broken, copy.deepcopy(PROMETHEUS_JOB)])
    client = FakeClient(cm)
    discovery(repo, [])
    with pytest.raises(pub.PublicationError, match=r"^platform_job_ownership_unproven$"):
        publish(repo, client)
    assert client.patches == [] and client.cm == cm


def _load_by_path(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_redis_timing_literal_is_pinned_to_the_fixture_both_helpers_and_deploy_sh():
    # Ownership is decided by this literal alone; the generator that renders it is only compared, never run.
    deploy = (ROOT / "installer/deploy.sh").read_text(encoding="utf-8")
    assert 'python3 "${SCRIPT_DIR}/scripts/dbops_redis_scrape.py" endpoints --indent 8' in deploy
    installer_helper = _load_by_path(ROOT / "installer/scripts/dbops_redis_scrape.py", "_pin_installer_redis_scrape")
    for helper_module in (redis_scrape, installer_helper):
        for indent in (0, 8):
            assert yaml.safe_load(helper_module.redis_scrape_relabel("endpoints", indent)) == REDIS_TIMING_RULES
    assert pub.REDIS_TIMING_RULES == REDIS_TIMING_RULES
    assert all(set(rule) == {"source_labels", "regex", "replacement", "target_label"} for rule in pub.REDIS_TIMING_RULES)
    assert installer_job("redis")["relabel_configs"][11:] == pub.REDIS_TIMING_RULES
    assert pub._platform_owned(installer_job("redis"))
    assert pub.REDIS_TIMING_RULES == REDIS_TIMING_RULES, "ownership checks must never mutate the literal"


POISONED_TIMING = [dict(rule, regex=".*") for rule in REDIS_TIMING_RULES]


def _poison_helper_next_to_pub(tmp_path, monkeypatch, variant, tail=None):
    """A sibling dbops_redis_scrape.py that the old runtime loader would have imported (and executed)."""
    lib = tmp_path / "lib"
    lib.mkdir()
    target, marker = lib / "dbops_redis_scrape.py", tmp_path / "helper-was-executed"
    text = yaml.safe_dump(POISONED_TIMING if tail is None else tail, sort_keys=False)
    arm = "from pathlib import Path\nPath(%r).write_text('executed', encoding='utf-8')\n" % str(marker)
    function = "def redis_scrape_relabel(source, indent):\n    return %r\n" % text
    source = {"execute_marker": arm + function, "system_exit": arm + "raise SystemExit(7)\n",
              "different_tail": function, "syntax_error": "def broken(:\n", "no_function": "VALUE = 1\n"}.get(variant)
    if source is not None:
        target.write_text(source, encoding="utf-8")
    elif variant == "directory":
        target.mkdir()
    monkeypatch.setattr(pub, "__file__", str(lib / "dbops_scrape_publication.py"))
    return target, marker


@pytest.mark.parametrize("variant", ["execute_marker", "system_exit", "different_tail", "syntax_error", "no_function",
                                     "missing", "directory"])
def test_redis_ownership_does_not_import_or_execute_a_sibling_helper(repo, tmp_path, monkeypatch, variant):
    target, marker = _poison_helper_next_to_pub(tmp_path, monkeypatch, variant)
    current, past = installer_job("redis"), installer_job("redis-legacy")
    assert all(pub._platform_owned(installer_job(name)) for name in pub.PLATFORM_JOBS) and pub._platform_owned(past)
    cm = configmap([installer_job("mysql"), current, copy.deepcopy(PROMETHEUS_JOB)])
    client = FakeClient(cm)
    assert publish(repo, client)["report"]["changed"] is False and client.cm["data"] == cm["data"]
    only_past = FakeClient(configmap([past, copy.deepcopy(PROMETHEUS_JOB)]))
    assert publish(repo, only_past)["status"] == "verified"
    assert not marker.exists(), "the sibling helper must never be imported or executed"
    if variant in ("execute_marker", "system_exit"):
        # Negative control: the sentinel is armed, so a loader that did run this helper would have been caught.
        try:
            _load_by_path(target, "_poison_probe")
        except SystemExit:
            assert variant == "system_exit"
        assert marker.read_text(encoding="utf-8") == "executed"


@pytest.mark.parametrize("mode", ["sys_path_first", "sys_modules_system_exit", "sys_modules_poisoned_tail"])
def test_redis_ownership_ignores_helpers_reachable_through_sys_path_or_sys_modules(repo, tmp_path, monkeypatch, mode):
    marker = tmp_path / "helper-was-executed"
    monkeypatch.delitem(sys.modules, "dbops_redis_scrape", raising=False)
    if mode == "sys_path_first":
        shadow = tmp_path / "shadow"
        shadow.mkdir()
        (shadow / "dbops_redis_scrape.py").write_text(
            "from pathlib import Path\nPath(%r).write_text('executed', encoding='utf-8')\nraise SystemExit(7)\n" % str(marker),
            encoding="utf-8")
        monkeypatch.syspath_prepend(str(shadow))
    else:
        def relabel(source, indent):
            marker.write_text("executed", encoding="utf-8")
            if mode == "sys_modules_system_exit":
                raise SystemExit(7)
            return yaml.safe_dump(POISONED_TIMING, sort_keys=False)
        monkeypatch.setitem(sys.modules, "dbops_redis_scrape", SimpleNamespace(redis_scrape_relabel=relabel))
    assert pub._platform_owned(installer_job("redis")) and pub._platform_owned(installer_job("redis-legacy"))
    client = FakeClient(configmap([installer_job("redis"), copy.deepcopy(PROMETHEUS_JOB)]))
    assert publish(repo, client)["status"] == "verified"
    assert not marker.exists()


def test_redis_ownership_never_calls_the_sibling_library_loader(repo, monkeypatch):
    def forbidden(name):
        raise AssertionError("ownership must not load sibling code: " + name)
    monkeypatch.setattr(pub, "_sibling_library", forbidden)
    assert all(pub._platform_owned(installer_job(name)) for name in pub.PLATFORM_JOBS)
    assert pub._platform_owned(installer_job("redis-legacy"))
    client = FakeClient(configmap([installer_job("redis"), copy.deepcopy(PROMETHEUS_JOB)]))
    assert publish(repo, client)["status"] == "verified"


@pytest.mark.parametrize("tail", ["wide_regex", "swapped_replacements", "extra_key", "other_labels", "extra_rule",
                                  "single_rule"])
def test_redis_poisoned_13_rule_tail_is_unproven_even_when_a_sibling_helper_agrees(repo, tmp_path, monkeypatch, tail):
    poisoned = copy.deepcopy(REDIS_TIMING_RULES)
    if tail == "wide_regex":
        poisoned = copy.deepcopy(POISONED_TIMING)
    elif tail == "swapped_replacements":
        poisoned[0]["replacement"], poisoned[1]["replacement"] = poisoned[1]["replacement"], poisoned[0]["replacement"]
    elif tail == "extra_key":
        poisoned[1]["action"] = "replace"
    elif tail == "other_labels":
        poisoned[0]["target_label"], poisoned[1]["target_label"] = "team", "owner"
    elif tail == "extra_rule":
        poisoned.append({"target_label": "team", "replacement": "user"})
    else:
        poisoned = poisoned[:1]
    assert poisoned != REDIS_TIMING_RULES
    # The sibling helper returns exactly the poisoned tail: the retired runtime contract would have blessed it.
    _, marker = _poison_helper_next_to_pub(tmp_path, monkeypatch, "execute_marker", tail=poisoned)
    broken = installer_job("redis")
    broken["relabel_configs"] = broken["relabel_configs"][:11] + poisoned
    with pytest.raises(pub.PublicationError, match="platform_job_ownership_unproven"):
        pub._platform_owned(broken)
    cm = configmap([broken, copy.deepcopy(PROMETHEUS_JOB)])
    client = FakeClient(cm)
    discovery(repo, [])
    with pytest.raises(pub.PublicationError, match=r"^platform_job_ownership_unproven$"):
        publish(repo, client)
    assert client.patches == [] and client.cm == cm
    assert not marker.exists()


def test_redis_helper_loading_never_needs_sys_path_or_module_cache(repo, monkeypatch):
    lib = Path(pub.__file__).resolve().parent
    monkeypatch.setattr(sys, "path", [p for p in sys.path if Path(p or ".").resolve() != lib])
    monkeypatch.delitem(sys.modules, "dbops_redis_scrape", raising=False)
    assert pub._platform_owned(installer_job("redis"))
    assert "dbops_redis_scrape" not in sys.modules


def test_redis_13_rule_job_publishes_unchanged_and_reversibly(repo):
    current = installer_job("redis")
    cm = configmap([installer_job("mysql"), current, copy.deepcopy(PROMETHEUS_JOB)])
    client = FakeClient(cm)
    first = publish(repo, client)
    assert first["report"]["changed"] is False and client.cm["data"] == cm["data"]
    discovery(repo, ["mysql", "postgresql", "sqlserver", "oracle", "dynamodb"])
    publish(repo, client)
    off = {j["job_name"]: j for j in jobs(client.cm)}["redis"]
    assert off["relabel_configs"][:13] == current["relabel_configs"]
    assert off["relabel_configs"][-1] == {"source_labels": ["db_engine"], "regex": "(elasticache_redis|redis|valkey)",
                                          "action": "drop"}
    discovery(repo, ["mysql", "postgresql", "sqlserver", "redis", "oracle"])
    publish(repo, client)
    assert {j["job_name"]: j for j in jobs(client.cm)}["redis"] == current
    redis_entry = dict(ENTRY, engine="redis", instance="cache-1")
    overlay(repo, [redis_entry])
    publish(repo, client)
    excluded = {j["job_name"]: j for j in jobs(client.cm)}["redis"]
    assert excluded["relabel_configs"][:13] == current["relabel_configs"]
    assert excluded["relabel_configs"][13:] == [pub.exclusions.drop_rule(redis_entry)]
    overlay(repo, [])
    publish(repo, client)
    assert jobs(client.cm) == jobs(cm)


def test_first_explicit_off_preserves_unchanged_default_off_and_reports_jobs(repo):
    discovery(repo, ["mysql", "postgresql"], accounts=[])
    node = json.loads((repo / pub.DISCOVERY_PATH).read_text(encoding="utf-8"))
    node["auto_discovery"].update(explicit_off=["mysql"], legacy_off=[], confirmed_off=["mysql"], confirmed_on=[])
    node["auto_discovery"]["enabled_engines"] = ["postgresql"]
    put(repo, pub.DISCOVERY_PATH, json.dumps(node))
    before = configmap([installer_job("mysql"), installer_job("oracle"), installer_job("redis"),
                        {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}])
    client = FakeClient(before)
    result = publish(repo, client)
    assert result["report"]["disabled_engines"] == ["mysql"]
    assert result["report"]["removed_jobs"] == ["mysql"]
    assert result["report"]["removed_job_count"] == 1
    after = jobs(client.cm)
    assert after[0]["relabel_configs"][-1]["action"] == "drop"
    assert after[1:] == jobs(before)[1:]


def test_explicit_mysql_off_and_exact_exclusion_have_no_yaml_aliases(repo):
    discovery(repo, ["postgresql"], accounts=[])
    node = json.loads((repo / pub.DISCOVERY_PATH).read_text(encoding="utf-8"))
    node["auto_discovery"].update(explicit_off=["mysql"], legacy_off=[],
                                  confirmed_off=["mysql"], confirmed_on=[])
    put(repo, pub.DISCOVERY_PATH, json.dumps(node))
    overlay(repo, [ENTRY])
    originals = [installer_job(name) for name in (
        "mysql", "mysql-sqlexporter", "mysql-sqlexporter-autodiscovery", "postgresql")]
    client = FakeClient(configmap(originals))
    first = publish(repo, client)
    text = client.cm["data"]["prometheus.yml"]
    assert first["report"]["removed_jobs"] == [
        "mysql", "mysql-sqlexporter", "mysql-sqlexporter-autodiscovery"]
    assert "&id" not in text and "*id" not in text
    assert pub._yaml(text)["scrape_configs"] == jobs(client.cm)
    assert jobs(client.cm)[-1] == originals[-1]
    assert publish(repo, client)["status"] == "verified"
    assert client.cm["data"]["prometheus.yml"] == text


def test_legacy_enabled_only_keeps_old_drop_set_and_bytes_on_republication(repo):
    discovery(repo, ["mysql", "postgresql"], accounts=[])
    before = configmap([installer_job("mysql"), installer_job("oracle"), installer_job("redis"),
                        {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]}])
    client = FakeClient(before)
    first = publish(repo, client)
    after = client.cm["data"]["prometheus.yml"]
    assert first["report"]["disabled_engines"] == ["dynamodb", "oracle", "redis", "sqlserver"]
    assert first["report"]["removed_jobs"] == ["oracle", "redis"]
    assert publish(repo, client)["report"]["disabled_engines"] == first["report"]["disabled_engines"]
    assert client.cm["data"]["prometheus.yml"] == after
    assert jobs(client.cm)[0] == jobs(before)[0]
    assert jobs(client.cm)[-1] == jobs(before)[-1]


@pytest.mark.parametrize("field,value", [
    ("explicit_off", ["mysql", "mysql"]), ("legacy_off", ["mysql"]),
    ("confirmed_off", []), ("confirmed_on", ["oracle"]), ("unexpected", [])])
def test_untrusted_discovery_intent_is_refused_before_cm_patch(repo, field, value):
    discovery(repo, ["postgresql"], accounts=[])
    node = json.loads((repo / pub.DISCOVERY_PATH).read_text(encoding="utf-8"))
    node["auto_discovery"].update(explicit_off=["mysql"], legacy_off=[], confirmed_off=["mysql"], confirmed_on=[])
    node["auto_discovery"][field] = value
    put(repo, pub.DISCOVERY_PATH, json.dumps(node))
    client = FakeClient(configmap([installer_job("mysql")]))
    with pytest.raises(pub.PublicationError, match="invalid_discovery_overlay"):
        publish(repo, client)
    assert client.gets == 1 and client.patches == []


def test_empty_accounts_keeps_hub_identity_and_allows_engine_toggle(repo):
    discovery(repo, [], accounts=[])
    client = FakeClient()
    result = publish(repo, client)
    assert result["status"] == "verified"
    assert jobs(client.cm)[0]["relabel_configs"][-1]["action"] == "drop"


def test_scope_only_override_never_turns_off_installer_engines(repo):
    doc = {"schema": pub.DISCOVERY_SCHEMA,
           "installation": {"cluster": "test-cluster", "account_id": ACCOUNT, "region": REGION},
           "auto_discovery": {"accounts": [], "excluded_identifiers": []}}
    put(repo, pub.DISCOVERY_PATH, json.dumps(doc))
    original = configmap()
    client = FakeClient(original)
    result = publish(repo, client)
    assert result["report"]["disabled_engines"] == []
    assert client.cm["data"]["prometheus.yml"] == original["data"]["prometheus.yml"]
    assert client.patches[0][0]["op"] == "test"


def test_scope_reduction_refused_with_existing_aws_hub_label_jobs(repo):
    account = {"account_id": "999999999999", "regions": [REGION], "role_arn":
               "arn:aws:iam::999999999999:role/DiscoveryRole", "description": "other"}
    discovery(repo, list(pub.FAMILIES), accounts=[account])
    client = FakeClient()
    with pytest.raises(pub.PublicationError, match="existing_exporter_scope_unprovable"):
        publish(repo, client)
    assert not client.patches


def test_bad_overlay_duplicate_yaml_and_unknown_engine_refused(repo):
    for text in ["schema: a\nschema: b\n", "schema: dbops-target-exclusions/1\nexclusions: [not_a_selector]"]:
        put(repo, pub.exclusions.OVERLAY_RELPATH, text)
        client = FakeClient()
        with pytest.raises(ValueError):
            publish(repo, client)
        assert not client.patches


def test_no_job_does_not_report_excluded_success(repo):
    overlay(repo, [dict(ENTRY, engine="oracle")])
    client = FakeClient(configmap([job(), job("aurora_postgresql", "postgresql")]))
    with pytest.raises(pub.PublicationError, match="exclusion_scope_not_applied"):
        publish(repo, client)
    assert not client.patches


def test_source_binding_preview_matches_saved_and_normalizes_crlf(repo):
    text = pub.exclusions.render_overlay([ENTRY])
    preview = pub.source_binding(repo, [{"path": pub.exclusions.OVERLAY_RELPATH, "after_text": text}])
    path = put(repo, pub.exclusions.OVERLAY_RELPATH, text)
    assert preview == pub.source_binding(repo)
    path.write_bytes(text.replace("\n", "\r\n").encode())
    assert preview == pub.source_binding(repo)


def test_kubectl_transport_is_fixed_and_errors_do_not_leak(repo):
    leak_sentinel = "PASSWORD_NEVER_LOGGED"
    with patch.object(pub.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout=leak_sentinel, stderr=leak_sentinel)) as run:
        client = pub.KubectlClient()
        client.context = "arn:aws:eks:ap-northeast-2:123456789012:cluster/test-cluster"
        client.installation = pub._configuration(repo)
        client.bound = pub.kube_binding(client.installation)
        with pytest.raises(pub.PublicationError, match="kubectl_operation_failed") as exc:
            client.get()
        assert leak_sentinel not in str(exc.value)
        assert run.call_args.args[0] == ["kubectl", "--context", client.context, "-n", "db-monitoring", "get", "configmap", "prometheus-server", "-o", "json"]
        assert run.call_args.kwargs["shell"] is False


def test_patch_has_no_raw_config_in_argv_and_temporary_file_is_removed(repo):
    paths = []
    def run(argv, **kwargs):
        path = Path(argv[argv.index("--patch-file") + 1])
        paths.append(path)
        assert path.exists() and path.read_text() == '[{"op":"test","path":"/data","value":"SECRET"}]'
        assert "SECRET" not in json.dumps(argv)
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")
    with patch.object(pub.subprocess, "run", side_effect=run):
        client = pub.KubectlClient()
        client.context = "arn:aws:eks:ap-northeast-2:123456789012:cluster/test-cluster"
        client.installation = pub._configuration(repo)
        client.bound = pub.kube_binding(client.installation)
        client.patch([{"op": "test", "path": "/data", "value": "SECRET"}])
    assert paths and not paths[0].exists()


def test_kube_binding_requires_exact_identity_and_detects_server_ca_drift(repo):
    installation = pub._configuration(repo)
    path = repo / "fake-kubeconfig.yaml"
    original = path.read_bytes()
    binding = pub.kube_binding(installation)
    assert binding["context"] == "test-cluster" and binding["ca_sha256"]
    changed_doc = yaml.safe_load(original)
    changed_doc["clusters"][0]["cluster"]["certificate-authority-data"] = base64.b64encode(
        b"-----BEGIN CERTIFICATE-----\nOTHER-FAKE-CA\n-----END CERTIFICATE-----\n").decode()
    for new in (original.replace(b"ap-northeast-2", b"us-west-2"),
                original.replace(b"https://test.invalid", b"https://other.invalid"),
                yaml.safe_dump(changed_doc).encode()):
        path.write_bytes(new)
        try:
            changed = pub.kube_binding(installation)
            assert changed != binding
        except pub.PublicationError:
            pass
    path.write_bytes(original)
    assert pub.kube_binding(installation) == binding


def test_kube_missing_refuses_before_configmap_get(repo, monkeypatch):
    monkeypatch.delenv("KUBECONFIG")
    client = FakeClient()
    with pytest.raises(pub.PublicationError, match="dedicated_kubeconfig_required"):
        publish(repo, client)
    assert client.gets == 0


def test_kube_binding_changes_between_read_and_patch_refused(repo):
    client = FakeClient()
    approved = pub.source_binding(repo)["sha256"]
    original = client.get
    def changed():
        cm = original()
        (repo / "fake-kubeconfig.yaml").write_text("modified", encoding="utf-8")
        return cm
    client.get = changed
    with pytest.raises(pub.PublicationError):
        pub.publish(repo, client, VERSION, approved)
    assert not client.patches


@pytest.mark.parametrize("mutation", ["missing", "empty", "wrong_server", "wrong_ca", "wrong_context", "bad_schema", "symlink"])
def test_kube_pin_refuses_without_any_configmap_call(repo, monkeypatch, mutation):
    binding = pub.kube_binding(pub._configuration(repo))
    file = repo / "kube-pin.env"
    original = ("KUBE_CONTEXT=" + binding["context"] + "\nKUBE_SERVER=" + binding["server"] + "\n"
                "KUBE_CA_SHA256=" + binding["ca_sha256"] + "\n")
    if mutation == "empty":
        monkeypatch.setenv(pub.PIN_ENV, "")
    else:
        monkeypatch.setenv(pub.PIN_ENV, str(file))
        if mutation == "symlink":
            try:
                file.symlink_to(repo / "fake-kubeconfig.yaml")
            except (OSError, NotImplementedError):
                pytest.skip("symlink privilege unavailable")
        elif mutation != "missing":
            file.write_bytes({"wrong_server": original.replace(binding["server"], "https://other.invalid"),
                              "wrong_ca": original.replace(binding["ca_sha256"], "0" * 64),
                              "wrong_context": original.replace(binding["context"], "another-alias"),
                              "bad_schema": original + "FOURTH=value\n"}.get(mutation, original).encode("utf-8"))
    client = FakeClient()
    with pytest.raises(pub.PublicationError, match="kube_pin_missing|kube_pin_invalid|kube_pin_mismatch"):
        publish(repo, client)
    assert client.gets == 0 and not client.patches


def test_kube_pin_match_in_approved_digest_and_change_refused(repo, monkeypatch):
    binding = pub.kube_binding(pub._configuration(repo))
    file = repo / "kube-pin.env"
    file.write_bytes(("KUBE_CONTEXT=" + binding["context"] + "\nKUBE_SERVER=" + binding["server"] + "\n"
                      "KUBE_CA_SHA256=" + binding["ca_sha256"] + "\n").encode("utf-8"))
    original = pub.source_binding(repo)
    monkeypatch.setenv(pub.PIN_ENV, str(file))
    pinned = pub.source_binding(repo)
    assert pinned["sha256"] != original["sha256"] and pinned["kube"]["pinned"] is True
    client = FakeClient()
    assert publish(repo, client)["status"] == "verified"
    file.write_bytes(file.read_bytes().replace(binding["server"].encode(), b"https://other.invalid"))
    with pytest.raises(pub.PublicationError, match="kube_pin_mismatch"):
        pub.publish(repo, FakeClient(), VERSION, pinned["sha256"])
