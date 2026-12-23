#!/usr/bin/env python3
"""Install the idle scenario-07 load generator on an existing EKS cluster. Standard library only.

For integration tests of the lock-chain scenario (MY07 / PG07). Run from the repository root:

  plan    read-only. Shows the databases, master secrets and Kubernetes objects involved
  apply   creates namespace workshop-load, the script and scenario ConfigMaps, Secret workshop-loadgen-db
          and the load generator Deployments with no case selected (no load). In PostgreSQL the init container
          creates the role workshop_loadgen and the empty schema workshop_07 (no table, no rows)
  remove  deletes namespace workshop-load. The databases and their workshop_07 objects are not touched

After `apply`, start and stop the load with tools/loadgen.py (plan / start / inspect / stop).

Master passwords are read from Secrets Manager into this process only and handed to kubectl on stdin as a
Kubernetes Secret. They are never printed, written to a file or put on a command line.
"""
import argparse
import hashlib
import hmac
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "workshop-scenarios"
NS = "workshop-load"
LOADGEN_DB_OBJECT_NAME = "workshop-loadgen-db"   # Kubernetes Secret object name (not a credential)
SECRET = LOADGEN_DB_OBJECT_NAME
NS_LABEL = ("purpose", "workshop-fault-injection")
ROLLOUT_SECONDS = 480
ENGINES = {
    "mysql": {"label": "Aurora MySQL", "family": "aurora-mysql", "port": 3306, "deployment": "mysql-load-generator",
              "configmap": "scenario-sql-mysql", "keys": ("mysql-password",),
              "fill": lambda db: [("__MYSQL_REPLICAS__", "1", 1), ("__MYSQL_WRITER_ENDPOINT__", db["endpoint"], 1),
                                  ("__DB_MASTER_USERNAME__", db["username"], 1), ("__WORKSHOP_MYSQL_CASES__", "none", 1)]},
    "postgresql": {"label": "Aurora PostgreSQL", "family": "aurora-postgresql", "port": 5432,
                   "deployment": "postgresql-load-generator", "configmap": "scenario-sql-pg",
                   "keys": ("pg-password", "pg-loadgen-password"),
                   # the runtime container is idle (none); the admin init container prepares the schema of case 07 only
                   "fill": lambda db: [("__PG_REPLICAS__", "1", 1), ("__PG_WRITER_ENDPOINT__", db["endpoint"], 2),
                                       ("__DB_MASTER_USERNAME__", db["username"], 1), ("__WORKSHOP_PG_CASES__", "none", 1),
                                       ("__WORKSHOP_PG_INIT_CASES__", "07", 1)]},
}
SCRIPTS = ("loadgen-common.sh", "mysql-loadgen.sh", "pg-loadgen-init.sh", "pg-loadgen.sh")
MYSQL_CLIENT_FILES = ("dbops-mysql.py", "requirements-mysql.txt")   # from scripts/, not workshop-scenarios/


class Error(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Error(message)


def run(args, text=None):
    run_args = [args]  # the single positional argument: the caller's exec-form argv list (shell=False)
    done = subprocess.run(*run_args, input=text, text=True, capture_output=True, timeout=600)
    if done.returncode:
        # stderr of a failed command can quote its input (a Secret manifest). Never echo it.
        words = [word for word in args[1:] if not word.startswith("-")]
        if args[0] == "kubectl":
            words = [word for word in words if word not in (args[2], NS)]      # the context name and namespace are not the verb
        raise Error(f"{args[0]} {' '.join(words[:2])} failed (rc={done.returncode}). Check permissions, context and target state.")
    return done.stdout


def aws(a, *args):
    return json.loads(run(["aws", *args, "--region", a.region, "--output", "json"]) or "{}")


def kubectl(a, *args, text=None):
    return run(["kubectl", "--context", a.context, *args], text)


def loadgen_password(master_password, endpoint):
    """Password of the workshop_loadgen role: 48 lower-case hex characters, as pg-loadgen-init.sh requires.
    Derived from the master password so that installing again on the same database keeps the same value."""
    digest = hmac.new(master_password.encode(), f"workshop_loadgen@{endpoint}".encode(), hashlib.sha256)
    return digest.hexdigest()[:48]


def substitute(text, pairs):
    """Fill the placeholders of the stock manifest. A different count means the manifest changed: stop."""
    for key, value, count in pairs:
        require(text.count(key) == count, f"load-generator.yaml: {key} appears {text.count(key)} times, expected {count}")
        text = text.replace(key, value)
    left = sorted(set(re.findall(r"__[A-Z0-9_]+__", text)))
    require(not left, f"load-generator.yaml: unfilled placeholders {left[:3]}")
    return text


def cluster_facts(a):
    require(re.fullmatch(r"[0-9]{12}", a.account) is not None, "--account must be a 12-digit AWS account id")
    require(aws(a, "sts", "get-caller-identity")["Account"] == a.account, "The current AWS credentials belong to another account")
    cluster = aws(a, "eks", "describe-cluster", "--name", a.cluster)["cluster"]
    require(cluster["arn"].split(":")[4] == a.account and cluster["status"] == "ACTIVE", "EKS cluster account or status mismatch")
    conf = json.loads(kubectl(a, "config", "view", "--minify", "-o", "json"))
    require(len(conf["clusters"]) == 1 and conf["clusters"][0]["cluster"]["server"] == cluster["endpoint"],
            "The kubectl context points at another cluster. This tool does not change kubeconfig")
    require(not conf["clusters"][0]["cluster"].get("insecure-skip-tls-verify"), "Contexts that skip TLS verification are refused")
    return {"security_group": (cluster.get("resourcesVpcConfig") or {}).get("clusterSecurityGroupId")}


def database_facts(a, engine):
    spec, identifier = ENGINES[engine], getattr(a, engine + "_cluster")
    found = aws(a, "rds", "describe-db-clusters", "--db-cluster-identifier", identifier)["DBClusters"]
    require(len(found) == 1, f"{identifier}: not exactly one DB cluster")
    db = found[0]
    require(str(db.get("Engine", "")).startswith(spec["family"]), f"{identifier}: engine is {db.get('Engine')}, expected {spec['label']}")
    require(db.get("Port") == spec["port"], f"{identifier}: port {db.get('Port')}; the load generator uses {spec['port']} only")
    require(db.get("Status") == "available", f"{identifier}: status is {db.get('Status')}")
    endpoint, username = db.get("Endpoint"), db.get("MasterUsername")
    require(isinstance(endpoint, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]+", endpoint) is not None, f"{identifier}: no writer endpoint")
    require(isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{1,63}", username) is not None, f"{identifier}: unexpected master user name")
    secret = getattr(a, engine + "_secret") or (db.get("MasterUserSecret") or {}).get("SecretArn")
    require(secret, f"{identifier}: no RDS-managed master secret. Pass --{engine}-secret <Secrets Manager secret id>")
    return {"identifier": identifier, "endpoint": endpoint, "username": username, "secret": secret,
            "security_groups": [g["VpcSecurityGroupId"] for g in db.get("VpcSecurityGroups") or []]}


def missing_rules(a, facts):
    """(DB security group, port) pairs with no ingress rule that names the EKS cluster security group."""
    source, out = facts["cluster"]["security_group"], []
    for engine, db in facts["databases"].items():
        port = ENGINES[engine]["port"]
        for group in db["security_groups"]:
            rules = aws(a, "ec2", "describe-security-group-rules", "--filters", f"Name=group-id,Values={group}")["SecurityGroupRules"]
            allowed = any(not rule.get("IsEgress") and (rule.get("ReferencedGroupInfo") or {}).get("GroupId") == source
                          and (rule.get("IpProtocol") == "-1" or (rule.get("IpProtocol") == "tcp"
                               and rule.get("FromPort", 0) <= port <= rule.get("ToPort", 0))) for rule in rules)
            if not allowed and (group, port) not in out:
                out.append((group, port))
    return out


def gather(a):
    engines = [engine for engine in ENGINES if getattr(a, engine + "_cluster")]
    require(engines, "Name at least one database: --mysql-cluster and/or --postgresql-cluster")
    facts = {"cluster": cluster_facts(a), "databases": {engine: database_facts(a, engine) for engine in engines}}
    facts["missing_rules"] = missing_rules(a, facts) if facts["cluster"]["security_group"] else []
    return facts


def read_files(directory, names=None, pattern="07_*.sql"):
    files = {name: (SOURCE / directory / name).read_text(encoding="utf-8") for name in names} if names else {
        path.name: path.read_text(encoding="utf-8") for path in sorted((SOURCE / directory).glob(pattern))
        if not path.name.startswith(".")}      # not macOS ._* copies that tar/zip add
    require(files, f"workshop-scenarios/{directory}: no source files")
    return files


def loadgen_script_files():
    """Scripts of the load generator plus the MySQL client (dbops-mysql.py) and its hash-pinned requirements."""
    files = read_files("load-generator", SCRIPTS)
    for name in MYSQL_CLIENT_FILES:
        files[name] = (ROOT / "scripts" / name).read_text(encoding="utf-8")
    return files


def config_map(name, files):
    return {"apiVersion": "v1", "kind": "ConfigMap", "data": files,
            "metadata": {"name": name, "namespace": NS, "labels": dict([NS_LABEL])}}


def manifests(facts):
    """[(description, text for kubectl apply)] in apply order. No secret value is in here."""
    stock = (SOURCE / "load-generator" / "load-generator.yaml").read_text(encoding="utf-8").split("\n---\n")
    require(len(stock) == 3 and "kind: Namespace" in stock[0] and "name: mysql-load-generator" in stock[1]
            and "name: postgresql-load-generator" in stock[2], "load-generator.yaml: unexpected document layout")
    out = [("namespace " + NS, stock[0]),
           ("configmap loadgen-scripts", json.dumps(config_map("loadgen-scripts", loadgen_script_files())))]
    for engine in facts["databases"]:
        name = ENGINES[engine]["configmap"]
        out.append(("configmap " + name, json.dumps(config_map(name, read_files(engine)))))
    for engine, db in facts["databases"].items():
        spec = ENGINES[engine]
        out.append(("deployment " + spec["deployment"], substitute(stock[1 if engine == "mysql" else 2], spec["fill"](db))))
    return out


def master_password(a, db):
    value = aws(a, "secretsmanager", "get-secret-value", "--secret-id", db["secret"]).get("SecretString")
    try:
        password = json.loads(value).get("password")
    except (TypeError, ValueError, AttributeError):
        password = value
    require(isinstance(password, str) and password, f"{db['identifier']}: the master secret has no password value")
    return password


def ensure_secret(a, facts):
    wanted = [key for engine in facts["databases"] for key in ENGINES[engine]["keys"]]
    # Key names only: the values of an existing Secret are never read into this process.
    existing = kubectl(a, "-n", NS, "get", "secret", SECRET, "--ignore-not-found", "-o",
                       # r'': the template needs the two characters \n, not a line break inside its string literal
                       r'go-template={{range $key, $value := .data}}{{$key}}{{"\n"}}{{end}}')
    if existing.strip():
        missing = sorted(set(wanted) - set(existing.split()))
        require(not missing, f"Secret {SECRET} exists without {missing}. Delete it and apply again")
        return "kept the existing Secret"
    data = {}
    for engine, db in facts["databases"].items():
        password = master_password(a, db)
        data[ENGINES[engine]["keys"][0]] = password
        if engine == "postgresql":
            data["pg-loadgen-password"] = loadgen_password(password, db["endpoint"])
    kubectl(a, "-n", NS, "create", "-f", "-", text=json.dumps({
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque", "stringData": data,
        "metadata": {"name": SECRET, "namespace": NS, "labels": dict([NS_LABEL])}}))
    return f"created the Secret ({len(data)} keys)"


def describe(a, facts, objects):
    print(f"EKS cluster   {a.cluster} ({a.region}), context {a.context}")
    for engine, db in facts["databases"].items():
        print(f"{ENGINES[engine]['label']:<13} {db['identifier']}  writer {db['endpoint']}  master user {db['username']}")
        print(f"{'':<13} master secret {db['secret'].rsplit(':', 1)[-1]}")
    print("Objects       " + ", ".join(name for name, _ in objects) + f", secret {SECRET}")
    if "postgresql" in facts["databases"]:
        print("Database      PostgreSQL: the init container (as the master user) creates the role workshop_loadgen and "
              "the empty schema workshop_07. No table, no rows, no load")
    for group, port in facts["missing_rules"]:
        print(f"Network       {group} has no inbound rule from the EKS cluster security group on port {port}. "
              "Pods cannot connect unless another rule allows it. --authorize-network adds the rule")


def authorize(a, facts):
    source = facts["cluster"]["security_group"]
    for group, port in facts["missing_rules"]:
        permission = [{"IpProtocol": "tcp", "FromPort": port, "ToPort": port,
                       "UserIdGroupPairs": [{"GroupId": source, "Description": f"dbops integration load generator ({a.cluster})"}]}]
        aws(a, "ec2", "authorize-security-group-ingress", "--group-id", group, "--ip-permissions", json.dumps(permission))
        print(f"Network       added inbound {port} from {source} to {group}")


def plan(a):
    facts = gather(a)
    describe(a, facts, manifests(facts))
    print("Plan only. Nothing was created and no secret value was read.")


def apply(a):
    facts = gather(a)
    objects = manifests(facts)
    describe(a, facts, objects)
    if a.authorize_network:
        authorize(a, facts)
    (_, namespace), *rest = objects
    kubectl(a, "apply", "-f", "-", text=namespace)
    print("Secret        " + ensure_secret(a, facts))      # before the Deployments that mount it
    for name, text in rest:
        kubectl(a, "apply", "-f", "-", text=text)
        print("Applied       " + name)
    for engine in facts["databases"]:
        kubectl(a, "-n", NS, "rollout", "status", "deployment/" + ENGINES[engine]["deployment"], f"--timeout={ROLLOUT_SECONDS}s")
    print("The load generators are ready and idle (no case selected). Start scenario 07 with tools/loadgen.py plan / start.")
    if "postgresql" in facts["databases"]:
        print("PostgreSQL: the schema workshop_07 is ready and empty. The pod connects as workshop_loadgen, which may create "
              "tables in it (kubectl -n workshop-load exec deploy/postgresql-load-generator -c loadgen -- psql).")


def remove(a):
    cluster_facts(a)
    found = kubectl(a, "get", "namespace", NS, "--ignore-not-found", "-o", "json")
    if not found.strip():
        print(f"Namespace {NS} does not exist. Nothing to remove.")
        return
    labels = (json.loads(found).get("metadata") or {}).get("labels") or {}
    require(labels.get(NS_LABEL[0]) == NS_LABEL[1], f"Namespace {NS} was not created by the load generator manifest. Not deleting it")
    require(input(f"Type REMOVE-LOADGEN to delete namespace {NS} on {a.cluster}: ").strip() == "REMOVE-LOADGEN", "Cancelled")
    kubectl(a, "delete", "namespace", NS, "--wait=true", "--timeout=300s")
    print(f"Deleted namespace {NS}. Left in place: the PostgreSQL schema workshop_07 and role workshop_loadgen (drop them "
          "with the other workshop DB accounts), and only if apply ran with --authorize-network, the DB security group rules "
          "described 'dbops integration load generator' (remove those yourself). Without that flag this tool added no rules.")
    print(f"{NS} 네임스페이스를 지웠습니다. 남는 것: PostgreSQL 의 workshop_07 스키마와 workshop_loadgen 역할(DB에 만든 다른 "
          "실습 계정과 함께 지움). apply 에 --authorize-network 를 썼을 때만 그때 추가한 DB 보안 그룹 규칙(설명 "
          "'dbops integration load generator')도 남으니 직접 지우세요. 그 옵션을 쓰지 않았다면 이 도구가 추가한 규칙은 없습니다.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("plan", "apply", "remove"))
    for name in ("account", "region", "cluster", "context"):
        parser.add_argument("--" + name, required=True)
    for engine in ENGINES:
        parser.add_argument(f"--{engine}-cluster", default="", help=f"{ENGINES[engine]['label']} DB cluster identifier")
        parser.add_argument(f"--{engine}-secret", default="", help="Secrets Manager id of the master secret (default: the RDS-managed one)")
    parser.add_argument("--authorize-network", action="store_true",
                        help="apply only: add the missing inbound rule from the EKS cluster security group to the DB security groups")
    a = parser.parse_args(argv)
    {"plan": plan, "apply": apply, "remove": remove}[a.command](a)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Error, KeyError, ValueError, OSError, subprocess.TimeoutExpired) as error:
        print("ERROR: " + str(error), file=sys.stderr)
        sys.exit(2)
