"""Deterministic fixture paths for DBOPS UI/test child processes (opt-in).

When DBOPS_FIXTURE_ROOT is unset, every helper reproduces the exact
tempfile-based behavior the calling test files used before this module
existed: random names, same parent directory, same caller-owned cleanup
contract (write/close/unlink, or rmtree). Nothing changes by default.

When DBOPS_FIXTURE_ROOT is set, paths become deterministic, keyed by
(scope, prefix). `scope` must be a stable identifier the caller already
owns -- unittest.TestCase.id(), or a literal case/name string a
module-level helper already receives -- never a global/file-wide counter,
so re-ordering, subsetting (-k), or retrying the test run does not change
the resulting path. This lets a guard pre-enumerate exact argv.
"""
import os
import re
import tempfile
from pathlib import Path

_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")

# process-local only: (root, scope, prefix) -> next index.
# Not persisted, not shared across processes; purely a within-run
# disambiguator for a scope that calls a helper more than once.
_counters = {}


def _sanitize(text):
    return _SAFE.sub("_", str(text)).strip("_") or "scope"


def _root():
    value = os.environ.get("DBOPS_FIXTURE_ROOT")
    return value if value else None


def _next(root, scope, prefix):
    key = (root, _sanitize(scope), _sanitize(prefix))
    index = _counters.get(key, 0)
    _counters[key] = index + 1
    return index


def cjs_file(dir_hint, scope):
    """Path for a throwaway .cjs script. Created (touched), empty, caller
    writes content and unlinks when done -- same contract as the
    NamedTemporaryFile(delete=False) pattern this replaces.
    """
    root = _root()
    if root is None:
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".cjs", delete=False, encoding="utf-8", dir=dir_hint)
        handle.close()
        return handle.name
    index = _next(root, scope, "cjs")
    folder = Path(root) / "cjs" / _sanitize(scope)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("%04d.cjs" % index)
    path.touch()
    return os.fspath(path)


def temp_dir(prefix, scope):
    """Path for a scratch directory. Created, empty, caller owns cleanup
    (addCleanup(shutil.rmtree, ...) keeps working unchanged).
    """
    root = _root()
    if root is None:
        return tempfile.mkdtemp(prefix=(prefix + "-") if prefix else None)
    index = _next(root, scope, prefix)
    folder = Path(root) / "dir" / _sanitize(prefix) / _sanitize(scope) / ("%04d" % index)
    folder.mkdir(parents=True, exist_ok=True)
    return os.fspath(folder)
