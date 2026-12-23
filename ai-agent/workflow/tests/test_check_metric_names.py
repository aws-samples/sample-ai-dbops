"""
Health Check 식이 쓰는 커스텀 지표 이름이 실제 수집기 정의(custom-metrics/*/sql-exporter/*.yaml)에 있는지 확인한다.
이름이 어긋나면 점검이 늘 "no_data: 시계열 없음"(UNKNOWN)이 된다 (예: HC-MY-MDL 의 ..._pending vs ..._pending_count).

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests
"""

import re
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import checks  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
# sql_exporter 형식(metric_name 목록)을 쓰는 엔진과 정의 파일 위치
COLLECTORS = {"mysql": "mysql/sql-exporter", "sqlserver": "sqlserver"}
# sql_exporter 커스텀 지표 접두사 (내장 exporter 지표 mysql_global_*, aws_rds_* 등은 대상 아님)
CUSTOM = re.compile(r"\b((?:mysql|sqlserver)_(?:rt|std|deep)_[a-z0-9_]+)")


def _defined(engine: str) -> set[str]:
    names = set()
    for f in (REPO / "custom-metrics" / COLLECTORS[engine]).glob("*.yaml"):
        doc = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        names |= {m["metric_name"] for m in doc.get("metrics", []) if isinstance(m, dict) and m.get("metric_name")}
    return names


@pytest.mark.parametrize("engine", sorted(COLLECTORS))
def test_check_metrics_exist_in_collectors(engine):
    defined = _defined(engine)
    if not defined:
        pytest.skip("수집기 정의 파일 없음")
    missing = []
    for c in checks.CHECKS[engine]:
        for name in CUSTOM.findall(c.get("expr", "")):
            if name not in defined:
                missing.append(f"{c['id']}: {name}")
    assert not missing, f"수집기에 없는 지표: {missing}"
