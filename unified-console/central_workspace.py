#!/usr/bin/env python3
"""Central management workspace bound to the installation the wizard deployed.

The central console edits ordinary files in one durable directory. On the
unified host that directory is assembled here, as the layout central calls
"production": the installer's deploy.sh, custom metrics and discovery sources
(what the wizard really deployed), the release's central tooling (scripts/,
central-console/, ai-agent/), and the installation's own config.yaml.

Three inputs, one direction each:
  release (code)            -> workspace, refreshed on every start; a file the
                               console changed is kept, never overwritten
  installer data directory  -> workspace config.yaml and the binding record
  stack parameters          -> central serve options; when they are left at
                               their defaults the live read options are derived
                               from the installation

No AWS call is made here. The launcher runs `aws eks update-kubeconfig` and the
port forward; this module only decides what they should be.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import time
import tempfile
from urllib.parse import urlsplit

import yaml

LAYOUT = "installer-production/v1"
MARKER = ".dbops-workspace.json"
BINDING_REL = "central-console/config/installation-binding.json"
#: Rules for the installer's daily collector record, shared with the central console.
DAILY_RULES_REL = "central-console/dbops_console/daily_binding.py"
DAILY_BINDING_NAME = "daily-reporting-binding.json"
DAILY_BINDING_REL = ".dbops-state/" + DAILY_BINDING_NAME
NAMESPACE = "db-monitoring"
PROMETHEUS_SERVICE = "prometheus-server"
PROMETHEUS_PORT = 80
#: Local port of the forward the launcher starts for a derived connection. The
#: stack-managed forward (MetricsSourceJson) keeps its own port.
DERIVED_LOCAL_PORT = 19191

#: Release entries that never belong in the workspace.
SKIP_TOP = {"installer", "unified-console", ".git", ".generated", ".unified-console", "UNIFIED_MANIFEST.json"}
SKIP_PREFIXES = ("ai-agent/console/web/",)
SKIP_NAMES = {"__pycache__", "node_modules", ".generated", ".git"}
#: Installer directories that replace the release root's directory of the same
#: name: these are the sources the wizard's deploy.sh reads.
INSTALLER_DIRS = ("alerting", "auto-discovery", "custom-metrics", "dashboards", "exporters", "grafana",
                  "multi-account", "network", "prometheus")
INSTALLER_FILES = ("deploy.sh",)
MONITORING_CONFIG = "custom-metrics/monitoring-config.yaml"
#: Top-level blocks the central tooling reads from monitoring-config.yaml that the
#: installer's copy does not carry. They are appended from the release root's copy.
MERGED_BLOCKS = ("engine_tiers", "daily")
#: Files this module owns inside the workspace; never part of the release view.
LOCAL_FILES = {MARKER, "config.yaml", "management.yaml", BINDING_REL,
               "central-console/config/discovery-overrides.json"}

CLUSTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]$")
WORKSPACE_ID_RE = re.compile(r"^ws-[0-9a-f-]{8,64}$")
HEALTH_OPTIONS = ("--enable-live", "--metrics-origin", "--health-region", "--health-workspace-id",
                  "--health-cluster-name", "--health-prometheus-namespace", "--health-prometheus-service",
                  "--health-prometheus-port", "--health-prometheus-local-port",
                  "--health-prometheus-single-cluster", "--diagnosis-config")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise RuntimeError(f"Refusing to write through a symbolic link: {path}")
    temporary = path.with_name(path.name + ".new")
    with open(temporary, "wb", opener=lambda p, f: os.open(p, f, mode)) as stream:
        stream.write(data)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def _files(base: Path, prefix=""):
    """Ordinary files below `base` as (workspace relative path, source path)."""
    if not base.is_dir():
        return
    for folder, names, files in os.walk(base):
        names[:] = sorted(n for n in names if n not in SKIP_NAMES and not (Path(folder) / n).is_symlink())
        for name in sorted(files):
            source = Path(folder) / name
            if source.is_symlink() or not source.is_file() or name.endswith((".pyc", ".pyo")):
                continue
            yield prefix + source.relative_to(base).as_posix(), source


def top_level_block(text: str, key: str) -> str:
    """The lines of one top-level YAML key, with the comment lines directly above it."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(rf"^{re.escape(key)}:(\s|$)", line)), None)
    if start is None:
        return ""
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t#"):
        end += 1
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
        end -= 1          # trailing blank/comment lines belong to the next key
    first = start
    while first > 0 and lines[first - 1].startswith("#") and not lines[first - 1].startswith("# ---"):
        first -= 1
    return "\n".join(lines[first:end]) + "\n"


def merged_monitoring_config(installer_text: str, root_text: str) -> str:
    """The installer's monitoring-config.yaml plus the blocks only central tooling uses."""
    document = yaml.safe_load(installer_text) or {}
    if not isinstance(document, dict):
        raise ValueError("installer monitoring-config.yaml is not a mapping")
    out = installer_text if installer_text.endswith("\n") else installer_text + "\n"
    for key in MERGED_BLOCKS:
        if key in document:
            continue
        block = top_level_block(root_text, key)
        if not block:
            raise ValueError(f"release monitoring-config.yaml has no {key} block to add")
        out += "\n" + block
    merged = yaml.safe_load(out)
    if any(key not in merged for key in MERGED_BLOCKS) or \
            any(merged.get(key) != value for key, value in document.items()):
        raise ValueError("merged monitoring-config.yaml does not preserve the installer settings")
    return out


def release_view(root: Path) -> dict:
    """{workspace relative path: bytes} of everything the release contributes."""
    root = Path(root)
    installer = root / "installer"
    view = {}
    for entry in sorted(root.iterdir()):
        if entry.name in SKIP_TOP or entry.is_symlink() or entry.name in INSTALLER_DIRS:
            continue
        if entry.is_dir():
            if entry.name in SKIP_NAMES:
                continue
            for rel, source in _files(entry, entry.name + "/"):
                if not rel.startswith(SKIP_PREFIXES):
                    view[rel] = source
        elif entry.is_file() and entry.name not in LOCAL_FILES:
            view[entry.name] = entry
    for relative in ("scripts/cloudwatch-scope.py", "scripts/lib/dbops_cloudwatch_scope.py"):
        source = installer / relative
        if source.is_file() and not source.is_symlink():
            view["installer/" + relative] = source
    for name in INSTALLER_DIRS:
        for rel, source in _files(installer / name, name + "/"):
            view[rel] = source
    for name in INSTALLER_FILES:
        if (installer / name).is_file():
            view[name] = installer / name
    for local in LOCAL_FILES:
        view.pop(local, None)
    missing = [rel for rel in ("deploy.sh", MONITORING_CONFIG, "scripts/central-sync.sh",
                               "scripts/lib/dbops_manual/__init__.py", "scripts/cloudwatch-scope.py",
                               "installer/scripts/cloudwatch-scope.py",
                               "installer/scripts/lib/dbops_cloudwatch_scope.py") if rel not in view]
    if missing:
        raise RuntimeError("The release cannot provide a central workspace; missing: " + ", ".join(missing))
    content = {rel: source.read_bytes() for rel, source in view.items()}
    root_config = root / MONITORING_CONFIG
    if root_config.is_file():
        content[MONITORING_CONFIG] = merged_monitoring_config(
            content[MONITORING_CONFIG].decode("utf-8"), root_config.read_text(encoding="utf-8")).encode("utf-8")
    return content


def _marker(workspace: Path) -> dict:
    try:
        value = json.loads((workspace / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) and value.get("layout") == LAYOUT else {}


def refresh(root: Path, workspace: Path, *, clock=time.gmtime) -> dict:
    """Bring the workspace up to the release without overwriting console changes.

    A workspace file is replaced only while it still equals what the previous
    release put there. A file the console changed is kept; if the release changed
    the same file it is reported under "conflicts". A directory in the old
    (whole-release, "workshop") layout is moved aside, never deleted.
    """
    root, workspace = Path(root), Path(workspace)
    report = {"created": False, "moved_aside": None, "added": 0, "updated": 0, "removed": 0,
              "kept": [], "conflicts": []}
    if workspace.is_symlink():
        raise RuntimeError("The central workspace must be an ordinary directory")
    here, there = root.resolve(), workspace.resolve()
    if here == there or here.is_relative_to(there) or there.is_relative_to(here):
        # Assembling into the release itself would move the release aside as an "old layout".
        raise RuntimeError("The central workspace must be a directory outside the release")
    if workspace.exists() and not _marker(workspace):
        if any(workspace.iterdir()):
            aside = workspace.with_name(workspace.name + ".pre-installer-" + time.strftime("%Y%m%d%H%M%S", clock()))
            os.replace(workspace, aside)
            report["moved_aside"] = str(aside)
    if not workspace.exists():
        workspace.mkdir(mode=0o700, parents=True)
        report["created"] = True
    previous = _marker(workspace).get("release") or {}
    view = release_view(root)
    recorded = {}
    for rel, data in view.items():
        target = workspace / rel
        digest = sha256(data)
        recorded[rel] = digest
        if target.is_symlink():
            raise RuntimeError(f"Refusing a symbolic link in the central workspace: {rel}")
        if not target.exists():
            _write(target, data, 0o700 if rel.endswith(".sh") else 0o600)
            report["added"] += 1
            continue
        current = sha256(target.read_bytes())
        if current == digest:
            continue
        if rel in previous and current == previous[rel]:
            _write(target, data, 0o700 if rel.endswith(".sh") else 0o600)
            report["updated"] += 1
        else:
            # Changed by the console, or generated by a publish: keep it. When the
            # release changed the same file too, both sides moved — report it.
            report["kept"].append(rel)
            if rel in previous and previous[rel] != digest:
                report["conflicts"].append(rel)
    carried = [rel for rel in _marker(workspace).get("conflicts") or [] if rel in report["kept"]]
    report["conflicts"] = sorted(set(report["conflicts"]) | set(carried))
    for rel in sorted(set(previous) - set(view) - LOCAL_FILES):
        target = workspace / rel
        if target.is_file() and not target.is_symlink() and sha256(target.read_bytes()) == previous[rel]:
            target.unlink()
            report["removed"] += 1
    management = workspace / "management.yaml"
    example = root / "config/management.example.yaml"
    if not management.exists() and example.is_file():
        _write(management, example.read_bytes())
    _write(workspace / MARKER, json.dumps({
        "layout": LAYOUT, "release": recorded, "conflicts": report["conflicts"],
        "refreshed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", clock())}, sort_keys=True).encode("utf-8"))
    return report


# ─────────────────────────────────────────────────────────────────────────────
# Installation -> config.yaml and the binding record
# ─────────────────────────────────────────────────────────────────────────────
def _json(path: Path) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def installation(installer_data: Path, generated: Path | None = None) -> dict | None:
    """The deployment recorded by the installer console, or None before the first one.

    Mirrors installer/console/lib/installations.py: deployed.json names the
    deployment; the verified applied configuration wins over the last generated
    config.yaml when it belongs to the same deployment.
    """
    data = Path(installer_data)
    record = _json(data / "deployed.json")
    project, region, account = (record.get(key) for key in ("project_name", "aws_region", "aws_account_id"))
    if not all(isinstance(value, str) and value for value in (project, region, account)):
        return None
    config, source = None, None
    applied = _json(data / "applied-config.json").get("config")
    if isinstance(applied, dict) and applied and all(
            applied.get(key) == record.get(key) for key in ("project_name", "aws_region", "aws_account_id")):
        config, source = applied, "applied"
    else:
        try:
            loaded = yaml.safe_load((data / "config.yaml").read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            loaded = None
        if isinstance(loaded, dict) and all(
                loaded.get(key) == record.get(key) for key in ("project_name", "aws_region", "aws_account_id")):
            config, source = loaded, "saved"
    if config is None:
        return None
    cluster = record.get("cluster_name") or (config.get("eks") or {}).get("cluster_name")
    backend = record.get("backend") or (config.get("backend") or {}).get("type") or "eks"
    if not isinstance(cluster, str) or not CLUSTER_RE.fullmatch(cluster) or not REGION_RE.fullmatch(region) \
            or not re.fullmatch(r"[0-9]{12}", account) or backend not in ("eks", "managed"):
        return None
    workspace_id = None
    if backend == "managed":
        workspace_id = (config.get("amp") or {}).get("existing_workspace_id") or None
        if not workspace_id and generated is not None:
            try:
                workspace_id = (Path(generated) / "amp-workspace-id").read_text(encoding="utf-8").strip() or None
            except OSError:
                workspace_id = None
        if workspace_id and not WORKSPACE_ID_RE.fullmatch(workspace_id):
            workspace_id = None
    return {"project": project, "region": region, "account_id": account, "cluster": cluster,
            "backend": backend, "amp_workspace_id": workspace_id, "config": config, "config_source": source}


CONFIG_HEAD = ("# 설치 마법사가 배포한 구성의 사본입니다. 중앙 관리는 이 파일을 읽기만 합니다.\n"
               "# 값은 [설치 · 배포] 메뉴에서 바꾸고 다시 배포하세요. 직접 고친 내용은 다음 동기화에서 덮어씁니다.\n")


def _default_config(root: Path) -> dict:
    """The wizard's first-screen configuration: no databases, nothing deployed."""
    lib = Path(root) / "installer/console/lib/configgen.py"
    spec = importlib.util.spec_from_file_location("_central_workspace_configgen", lib)
    configgen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(configgen)
    example = yaml.safe_load((Path(root) / "installer/config.example.yaml").read_text(encoding="utf-8"))
    return configgen.build(configgen.default_draft(), example)


def bind(root: Path, workspace: Path, installer_data: Path, generated: Path | None = None, *,
         clock=time.gmtime) -> dict:
    """Write the installation's config.yaml and the binding record; return the record."""
    workspace = Path(workspace)
    found = installation(installer_data, generated)
    config = found["config"] if found else _default_config(root)
    text = CONFIG_HEAD + yaml.safe_dump(config, sort_keys=False, allow_unicode=True, default_flow_style=False)
    target = workspace / "config.yaml"
    if not target.is_file() or target.read_text(encoding="utf-8") != text:
        _write(target, text.encode("utf-8"))
    binding = {"schema": "dbops.central.binding/v1", "managed_by": "installer-console", "namespace": NAMESPACE,
               "bound": bool(found)}
    if found:
        binding["central_targets"] = True
        binding.update({key: found[key] for key in ("project", "region", "account_id", "cluster", "backend",
                                                    "amp_workspace_id", "config_source")})
    path = workspace / BINDING_REL
    previous = _json(path)
    if {k: v for k, v in previous.items() if k != "synced_at"} != binding:
        _write(path, json.dumps({**binding, "synced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", clock())},
                                ensure_ascii=False, indent=2).encode("utf-8"))
    sync_daily_binding(root, workspace, generated, found)
    return binding


def _daily_rules(root: Path):
    path = Path(root) / DAILY_RULES_REL
    if path.is_symlink() or not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_central_workspace_daily_binding", path)
        rules = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rules)
    except Exception:
        return None
    return rules if callable(getattr(rules, "parse", None)) else None


def _daily_record(root: Path, generated: Path | None, found: dict | None) -> tuple[bytes | None, str]:
    """The installer's daily collector record as bytes when it belongs to `found`, else (None, reason)."""
    rules = _daily_rules(root)
    if rules is None:
        return None, "daily_binding_rules_missing"
    if not found:
        return None, "daily_binding_no_installation"
    source = Path(generated) / DAILY_BINDING_NAME if generated is not None else None
    if source is None or not (source.is_file() or source.is_symlink()):
        return None, "daily_binding_absent"
    if source.is_symlink() or source.stat().st_size > rules.MAX_BYTES:
        return None, "daily_binding_invalid"
    raw = source.read_bytes()
    record, reason = rules.parse(raw, {key: found[key] for key in rules.IDENTITY})
    return (raw, "") if record is not None else (None, reason)


def sync_daily_binding(root: Path, workspace: Path, generated: Path | None, found: dict | None) -> str:
    """Copy the daily collector record into the workspace (0600, same rules as the kube pin) when it
    belongs to this installation; otherwise remove any earlier copy. Returns "" or the reason."""
    workspace = Path(workspace)
    try:
        data, reason = _daily_record(root, generated, found)
    except OSError:
        data, reason = None, "daily_binding_invalid"
    folder = workspace / ".dbops-state"
    target = folder / DAILY_BINDING_NAME
    if folder.is_symlink() or workspace.is_symlink() or (folder.exists() and not folder.is_dir()):
        return "daily_binding_conflict"
    try:
        if data is None:
            if target.is_symlink() or target.is_file():
                target.unlink()
            return reason
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink() or not folder.is_dir():
            return "daily_binding_conflict"
        os.chmod(folder, 0o700)
        if target.is_symlink():
            target.unlink()
        elif target.is_file() and target.read_bytes() == data \
                and (os.name == "nt" or target.stat().st_mode & 0o777 == 0o600):
            return ""
        fd, temp = tempfile.mkstemp(prefix=".daily-binding-", dir=folder)
        try:
            with os.fdopen(fd, "wb") as stream:
                if hasattr(os, "fchmod"):
                    os.fchmod(stream.fileno(), 0o600)
                else:
                    os.chmod(temp, 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, target)
        finally:
            Path(temp).unlink(missing_ok=True)
    except OSError:
        # Fail closed: an older copy must not outlive a record that could not be copied. The console
        # then finds no record and refuses daily publication; the launcher keeps running.
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return "daily_binding_write_failed"
    return ""


def fingerprint(installer_data: Path, generated: Path | None = None) -> str:
    """Cheap change detector for the files `installation()` and the daily record copy read."""
    parts = []
    paths = [Path(installer_data) / name for name in ("deployed.json", "applied-config.json", "config.yaml")]
    if generated is not None:
        paths += [Path(generated) / "amp-workspace-id", Path(generated) / DAILY_BINDING_NAME]
    for path in paths:
        try:
            info = path.stat()
            parts.append(f"{path.name}:{info.st_size}:{info.st_mtime_ns}")
        except OSError:
            parts.append(f"{path.name}:-")
    return "|".join(parts)


# ─────────────────────────────────────────────────────────────────────────────
# Central serve options
# ─────────────────────────────────────────────────────────────────────────────
def connection(binding: dict, explicit: list, metrics_source: dict | None = None) -> dict:
    """Decide central's live read options.

    explicit  — the stack's CentralOptionsJson. If it names any read source it is
                used unchanged ("stack"). Options that are not about the read source
                (for example --enable-live-writes) are kept and the source is derived.
    Returns {"options": [...], "source": "stack"|"installation"|"none", "reason": str,
             "forward": {...}|None, "cluster": str|None, "region": str|None}
    `forward` is the port forward the launcher must run itself; None when the
    stack-managed forward already serves the same cluster or AMP is used.
    """
    explicit = list(explicit or [])
    if any(option in HEALTH_OPTIONS for option in explicit):
        return {"options": explicit, "source": "stack", "reason": "스택 파라미터로 지정한 연결을 사용합니다.",
                "forward": None, "cluster": None, "region": None}
    if not binding.get("bound"):
        # Options that only make sense with a live source (for example
        # --enable-live-writes) wait until an installation provides one.
        return {"options": [option for option in explicit if option == "--require-independent-approval"], "source": "none",
                "reason": "설치 마법사의 기본 배포가 아직 없어 운영 조회를 연결하지 않았습니다.",
                "forward": None, "cluster": None, "region": None}
    region, cluster = binding["region"], binding["cluster"]
    base = ["--enable-live", "--health-region", region, "--health-cluster-name", cluster]
    if binding.get("backend") == "managed":
        workspace_id = binding.get("amp_workspace_id")
        if not workspace_id:
            return {"options": [option for option in explicit if option == "--require-independent-approval"], "source": "none", "forward": None, "cluster": cluster, "region": region,
                    "reason": "AMP 워크스페이스 ID를 배포 기록에서 찾지 못해 운영 조회를 연결하지 않았습니다."}
        return {"options": base + ["--health-workspace-id", workspace_id] + explicit, "source": "installation",
                "reason": "설치 마법사가 배포한 AMP 워크스페이스에 연결합니다.", "forward": None,
                "cluster": cluster, "region": region}
    port, forward = DERIVED_LOCAL_PORT, None
    stack = metrics_source or {}
    if (stack.get("cluster") == cluster and stack.get("namespace") == NAMESPACE
            and stack.get("service") == PROMETHEUS_SERVICE and isinstance(stack.get("local_port"), int)):
        port = stack["local_port"]          # the stack-managed forward already reaches this Prometheus
    else:
        forward = {"cluster": cluster, "region": region, "namespace": NAMESPACE, "service": PROMETHEUS_SERVICE,
                   "service_port": PROMETHEUS_PORT, "local_port": port}
    options = base + ["--health-prometheus-namespace", NAMESPACE, "--health-prometheus-service", PROMETHEUS_SERVICE,
                      "--health-prometheus-port", str(PROMETHEUS_PORT), "--health-prometheus-local-port", str(port),
                      "--health-prometheus-single-cluster"] + explicit
    return {"options": options, "source": "installation", "forward": forward, "cluster": cluster, "region": region,
            "reason": "설치 마법사가 배포한 클러스터의 Prometheus Service에 연결합니다."}


def forward_command(forward: dict, kubeconfig: Path) -> list:
    return ["kubectl", f"--kubeconfig={kubeconfig}", f"--namespace={forward['namespace']}", "port-forward",
            "--address=127.0.0.1", f"service/{forward['service']}",
            f"{forward['local_port']}:{forward['service_port']}"]


def kubeconfig_command(cluster: str, region: str, path: Path) -> list:
    if not CLUSTER_RE.fullmatch(cluster or "") or not REGION_RE.fullmatch(region or ""):
        raise ValueError("Invalid cluster or region for the central connection")
    return ["aws", "eks", "update-kubeconfig", "--name", cluster, "--region", region,
            "--kubeconfig", str(path), "--alias", cluster]


def ensure_kube_pin(workspace: Path, kubeconfig_path: Path, cluster: str, region: str) -> tuple[Path | None, str]:
    """Pin a dedicated local kubeconfig without replacing a different existing pin."""
    workspace, kubeconfig_path = Path(workspace), Path(kubeconfig_path)
    if not CLUSTER_RE.fullmatch(cluster or "") or not REGION_RE.fullmatch(region or ""):
        return None, "kube_pin_installation_invalid"
    try:
        if workspace.is_symlink() or not workspace.is_dir() or kubeconfig_path.is_symlink() \
                or not kubeconfig_path.is_absolute() or not kubeconfig_path.is_file() \
                or not 0 < kubeconfig_path.stat().st_size <= 1024 * 1024:
            return None, "kube_pin_input_invalid"
        binding_path = workspace / BINDING_REL
        config_path = workspace / "config.yaml"
        if binding_path.is_symlink() or config_path.is_symlink() \
                or not binding_path.is_file() or not config_path.is_file() \
                or binding_path.stat().st_size > 65536 or config_path.stat().st_size > 1024 * 1024:
            return None, "kube_pin_installation_invalid"
        binding = json.loads(binding_path.read_text(encoding="utf-8"))
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if not isinstance(binding, dict) or not isinstance(config, dict) \
                or binding.get("schema") != "dbops.central.binding/v1" \
                or binding.get("managed_by") != "installer-console" or binding.get("bound") is not True \
                or binding.get("central_targets") is not True or binding.get("namespace") != NAMESPACE \
                or (binding.get("cluster"), binding.get("region")) != (cluster, region) \
                or (config.get("eks") or {}).get("cluster_name") != cluster \
                or config.get("aws_region") != region \
                or config.get("project_name") != binding.get("project") \
                or str(config.get("aws_account_id")) != binding.get("account_id") \
                or not re.fullmatch(r"[0-9]{12}", binding.get("account_id") or ""):
            return None, "kube_pin_installation_invalid"
        doc = yaml.safe_load(kubeconfig_path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or any(not isinstance(doc.get(key), list) or len(doc[key]) != 1
                                             for key in ("contexts", "clusters", "users")):
            return None, "kube_pin_input_invalid"
        context, endpoint, user = (doc[key][0] for key in ("contexts", "clusters", "users"))
        alias = doc.get("current-context")
        if not all(isinstance(row, dict) for row in (context, endpoint, user)) \
                or not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@=+,-]{0,255}", alias):
            return None, "kube_pin_input_invalid"
        selected = context.get("context")
        arn = f'arn:aws:eks:{region}:{binding["account_id"]}:cluster/{cluster}'
        if not isinstance(selected, dict) or context.get("name") != alias \
                or endpoint.get("name") != arn or selected.get("cluster") != arn \
                or selected.get("user") != user.get("name") \
                or selected.get("namespace", NAMESPACE) != NAMESPACE \
                or not isinstance(user.get("user"), dict) or not user["user"]:
            return None, "kube_pin_input_invalid"
        node = endpoint.get("cluster")
        if not isinstance(node, dict) or set(node) != {"server", "certificate-authority-data"}:
            return None, "kube_pin_input_invalid"
        server = node["server"]
        if not isinstance(server, str) or not 0 < len(server) <= 512 \
                or any(ord(char) < 33 or ord(char) == 127 for char in server):
            return None, "kube_pin_input_invalid"
        parsed = urlsplit(server)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password \
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None, "kube_pin_input_invalid"
        encoded = node["certificate-authority-data"]
        ca = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
        if not ca or len(ca) > 65536 or b"BEGIN CERTIFICATE" not in ca:
            return None, "kube_pin_input_invalid"
        data = ("KUBE_CONTEXT=" + alias + "\nKUBE_SERVER=" + server + "\nKUBE_CA_SHA256="
                + sha256(ca) + "\n").encode("utf-8")
        folder = workspace / ".dbops-state"
        if folder.is_symlink():
            return None, "kube_pin_conflict"
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink() or not folder.is_dir():
            return None, "kube_pin_conflict"
        os.chmod(folder, 0o700)
        pin = folder / "kube-pin.env"
        if pin.is_symlink():
            return None, "kube_pin_conflict"
        if pin.exists():
            return (pin, "") if pin.is_file() and pin.read_bytes() == data else (None, "kube_pin_conflict")
        fd, temp = tempfile.mkstemp(prefix=".kube-pin-", dir=folder)
        try:
            with os.fdopen(fd, "wb") as stream:
                if hasattr(os, "fchmod"):
                    os.fchmod(stream.fileno(), 0o600)
                else:
                    os.chmod(temp, 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp, pin)
            except FileExistsError:
                pass
            if pin.is_symlink() or not pin.is_file() or pin.read_bytes() != data:
                return None, "kube_pin_conflict"
            return pin, ""
        finally:
            Path(temp).unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError):
        return None, "kube_pin_input_invalid"


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Assemble the central workspace (no AWS calls)")
    parser.add_argument("--release-root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--installer-data", type=Path, required=True)
    parser.add_argument("--generated", type=Path)
    args = parser.parse_args()
    result = refresh(args.release_root, args.workspace)
    result["binding"] = bind(args.release_root, args.workspace, args.installer_data, args.generated)
    result["kept"] = len(result["kept"])
    print(json.dumps(result, ensure_ascii=False))
