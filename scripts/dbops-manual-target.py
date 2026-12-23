#!/usr/bin/env python3
"""Manual (self-managed) monitoring target registration CLI.

Catalog, validation, planning and local file rendering are always safe. A cluster apply needs
``--approve --enable-live --enable-live-writes`` together, and even then deletion goes through the
retirement engine's UID-precondition path with its shared lease. Nothing in this file calls a
cluster, AWS or a database by default, and no database is ever modified.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import stat
import tempfile
import sys
from pathlib import Path

if sys.version_info < (3, 7):
    print("Python 3.7 or newer is required", file=sys.stderr)
    raise SystemExit(6)

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS / "lib"))

EXIT_OK = 0
EXIT_REFUSED = 4
EXIT_INVALID = 5
EXIT_BLOCKED = 6


def _repo(options) -> Path:
    return Path(options.repo).resolve() if options.repo else SCRIPTS.parent


def _target_from(options) -> dict:
    if options.file:
        path = Path(options.file).resolve()
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".json":
            return json.loads(text)
        import yaml
        return yaml.safe_load(text)
    target = {"id": options.id, "engine": options.engine, "host": options.host,
              "grade": options.grade}
    if options.port:
        target["port"] = options.port
    if options.database:
        target["database"] = options.database
    if options.service_name:
        target["service_name"] = options.service_name
    if options.username:
        target["username"] = options.username
    if options.secret_name:
        target["secret_name"] = options.secret_name
    if options.tls_mode:
        target["tls"] = {"mode": options.tls_mode, "insecure_ack": options.tls_insecure_ack or ""}
    elif options.tls_insecure_ack:
        target["tls"] = {"insecure_ack": options.tls_insecure_ack}
    if options.label:
        labels = {}
        for pair in options.label:
            if "=" not in pair:
                raise ValueError("--label expects KEY=VALUE, got %r" % pair)
            key, value = pair.split("=", 1)
            labels[key.strip()] = value.strip()
        target["labels"] = labels
    if options.reason:
        target["reason"] = options.reason
    return target


def _snapshot_from(options):
    if not getattr(options, "snapshot", None):
        return None
    body = json.loads(Path(options.snapshot).read_text(encoding="utf-8"))
    from dbops_manual import snapshot as snap
    return snap.build(namespace=body.get("namespace") or "",
                      objects=body.get("objects") or [], workloads=body.get("workloads") or [],
                      complete=bool(body.get("complete")),
                      reserved_db_instances=body.get("reserved_db_instances") or [],
                      recorded_deployment_uid=body.get("recorded_deployment_uid") or "",
                      errors=body.get("errors") or [])


def _print(body) -> None:
    print(json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--repo", default="", help="repository root (default: this script's repo)")
    root.add_argument("--registry", default="", help="registry file, relative to the repo root")
    sub = root.add_subparsers(dest="command")

    sub.add_parser("engines", help="supported and refused engines, with reasons")
    sub.add_parser("catalog", help="catalog, paths and standing limitations")
    sub.add_parser("list", help="registered targets in the console section shape")

    for name in ("validate", "plan-register"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--id")
        cmd.add_argument("--engine")
        cmd.add_argument("--host")
        cmd.add_argument("--port", type=int)
        cmd.add_argument("--database", default="")
        cmd.add_argument("--service-name", dest="service_name", default="")
        cmd.add_argument("--username", default="")
        cmd.add_argument("--secret-name", dest="secret_name", default="")
        cmd.add_argument("--tls-mode", dest="tls_mode", default="")
        cmd.add_argument("--tls-insecure-ack", dest="tls_insecure_ack", default="")
        cmd.add_argument("--label", action="append", default=[])
        cmd.add_argument("--grade", default="silver")
        cmd.add_argument("--file", default="", help="read the target from a YAML/JSON file")
        cmd.add_argument("--reason", default="")
        cmd.add_argument("--snapshot", default="", help="live-state snapshot JSON (read-only)")

    for name in ("plan-remove", "rollback-payload"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--id", required=True)
        cmd.add_argument("--reason", default="")
        if name == "plan-remove":
            cmd.add_argument("--snapshot", default="")
            cmd.add_argument("--defer", action="store_true",
                             help="stop after the retirement marker; delete later")
            cmd.add_argument("--operator", default="")

    write = sub.add_parser("write", help="write a plan's files locally (no cluster call)")
    write.add_argument("--plan", required=True, help="plan JSON produced by plan-register/-remove")
    write.add_argument("--yes", action="store_true", required=False)

    apply_cmd = sub.add_parser("apply", help="explicit runner; all three gates are required")
    apply_cmd.add_argument("--plan", required=True)
    apply_cmd.add_argument("--approve", action="store_true")
    apply_cmd.add_argument("--enable-live", dest="enable_live", action="store_true")
    apply_cmd.add_argument("--enable-live-writes", dest="enable_live_writes",
                           action="store_true")
    # No --write-local: writing files is the separate "write --yes" subcommand, run before an
    # apply, so a refused live read-back never leaves edited files behind.
    apply_cmd.add_argument("--operator", default="")
    apply_cmd.add_argument("--kubectl", default="kubectl")

    saved = sub.add_parser("publish-saved", help="publish exactly one approved saved registration")
    saved.add_argument("--id", required=True)
    saved.add_argument("--digest", required=True)
    saved.add_argument("--approve", action="store_true")
    saved.add_argument("--enable-live", dest="enable_live", action="store_true")
    saved.add_argument("--enable-live-writes", dest="enable_live_writes", action="store_true")

    snap = sub.add_parser("discover", help="read-only live snapshot (needs --enable-live)")
    snap.add_argument("--enable-live", dest="enable_live", action="store_true")
    snap.add_argument("--namespace", default="")
    snap.add_argument("--kubectl", default="kubectl")
    return root


def _live_runner(options, namespace):
    """Build the live runner. Reached only from an explicitly gated subcommand."""
    from dbops_retirement import config as retire_config, kube, locks
    from dbops_manual.apply import LiveRunner
    settings = retire_config.load(dict(os.environ, DBOPS_RETIREMENT_NAMESPACE=namespace))
    retire_config.require_write_coordination(settings)
    client = kube.KubectlClient(kubectl=options.kubectl,
                                delete_retries=settings.delete_retries)
    lease = locks.DeploymentLease(settings.state_table, settings.lease_region)
    return LiveRunner(client, lease=lease, owner=options.operator or settings.operator,
                      kubectl=options.kubectl)


class _SavedPublicationError(ValueError):
    pass


@contextmanager
def _publication_snapshot(repo, binding):
    source = Path(os.environ.get("KUBECONFIG", ""))
    if not source.is_absolute() or source.is_symlink() or not source.is_file() \
            or hashlib.sha256(str(source.resolve()).encode()).hexdigest() != binding.get("path_sha256"):
        raise _SavedPublicationError("saved_publication_snapshot_refused")
    with source.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024 or hashlib.sha256(raw).hexdigest() != binding.get("file_sha256"):
        raise _SavedPublicationError("saved_publication_kubeconfig_changed")
    generated = Path(repo).resolve() / ".generated"
    if generated.is_symlink():
        raise _SavedPublicationError("saved_publication_snapshot_refused")
    generated.mkdir(mode=0o700, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="manual-publication-", dir=generated))
    folder_info = folder.stat()
    path = folder / "kubeconfig"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        yield path
    finally:
        # Never recursively remove or follow a directory that replaced our private snapshot.
        current = folder.lstat()
        if not folder.is_symlink() and (current.st_dev, current.st_ino) == (folder_info.st_dev, folder_info.st_ino):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            folder.rmdir()


def _check_snapshot(path, binding):
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        raise _SavedPublicationError("saved_publication_kubeconfig_changed")
    if os.name != "nt" and (stat.S_IMODE(path.stat().st_mode) != 0o600
                            or stat.S_IMODE(path.parent.stat().st_mode) != 0o700):
        raise _SavedPublicationError("saved_publication_snapshot_refused")
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if hashlib.sha256(raw).hexdigest() != binding["file_sha256"]:
        raise _SavedPublicationError("saved_publication_kubeconfig_changed")
    return raw


def _check_publication_credentials(raw, installation):
    import yaml
    try:
        user = yaml.safe_load(raw)["users"][0]["user"]
        execute = user["exec"]
        expected = ["--region", installation["region"], "eks", "get-token",
                    "--cluster-name", installation["cluster"]]
        profile = os.environ.get("AWS_PROFILE") or os.environ.get("AWS_DEFAULT_PROFILE")
        if os.environ.get("AWS_PROFILE") and os.environ.get("AWS_DEFAULT_PROFILE") \
                and os.environ["AWS_PROFILE"] != os.environ["AWS_DEFAULT_PROFILE"]:
            raise ValueError()
        if set(user) != {"exec"} or not isinstance(execute, dict) \
                or set(execute) - {"apiVersion", "command", "args", "env", "interactiveMode", "provideClusterInfo"} \
                or execute.get("apiVersion") not in ("client.authentication.k8s.io/v1beta1", "client.authentication.k8s.io/v1") \
                or execute.get("command") != "aws" \
                or execute.get("args") not in (expected, expected + ["--output", "json"]) \
                or execute.get("interactiveMode", "IfAvailable") not in ("IfAvailable", "Never") \
                or execute.get("provideClusterInfo", False) is not False:
            raise ValueError()
        environment = execute.get("env") or []
        if environment != [] and (not profile or environment != [{"name": "AWS_PROFILE", "value": profile}]):
            raise ValueError()
    except (KeyError, IndexError, TypeError, ValueError, yaml.YAMLError):
        raise _SavedPublicationError("saved_publication_credentials_unproven") from None


def _check_publication_identity(installation, command):
    try:
        code, output, _ = command(["aws", "sts", "get-caller-identity", "--region", installation["region"],
                                   "--output", "json", "--no-cli-pager"], timeout=60)
        body = json.loads(output) if code == 0 else None
        if not isinstance(body, dict) or not isinstance(body.get("Account"), str):
            raise ValueError()
    except Exception:
        raise _SavedPublicationError("saved_publication_identity_unavailable") from None
    if body["Account"] != installation["account_id"]:
        raise _SavedPublicationError("saved_publication_identity_mismatch")


def _publish_saved(options, repo):
    # This command never prints arbitrary exception text, kubectl output or Secret data.
    from dbops_manual import api
    from dbops_manual.apply import LiveRunner
    from dbops_retirement import kube
    stage = "preflight"
    try:
        if not (options.approve and options.enable_live and options.enable_live_writes):
            raise ValueError("publication gates missing")
        if options.registry:
            raise ValueError("alternate registries are not allowed for saved publication")
        plan = api.saved_publication_plan(repo, options.id, options.digest)
        installation = api.publication_installation(repo)
        binding = api.publication_context(repo)
        if binding.get("status") != "bound":
            raise ValueError("approved local kube context is unavailable")
        plan = api.saved_publication_plan(repo, options.id, options.digest, kube_binding=binding)
        credentials = {key: value for key, value in os.environ.items() if key.startswith("AWS_") or key in ("PATH", "HOME")}
        with _publication_snapshot(repo, binding) as snapshot:
            _check_publication_credentials(_check_snapshot(snapshot, binding), installation)
            _check_publication_identity(installation, kube.default_runner)
            def scoped(argv, **kwargs):
                if credentials != {key: value for key, value in os.environ.items() if key.startswith("AWS_") or key in ("PATH", "HOME")}:
                    raise _SavedPublicationError("saved_publication_credentials_changed")
                _check_publication_credentials(_check_snapshot(snapshot, binding), installation)
                return kube.default_runner([argv[0], "--kubeconfig", str(snapshot),
                                            "--context", binding["context"], *argv[1:]], **kwargs)
            client = kube.KubectlClient(runner=scoped)
            runner = LiveRunner(client, command_runner=scoped, publication_binding=binding)
            stage = "apply"
            result = api.apply_plan(plan, runner=runner, approve=True, enable_live=True,
                                    enable_live_writes=True, repo=repo)
        _print({"schema": "dbops-manual-publication-result/1", "status": "published_pending",
                "target_id": options.id, "digest": options.digest, "exporter_applied": True,
                "resource_count": len(result["resources"]),
                "applied_resources": [{"kind": row["kind"], "name": row["name"]}
                                      for row in result["resources"]],
                "collector_verified": False})
        return EXIT_OK
    except Exception as error:
        code = str(error) if isinstance(error, _SavedPublicationError) else "saved_publication_refused"
        body = {"schema": "dbops-manual-publication-result/1", "status": "failed",
                "error": code, "collector_verified": False}
        body.update(_failure_progress(stage, getattr(error, "publication_progress", None)))
        _print(body)
        return EXIT_BLOCKED


def _failure_progress(stage, progress):
    """Which owned objects were written before the failure: kind/name only, never output.

    Before the apply nothing in the cluster is written (reads, STS and a local kubeconfig
    snapshot only). A failure inside the apply without recorded progress stays unknown.
    """
    if isinstance(progress, dict) and progress.get("stage") == "apply_owned":
        return {"failed_stage": "apply_owned", "applied_resources": list(progress.get("applied") or []),
                "uncertain_resource": progress.get("uncertain"),
                "not_attempted_resources": list(progress.get("not_attempted") or [])}
    if stage == "preflight" or (isinstance(progress, dict) and progress.get("stage") == "before_apply"):
        return {"failed_stage": "preflight", "applied_resources": []}
    return {"failed_stage": "apply_unknown"}


def main(argv=None) -> int:
    options = parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if not options.command:
        parser().print_help()
        return 2
    from dbops_manual import api
    from dbops_manual.apply import ApplyBlocked, BlockedRunner, apply_plan, write_files
    from dbops_manual.errors import ManualTargetError
    repo = _repo(options)
    registry_file = options.registry or None
    if options.command == "publish-saved":
        return _publish_saved(options, repo)
    try:
        if options.command == "engines":
            _print(api.catalog(repo, registry_file=registry_file)["engines"])
        elif options.command == "catalog":
            _print(api.catalog(repo, registry_file=registry_file))
        elif options.command == "list":
            _print(api.list_targets(repo, registry_file=registry_file))
        elif options.command == "validate":
            _print(api.validate_target(repo, _target_from(options), registry_file=registry_file,
                                       snapshot=_snapshot_from(options)))
        elif options.command == "plan-register":
            plan = api.plan_register(repo, _target_from(options), reason=options.reason,
                                     snapshot=_snapshot_from(options),
                                     registry_file=registry_file)
            _print(plan)
            return EXIT_OK if plan["applyable"] else EXIT_REFUSED
        elif options.command == "plan-remove":
            plan = api.plan_remove(repo, options.id, reason=options.reason,
                                   snapshot=_snapshot_from(options), defer=options.defer,
                                   registry_file=registry_file, operator=options.operator)
            _print(plan)
            return EXIT_OK if plan["applyable"] else EXIT_REFUSED
        elif options.command == "rollback-payload":
            _print(api.rollback_payload(repo, options.id, registry_file=registry_file))
        elif options.command == "write":
            plan = json.loads(Path(options.plan).read_text(encoding="utf-8"))
            _print(write_files(plan, repo=repo, yes=bool(options.yes)))
        elif options.command == "discover":
            if not options.enable_live:
                raise ApplyBlocked("discovery reads the cluster; pass --enable-live to allow it")
            from dbops_manual import snapshot as snap
            from dbops_retirement import kube
            namespace = options.namespace or api.catalog(repo)["namespace"]
            _print(snap.discover(kube.KubectlClient(kubectl=options.kubectl),
                                 namespace=namespace))
        elif options.command == "apply":
            plan = json.loads(Path(options.plan).read_text(encoding="utf-8"))
            runner = BlockedRunner()
            if options.approve and options.enable_live and options.enable_live_writes:
                runner = _live_runner(options, plan["namespace"])
            _print(apply_plan(plan, runner=runner, approve=bool(options.approve),
                              enable_live=bool(options.enable_live),
                              enable_live_writes=bool(options.enable_live_writes),
                              write_local=False, repo=repo))
        else:                                                           # pragma: no cover
            parser().print_help()
            return 2
    except ManualTargetError as exc:
        _print({"error": exc.as_dict()})
        return EXIT_INVALID
    except ApplyBlocked as exc:
        _print({"error": {"reason": "apply_blocked", "message": str(exc)}})
        return EXIT_BLOCKED
    except ValueError as exc:
        _print({"error": {"reason": "invalid_input", "message": str(exc)}})
        return EXIT_INVALID
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
