"""dbops_intervals.cli

쉘(deploy.sh / deploy-custom-metrics.sh / central-sync.sh)이 쓰는 CLI.
쉘에서 YAML 을 다시 파싱하지 않게 하여 주기 해석이 한 곳(config.py)에만 있도록 한다.

    python3 -m dbops_intervals seconds realtime        → 10
    python3 -m dbops_intervals prom standard           → 1m
    python3 -m dbops_intervals timeout realtime        → 8s
    python3 -m dbops_intervals validate                → 세 tier 전체 검증(오류 시 exit 1)
    python3 -m dbops_intervals env                     → eval 용 쉘 변수
    python3 -m dbops_intervals render <engine> <tier> <src> [--format F] [--out PATH]
    python3 -m dbops_intervals format <engine> <src>
    python3 -m dbops_intervals scrape-params redis     → SCRAPE_INTERVAL=7s / SCRAPE_TIMEOUT=5s (줄당 KEY=VAL, 미설정이면 출력 없음·rc 0)
    python3 -m dbops_intervals set <tier> <value>      → monitoring-config.yaml 한 줄 치환(로컬)

공통 옵션:
    --config PATH        monitoring-config.yaml 경로(기본: 레포의 custom-metrics/…)
    --require-config     설정 파일 부재 시 기본값 폴백 금지(배포 경로는 반드시 사용)
"""
import argparse
import sys

from .config import (
    SPEC,
    TIERS,
    IntervalConfigError,
    engine_scrape_params,
    load_tiers,
    set_tier_interval,
    tier_interval,
)
from .render import detect_format, render_file


def _parser():
    p = argparse.ArgumentParser(prog="dbops_intervals", description="tier collection interval helper")
    p.add_argument("--config", dest="config", default=None, help="monitoring-config.yaml 경로")
    p.add_argument(
        "--require-config",
        dest="require",
        action="store_true",
        help="설정 파일이 없으면 기본값으로 떨어지지 않고 실패한다(실제 배포 경로는 항상 지정)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("seconds", "prom", "timeout"):
        sp = sub.add_parser(name)
        sp.add_argument("tier", choices=TIERS)
        sp.add_argument("--engine", default=None, help="engine_tiers.<engine>.<tier> 덮어쓰기 적용")
    sub.add_parser("validate")
    sp = sub.add_parser("env")
    sp.add_argument("--prefix", default="DBOPS_TIER_")
    sp = sub.add_parser("render")
    sp.add_argument("engine")
    sp.add_argument("tier", choices=TIERS)
    sp.add_argument("src")
    sp.add_argument("--format", dest="fmt", default=None)
    sp.add_argument("--out", dest="out", default=None)
    sp = sub.add_parser("format")
    sp.add_argument("engine")
    sp.add_argument("src")
    sp = sub.add_parser("set")
    sp.add_argument("tier", choices=TIERS)
    sp.add_argument("value")
    sp = sub.add_parser("scrape-params")
    sp.add_argument("engine")
    return p


def main(argv=None):
    args = _parser().parse_args(argv)
    cfg = args.config
    req = args.require
    try:
        if args.cmd == "seconds":
            sys.stdout.write("%d\n" % tier_interval(args.tier, cfg, required=req, engine=args.engine).seconds)
        elif args.cmd == "prom":
            sys.stdout.write("%s\n" % tier_interval(args.tier, cfg, required=req, engine=args.engine).prom)
        elif args.cmd == "timeout":
            sys.stdout.write("%s\n" % tier_interval(args.tier, cfg, required=req, engine=args.engine).timeout_prom)
        elif args.cmd == "validate":
            tiers = load_tiers(cfg, required=req)
            for name in TIERS:
                t = tiers[name]
                sys.stdout.write(
                    "%s: %s (%ds, timeout %s, allowed 1-%d %s)\n"
                    % (name, t.prom, t.seconds, t.timeout_prom, SPEC[name]["max"], SPEC[name]["unit"])
                )
        elif args.cmd == "env":
            tiers = load_tiers(cfg, required=req)
            for name in TIERS:
                t = tiers[name]
                up = name.upper()
                sys.stdout.write("%s%s_SECONDS=%d\n" % (args.prefix, up, t.seconds))
                sys.stdout.write("%s%s_PROM=%s\n" % (args.prefix, up, t.prom))
                sys.stdout.write("%s%s_TIMEOUT=%s\n" % (args.prefix, up, t.timeout_prom))
        elif args.cmd == "render":
            out = render_file(args.engine, args.tier, args.src, fmt=args.fmt, config_path=cfg, required=req)
            if not out.strip():
                sys.stderr.write(
                    "dbops_intervals: empty render output for %s/%s (%s)\n"
                    % (args.engine, args.tier, args.src)
                )
                return 1
            if args.out:
                with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(out)
            else:
                sys.stdout.write(out)
        elif args.cmd == "format":
            with open(args.src, encoding="utf-8") as fh:
                text = fh.read()
            sys.stdout.write("%s\n" % detect_format(text, args.engine, args.src))
        elif args.cmd == "set":
            t = set_tier_interval(args.tier, args.value, cfg)
            sys.stdout.write("%s %s\n" % (t.tier, t.prom))
        elif args.cmd == "scrape-params":
            params = engine_scrape_params(args.engine, cfg, required=req)
            for key in ("SCRAPE_INTERVAL", "SCRAPE_TIMEOUT"):  # eval 금지: 호출측은 case 로 화이트리스트 검증
                if key in params:
                    sys.stdout.write("%s=%s\n" % (key, params[key]))
    except IntervalConfigError as exc:
        sys.stderr.write("dbops_intervals: %s\n" % exc)
        return 1
    except OSError as exc:
        sys.stderr.write("dbops_intervals: %s\n" % exc)
        return 1
    return 0
