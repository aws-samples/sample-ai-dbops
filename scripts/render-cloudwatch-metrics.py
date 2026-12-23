#!/usr/bin/env python3
"""[PY/WS CloudWatch] render-cloudwatch-metrics.py
cloudwatch-native-manifest.yaml 을 읽어 YACE(yet-another-cloudwatch-exporter) 의
metrics 리스트 조각을 렌더한다. 단독 실행 도구이며 이 저장소에는 이를 자동으로 호출하는 배포 스크립트가 없다.

계약:
  --manifest <file> --validate
      → 매니페스트 구조 검증. 정상 0, 위반 1(비정상 종료).
  --manifest <file> --namespace AWS/RDS --mode <native|full> --scope <instance|cluster> --engines <csv>
      → 해당 조건에 맞는 metrics 를 YACE config.yml 의 `metrics:` 아래에 들어갈 들여쓰기(14칸)로 출력.
        각 항목:
            - name: <MetricName>
              statistics: [<stat>, ...]

AWS/네트워크/DB 호출 없음(오프라인). 매니페스트만 읽어 텍스트를 생성한다.
"""
import argparse
import sys

try:
    import yaml
except ImportError:
    sys.stderr.write("PyYAML 필요\n")
    sys.exit(2)

VALID_MODES = ("native", "full")
VALID_SCOPES = ("instance", "cluster")
INDENT = " " * 14  # config.yml 의 metrics: 하위 들여쓰기


def _load(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _engine_match(entry_engines, requested):
    """entry_engines: 'all' 또는 콤마구분 목록. requested: deploy 가 넘긴 엔진 CSV.
    교집합이 있거나 entry 가 all 이면 매치."""
    if entry_engines == "all" or not entry_engines:
        return True
    allowed = {e.strip() for e in str(entry_engines).split(",") if e.strip()}
    req = {e.strip() for e in str(requested).split(",") if e.strip()}
    return bool(allowed & req) if req else True


def validate(manifest):
    errs = []
    ns = manifest.get("namespaces")
    if not isinstance(ns, dict) or "AWS/RDS" not in ns:
        errs.append("namespaces.AWS/RDS 누락")
    else:
        for scope in ("instance", "cluster"):
            items = ns["AWS/RDS"].get(scope, [])
            if not isinstance(items, list):
                errs.append(f"AWS/RDS.{scope} 가 리스트가 아님")
                continue
            seen = set()
            for it in items:
                nm = it.get("name")
                if not nm:
                    errs.append(f"{scope}: name 없는 항목")
                    continue
                if nm in seen:
                    errs.append(f"{scope}: 중복 지표 {nm}")
                seen.add(nm)
                if not it.get("statistics"):
                    errs.append(f"{scope}.{nm}: statistics 비어있음")
                for m in (it.get("modes") or []):
                    if m not in VALID_MODES:
                        errs.append(f"{scope}.{nm}: 알 수 없는 mode {m}")
    if errs:
        sys.stderr.write("매니페스트 검증 실패:\n  " + "\n  ".join(errs) + "\n")
        return False
    return True


def render(manifest, namespace, mode, scope, engines):
    ns = manifest.get("namespaces", {}).get(namespace, {})
    items = ns.get(scope, [])
    lines = []
    for it in items:
        if mode not in (it.get("modes") or []):
            continue
        if not _engine_match(it.get("engines", "all"), engines):
            continue
        stats = it.get("statistics", [])
        stats_str = "[" + ", ".join(stats) + "]"
        lines.append(f"{INDENT}- name: {it['name']}")
        lines.append(f"{INDENT}  statistics: {stats_str}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--namespace", default="AWS/RDS")
    ap.add_argument("--mode", default="native")
    ap.add_argument("--scope", default="instance")
    ap.add_argument("--engines", default="")
    args = ap.parse_args(argv)

    try:
        manifest = _load(args.manifest)
    except FileNotFoundError:
        sys.stderr.write(f"매니페스트 파일 없음: {args.manifest}\n")
        return 1
    except Exception as e:
        sys.stderr.write(f"매니페스트 로드 실패: {e}\n")
        return 1

    if args.validate:
        return 0 if validate(manifest) else 1

    if args.mode not in VALID_MODES:
        sys.stderr.write(f"알 수 없는 mode: {args.mode}\n")
        return 1
    if args.scope not in VALID_SCOPES:
        sys.stderr.write(f"알 수 없는 scope: {args.scope}\n")
        return 1

    out = render(manifest, args.namespace, args.mode, args.scope, args.engines)
    # cluster scope 에서 해당 엔진이 없으면 빈 출력(정상) — 호출 측이 빈값을 처리한다
    sys.stdout.write(out + ("\n" if out else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
