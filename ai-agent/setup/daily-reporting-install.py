#!/usr/bin/env python3
"""Offline helper for installer/deploy.sh deploy_daily_reporting (no AWS or cluster call).

  policy   render daily/reporting-iam-policy.json for one installation and print compact JSON
  binding  write the binding file the central console reads (0600, atomic replace)
  disable  rewrite an existing binding of the same installation with enabled:false

Secret scope (same rule in the policy and the binding): names under db-monitoring/, plus every
databases[*][*].password_secret_arn and auth_token_secret_arn (ElastiCache AUTH token) of the installer
config.yaml that is in the same account and region. Other ARNs are left out and counted on stderr.
"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from daily import reporting_config as rc  # noqa: E402

SCHEMA = "dbops.daily-reporting.binding/v1"
BINDING_FILENAME = "daily-reporting-binding.json"
PREFIX = "daily-reporting"
SECRET_NAME_PREFIXES = ("db-monitoring/",)
DEPLOYMENT = "ai-daily-reporting"
CONFIGMAP = "ai-daily-reporting-config"
NAMESPACE = "db-monitoring"
IDENTITY = ("project", "account_id", "region", "cluster")
TEMPLATE = ROOT / "daily" / "reporting-iam-policy.json"
POLICY_CHAR_LIMIT = 6144

PROJECT_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?")
ACCOUNT_RE = re.compile(r"\d{12}")
REGION_RE = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d{1,2}")
CLUSTER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
DIGEST_RE = re.compile(r"[0-9a-f]{64}")
SECRET_ARN_RE = re.compile(r"arn:aws:secretsmanager:([a-z0-9-]+):(\d{12}):secret:([A-Za-z0-9/_+=.@-]{1,512})")
SECRET_SUFFIX_RE = re.compile(r".+-[A-Za-z0-9]{6}")
TABLE_RE = re.compile(r"[A-Za-z0-9_.-]{3,255}")
WRITTEN_AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
FORBIDDEN_ACTIONS = (
    "sns:subscribe", "sns:unsubscribe", "sns:createtopic", "sns:deletetopic", "sns:settopicattributes",
    "iam:", "rds:", "bedrock", "s3:putbucket", "s3:deletebucket", "kms:create", "kms:put", "kms:schedule",
    "kms:disable", "kms:delete", "secretsmanager:put", "secretsmanager:update", "secretsmanager:rotate",
    "secretsmanager:list", "secretsmanager:delete",
)
DROP = object()


class InstallError(ValueError):
    pass


def _check(value, pattern, what):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise InstallError(f"{what} has an invalid format")
    return value


def names(project, account, region, cluster):
    _check(project, PROJECT_RE, "project")
    _check(account, ACCOUNT_RE, "account")
    _check(region, REGION_RE, "region")
    _check(cluster, CLUSTER_RE, "cluster")
    out = {
        "bucket": f"{project}-daily-{account}-{region}",
        "topic_name": f"{project}-daily-report",
        "topic_name_prefix": f"{project}-daily-",
        "role_name": f"{project}-{cluster}-daily-reporting-role",
        "policy_name": f"{project}-{cluster}-daily-reporting-policy",
        "kms_alias": f"alias/{project}-daily-reporting",
    }
    if not rc.BUCKET_RE.fullmatch(out["bucket"]):
        raise InstallError(f"bucket name {out['bucket']} is longer than 63 characters; "
                           "shorten project_name to use daily reporting")
    if len(out["role_name"]) > 64:
        raise InstallError(f"IAM role name {out['role_name']} is longer than 64 characters; "
                           "shorten project_name or eks.cluster_name to use daily reporting")
    out["topic_arn"] = f"arn:aws:sns:{region}:{account}:{out['topic_name']}"
    out["role_arn"] = f"arn:aws:iam::{account}:role/{out['role_name']}"
    # the central console accepts only a digest from this account and region's <project>/daily-reporting repository
    out["image_prefix"] = f"{account}.dkr.ecr.{region}.amazonaws.com/{project}/daily-reporting@sha256:"
    return out


def load_installer_config(path):
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise InstallError(f"installer config could not be read: {type(exc).__name__}") from None
    if not isinstance(data, dict):
        raise InstallError("installer config must be a mapping")
    return data


def _database_entries(config):
    databases = config.get("databases") or {}
    if not isinstance(databases, dict):
        raise InstallError("databases must be a mapping")
    for kind, entries in databases.items():
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                yield kind, entry


SECRET_FIELDS = ("password_secret_arn", "auth_token_secret_arn")


def secret_arns(config, account, region):
    """Return (same account/region SECRET_FIELDS values, count left out)."""
    kept, skipped = set(), 0
    for _kind, entry in _database_entries(config):
        for field in SECRET_FIELDS:
            arn = entry.get(field)
            if not isinstance(arn, str) or not arn.strip():
                continue
            match = SECRET_ARN_RE.fullmatch(arn.strip())
            if match and match.group(1) == region and match.group(2) == account:
                kept.add(arn.strip())
            else:
                skipped += 1
    return sorted(kept), skipped


def _secret_resources(arns, account, region):
    resources = [f"arn:aws:secretsmanager:{region}:{account}:secret:{prefix}*" for prefix in SECRET_NAME_PREFIXES]
    for arn in arns:
        name = SECRET_ARN_RE.fullmatch(arn).group(3)
        if name.startswith(SECRET_NAME_PREFIXES):
            continue
        resources.append(arn)
        if not SECRET_SUFFIX_RE.fullmatch(name):
            # A partial ARN (name only) is matched against the full ARN of the request.
            resources.append(arn + "-??????")
    return resources


def _dynamodb_tables(config, account, region):
    tables = []
    for kind, entry in _database_entries(config):
        if kind != "dynamodb":
            continue
        name = entry.get("table_name")
        if name == "*":
            return [f"arn:aws:dynamodb:{region}:{account}:table/*"]
        tables.append(f"arn:aws:dynamodb:{region}:{account}:table/{_check(name, TABLE_RE, 'dynamodb table_name')}")
    return sorted(set(tables))


def _walk(node, tokens):
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key.startswith("_"):
                continue
            rendered = _walk(value, tokens)
            if rendered is DROP:
                return DROP
            out[key] = rendered
        return out
    if isinstance(node, list):
        flat = []
        for item in node:
            rendered = _walk(item, tokens)
            if rendered is DROP:
                continue
            flat.extend(rendered) if isinstance(rendered, list) else flat.append(rendered)
        return flat
    if isinstance(node, str) and node.startswith("RENDER_"):
        if node not in tokens:
            raise InstallError(f"unknown policy token {node}")
        return tokens[node]
    return node


def render_policy(project, account, region, cluster, bucket, kms_key_arn, config, template=TEMPLATE):
    n = names(project, account, region, cluster)
    if bucket != n["bucket"]:
        raise InstallError("bucket does not match the installation naming rule")
    if not re.fullmatch(rf"arn:aws:kms:{re.escape(region)}:{account}:key/[0-9a-f-]{{36}}", kms_key_arn or ""):
        raise InstallError("kms key must be a key ARN of the same account and region")
    arns, _skipped = secret_arns(config, account, region)
    kinds = {kind for kind, _entry in _database_entries(config)}
    tables = _dynamodb_tables(config, account, region)
    tokens = {
        "RENDER_SNAPSHOT_OBJECTS_ARN": f"arn:aws:s3:::{bucket}/{PREFIX}/*",
        "RENDER_SNAPSHOT_BUCKET_ARN": f"arn:aws:s3:::{bucket}",
        "RENDER_SNAPSHOT_PREFIX_PATTERN": f"{PREFIX}/*",
        "RENDER_SNAPSHOT_KMS_KEY_ARN": kms_key_arn,
        "RENDER_KMS_VIA_S3": f"s3.{region}.amazonaws.com",
        "RENDER_REPORT_TOPICS_ARN": f"arn:aws:sns:{region}:{account}:{n['topic_name_prefix']}*",
        "RENDER_KMS_VIA_SNS": f"sns.{region}.amazonaws.com",
        "RENDER_ACCOUNT_ID": account,
        "RENDER_DB_SECRET_ARNS": _secret_resources(arns, account, region),
        "RENDER_ELASTICACHE_RESOURCE": "*" if "elasticache_redis" in kinds else DROP,
        "RENDER_DYNAMODB_ACCOUNT_RESOURCE": "*" if tables else DROP,
        "RENDER_DYNAMODB_TABLE_ARNS": tables or DROP,
    }
    policy = json.loads(Path(template).read_text(encoding="utf-8"))
    statements = []
    for statement in policy["Statement"]:
        rendered = _walk(statement, tokens)
        if rendered is DROP:
            continue
        if isinstance(rendered.get("Resource"), list) and not rendered["Resource"]:
            continue
        statements.append(rendered)
    rendered_policy = {"Version": policy["Version"], "Statement": statements}
    for statement in statements:
        actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        for action in actions:
            low = action.lower()
            if low == "*" or low.endswith(":*") or low.startswith(FORBIDDEN_ACTIONS):
                raise InstallError(f"action {action} is not allowed for the daily reporting role")
    text = json.dumps(rendered_policy, separators=(",", ":"))
    if "RENDER_" in text:
        raise InstallError("a policy token was left unrendered")
    if len(text) > POLICY_CHAR_LIMIT:
        raise InstallError(f"rendered policy is {len(text)} characters, above the IAM limit of {POLICY_CHAR_LIMIT}; "
                           "too many individual secret ARN values outside db-monitoring/")
    return rendered_policy


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def check_binding(binding):
    """Validate a binding document against the contract; return it unchanged."""
    expected_keys = {"schema", "project", "region", "account_id", "cluster", "namespace", "enabled", "image",
                     "role_arn", "storage", "default_topic_arn", "topic_name_prefix", "secret_name_prefixes",
                     "secret_arns", "deployment", "configmap", "written_at"}
    if not isinstance(binding, dict) or set(binding) != expected_keys:
        raise InstallError("binding keys do not match the contract")
    if binding["schema"] != SCHEMA or not isinstance(binding["enabled"], bool):
        raise InstallError("binding schema or enabled flag is invalid")
    n = names(binding["project"], binding["account_id"], binding["region"], binding["cluster"])
    if binding["namespace"] != NAMESPACE:
        raise InstallError(f"binding namespace must be {NAMESPACE}; the central console publishes collector "
                           "settings there only")
    image = binding["image"]
    if not isinstance(image, str) or not image.startswith(n["image_prefix"]) \
            or not DIGEST_RE.fullmatch(image[len(n["image_prefix"]):]):
        raise InstallError(f"image must be {n['image_prefix']}<64 hex> (this account and region's "
                           "<project>/daily-reporting ECR repository); the central console rejects other images")
    if binding["role_arn"] != n["role_arn"] or binding["default_topic_arn"] != n["topic_arn"] \
            or binding["topic_name_prefix"] != n["topic_name_prefix"]:
        raise InstallError("binding role or topic does not match the installation naming rule")
    storage = binding["storage"]
    if not isinstance(storage, dict) or set(storage) != {"bucket", "prefix", "kms_key_arn"} \
            or storage["bucket"] != n["bucket"] or storage["prefix"] != PREFIX:
        raise InstallError("binding storage does not match the installation naming rule")
    document = rc.default_document()
    document["storage"].update(storage)
    rc.validate(document)
    if not re.fullmatch(rf"arn:aws:kms:{re.escape(binding['region'])}:{binding['account_id']}:key/[0-9a-f-]{{36}}",
                        storage["kms_key_arn"]):
        raise InstallError("binding kms key must be a key ARN of the same account and region")
    if binding["secret_name_prefixes"] != list(SECRET_NAME_PREFIXES):
        raise InstallError("binding secret_name_prefixes must be the product rule")
    arns = binding["secret_arns"]
    # Element types first: sorted(set(...)) raises TypeError on a hand-edited list holding objects or numbers.
    if not isinstance(arns, list) or not all(isinstance(arn, str) for arn in arns) or arns != sorted(set(arns)):
        raise InstallError("binding secret_arns must be a sorted list of strings without duplicates")
    for arn in arns:
        match = SECRET_ARN_RE.fullmatch(arn)
        if not match or match.group(1) != binding["region"] or match.group(2) != binding["account_id"]:
            raise InstallError("binding secret_arns must be same account and region secret ARNs")
    if binding["deployment"] != DEPLOYMENT or binding["configmap"] != CONFIGMAP:
        raise InstallError("binding deployment or configmap name is invalid")
    if not isinstance(binding["written_at"], str) or not WRITTEN_AT_RE.fullmatch(binding["written_at"]):
        raise InstallError("binding written_at must be YYYY-MM-DDTHH:MM:SSZ")
    return binding


def build_binding(project, account, region, cluster, namespace, enabled, image, kms_key_arn, config):
    n = names(project, account, region, cluster)
    arns, _skipped = secret_arns(config, account, region)
    return check_binding({
        "schema": SCHEMA, "project": project, "region": region, "account_id": account, "cluster": cluster,
        "namespace": namespace, "enabled": enabled, "image": image, "role_arn": n["role_arn"],
        "storage": {"bucket": n["bucket"], "prefix": PREFIX, "kms_key_arn": kms_key_arn},
        "default_topic_arn": n["topic_arn"], "topic_name_prefix": n["topic_name_prefix"],
        "secret_name_prefixes": list(SECRET_NAME_PREFIXES), "secret_arns": arns,
        "deployment": DEPLOYMENT, "configmap": CONFIGMAP, "written_at": _now(),
    })


def write_binding(path, binding):
    path = Path(path)
    check_binding(binding)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, partial = tempfile.mkstemp(dir=str(path.parent), prefix=".daily-reporting-binding.", suffix=".tmp")
    try:
        os.chmod(partial, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(binding, indent=2, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(partial, path)
    except BaseException:
        try:
            os.unlink(partial)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)
    return path


def disable_binding(path, project, account, region, cluster):
    """Rewrite this installation's binding with enabled:false.

    Only a binding that passes the current contract is rewritten, so the helper never writes a file the central
    console refuses. One of this installation that fails it (for example an image written before the
    <project>/daily-reporting ECR rule) is left unchanged with the instruction to delete it: the central console
    already refuses that file, so nothing is published from it. Another installation's binding is never touched.
    """
    path = Path(path)
    if not path.is_file():
        return None
    stale = (f"existing binding {path} was left unchanged: it fails the binding contract the central console also "
             "enforces, so nothing is published from it. Delete it and deploy again (an enabled deploy writes a new "
             "one). Reason: ")
    try:
        binding = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError(stale + f"unreadable ({type(exc).__name__})") from None
    if isinstance(binding, dict) and all(isinstance(binding.get(key), str) for key in IDENTITY) \
            and tuple(binding[key] for key in IDENTITY) != (project, account, region, cluster):
        raise InstallError("existing binding belongs to another installation; it was left unchanged")
    try:
        check_binding(binding)
    except (InstallError, ValueError) as exc:
        raise InstallError(stale + str(exc)) from None
    binding = dict(binding, enabled=False, written_at=_now())
    return write_binding(path, binding)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("policy", "binding", "disable"):
        p = sub.add_parser(name)
        p.add_argument("--project", required=True)
        p.add_argument("--account", required=True)
        p.add_argument("--region", required=True)
        p.add_argument("--cluster", required=True)
        if name != "disable":
            p.add_argument("--config", required=True, help="installer config.yaml")
            p.add_argument("--kms-key-arn", required=True)
        if name == "policy":
            p.add_argument("--bucket", required=True)
        if name in ("binding", "disable"):
            p.add_argument("--out", required=True)
        if name == "binding":
            p.add_argument("--namespace", required=True)
            p.add_argument("--image", required=True)
            p.add_argument("--enabled", choices=("true", "false"), required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "policy":
            config = load_installer_config(args.config)
            policy = render_policy(args.project, args.account, args.region, args.cluster, args.bucket,
                                   args.kms_key_arn, config)
            _arns, skipped = secret_arns(config, args.account, args.region)
            if skipped:
                print(f"note: {skipped} secret ARN value(s) outside {args.account}/{args.region} "
                      "were left out of the daily reporting policy", file=sys.stderr)
            print(json.dumps(policy, separators=(",", ":")))
        elif args.command == "binding":
            config = load_installer_config(args.config)
            binding = build_binding(args.project, args.account, args.region, args.cluster, args.namespace,
                                    args.enabled == "true", args.image, args.kms_key_arn, config)
            print(write_binding(args.out, binding))
        else:
            written = disable_binding(args.out, args.project, args.account, args.region, args.cluster)
            print(written or "no binding")
    except (InstallError, ValueError) as exc:
        print("daily reporting install refused: " + str(exc)[:600], file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
