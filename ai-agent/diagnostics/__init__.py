"""읽기 전용 진단 Tool 레지스트리 패키지.

- import 시점에 엔진 드라이버(psycopg2/pymysql/boto3/strands)를 끌어오지 않는다.
- 공개 API: load_registry / load_manifest / Registry / ToolSpec / 예외 클래스.
"""

from __future__ import annotations

from diagnostics.registry import (  # noqa: F401
    ArgumentError,
    DEFAULT_MANIFEST_PATH,
    ManifestError,
    OptInRequired,
    Parameter,
    Registry,
    RegistryError,
    SCHEMA_VERSION,
    ToolNotRegistered,
    ToolSpec,
    load_manifest,
    load_registry,
)

__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_MANIFEST_PATH",
    "Registry",
    "ToolSpec",
    "Parameter",
    "RegistryError",
    "ManifestError",
    "ToolNotRegistered",
    "ArgumentError",
    "OptInRequired",
    "load_manifest",
    "load_registry",
]
