# -*- coding: utf-8 -*-
"""APP-SIGNALS-1 — CloudWatch Application Signals 선택 기능 배선 오프라인 검증.

AWS 를 호출하지 않는다. `aws` 를 가짜 실행 파일로 바꿔 호출 내역을 기록하고, 시나리오(AWS_FAKE_*)별 응답을 준다.
핵심 요구: "기존 것은 바꾸지 않고, 만든 것만 지운다". 각 실패 경로를 실제로 타게 만든다.

  enable-app-signals.sh
    - OIDC 공급자가 없거나 판단 불가(AccessDenied)면 아무것도 만들지 않고 실패
    - 이 플랫폼 태그가 없는(또는 다른 project_name 의) 기존 add-on: add-on·역할을 만들거나 바꾸지 않음 (성공 종료)
    - 같은 이름의 기존 역할이 우리 것이 아님(태그 없음·다른 project): 신뢰 정책·권한을 바꾸지 않고 실패
    - 새로 설치: 소유 표시(계정|리전|이름|프로젝트)를 남기고, 컨테이너 로그·전체 자동 계측 off 로 create-addon,
      버전 미지정 시 클러스터 기본 버전, 스키마에 autoMonitor 가 없으면 그 키를 빼고 설치
    - 우리 add-on 갱신: 버전 미지정이면 설치된 버전 유지(기본 버전으로 되돌리지 않음)
    - 스키마가 맞지 않으면 아무것도 바꾸기 전에 실패
    - 역할 이름 64자 초과면 시작 전에 실패
    - Transaction Search: 기본 안 함, 이미 켜져 있거나 조회가 실패하면 덮어쓰지 않음
    - --dry-run 은 계획을 보이고 아무것도 만들지 않음
  cleanup-app-signals.sh
    - 표시가 없으면 아무것도 지우지 않음
    - 표시가 있어도 태그가 우리 것이 아니면 남김
    - 삭제가 실패하면 표시를 남기고 종료 코드 1
    - 다른 계정·리전에서 쓴 표시나 읽을 수 없는 표시는 건너뛰고 종료 코드 1 (표시 보존)
    - 다른 project_name 의 리소스는 지우지 않음
    - --dry-run 은 계획(삭제·detach)을 모두 보이고 아무것도 지우지 않음
  애드온 모듈
    - deploy.sh·cleanup.sh·config 는 이 모듈을 부르거나 설정하지 않는다 (기본 파이프라인 그대로)
    - deploy-app-signals.sh: 대상 클러스터 = 인자 → APP_SIGNALS_CLUSTERS → config.yaml eks.cluster_name,
      project_name·aws_region 을 config.yaml 에서 읽고, 한 클러스터가 실패해도 계속하되 종료 코드 1
    - cleanup-app-signals.sh: CLUSTER_NAME 없이 실행하면 표시 파일이 있는 클러스터 전부 정리

실행: python3 scripts/tests/app_signals_wiring_test.py
  bash 는 macOS 에서는 /bin/bash(3.2)를 기본으로 쓴다(APP_SIGNALS_TEST_BASH 로 바꿀 수 있음).
  yq 가 없으면 config.yaml 읽기 검증은 SKIP 으로 보고한다(APP_SIGNALS_TEST_YQ 로 지정 가능).
"""
import json
import os
import re
import shlex
import shutil
import functools
import subprocess
import sys
import tempfile

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BASH = os.environ.get("APP_SIGNALS_TEST_BASH") or ("/bin/bash" if sys.platform == "darwin" else shutil.which("bash"))
YQ = os.environ.get("APP_SIGNALS_TEST_YQ") or shutil.which("yq") or (
    os.path.expanduser("~/.local/bin/yq") if os.path.exists(os.path.expanduser("~/.local/bin/yq")) else None)
failures, skips, checks = [], [], [0]
ACCT, REGION = "123456789012", "ap-northeast-2"

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def check(cond, msg):
    checks[0] += 1
    if not cond:
        failures.append(msg)
        print(f"  FAIL {msg}")


FAKE_AWS = r'''#!/usr/bin/env bash
# 호출 내역 기록 + 시나리오별 응답
printf '%q ' aws "$@" >> "$AWS_FAKE_LOG"; echo >> "$AWS_FAKE_LOG"
nf() { echo "An error occurred ($1) when calling the X operation: not found" >&2; exit 254; }
# 태그 응답은 --query "[ManagedBy, Project, ...]" --output text 형식(탭 구분)
tags() { case "$1" in ours) printf 'db-monitoring-platform\tproj' ;; other) printf 'db-monitoring-platform\tother' ;;
         *) printf 'None\tNone' ;; esac; }
case "$1 $2" in
  "sts get-caller-identity") echo "${AWS_FAKE_ACCOUNT:-123456789012}" ;;
  "eks describe-cluster") printf 'https://oidc.eks.ap-northeast-2.amazonaws.com/id/ABC\t1.32\n' ;;
  "iam get-open-id-connect-provider")
     case "${AWS_FAKE_OIDC:-yes}" in yes) echo ok ;; denied) echo "AccessDenied" >&2; exit 254 ;; *) nf NoSuchEntity ;; esac ;;
  "iam list-role-tags")
     case "${AWS_FAKE_ROLE:-absent}" in absent) nf NoSuchEntity ;; *) tags "$AWS_FAKE_ROLE"; echo ;; esac ;;
  "eks describe-addon")
     if [[ "$*" == *"--addon-name adot"* ]]; then nf ResourceNotFoundException; fi
     case "${AWS_FAKE_ADDON:-absent}" in absent) nf ResourceNotFoundException ;;
       *) tags "$AWS_FAKE_ADDON"; [[ "$*" == *addonVersion* ]] && printf '\tv6.8.0-eksbuild.1'; echo ;; esac ;;
  "eks describe-addon-versions") echo "v6.7.0-eksbuild.1" ;;
  "eks describe-addon-configuration")
     case "${AWS_FAKE_SCHEMA:-new}" in old) echo '{"properties":{"applicationSignals":{},"containerLogs":{}}}' ;;
       empty) echo '{}' ;;
       *) echo '{"properties":{"applicationSignals":{},"containerLogs":{},"manager":{"autoMonitor":{"monitorAllServices":{}}}}}' ;; esac ;;
  "eks delete-addon") [[ "${AWS_FAKE_DELETE_FAIL:-no}" == yes ]] && { echo "boom" >&2; exit 1; }; : ;;
  "xray get-trace-segment-destination")
     [[ "${AWS_FAKE_TS_DEST:-XRay}" == denied ]] && { echo "AccessDeniedException" >&2; exit 254; }; echo "${AWS_FAKE_TS_DEST:-XRay}" ;;
  *) : ;;
esac
'''


def fake_env(tmp, **kw):
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir, exist_ok=True)
    with open(os.path.join(bindir, "aws"), "w") as f:
        f.write(FAKE_AWS)
    os.chmod(os.path.join(bindir, "aws"), 0o755)
    env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], AWS_FAKE_LOG=os.path.join(tmp, "aws.log"),
               GENERATED_DIR=os.path.join(tmp, ".generated"), AWS_REGION=REGION, CLUSTER_NAME="app-eks", PROJECT_NAME="proj")
    env.update(kw)
    return env


def aws_calls(tmp):
    p = os.path.join(tmp, "aws.log")
    return [shlex.split(line) for line in open(p).read().splitlines()] if os.path.exists(p) else []


def called(calls, *prefix):
    return [c for c in calls if c[1:1 + len(prefix)] == list(prefix)]


def arg(call, name):
    return call[call.index(name) + 1] if name in call else None


def run(script, env, *args):
    return _run([BASH, os.path.join(REPO, "app-signals", script), *args], env=env, capture_output=True, text=True)


MUTATING = (("iam", "create-role"), ("iam", "update-assume-role-policy"), ("iam", "attach-role-policy"),
            ("eks", "create-addon"), ("eks", "update-addon"), ("eks", "delete-addon"), ("iam", "delete-role"))


def mutations(calls):
    return [c for c in calls if tuple(c[1:3]) in MUTATING]


def marks(tmp):
    d = os.path.join(tmp, ".generated", "app-signals")
    return {f: open(os.path.join(d, f)).read().strip() for f in sorted(os.listdir(d))} if os.path.isdir(d) else {}


# ---------------------------------------------------------------- enable
def test_enable_requires_oidc():
    for oidc in ("no", "denied"):
        with tempfile.TemporaryDirectory() as tmp:
            r = run("enable-app-signals.sh", fake_env(tmp, AWS_FAKE_OIDC=oidc))
            check(r.returncode != 0, f"OIDC {oidc}: 실패해야 함")
            check(not mutations(aws_calls(tmp)), f"OIDC {oidc}: 아무것도 바꾸면 안 됨")


def test_enable_new_addon():
    with tempfile.TemporaryDirectory() as tmp:
        r = run("enable-app-signals.sh", fake_env(tmp))
        calls = aws_calls(tmp)
        check(r.returncode == 0, f"새 설치 실패: {r.stderr[-300:]}")
        create = called(calls, "eks", "create-addon")
        check(len(create) == 1, "create-addon 한 번")
        if create:
            cfg = json.loads(arg(create[0], "--configuration-values"))
            check(cfg["applicationSignals"]["enabled"] is True, "applicationSignals.enabled=true")
            check(cfg["containerLogs"]["enabled"] is False, "containerLogs 기본 off")
            check(cfg["manager"]["applicationSignals"]["autoMonitor"]["monitorAllServices"] is False, "전체 자동 계측 off")
            check(arg(create[0], "--resolve-conflicts") == "NONE", "설치 시 기존 쿠버네티스 리소스를 덮어쓰지 않음")
            check(arg(create[0], "--addon-version") == "v6.7.0-eksbuild.1", "버전 미지정 시 클러스터 기본 버전으로 고정")
            check("ManagedBy=db-monitoring-platform" in arg(create[0], "--tags"), "add-on 소유 태그")
        role = called(calls, "iam", "create-role")
        check(len(role) == 1 and arg(role[0], "--role-name") == "proj-app-eks-cw-agent", "역할 이름 규칙")
        check(bool(role) and "Key=ManagedBy,Value=db-monitoring-platform" in role[0], "역할 소유 태그")
        check(not called(calls, "iam", "update-assume-role-policy"), "새 역할이면 update 안 함")
        check(bool(called(calls, "application-signals", "start-discovery")), "start-discovery")
        check(not called(calls, "xray") and not called(calls, "logs"), "Transaction Search 기본 안 함")
        m = marks(tmp)
        check(m.get("app-eks.addon") == f"{ACCT}|{REGION}|amazon-cloudwatch-observability|proj", f"add-on 표시: {m}")
        check(m.get("app-eks.role") == f"{ACCT}|{REGION}|proj-app-eks-cw-agent|proj", f"역할 표시: {m}")


def test_enable_old_schema_drops_automonitor():
    with tempfile.TemporaryDirectory() as tmp:
        r = run("enable-app-signals.sh", fake_env(tmp, AWS_FAKE_SCHEMA="old"))
        create = called(aws_calls(tmp), "eks", "create-addon")
        check(r.returncode == 0 and bool(create) and "manager" not in json.loads(arg(create[0], "--configuration-values")),
              "스키마에 autoMonitor 가 없으면 manager 키 없이 설치")


def test_enable_foreign_addon_untouched():
    for owner in ("foreign", "other"):
        with tempfile.TemporaryDirectory() as tmp:
            r = run("enable-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON=owner))
            calls = aws_calls(tmp)
            check(r.returncode == 0, f"기존 add-on({owner}) 경로 실패: {r.stderr[-300:]}")
            check(not mutations(calls), f"남의 add-on({owner}) 이면 역할도 add-on 도 바꾸지 않음: {mutations(calls)}")
            check(marks(tmp) == {}, f"남의 add-on({owner}) 이면 표시를 남기지 않음")


def test_enable_foreign_role_refused():
    for owner in ("foreign", "other"):
        with tempfile.TemporaryDirectory() as tmp:
            r = run("enable-app-signals.sh", fake_env(tmp, AWS_FAKE_ROLE=owner))
            check(r.returncode != 0, f"같은 이름의 남의 역할({owner})이 있으면 실패")
            check(not mutations(aws_calls(tmp)), f"남의 역할({owner}) 신뢰 정책·권한을 바꾸지 않음")


def test_enable_schema_checked_before_changes():
    with tempfile.TemporaryDirectory() as tmp:
        r = run("enable-app-signals.sh", fake_env(tmp, AWS_FAKE_SCHEMA="empty"))
        check(r.returncode != 0, "스키마에 applicationSignals 가 없으면 실패")
        check(not mutations(aws_calls(tmp)) and marks(tmp) == {}, "스키마 실패는 역할을 만들기 전에 멈춤")


def test_enable_own_role_and_addon_update():
    with tempfile.TemporaryDirectory() as tmp:
        r = run("enable-app-signals.sh", fake_env(tmp, AWS_FAKE_ROLE="ours", AWS_FAKE_ADDON="ours"))
        calls = aws_calls(tmp)
        check(r.returncode == 0, f"우리 역할·add-on 갱신 실패: {r.stderr[-300:]}")
        check(bool(called(calls, "iam", "update-assume-role-policy")) and not called(calls, "iam", "create-role"),
              "우리 역할은 갱신")
        up = called(calls, "eks", "update-addon")
        check(bool(up) and arg(up[0], "--resolve-conflicts") == "PRESERVE", "우리 add-on 은 PRESERVE 로 갱신")
        check(bool(up) and arg(up[0], "--addon-version") == "v6.8.0-eksbuild.1", "버전 미지정 갱신은 설치된 버전 유지")
        check(not called(calls, "eks", "describe-addon-versions"), "갱신 경로는 기본 버전을 조회하지 않음")


def test_enable_role_name_too_long():
    with tempfile.TemporaryDirectory() as tmp:
        r = run("enable-app-signals.sh", fake_env(tmp, PROJECT_NAME="p" * 40, CLUSTER_NAME="c" * 20))
        check(r.returncode != 0 and not aws_calls(tmp), "역할 이름 64자 초과면 AWS 호출 전에 실패")


def test_enable_transaction_search():
    with tempfile.TemporaryDirectory() as tmp:
        run("enable-app-signals.sh", fake_env(tmp, TRANSACTION_SEARCH="true", AWS_FAKE_TS_DEST="CloudWatchLogs"))
        calls = aws_calls(tmp)
        check(not called(calls, "xray", "update-indexing-rule") and not called(calls, "logs"),
              "이미 켜진 Transaction Search 는 덮어쓰지 않음")
    with tempfile.TemporaryDirectory() as tmp:
        r = run("enable-app-signals.sh", fake_env(tmp, TRANSACTION_SEARCH="true", AWS_FAKE_TS_DEST="denied"))
        calls = aws_calls(tmp)
        check(r.returncode == 0 and not called(calls, "xray", "update-trace-segment-destination")
              and not called(calls, "xray", "update-indexing-rule") and not called(calls, "logs"),
              "destination 조회가 실패하면 Transaction Search 를 건드리지 않음")
    with tempfile.TemporaryDirectory() as tmp:
        run("enable-app-signals.sh", fake_env(tmp, TRANSACTION_SEARCH="true", SPAN_INDEXING_PERCENT="2"))
        rule = called(aws_calls(tmp), "xray", "update-indexing-rule")
        check(bool(rule) and json.loads(arg(rule[0], "--rule"))["Probabilistic"]["DesiredSamplingPercentage"] == 2,
              "꺼져 있으면 지정한 비율로 켬")


def test_enable_dry_run():
    with tempfile.TemporaryDirectory() as tmp:
        r = run("enable-app-signals.sh", fake_env(tmp), "--dry-run")
        check(r.returncode == 0 and not mutations(aws_calls(tmp)) and marks(tmp) == {}, "dry-run 은 아무것도 만들지 않음")
        check("[DRY-RUN] aws eks create-addon" in r.stderr and "[DRY-RUN] aws iam create-role" in r.stderr,
              "dry-run 계획이 출력에 보여야 함")


# ---------------------------------------------------------------- cleanup
def write_marks(tmp, acct=ACCT, content=None):
    d = os.path.join(tmp, ".generated", "app-signals")
    os.makedirs(d, exist_ok=True)
    for k, name in (("addon", "amazon-cloudwatch-observability"), ("role", "proj-app-eks-cw-agent")):
        with open(os.path.join(d, f"app-eks.{k}"), "w") as f:
            f.write(f"{acct}|{REGION}|{name}|proj\n" if content is None else content)


def test_cleanup():
    with tempfile.TemporaryDirectory() as tmp:
        r = run("cleanup-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON="ours", AWS_FAKE_ROLE="ours"))
        check(r.returncode == 0 and not mutations(aws_calls(tmp)), "표시가 없으면 아무것도 지우지 않음")
    with tempfile.TemporaryDirectory() as tmp:
        write_marks(tmp)
        r = run("cleanup-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON="ours", AWS_FAKE_ROLE="ours"))
        calls = aws_calls(tmp)
        check(r.returncode == 0, f"정상 정리 실패: {r.stderr[-300:]}")
        check(bool(called(calls, "eks", "delete-addon")) and bool(called(calls, "iam", "delete-role")), "우리 add-on·역할 삭제")
        check(marks(tmp) == {}, "삭제 뒤 표시 제거")
    with tempfile.TemporaryDirectory() as tmp:
        write_marks(tmp)
        r = run("cleanup-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON="foreign", AWS_FAKE_ROLE="foreign"))
        check(r.returncode == 0 and not mutations(aws_calls(tmp)), "표시가 있어도 우리 태그가 아니면 지우지 않음")
    with tempfile.TemporaryDirectory() as tmp:
        write_marks(tmp)
        r = run("cleanup-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON="other", AWS_FAKE_ROLE="other"))
        check(r.returncode == 0 and not mutations(aws_calls(tmp)), "다른 project_name 의 add-on·역할은 지우지 않음")
    with tempfile.TemporaryDirectory() as tmp:
        write_marks(tmp)
        r = run("cleanup-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON="ours", AWS_FAKE_ROLE="ours"), "--dry-run")
        check(r.returncode == 0 and not mutations(aws_calls(tmp)) and len(marks(tmp)) == 2, "cleanup dry-run 은 지우지 않음")
        check(r.stderr.count("[DRY-RUN]") == 4, f"cleanup dry-run 계획 4줄(delete-addon·detach 2·delete-role): "
                                               f"{r.stderr.count('[DRY-RUN]')}")
    with tempfile.TemporaryDirectory() as tmp:
        write_marks(tmp)
        r = run("cleanup-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON="ours", AWS_FAKE_ROLE="ours", AWS_FAKE_DELETE_FAIL="yes"))
        check(r.returncode == 1, "삭제 실패면 종료 코드 1")
        check("app-eks.addon" in marks(tmp), "삭제 실패면 add-on 표시를 남김")
    with tempfile.TemporaryDirectory() as tmp:
        write_marks(tmp, acct="999999999999")
        r = run("cleanup-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON="ours", AWS_FAKE_ROLE="ours"))
        check(not mutations(aws_calls(tmp)) and len(marks(tmp)) == 2, "다른 계정 표시는 건너뛰고 남김")
        check(r.returncode == 1, "다른 계정 표시를 건너뛰면 종료 코드 1 (cleanup.sh 가 표시를 보존하도록)")
    with tempfile.TemporaryDirectory() as tmp:
        write_marks(tmp, content="")
        r = run("cleanup-app-signals.sh", fake_env(tmp, AWS_FAKE_ADDON="ours", AWS_FAKE_ROLE="ours"))
        check(r.returncode == 1 and not mutations(aws_calls(tmp)) and len(marks(tmp)) == 2, "빈 표시는 건너뛰고 종료 코드 1")


# ---------------------------------------------------------------- 애드온 모듈: deploy-app-signals.sh / 전체 정리
def test_module_independent():
    """다른 확장 모듈처럼 deploy.sh·cleanup.sh·config는 이 모듈을 부르거나 설정하지 않는다 (기본 파이프라인 그대로)."""
    for path in ("deploy.sh", "cleanup.sh", "config.yaml", "config.example.yaml"):
        src = open(os.path.join(REPO, path), encoding="utf-8").read()
        check("app-signals" not in src and "app_signals" not in src and "APP_SIGNALS" not in src,
              f"{path}: app-signals 모듈을 참조하지 않음")


def stub_enable(tmp, fail_on=""):
    """deploy-app-signals.sh 가 부르는 enable-app-signals.sh 를 기록용 stub 으로 바꾼 저장소 사본."""
    root = os.path.join(tmp, "repo")
    os.makedirs(os.path.join(root, "app-signals"))
    shutil.copy(os.path.join(REPO, "app-signals", "deploy-app-signals.sh"), os.path.join(root, "app-signals"))
    with open(os.path.join(root, "app-signals", "enable-app-signals.sh"), "w") as f:
        f.write('#!/usr/bin/env bash\necho "$CLUSTER_NAME|$PROJECT_NAME|$AWS_REGION|$GENERATED_DIR|$*" >> "$STUB_LOG"\n'
                f'[[ "$CLUSTER_NAME" != "{fail_on}" ]]\n')
    os.chmod(os.path.join(root, "app-signals", "enable-app-signals.sh"), 0o755)
    return root


def test_deploy_app_signals_runner():
    cases = [  # (인자, 환경, config, 기대 클러스터, 기대 rc, fail_on)
        ([], {}, "project_name: p1\naws_region: r1\neks:\n  cluster_name: mon-eks\n", ["mon-eks"], 0, ""),
        (["app-a", "app-b"], {}, "project_name: p1\naws_region: r1\n", ["app-a", "app-b"], 0, ""),
        ([], {"APP_SIGNALS_CLUSTERS": "app-a app-b"}, "project_name: p1\naws_region: r1\n", ["app-a", "app-b"], 0, ""),
        (["app-a", "app-b"], {}, "project_name: p1\naws_region: r1\n", ["app-a", "app-b"], 1, "app-a"),
        ([], {}, "project_name: p1\naws_region: r1\n", [], 2, ""),
        (["--dry-run", "app-a"], {"PROJECT_NAME": "p2", "AWS_REGION": "r2"}, "project_name: p1\naws_region: r1\n",
         ["app-a"], 0, ""),
    ]
    for args, extra, cfg, want, rc, fail_on in cases:
        if not YQ and not extra.get("PROJECT_NAME"):
            continue
        with tempfile.TemporaryDirectory() as tmp:
            root = stub_enable(tmp, fail_on)
            with open(os.path.join(root, "config.yaml"), "w") as f:
                f.write(cfg)
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            if YQ:
                os.symlink(YQ, os.path.join(bindir, "yq"))
            log = os.path.join(tmp, "stub.log")
            env = {k: v for k, v in os.environ.items() if k not in ("PROJECT_NAME", "AWS_REGION", "APP_SIGNALS_CLUSTERS")}
            env.update(PATH=bindir + os.pathsep + os.environ["PATH"], STUB_LOG=log, **extra)
            r = _run([BASH, os.path.join(root, "app-signals", "deploy-app-signals.sh"), *args], env=env,
                               capture_output=True, text=True, stdin=subprocess.DEVNULL)
            got = open(log).read().splitlines() if os.path.exists(log) else []
            tag = f"deploy-app-signals args={args} env={extra}"
            check(r.returncode == rc, f"{tag}: rc {r.returncode} != {rc} ({r.stderr[-150:]})")
            check([g.split("|")[0] for g in got] == want, f"{tag}: 클러스터 {got}")
            if got:
                proj, region = ("p2", "r2") if extra.get("PROJECT_NAME") else ("p1", "r1")
                check(all(g.split("|")[1:4] == [proj, region, os.path.join(root, ".generated")] for g in got),
                      f"{tag}: 프로젝트·리전·GENERATED_DIR 전달 {got[0]}")
                check(all(g.endswith("|--dry-run") == ("--dry-run" in args) for g in got), f"{tag}: --dry-run 전달")
    if not YQ:
        skips.append("deploy-app-signals config.yaml 읽기 (yq 없음)")


def test_cleanup_all_markers():
    """CLUSTER_NAME 없이 실행하면 표시 파일이 있는 클러스터마다 정리한다."""
    with tempfile.TemporaryDirectory() as tmp:
        d = os.path.join(tmp, ".generated", "app-signals")
        os.makedirs(d)
        for c in ("app-a", "app-b"):
            for k, name in (("addon", "amazon-cloudwatch-observability"), ("role", f"proj-{c}-cw-agent")):
                with open(os.path.join(d, f"{c}.{k}"), "w") as f:
                    f.write(f"{ACCT}|{REGION}|{name}|proj\n")
        with open(os.path.join(d, "app-c.role"), "w") as f:   # 역할만 만들고 중단된 클러스터
            f.write(f"{ACCT}|{REGION}|proj-app-c-cw-agent|proj\n")
        env = fake_env(tmp, AWS_FAKE_ADDON="ours", AWS_FAKE_ROLE="ours")
        env.pop("CLUSTER_NAME")
        r = run("cleanup-app-signals.sh", env)
        calls = aws_calls(tmp)
        check(r.returncode == 0, f"전체 정리 rc: {r.stderr[-200:]}")
        check(sorted(arg(c, "--cluster-name") for c in called(calls, "eks", "delete-addon")) == ["app-a", "app-b"],
              "클러스터마다 add-on 삭제")
        check(sorted(arg(c, "--role-name") for c in called(calls, "iam", "delete-role")) == [
            "proj-app-a-cw-agent", "proj-app-b-cw-agent", "proj-app-c-cw-agent"], "클러스터마다 역할 삭제 (역할 표시만 남은 것 포함)")
        check(marks(tmp) == {}, "표시 모두 제거")
    with tempfile.TemporaryDirectory() as tmp:
        env = fake_env(tmp)
        env.pop("CLUSTER_NAME")
        r = run("cleanup-app-signals.sh", env)
        check(r.returncode == 0 and not mutations(aws_calls(tmp)), "표시가 없으면 아무것도 안 함")


if __name__ == "__main__":
    if not BASH:
        print("SKIP: bash 없음")
        sys.exit(0)
    print(f"bash: {BASH}  yq: {YQ or '-'}")
    for t in (test_enable_requires_oidc, test_enable_new_addon, test_enable_old_schema_drops_automonitor,
              test_enable_foreign_addon_untouched, test_enable_foreign_role_refused, test_enable_schema_checked_before_changes,
              test_enable_own_role_and_addon_update,
              test_enable_role_name_too_long, test_enable_transaction_search, test_enable_dry_run, test_cleanup,
              test_module_independent, test_deploy_app_signals_runner, test_cleanup_all_markers):
        print(f"- {t.__name__}")
        t()
    print(f"\n{checks[0] - len(failures)}/{checks[0]} checks passed" + (f", skipped: {', '.join(skips)}" if skips else ""))
    sys.exit(1 if failures else 0)
