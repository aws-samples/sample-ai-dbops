#!/usr/bin/env bash
# Private CloudFront origin: load configuration, seed the wizard, start the BFF.
set -euo pipefail
umask 077
: "${AWS_REGION:?}"
: "${INSTALLER_CONFIG_PARAMETER:?}"
: "${INSTALLER_ORIGIN_SECRET_ARN:?}"

install -d -m 700 /etc/dbmon-console
python3 - <<'PY'
import boto3
import json
import os
import secrets
import sys
from botocore.config import Config
from pathlib import Path
sys.path.insert(0, "/opt/dbmon/console/lib")
import configgen
from edge_access import PublicEntry

session = boto3.Session(region_name=os.environ["AWS_REGION"])
config = Config(connect_timeout=5, read_timeout=15, retries={"max_attempts": 3})
data = json.loads(session.client("ssm", config=config).get_parameter(
    Name=os.environ["INSTALLER_CONFIG_PARAMETER"])["Parameter"]["Value"])
data["origin_secret"] = session.client("secretsmanager", config=config).get_secret_value(
    SecretId=os.environ["INSTALLER_ORIGIN_SECRET_ARN"])["SecretString"]
public_file = Path("/etc/dbmon-console/public.json")
public_file.write_text(json.dumps(data))
os.chmod(public_file, 0o600)
PublicEntry.load(public_file)
draft = Path("/opt/dbmon/.console/draft.json")
draft.parent.mkdir(mode=0o700, exist_ok=True)
if not draft.exists():
    content = configgen.default_draft()
    content.update(aws_account_id=data["account_id"], aws_region=data["region"])
    content["eks"].update(vpc_id=data["vpc_id"], subnet_ids=data["private_subnet_ids"])
    versions = session.client("eks", config=config).describe_cluster_versions(defaultOnly=True)["clusterVersions"]
    content["eks"]["version"] = next(v["clusterVersion"] for v in versions if v["defaultVersion"])
    draft.write_text(json.dumps(content))
    os.chmod(draft, 0o600)
token = Path("/etc/dbmon-console/token")
if not token.exists():
    token.write_text(secrets.token_urlsafe(24))
    os.chmod(token, 0o600)
PY
export CONSOLE_TOKEN_FILE=/etc/dbmon-console/token
export CONSOLE_PUBLIC_CONFIG=/etc/dbmon-console/public.json
exec /opt/dbmon/console/run.sh --port 8800
