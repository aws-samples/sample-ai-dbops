#!/usr/bin/env python3
"""render-tier-intervals.py (R5) — monitoring-config.yaml 의 tier 주기(set-interval 대상)를
exporter 가 실제 읽는 파일에 주입한다.
  mysql/sqlserver(sql_exporter): collector min_interval / oracle: metric scrapeinterval
사용: python3 scripts/render-tier-intervals.py <engine> <tier> <src.yaml>  → stdout
"""
import os, re, sys
import yaml

CFG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "custom-metrics", "monitoring-config.yaml")
MUL = {"seconds": 1, "minutes": 60, "hours": 3600}
DEFAULT = {"realtime": 10, "standard": 60, "deep": 3600}


def tier_seconds(tier):
    # [COL-03] 파일 부재/파싱 실패만 조용히 기본값 복귀한다. 단위 오타·interval 비양수 같은
    #   '설정 오류'는 except 로 삼키지 않고 ValueError 로 전파한다(fail-closed). 과거에는
    #   try/except Exception 이 검증까지 감싸 'unit: minute' 오타가 조용히 1초로 바뀌었다.
    try:
        with open(CFG, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except (FileNotFoundError, PermissionError, yaml.YAMLError):
        return DEFAULT.get(tier, 60)
    t = (cfg.get("tiers", {}) or {}).get(tier, {}) or {}
    if "interval" not in t:
        return DEFAULT.get(tier, 60)
    # 단위 화이트리스트 강제: 알 수 없는 단위(예: 단수형 'minute')는 fallback 금지.
    unit = t.get("unit", "seconds")
    if unit not in MUL:
        raise ValueError(
            f"tier '{tier}': unknown unit {unit!r}; allowed units are {sorted(MUL)}"
        )
    # interval 양수(정수 >= 1) 검증: 0·음수·비정수는 설정 오류로 중단.
    try:
        interval = int(t["interval"])
    except (TypeError, ValueError):
        raise ValueError(f"tier '{tier}': interval must be an integer, got {t['interval']!r}")
    if interval < 1:
        raise ValueError(f"tier '{tier}': interval must be >= 1, got {interval}")
    return interval * MUL[unit]


def render(engine, tier, text):
    sec = tier_seconds(tier)
    if engine in ("mysql", "sqlserver"):
        if re.search(r"(?m)^min_interval\s*:", text):
            return re.sub(r"(?m)^min_interval\s*:.*$", "min_interval: %ds" % sec, text)
        return re.sub(r"(?m)^(collector_name\s*:.*)$", r"\1\nmin_interval: %ds" % sec, text, count=1)
    if engine == "oracle":
        return re.sub(r"(?m)^(\s*)scrapeinterval\s*:.*$", r"\g<1>scrapeinterval: %ds" % sec, text)
    return text


if __name__ == "__main__":
    eng, tier, src = sys.argv[1:4]
    with open(src, encoding="utf-8") as f:
        out = render(eng, tier, f.read())
    # R6: 빈 출력(렌더 실패)을 그대로 게시하지 않도록 비정상 종료
    if not out.strip():
        sys.stderr.write(f"render-tier-intervals: empty output for {eng}/{tier} ({src})\n")
        sys.exit(1)
    sys.stdout.write(out)
