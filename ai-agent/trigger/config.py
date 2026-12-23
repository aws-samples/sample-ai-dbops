"""Fail-closed configuration validation; examples are never implicit production defaults."""
from pathlib import Path
import re
import yaml
from .rules import validate_rule, validate_schedules


def fields(obj, allowed, required=()):
    if not isinstance(obj, dict) or set(obj) - set(allowed) or set(required) - set(obj):
        raise ValueError(f"Invalid fields; expected {allowed}; required {required}")


def positive(value, name, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or (maximum and value > maximum):
        raise ValueError(f"Invalid {name}: {value}")


def load(directory):
    directory = Path(directory)
    docs = [yaml.safe_load((directory / name).read_text(encoding="utf-8")) for name in
            ("ai-trigger-rules.yaml", "ai-analysis-exclusions.yaml", "ai-deep-dive.yaml")]
    cfg, exclusions, deep = docs
    fields(cfg, {"version", "enabled", "poll_seconds", "ingestion_delay_seconds", "backlog_seconds",
                 "max_workers", "max_prompt_signals", "summary_seconds", "replay_seconds", "context_lookback_seconds",
                 "notify_retry_seconds", "max_notify_attempts", "late_data_notice_seconds", "targets"}, {"version", "enabled", "targets"})
    if cfg["version"] != 1 or not isinstance(cfg["enabled"], bool):
        raise ValueError("version must be 1; enabled must be boolean")
    for key, default, limit in [("poll_seconds", 5, 60), ("ingestion_delay_seconds", 30, 300),
                                ("backlog_seconds", 300, None), ("max_workers", 4, 32),
                                ("replay_seconds", 120, 3600), ("context_lookback_seconds", 300, 86400),
                                ("max_prompt_signals", 100, 500), ("summary_seconds", 3600, None),
                                # [AI-R03] drain_outbox 가 읽는 알림 재시도 설정. 허용키·값 검증을 추가해
                                #   설정 파일에 명시해도 거부되지 않게 한다. retry 는 drain 에서 max(300,…)로 하한 보정됨.
                                ("notify_retry_seconds", 300, 86400), ("max_notify_attempts", 5, 100)]:
        cfg.setdefault(key, default)
        positive(cfg[key], key, limit)
    # [S-08] late_data 알림 최소 간격. 기본 1800초, 허용 300~86400초(범위 밖은 fail-closed 거부).
    cfg.setdefault("late_data_notice_seconds", 1800)
    positive(cfg["late_data_notice_seconds"], "late_data_notice_seconds", 86400)
    if cfg["late_data_notice_seconds"] < 300:
        raise ValueError(f"Invalid late_data_notice_seconds: {cfg['late_data_notice_seconds']} (allowed 300..86400)")
    validate_schedules(exclusions)
    validate_schedules(deep, deep_dive=True)
    if not isinstance(cfg["targets"], list):
        raise ValueError("targets must be a list")
    ids = set()
    for target in cfg["targets"]:
        fields(target, {"server_id", "db_identifier", "context_selector", "metrics", "ha_canonical"},
               {"server_id", "db_identifier", "context_selector", "metrics"})
        sid = target["server_id"]
        # [FC-01] server_id 는 account/region/identifier 3분절로 명시적으로 한정해야 한다.
        #   (이전 정규식은 'a' 같은 미한정 값도 통과시켜, 런타임 대상 대조의 전제가 깨졌다.)
        if not isinstance(sid, str) or sid in ids:
            raise ValueError("server_id must be unique and explicitly qualified by account/region")
        sid_parts = sid.split("/")
        if (len(sid_parts) < 3 or not re.fullmatch(r"[0-9]{12}", sid_parts[0])
                or not re.fullmatch(r"[a-z0-9-]{1,32}", sid_parts[1])
                or not sid_parts[2].strip()
                or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,256}", sid)):
            raise ValueError("server_id must be '<12-digit-account>/<region>/<identifier>'")
        ids.add(sid)
        if not isinstance(target["db_identifier"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,255}", target["db_identifier"]):
            raise ValueError("db_identifier missing or invalid")
        # db_identifier 유효성 확인 뒤에 server_id 의 identifier 분절과 일치하는지 대조.
        if "/".join(sid_parts[2:]) != target["db_identifier"]:
            raise ValueError("server_id identifier segment must equal db_identifier")
        selector = target["context_selector"]
        if not isinstance(selector, str) or not selector.startswith("{") or not selector.endswith("}") or "=" not in selector:
            raise ValueError("context_selector must explicitly select only one server")
        if not isinstance(target["metrics"], list) or not target["metrics"]:
            raise ValueError("At least one explicit metric required")
        mids = set()
        for metric in target["metrics"]:
            fields(metric, {"id", "query", "timestamp_query", "max_age_seconds", "comparison", "rule", "source_interval_seconds"},
                   {"id", "query", "timestamp_query", "max_age_seconds", "rule"})
            mid = metric["id"]
            if not isinstance(mid, str) or not re.fullmatch(r"[a-zA-Z0-9_:-]{1,100}", mid) or mid in mids:
                raise ValueError("metric id must be unique per server")
            mids.add(mid)
            for key in ("query", "timestamp_query"):
                if not isinstance(metric[key], str) or not metric[key].strip():
                    raise ValueError(f"{key} must be explicit PromQL")
            positive(metric["max_age_seconds"], "max_age_seconds", 86400)
            comparison = metric.get("comparison", "previous_1m_average")
            if comparison not in ("previous_1m_average", "previous_sample"):
                raise ValueError("Unknown comparison")
            # [FC-04] 수집주기와 비교창 호환성 사전검증. source_interval_seconds(선택)를 선언하면,
            #   previous_1m_average(직전 60초 평균 창)와의 적합성을 검사한다. 소스 갱신주기가 60초보다
            #   길면 직전 기준값이 항상 창 밖이라 일반 분석이 상시 skip 된다 → 명시적으로 거부하고
            #   previous_sample 사용을 안내한다. (비교창을 자동 확대하지 않는다. max_age_seconds 는
            #   신선도 허용이지 수집주기가 아니므로 호환성 판정 근거로 쓰지 않는다.)
            #   [AI-FC-06] previous_sample 의 비교창은 max_age_seconds 다(직전 1개 샘플을 그 창 안에서
            #   찾는다). 수집주기가 그 창보다 크면 직전 샘플이 항상 창 밖 → 일반 분석이 상시 skip 된다.
            if "source_interval_seconds" in metric:
                positive(metric["source_interval_seconds"], "source_interval_seconds", 86400)
                if comparison == "previous_1m_average" and metric["source_interval_seconds"] > 60:
                    raise ValueError(
                        f"metric '{mid}': source_interval_seconds={metric['source_interval_seconds']} > 60 is "
                        "incompatible with comparison 'previous_1m_average' (1-minute window); use 'previous_sample'")
                if comparison == "previous_sample" and metric["source_interval_seconds"] > metric["max_age_seconds"]:
                    raise ValueError(
                        f"metric '{mid}': source_interval_seconds={metric['source_interval_seconds']} > "
                        f"max_age_seconds={metric['max_age_seconds']} is incompatible with comparison "
                        "'previous_sample' (previous sample is always outside the window); "
                        "increase max_age_seconds to >= source_interval_seconds, or reduce the collection interval")
            validate_rule(metric["rule"])
        # [HA-01] 명시적 opt-in 대상만 dbha: 정규 계열 사용을 강제한다. 기본값(false)에서는
        #   운영자가 직접 쓴 자유 질의의 의미를 바꾸지 않는다. 켠 대상은 설정 적재 시점에
        #   fail-closed 로 검증해, 런타임에서야 raw 이중계산이 드러나는 일을 막는다.
        if target.get("ha_canonical", False):
            # botocore 의존을 설정 검증 경로에 끌어들이지 않도록 필요한 때만 임포트한다.
            from .amp import ha_validate_target
            ha_validate_target(target)
        elif not isinstance(target.get("ha_canonical", False), bool):
            raise ValueError("ha_canonical must be a boolean")
    for schedules in (exclusions, deep):
        if any(item["server_id"] not in ids for item in schedules["servers"]):
            raise ValueError("Schedule references an unknown server_id")
    if cfg["enabled"] and not ids:
        raise ValueError("enabled configuration needs explicit targets")
    return cfg, exclusions, deep
