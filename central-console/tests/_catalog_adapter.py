"""테스트용 이식성 로더.

같은 테스트 파일이 두 위치에서 모두 돌아야 한다.
  1) 전달 패키지: full-catalog-patch/tests  (패키지명 dbops_console_catalog)
  2) 통합 후:     central-console/tests      (패키지명 dbops_console)
데이터도 patch 폴더 또는 central-console/data 중 존재하는 쪽을 쓴다.
"""
from __future__ import annotations

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOTS = [TESTS_DIR.parent, TESTS_DIR.parent.parent]
for root in ROOTS:
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

dc = None
_errors = []
for package in ("dbops_console", "dbops_console_catalog"):
    try:
        module = __import__(f"{package}.diagnostic_catalog", fromlist=["diagnostic_catalog"])
    except ImportError as exc:  # 다른 위치를 계속 시도한다
        _errors.append(f"{package}: {exc}")
        continue
    dc = module
    PACKAGE = package
    break
if dc is None:  # pragma: no cover - 배치 오류일 때만
    raise ImportError("diagnostic_catalog not importable: " + " | ".join(_errors))

DATA_CANDIDATES = [
    root / rel
    for root in ROOTS
    for rel in ("data/diagnostic_action_catalog.json",
                "central-console/data/diagnostic_action_catalog.json")
]
DATA = next((p for p in DATA_CANDIDATES if p.is_file()), DATA_CANDIDATES[0])

MANIFEST_CANDIDATES = [p.with_name("source-manifest.json") for p in DATA_CANDIDATES]
MANIFEST = next((p for p in MANIFEST_CANDIDATES if p.is_file()), MANIFEST_CANDIDATES[0])

ADAPTER_SOURCE = Path(dc.__file__).resolve()

__all__ = ["dc", "DATA", "MANIFEST", "ADAPTER_SOURCE", "PACKAGE"]
