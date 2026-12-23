"""Fail-closed, installation-bound Prometheus redeploy handoff."""
from __future__ import annotations

import argparse
import hashlib
import os
import runpy
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile

import yaml

import dbops_scrape_publication as pub
import dbops_discovery_settings as discovery

STATE = "central-redeploy.json"
BINDING = "central-console/config/installation-binding.json"
MARKER = "central-binding.json"
WORKSPACE_MARKER = ".dbops-workspace.json"
PROTECTED = (pub.DISCOVERY_PATH, pub.exclusions.OVERLAY_RELPATH, pub.REGISTRY)


def fail(code):
    raise pub.PublicationError(code)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_file(path, limit, required=True, private=False):
    path = Path(path)
    if path.is_symlink() or (required and not path.is_file()) or (path.exists() and not path.is_file()):
        fail("redeploy_source_invalid")
    if not path.exists():
        return None
    info = path.stat()
    if info.st_size > limit or private and os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o077:
        fail("redeploy_source_invalid")
    try:
        return path.read_bytes()
    except OSError:
        fail("redeploy_source_unreadable")


def source_json(path, limit, private=False):
    raw = read_file(path, limit, private=private)
    if raw is None:
        fail("redeploy_source_missing")
    return pub._load_json(raw.decode("utf-8"))


def binding(installer_data, config):
    data = Path(installer_data)
    if not data.is_absolute() or data.is_symlink():
        fail("installer_data_invalid")
    marker = source_json(data / MARKER, 8192, private=True) if (data / MARKER).exists() or (data / MARKER).is_symlink() else None
    raw = os.environ.get("DBOPS_CENTRAL_WORKSPACE")
    if marker is None and raw is None:
        return None
    if not isinstance(raw, str) or not raw or not Path(raw).is_absolute() or Path(raw).is_symlink() \
            or not Path(raw).is_dir() or not isinstance(marker, dict) or marker != {"version": 1, "workspace": raw}:
        fail("central_workspace_binding_mismatch")
    root = Path(raw)
    if root.resolve() != root or not root.is_dir():
        fail("central_workspace_binding_mismatch")
    release_root = Path(__file__).resolve().parents[2]
    if release_root == root or release_root in root.parents or root in release_root.parents:
        fail("redeploy_helper_inside_workspace")
    workspace_record = source_json(pub.safe_path(root, BINDING), 65536, private=True)
    if not isinstance(workspace_record, dict) or workspace_record.get("schema") != "dbops.central.binding/v1" \
            or workspace_record.get("managed_by") != "installer-console" or workspace_record.get("bound") is not True \
            or workspace_record.get("central_targets") is not True or workspace_record.get("namespace") != pub.NAMESPACE:
        fail("central_workspace_binding_invalid")
    actual = pub._configuration(root)
    current = pub._yaml(Path(config).read_text(encoding="utf-8"))
    if not isinstance(current, dict) or discovery.identity(current) != actual \
            or (workspace_record.get("cluster"), workspace_record.get("region"), workspace_record.get("account_id")) != (
                actual["cluster"], actual["region"], actual["account_id"]):
        fail("central_workspace_installation_mismatch")
    for key in ("project", "backend"):
        expected = current.get("project_name") if key == "project" else (current.get("backend") or {}).get("type", "eks")
        if workspace_record.get(key) != expected:
            fail("central_workspace_installation_mismatch")
    release_record = source_json(root / WORKSPACE_MARKER, pub.MAX_BYTES, private=True)
    if not isinstance(release_record, dict) or release_record.get("layout") != "installer-production/v1" \
            or not isinstance(release_record.get("release"), dict) or not isinstance(release_record.get("conflicts"), list):
        fail("central_workspace_release_invalid")
    for rel in ("scripts/lib/dbops_redeploy.py", "scripts/lib/dbops_scrape_publication.py",
                "scripts/lib/dbops_target_exclusions.py", "scripts/lib/dbops_discovery_settings.py",
                "installer/scripts/lib/dbops_cloudwatch_scope.py", "installer/scripts/cloudwatch-scope.py", "scripts/cloudwatch-scope.py",
                "scripts/central-target-sync.py"):
        expected = release_record["release"].get(rel)
        if rel in release_record["conflicts"] or not isinstance(expected, str) or not pub.SHA_RE.fullmatch(expected) \
                or digest(read_file(pub.safe_path(root, rel), pub.MAX_BYTES)) != expected \
                or digest(read_file(pub.safe_path(release_root, rel), pub.MAX_BYTES)) != expected:
            fail("central_workspace_release_changed")
    pin = pub.safe_path(root, ".dbops-state/kube-pin.env")
    provided = os.environ.get(pub.PIN_ENV)
    if provided is not None and provided != str(pin):
        fail("redeploy_pin_path_mismatch")
    if not os.environ.get("KUBECONFIG") or read_file(pin, 4096, private=True) is None:
        fail("redeploy_pin_required")
    os.environ[pub.PIN_ENV] = str(pin)
    if pub.read_pin() is None:
        fail("redeploy_pin_required")
    pub.kube_binding(actual)
    return root


def protected_sources(root):
    for rel in PROTECTED:
        path = pub.safe_path(root, rel)
        raw = read_file(path, pub.MAX_BYTES, required=False, private=True)
        if raw is not None:
            raw.decode("utf-8")
    fragments = pub.safe_path(root, pub.FRAGMENTS)
    if fragments.is_symlink() or fragments.exists() and not fragments.is_dir():
        fail("manual_fragments_invalid")
    if fragments.exists():
        for path in fragments.iterdir():
            if path.name.startswith(".") or path.suffix != ".yaml" or not path.is_file() or path.is_symlink():
                fail("manual_fragments_invalid")
            pub._yaml(read_file(path, pub.MAX_BYTES, private=True).decode("utf-8"))
    overlay = pub._read(root, pub.exclusions.OVERLAY_RELPATH)
    if overlay is not None:
        pub._yaml(overlay)
    pub.exclusions.parse_overlay(overlay)
    pub._discovery(root)
    return fragments


def approved_sources(root, installer_data):
    # The unified host stores central state beside its installer state.
    database = Path(installer_data).parent / "central" / "console.sqlite3"
    if not database.exists() and not database.is_symlink():
        return
    read_file(database, 64 * pub.MAX_BYTES, private=True)
    try:
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='repo_root'").fetchone()
            if row != (str(root),):
                fail("redeploy_approval_root_mismatch")
            latest = {}
            for (text,) in conn.execute("SELECT document FROM changes ORDER BY rowid DESC"):
                change = pub._load_json(text)
                if not isinstance(change, dict) or not isinstance(change.get("files"), list):
                    fail("redeploy_approval_invalid")
                for entry in change["files"]:
                    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                        fail("redeploy_approval_invalid")
                    rel = entry["path"]
                    if rel in PROTECTED or rel.startswith(pub.FRAGMENTS + "/"):
                        latest.setdefault(rel, (change, entry))
            for rel, (change, entry) in latest.items():
                if change.get("status") != "saved_local" or not pub.SHA_RE.fullmatch(entry.get("after_sha256", "")):
                    fail("redeploy_approval_not_applied")
                text = pub._read(root, rel)
                if text is None or digest(text.encode("utf-8")) != entry["after_sha256"]:
                    fail("redeploy_approved_source_changed")
    except sqlite3.Error:
        fail("redeploy_approval_unreadable")


def sources(root, installer_data):
    protected_sources(root)
    approved_sources(root, installer_data)
    return pub.source_binding(root)["sha256"]


def jobs_from_text(text, allow_empty=False):
    jobs = pub._yaml(text)
    if jobs == [] and allow_empty:
        return jobs
    pub._validate_jobs(jobs)
    return jobs


def render_plan(root, base, interval, timeout, version, sha):
    jobs = jobs_from_text(base)
    fake = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
        "name": pub.NAME, "namespace": pub.NAMESPACE, "uid": "redeploy-preview", "resourceVersion": "1",
        "labels": {"app.kubernetes.io/managed-by": "Helm"}, "annotations": {
            "meta.helm.sh/release-name": "prometheus", "meta.helm.sh/release-namespace": pub.NAMESPACE}},
        "data": {"prometheus.yml": yaml.safe_dump({"global": {"scrape_interval": interval,
            "scrape_timeout": timeout}, "scrape_configs": jobs}, sort_keys=False)}}
    text, ledger, report = pub.transform(root, fake, version, sha)
    return pub._yaml(text)["scrape_configs"], pub._load_json(ledger), report


def state_file(generated):
    root = Path(generated)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        fail("redeploy_generated_dir_invalid")
    return root / STATE


def save_state(path, value):
    if path.is_symlink():
        fail("redeploy_state_invalid")
    fd, temp = tempfile.mkstemp(prefix=".central-redeploy-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(pub._json(value).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def load_state(generated):
    path = state_file(generated)
    record = source_json(path, pub.MAX_BYTES, private=True)
    if not isinstance(record, dict) or set(record) != {
            "schema", "source", "config_sha256", "base_sha256", "rendered_sha256", "jobs", "ledger", "foreign", "retained", "pre_uid"} \
            or record["schema"] != "dbops.central.redeploy/v1" \
            or not isinstance(record["source"], str) or not pub.SHA_RE.fullmatch(record["source"]) \
            or not isinstance(record["config_sha256"], str) or not pub.SHA_RE.fullmatch(record["config_sha256"]):
        fail("redeploy_state_invalid")
    return record


class RedeployClient(pub.KubectlClient):
    def get_optional(self):
        if not self.context:
            fail("kube_context_not_bound")
        self._check_binding()
        try:
            proc = subprocess.run(["kubectl", "--context", self.context, "-n", pub.NAMESPACE,
                "get", "configmap", pub.NAME, "-o", "json", "--ignore-not-found=true"],
                capture_output=True, text=True, encoding="utf-8", errors="strict", timeout=60, shell=False)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            fail("kubectl_unavailable")
        if proc.returncode or len(proc.stdout.encode("utf-8")) > 2 * pub.MAX_BYTES:
            fail("kubectl_operation_failed")
        if proc.stdout == "":
            return None
        return pub._load_json(proc.stdout)


def _discovery_plan(root, config):
    installation = pub._configuration(root)
    overlay = discovery.load(root, installation)
    if overlay is None:
        return None
    current = pub._yaml(read_file(config, pub.MAX_BYTES).decode("utf-8"))
    if not isinstance(current, dict):
        fail("redeploy_discovery_invalid")
    monitoring = current.get("monitoring")
    monitoring = {} if monitoring is None else monitoring
    if not isinstance(monitoring, dict):
        fail("redeploy_discovery_invalid")
    configured = monitoring.get("auto_discovery")
    configured = {} if configured is None else configured
    if not isinstance(configured, dict):
        fail("redeploy_discovery_invalid")
    engines = overlay["auto_discovery"].get("enabled_engines", configured.get("enabled_engines", ["mysql", "postgresql"]))
    if (not isinstance(engines, list) or any(not isinstance(engine, str) or engine not in discovery.ENGINES
                                          for engine in engines) or len(set(engines)) != len(engines)):
        fail("redeploy_discovery_invalid")
    release = Path(__file__).resolve().parents[2]
    cli = pub.safe_path(release, "scripts/central-target-sync.py")
    try:
        planner = runpy.run_path(str(cli), run_name="_dbops_redeploy_discovery")
        desired_fn, error_type, content_errors = (planner[key] for key in ("_desired", "PubError", "CONTENT_ERRORS"))
    except (Exception, SystemExit):
        fail("redeploy_discovery_planner_unavailable")
    try:
        desired = desired_fn(dict(overlay["auto_discovery"], enabled_engines=engines), installation)
    except error_type as exc:
        code = exc.code if exc.code in content_errors else "invalid"
        fail("redeploy_discovery_" + code)
    except Exception:
        fail("redeploy_discovery_planner_unavailable")
    data = desired.get("data") if isinstance(desired, dict) else None
    if not isinstance(data, dict) or set(data) != {"enabled_engines", "accounts.yaml", "excluded_identifiers"}:
        fail("redeploy_discovery_invalid")
    return data


def preflight(installer_data, config, generated, client_factory=RedeployClient):
    root = binding(installer_data, config)
    if root is None:
        return False
    sha = sources(root, installer_data)
    approved = pub.source_binding(root)
    if approved["sha256"] != sha:
        fail("redeploy_sources_changed")
    config_sha = digest(read_file(config, pub.MAX_BYTES))
    _discovery_plan(root, config)
    if digest(read_file(config, pub.MAX_BYTES)) != config_sha or sources(root, installer_data) != sha:
        fail("redeploy_sources_changed")
    client = client_factory()
    client.bind(pub._configuration(root), approved["kube"])
    before = client.get_optional() if hasattr(client, "get_optional") else client.get()
    if before is None:
        if state_file(generated).exists() or state_file(generated).is_symlink():
            fail("redeploy_state_without_prometheus")
        if any(pub.safe_path(root, path).exists() for path in (
                pub.DISCOVERY_PATH, pub.exclusions.OVERLAY_RELPATH, pub.FRAGMENTS)):
            fail("redeploy_source_requires_existing_prometheus")
        return True
    pub._owned(before)
    doc = pub._yaml(before["data"]["prometheus.yml"])
    if not isinstance(doc, dict):
        fail("redeploy_live_config_invalid")
    jobs = doc.get("scrape_configs")
    pub._validate_jobs(jobs)
    ledger = pub._ledger(before["metadata"])
    stripped = pub._strip_owned(jobs, ledger)
    pub._untracked_drop(stripped)
    if ledger and not any(pub.safe_path(root, path).exists() for path in (
            pub.DISCOVERY_PATH, pub.exclusions.OVERLAY_RELPATH, pub.FRAGMENTS)):
        fail("redeploy_owned_jobs_without_sources")
    base_names = {job["job_name"] for job in stripped}
    foreign = {job["job_name"]: pub._hash(job) for job in stripped if job["job_name"] not in pub.PLATFORM_JOBS}
    retained = {job["job_name"]: pub._hash(job) for job in jobs if job["job_name"] not in base_names}
    save_state(state_file(generated), {"schema": "dbops.central.redeploy/v1", "source": sha, "config_sha256": config_sha,
        "base_sha256": None, "rendered_sha256": None, "jobs": None, "ledger": None,
        "foreign": foreign, "retained": retained, "pre_uid": before["metadata"]["uid"]})
    return True


def discovery_data(installer_data, config, generated):
    root = binding(installer_data, config)
    if root is None:
        fail("redeploy_not_bound")
    sha = sources(root, installer_data)
    config_sha = digest(read_file(config, pub.MAX_BYTES))
    state = state_file(generated)
    if state.exists() or state.is_symlink():
        record = load_state(generated)
        if record["source"] != sha or record["config_sha256"] != config_sha:
            fail("redeploy_sources_changed")
    desired = _discovery_plan(root, config)
    if desired is None:
        return "unchanged"
    if not state.is_file():
        fail("redeploy_state_missing")
    directory = Path(tempfile.mkdtemp(prefix="central-discovery-", dir=Path(generated)))
    written = []
    complete = False
    try:
        os.chmod(directory, 0o700)
        for name, text in desired.items():
            if not isinstance(text, str) or len(text.encode("utf-8")) > pub.MAX_BYTES:
                fail("redeploy_discovery_invalid")
            path = directory / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            written.append(path)
            with os.fdopen(fd, "wb") as stream:
                stream.write(text.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            if read_file(path, pub.MAX_BYTES, private=True) != text.encode("utf-8"):
                fail("redeploy_discovery_readback_mismatch")
        if (binding(installer_data, config) != root or sources(root, installer_data) != sha
                or digest(read_file(config, pub.MAX_BYTES)) != config_sha):
            fail("redeploy_sources_changed")
        complete = True
        return directory.name
    finally:
        if not complete:
            for path in written:
                path.unlink()
            directory.rmdir()


def render(installer_data, config, generated, extra, candidate, interval, timeout):
    root = binding(installer_data, config)
    if root is None:
        fail("redeploy_not_bound")
    record = load_state(generated)
    sha = sources(root, installer_data)
    if sha != record["source"]:
        fail("redeploy_sources_changed")
    extra = Path(extra)
    if extra.is_symlink() or extra.parent != Path(generated):
        fail("redeploy_generated_file_invalid")
    base = read_file(extra, pub.MAX_BYTES)
    applied = read_file(candidate, pub.MAX_BYTES)
    version = "console-" + sha[:32]
    expected, ledger, report = render_plan(root, base.decode("utf-8"), interval, timeout, version, sha)
    # The apply CLI emits YAML anchors; compare parsed jobs to an independent plan before engine OFF.
    try:
        cli_jobs = yaml.safe_load(applied.decode("utf-8"))
    except yaml.YAMLError:
        fail("redeploy_apply_invalid")
    pub._validate_jobs(cli_jobs)
    base_jobs = jobs_from_text(base.decode("utf-8"))
    manual, manual_report = pub.exclusions.merge_manual(base_jobs, str(pub.safe_path(root, pub.FRAGMENTS)),
        namespace=pub.NAMESPACE, variant="production", interval=interval, timeout=timeout)
    planned, plan_report = pub.exclusions.plan_jobs(manual,
        pub.exclusions.parse_overlay(pub._read(root, pub.exclusions.OVERLAY_RELPATH)),
        cluster=pub._configuration(root)["cluster"])
    if any(plan_report[key] for key in ("ignored", "unverified", "no_job")) or cli_jobs != planned:
        fail("redeploy_apply_mismatch")
    if any(name in record["retained"] for name in {job["job_name"] for job in expected}) \
            or any(name not in record["foreign"] for name in {job["job_name"] for job in expected}
                   if name not in pub.PLATFORM_JOBS and not name.endswith("-manual")):
        fail("redeploy_ownership_mismatch")
    text = base if expected == base_jobs else yaml.safe_dump(expected, allow_unicode=True, sort_keys=False, width=4096).encode("utf-8")
    if jobs_from_text(text.decode("utf-8"), allow_empty=True) != expected or sources(root, installer_data) != sha:
        fail("redeploy_sources_changed")
    record.update(base_sha256=digest(base), rendered_sha256=digest(text), jobs=expected, ledger=ledger)
    # State first; no Helm call is allowed if a file write/readback fails.
    save_state(state_file(generated), record)
    fd, temp = tempfile.mkstemp(prefix=".central-scrape-", dir=extra.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, extra)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    if digest(read_file(extra, pub.MAX_BYTES)) != record["rendered_sha256"]:
        fail("redeploy_render_readback_mismatch")
    return report


def verify(installer_data, config, generated, extra):
    root = binding(installer_data, config)
    if root is None:
        return False
    record = load_state(generated)
    if (not isinstance(record["jobs"], list)
            or sources(root, installer_data) != record["source"]
            or digest(read_file(extra, pub.MAX_BYTES)) != record["rendered_sha256"]):
        fail("redeploy_render_changed")
    return True


def final(installer_data, config, generated, extra, client_factory=pub.KubectlClient):
    root = binding(installer_data, config)
    if root is None:
        return False
    record = load_state(generated)
    if not isinstance(record["jobs"], list) or not isinstance(record["ledger"], dict) \
            or not isinstance(record["foreign"], dict) or not isinstance(record["retained"], dict) \
            or sources(root, installer_data) != record["source"] \
            or digest(read_file(extra, pub.MAX_BYTES)) != record["rendered_sha256"]:
        fail("redeploy_sources_changed")
    approved = pub.source_binding(root)
    if approved["sha256"] != record["source"]:
        fail("redeploy_sources_changed")
    client = client_factory()
    client.bind(pub._configuration(root), approved["kube"])
    before = client.get()
    pub._owned(before)
    doc = pub._yaml(before["data"]["prometheus.yml"])
    jobs = doc.get("scrape_configs") if isinstance(doc, dict) else None
    pub._validate_jobs(jobs)
    expected = record["jobs"]
    if expected != []:
        pub._validate_jobs(expected)
    names = {job["job_name"] for job in expected}
    foreign = {job["job_name"]: pub._hash(job) for job in jobs if job["job_name"] in record["foreign"]}
    retained = {job["job_name"]: pub._hash(job) for job in jobs if job["job_name"] in record["retained"]}
    if (any(name not in names for name in record["retained"])
            or any(job["job_name"] not in names and job["job_name"] not in record["foreign"] for job in jobs)
            or [job for job in jobs if job["job_name"] in names] != expected
            or foreign != record["foreign"] or retained != record["retained"]):
        fail("redeploy_live_jobs_mismatch")
    ledger = dict(record["ledger"], uid=before["metadata"]["uid"])
    if not record["source"] == ledger.get("source_sha256") or not all(
            entry.get("job") in names and pub._hash(next(job for job in expected if job["job_name"] == entry["job"])) == entry.get("sha256")
            for entry in ledger.get("records", [])):
        fail("redeploy_ledger_mismatch")
    value = pub._json(ledger)
    if before["metadata"]["annotations"].get(pub.ANNOTATION) == value:
        return True
    ops = [op for op in pub.cas_patch(before, before["data"]["prometheus.yml"], value)
           if op["path"] != "/data/prometheus.yml"]
    client.patch(ops)
    observed = client.get()
    pub._owned(observed)
    annotations = dict(before["metadata"]["annotations"], **{pub.ANNOTATION: value})
    if observed["metadata"]["uid"] != before["metadata"]["uid"] \
            or observed["metadata"]["labels"] != before["metadata"]["labels"] \
            or observed["metadata"]["annotations"] != annotations \
            or observed["data"] != before["data"] or observed.get("binaryData") != before.get("binaryData"):
        fail("redeploy_ledger_readback_mismatch")
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "discovery-data", "render", "verify", "final"))
    parser.add_argument("--installer-data", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--generated", required=True)
    parser.add_argument("--scrape-file")
    parser.add_argument("--candidate")
    parser.add_argument("--interval")
    parser.add_argument("--timeout")
    args = parser.parse_args(argv)
    try:
        if args.action == "preflight":
            if preflight(args.installer_data, args.config, args.generated):
                root = binding(args.installer_data, args.config)
                active = any(pub.safe_path(root, path).exists() for path in (
                    pub.DISCOVERY_PATH, pub.exclusions.OVERLAY_RELPATH))
                active = active or pub.safe_path(root, pub.FRAGMENTS).exists()
                print("active" if active else "bound")
            else:
                print("unbound")
        elif args.action == "discovery-data":
            print(discovery_data(args.installer_data, args.config, args.generated))
        elif args.action == "render":
            render(args.installer_data, args.config, args.generated, args.scrape_file,
                   args.candidate, args.interval, args.timeout)
        elif args.action == "verify":
            verify(args.installer_data, args.config, args.generated, args.scrape_file)
        else:
            final(args.installer_data, args.config, args.generated, args.scrape_file)
    except (ValueError, OSError, UnicodeError, KeyError, TypeError) as exc:
        print("dbops_redeploy: fail-closed: " + (str(exc) if isinstance(exc, pub.PublicationError)
                                                  else "redeploy_input_invalid"), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
