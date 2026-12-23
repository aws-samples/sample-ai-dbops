#!/usr/bin/env python3
"""모니터링 DB 계정 만들기 → 암호를 Secrets Manager에 평문으로 저장 (콘솔 작업으로 실행).

  ADMIN_PASSWORD=… MONITOR_PASSWORD=… mkuser.py <engine> <host> <port> <admin_user> <monitor_user> <secret_name> <region>

- 계정은 scripts/create-monitoring-user.sh가 만든다(엔진별 최소 권한 SQL). 이 호스트에서 DB 포트로 접속할 수 있어야 한다
- 암호는 환경 변수로만 받는다. 저장 형식은 deploy.sh가 읽는 평문(SecretString 전체가 암호)
- 이미 같은 이름의 비밀이 있으면 값을 바꾸지 않고 멈춘다(다른 용도의 비밀을 덮어쓰지 않음)
  — SQL Server 만 예외: 계정과 비밀은 그대로 두고, 그 모니터링 로그인을 지금 있는 모든 사용자 데이터베이스에 다시 등록한다
    (create-monitoring-user.sh --databases-only). RDS 에서는 계정을 만든 뒤에 생긴 데이터베이스에 로그인이 자동으로
    등록되지 않아, 같은 값으로 이 작업을 다시 실행하는 것이 그 데이터베이스의 지표를 받는 방법이다
- 계정을 만든 뒤 새 암호로 실제 로그인해 본다. 실패하면(이미 있던 계정이라 암호가 안 바뀐 경우 등) 비밀을 저장하지 않고 멈춘다
  — create-monitoring-user.sh는 'IF NOT EXISTS'라 기존 계정의 암호를 바꾸지 않기 때문
- 마지막 줄에 SECRET_ARN=<arn> 을 찍는다(설치 마법사의 '암호 비밀' 목록에서 고른다)
- DISCOVERY_SECRET_NAME 환경 변수가 있으면 자동 디스커버리가 읽는 비밀(JSON username · password)도 그 이름으로 만든다.
  자동 디스커버리는 /db-monitoring/<DB 식별자>/credentials 만 읽으므로, 없으면 여기서 계정을 만든 DB 를 찾고도 수집하지 못한다
"""
import json
import os
import socket
import subprocess
import sys

import boto3
from botocore.exceptions import ClientError

ENGINES = {"aurora-mysql": "mysql", "aurora-postgresql": "postgresql", "sqlserver": "sqlserver", "redis": "redis"}
# create-monitoring-user.sh 끝의 "Secrets Manager에 저장하세요" 안내를 끄는 환경 변수 (저장은 이 프로그램이 한다)
_CALLER_STORES_ENV = "DBMON_CALLER_STORES_SECRET"
OWNER_TAG = {"Key": "ManagedBy", "Value": "db-monitoring-platform"}      # 이 플랫폼이 만든 비밀


def login_ok(engine, host, port, user):
    """새 모니터링 계정 암호로 접속해 SELECT 1. 암호는 환경 변수로만 넘긴다(인자에 넣지 않음)."""
    env = dict(os.environ)
    if engine == "aurora-mysql":
        env["MYSQL_PWD"] = env["MONITOR_PASSWORD"]
        r = subprocess.run(["dbops-mysql", "-h", host, "-P", str(port), "-u", user, "--connect-timeout=10", "-e", "SELECT 1"],
                           env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    elif engine == "aurora-postgresql":
        env["PGPASSWORD"] = env["MONITOR_PASSWORD"]
        env["PGCONNECT_TIMEOUT"] = "10"
        r = subprocess.run(["psql", "-h", host, "-p", str(port), "-U", user, "-d", "postgres", "-tAc", "SELECT 1"],
                           env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    elif engine == "sqlserver":
        env["SQLCMDPASSWORD"] = env["MONITOR_PASSWORD"]
        r = subprocess.run(["sqlcmd", "-S", f"{host},{port}", "-U", user, "-C", "-l", "10", "-Q", "SELECT 1"],
                           env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    else:
        return True
    return r.returncode == 0


def store_discovery_secret(sm, name, monitor_user, password, engine, host):
    """자동 디스커버리가 읽는 비밀 (JSON username · password). 실패해도 계정과 위의 비밀은 이미 만들어졌으므로 알리기만 한다.

    이미 있는 비밀은 이 플랫폼이 만든 것(태그 ManagedBy=db-monitoring-platform)일 때만 새 암호로 바꾼다.
    """
    value = json.dumps({"username": monitor_user, "password": password})
    try:
        sm.create_secret(Name=name, SecretString=value, Tags=[OWNER_TAG],
                         Description=f"db-monitoring {engine} monitor user {monitor_user}@{host} (auto-discovery)")
        print(f"자동 디스커버리용 비밀도 저장했습니다: {name}", flush=True)
        print("자동 디스커버리를 켜 두었다면 다음 발견 실행(기본 5분 주기)에서 이 DB의 수집이 시작됩니다. "
              "기다리지 않으려면 애드온 설치의 '지금 발견 실행'을 누르세요.", flush=True)
        return
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code")
        if code != "ResourceExistsException":
            print(f"경고: 자동 디스커버리용 비밀 {name} 을 저장하지 못했습니다 ({code}). 자동 디스커버리로 수집하려면 이 이름으로 "
                  'JSON {"username", "password"} 비밀을 직접 만드세요.', flush=True)
            return
    try:
        tags = sm.describe_secret(SecretId=name).get("Tags") or []
        if OWNER_TAG in tags:
            sm.put_secret_value(SecretId=name, SecretString=value)
            print(f"자동 디스커버리용 비밀을 새 암호로 바꿨습니다: {name}", flush=True)
        else:
            print(f"자동 디스커버리용 비밀 {name} 이 이미 있고 이 콘솔이 만든 것이 아니어서 그대로 두었습니다. "
                  f"그 비밀의 계정이 {monitor_user} 가 아니면 자동 디스커버리는 그 계정으로 수집합니다.", flush=True)
    except ClientError as e:
        print(f"경고: 자동 디스커버리용 비밀 {name} 을 확인하지 못했습니다 ({e.response.get('Error', {}).get('Code')}).", flush=True)


def main(argv):
    engine, host, port, admin_user, monitor_user, secret_name, region = argv
    if engine not in ENGINES:
        sys.exit(f"지원하지 않는 엔진: {engine} (Oracle은 계정을 직접 만드세요)")
    if not os.environ.get("ADMIN_PASSWORD") or not os.environ.get("MONITOR_PASSWORD"):
        sys.exit("ADMIN_PASSWORD, MONITOR_PASSWORD 환경 변수가 필요합니다")
    sm = boto3.Session(region_name=region).client("secretsmanager")
    existing = None
    try:
        existing = sm.describe_secret(SecretId=secret_name)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
    if existing and engine != "sqlserver":
        sys.exit(f"비밀 {secret_name}이 이미 있습니다 — 덮어쓰지 않습니다. 다른 이름을 쓰거나 기존 비밀을 고르세요")
    try:
        socket.create_connection((host, int(port)), timeout=8).close()
    except OSError as error:
        sys.exit(f"이 호스트에서 {host}:{port} 에 연결할 수 없습니다 ({error}). 계정을 만들지 않았습니다.\n"
                 "확인할 것: (1) DB 보안 그룹이 이 호스트의 보안 그룹(또는 서브넷)을 DB 포트로 허용하는지 "
                 "(2) DB가 다른 VPC에 있으면 이 호스트 보안 그룹의 아웃바운드가 그 VPC 대역의 DB 포트를 허용하는지 "
                 "— 통합 콘솔 호스트의 기본 아웃바운드는 자기 VPC와 443뿐입니다 "
                 "(3) 두 VPC 사이의 피어링·경로가 있는지.")
    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    script = os.path.join(repo, "scripts", "create-monitoring-user.sh")
    # 셸을 거치지 않는 인자 목록. 값은 server.act_monitoring_user 가 형식을 검사해 넘긴다(host · 계정 이름 · 포트)
    script_args = [ENGINES[engine], "-h", host, "-P", str(port), "-u", admin_user, "-m", monitor_user]
    if existing:
        # SQL Server 이고 비밀이 이미 있다: 전에 이 화면으로 만든 계정이다. 로그인 · 암호 · 비밀은 건드리지 않는다
        print(f"비밀 {secret_name}이 이미 있습니다 — 계정과 비밀은 그대로 두고, 모니터링 로그인 {monitor_user} 을(를) "
              "지금 있는 모든 사용자 데이터베이스에 다시 등록합니다 (계정을 만든 뒤에 생긴 데이터베이스의 지표를 받기 위한 작업).", flush=True)
        script_args.append("--databases-only")
        print("$ " + " ".join(["bash", script, *script_args]), flush=True)
        r = subprocess.run(["bash", script, *script_args], env={**os.environ, _CALLER_STORES_ENV: "1"}, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            sys.exit(f"데이터베이스 등록 실패 (exit {r.returncode}). 로그인 {monitor_user} 이(가) 이 서버에 없다면 "
                     "이 비밀은 다른 계정의 것입니다: 다른 Secrets Manager 이름으로 계정을 새로 만드세요")
        print("등록한 데이터베이스의 지표는 수집기의 다음 수집부터 나옵니다 (다시 배포하지 않아도 됩니다).", flush=True)
        print(f"SECRET_ARN={existing['ARN']}", flush=True)
        return
    print("$ " + " ".join(["bash", script, *script_args]), flush=True)
    # 스크립트 끝의 "비밀번호를 Secrets Manager에 저장하세요" 안내는 끈다 — 저장은 아래에서 이 프로그램이 한다
    r = subprocess.run(["bash", script, *script_args], env={**os.environ, _CALLER_STORES_ENV: "1"}, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        sys.exit(f"모니터링 계정 생성 실패 (exit {r.returncode})")
    if not login_ok(engine, host, port, monitor_user):
        sys.exit(f"새 암호로 {monitor_user} 로그인에 실패했습니다 — 이미 있던 계정일 수 있습니다(암호는 바뀌지 않음). "
                 "다른 모니터링 계정 이름을 쓰거나, 그 계정의 암호를 직접 바꾼 뒤 비밀을 직접 만드세요. 비밀은 저장하지 않았습니다")
    print("새 암호로 로그인 확인", flush=True)
    arn = sm.create_secret(Name=secret_name, SecretString=os.environ["MONITOR_PASSWORD"],
                           Description=f"db-monitoring {engine} monitor user {monitor_user}@{host}",
                           Tags=[OWNER_TAG])["ARN"]
    print(f"Secrets Manager에 저장했습니다: {secret_name}", flush=True)
    if os.environ.get("DISCOVERY_SECRET_NAME"):
        store_discovery_secret(sm, os.environ["DISCOVERY_SECRET_NAME"], monitor_user, os.environ["MONITOR_PASSWORD"], engine, host)
    print(f"다음 단계(자동 디스커버리를 쓰지 않을 때): 기본 배포 마법사의 '모니터링할 DB' 단계에서 이 DB를 고르고, "
          f"모니터링 계정에 {monitor_user}, 암호 비밀에 {secret_name} 을 지정합니다.", flush=True)
    print(f"SECRET_ARN={arn}", flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 8:
        sys.exit(__doc__)
    main(sys.argv[1:])
