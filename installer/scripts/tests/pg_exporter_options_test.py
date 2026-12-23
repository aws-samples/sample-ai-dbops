#!/usr/bin/env python3
"""
pg_exporter_options_test.py — postgres_exporter stat_wal_receiver 옵션 배선 정적 검증 (DB/클라우드 접속 없음)

왜 필요한가:
  pg_stat_wal_receiver 는 postgres_exporter v0.16 에 stat_wal_receiver 컬렉터로 이미 들어있지만
  defaultDisabled 라서 플래그 없이는 수집되지 않는다. 같은 지표를 커스텀 쿼리로 중복 구현하면
  유지보수가 갈리므로 E+(exporter opt-in) 경로로만 켜야 한다. 다만 pg_stat_wal_receiver 는
  streaming standby 에서만 행이 생기고 Aurora PostgreSQL Reader 는 공유 스토리지 기반이라
  비어 있으므로, 전체 대상 일괄 ON 은 금지이고 기본은 명시 OFF 여야 한다.

  이 테스트는 모든 배포 경로가
    (1) 공통 환경변수 PG_ENABLE_WAL_RECEIVER 를 쓰고 기본값이 false 이며,
    (2) 렌더 결과가 --collector.stat_wal_receiver / --no-collector.stat_wal_receiver
        두 리터럴로만 고정되어 환경변수 값이 매니페스트/helm 인자에 그대로 끼어들 수 없고,
    (3) true/false 이외의 값은 거부되며,
    (4) 커스텀 쿼리로 pg_stat_wal_receiver 를 중복 구현하지 않고,
    (5) v0.16 의 slot_name NULL 행 누락 제약이 주석으로 남아 있는지
  를 정적으로 확인한다. 실환경 동작(실제 exporter 실행 결과)은 검증하지 않는다.

실행: python3 scripts/tests/pg_exporter_options_test.py   (종료코드 0 = 통과)
"""
import os
import re
import shutil
import functools
import subprocess
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))

ON = "--collector.stat_wal_receiver"
OFF = "--no-collector.stat_wal_receiver"
ENV = "PG_ENABLE_WAL_RECEIVER"

failures = []

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def check(cond, msg):
    if not cond:
        failures.append(msg)


def shell_prefix():
    """배포 스크립트 분기는 POSIX 문법이라 bash 가 없는 개발 환경에서는 sh/BusyBox 로 검증한다."""
    for cand in ("bash", "sh"):
        found = shutil.which(cand)
        if found:
            return [found]
    bb = shutil.which("busybox")          # 개발용 Windows 환경(BusyBox) 대비
    return [bb, "sh"] if bb else []


def run_sh(script):
    prefix = shell_prefix()
    if not prefix:
        return None
    # stdin 차단 + 타임아웃: 추출 조각이 깨져 heredoc 이 열린 채 입력을 기다리는 일을 막는다.
    return _run(prefix + ["-c", script], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60)


def read(rel):
    path = os.path.join(ROOT, rel)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def toggle_sources():
    """레포별로 존재하는 파일만 대상으로 한다(Production/Workshop 공용 테스트)."""
    cands = [
        "deploy.sh",                                                  # Production 직접 배포
        "deploy-all.sh",                                              # Workshop 직접 배포(Helm)
        "auto-discovery/discovery.sh",                                # Production 자동 탐색
        "scripts/db-discovery.sh",                                    # Workshop 자동 탐색
    ]
    return [(c, read(c)) for c in cands if read(c) is not None]


def test_env_default_off_and_fixed_literals():
    found = False
    for rel, text in toggle_sources():
        if ENV not in text:
            continue
        found = True
        check(f'"${{{ENV}:-false}}"' in text,
              f"{rel}: {ENV} 기본값이 false 가 아니다 (${{{ENV}:-false}} 형태 필요)")
        check(ON in text and OFF in text,
              f"{rel}: {ENV} 분기에 ON/OFF 리터럴이 모두 없다")
        # 환경변수를 플래그 문자열에 직접 보간하면(예: --collector.$VAR) 주입 위험
        check(not re.search(r"--(no-)?collector\.\S*\$\{?" + ENV, text),
              f"{rel}: 컬렉터 플래그에 {ENV} 를 직접 보간하고 있다(주입 위험)")
        # true/false 이외의 값은 거부되어야 한다
        check(re.search(r"\*\)\s*.*(log_error|exit 1|return 1)", text) is not None,
              f"{rel}: {ENV} 의 잘못된 값에 대한 거부 분기가 없다")
    check(found, f"{ENV} 배선이 있는 배포 스크립트를 찾지 못했다")


def test_rendered_flag_is_whitelisted_only():
    """셸 분기를 실제로 실행해 허용 입력/거부 입력 동작을 확인한다(네트워크·클라우드 없음)."""
    prefix = shell_prefix()
    if not prefix:
        print("SKIP: bash/sh 를 찾을 수 없어 셸 분기 실행 검증을 건너뜀")
        return
    script = f"""
set -u
pg_wal_receiver_flag() {{
    case "${{{ENV}:-false}}" in
        true)  echo "{ON}" ;;
        false) echo "{OFF}" ;;
        *)     echo "INVALID" >&2; return 1 ;;
    esac
}}
pg_wal_receiver_flag
"""
    cases = [
        ({}, OFF, 0),
        ({ENV: "false"}, OFF, 0),
        ({ENV: "true"}, ON, 0),
        ({ENV: ""}, OFF, 0),
        ({ENV: "TRUE"}, "", 1),
        ({ENV: "1"}, "", 1),
        ({ENV: 'true; rm -rf /'}, "", 1),
        ({ENV: '$(whoami)'}, "", 1),
    ]
    for env_over, expect_out, expect_rc in cases:
        env = {k: v for k, v in os.environ.items() if k != ENV}
        env.update(env_over)
        proc = _run(prefix + ["-c", script], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=60)
        check(proc.returncode == expect_rc,
              f"{ENV}={env_over.get(ENV, '<unset>')!r}: 종료코드 {proc.returncode} (기대 {expect_rc})")
        if expect_rc == 0:
            check(proc.stdout.strip() == expect_out,
                  f"{ENV}={env_over.get(ENV, '<unset>')!r}: 출력 {proc.stdout.strip()!r} (기대 {expect_out!r})")


def test_manifests_and_values_are_explicit_off_by_default():
    """스크립트가 렌더하지 않는 정적 매니페스트/values 는 리터럴 OFF 여야 한다."""
    static_targets = [
        "exporters/postgresql/deployment.yaml",                             # Production 수동 참고
        "helm-charts/postgres-exporter/values.yaml",                         # Workshop Helm 기본값
        "auto-discovery/exporter-templates/postgresql-exporter-template.yaml",  # Workshop 참고 템플릿
    ]
    seen = 0
    for rel in static_targets:
        text = read(rel)
        if text is None:
            continue
        seen += 1
        if "stat_wal_receiver" not in text:
            continue
        check(f'"{OFF}"' in text, f"{rel}: 기본값이 명시 OFF({OFF}) 가 아니다")
        check(f'- "{ON}"' not in text, f"{rel}: 정적 파일에 ON 이 기본으로 들어가 있다")
        # 스크립트 렌더가 없는 파일에 미지원 플레이스홀더를 넣으면 빈 인자로 깨진다
        check("${PG_WAL_RECEIVER_FLAG}" not in text,
              f"{rel}: 치환해 줄 스크립트가 없는데 ${{PG_WAL_RECEIVER_FLAG}} 플레이스홀더가 있다")
    check(seen > 0, "정적 매니페스트/values 대상을 하나도 찾지 못했다")


def test_rendered_templates_declare_their_placeholder():
    """discovery.sh 가 envsubst 하는 템플릿은 PG_WAL_RECEIVER_FLAG 가 치환 목록에 있어야 한다."""
    tmpl = read("auto-discovery/templates/postgresql-exporter-template.yaml")
    disc = read("auto-discovery/discovery.sh")
    if tmpl is None or disc is None:
        return
    if "${PG_WAL_RECEIVER_FLAG}" in tmpl:
        check("export PG_WAL_RECEIVER_FLAG=" in disc,
              "discovery.sh 가 PG_WAL_RECEIVER_FLAG 를 export 하지 않는다(빈 인자로 렌더됨)")
        m = re.search(r"local _vars='([^']+)'", disc)
        check(m is not None and "${PG_WAL_RECEIVER_FLAG}" in m.group(1),
              "discovery.sh envsubst 변수 허용목록에 ${PG_WAL_RECEIVER_FLAG} 가 없다")


def test_helm_sets_every_extra_arg_index_explicitly():
    """Workshop Helm: --set 은 리스트를 병합하지 않고 교체하므로 extraArgs 전체 인덱스를 명시해야 한다.

    extraArgs[1] 만 넘기면 -f values 의 extraArgs[0](--extend.query-path)이 사라지거나
    null 인덱스가 될 수 있다(커스텀 쿼리 전부 유실). 따라서 values.yaml 의 extraArgs 항목 수와
    deploy-all.sh 가 --set 으로 명시하는 인덱스 집합이 일치해야 한다.
    """
    deploy = read("deploy-all.sh")
    values = read("helm-charts/postgres-exporter/values.yaml")
    if deploy is None or values is None:
        return
    if "stat_wal_receiver" not in deploy:
        return
    check(re.search(r'--set-string\s+"extraArgs\[1\]=\$\{PG_WAL_RECEIVER_FLAG\}"', deploy) is not None,
          "deploy-all.sh: extraArgs[1] 를 --set-string 으로 설정하지 않는다")
    check(re.search(r'--set-string\s+"extraArgs\[0\]=--extend\.query-path=', deploy) is not None,
          "deploy-all.sh: extraArgs[0](--extend.query-path)를 명시 지정하지 않는다 "
          "(--set 은 리스트를 교체하므로 [1] 만 넘기면 [0] 이 유실될 수 있다)")
    set_idx = {int(i) for i in re.findall(r"--set(?:-string)?\s+\"extraArgs\[(\d+)\]=", deploy)}
    check(set_idx == set(range(len(set_idx))),
          f"deploy-all.sh: extraArgs 인덱스가 연속적이지 않다({sorted(set_idx)}) — null 인덱스 위험")
    args = re.search(r"^extraArgs:\n((?:\s+[-#].*\n)+)", values, re.M)
    check(args is not None, "values.yaml: extraArgs 블록을 찾지 못했다")
    if args:
        items = [l for l in args.group(1).splitlines() if l.strip().startswith("-")]
        check(len(items) >= 2 and "--extend.query-path" in items[0] and OFF in items[1],
              "values.yaml: extraArgs 순서가 [0]=--extend.query-path, [1]=명시 OFF 가 아니다")
        check(len(items) == len(set_idx),
              f"values.yaml extraArgs 항목 {len(items)}개 vs deploy-all.sh --set 인덱스 {len(set_idx)}개 "
              "— 개수가 다르면 helm 리스트 교체로 일부 인자가 유실된다")


def _enclosing_case_labels(text, needle):
    """needle 이 들어있는 줄을 둘러싼 case 분기 라벨들을 안쪽→바깥쪽 순으로 돌려준다.

    "가장 가까운 라벨"만 보면 다른 case 문의 라벨을 집어 통과해 버리므로,
    case/esac 중첩을 세어 실제로 감싸고 있는 분기만 모은다.
    """
    target = next(i for i, line in enumerate(text.splitlines()) if needle in line)
    stack = []            # [현재 분기 라벨] — case 깊이별
    for line in text.splitlines()[:target]:
        body = line.split("#", 1)[0].rstrip()
        if re.search(r"\bcase\s+.*\s+in\s*$", body):
            stack.append("")
        elif re.match(r"^\s*esac\b", body):
            if stack:
                stack.pop()
        elif stack:
            label = re.match(r"^\s*([\w|.*\-\$\{\}\"]+)\)", body)
            if label:
                stack[-1] = label.group(1)
    return list(reversed([s for s in stack if s]))


def test_pg_validation_scoped_to_postgres_engine():
    """엔진 공통 배포 경로에서는 PG 전용 변수 검증이 PostgreSQL 분기 안에만 있어야 한다.

    여러 엔진을 한 함수로 배포하는 자동 탐색 경로에서 PG 전용 환경변수의 오타 때문에
    MySQL/SQLServer/Redis 대상 배포까지 중단되면 안 된다. 또한 템플릿이 빈 인자로
    렌더되지 않도록 기본 OFF 리터럴은 분기 밖에서 무조건 지정되어야 한다.
    """
    for rel in ("auto-discovery/discovery.sh", "scripts/db-discovery.sh"):
        text = read(rel)
        if text is None or ENV not in text:
            continue
        enclosing = _enclosing_case_labels(text, f"${{{ENV}:-false}}")
        check(any("postgres" in label for label in enclosing),
              f"{rel}: {ENV} 검증이 PostgreSQL 엔진 분기 밖에 있다 "
              f"(둘러싼 case 분기 {enclosing!r}) — 다른 엔진 배포까지 실패시킬 수 있음")
    disc = read("auto-discovery/discovery.sh")
    tmpl = read("auto-discovery/templates/postgresql-exporter-template.yaml")
    if disc and tmpl and "${PG_WAL_RECEIVER_FLAG}" in tmpl:
        default = re.search(r"^\s*export PG_WAL_RECEIVER_FLAG=\"" + re.escape(OFF) + r"\"", disc, re.M)
        check(default is not None,
              "discovery.sh: 엔진 분기 밖에서 기본 OFF 리터럴을 export 하지 않는다 "
              "(비-PG 엔진에서 템플릿이 빈 인자로 렌더될 위험)")


def sq(value):
    """셸 단일 인용 — 추출한 코드 조각에 스텁 값을 안전하게 주입한다."""
    return "'" + value.replace("'", "'\\''") + "'"


def _workshop_pg_render(enable, grade):
    """scripts/db-discovery.sh 의 실제 PG 분기 + 실제 heredoc 을 그대로 실행해 YAML 을 얻는다.

    kubectl/aws 는 호출하지 않는다(heredoc 을 cat 으로만 전개). 클라우드 접속 없음.
    """
    text = read("scripts/db-discovery.sh")
    if text is None:
        return None
    # 같은 case 패턴이 이미지 선택용으로도 쓰이므로, PG_ARGS_BLOCK 을 만드는 분기를 집어낸다.
    # 실제 engine 별 env 생성 함수도 그대로 실행해 autoDiscover/exclude 연결까지 검증한다.
    envfn_m = re.search(r"\ngenerate_env_vars\(\) \{\n.*?\n\}\n", text, re.S)
    if not envfn_m:
        return "MISSING"
    envfn = envfn_m.group(0)
    anchor = text.find("PG_ARGS_BLOCK=$(cat")
    start = text.rfind("        aurora-postgresql|postgres|postgresql)", 0, anchor) if anchor > 0 else -1
    end = text.find("\n            ;;\n", anchor) if anchor > 0 else -1
    pg_branch = (start, end)
    if anchor < 0 or start < 0 or end < 0:
        pg_branch = None
    body = re.search(
        r"    # Deployment 매니페스트 생성 및 적용\n    cat <<EOF \| kubectl apply -f -\n(.*?)\nEOF\n",
        text, re.S)
    if not pg_branch or not body:
        return "MISSING"
    script = (
        "set -u\n"
        "log_error(){ echo \"$*\" >&2; }\nlog_warn(){ echo \"$*\" >&2; }\n"
        "exporter_name=pg-exp; NAMESPACE=observability; app_label=postgresql-exporter\n"
        "AWS_ACCOUNT_ID=123456789012; AWS_REGION=ap-northeast-2\n"
        "instance_id=db1; role=writer; engine=postgres; cluster_id=cl1\n"
        "exporter_image=img; exporter_port=9187; endpoint=h.example; port=5432; SECRET_NAME=sec\n"
        f"WORKSHOP_GRADE={sq(grade)}\n"
        + (f"PG_ENABLE_WAL_RECEIVER={sq(enable)}\n" if enable is not None else "")
        + 'MYSQL_ARGS_BLOCK=""; MYSQL_VOLMOUNT_BLOCK=""; MYSQL_VOLUME_BLOCK=""\n'
          'SQLEXP_SIDECAR_BLOCK=""; SQLEXP_VOLUME_BLOCK=""; SQLEXP_SVC_BLOCK=""\n'
          'LIVENESS_PROBE_BLOCK="          livenessProbe:\n'
          '            httpGet:\n              path: /metrics\n              port: 9187"\n'
        + envfn + "\n"
        +
          "render(){\n  case \"$engine\" in\n"
        + text[start:end + len("\n            ;;\n")]
        + "  esac\n  cat <<EOF\n" + body.group(1) + "\nEOF\n}\nrender\n")
    return run_sh(script)


def test_workshop_discovery_pg_render_offline():
    """Workshop 자동 탐색 PG 매니페스트를 실제로 렌더해 커스텀 쿼리 연결과 토글을 검증한다."""
    if read("scripts/db-discovery.sh") is None:
        return
    prefix = shell_prefix()
    if not prefix:
        print("SKIP: 셸이 없어 Workshop PG 렌더 검증을 건너뜀")
        return
    expectations = [(None, "gold", OFF, "gold"), ("false", "silver", OFF, "silver"),
                    ("true", "bronze", ON, "bronze"), ("false", "none", OFF, "none")]
    for enable, grade, flag, cm_grade in expectations:
        proc = _workshop_pg_render(enable, grade)
        if proc == "MISSING":
            check(False, "db-discovery.sh: PG 분기 또는 Deployment heredoc 을 찾지 못했다")
            return
        label = f"PG_ENABLE_WAL_RECEIVER={enable!r} WORKSHOP_GRADE={grade!r}"
        if proc.returncode != 0:
            check(False, f"{label}: 렌더 실패 {proc.stderr.strip()[:160]}")
            continue
        docs = list(yaml.safe_load_all(proc.stdout))
        container = docs[0]["spec"]["template"]["spec"]["containers"][0]
        check(container.get("args") == ["--extend.query-path=/etc/postgres-exporter/queries.yaml", flag],
              f"{label}: args={container.get('args')!r}")
        mounts = container.get("volumeMounts") or []
        check([m["mountPath"] for m in mounts] == ["/etc/postgres-exporter"],
              f"{label}: 커스텀 쿼리 volumeMount 가 없다 (args 만 있으면 쿼리 파일이 없어 전부 실패)")
        volumes = docs[0]["spec"]["template"]["spec"].get("volumes") or []
        check(len(volumes) == 1
              and volumes[0]["configMap"]["name"] == f"postgresql-custom-queries-{cm_grade}"
              and volumes[0]["configMap"].get("optional") is True,
              f"{label}: volumes={volumes!r} (기대 ConfigMap postgresql-custom-queries-{cm_grade}, optional)")

        env = {e["name"]: e.get("value") for e in container.get("env") or []}
        check(env.get("PG_EXPORTER_AUTO_DISCOVER_DATABASES") == "true",
              f"{label}: PG_EXPORTER_AUTO_DISCOVER_DATABASES 가 없다 "
              "(DATA_SOURCE_URI 가 /postgres 고정이라 업무 DB 지표가 수집되지 않는다)")
        check(env.get("PG_EXPORTER_EXCLUDE_DATABASES") == "rdsadmin,template0,template1",
              f"{label}: PG_EXPORTER_EXCLUDE_DATABASES={env.get('PG_EXPORTER_EXCLUDE_DATABASES')!r}")

    # 잘못된 값은 렌더 자체가 거부되어야 한다(매니페스트 생성 금지)
    bad = _workshop_pg_render("yes", "gold")
    check(bad.returncode != 0, "PG_ENABLE_WAL_RECEIVER=yes 인데 PG 매니페스트가 렌더됐다")
    # 알 수 없는 등급은 조용히 gold 로 승격하지 않고 실패해야 한다(수집 범위 무단 확대 금지)
    bad_grade = _workshop_pg_render("false", "bogus")
    check(bad_grade.returncode != 0,
          "WORKSHOP_GRADE=bogus 인데 PG 매니페스트가 렌더됐다(등급 fail-closed 아님)")
    check("postgresql-custom-queries-gold" not in (bad_grade.stdout or ""),
          "알 수 없는 등급이 gold ConfigMap 으로 승격됐다")

    # MySQL 경로 회귀: PG 블록이 비어도 유효 YAML 이며 PG 전용 마운트가 끼어들지 않는다
    text = read("scripts/db-discovery.sh")
    body = re.search(r"    # Deployment 매니페스트 생성 및 적용\n    cat <<EOF \| kubectl apply -f -\n(.*?)\nEOF\n", text, re.S)
    script = (
        "set -u\nexporter_name=my-exp; NAMESPACE=observability; app_label=mysql-exporter\n"
        "AWS_ACCOUNT_ID=123456789012; AWS_REGION=ap-northeast-2\n"
        "instance_id=db2; role=writer; engine=mysql; cluster_id=cl2\n"
        "exporter_image=img; exporter_port=9104; endpoint=h; port=3306; SECRET_NAME=sec\n"
        'MYSQL_ARGS_BLOCK="          args:\n            - \\"--config.my-cnf=/etc/mysql/.my.cnf\\""\n'
        'MYSQL_VOLMOUNT_BLOCK=""; MYSQL_VOLUME_BLOCK=""\n'
        'PG_ARGS_BLOCK=""; PG_VOLMOUNT_BLOCK=""; PG_VOLUME_BLOCK=""\n'
        'SQLEXP_SIDECAR_BLOCK=""; SQLEXP_VOLUME_BLOCK=""; SQLEXP_SVC_BLOCK=""\n'
        'LIVENESS_PROBE_BLOCK="          livenessProbe:\n            httpGet:\n'
        '              path: /metrics\n              port: 9104"\n'
        'generate_env_vars(){ printf "%s" ""; }\n'
        "cat <<EOF\n" + body.group(1) + "\nEOF\n")
    proc = run_sh(script)
    check(proc.returncode == 0, f"MySQL 경로 렌더 실패: {proc.stderr.strip()[:160]}")
    if proc.returncode == 0:
        docs = list(yaml.safe_load_all(proc.stdout))
        c = docs[0]["spec"]["template"]["spec"]["containers"][0]
        check(c.get("args") == ["--config.my-cnf=/etc/mysql/.my.cnf"],
              f"MySQL args 가 변경됐다: {c.get('args')!r}")
        check(c.get("volumeMounts") is None and docs[0]["spec"]["template"]["spec"].get("volumes") is None,
              "MySQL 경로에 PG 전용 마운트가 섞였다")


def test_production_deploy_pg_render_offline():
    """Production deploy.sh 의 PG heredoc 을 실제 validator 와 함께 렌더해 검증한다."""
    text = read("deploy.sh")
    if text is None:
        return
    prefix = shell_prefix()
    if not prefix:
        print("SKIP: 셸이 없어 Production PG 렌더 검증을 건너뜀")
        return
    fn = re.search(r"(pg_wal_receiver_flag\(\) \{.*?\n\}\n)", text, re.S)
    seg = text[text.index("deploy_postgresql_exporters() {"):]
    body = re.search(r'        cat <<EOF \| kubectl apply -n "\$NAMESPACE" -f -\n(.*?)\nEOF\n', seg, re.S)
    check(fn is not None and body is not None, "deploy.sh: PG validator 또는 heredoc 을 찾지 못했다")
    if not fn or not body:
        return
    for enable, flag in [(None, OFF), ("false", OFF), ("true", ON)]:
        script = (
            "set -u\nlog_error(){ echo \"$*\" >&2; }\n"
            + (f"PG_ENABLE_WAL_RECEIVER={sq(enable)}\n" if enable is not None else "")
            + fn.group(1)
            + "name=db1; grade=gold; EXPORTER_REPLICAS=2; secret_name=sec\n"
              "AWS_ACCOUNT_ID=123456789012; AWS_REGION=ap-northeast-2\n"
              "endpoint=h.example; port=5432; username=u\n"
              "pg_walrcv_flag=$(pg_wal_receiver_flag) || exit 1\n"
              "cat <<EOF\n" + body.group(1) + "\nEOF\n")
        proc = run_sh(script)
        label = f"PG_ENABLE_WAL_RECEIVER={enable!r}"
        check(proc.returncode == 0, f"{label}: 렌더 실패 {proc.stderr.strip()[:160]}")
        if proc.returncode:
            continue
        docs = list(yaml.safe_load_all(proc.stdout))
        c = docs[0]["spec"]["template"]["spec"]["containers"][0]
        check(c["args"] == ["--extend.query-path=/etc/postgres-exporter/queries.yaml",
                            "--no-collector.stat_bgwriter", "--no-collector.wal",
                            "--no-collector.replication", flag],
              f"{label}: args={c['args']!r}")
        vol = docs[0]["spec"]["template"]["spec"]["volumes"][0]["configMap"]["name"]
        check(vol == "postgresql-custom-queries-gold", f"{label}: volume ConfigMap={vol}")
    bad = run_sh("set -u\nlog_error(){ echo \"$*\" >&2; }\nPG_ENABLE_WAL_RECEIVER=yes\n"
                 + fn.group(1) + "pg_wal_receiver_flag\n")
    check(bad.returncode != 0, "deploy.sh validator 가 잘못된 값을 통과시켰다")


def test_no_duplicate_custom_query_for_wal_receiver():
    """E+ 내장 컬렉터와 같은 지표를 커스텀 쿼리로 중복 구현하지 않는다."""
    cm = os.path.join(ROOT, "custom-metrics")
    if not os.path.isdir(cm):
        return
    for base, _dirs, files in os.walk(cm):
        for fn in files:
            if not fn.endswith((".yaml", ".yml")):
                continue
            path = os.path.join(base, fn)
            with open(path, encoding="utf-8") as fh:
                body = fh.read()
            for line in body.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                check("pg_stat_wal_receiver" not in stripped,
                      f"{os.path.relpath(path, ROOT)}: pg_stat_wal_receiver 를 커스텀 쿼리로 중복 구현 "
                      f"(E+ stat_wal_receiver 컬렉터 사용할 것)")


def test_slot_name_limitation_documented():
    """v0.16 컬렉터가 slot_name NULL 행을 버리는 제약이 소스 주석에 남아 있어야 한다."""
    hits = 0
    for rel, text in toggle_sources():
        if "stat_wal_receiver" in text and "slot_name" in text:
            hits += 1
    check(hits > 0, "slot_name NULL 행 누락 제약 주석이 어떤 배포 스크립트에도 없다")


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if failures:
        print("FAIL (%d)" % len(failures))
        for f in failures:
            print("  - " + f)
        return 1
    print("PASS: stat_wal_receiver E+ 옵션 배선 정적 검증 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
