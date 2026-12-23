#!/usr/bin/env python3
"""Configure a private unified-console host from its stack-owned SSM settings.

Run as root through UserData/SSM after installing the SHA256-verified bundle.
Never prints Cognito credentials, session cookies, or the CloudFront origin secret.
"""
import argparse
import functools
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import time

import boto3

STATE = Path("/var/lib/dbops-unified")
ROOT = Path(__file__).resolve().parents[2]
PYTHON = "/opt/dbops-runtime/bin/python"
METRICS_UNIT = Path("/etc/systemd/system/dbops-metrics-forward.service")
# The CloudFront address (*.cloudfront.net) or the stack's optional DomainName: lower-case DNS labels only,
# so the value cannot end the nginx directive it is written into.
PUBLIC_HOST = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(argv)


def run(*args):
    _run(args, check=True)


def private_file(path, content, owner=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    with open(temporary, "w", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        stream.write(content)
    os.chmod(temporary, 0o600)
    if owner:
        os.chown(temporary, owner.pw_uid, owner.pw_gid)
    os.replace(temporary, path)


def seed_installer(cfg, region, owner):
    """Prefill a fresh wizard from the host stack without overwriting user work."""
    if not cfg.get("vpc_id"):
        return
    subnets = cfg.get("private_subnet_ids")
    if (not isinstance(cfg["vpc_id"], str)
            or not re.fullmatch(r"vpc-(?:[0-9a-f]{8}|[0-9a-f]{17})", cfg["vpc_id"])
            or not isinstance(subnets, list) or len(subnets) < 2
            or any(not isinstance(value, str) or not re.fullmatch(
                r"subnet-(?:[0-9a-f]{8}|[0-9a-f]{17})", value) for value in subnets)
            or len(set(subnets)) != len(subnets)):
        raise ValueError("Invalid initial installer network")
    draft = STATE / "modules/installer/draft.json"
    if draft.exists() or draft.is_symlink():
        return
    spec = importlib.util.spec_from_file_location(
        "_unified_installer_configgen", ROOT / "installer/console/lib/configgen.py")
    configgen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(configgen)
    value = configgen.default_draft()
    value.update(aws_account_id=cfg["account_id"], aws_region=region)
    value["eks"].update(vpc_id=cfg["vpc_id"], subnet_ids=subnets)
    for folder in (STATE / "modules", draft.parent):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(folder, owner.pw_uid, owner.pw_gid)
    private_file(draft, json.dumps(value, indent=2), owner)


def local_snapshot(region, env_name, infra_prefix, parameter, owner):
    """Read only the fixed, owner-private snapshot restored by the root updater."""
    fd = os.open(STATE / "host.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024
                or info.st_mode & 0o077 or info.st_uid not in (0, owner.pw_uid)):
            raise ValueError("Invalid private host configuration snapshot")
        cfg = json.loads(stream.read(1024 * 1024 + 1))
    expected = {"region": region, "env_name": env_name, "infra_prefix": infra_prefix,
                "parameter": parameter}
    if not isinstance(cfg, dict) or any(cfg.get(key) != value for key, value in expected.items()):
        raise ValueError("Host configuration snapshot does not match this installation")
    return cfg


def configure(region, env_name, infra_prefix, *, use_local_config=False):
    session = boto3.Session(region_name=region)
    parameter = f"/{env_name}/console-web/config"
    owner = pwd.getpwnam("dbops")
    if use_local_config:
        cfg = local_snapshot(region, env_name, infra_prefix, parameter, owner)
    else:
        ssm = session.client("ssm")
        for attempt in range(120):
            try:
                cfg = json.loads(ssm.get_parameter(Name=parameter)["Parameter"]["Value"])
                break
            except ssm.exceptions.ParameterNotFound:
                time.sleep(10)
        else:
            raise RuntimeError("The stack's console configuration was not created within 20 minutes")
    identity = session.client("sts").get_caller_identity()
    if identity["Account"] != cfg["account_id"]:
        raise RuntimeError("Host account does not match the stack configuration")
    public_host = cfg["public_host"]
    if not isinstance(public_host, str) or not PUBLIC_HOST.fullmatch(public_host):
        raise ValueError("Invalid public host")
    secret = session.client("secretsmanager").get_secret_value(SecretId=cfg["origin_secret_arn"])["SecretString"]
    if not re.fullmatch(r"[A-Za-z0-9]{48}", secret):
        raise ValueError("Invalid origin secret")
    if not use_local_config:
        run(PYTHON, str(ROOT / "unified-console/host/install-mysql-client.py"), "--app", str(ROOT))
    # AI add-on packaging uses the zip command; unzip does not provide it.
    if shutil.which("zip") is None:
        run("dnf", "install", "-y", "zip")
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chown(STATE, owner.pw_uid, owner.pw_gid)
    seed_installer(cfg, region, owner)
    for target, link in (
        (STATE / "installer-generated", ROOT / "installer/.generated"),
        (STATE / "generated", ROOT / ".generated"),
    ):
        target.mkdir(mode=0o700, exist_ok=True)
        os.chown(target, owner.pw_uid, owner.pw_gid)
        if not link.exists():
            link.symlink_to(target, target_is_directory=True)
        elif not link.is_symlink() or link.resolve() != target:
            raise RuntimeError(f"Refusing to replace existing generated workspace: {link.name}")
    # Central rejects symlinks and writes several source/config files, so it gets a
    # durable, ordinary-file workspace independent of the application release:
    # STATE/central-source. The service assembles it at every start from this
    # release and the installation the wizard deployed (unified-console/
    # central_workspace.py, as the dbops user); a directory left by an earlier
    # release layout is moved aside there, never deleted.
    private_file(STATE / "host.json", json.dumps({
        **cfg, "region": region, "env_name": env_name, "infra_prefix": infra_prefix,
        "parameter": parameter,
    }), owner)
    # Source connection arguments are stack-managed. Editable central management
    # files live separately in central-source and are preserved.
    private_file(STATE / "central-options.json", json.dumps(cfg.get("central_options", [])), owner)
    # The source was selected by the deployment configuration. It is an actual
    # kubectl forward to the named Service, never an arbitrary proxy URL.
    metrics = cfg.get("metrics_source")
    if metrics:
        cluster = session.client("eks").describe_cluster(name=metrics["cluster"])["cluster"]
        port = metrics["local_port"]
        if (not isinstance(port, int) or not 1024 <= port <= 65535
                or not isinstance(metrics["service_port"], int) or not 1 <= metrics["service_port"] <= 65535
                or any(not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", metrics[k])
                       for k in ("namespace", "service"))):
            raise ValueError("Invalid metrics service configuration")
        private_file(STATE / "kubeconfig", json.dumps({
            "apiVersion": "v1", "kind": "Config", "current-context": "metrics",
            "clusters": [{"name": "metrics", "cluster": {
                "server": cluster["endpoint"], "certificate-authority-data": cluster["certificateAuthority"]["data"]}}],
            "contexts": [{"name": "metrics", "context": {"cluster": "metrics", "user": "host-role"}}],
            "users": [{"name": "host-role", "user": {"exec": {
                "apiVersion": "client.authentication.k8s.io/v1beta1", "command": "aws",
                "args": ["--region", region, "eks", "get-token", "--cluster-name", cluster["name"]],
            }}}],
        }), owner)
        private_file(METRICS_UNIT, f"""[Unit]
Description=Read-only selected EKS Prometheus service connection
After=network-online.target
Wants=network-online.target

[Service]
User=dbops
Group=dbops
Environment=HOME={STATE}
Environment=AWS_REGION={region}
Environment=PATH=/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/local/bin/kubectl --kubeconfig={STATE}/kubeconfig --namespace={metrics['namespace']} port-forward --address=127.0.0.1 service/{metrics['service']} {port}:{metrics['service_port']}
Restart=always
RestartSec=5
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
""")
    private_file("/etc/nginx/conf.d/unified-console.conf", f"""
server {{
    listen 8800 default_server;
    server_name _;
    access_log off;
    client_max_body_size 2m;
    location = /_host_health {{
        proxy_set_header Host {public_host};
        proxy_pass http://127.0.0.1:8790/auth/signed-out;
        proxy_connect_timeout 2s;
        proxy_read_timeout 3s;
    }}
    location / {{
        if ($http_x_dbops_origin != "{secret}") {{ return 403; }}
        # REST private integrations may prepend the deployed stage.
        rewrite ^/console$ / break;
        rewrite ^/console/(.*)$ /$1 break;
        proxy_http_version 1.1;
        proxy_set_header Host {public_host};
        proxy_set_header X-DBOps-Origin "";
        # API Gateway passes CloudFront's API key (the same origin secret) through; never to the application.
        proxy_set_header X-Api-Key "";
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_cache off;
        proxy_read_timeout 1800s;
        proxy_send_timeout 1800s;
        proxy_pass http://127.0.0.1:8790;
    }}
}}
""")
    private_file("/etc/systemd/system/dbops-unified.service", f"""[Unit]
Description=Unified AI, central management and installation console
After=network-online.target
Wants=network-online.target

[Service]
User=dbops
Group=dbops
SupplementaryGroups=docker
Environment=HOME={STATE}
Environment=PATH=/opt/dbops-runtime/bin:/usr/local/bin:/usr/bin:/bin
WorkingDirectory={ROOT}
ExecStart={PYTHON} -u {ROOT}/unified-console/host/runtime-start.py
Restart=always
RestartSec=5
KillMode=mixed
TimeoutStopSec=60
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
""")
    # Installer scripts intentionally create rendered manifests within their
    # application tree; each code bundle is privately owned by this host user.
    shutil.chown(ROOT, user="dbops", group="dbops")
    run("chown", "-R", "dbops:dbops", str(ROOT))
    run("systemctl", "daemon-reload")
    run("nginx", "-t")
    if metrics:
        run("systemctl", "enable", "dbops-metrics-forward")
        run("systemctl", "restart", "dbops-metrics-forward")
    elif METRICS_UNIT.exists():
        # A failed release may have enabled a new source. Restoring a snapshot
        # without that source must also stop the process using its old arguments.
        run("systemctl", "disable", "--now", "dbops-metrics-forward")
    run("systemctl", "enable", "nginx", "docker", "dbops-unified")
    run("systemctl", "restart", "nginx", "docker", "dbops-unified")
    print("Unified console services configured; inspect /_host_health and systemd status.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--env-name", required=True)
    parser.add_argument("--infra-prefix", required=True)
    parser.add_argument("--use-local-config", action="store_true",
                        help="Restore from the private /var/lib/dbops-unified/host.json snapshot without reading new SSM settings")
    args = parser.parse_args()
    configure(args.region, args.env_name, args.infra_prefix, use_local_config=args.use_local_config)
