"""Offline tests for scripts/integration/loadgen_setup.py.

subprocess.run is replaced by an in-memory double: no AWS, kubectl or database call is made. The manifests are
built from the files in this repository, so the tests follow the real load generator contract. What a real
cluster does with them (image pull, rollout, database connectivity) needs a live run.
"""
import importlib.util
import json
from pathlib import Path
import re
import types

import pytest

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = "123456789012"
REGION = "ap-northeast-2"
CLUSTER = "example-eks"
CONTEXT = "example-context"
ENDPOINT = "https://EXAMPLE0123456789.gr7.ap-northeast-2.eks.amazonaws.com"
CLUSTER_SG = "sg-0cluster"
MYSQL_HOST = "example-mysql.cluster-cabcdefghijk.ap-northeast-2.rds.amazonaws.com"
PG_HOST = "example-pg.cluster-cabcdefghijk.ap-northeast-2.rds.amazonaws.com"
MYSQL_MASTER = "MySqlMasterValue-1"
PG_MASTER = "PgMasterValue-2"
READ_SM_VALUE_CMD = "get-secret-value"
BASE = ["--account", ACCOUNT, "--region", REGION, "--cluster", CLUSTER, "--context", CONTEXT]
BOTH = [*BASE, "--mysql-cluster", "example-mysql", "--postgresql-cluster", "example-pg"]

spec = importlib.util.spec_from_file_location("loadgen_setup_under_test", ROOT / "scripts/integration/loadgen_setup.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


def database(engine, **over):
    mysql = engine == "mysql"
    db = {"Engine": "aurora-mysql" if mysql else "aurora-postgresql", "Port": 3306 if mysql else 5432,
          "Status": "available", "Endpoint": MYSQL_HOST if mysql else PG_HOST,
          "MasterUsername": "admin" if mysql else "postgres",
          "VpcSecurityGroups": [{"VpcSecurityGroupId": "sg-0mysql" if mysql else "sg-0pg"}],
          "MasterUserSecret": {"SecretArn": f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:rds!cluster-{engine}-AbCdEf"}}
    db.update(over)
    return db


class Fake:
    """Answers every command the tool runs. Records argv and stdin."""

    def __init__(self, *, account=ACCOUNT, databases=None, rules=None, secret_keys=None, namespace_labels=None,
                 fail=None, server=ENDPOINT):
        self.account, self.server, self.fail = account, server, fail
        self.databases = databases or {"example-mysql": database("mysql"), "example-pg": database("postgresql")}
        self.rules = rules or {}
        self.secret_keys, self.namespace_labels = secret_keys, namespace_labels
        self.calls, self.inputs = [], []

    def __call__(self, args, input=None, text=True, capture_output=True, timeout=None):
        self.calls.append(list(args))
        self.inputs.append(input)
        if self.fail and self.fail(args):
            return types.SimpleNamespace(returncode=1, stdout="", stderr="stderr that must not be shown " + (input or ""))
        return types.SimpleNamespace(returncode=0, stdout=self.answer(list(args)), stderr="")

    def answer(self, args):
        joined = " ".join(args)
        if args[0] == "aws":
            assert args[-4:] == ["--region", REGION, "--output", "json"], args
            if args[1:3] == ["sts", "get-caller-identity"]:
                return json.dumps({"Account": self.account})
            if args[1:3] == ["eks", "describe-cluster"]:
                return json.dumps({"cluster": {"arn": f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/{CLUSTER}", "status": "ACTIVE",
                                               "endpoint": ENDPOINT, "resourcesVpcConfig": {"clusterSecurityGroupId": CLUSTER_SG}}})
            if args[1:3] == ["rds", "describe-db-clusters"]:
                found = self.databases.get(args[args.index("--db-cluster-identifier") + 1])
                return json.dumps({"DBClusters": [found] if found else []})
            if args[1:3] == ["ec2", "describe-security-group-rules"]:
                group = args[args.index("--filters") + 1].split("Values=")[1]
                return json.dumps({"SecurityGroupRules": self.rules.get(group, [])})
            if args[1:3] == ["ec2", "authorize-security-group-ingress"]:
                return json.dumps({"Return": True})
            if args[1:3] == ["secretsmanager", READ_SM_VALUE_CMD]:
                value = MYSQL_MASTER if "mysql" in args[args.index("--secret-id") + 1] else PG_MASTER
                return json.dumps({"SecretString": json.dumps({"username": "x", "password": value})})
        if args[0] == "kubectl":
            assert args[1:3] == ["--context", CONTEXT], args
            if "config view" in joined:
                return json.dumps({"clusters": [{"cluster": {"server": self.server}}]})
            if "get secret" in joined:
                assert "go-template" in joined and "jsonpath" not in joined      # key names only, never the values
                # kubectl parses the template: a line break inside its "…" literal is "unterminated quoted string"
                assert not any("\n" in arg or "\r" in arg for arg in args), args
                return "".join(key + "\n" for key in self.secret_keys or [])
            if "get namespace" in joined:
                return json.dumps({"metadata": {"labels": self.namespace_labels}}) if self.namespace_labels is not None else ""
            if any(word in args for word in ("apply", "create", "rollout", "delete")):
                return ""
        raise AssertionError("unexpected command: " + joined)

    def verbs(self):
        return [" ".join(c[1:3]) if c[0] == "aws" else "kubectl " + next(
            w for w in c[3:] if w in ("config", "get", "apply", "create", "rollout", "delete")) for c in self.calls]

    def applied(self):
        """Every object handed to kubectl apply/create, parsed. YAML documents are returned as text."""
        out = []
        for call, text in zip(self.calls, self.inputs):
            if call[0] == "kubectl" and ("apply" in call or "create" in call):
                out.append(json.loads(text) if text.lstrip().startswith("{") else text)
        return out


def run(monkeypatch, capsys, argv, fake=None, answer="REMOVE-LOADGEN"):
    fake = fake or Fake()
    monkeypatch.setattr(setup.subprocess, "run", fake)
    monkeypatch.setattr("builtins.input", lambda prompt="": answer)
    error = None
    try:
        setup.main(argv)
    except setup.Error as raised:
        error = str(raised)
    return fake, capsys.readouterr().out, error


def mutating(fake):
    return [c for c in fake.calls if (c[0] == "kubectl" and any(w in c for w in ("apply", "create", "delete", "rollout")))
            or c[1:3] in (["ec2", "authorize-security-group-ingress"], ["secretsmanager", READ_SM_VALUE_CMD])]


def test_plan_reads_only_and_never_touches_a_secret_value(monkeypatch, capsys):
    fake, out, error = run(monkeypatch, capsys, ["plan", *BOTH])
    assert error is None and mutating(fake) == []
    assert "Plan only. Nothing was created and no secret value was read." in out
    assert MYSQL_HOST in out and PG_HOST in out and "master user admin" in out and "master user postgres" in out
    # the secret is named by its last ARN segment only: no account id in the output
    assert "rds!cluster-mysql-AbCdEf" in out and ACCOUNT not in out
    assert "sg-0mysql has no inbound rule from the EKS cluster security group on port 3306" in out
    assert "sg-0pg has no inbound rule from the EKS cluster security group on port 5432" in out
    # what apply will do to the PostgreSQL database is said before anything is created
    assert "creates the role workshop_loadgen and the empty schema workshop_07. No table, no rows, no load" in out


def test_apply_installs_idle_generators_with_scenario_07_only(monkeypatch, capsys):
    fake, out, error = run(monkeypatch, capsys, ["apply", *BOTH])
    assert error is None, error
    objects = fake.applied()
    assert "kind: Namespace" in objects[0] and "name: workshop-load" in objects[0]
    secret = objects[1]
    assert (secret["kind"], secret["metadata"]["name"], secret["metadata"]["namespace"]) == ("Secret", "workshop-loadgen-db", "workshop-load")
    maps = {o["metadata"]["name"]: o["data"] for o in objects[2:] if isinstance(o, dict)}
    assert sorted(maps) == ["loadgen-scripts", "scenario-sql-mysql", "scenario-sql-pg"]
    assert sorted(maps["loadgen-scripts"]) == ["dbops-mysql.py", "loadgen-common.sh", "mysql-loadgen.sh", "pg-loadgen-init.sh", "pg-loadgen.sh", "requirements-mysql.txt"]
    for name in ("scenario-sql-mysql", "scenario-sql-pg"):
        assert maps[name] and all(key.startswith("07_") and key.endswith(".sql") for key in maps[name]), maps[name].keys()
        assert sum("session" not in key for key in maps[name]) == 1      # exactly one main file: bootstrap_case requires it
    mysql, pg = [o for o in objects if isinstance(o, str) and "kind: Deployment" in o]
    assert "name: mysql-load-generator" in mysql and f'value: "{MYSQL_HOST}"' in mysql and 'value: "admin"' in mysql
    assert "name: postgresql-load-generator" in pg and pg.count(PG_HOST) == 2 and 'value: "postgres"' in pg
    for text in (mysql, pg):
        assert not re.search(r"__[A-Z0-9_]+__", text)
        assert re.search(r'WORKSHOP_ENABLED_CASES\n\s+value: "none"|WORKSHOP_ENABLED_CASES, value: "none"', text)
        assert "replicas: 1" in text
    # namespace → secret → config maps → deployments → rollout of both
    verbs = fake.verbs()
    order = [v for v in verbs if v.startswith("kubectl") and v != "kubectl config"]
    assert order == ["kubectl apply", "kubectl get", "kubectl create", "kubectl apply", "kubectl apply", "kubectl apply",
                     "kubectl apply", "kubectl apply", "kubectl rollout", "kubectl rollout"]
    assert "ec2 authorize-security-group-ingress" not in verbs
    assert "ready and idle" in out and "tools/loadgen.py" in out
    # PostgreSQL only: the admin init container prepares the empty schema of case 07, the runtime container stays idle.
    # The lock exercise makes its table in that schema without running the scenario first.
    assert 'WORKSHOP_ENABLED_CASES, value: "07"' in pg and pg.count('value: "07"') == 1 and '"07"' not in mysql
    assert re.search(r'name: WORKSHOP_ENABLED_CASES\n\s+value: "none"', pg)
    assert "the schema workshop_07 is ready and empty" in out


def test_secret_has_three_keys_and_no_value_reaches_argv_or_output(monkeypatch, capsys):
    fake, out, error = run(monkeypatch, capsys, ["apply", *BOTH])
    data = fake.applied()[1]["stringData"]
    assert sorted(data) == ["mysql-password", "pg-loadgen-password", "pg-password"]
    assert data["mysql-password"] == MYSQL_MASTER and data["pg-password"] == PG_MASTER
    assert re.fullmatch(r"[a-f0-9]{48}", data["pg-loadgen-password"])
    assert data["pg-loadgen-password"] == setup.loadgen_password(PG_MASTER, PG_HOST)
    argv = json.dumps(fake.calls)
    for value in data.values():
        assert value not in out and value not in argv
    # each master secret is read once, by the id the cluster reports
    reads = [c[c.index("--secret-id") + 1] for c in fake.calls if c[1:3] == ["secretsmanager", READ_SM_VALUE_CMD]]
    assert sorted(reads) == sorted(db["MasterUserSecret"]["SecretArn"] for db in fake.databases.values())


def test_loadgen_password_is_stable_per_database():
    one = setup.loadgen_password("master", "a.example")
    assert one == setup.loadgen_password("master", "a.example")
    assert one != setup.loadgen_password("master", "b.example") and one != setup.loadgen_password("other", "a.example")


def test_existing_secret_is_kept_and_master_secrets_are_not_read(monkeypatch, capsys):
    fake = Fake(secret_keys=["mysql-password", "pg-password", "pg-loadgen-password"])
    fake, out, error = run(monkeypatch, capsys, ["apply", *BOTH], fake)
    assert error is None and "kept the existing Secret" in out
    assert not [c for c in fake.calls if c[1:3] == ["secretsmanager", READ_SM_VALUE_CMD]]
    assert not [c for c in fake.calls if c[0] == "kubectl" and "create" in c]


def test_existing_secret_without_a_needed_key_stops_before_the_deployments(monkeypatch, capsys):
    fake, out, error = run(monkeypatch, capsys, ["apply", *BOTH], Fake(secret_keys=["mysql-password"]))
    assert "exists without ['pg-loadgen-password', 'pg-password']" in error
    assert not [o for o in fake.applied() if isinstance(o, str) and "kind: Deployment" in o]


def test_one_engine_installs_only_that_generator(monkeypatch, capsys):
    fake, out, error = run(monkeypatch, capsys, ["apply", *BASE, "--postgresql-cluster", "example-pg"])
    assert error is None, error
    objects = fake.applied()
    assert sorted(objects[1]["stringData"]) == ["pg-loadgen-password", "pg-password"]
    assert [o["metadata"]["name"] for o in objects[2:] if isinstance(o, dict)] == ["loadgen-scripts", "scenario-sql-pg"]
    deployments = [o for o in objects if isinstance(o, str) and "kind: Deployment" in o]
    assert len(deployments) == 1 and "postgresql-load-generator" in deployments[0]
    assert not [c for c in fake.calls if "example-mysql" in c]
    # a MySQL-only installation says nothing about a PostgreSQL schema
    fake, out, error = run(monkeypatch, capsys, ["apply", *BASE, "--mysql-cluster", "example-mysql"])
    assert error is None and "workshop_07" not in out


def test_an_explicit_secret_id_replaces_the_managed_one(monkeypatch, capsys):
    databases = {"example-mysql": database("mysql", MasterUserSecret=None)}
    fake, out, error = run(monkeypatch, capsys, ["apply", *BASE, "--mysql-cluster", "example-mysql"], Fake(databases=databases))
    assert "no RDS-managed master secret. Pass --mysql-secret" in error and mutating(fake) == []
    fake, out, error = run(monkeypatch, capsys, ["apply", *BASE, "--mysql-cluster", "example-mysql", "--mysql-secret", "team/mysql/master"],
                           Fake(databases=databases))
    assert error is None, error
    assert [c[c.index("--secret-id") + 1] for c in fake.calls if c[1:3] == ["secretsmanager", READ_SM_VALUE_CMD]] == ["team/mysql/master"]


@pytest.mark.parametrize("fake,needle", [
    (Fake(account="999999999999"), "another account"),
    (Fake(server="https://other.example"), "points at another cluster"),
    (Fake(databases={"example-mysql": database("mysql"), "example-pg": database("postgresql", Engine="aurora-mysql")}), "expected Aurora PostgreSQL"),
    (Fake(databases={"example-mysql": database("mysql", Port=3307), "example-pg": database("postgresql")}), "uses 3306 only"),
    (Fake(databases={"example-mysql": database("mysql", Status="creating"), "example-pg": database("postgresql")}), "status is creating"),
    (Fake(databases={"example-pg": database("postgresql")}), "example-mysql: not exactly one DB cluster"),
])
def test_a_mismatch_stops_before_anything_is_created(monkeypatch, capsys, fake, needle):
    fake, out, error = run(monkeypatch, capsys, ["apply", *BOTH], fake)
    assert needle in error, error
    assert mutating(fake) == []


def test_no_database_named_is_refused(monkeypatch, capsys):
    fake, out, error = run(monkeypatch, capsys, ["apply", *BASE])
    assert "Name at least one database" in error and fake.calls == []


def rule(port, group=CLUSTER_SG, protocol="tcp", egress=False):
    return {"IsEgress": egress, "IpProtocol": protocol, "FromPort": port, "ToPort": port, "ReferencedGroupInfo": {"GroupId": group}}


def test_network_rule_is_added_only_on_request_and_only_where_missing(monkeypatch, capsys):
    rules = {"sg-0mysql": [rule(3306)], "sg-0pg": [rule(5432, group="sg-0other"), rule(5432, egress=True)]}
    fake, out, error = run(monkeypatch, capsys, ["apply", *BOTH], Fake(rules=rules))
    assert error is None and "sg-0mysql has no inbound rule" not in out and "sg-0pg has no inbound rule" in out
    assert "ec2 authorize-security-group-ingress" not in fake.verbs()

    fake, out, error = run(monkeypatch, capsys, ["apply", *BOTH, "--authorize-network"], Fake(rules=rules))
    assert error is None, error
    added = [c for c in fake.calls if c[1:3] == ["ec2", "authorize-security-group-ingress"]]
    assert len(added) == 1 and added[0][added[0].index("--group-id") + 1] == "sg-0pg"
    permission = json.loads(added[0][added[0].index("--ip-permissions") + 1])
    assert [(p["IpProtocol"], p["FromPort"], p["ToPort"], p["UserIdGroupPairs"][0]["GroupId"]) for p in permission] == \
        [("tcp", 5432, 5432, CLUSTER_SG)]
    # the rule goes in before any pod is started
    verbs = fake.verbs()
    assert verbs.index("ec2 authorize-security-group-ingress") < verbs.index("kubectl apply")


def test_an_all_protocol_rule_counts_as_open(monkeypatch, capsys):
    rules = {"sg-0mysql": [rule(None, protocol="-1")], "sg-0pg": [rule(5432)]}
    fake, out, error = run(monkeypatch, capsys, ["plan", *BOTH], Fake(rules=rules))
    assert error is None and "has no inbound rule" not in out


def test_a_failed_command_never_echoes_its_stderr_or_input(monkeypatch, capsys):
    fake = Fake(fail=lambda args: args[0] == "kubectl" and "create" in args)
    fake, out, error = run(monkeypatch, capsys, ["apply", *BOTH], fake)
    assert error.startswith("kubectl create -f failed (rc=1)") or error.startswith("kubectl create failed (rc=1)")
    assert "stderr that must not be shown" not in error and MYSQL_MASTER not in error and PG_MASTER not in error
    assert not [o for o in fake.applied() if isinstance(o, str) and "kind: Deployment" in o]


def test_manifest_drift_is_refused():
    with pytest.raises(setup.Error, match="appears 2 times, expected 1"):
        setup.substitute("a __ONE__ __ONE__", [("__ONE__", "1", 1)])
    with pytest.raises(setup.Error, match="unfilled placeholders"):
        setup.substitute("a __ONE__ b __TWO__", [("__ONE__", "1", 1)])


def test_remove_needs_the_manifest_label_and_a_typed_confirmation(monkeypatch, capsys):
    label = {"purpose": "workshop-fault-injection"}
    fake, out, error = run(monkeypatch, capsys, ["remove", *BASE], Fake(namespace_labels=label))
    assert error is None and "kubectl delete" in fake.verbs() and "Deleted namespace workshop-load" in out
    assert [c for c in fake.calls if "delete" in c][0][3:6] == ["delete", "namespace", "workshop-load"]

    fake, out, error = run(monkeypatch, capsys, ["remove", *BASE], Fake(namespace_labels=label), answer="yes")
    assert error == "Cancelled" and "kubectl delete" not in fake.verbs()

    fake, out, error = run(monkeypatch, capsys, ["remove", *BASE], Fake(namespace_labels={"team": "other"}))
    assert "was not created by the load generator manifest" in error and "kubectl delete" not in fake.verbs()

    fake, out, error = run(monkeypatch, capsys, ["remove", *BASE], Fake(namespace_labels=None))
    assert error is None and "does not exist" in out and "kubectl delete" not in fake.verbs()


def test_loadgen_scripts_configmap_carries_mysql_client_and_hash_pinned_requirements():
    files = setup.loadgen_script_files()
    assert set(files) == {*setup.SCRIPTS, "dbops-mysql.py", "requirements-mysql.txt"}
    assert files["dbops-mysql.py"] == (ROOT / "scripts/dbops-mysql.py").read_text(encoding="utf-8")
    assert re.search(r"^PyMySQL==1\.2\.3 --hash=sha256:[0-9a-f]{64}$", files["requirements-mysql.txt"], re.M)


def test_mysql_loadgen_uses_python_slim_image_pinned_by_digest():
    stock = (ROOT / "workshop-scenarios/load-generator/load-generator.yaml").read_text(encoding="utf-8")
    images = re.findall(r"^\s+image:\s+(\S+)", stock, re.M)
    assert any(re.fullmatch(r"public\.ecr\.aws/docker/library/python:3\.12\.12-slim-bookworm@sha256:[0-9a-f]{64}", i) for i in images)
    assert "mysql:8" not in stock
