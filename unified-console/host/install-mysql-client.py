#!/usr/bin/env python3
"""Install the pinned host MySQL batch client from a verified code release."""
import argparse
import functools
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


PIN = b"PyMySQL==1.2.3 --hash=sha256:14f1c68e2ed859243ae5ca41ffbe677027fc46bc136a9f0be8a4e928e5e7415a\n"
SOURCE = "scripts/dbops-mysql.py"
REQUIREMENTS = "scripts/requirements-mysql.txt"
TARGET = "/usr/local/bin/dbops-mysql"


class InstallError(RuntimeError):
    pass


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def installed_version(python):
    result = _run(
        [python, "-c", "import importlib.metadata as m; print(m.version('PyMySQL'))"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def install(app, python, target):
    app, target = Path(app), Path(target)
    source, requirements = app / SOURCE, app / REQUIREMENTS
    if (source.is_symlink() or requirements.is_symlink() or target.is_symlink()
            or not source.is_file() or not requirements.is_file()
            or requirements.read_bytes() != PIN):
        raise InstallError("Verified MySQL client release files are missing or invalid")
    original = source.read_bytes()
    if not original.startswith(b"#!/usr/bin/env python3\n") or len(original) > 1024 * 1024:
        raise InstallError("Verified MySQL client source is invalid")
    payload = b"#!" + os.fsencode(python) + b"\n" + original.split(b"\n", 1)[1]
    try:
        version = installed_version(python)
        if version != b"1.2.3":
            _run([python, "-m", "pip", "install", "--disable-pip-version-check",
                  "--only-binary=:all:", "--require-hashes", "--no-deps", "-r", str(requirements)],
                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=True)
            if installed_version(python) != b"1.2.3":
                raise InstallError("Pinned PyMySQL installation could not be verified")
    except (OSError, subprocess.SubprocessError):
        raise InstallError("Pinned PyMySQL installation failed") from None
    if target.exists():
        if target.is_symlink() or not target.is_file():
            raise InstallError("MySQL client installation target is unsafe")
        if stat.S_IMODE(target.stat().st_mode) == 0o755 and target.read_bytes() == payload:
            return "unchanged"
    fd, temporary = tempfile.mkstemp(prefix=".dbops-mysql-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o755)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return "installed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--target", type=Path, default=Path(TARGET))
    args = parser.parse_args()
    try:
        install(args.app, sys.executable, args.target)
    except (InstallError, OSError, subprocess.SubprocessError):
        print("Host MySQL client installation failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
