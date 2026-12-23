#!/usr/bin/env python3
"""Local entrypoint. Reads a rendered JSON config; never deploys on import."""
import sys
from pathlib import Path
if sys.version_info < (3, 7):
    print("Python 3.7 or newer is required", file=sys.stderr)
    raise SystemExit(6)
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from dbops_autoscaler.cli import main
if __name__ == "__main__":
    raise SystemExit(main())
