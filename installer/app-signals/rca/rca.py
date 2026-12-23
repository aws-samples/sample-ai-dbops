#!/usr/bin/env python3
"""앱 → DB까지 이어 보는 RCA.

Application Signals의 골든 지표·의존성 지표에서 시작해, 가장 크게 나빠진 의존성을 따라 하위 서비스로 내려가고,
경로 위 DB 의존성은 트레이스(Transaction Search)의 느린 문장과 DB 엔진 지표(AMP, 없으면 CloudWatch)로 확인한다.

예)
  python rca.py --environment eks:<앱 클러스터>/<네임스페이스> --service <서비스> --minutes 15
  python rca.py --environment eks:… --service order-api --operation "POST /orders" \\
      --start 2026-10-22T05:10:00Z --end 2026-10-22T05:20:00Z --amp-workspace-id ws-… --output report.md

필요한 권한(읽기 전용): cloudwatch:GetMetricData, application-signals:ListServices·ListServiceDependencies,
logs:StartQuery/GetQueryResults(aws/spans), xray:GetTraceSummaries, rds:DescribeDBClusters/DescribeDBInstances,
elasticache:DescribeReplicationGroups, aps:QueryMetrics
"""
import argparse
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from analysis import Window, Windows, config_db_names, diagnose, walk  # noqa: E402
from report import markdown, to_json  # noqa: E402


REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


def _generated(name):
    p = os.path.join(REPO, ".generated", name)
    try:
        with open(p, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def load_db_names(path):
    """config.yaml이 있으면 수동 등록 DB 매핑, 없거나 PyYAML이 없으면 빈 매핑(자동 발견 DB는 RDS ID 그대로 맞음)."""
    if not path or not os.path.exists(path):
        return {}
    try:
        import yaml
    except ImportError:
        print("경고: PyYAML이 없어 config.yaml 매핑을 건너뜁니다 (pip install pyyaml)", file=sys.stderr)
        return {}
    with open(path, encoding="utf-8") as f:
        return config_db_names(yaml.safe_load(f))


def parse_time(s):
    """ISO 8601. 시간대가 없으면 UTC로 본다(로컬 시간으로 해석하지 않음)."""
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)


def windows_from(args):
    # CloudWatch 지표는 1~3분 늦게 들어온다. 끝을 지금으로 두면 마지막 몇 분이 비어 호출 수가 낮게 계산된다
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0) - dt.timedelta(minutes=3)
    if args.start:
        start = parse_time(args.start)
        end = parse_time(args.end) if args.end else now
    else:
        end = now
        start = end - dt.timedelta(minutes=args.minutes)
    length = end - start
    if length.total_seconds() < 120:
        sys.exit("사고 구간은 2분 이상이어야 합니다")
    base_len = dt.timedelta(minutes=args.baseline_minutes) if args.baseline_minutes else length
    return Windows(baseline=Window(start - base_len, start), incident=Window(start, end))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--environment", required=True, help="Application Signals Environment (예: eks:<앱 클러스터>/<네임스페이스>)")
    ap.add_argument("--service", required=True, help="시작 서비스 (예: Kubernetes 워크로드 이름)")
    ap.add_argument("--operation", help='시작 오퍼레이션 (예: "POST /orders"). 없으면 서비스 전체')
    ap.add_argument("--start", help="사고 구간 시작 (ISO 8601, 시간대가 없으면 UTC)")
    ap.add_argument("--end", help="사고 구간 끝 (기본: 3분 전 — CloudWatch 수집 지연)")
    ap.add_argument("--minutes", type=int, default=15, help="--start가 없을 때 최근 N분을 사고 구간으로 (기본 15)")
    ap.add_argument("--baseline-minutes", type=int, help="기준 구간 길이 (기본: 사고 구간과 같은 길이, 바로 앞)")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"))
    ap.add_argument("--amp-workspace-id", default=os.environ.get("AMP_WORKSPACE_ID") or _generated("amp-workspace-id"),
                    help="기본: AMP_WORKSPACE_ID 또는 deploy.sh가 남긴 .generated/amp-workspace-id")
    ap.add_argument("--prometheus-url", default=os.environ.get("PROMETHEUS_URL"),
                    help="EKS 백엔드: 클러스터 안 Prometheus 주소 (예: kubectl -n db-monitoring port-forward svc/prometheus-server 9090:80 "
                         "후 http://127.0.0.1:9090). 주면 AMP 대신 이것을 조회")
    ap.add_argument("--config", default=os.path.join(REPO, "config.yaml"),
                    help="수동 등록 DB의 엔드포인트→name 매핑에 쓰는 config.yaml (기본: 저장소 루트)")
    ap.add_argument("--no-logs-insights", action="store_true",
                    help="Transaction Search(aws/spans) 질의를 건너뜀 (스캔량 과금, 자동 실행 경로 권장)")
    ap.add_argument("--instance-label", default="db_instance", help="엔진 지표의 DB 인스턴스 라벨 (기본 db_instance)")
    ap.add_argument("--max-depth", type=int, default=3, help="하위 서비스로 내려갈 최대 깊이")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--output", help="결과 파일 (기본: 표준 출력)")
    args = ap.parse_args(argv)
    if not args.region:
        sys.exit("--region 또는 AWS_REGION을 지정하세요")

    from collector import AwsCollector  # boto3는 실행할 때만 필요

    windows = windows_from(args)
    collector = AwsCollector(args.region, amp_workspace_id=args.amp_workspace_id, instance_label=args.instance_label,
                             db_names=load_db_names(args.config), use_logs_insights=not args.no_logs_insights,
                             prometheus_url=args.prometheus_url)
    root = walk(collector, args.environment, args.service, args.operation, windows, max_depth=args.max_depth)
    hypotheses = diagnose(root, windows)
    render = markdown if args.format == "markdown" else to_json
    out = render(root, hypotheses, windows, collector.sources)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(out)
        print(f"saved {args.output}: {hypotheses[0].title} [{hypotheses[0].confidence}]")
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
