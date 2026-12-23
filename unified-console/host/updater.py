#!/usr/bin/env python3
"""Apply the stack's verified code release through SSM as root.

The host instance role supplies AWS credentials. Configuration, module state and
central managed source remain in /var/lib/dbops-unified. No secret values or
subprocess output are printed. Failed activation attempts restore the previous
application and report failure even when rollback succeeds.
"""
from __future__ import annotations

import argparse
import fcntl
import functools
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

import boto3
from botocore.config import Config

BASE = Path("/opt/dbops-unified")
STATE = Path("/var/lib/dbops-unified")
MYSQL_CLIENT = Path("/usr/local/bin/dbops-mysql")
PYTHON = "/opt/dbops-runtime/bin/python"
MANIFEST = "UNIFIED_MANIFEST.json"
MAX_ARCHIVE = 100 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
MAX_FILE = 32 * 1024 * 1024
MAX_FILES = 5000
REQUIRED = {
    "unified-console/run.py", "unified-console/requirements.txt",
    "unified-console/host/prepare.py", "unified-console/host/runtime-start.py",
    "unified-console/host/updater.py", "unified-console/host/install-mysql-client.py",
    "scripts/dbops-mysql.py", "scripts/requirements-mysql.txt", "ai-agent/console/server.py",
    "ai-agent/console/web/dist/index.html", "central-console/console.py",
    "installer/console/server.py", "installer/deploy.sh",
}


class UpdateError(RuntimeError):
    """A safe, non-secret message suitable for SSM command output."""


def atomic_bytes(path, data):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".update-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def regular_bytes(path, limit=1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise UpdateError("Expected a bounded regular configuration file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise UpdateError("Configuration file exceeds the size limit")
    return data


SERVICES = "ai-agent/workflow/app_services.json"


def operator_services(app):
    """The application service list an operator filled in (AI service investigation targets), else None.

    A release ships this list empty. Putting the default back over a filled list turns service
    investigation off and stops the next workflow rebuild (application branch without services),
    so a filled list is carried into the new release like the generated installer config.
    """
    try:
        data = regular_bytes(app / SERVICES, 256 * 1024)
        value = json.loads(data)
    except (OSError, ValueError, UpdateError):
        return None
    if isinstance(value, dict) and isinstance(value.get("services"), list) and value["services"]:
        return data
    return None


def safe_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_@+.,/-]{1,400}", name):
        return False
    path = PurePosixPath(name)
    return (not path.is_absolute() and str(path) == name
            and all(not part.startswith(".") for part in path.parts)
            and name not in {"config.yaml", "management.yaml", "installer/config.yaml"})


def safe_extract(archive_file, destination):
    """Extract only validated regular files into a new, private staging folder."""
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise UpdateError("Staging directory already exists; inspect the previous update")
    destination.mkdir(mode=0o700)
    records, manifest, total = {}, None, 0
    try:
        with tarfile.open(archive_file, "r|gz") as archive:
            for member in archive:
                if (not member.isfile() or not safe_name(member.name)
                        or member.name in records or member.mode not in (0o644, 0o755)
                        or member.size < 0 or member.size > MAX_FILE):
                    raise UpdateError("Archive contains an unsafe or duplicate entry")
                total += member.size
                if len(records) >= MAX_FILES or total > MAX_EXPANDED:
                    raise UpdateError("Archive exceeds the expanded size or file count limit")
                source = archive.extractfile(member)
                data = source.read(member.size + 1)
                if len(data) != member.size:
                    raise UpdateError("Archive entry length is invalid")
                target = destination / member.name
                target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                with target.open("xb") as output:
                    output.write(data)
                target.chmod(member.mode)
                records[member.name] = {
                    "path": member.name, "size": len(data), "mode": f"{member.mode:04o}",
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
                if member.name == MANIFEST:
                    if len(data) > 1024 * 1024:
                        raise UpdateError("Archive manifest is too large")
                    manifest = json.loads(data)
        if (not isinstance(manifest, dict) or manifest.get("format") != "dbops-unified-console/v1"
                or manifest.get("entrypoint") != "unified-console/run.py"
                or manifest.get("python_requirements") != "unified-console/requirements.txt"
                or not isinstance(manifest.get("files"), list)):
            raise UpdateError("Archive manifest format is invalid")
        actual = {name: entry for name, entry in records.items() if name != MANIFEST}
        declared = {}
        for entry in manifest["files"]:
            if (not isinstance(entry, dict) or not safe_name(entry.get("path"))
                    or entry["path"] in declared or set(entry) != {"path", "size", "mode", "sha256"}):
                raise UpdateError("Archive manifest contains an invalid or duplicate entry")
            declared[entry["path"]] = entry
        if actual != declared or not REQUIRED.issubset(actual):
            raise UpdateError("Archive files do not match the required manifest")
        return manifest
    except Exception:
        shutil.rmtree(destination)
        raise


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(argv)


def command(*args, timeout=300):
    try:
        _run(args, check=True, timeout=timeout,
             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (subprocess.SubprocessError, OSError):
        raise UpdateError("Host service command failed; inspect its local service logs") from None


def mysql_client_snapshot():
    if MYSQL_CLIENT.is_symlink():
        raise UpdateError("Expected a regular MySQL client executable")
    try:
        content = regular_bytes(MYSQL_CLIENT)
    except FileNotFoundError:
        return None
    return content, stat.S_IMODE(MYSQL_CLIENT.stat().st_mode)


def restore_mysql_client(snapshot):
    if snapshot is None:
        if MYSQL_CLIENT.is_symlink() or (MYSQL_CLIENT.exists() and not MYSQL_CLIENT.is_file()):
            raise UpdateError("MySQL client rollback target is unsafe")
        MYSQL_CLIENT.unlink(missing_ok=True)
        return
    content, mode = snapshot
    fd, temporary = tempfile.mkstemp(prefix=".dbops-mysql-restore-", dir=MYSQL_CLIENT.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, MYSQL_CLIENT)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def prepare(app, local, *, use_local_config=False):
    command(PYTHON, str(app / "unified-console/host/prepare.py"),
            "--region", local["region"], "--env-name", local["env_name"],
            "--infra-prefix", local["infra_prefix"],
            *(["--use-local-config"] if use_local_config else []))


def restore_configuration(app, local, original_host, original_owner):
    # Restore before prepare/restart: the failed release's SSM settings must not
    # be fetched again, and the running process must see the same saved config.
    atomic_bytes(STATE / "host.json", original_host)
    os.chown(STATE / "host.json", original_owner.st_uid, original_owner.st_gid)
    prepare(app, local, use_local_config=True)
    healthy()


def healthy(timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        connection = http.client.HTTPConnection("127.0.0.1", 8800, timeout=3)
        try:
            connection.request("GET", "/_host_health")
            response = connection.getresponse()
            response.read(16384)
            if response.status == 200:
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(1)
    raise UpdateError("Updated host did not become healthy")


def trusted_release(session, local):
    identity = session.client("sts").get_caller_identity()
    account, env_name = local["account_id"], local["env_name"]
    if (not re.fullmatch(r"[0-9]{12}", account)
            or not re.fullmatch(r"[a-z0-9-]{1,24}", env_name)
            or identity.get("Account") != account
            or not re.fullmatch(r"arn:aws:sts::" + account + r":assumed-role/"
                                + re.escape(env_name) + r"-console-web/[^/]+", identity.get("Arn", ""))):
        raise UpdateError("Account or console host instance role does not match")
    expected_parameter = f"/{env_name}/console-web/config"
    if local.get("parameter") != expected_parameter:
        raise UpdateError("Host configuration parameter does not match")
    cfg = json.loads(session.client("ssm").get_parameter(Name=expected_parameter)["Parameter"]["Value"])
    digest = cfg.get("code_sha256", "")
    if (cfg.get("account_id") != account or cfg.get("code_bucket") != local.get("code_bucket")
            or not isinstance(cfg.get("code_bucket"), str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", cfg["code_bucket"])
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or cfg.get("code_key") != f"unified-console/{digest}.tgz"):
        raise UpdateError("Release account, bucket, key or checksum does not match")
    return cfg


def download(session, cfg, archive):
    """Bound the download and verify its bytes before parsing the archive."""
    s3 = session.client("s3", config=Config(
        connect_timeout=5, read_timeout=60, retries={"total_max_attempts": 3, "mode": "standard"}))
    info = s3.head_object(Bucket=cfg["code_bucket"], Key=cfg["code_key"],
                          ExpectedBucketOwner=cfg["account_id"])
    if not 0 < info["ContentLength"] <= MAX_ARCHIVE:
        raise UpdateError("Release archive size is invalid")
    s3.download_file(cfg["code_bucket"], cfg["code_key"], str(archive),
                     ExtraArgs={"ExpectedBucketOwner": cfg["account_id"]})
    data = regular_bytes(archive, MAX_ARCHIVE)
    if len(data) != info["ContentLength"] or hashlib.sha256(data).hexdigest() != cfg["code_sha256"]:
        raise UpdateError("Release archive checksum does not match")


def update():
    if os.geteuid() != 0:
        raise UpdateError("Run this updater as root through SSM")
    app, next_app, previous = BASE / "app", BASE / "next", BASE / "previous"
    if not app.is_dir() or app.is_symlink() or BASE.is_symlink() or STATE.is_symlink():
        raise UpdateError("Expected regular application and state directories")
    lock_fd = os.open(STATE / "update.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("Another host update is in progress") from None
        original_host = regular_bytes(STATE / "host.json")
        original_owner = (STATE / "host.json").stat()
        local = json.loads(original_host)
        session = boto3.Session(region_name=local["region"])
        cfg = trusted_release(session, local)
        if cfg["code_sha256"] == local.get("code_sha256"):
            if any(local.get(key) != value for key, value in cfg.items()):
                old_mysql_client = mysql_client_snapshot()
                try:
                    prepare(app, local)
                    healthy()
                except Exception as failure:
                    try:
                        restore_mysql_client(old_mysql_client)
                        restore_configuration(app, local, original_host, original_owner)
                    except Exception:
                        raise UpdateError("Configuration activation and rollback failed; inspect local service logs") from failure
                    raise UpdateError("Configuration activation failed; the previous configuration was restored") from failure
                return {"status": "reconfigured", "sha256": cfg["code_sha256"]}
            healthy()
            return {"status": "unchanged", "sha256": cfg["code_sha256"]}
        with tempfile.TemporaryDirectory(prefix=".release-", dir=BASE) as temporary:
            archive = Path(temporary) / "release.tgz"
            download(session, cfg, archive)
            safe_extract(archive, next_app)
        switched = False
        try:
            old_mysql_client = mysql_client_snapshot()
            command("systemctl", "stop", "dbops-unified", timeout=75)
            # Snapshot generated config only after all installer jobs have stopped.
            config = app / "installer/config.yaml"
            if config.exists() or config.is_symlink():
                atomic_bytes(next_app / "installer/config.yaml", regular_bytes(config))
            services = operator_services(app)
            if services is not None and (next_app / SERVICES).parent.is_dir():
                atomic_bytes(next_app / SERVICES, services)
            if previous.exists() or previous.is_symlink():
                if not previous.is_dir() or previous.is_symlink():
                    raise UpdateError("Previous application directory is unsafe")
                previous.rename(BASE / f"previous-{time.time_ns()}")
            app.rename(previous)
            try:
                next_app.rename(app)
            except Exception:
                previous.rename(app)
                raise
            switched = True
            prepare(app, local)
            healthy()
        except Exception as failure:
            recovered = False
            try:
                command("systemctl", "stop", "dbops-unified", timeout=75)
                if switched:
                    app.rename(BASE / f"failed-{time.time_ns()}")
                    previous.rename(app)
                    restore_mysql_client(old_mysql_client)
                restore_configuration(app, local, original_host, original_owner)
                recovered = True
            except Exception:
                pass
            finally:
                if next_app.exists() and not next_app.is_symlink():
                    shutil.rmtree(next_app)
            message = ("Release activation failed; the previous application was restored"
                       if recovered else "Release activation and rollback failed; inspect local service logs")
            raise UpdateError(message) from failure
        result = {"status": "updated", "sha256": cfg["code_sha256"], "previous": str(previous)}
        atomic_bytes(STATE / "installed-release.json", (json.dumps(result) + "\n").encode())
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        print(json.dumps(update(), sort_keys=True))
        return 0
    except Exception as exc:
        # SDK exceptions may contain URLs or service response details.
        message = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
        print(json.dumps({"status": "failed", "error": message}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
