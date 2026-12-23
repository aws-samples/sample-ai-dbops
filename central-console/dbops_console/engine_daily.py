"""dbops_console.engine_daily — 엔진별 일일 수집 시각(daily.engine_schedules) 읽기/변경안.

파일을 쓰지 않는다. enabled·deadline·image·targets 는 공통이며, 엔진은 time/timezone 만
덮어쓴다(키 없음=공통 상속). 판정과 실효 시각 계산은 scripts/lib/dbops_daily/config.py 의
validate/schedule/next_run 을 그대로 호출해 CronJob 렌더·런타임 일자 slot 과 같은 규칙을 쓴다.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from . import collection as C

FIELDS = ("time", "timezone")
SOURCE = C.CONFIG_REL + " daily.engine_schedules"
CONSUMERS = ("scripts/lib/dbops_daily/config.py", "scripts/lib/dbops_daily/manifests.py",
             "scripts/lib/dbops_daily/runtime.py", "scripts/lib/dbops_daily/cli.py")


class ConfigError(C.ConfigError):
    pass


def _policy(repo):
    return C._daily_policy(repo)


def _validated(repo, doc):
    policy = _policy(repo)
    try:
        return policy, policy.validate(doc)
    except policy.ConfigError as exc:
        raise ConfigError("daily: %s" % C._short(exc))


def _item(policy, cfg, engine, ready, blockers, now):
    slot = policy.schedule(cfg, engine)
    targets = [t["id"] for t in cfg["targets"] if t["engine"] == engine]
    hour, minute = slot["time"].split(":")
    return {
        "supported": True,
        "shared_enabled": True,
        "enabled": cfg["enabled"],
        "time": slot["time"],
        "timezone": slot["timezone"],
        "inherited": dict((f, slot["source"][f] == "common") for f in FIELDS),
        "override": dict(cfg["engine_schedules"].get(engine, {})),
        "cron": {"schedule": "%d %d * * *" % (int(minute), int(hour)), "timeZone": slot["timezone"]},
        "next_scheduled_utc": policy.next_run(now, cfg, engine).isoformat(),
        "targets": targets,
        "ready": ready,
        "blockers": list(blockers),
    }


def read(repo, now=None) -> dict:
    """{"common", "engines": {engine: item}} — item 은 schedules.per_engine.items[].daily 값."""
    now = now or datetime.now(timezone.utc)
    _, doc = C._document(repo)
    _, ready, blockers = C._daily_view(repo, doc)
    policy, cfg = _validated(repo, doc)
    return {
        "common": {"enabled": cfg["enabled"], "time": cfg["time"], "timezone": cfg["timezone"]},
        "engines": dict((e, _item(policy, cfg, e, ready, blockers, now)) for e in policy.ENGINES),
        "source": SOURCE,
        "consumers": list(CONSUMERS),
        "semantics": "daily.engine_schedules.<engine>.time/timezone 이 없으면 공통 daily.time/timezone 상속. enabled 는 공통.",
    }


def _wanted(policy, cfg, engine, payload):
    if engine not in policy.ENGINES:
        raise ConfigError("engine: 지원하지 않는 엔진입니다(허용: %s)" % "|".join(policy.ENGINES))
    if not isinstance(payload, dict):
        raise ConfigError("daily payload must be an object")
    if "enabled" in payload:
        raise ConfigError("daily.enabled 는 공통 설정입니다(엔진별 enabled 없음)")
    unknown = set(payload) - set(FIELDS)
    if unknown:
        raise ConfigError("unknown engine daily settings: %s" % ", ".join(sorted(unknown)))
    merged = dict((e, dict(v)) for e, v in cfg["engine_schedules"].items())
    own = merged.setdefault(engine, {})
    for field in FIELDS:
        if field not in payload:
            continue
        if payload[field] is None:
            own.pop(field, None)
        elif isinstance(payload[field], str):
            own[field] = payload[field]
        else:
            raise ConfigError("daily.%s must be a string or null" % field)
    return dict((e, v) for e, v in sorted(merged.items()) if v)


def _render(wanted) -> list:
    if not wanted:
        return []
    out = ["  engine_schedules:"]
    for engine in sorted(wanted):
        out.append("    %s:" % engine)
        for field in FIELDS:
            if field in wanted[engine]:
                # JSON 문자열은 YAML 큰따옴표 스칼라다. 따옴표 없는 13:00 은 YAML 1.1 에서 정수가 된다.
                out.append("      %s: %s" % (field, json.dumps(wanted[engine][field])))
    return out


def _replace_block(text: str, lines: list) -> str:
    rows = text.split("\n")
    start = next((i for i, r in enumerate(rows) if re.match(r"^daily\s*:\s*(#.*)?$", r)), None)
    if start is None:
        raise ConfigError("daily: line not found in %s" % C.CONFIG_REL)
    end = next((i for i in range(start + 1, len(rows)) if re.match(r"^\S", rows[i])), len(rows))
    block = next((i for i in range(start + 1, end) if re.match(r"^  engine_schedules\s*:", rows[i])), None)
    if block is not None:
        stop = block + 1
        while stop < end and (rows[stop].startswith("   ") or rows[stop].strip() == "" and stop + 1 < end
                              and rows[stop + 1].startswith("   ")):
            stop += 1
        return "\n".join(rows[:block] + lines + rows[stop:])
    anchor = next((i for i in range(start + 1, end) if re.match(r"^  timezone\s*:", rows[i])), None)
    if anchor is None:
        raise ConfigError("daily.timezone line not found in %s" % C.CONFIG_REL)
    return "\n".join(rows[:anchor + 1] + lines + rows[anchor + 1:])


def rewrite(repo, text: str, engine: str, payload) -> str:
    """text(monitoring-config.yaml 전체)에 엔진 daily 덮어쓰기를 반영한 새 text. 검증 실패 시 ConfigError."""
    doc = C.safe_yaml(text, C.CONFIG_REL)
    if not isinstance(doc, dict) or not isinstance(doc.get("daily"), dict):
        raise ConfigError("%s: daily section is missing" % C.CONFIG_REL)
    policy, cfg = _validated(repo, doc)
    wanted = _wanted(policy, cfg, engine, payload)
    if wanted == cfg["engine_schedules"]:
        return text
    candidate = _replace_block(text, _render(wanted))
    parsed = C.safe_yaml(candidate, C.CONFIG_REL)
    expected = dict(doc, daily=dict(doc["daily"]))
    expected["daily"].pop("engine_schedules", None)
    if wanted:
        expected["daily"]["engine_schedules"] = wanted
    if parsed != expected:
        raise ConfigError("rewrite changed unrelated configuration in %s" % C.CONFIG_REL)
    _validated(repo, parsed)
    return candidate


def build_changes(repo, engine: str, payload) -> list:
    text, _ = C._document(repo)
    change = C.file_change(repo, C.CONFIG_REL, rewrite(repo, text, engine, payload))
    return [change] if change else []


def plan(repo, engine: str, payload, now=None) -> dict:
    """변경 전/후 실효 시각과 CronJob 스케줄. 클러스터·DB 를 건드리지 않는다."""
    now = now or datetime.now(timezone.utc)
    text, doc = C._document(repo)
    after_text = rewrite(repo, text, engine, payload)
    _, ready, blockers = C._daily_view(repo, doc)
    policy, before = _validated(repo, doc)
    _, after = _validated(repo, C.safe_yaml(after_text, C.CONFIG_REL))
    change = C.file_change(repo, C.CONFIG_REL, after_text)
    return {
        "engine": engine,
        "before": _item(policy, before, engine, ready, blockers, now),
        "after": _item(policy, after, engine, ready, blockers, now),
        "changes": [change] if change else [],
        "requires_redeploy": True,
        "notes": [
            "저장은 로컬 파일 변경안이며 배포가 아닙니다. CronJob 은 dbops_daily apply --approve(사람 실행) 때 엔진별 schedule/timeZone 으로 교체됩니다.",
            "같은 대상은 상태 ConfigMap last_date 로 지역 일자당 1회만 수집합니다. 시간대를 바꾼 첫날은 이미 claim 된 일자면 건너뛸 수 있고 같은 일자를 두 번 수집하지 않습니다.",
        ],
    }
