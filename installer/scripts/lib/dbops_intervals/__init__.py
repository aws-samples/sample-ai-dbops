"""dbops_intervals — 수집 주기(realtime 초 / standard 분 / deep 시간) 단일 소스.

쉘·파이썬·Helm values 가 모두 이 패키지만 통해 주기를 계산해야 한다.
사용:
    from dbops_intervals import load_tiers, tier_seconds, render
    python3 -m dbops_intervals seconds realtime
"""
from .config import (  # noqa: F401
    SPEC,
    TIERS,
    UNIT_SECONDS,
    IntervalConfigError,
    TierInterval,
    default_config_path,
    engine_scrape_params,
    load_tiers,
    scrape_timeout_seconds,
    set_tier_interval,
    tier_interval,
    tier_prom,
    tier_seconds,
    tier_timeout_seconds,
)
from .render import (  # noqa: F401
    FORMATS,
    NO_INTERVAL_FIELD,
    detect_format,
    render,
    render_file,
    timeout_for,
)

__all__ = [
    "SPEC", "TIERS", "UNIT_SECONDS", "IntervalConfigError", "TierInterval",
    "default_config_path", "engine_scrape_params", "load_tiers", "scrape_timeout_seconds", "set_tier_interval",
    "tier_interval", "tier_prom", "tier_seconds", "tier_timeout_seconds",
    "FORMATS", "NO_INTERVAL_FIELD", "detect_format", "render", "render_file", "timeout_for",
]
