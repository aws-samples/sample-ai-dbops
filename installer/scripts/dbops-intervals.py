#!/usr/bin/env python3
"""dbops-intervals.py — 수집 주기(tier) CLI 진입점.

scripts/lib/dbops_intervals 패키지의 단일 해석 경로를 쉘/운영자가 쓰도록 노출한다.
    python3 scripts/dbops-intervals.py validate
    python3 scripts/dbops-intervals.py seconds realtime
    python3 scripts/dbops-intervals.py render mysql realtime <src> --out <out>
    python3 scripts/dbops-intervals.py set realtime 5
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))

from dbops_intervals.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
