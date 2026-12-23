#!/usr/bin/env python3
import importlib.util
from pathlib import Path
import sys

_path = Path(__file__).resolve().parent / "lib" / "dbops_redis_scrape.py"
_spec = importlib.util.spec_from_file_location("_dbops_redis_scrape_cli", _path)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
main = _module.main

if __name__ == "__main__":
    sys.exit(main())
