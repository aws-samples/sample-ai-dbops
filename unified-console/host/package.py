#!/usr/bin/env python3
"""Create an immutable, code-only archive for the unified console host.

Run from a source checkout after building ai-agent/console/web. No AWS calls,
dependency downloads, source edits, runtime configuration or credentials.
The archive extracts directly into the application directory.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_NAME = "UNIFIED_MANIFEST.json"
DIST = "ai-agent/console/web/dist"
MAX_FILE_BYTES = 32 * 1024 * 1024

ROOT_FILES = {"config.example.yaml", "LICENSE", "THIRD-PARTY-LICENSES.md"}
ROOT_DIRS = {
    "scripts", "custom-metrics", "alerting", "prometheus", "auto-discovery",
    "multi-account", "dynamodb", "ha-config", "manifests",
    "dashboards", "helm-charts", "workshop-scenarios", "tools",
}
INSTALLER_DIRS = {
    "console", "ai-agent", "alerting", "app-signals", "auto-discovery", "custom-metrics",
    "dashboards", "exporters", "grafana", "infrastructure", "multi-account", "network",
    "prometheus", "scripts",
}
INSTALLER_FILES = {"deploy.sh", "cleanup.sh", "config.example.yaml", "LICENSE", "THIRD-PARTY-LICENSES.md"}
CONFIG_EXAMPLES = {"config/management.example.yaml", "config/management.bootstrap-example.yaml"}
UNIFIED_FILES = {
    "unified-console/run.py", "unified-console/central_workspace.py", "unified-console/runtime_wiring.py", "unified-console/requirements.txt",
    "unified-console/host/prepare.py", "unified-console/host/runtime-start.py",
    "unified-console/host/updater.py", "unified-console/host/install-mysql-client.py",
}
CENTRAL_FILES = {"central-console/console.py", "central-console/data/diagnostic_action_catalog.json"}
SOURCE_SUFFIXES = {".py", ".sh", ".yaml", ".yml", ".json", ".sql", ".lua", ".conf", ".ini", ".tpl", ".toml",
                   ".allowlist", ".guard"}
ASSET_SUFFIXES = {".html", ".js", ".css", ".svg", ".png", ".ico", ".woff", ".woff2", ".ttf"}
EXCLUDED_DIRS = {
    "tests", "test", "node_modules", "dist", "build", "venv", "__pycache__", "docs",
    "workshop", "artifacts", "state", "private-state", "logs", "runs", "tmp", "coverage",
    "data", "sessions", "action-reports", "reports", "cache",
}
EXCLUDED_NAMES = {
    "config.yaml", "config.local.yaml", "management.yaml", "management.local.yaml",
    "credentials", "credentials.json", "state.json", "deployed.json", "draft.json",
    "applied-config.json", "connections.json", "console-settings.json", "outputs.json",
    "console_action_overrides.yaml", "Dockerfile", "docker-compose.yaml", "docker-compose.yml",
}
EXCLUDED_SUFFIXES = {".log", ".pem", ".key", ".crt", ".p12", ".pfx", ".sqlite", ".sqlite3",
                     ".db", ".pyc", ".pyo", ".tgz", ".zip", ".tar", ".env", ".map", ".tmp", ".bak"}
# AI stack deployment screen (ai-agent/console/aideploy), loaded from
# ai-agent/console/server.py main(). It runs the unmodified AI stack deploy
# scripts, so those are required too: a release without them would start
# without the screen or fail in the middle of a deployment.
AI_DEPLOY_FILES = {
    "ai-agent/console/aideploy/__init__.py", "ai-agent/console/aideploy/contract.py",
    "ai-agent/console/aideploy/entry.py", "ai-agent/console/aideploy/link.py",
    "ai-agent/console/aideploy/app.py", "ai-agent/console/aideploy/routes.py", "ai-agent/console/aideploy/policy_bundle.py",
    "ai-agent/console/aideploy/jobs.py", "ai-agent/console/aideploy/model.py",
    "ai-agent/console/aideploy/plan.py", "ai-agent/console/aideploy/store.py",
    "ai-agent/console/aideploy/discovery.py", "ai-agent/console/aideploy/preflight.py",
    "ai-agent/console/aideploy/cfn.py", "ai-agent/console/aideploy/runner.py",
    "ai-agent/console/aideploy/workspace.py", "ai-agent/console/aideploy/aws_shim.py",
    "ai-agent/console/aideploy/shasum_shim.py", "ai-agent/console/aideploy/deployer-stack.yaml",
    "ai-agent/console/aideploy/requirements-build.txt",
    "ai-agent/deploy-common.sh",
    "ai-agent/bootstrap/deploy.sh", "ai-agent/bootstrap/template.yaml", "ai-agent/bootstrap/build.py",
    "ai-agent/bootstrap/extra_targets.py",      # bootstrap/deploy.sh runs it on every deployment
    "ai-agent/gateway/deploy.sh", "ai-agent/gateway/template.yaml", "ai-agent/gateway/build.py",
    "ai-agent/harness-project/deploy.sh", "ai-agent/harness-project/template.yaml",
    "ai-agent/executor/deploy.sh", "ai-agent/executor/template.yaml", "ai-agent/executor/build.py",
    "ai-agent/workflow/deploy.sh", "ai-agent/workflow/template.yaml", "ai-agent/workflow/build.py",
}
# AI threshold trigger, supervised on the host by unified-console/run.py
# (`python -m trigger.hostd`). A release without these would show the threshold
# page but never evaluate a rule.
AI_TRIGGER_FILES = {
    "ai-agent/trigger/__init__.py", "ai-agent/trigger/hostd.py", "ai-agent/trigger/service.py",
    "ai-agent/trigger/config.py", "ai-agent/trigger/engine.py", "ai-agent/trigger/store.py",
    "ai-agent/trigger/amp.py", "ai-agent/trigger/prometheus.py", "ai-agent/trigger/runtime.py",
    "ai-agent/trigger/workflow_runtime.py",
    "ai-agent/config/ai-analysis-exclusions.yaml", "ai-agent/config/ai-deep-dive.yaml",
}
# These Dockerfiles are read by the installer console "prepare image" actions
# (auto-discovery, daily reporting). The daily image COPYs daily/ca-trust/, so
# that folder must exist in the release; its README keeps it non-empty.
BUILD_ASSETS = {"installer/auto-discovery/Dockerfile", "ai-agent/daily/Dockerfile", "ai-agent/daily/ca-trust/README.md"}
# Daily parameter/schema change report collector: installer/deploy.sh
# (deploy_daily_reporting) renders and applies it with the setup helpers, and the
# installer console builds its image from ai-agent/ with ai-agent/daily/Dockerfile,
# and the central console publishes its config with setup/daily-reporting-sync.sh.
# Every file that Dockerfile COPYs is listed so a release cannot build a broken image.
DAILY_REPORTING_FILES = {
    "ai-agent/daily/Dockerfile", "ai-agent/daily/ca-trust/README.md", "ai-agent/daily/requirements.txt",
    "ai-agent/daily/tls/install_rds_ca.py",
    "ai-agent/daily/__init__.py", "ai-agent/daily/config.py", "ai-agent/daily/engine.py",
    "ai-agent/daily/store.py", "ai-agent/daily/service.py", "ai-agent/daily/runtime.py",
    "ai-agent/daily/admin.py", "ai-agent/daily/collectors.py", "ai-agent/daily/adapters.py",
    "ai-agent/daily/reporting_config.py", "ai-agent/daily/reporting_mail.py",
    "ai-agent/daily/reporting_schema.py", "ai-agent/daily/reporting_service.py",
    "ai-agent/daily/reporting_sns.py", "ai-agent/daily/reporting_store.py",
    "ai-agent/daily/scoped_capture.py",
    "ai-agent/daily/queries/__init__.py", "ai-agent/daily/queries/mysql.sql",
    "ai-agent/daily/queries/oracle.sql", "ai-agent/daily/queries/postgresql.sql",
    "ai-agent/daily/queries/sqlserver.sql", "ai-agent/daily/queries/valkey.allowlist",
    "ai-agent/daily/reporting-iam-policy.json",
    "ai-agent/setup/render-daily-reporting.py", "ai-agent/setup/daily-reporting-install.py",
    "ai-agent/setup/daily-reporting-sync.sh",
    "ai-agent/config/ai-daily.yaml", "ai-agent/config/daily-reporting.yaml",
}
# Service investigation tool (Application Signals MCP runtime). The console's AI
# stack deployment builds and deploys it when the wizard's "service
# investigation" option is on, through the stack operation role like the other
# AI stacks. Only the files that path needs are shipped.
SERVICE_TOOL_FILES = {
    "ai-agent/appsignals-mcp/deploy-console.sh", "ai-agent/appsignals-mcp/template.yaml",
    "ai-agent/appsignals-mcp/build.py", "ai-agent/appsignals-mcp/requirements.txt",
    "ai-agent/appsignals-mcp/main.py", "ai-agent/appsignals-mcp/tool_policy.py",
    "ai-agent/appsignals-mcp/trace_finder.py", "ai-agent/appsignals-mcp/operation_filter.py",
    "ai-agent/appsignals-mcp/smoke.py", "ai-agent/appsignals-mcp/console_calls.py",
}
# Everything else under that folder stays workstation-only: deploy.sh creates
# change sets with the caller's own credentials (on a host that would be the
# host role, not the stack operation role), and the tests, sample call list
# and README are not needed on a host.
WORKSTATION_ONLY_PREFIXES = ("ai-agent/appsignals-mcp/",)
# Application Signals screen: loaded by file path from ai-agent/console/server.py
# main(); a release without them would start without the screen.
APPSIGNALS_FILES = {
    "ai-agent/console/appsignals_api.py", "ai-agent/console/appsignals_routes.py",
    "ai-agent/workflow/app_services.json",
    "ai-agent/harness-project/prompts/application/ask.md",
}
REQUIRED = {
    *UNIFIED_FILES, *CONFIG_EXAMPLES,
    "custom-metrics/monitoring-config.yaml",
    "custom-metrics/redis/redis-custom-metrics.lua",
    # F2: redis-custom-lua 합성 입력. 빠진 릴리스는 redis publish/install/deploy 가 런타임에 실패하므로 릴리스 단계에서 막는다.
    "custom-metrics/redis/console-scripts.yaml", "scripts/render-redis-lua.py",
    "scripts/lib/dbops_redis_scripts.py", "installer/scripts/lib/dbops_cloudwatch_scope.py",
    "scripts/cloudwatch-scope.py", "installer/scripts/cloudwatch-scope.py",
    "installer/custom-metrics/redis/console-scripts.yaml", "installer/scripts/render-redis-lua.py",
    "installer/scripts/lib/dbops_redis_scripts.py",
    "scripts/central-sync.sh", "scripts/deploy-custom-metrics.sh",
    "scripts/dbops-mysql.py", "scripts/requirements-mysql.txt",
    "installer/scripts/dbops-mysql.py", "installer/scripts/requirements-mysql.txt",
    "scripts/lib/dbops_daily/config.py", "scripts/lib/dbops_intervals/__init__.py",
    "scripts/lib/dbops_manual/__init__.py", "scripts/lib/dbops_discovery_scope.py",
    "scripts/lib/dbops_target_exclusions.py",
    "central-console/console.py", "central-console/dbops_console/server.py",
    "central-console/dbops_console/federation.py", "central-console/dbops_console/diagnostic_catalog.py",
    "central-console/dbops_console/__init__.py", "central-console/dbops_console/activity_policies.py",
    "central-console/dbops_console/ai_bridge.py",
    "central-console/dbops_console/notification_threshold/specs.py",
    "central-console/data/diagnostic_action_catalog.json",
    "ai-agent/console/server.py", "ai-agent/console/module_gateway.py",
    "ai-agent/console/agent_api.py", "ai-agent/console/web_auth.py",
    "ai-agent/console/tool_view.py", "ai-agent/workflow/src/checks.py",
    "ai-agent/workflow/src/cognito_jwt.py", "ai-agent/harness-project/prompts/ask.md",
    *APPSIGNALS_FILES,
    "ai-agent/security/console_policy.py", "ai-agent/security/human_only_guard.py",
    "ai-agent/tools/execution_journal.py", "ai-agent/trigger/rules.py",
    "ai-agent/config/ai-trigger-rules.yaml", "ai-agent/config/daily-reporting.yaml",
    "ai-agent/daily/queries/valkey.allowlist",
    "ai-agent/policy/action_policy.yaml", "ai-agent/setup/deploy-trigger.sh",
    "installer/deploy.sh", "installer/cleanup.sh", "installer/config.example.yaml",
    "installer/console/server.py", "installer/console/lib/jobs.py",
    "installer/console/lib/ai_ownership.py", "installer/console/requirements.txt",
    "installer/ai-agent/setup/deploy.sh", "installer/ai-agent/setup/cleanup_resources.py",
    "installer/ai-agent/requirements-lambda.txt", "installer/auto-discovery/Dockerfile",
    "installer/ai-agent/daily/queries/valkey.allowlist",
    *AI_DEPLOY_FILES,
    *SERVICE_TOOL_FILES,
    *AI_TRIGGER_FILES,
    *DAILY_REPORTING_FILES,
    DIST + "/index.html",
}
CREDENTIAL_PATTERNS = (
    re.compile(rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"),
    re.compile(rb"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{30,}\b"),
    re.compile(rb"\bsk-ant-[A-Za-z0-9_-]{30,}\b"),
    re.compile(rb"(?i)\bX-Amz-(?:Security-Token|Signature|Credential)="),
    re.compile(rb"""(?i)\b(?:aws_secret_access_key|aws_session_token)\s*["']?\s*[:=]\s*["'][A-Za-z0-9/+=]{30,}["']"""),
)


def eligible(name: str, *, built_asset=False) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_@+.,/-]{1,400}", name):
        return False
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or str(path) != name:
        return False
    if any(part.startswith(".") for part in path.parts):
        return False
    if built_asset:
        return (name.startswith(DIST + "/") and path.suffix.lower() in ASSET_SUFFIXES
                and not any(part in EXCLUDED_DIRS - {"dist"} for part in path.parts))
    if name in SERVICE_TOOL_FILES:
        return True
    if name.startswith(WORKSTATION_ONLY_PREFIXES):
        return False
    if any(part in EXCLUDED_DIRS for part in path.parts) and name not in CENTRAL_FILES:
        return False
    if path.suffix.lower() in EXCLUDED_SUFFIXES or "-resolved." in path.name or "_resolved." in path.name:
        return False
    if name in BUILD_ASSETS:
        return True
    if path.name in EXCLUDED_NAMES:
        return False
    if name in ROOT_FILES | CONFIG_EXAMPLES | UNIFIED_FILES | CENTRAL_FILES:
        return True
    if name.startswith("central-console/dbops_console/"):
        return path.suffix == ".py"
    if path.parts[0] == "installer":
        if len(path.parts) == 2 and path.parts[1] in INSTALLER_FILES:
            return True
        if len(path.parts) < 3 or path.parts[1] not in INSTALLER_DIRS:
            return False
        # These scripts are shipped with a prebuilt, common frontend.
        if name.startswith(("installer/console/web/", "installer/console/host/")):
            return False
    elif path.parts[0] == "ai-agent":
        if name.startswith(("ai-agent/console/web/", "ai-agent/web/", "ai-agent/evaluation/")):
            return False
        if path.suffix == ".md":
            return "/harness-project/prompts/" in name
    elif path.parts[0] not in ROOT_DIRS:
        return False
    return path.suffix in SOURCE_SUFFIXES or (path.suffix == ".txt" and path.name.startswith("requirements"))


def _source_names(root: Path) -> set[str]:
    checkout = Path(subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"], text=True).strip()).resolve()
    if checkout != root:
        raise ValueError("--root must be the complete unified-console repository root")
    raw = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-c", "-o", "--exclude-standard", "-z"])
    return {name for name in raw.decode("utf-8").split("\0") if name and eligible(name)}


def _read_regular(root: Path, name: str) -> tuple[bytes, int]:
    path = root / name
    for entry in (path, *path.parents):
        if entry == root:
            break
        if entry.is_symlink():
            raise ValueError(f"Archive source must not be a symlink: {name}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Archive source must be a regular file: {name}")
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError(f"Archive source exceeds the size limit: {name}")
        data = stream.read(MAX_FILE_BYTES + 1)
        after = os.fstat(stream.fileno())
        if len(data) != info.st_size or (info.st_mtime_ns, info.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError(f"Archive source changed while reading: {name}")
    if any(pattern.search(data) for pattern in CREDENTIAL_PATTERNS):
        raise ValueError(f"Credential-shaped content cannot be packaged: {name}")
    return data, 0o755 if info.st_mode & 0o111 else 0o644


def package(root: Path = ROOT) -> tuple[bytes, dict]:
    root = Path(root).resolve()
    names = _source_names(root)
    dist = root / DIST
    if not dist.is_dir() or dist.is_symlink():
        raise ValueError("Build the common UI first: cd ai-agent/console/web && npm ci && npm run build")
    for path in dist.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Built UI must not contain symlinks: {path.relative_to(root)}")
        if path.is_dir():
            continue
        name = path.relative_to(root).as_posix()
        if not eligible(name, built_asset=True):
            raise ValueError(f"Unexpected file in the built UI: {name}")
        names.add(name)
    missing = sorted(REQUIRED - names)
    if missing:
        raise ValueError("Required runtime files are missing: " + ", ".join(missing))
    entries = []
    for name in sorted(names):
        data, mode = _read_regular(root, name)
        entries.append((name, data, mode))
    index = next(data.decode("utf-8") for name, data, _ in entries if name == DIST + "/index.html")
    references = re.findall(r"""(?:src|href)=["']([^"']+)["']""", index)
    if not any(reference.endswith(".js") for reference in references):
        raise ValueError("The common UI index has no built JavaScript asset")
    for reference in references:
        relative = reference.lstrip("/")
        if not reference.startswith("/") or DIST + "/" + relative not in names:
            raise ValueError("The common UI references a missing or nonlocal asset")
    # Keep per-file hashes in the archive; hash the completed archive externally.
    manifest = {
        "format": "dbops-unified-console/v1",
        "entrypoint": "unified-console/run.py",
        "python_requirements": "unified-console/requirements.txt",
        "files": [{"path": name, "sha256": hashlib.sha256(data).hexdigest(),
                   "size": len(data), "mode": f"{mode:04o}"} for name, data, mode in entries],
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode()
    entries.append((MANIFEST_NAME, manifest_bytes, 0o644))
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", filename="", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, data, mode in sorted(entries):
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.mtime = len(data), mode, 0
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                archive.addfile(info, io.BytesIO(data))
    return buf.getvalue(), manifest


def _immutable_write(path: Path, data: bytes):
    try:
        with path.open("xb") as stream:
            stream.write(data)
    except FileExistsError:
        if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
            raise ValueError(f"Refusing to replace a different immutable artifact: {path.name}") from None


def build(root: Path, output: Path) -> dict:
    archive, content_manifest = package(root)
    digest = hashlib.sha256(archive).hexdigest()
    base = f"unified-console-{digest}"
    archive_name, manifest_name = base + ".tgz", base + ".manifest.json"
    manifest = {"archive": archive_name, "sha256": digest, "size": len(archive),
                "content": content_manifest}
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    _immutable_write(output / archive_name, archive)
    _immutable_write(output / manifest_name,
                     (json.dumps(manifest, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode())
    _immutable_write(output / (base + ".sha256"), f"{digest}  {archive_name}\n".encode())
    return {"archive": str(output / archive_name), "manifest": str(output / manifest_name),
            "checksums": str(output / (base + ".sha256")), "sha256": digest,
            "size": len(archive), "files": len(content_manifest["files"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, default=ROOT / "unified-console/host/build")
    args = parser.parse_args()
    try:
        print(json.dumps(build(args.root, args.output), ensure_ascii=True, sort_keys=True))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
