#!/usr/bin/env python3
"""Thin entry point. Logic: lib/dbops_redis_scripts.py (same bytes in scripts/ and installer/scripts/)."""
import importlib.util
from pathlib import Path
import sys

_here = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("_dbops_redis_scripts_cli", _here / "lib" / "dbops_redis_scripts.py")
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)

if __name__ == "__main__":
    sys.exit(_module.main(sys.argv[1:], default_root=_here.parent))
