# -*- coding: utf-8 -*-
"""AMP-MIRROR-1 오프라인 검증: eks 백엔드의 AMP 지표 미러 (deploy.sh · cleanup.sh).

deploy.sh / cleanup.sh 의 실제 함수를 가짜 aws·helm·kubectl 로 실행한다. AWS 를 부르지 않는다.
  - 설정: 기본 끔, 켜면 별칭 기본값 <클러스터>-metrics · 범위 database, managed 에서는 무시
  - 백엔드 판정: 미러가 남긴 amp-workspace-id 를 managed 배포 흔적으로 읽지 않는다 (deploy.sh, cleanup.sh)
  - 워크스페이스: 새로 만들기 / 재배포 때 재사용 / 지정한 기존 것 사용 / 사라졌으면 새로 / 조회 오류면 중단
  - Prometheus 값: 미러를 켜면 remoteWrite 추가 + eks 보관·PV·Alertmanager 유지, 끄면 remoteWrite 없음
  - 권한: 미러 쓰기 권한은 인라인 정책, 끄면 회수, 한 번도 안 켰으면 호출 없음
  - 정리: 이 배포가 만든 워크스페이스만 삭제, 지정받은 것은 보존(태그만 제거), 미러 워크스페이스의 규칙은 건드리지 않음

  python3 scripts/tests/amp_mirror_test.py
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
JQ = shutil.which("jq")
failures, checks = [], [0]
WS_OLD, WS_NEW, WS_GIVEN = "ws-0000aaaa-old", "ws-1111bbbb-new", "ws-2222cccc-given"

FAKE_AWS = r'''#!/usr/bin/env bash
printf '%q ' aws "$@" >> "$FAKE_LOG"; echo >> "$FAKE_LOG"
case "$1 $2" in
  "amp create-workspace") echo '{"workspaceId":"ws-1111bbbb-new"}' ;;
  "amp describe-workspace")
    case "${FAKE_DESCRIBE:-ACTIVE}" in
      notfound) echo "An error occurred (ResourceNotFoundException) when calling the DescribeWorkspace operation" >&2; exit 254 ;;
      error) echo "An error occurred (ThrottlingException) when calling the DescribeWorkspace operation" >&2; exit 254 ;;
      *) echo "${FAKE_DESCRIBE:-ACTIVE}" ;;
    esac ;;
  "eks describe-cluster") echo "https://oidc.eks.us-west-2.example.test/id/EXAMPLE" ;;
  "iam create-policy") echo "policy-arn-for-test" ;;
  *) : ;;
esac
'''
FAKE_TOOL = r'''#!/usr/bin/env bash
printf '%q ' "$(basename "$0")" "$@" >> "$FAKE_LOG"; echo >> "$FAKE_LOG"
case "$(basename "$0") $1 $2" in
  "kubectl get pods") echo "prometheus-server-0" ;;
esac
exit 0
'''
LOGS = ('log_info(){ echo "I:$*"; }; log_warn(){ echo "W:$*"; }; log_error(){ echo "E:$*" >&2; }; '
        'log_step(){ :; }; log_detail(){ :; }; log_skip(){ echo "S:$*"; }\n')

BASE = """
project_name: acme
aws_region: us-west-2
eks: {cluster_name: acme-eks}
prometheus:
  scrape_interval: 15s
  scrape_timeout: 10s
  retention: 2h
  resources: {requests_cpu: 500m, requests_memory: 1Gi, limits_cpu: "1", limits_memory: 2Gi}
alerting: {enabled: true, sns_topic_name: acme-alerts}
amp: {workspace_name: acme, existing_workspace_id: ""}
"""
EKS = BASE + "backend: {type: eks, eks: {retention: 30d, prometheus_storage: 200Gi}}\n"

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def mirror(extra=""):
    return BASE + ("backend:\n  type: eks\n  eks:\n    retention: 30d\n    prometheus_storage: 200Gi\n"
                   "    amp_mirror:\n      enabled: true\n" + extra)


def check(cond, msg):
    checks[0] += 1
    if not cond:
        failures.append(msg)
        print("  FAIL", msg)


def src(name="deploy.sh"):
    return open(os.path.join(REPO, name), encoding="utf-8").read()


def fn(text, name):
    return re.search(rf"^{name}\(\) \{{[^\n]*\n.*?^\}}\n", text, re.S | re.M).group(0)


def between(text, start, end):
    return text[text.index(start):text.index(end)]


def workdir(cfg_text, generated=None):
    tmp = tempfile.mkdtemp()
    os.makedirs(os.path.join(tmp, ".generated"))
    for k, v in (generated or {}).items():
        open(os.path.join(tmp, ".generated", k), "w").write(v)
    open(os.path.join(tmp, "config.yaml"), "w").write(cfg_text)
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir)
    for name, text in (("aws", FAKE_AWS), ("helm", FAKE_TOOL), ("kubectl", FAKE_TOOL), ("eksctl", FAKE_TOOL)):
        p = os.path.join(bindir, name)
        open(p, "w").write(text)
        os.chmod(p, 0o755)
    return tmp


def run(tmp, script, env=None, fake_python=False):
    log = os.path.join(tmp, "calls.log")
    bindir = os.path.join(tmp, "bin")
    if fake_python:
        p = os.path.join(bindir, "python3")
        open(p, "w").write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(p, 0o755)
    full = dict(os.environ, PATH=os.pathsep.join([bindir, os.environ["PATH"]]), FAKE_LOG=log, **(env or {}))
    r = _run(["bash", "-c", script], capture_output=True, text=True, env=full)
    calls = open(log).read() if os.path.exists(log) else ""
    return r, calls


def deploy_script(tmp, body, tail):
    text = src()
    load = between(text, "    # BACKEND-EKS-1: 지표 저장", '    log_info "Metrics backend')
    return (LOGS + fn(text, "_yq_bool") + body +
            f'CONFIG_FILE="{tmp}/config.yaml" SCRIPT_DIR="{tmp}" NAMESPACE=db-monitoring AWS_REGION=us-west-2 AWS_ACCOUNT_ID=ACCT\n'
            'PROJECT_NAME=acme EKS_CLUSTER_NAME=acme-eks SNS_TOPIC_NAME=acme-alerts ALERTING_ENABLED=true AMP_WORKSPACE_ID=""\n'
            'PROM_RETENTION=2h SCRAPE_INTERVAL=15s SCRAPE_TIMEOUT=10s PROM_REQ_CPU=500m PROM_REQ_MEM=1Gi PROM_LIM_CPU=1 PROM_LIM_MEM=2Gi\n'
            'AMP_WORKSPACE_NAME=acme AMP_EXISTING_ID=""\n'
            'set -euo pipefail\nload_config_backend() {\n' + load + '}\nload_config_backend\n' + tail)


def gen(tmp, name):
    p = os.path.join(tmp, ".generated", name)
    return open(p).read().strip() if os.path.exists(p) else None


SHOW = ('echo "BACKEND=$BACKEND MIRROR=$AMP_MIRROR_ENABLED NAME=$AMP_MIRROR_WORKSPACE_NAME '
        'SCOPE=$AMP_MIRROR_SCOPE EXISTING=$AMP_MIRROR_EXISTING_ID"\n')


def test_settings():
    for cfg, want in (
            (EKS, "BACKEND=eks MIRROR=false NAME= SCOPE=database EXISTING="),
            (BASE, "BACKEND=eks MIRROR=false NAME= SCOPE=database EXISTING="),
            (mirror(), "BACKEND=eks MIRROR=true NAME=acme-eks-metrics SCOPE=database EXISTING="),
            (mirror(f"      workspace_name: ai-metrics\n      scope: all\n      existing_workspace_id: {WS_GIVEN}\n"),
             f"BACKEND=eks MIRROR=true NAME=ai-metrics SCOPE=all EXISTING={WS_GIVEN}"),
            (mirror().replace("type: eks", "type: managed"), "BACKEND=managed MIRROR=false NAME= SCOPE=database EXISTING=")):
        tmp = workdir(cfg)
        r, _ = run(tmp, deploy_script(tmp, "", SHOW))
        check(want in r.stdout, f"설정 읽기 → {want}: {r.stdout[-200:]} {r.stderr[-200:]}")
        shutil.rmtree(tmp, ignore_errors=True)
    for extra, needle in (("      scope: everything\n", "scope must be database or all"),
                          ("      existing_workspace_id: my-workspace\n", "existing_workspace_id"),
                          ("      workspace_name: 'bad name'\n", "workspace_name"),
                          ("", None)):
        cfg = mirror(extra) if needle else mirror().replace("enabled: true", "enabled: maybe")
        tmp = workdir(cfg)
        r, _ = run(tmp, deploy_script(tmp, "", SHOW))
        check(r.returncode != 0 and (needle or "true/false") in r.stderr, f"잘못된 값 거부 {extra.strip() or 'enabled: maybe'}: {r.stderr[-200:]}")
        shutil.rmtree(tmp, ignore_errors=True)


def test_backend_detection_is_not_flipped_by_the_mirror():
    cases = ((BASE, {"amp-workspace-id": WS_OLD + "\n", "amp-mirror": WS_OLD + "\n"}, "eks"),
             (BASE, {"amp-workspace-id": WS_OLD + "\n"}, "managed"),
             (BASE, {"amp-workspace-id": WS_NEW + "\n", "amp-mirror": WS_OLD + "\n"}, "managed"),
             (BASE + "backend: {type: managed}\n", {"amp-workspace-id": WS_OLD + "\n", "amp-mirror": WS_OLD + "\n"}, "managed"))
    for cfg, generated, want in cases:
        tmp = workdir(cfg, generated)
        r, _ = run(tmp, deploy_script(tmp, "", SHOW))
        check(f"BACKEND={want} " in r.stdout, f"deploy.sh 백엔드 판정 {sorted(generated)} → {want}: {r.stdout[-160:]}{r.stderr[-160:]}")
        # cleanup.sh 도 같은 규칙이어야 한다 (grafana-eks 표시가 없어도)
        text = src("cleanup.sh")
        load = between(text, "    # Try to load saved resource IDs from deployment", '    log_info "Configuration loaded')
        script = (LOGS + f'CONFIG_FILE="{tmp}/config.yaml" GENERATED_DIR="{tmp}/.generated"\nset -euo pipefail\n'
                  'f() {\n' + load + '}\nf\necho "BACKEND=$BACKEND MIRROR_ID=${AMP_MIRROR_ID}"\n')
        r, _ = run(tmp, script)
        check(f"BACKEND={want} " in r.stdout, f"cleanup.sh 백엔드 판정 {sorted(generated)} → {want}: {r.stdout[-160:]}{r.stderr[-160:]}")
        shutil.rmtree(tmp, ignore_errors=True)


def run_mirror(cfg, generated=None, describe="ACTIVE"):
    tmp = workdir(cfg, generated)
    text = src()
    body = fn(text, "deploy_amp") + fn(text, "deploy_amp_mirror")
    r, calls = run(tmp, deploy_script(tmp, body, 'deploy_amp_mirror\necho "WS=$AMP_WORKSPACE_ID URL=$AMP_REMOTE_WRITE_URL"\n'),
                   env={"FAKE_DESCRIBE": describe})
    return tmp, r, calls


def test_workspace_create_reuse_and_ownership():
    tmp, r, calls = run_mirror(mirror())
    check(r.returncode == 0 and f"WS={WS_NEW} " in r.stdout, f"새 워크스페이스: {r.stdout[-200:]}{r.stderr[-300:]}")
    check("amp create-workspace --alias acme-eks-metrics" in calls, f"별칭 기본값으로 생성: {calls[:300]}")
    check(f"workspaces/{WS_NEW}/api/v1/remote_write" in r.stdout, "remote_write 주소")
    check((gen(tmp, "amp-workspace-id"), gen(tmp, "amp-mirror"), gen(tmp, "amp-created-by-us")) == (WS_NEW, WS_NEW, "true"),
          "기록: 워크스페이스 ID · 미러 표시 · 소유권 true")
    check(f"workspace/{WS_NEW}" in calls and "MetricsMirrorOf=acme-eks" in calls and "amp tag-resource" in calls, "미러 태그")
    check("create-rule-groups-namespace" not in calls and "alert-manager-definition" not in calls, "AMP 에 규칙·Alertmanager 를 싣지 않음")
    shutil.rmtree(tmp, ignore_errors=True)

    own = {"amp-workspace-id": WS_OLD + "\n", "amp-mirror": WS_OLD + "\n", "amp-created-by-us": "true\n"}
    tmp, r, calls = run_mirror(mirror(), own)
    check(r.returncode == 0 and f"WS={WS_OLD} " in r.stdout and "create-workspace" not in calls,
          f"재배포는 앞선 워크스페이스를 다시 쓴다: {r.stdout[-200:]}{r.stderr[-200:]}")
    check(gen(tmp, "amp-created-by-us") == "true", "재배포 뒤에도 소유권 유지")
    shutil.rmtree(tmp, ignore_errors=True)

    tmp, r, calls = run_mirror(mirror(f"      existing_workspace_id: {WS_GIVEN}\n"))
    check(r.returncode == 0 and f"WS={WS_GIVEN} " in r.stdout and "create-workspace" not in calls, "지정한 기존 워크스페이스 사용")
    check(gen(tmp, "amp-created-by-us") == "false" and gen(tmp, "amp-mirror") == WS_GIVEN, "지정받은 워크스페이스는 소유권 false")
    shutil.rmtree(tmp, ignore_errors=True)

    tmp, r, calls = run_mirror(mirror(), dict(own, **{"amp-created-by-us": "false\n"}), describe="notfound")
    check(r.returncode == 0 and f"WS={WS_NEW} " in r.stdout and "create-workspace" in calls, f"기록된 워크스페이스가 없으면 새로 만든다: {r.stderr[-200:]}")
    check(gen(tmp, "amp-created-by-us") == "true", "새로 만든 워크스페이스의 소유권 true")
    shutil.rmtree(tmp, ignore_errors=True)

    for state in ("error", "CREATING"):
        tmp, r, calls = run_mirror(mirror(), own, describe=state)
        check(r.returncode != 0 and "create-workspace" not in calls and gen(tmp, "amp-workspace-id") == WS_OLD,
              f"조회 실패·비정상 상태({state})면 새로 만들지 않고 중단")
        shutil.rmtree(tmp, ignore_errors=True)


def prometheus_values(cfg):
    tmp = workdir(cfg)
    text = src()
    body = fn(text, "deploy_amp") + fn(text, "deploy_amp_mirror") + fn(text, "deploy_prometheus")
    tail = ('PROMETHEUS_ROLE_ARN=prom-role ALERTMANAGER_ROLE_ARN=am-role\n'
            'if [[ "$AMP_MIRROR_ENABLED" == true ]]; then deploy_amp_mirror; fi\ndeploy_prometheus\n')
    r, calls = run(tmp, deploy_script(tmp, body, tail))
    path = os.path.join(tmp, ".generated", "prometheus-values.yaml")
    raw = open(path).read() if os.path.exists(path) else ""
    shutil.rmtree(tmp, ignore_errors=True)
    return r, calls, raw


def test_prometheus_values():
    r, calls, off = prometheus_values(EKS)
    check(r.returncode == 0 and off, f"미러 끔: 값 파일 생성 {r.stderr[-300:]}")
    check("remoteWrite" not in off and "aws amp" not in calls, "미러 끔: remoteWrite 없음, AMP API 호출 없음")
    r, calls, on = prometheus_values(mirror())
    check(r.returncode == 0 and on, f"미러 켬: 값 파일 생성 {r.stderr[-300:]}")
    if not (off and on):
        return
    v = yaml.safe_load(on)
    server = v["server"]
    rw = server.get("remoteWrite") or []
    check(len(rw) == 1 and rw[0]["url"].endswith(f"/workspaces/{WS_NEW}/api/v1/remote_write") and rw[0]["sigv4"]["region"] == "us-west-2",
          f"remoteWrite 1개 (SigV4, 미러 워크스페이스): {rw}")
    check(server["retention"] == "30d" and server["persistentVolume"]["size"] == "200Gi", "eks 보관 기간·PV 유지")
    check(v["alertmanager"]["enabled"] is True and v["alertmanager"]["persistence"]["enabled"] is True, "EKS Alertmanager 유지")
    # 미러를 켠 값에서 remoteWrite 블록만 빼면 끈 값과 같다
    start = on.index("  remoteWrite:")
    end = on.index("\n\n# AUDIT M01")
    check(on[:start] + on[end:] == off, "켠 값 − remoteWrite 블록 = 끈 값")
    relabel = rw[0].get("write_relabel_configs") or []
    check(len(relabel) == 1 and relabel[0]["action"] == "keep" and relabel[0]["source_labels"] == ["db_engine", "__name__"],
          f"기본 범위 database: keep 규칙 1개 {relabel}")
    if relabel:
        rx, sep = re.compile(relabel[0]["regex"]), relabel[0]["separator"]
        keep = lambda engine, name: bool(rx.fullmatch(engine + sep + name))  # noqa: E731 — Prometheus 는 전체 일치로 판정
        for engine, name, want in (("aurora_mysql", "mysql_global_status_threads_running", True), ("aurora_mysql", "up", True),
                                   ("", "dbha:mysql_global_status_threads_running:max", True), ("", "rds:cpu_utilization:avg5m", True),
                                   ("", "aws_rds_cpuutilization_average", True), ("dynamodb", "aws_dynamodb_consumed_read_capacity_units_sum", True),
                                   # 발화 경보: db_engine 없는 경보(수집 공백 등)도 콘솔 진단이 AMP 에서 읽는다
                                   ("", "ALERTS", True), ("valkey", "ALERTS", True), ("", "ALERTS_FOR_STATE", False),
                                   ("", "node_cpu_seconds_total", False), ("", "kube_pod_info", False), ("", "up", False),
                                   ("", "container_memory_working_set_bytes", False)):
            check(keep(engine, name) is want, f"범위 database: db_engine={engine!r} {name} → {'보냄' if want else '안 보냄'}")
    r, calls, everything = prometheus_values(mirror("      scope: all\n"))
    check("remoteWrite" in everything and "write_relabel_configs" not in everything, "범위 all: 거르지 않고 전부 보냄")
    # managed 는 이번 변경과 무관하다: 짧은 로컬 보관 + remoteWrite, relabel 없음, Alertmanager 끔
    tmp = workdir(BASE + "backend: {type: managed}\n")
    text = src()
    tail = ('PROMETHEUS_ROLE_ARN=prom-role ALERTMANAGER_ROLE_ARN=""\nAMP_REMOTE_WRITE_URL=https://example.test/remote_write\ndeploy_prometheus\n')
    r, calls = run(tmp, deploy_script(tmp, fn(text, "deploy_prometheus"), tail))
    managed = yaml.safe_load(open(os.path.join(tmp, ".generated", "prometheus-values.yaml")))
    check(managed["server"]["retention"] == "2h" and managed["server"]["persistentVolume"]["size"] == "20Gi"
          and "write_relabel_configs" not in managed["server"]["remoteWrite"][0] and managed["alertmanager"]["enabled"] is False,
          "managed 값은 그대로")
    shutil.rmtree(tmp, ignore_errors=True)


def run_iam(cfg, generated=None):
    tmp = workdir(cfg, generated)
    text = src()
    body = between(text, "setup_iam_roles() {", "# =============================================================================\n# Prometheus Deployment")
    r, calls = run(tmp, deploy_script(tmp, body, f'AMP_WORKSPACE_ID={WS_NEW}\nsetup_iam_roles\n'))
    policy = open(os.path.join(tmp, ".generated", "prometheus-permissions-policy.json")).read() if r.returncode == 0 else ""
    shutil.rmtree(tmp, ignore_errors=True)
    return r, calls, policy


def test_remote_write_permission():
    if not JQ:
        print("  SKIP jq 없음")
        return
    r, calls, policy = run_iam(mirror())
    put = [line for line in calls.splitlines() if "iam put-role-policy" in line and "amp-mirror-remote-write" in line]
    check(r.returncode == 0 and len(put) == 1, f"미러 켬: 인라인 정책 1회 {r.stderr[-300:]}")
    check(bool(put) and "acme-prometheus-role" in put[0] and "aps:RemoteWrite" in put[0] and f"workspace/{WS_NEW}" in put[0]
          and "aps:Query" not in put[0], f"쓰기 권한만, 미러 워크스페이스에만: {put[:1]}")
    check("workspace/none" in policy, "관리형 정책은 eks 그대로 (workspace/none)")
    r, calls, _ = run_iam(EKS)
    check(r.returncode == 0 and "amp-mirror-remote-write" not in calls, "미러를 켠 적 없음: 관련 호출 없음")
    r, calls, _ = run_iam(EKS, {"amp-workspace-id": WS_OLD + "\n", "amp-mirror": WS_OLD + "\n"})
    check(r.returncode == 0 and "iam delete-role-policy" in calls and "amp-mirror-remote-write" in calls and "put-role-policy --role-name acme-prometheus-role" not in calls,
          "미러를 껐다: 쓰기 권한 회수")


def run_cleanup(generated, function, extra="", keep_data="false"):
    tmp = workdir(EKS, generated)
    text = src("cleanup.sh")
    body = "".join(fn(text, n) for n in ("run_or_dry", "aws_lookup_or_gone", function))
    load = between(text, "    # Try to load saved resource IDs from deployment", '    log_info "Configuration loaded')
    script = (LOGS + body + f'CONFIG_FILE="{tmp}/config.yaml" GENERATED_DIR="{tmp}/.generated" SCRIPT_DIR="{tmp}"\n'
              f'DRY_RUN=false KEEP_DATA={keep_data} DELETE_REUSED=false CLEANUP_FAILURES=0 AWS_REGION=us-west-2 AWS_ACCOUNT_ID=ACCT\n'
              'PROJECT_NAME=acme EKS_CLUSTER_NAME=acme-eks AMP_WORKSPACE_NAME=acme ALERTING_ENABLED=true SNS_TOPIC_NAME=acme-alerts\n'
              'set -uo pipefail\nf() {\n' + load + '}\nf\n' + extra + function + '\necho "FAILURES=$CLEANUP_FAILURES"\n')
    r, calls = run(tmp, script, env={"FAKE_DESCRIBE": "notfound"}, fake_python=True)
    shutil.rmtree(tmp, ignore_errors=True)
    return r, calls


def test_cleanup():
    mine = {"amp-workspace-id": WS_NEW + "\n", "amp-mirror": WS_NEW + "\n", "amp-created-by-us": "true\n", "grafana-eks": "1\n"}
    given = dict(mine, **{"amp-created-by-us": "false\n"})
    r, calls = run_cleanup(mine, "cleanup_amp")
    check(f"amp delete-workspace --workspace-id {WS_NEW}" in calls and "FAILURES=0" in r.stdout, f"이 배포가 만든 미러는 삭제: {r.stdout[-200:]}{r.stderr[-200:]}")
    r, calls = run_cleanup(given, "cleanup_amp")
    check("delete-workspace" not in calls, "지정받은 기존 워크스페이스는 삭제하지 않음")
    check("amp untag-resource" in calls and "MetricsMirrorOf" in calls and f"workspace/{WS_NEW}" in calls, "지정받은 워크스페이스에서 미러 태그만 제거")
    r, calls = run_cleanup(mine, "cleanup_amp", keep_data="true")
    check("delete-workspace" not in calls, "--keep-data 면 미러도 보존")
    r, calls = run_cleanup({"grafana-eks": "1\n"}, "cleanup_amp")
    check("aws amp" not in calls, "미러 없는 eks 정리는 AMP 를 부르지 않음")
    r, calls = run_cleanup(given, "cleanup_alerting")
    check("delete-rule-groups-namespace" not in calls and "delete-alert-manager-definition" not in calls,
          "미러 워크스페이스의 규칙·Alertmanager 는 건드리지 않음")
    r, calls = run_cleanup({"amp-workspace-id": WS_OLD + "\n"}, "cleanup_alerting")
    check("delete-rule-groups-namespace" in calls, "managed 정리는 기존대로 AMP 규칙을 지움")
    r, calls = run_cleanup(mine, "cleanup_iam")
    lines = calls.splitlines()
    drop = [i for i, line in enumerate(lines) if "iam delete-role-policy" in line and "amp-mirror-remote-write" in line]
    role = [i for i, line in enumerate(lines) if "iam delete-role --role-name acme-prometheus-role" in line]
    check(bool(drop) and bool(role) and drop[0] < role[0], f"역할 삭제 전에 미러 인라인 정책 제거: {lines[-8:]}")
    r, calls = run_cleanup({"grafana-eks": "1\n"}, "cleanup_iam")
    check("amp-mirror-remote-write" not in calls, "미러 없는 eks 정리는 인라인 정책 호출 없음")


def test_wiring():
    text = src()
    main = fn(text, "main")
    eks_branch = main[main.index("AMG_SKIP=true"):main.index("setup_iam_roles")]
    check('if [[ "$AMP_MIRROR_ENABLED" == "true" ]]' in eks_branch and "deploy_amp_mirror" in eks_branch,
          "미러는 eks 분기에서, 켰을 때만, IAM 역할 설정 전에")
    check(main.count("deploy_amp_mirror") == 1 and "deploy_amg" not in eks_branch, "미러는 AMG 를 만들지 않음")
    verify = between(text, "verify_pipeline() {", "print_summary() {")
    check('if [[ "${AMP_MIRROR_ENABLED:-false}" == "true" ]]' in verify and "prometheus_remote_storage_samples_failed_total" in verify,
          "수집 검증에 미러 전송 실패 확인 포함")
    for name in ("amp_put_rule_ns", "amp_put_alertmanager"):
        body = fn(text, name)
        check(body.index('if [[ "$BACKEND" == "eks" ]]') < body.index("aws amp"), f"{name}: eks(미러 포함)는 AMP 에 싣지 않음")
    example = yaml.safe_load(src("config.example.yaml"))["backend"]["eks"]["amp_mirror"]
    check(example == {"enabled": False, "workspace_name": "", "existing_workspace_id": "", "scope": "database"},
          f"config.example.yaml 기본값(끔): {example}")


if __name__ == "__main__":
    if not YQ:
        print("SKIP: yq 없음")
        sys.exit(0)
    for t in (test_settings, test_backend_detection_is_not_flipped_by_the_mirror, test_workspace_create_reuse_and_ownership,
              test_prometheus_values, test_remote_write_permission, test_cleanup, test_wiring):
        print(f"- {t.__name__}")
        t()
    print(f"\n{checks[0] - len(failures)}/{checks[0]} checks passed")
    sys.exit(1 if failures else 0)
