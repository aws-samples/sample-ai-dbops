#!/usr/bin/env python3
"""EKS 백엔드: AMP 용으로 만든 규칙 파일들 + Alertmanager 설정 → prometheus-community/prometheus 차트 값(overlay).

  build-eks-rules-values.py <out.yaml> <rules_dir> <alertmanager_config.yaml>

- rules_dir/<namespace>.yaml (deploy.sh amp_put_rule_ns 가 모은 것). db-monitoring-recording → recording_rules.yml,
  나머지 → alerting_rules.yml. AMP 는 namespace 마다 그룹 이름이 따로지만 Prometheus 는 한 파일 안에서 겹치면 안 되므로
  겹치는 이름에는 -<namespace> 를 붙인다
- Alertmanager: AMP 형식 {alertmanager_config: "<yaml 문자열>"} → 차트 alertmanager.config (같은 route·receivers·sns_configs)
"""
import os
import sys

import yaml


def build(rules_dir, am_file):
    recording, alerting, seen = [], [], set()
    for f in sorted(os.listdir(rules_dir)) if os.path.isdir(rules_dir) else []:
        if not f.endswith(".yaml"):
            continue
        ns = f[: -len(".yaml")]
        with open(os.path.join(rules_dir, f), encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
        for g in doc.get("groups") or []:
            if g.get("name") in seen:
                g["name"] = f"{g['name']}-{ns}"
            seen.add(g.get("name"))
            (recording if ns == "db-monitoring-recording" else alerting).append(g)
    values = {"serverFiles": {"recording_rules.yml": {"groups": recording}, "alerting_rules.yml": {"groups": alerting}}}
    if os.path.exists(am_file):
        with open(am_file, encoding="utf-8") as fh:
            cfg = yaml.safe_load(yaml.safe_load(fh)["alertmanager_config"])
        cfg["enabled"] = True
        values["alertmanager"] = {"config": cfg}
    return values


def main(argv):
    out, rules_dir, am_file = argv
    values = build(rules_dir, am_file)
    with open(out, "w", encoding="utf-8") as fh:
        yaml.safe_dump(values, fh, sort_keys=False, allow_unicode=True, default_flow_style=False)
    sf = values["serverFiles"]
    rec = sum(len(g.get("rules") or []) for g in sf["recording_rules.yml"]["groups"])
    al = sum(len(g.get("rules") or []) for g in sf["alerting_rules.yml"]["groups"])
    print(f"  rules: recording {rec}, alerting {al}, alertmanager "
          f"{'SNS' if 'alertmanager' in values else 'not configured (alerting disabled)'}")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(sys.argv[1:])
