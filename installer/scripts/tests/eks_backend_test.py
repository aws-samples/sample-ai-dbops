# -*- coding: utf-8 -*-
"""BACKEND-EKS-1 오프라인 검증: deploy.sh 의 EKS 백엔드 경로가 만드는 Prometheus 규칙·Alertmanager 설정.

deploy.sh 의 실제 함수(load_config 일부, setup_recording_rules, setup_alerting, apply_eks_rules_and_alerting)를
가짜 aws·helm·kubectl 로 실행한다. AWS 를 부르지 않는다.
  - backend.type 기본값: 키가 없으면 eks, AMP 배포 흔적이 있으면 managed (기존 배포를 바꾸지 않음)
  - eks 에서는 AMP API(create/put-rule-groups-namespace, alert-manager-definition)를 부르지 않는다
  - 차트 값 overlay 의 recording_rules.yml·alerting_rules.yml 이 promtool check rules 를 통과 (promtool 있으면)
  - Alertmanager 설정이 amtool check-config 를 통과하고 SNS 주제로 간다 (amtool 있으면)
  - 그룹 이름이 파일 안에서 겹치지 않는다(Prometheus 요구)

  python3 scripts/tests/eks_backend_test.py      # PROMTOOL=/path AMTOOL=/path 로 도구 지정 가능
"""
import os
import re
import shutil
import functools
import subprocess
import sys
import tempfile

import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
YQ = shutil.which("yq")
PROMTOOL = os.environ.get("PROMTOOL") or shutil.which("promtool") or ("/tmp/promtool" if os.path.exists("/tmp/promtool") else None)
AMTOOL = os.environ.get("AMTOOL") or shutil.which("amtool") or ("/tmp/amtool" if os.path.exists("/tmp/amtool") else None)
failures, checks = [], [0]

FAKE_AWS = r'''#!/usr/bin/env bash
printf '%q ' aws "$@" >> "$FAKE_LOG"; echo >> "$FAKE_LOG"
case "$1 $2" in
  "sns create-topic") echo "arn:aws:sns:us-west-2:123456789012:acme-alerts" ;;
  *) : ;;
esac
'''
FAKE_HELM = r'''#!/usr/bin/env bash
printf '%q ' helm "$@" >> "$FAKE_LOG"; echo >> "$FAKE_LOG"
'''

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def check(cond, msg):
    checks[0] += 1
    if not cond:
        failures.append(msg)
        print("  FAIL", msg)


def fn(src, name):
    return re.search(rf"^{name}\(\) \{{[^\n]*\n.*?^\}}\n", src, re.S | re.M).group(0)


def run_backend(cfg_text, generated=None):
    src = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
    body = "".join(fn(src, n) for n in ("_yq_bool", "amp_put_rule_ns", "amp_put_alertmanager", "setup_recording_rules",
                                         "setup_alerting", "apply_eks_rules_and_alerting"))
    load = src[src.index("    # BACKEND-EKS-1: 지표 저장"):src.index('    log_info "Metrics backend')]
    tmp = tempfile.mkdtemp()
    os.makedirs(os.path.join(tmp, ".generated"))
    for k, v in (generated or {}).items():
        open(os.path.join(tmp, ".generated", k), "w").write(v)
    for d in ("prometheus", "alerting", "scripts"):
        os.symlink(os.path.join(REPO, d), os.path.join(tmp, d))
    cfg = os.path.join(tmp, "config.yaml")
    open(cfg, "w").write(cfg_text)
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir)
    for name, text in (("aws", FAKE_AWS), ("helm", FAKE_HELM)):
        p = os.path.join(bindir, name)
        open(p, "w").write(text)
        os.chmod(p, 0o755)
    log = os.path.join(tmp, "calls.log")
    script = ('log_info(){ echo "I:$*"; }; log_warn(){ echo "W:$*"; }; log_error(){ echo "E:$*" >&2; }; '
              'log_step(){ :; }; log_detail(){ :; }\n' + body +
              f'CONFIG_FILE="{cfg}" SCRIPT_DIR="{tmp}" NAMESPACE=db-monitoring AWS_REGION=us-west-2 AWS_ACCOUNT_ID=123456789012\n'
              'PROJECT_NAME=acme SNS_TOPIC_NAME=acme-alerts ALERTING_ENABLED=true AMP_WORKSPACE_ID=""\n'
              'set -euo pipefail\nload_config_backend() {\n' + load + '}\nload_config_backend\necho "BACKEND=$BACKEND"\n'
              'if [[ "$BACKEND" == eks ]]; then setup_recording_rules; setup_alerting; apply_eks_rules_and_alerting; fi\n')
    # deploy.sh 의 python3 가 PyYAML 을 쓰므로 이 테스트를 돌리는 파이썬을 먼저 둔다
    env = dict(os.environ, PATH=os.pathsep.join([bindir, os.path.dirname(sys.executable), os.environ["PATH"]]), FAKE_LOG=log)
    r = _run(["bash", "-c", script], capture_output=True, text=True, env=env)
    calls = open(log).read() if os.path.exists(log) else ""
    return tmp, r, calls


BASE = """
alerting:
  enabled: true
  email_endpoints: []
  thresholds: {cpu_warning: 70, cpu_critical: 90, memory_warning: 75, connections_warning: 80, connections_critical: 95,
               replication_lag_warning: 30, replication_lag_critical: 120}
monitoring: {cloudwatch: {scrape_interval_seconds: 300}}
amp: {existing_workspace_id: ""}
"""


def test_default_backend():
    for cfg, gen, want in ((BASE, None, "eks"), (BASE, {"amp-workspace-id": "ws-1\n"}, "managed"),
                           (BASE + "backend: {type: managed}\n", None, "managed"),
                           (BASE.replace('existing_workspace_id: ""', "existing_workspace_id: ws-9"), None, "managed")):
        tmp, r, calls = run_backend(cfg, gen)
        check(f"BACKEND={want}" in r.stdout, f"backend 기본값 {gen or ''} → {want}: {r.stdout[-200:]} {r.stderr[-200:]}")
        if want == "managed":
            shutil.rmtree(tmp, ignore_errors=True)


def test_eks_rules_and_alertmanager():
    tmp, r, calls = run_backend(BASE + "backend: {type: eks}\n")
    check(r.returncode == 0, f"EKS 경로 실행: {r.stderr[-400:]}")
    check("aws amp" not in calls, f"EKS 에서는 AMP API 를 부르지 않음: {[l for l in calls.splitlines() if 'aws amp' in l][:2]}")
    check("helm upgrade prometheus" in calls and "--reuse-values" in calls, "Prometheus 차트에 규칙 overlay 적용")
    overlay = os.path.join(tmp, ".generated", "eks-rules-values.yaml")
    check(os.path.exists(overlay), "overlay 생성")
    if not os.path.exists(overlay):
        return
    v = yaml.safe_load(open(overlay))
    rec = v["serverFiles"]["recording_rules.yml"]
    alr = v["serverFiles"]["alerting_rules.yml"]
    n_rec = sum(len(g["rules"]) for g in rec["groups"])
    n_alert = sum(1 for g in alr["groups"] for x in g["rules"] if "alert" in x)
    check(n_rec >= 400, f"recording 규칙 수 {n_rec}")
    check(n_alert >= 60, f"알림 규칙 수 {n_alert} (파일 56 + 인라인 9 = 65 기대)")
    for name, doc in (("recording", rec), ("alerting", alr)):
        names = [g["name"] for g in doc["groups"]]
        check(len(names) == len(set(names)), f"{name} 그룹 이름 중복 없음")
    am = v.get("alertmanager", {}).get("config", {})
    check(am.get("enabled") is True, "alertmanager.config.enabled")
    topics = {c["topic_arn"] for rcv in am.get("receivers", []) for c in rcv.get("sns_configs", [])}
    check(topics == {"arn:aws:sns:us-west-2:123456789012:acme-alerts"}, f"SNS 주제 {topics}")
    if PROMTOOL:
        for name, doc in (("recording", rec), ("alerting", alr)):
            p = os.path.join(tmp, f"{name}.yml")
            yaml.safe_dump(doc, open(p, "w"), allow_unicode=True, sort_keys=False)
            out = _run([PROMTOOL, "check", "rules", p], capture_output=True, text=True)
            check(out.returncode == 0, f"promtool check rules {name}: {(out.stdout + out.stderr)[-400:]}")
    else:
        print("  SKIP promtool 없음")
    if AMTOOL:
        cfg = {k: x for k, x in am.items() if k != "enabled"}
        p = os.path.join(tmp, "alertmanager.yml")
        yaml.safe_dump(cfg, open(p, "w"), allow_unicode=True, sort_keys=False)
        out = _run([AMTOOL, "check-config", p], capture_output=True, text=True)
        check(out.returncode == 0, f"amtool check-config: {(out.stdout + out.stderr)[-400:]}")
    else:
        print("  SKIP amtool 없음")
    shutil.rmtree(tmp, ignore_errors=True)


def test_wiring():
    src = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
    main = fn(src, "main")
    check(main.index('if [[ "$BACKEND" == "managed" ]]') < main.index("deploy_amp") < main.index("setup_iam_roles"),
          "AMP·AMG 는 managed 에서만")
    check(main.index("setup_alerting") < main.index("apply_eks_rules_and_alerting") < main.index("deploy_grafana_eks"),
          "알림 설정 뒤에 EKS 규칙 적용 → Grafana")
    check("aws amp create-rule-groups-namespace" not in src.replace(fn(src, "amp_put_rule_ns"), ""),
          "AMP 규칙 업로드는 amp_put_rule_ns 한 곳에서만")
    gv = fn(src, "deploy_grafana_eks")
    check("type: ClusterIP" in gv and "existingSecret: grafana-admin" in gv, "Grafana: ClusterIP, 관리자 암호 Secret")
    cl = open(os.path.join(REPO, "cleanup.sh"), encoding="utf-8").read()
    check("helm uninstall grafana" in cl and "alertmanager-role" in cl, "cleanup: Grafana·Alertmanager 역할 삭제")
    check('if [[ "$BACKEND" == "eks" && -z "$AMG_WORKSPACE_ID" ]]' in cl, "cleanup: EKS 백엔드는 AMG 를 이름으로 찾지 않음")


if __name__ == "__main__":
    if not YQ:
        print("SKIP: yq 없음")
        sys.exit(0)
    for t in (test_default_backend, test_eks_rules_and_alertmanager, test_wiring):
        print(f"- {t.__name__}")
        t()
    print(f"\n{checks[0] - len(failures)}/{checks[0]} checks passed")
    sys.exit(1 if failures else 0)
