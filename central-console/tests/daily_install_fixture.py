"""A deployed workspace for daily_reporting tests: the installation config.yaml, the deployment
namespace and the installer's daily collector record (.dbops-state/daily-reporting-binding.json)."""
import importlib.util
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]

ACCOUNT = "1111" "2222" "3333"      # made up; in pieces so that no account-shaped literal sits in the source
OTHER_ACCOUNT = "4444" "5555" "6666"
PROJECT, REGION, CLUSTER = "dbops", "ap-northeast-2", "dbops-eks"
KMS = "arn:aws:kms:%s:%s:key/0123abcd-4567-89ab-cdef-0123456789ab" % (REGION, ACCOUNT)
STORAGE = {"bucket": "dbops-daily-%s-%s" % (ACCOUNT, REGION), "prefix": "daily-reporting", "kms_key_arn": KMS}
DEFAULT_TOPIC = "arn:aws:sns:%s:%s:dbops-daily-report" % (REGION, ACCOUNT)
NO_CACHE_AUTH_REF = ""                # fixture: cache without an AUTH secret reference
INSTALLER_SECRET = "arn:aws:secretsmanager:%s:%s:secret:db-monitoring/dbops/aurora-mysql/dbmonitor-R5vp0N" % (REGION, ACCOUNT)


def validator_accepts_username():
    """Whether the runtime validator (ai-agent/daily/reporting_config.py NODE_KEYS) takes a node
    username. It does once the collector branch adds the key; tests derive their expectation from it
    so they hold both before and after that merge."""
    spec = importlib.util.spec_from_file_location("_daily_reporting_config_for_tests", ROOT / "ai-agent/daily/reporting_config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "username" in getattr(module, "NODE_KEYS", ())


def record(**changes):
    doc = {"schema": "dbops.daily-reporting.binding/v1", "project": PROJECT, "region": REGION, "account_id": ACCOUNT,
           "cluster": CLUSTER, "namespace": "db-monitoring", "enabled": True,
           "image": "%s.dkr.ecr.%s.amazonaws.com/%s/daily-reporting@sha256:%s" % (ACCOUNT, REGION, PROJECT, "a" * 64),
           "role_arn": "arn:aws:iam::%s:role/%s-%s-daily-reporting-role" % (ACCOUNT, PROJECT, CLUSTER),
           "storage": dict(STORAGE), "default_topic_arn": DEFAULT_TOPIC, "topic_name_prefix": PROJECT + "-daily-",
           "secret_name_prefixes": ["db-monitoring/"], "secret_arns": [INSTALLER_SECRET],
           "deployment": "ai-daily-reporting", "configmap": "ai-daily-reporting-config",
           "written_at": "2026-12-06T12:00:00Z"}
    doc.update(changes)
    return doc


def config(**changes):
    doc = {"project_name": PROJECT, "aws_region": REGION, "aws_account_id": ACCOUNT, "eks": {"cluster_name": CLUSTER},
           "databases": {"aurora_mysql": [{"name": "dbops-aurora-mysql", "endpoint": "dbops-mysql.cluster-abc.%s.rds.amazonaws.com" % REGION,
                                           "port": 3306, "username": "dbmonitor", "password_secret_arn": INSTALLER_SECRET}],
                         "elasticache_redis": [{"name": "dbops-cache", "endpoint": "master.dbops-cache.abc.apn2.cache.amazonaws.com",
                                                "port": 6379, "tls_enabled": False, "auth_token_secret_arn": NO_CACHE_AUTH_REF}]}}
    doc.update(changes)
    return doc


def install(repo, binding=None, *, namespace="db-monitoring", installation=None, write_record=True):
    """Write the files the unified launcher leaves in a bound workspace. ``binding`` is a record
    dict, raw bytes, or None for the default record."""
    repo = Path(repo)
    (repo / "config.yaml").write_text(yaml.safe_dump(installation or config()), encoding="utf-8")
    monitoring = repo / "custom-metrics/monitoring-config.yaml"
    monitoring.parent.mkdir(parents=True, exist_ok=True)
    monitoring.write_text("deployment:\n  namespace: \"%s\"\n" % namespace, encoding="utf-8")
    path = repo / ".dbops-state/daily-reporting-binding.json"
    if not write_record:
        if path.exists():
            path.unlink()
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = binding if isinstance(binding, bytes) else json.dumps(binding if binding is not None else record(), indent=2).encode("utf-8")
    path.write_bytes(raw)
    return path
