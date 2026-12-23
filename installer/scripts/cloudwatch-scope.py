#!/usr/bin/env python3
"""Render the installer CloudWatch resource scope using the release library."""
import importlib.util
from pathlib import Path
import sys

path = Path(__file__).parent / 'lib/dbops_cloudwatch_scope.py'
spec = importlib.util.spec_from_file_location('dbops_cloudwatch_scope', path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

if __name__ == '__main__':
    sys.exit(module.main())
