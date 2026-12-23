#!/usr/bin/env python3
"""render-tier-intervals.py (R5) — monitoring-config.yaml 의 tier 주기(set-interval 대상)를
exporter 가 실제 읽는 파일에 주입한다.
  mysql/sqlserver(sql_exporter): collector min_interval / oracle: metric scrapeinterval
사용: python3 scripts/render-tier-intervals.py <engine> <tier> <src.yaml>  → stdout
"""
import os, re, sys
import yaml


def _load_assignments():
    # sys.path 를 바꾸지 않고 파일 경로로 적재한다(콘솔이 이 스크립트를 in-process 로 읽을 때도 안전).
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", "dbops_assignments.py")
    spec = importlib.util.spec_from_file_location("_dbops_assignments_%x" % (hash(path) & 0xffffffff), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dbops_assignments = _load_assignments()

CFG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "custom-metrics", "monitoring-config.yaml")
MUL = {"seconds": 1, "minutes": 60, "hours": 3600}
DEFAULT = {"realtime": 10, "standard": 60, "deep": 3600}


def _override(tier, ov, unit):
    if isinstance(ov, bool) or not isinstance(ov, int) or ov < 1:
        raise ValueError(f"engine_tiers {tier}: override must be a positive integer, got {ov!r}")
    return ov * MUL[unit]


def tier_seconds(tier, engine=None):
    # [COL-03] 파일 부재/파싱 실패만 조용히 기본값 복귀한다. 단위 오타·interval 비양수 같은
    #   '설정 오류'는 except 로 삼키지 않고 ValueError 로 전파한다(fail-closed). 과거에는
    #   try/except Exception 이 검증까지 감싸 'unit: minute' 오타가 조용히 1초로 바뀌었다.
    try:
        with open(CFG, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except (FileNotFoundError, PermissionError, yaml.YAMLError):
        return DEFAULT.get(tier, 60)
    t = (cfg.get("tiers", {}) or {}).get(tier, {}) or {}
    # engine_tiers.<engine>.<tier> 덮어쓰기(같은 tier 단위 사용). 범위 검증은 dbops_intervals 가 한다.
    ov = ((cfg.get("engine_tiers") or {}).get(engine) or {}).get(tier) if engine else None
    if "interval" not in t:
        if ov is not None:
            return _override(tier, ov, t.get("unit", {"realtime": "seconds", "standard": "minutes", "deep": "hours"}[tier]))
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
    if ov is not None:
        return _override(tier, ov, unit)
    return interval * MUL[unit]


def render(engine, tier, text):
    sec = tier_seconds(tier, engine)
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
        text = f.read()
    # 원본 tier 파일이면 script-assignments 배치(이동/제외)를 먼저 반영한다. 생성물·설정 없음은 원문 그대로.
    try:
        text = dbops_assignments.compose_file(eng, tier, src, text)
    except dbops_assignments.AssignmentError as exc:
        sys.stderr.write(f"render-tier-intervals: script-assignments: {exc}\n")
        sys.exit(1)
    out = render(eng, tier, text)
    # R6: 빈 출력(렌더 실패)을 그대로 게시하지 않도록 비정상 종료
    if not out.strip():
        sys.stderr.write(f"render-tier-intervals: empty output for {eng}/{tier} ({src})\n")
        sys.exit(1)
    sys.stdout.write(out)
