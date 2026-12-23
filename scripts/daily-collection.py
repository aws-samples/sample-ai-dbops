#!/usr/bin/env python3
"""daily-collection.py — 일일 수집 CLI 진입점(scripts/lib/dbops_daily.cli).

로컬 전용: validate / set-time [--engine E] / next-run / render / scrape-config
클러스터 변경은 사람이 명시 승인으로만: apply --approve / suspend --approve
    python3 scripts/daily-collection.py next-run --config custom-metrics/monitoring-config.yaml
    python3 scripts/daily-collection.py set-time --config custom-metrics/monitoring-config.yaml --engine postgresql --time 04:30 --timezone UTC
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))

from dbops_daily.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
