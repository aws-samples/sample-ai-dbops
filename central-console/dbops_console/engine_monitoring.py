"""Extend environment.read with local registration and cached, scoped observations.

annotate never queries AWS/DB/Prometheus, writes files or changes discovery intent.
The caller supplies its current target observation, including failed refresh results.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from . import target_inventory as inventory

MANUAL_FAMILIES = ("mysql", "postgresql", "sqlserver", "oracle", "redis")


def _count(rows: list[dict], source: str, sources: dict, source_ids: tuple[str, ...]) -> int | None:
    if any(name in sources and (sources[name].get("count") is None or
                                sources[name].get("status") in ("error", "partial")) for name in source_ids):
        return None
    return sum(row.get("source") == source for row in rows)


def annotate(repo: Any, data: dict, observation: dict | None = None) -> dict:
    """Return a deep copy of environment.read output with separate intent/evidence.

    enabled/supported keep the source setting_scope (discovery-only or scrape). observed_status
    is up/down/unknown for known realtime targets, not DB health or full AWS coverage.
    Missing, partial or old evidence is never promoted to up. Inventory re-evaluates
    original sample timestamps on each read, even when the supplied cache is old.
    """
    result = deepcopy(data)
    monitoring = result.get("monitoring")
    if not isinstance(monitoring, dict):
        return result
    report = inventory.read(repo, observation=observation)
    from . import target_exclusions
    from .errors import ConsoleError
    def selector_identity(value):
        return tuple(sorted((key, item) for key, item in value.items()
                            if not (value.get("source") == "manual" and key == "cluster")))
    try:
        excluded = target_exclusions.read(repo)
        exclusions_known = excluded.get("status") in ("ok", "empty")
        excluded_keys = ({selector_identity(entry["selector"]) for entry in excluded["entries"]}
                         if exclusions_known else set())
    except (ConsoleError, OSError, ValueError, KeyError, TypeError, AttributeError):
        exclusions_known, excluded_keys = False, set()
    sources = {item["id"]: item for item in report["sources"]}
    engines = monitoring.setdefault("engines", [])
    if not any(row.get("engine") == "oracle" for row in engines):
        engines.append({"engine": "oracle", "enabled": False, "supported": False,
                        "reason": "Oracle 자동 발견은 지원하지 않습니다. 수동/정적 등록을 사용하세요."})
    for row in engines:
        family = inventory.engine_family(row.get("engine"))
        rows = [item for item in report["items"] if item.get("engine_family") == family]
        realtime = [item for item in rows if item.get("source") != "daily_declared"]
        counts = {state: 0 for state in ("up", "down", "unknown")}
        stamps = []
        excluded_count = 0
        for item in realtime:
            selector = item.get("exclusion_selector")
            collection = item.get("collection") or {}
            if exclusions_known and isinstance(selector, dict) and selector_identity(selector) in excluded_keys:
                excluded_count += 1
                if collection.get("status") in ("missing", "no_data", "unknown"):
                    continue
            status = collection.get("status")
            # partial may contain successful and failed samples. Failure remains visible;
            # successful samples alongside missing/stale evidence do not make an engine up.
            if status == "partial":
                status = ("down" if collection.get("series_down", 0)
                          and not collection.get("series_unknown", 0) else "unknown")
            counts[status if status in ("up", "down") else "unknown"] += 1
            if collection.get("observed_at"):
                stamps.append(collection["observed_at"])
        age = report["coverage"].get("observation_age_seconds")
        stale_envelope = (isinstance(age, (int, float)) and not isinstance(age, bool) and
                          (age > inventory.FRESHNESS_SECONDS or age < -inventory.FUTURE_SKEW_SECONDS))
        source_unknown = (not exclusions_known or sources["prometheus_up"]["status"] != "ok" or stale_envelope or any(
            sources.get(name, {}).get("status") in ("error", "partial")
            for name in ("manual_registry", "production_config", "declared")))
        status = ("unknown" if not exclusions_known or stale_envelope else
                  "down" if counts["down"] else "up" if counts["up"] and not counts["unknown"]
                  and not source_unknown else "excluded" if excluded_count and not any(counts.values())
                  and sources["prometheus_up"]["status"] == "ok" else "unknown")
        if status == "excluded":
            reason = "감시 제외 설정 %d건이 저장돼 있습니다. 게시·수집 중단 및 Prometheus 반영은 검증되지 않았습니다." % excluded_count
        elif status == "down":
            reason = "확인된 대상 중 수집/연결 실패 %d건입니다. 수집 확인 %d건, 미확인 %d건입니다." % (
                counts["down"], counts["up"], counts["unknown"])
        elif status == "up":
            reason = ("확인된 대상 %d건의 up와 redis_up가 신선합니다. 전체 AWS 대상 확인은 아닙니다." if family == "redis" else
                      "확인된 대상 %d건의 up가 신선합니다. 스크레이프 성공이며 DB 연결 정상 판정은 아닙니다. 전체 대상 확인도 아닙니다.") % counts["up"]
        else:
            reason = ("DynamoDB 테이블별 CloudWatch 수집 상태는 이 관측에 연결되지 않았습니다."
                      if family == "dynamodb" else
                      "관측 미확인: 누락·오래된 시각·미연결 대상은 정상으로 간주하지 않습니다. 운영 수집 상태를 조회하세요.")
        configured = row.get("enabled") if isinstance(row.get("enabled"), bool) else None
        global_enabled = monitoring.get("auto_discovery_enabled")
        row.update({
            "configured": configured,
            "discovery_enabled": (False if family == "oracle" else
                                  configured and global_enabled if isinstance(global_enabled, bool) else None),
            "manual_supported": family in MANUAL_FAMILIES,
            "manual_only": row.get("supported") is False and family in MANUAL_FAMILIES,
            "registration_note": ("Oracle은 수동/정적 등록으로 모니터링합니다. 자동 발견 토글과 별개입니다."
                                  if family == "oracle" else None),
            "registered_counts": {
                "manual": _count(rows, "manual", sources, ("manual_registry",)),
                "static": _count(rows, "declared", sources, ("production_config", "declared")),
                "daily": _count(rows, "daily_declared", sources, ("daily_declared",)),
            },
            "observed_counts": (counts if sources["prometheus_up"]["status"] in ("ok", "partial")
                                and not stale_envelope and exclusions_known else
                                {"up": None, "down": None, "unknown": len(realtime) or None}),
            "excluded_count": excluded_count if exclusions_known else None,
            "observed_status": status,
            "observed_reason": reason,
            "observed_at": min(stamps) if stamps else None,
        })
    monitoring["observation"] = {"coverage": report["coverage"], "sources": report["sources"],
                                  "generated_at": report["generated_at"],
                                  "note": "자동 발견 설정·수동/정적 등록·실제 관측은 별개입니다. 등록만으로 수집 중이라고 판정하지 않습니다."}
    return result


__all__ = ["annotate"]
