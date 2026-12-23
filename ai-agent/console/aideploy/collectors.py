"""클러스터에 붙어 있는 수집기 읽기 (aideploy): 자동 발견(auto-discovery)이 만든 DB 수집기 → AI 조사 대상의 재료.

설치 설정(config.yaml)에 등록한 DB 는 targets.read_installation 이 읽는다. 자동 발견은 설정에 DB 를 적지 않고
클러스터에 수집기(Deployment)를 직접 만든다. 그 수집기의 라벨이 "지금 모니터링하는 DB" 의 사실이다:

    managed-by=auto-discovery, component=database-exporter, db-instance=<식별자>, db-engine=<엔진>,
    account-id=<계정>, region=<리전>, monitoring-grade=<등급>          (installer/auto-discovery/templates/*.yaml)

여기서는 읽기 전용 kubectl 을 한 번 부른다 (get deployments). 클러스터를 바꾸는 호출은 없다. kubeconfig 는 설치 콘솔과
같은 방법(aws eks update-kubeconfig)으로 이 모듈 전용 임시 폴더에 만든다.
출력 · 예외 문장은 돌려주지 않는다 (종류만).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

NAMESPACE = "db-monitoring"
SELECTOR = "managed-by=auto-discovery,component=database-exporter"
# 시크릿 값이 아니라 시크릿 "이름" 규칙이다 (식별자 자리 표시자를 포함하는 경로 형식).
_DEFAULT_CREDENTIALS_NAME_RULE = "/db-monitoring/{identifier}/credentials"
DEFAULT_SECRET_PATTERN = _DEFAULT_CREDENTIALS_NAME_RULE
MAX_ROWS = 500

_CLUSTER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", re.ASCII)
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
_ACCOUNT_RE = re.compile(r"\d{12}", re.ASCII)
_REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-\d", re.ASCII)
_ENGINE_RE = re.compile(r"[a-z][a-z0-9-]{0,39}", re.ASCII)
_PATTERN_RE = re.compile(r"[A-Za-z0-9/_+=.@-]*\{identifier\}[A-Za-z0-9/_+=.@-]*", re.ASCII)


def _result(status: str, reason: str | None = None, rows=()) -> dict:
    return {"status": status, "reason": reason, "rows": list(rows)}


def parse(doc) -> list[dict]:
    """`kubectl get deployments -o json` 의 결과 → [{"identifier", "engine", "account_id", "region", "grade"}].

    라벨이 맞지 않는 것, 복제본을 0 으로 내려 둔 것(수집하지 않는다)은 버린다. 같은 DB 의 수집기가 여럿이면 하나로 본다.
    """
    rows, seen = [], set()
    for item in (doc.get("items") if isinstance(doc, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        labels = (item.get("metadata") or {}).get("labels") or {}
        if not isinstance(labels, dict) or labels.get("managed-by") != "auto-discovery":
            continue
        identifier, engine = labels.get("db-instance"), labels.get("db-engine") or labels.get("exporter-type")
        if not isinstance(identifier, str) or not _ID_RE.fullmatch(identifier) or \
                not isinstance(engine, str) or not _ENGINE_RE.fullmatch(engine):
            continue
        if (item.get("spec") or {}).get("replicas") == 0:
            continue
        account, region = labels.get("account-id"), labels.get("region")
        row = {"identifier": identifier, "engine": engine,
               "account_id": account if isinstance(account, str) and _ACCOUNT_RE.fullmatch(account) else None,
               "region": region if isinstance(region, str) and _REGION_RE.fullmatch(region) else None,
               "grade": labels.get("monitoring-grade") if labels.get("monitoring-grade") in ("gold", "silver", "bronze") else None}
        key = (row["identifier"], row["account_id"], row["region"])
        if key not in seen:
            seen.add(key)
            rows.append(row)
        if len(rows) >= MAX_ROWS:
            break
    return sorted(rows, key=lambda row: (row["identifier"], row["account_id"] or "", row["region"] or ""))


KUBECONFIG_MAX_AGE = 600            # 초. 같은 이름으로 다시 만든 클러스터는 주소 · CA 가 바뀐다 (설치 콘솔의 kube.py 와 같은 규칙)


def _kubeconfig(cluster: str, region: str, run, timeout: int, *, folder: Path | None = None, now=time.time) -> Path | None:
    """이 모듈 전용 kubeconfig (이 사용자만 읽는 임시 폴더). 없거나 10분이 지났으면 다시 만든다.

    설치 콘솔의 파일(<설치 기록>/kube/<리전>--<클러스터>)을 같이 쓰지 않는다: 그 파일은 설치 콘솔이 자기 주기로 다시 쓰고,
    읽는 중에 바뀔 수 있다. 내용은 접속 주소와 CA 뿐이고 토큰은 kubectl 이 그때그때 받는다.
    """
    folder = folder or Path(tempfile.gettempdir()) / f"dbops-ai-kube-{os.getuid()}"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{region}--{cluster}"
    if not path.is_file() or now() - path.stat().st_mtime > KUBECONFIG_MAX_AGE:
        made = run(["aws", "eks", "update-kubeconfig", "--name", cluster, "--region", region, "--kubeconfig", str(path),
                    "--alias", cluster], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if made.returncode != 0 or not path.is_file():
            return None
        os.chmod(path, 0o600)
        os.utime(path, None)
    return path


def read(cluster: str | None, installer_data: str | None, region: str, *, run=subprocess.run, timeout: int = 25,
         kube_dir: Path | None = None) -> dict:
    """이 콘솔이 설치한 모니터링 클러스터의 자동 발견 수집기. 예외를 내지 않는다.

    → {"status": "ok" | "absent" | "unreadable", "reason", "rows"}.
      absent: 이 콘솔이 설치한 클러스터가 없다 (자동 발견도 없다). unreadable: 클러스터에 물어보지 못했다.
    """
    if not cluster or not installer_data or not _CLUSTER_RE.fullmatch(cluster):
        return _result("absent", "이 콘솔이 설치한 모니터링 클러스터가 없습니다.")
    try:
        config = _kubeconfig(cluster, region, run, timeout, folder=kube_dir)
        if config is None:
            return _result("unreadable", "모니터링 클러스터의 접속 설정을 만들지 못했습니다.")
        done = run(["kubectl", "--kubeconfig", str(config), "--request-timeout", "15s", "-n", NAMESPACE, "get", "deployments",
                    "-l", SELECTOR, "-o", "json"], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if done.returncode != 0:
            return _result("unreadable", f"모니터링 클러스터에서 수집기 목록을 읽지 못했습니다 (kubectl 종료 코드 {done.returncode}).")
        return _result("ok", None, parse(json.loads(done.stdout)))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _result("unreadable", f"모니터링 클러스터에서 수집기 목록을 읽지 못했습니다 ({type(error).__name__}).")


def secret_names(row: dict, cluster_of: dict, pattern: str | None = None) -> list[str]:
    """이 수집기의 모니터링 계정 시크릿 이름 후보 (자동 발견과 같은 순서: 인스턴스 것 먼저, 없으면 클러스터 것).

    cluster_of: 인스턴스 식별자 → 그 인스턴스가 속한 클러스터 식별자.
    """
    pattern = pattern if isinstance(pattern, str) and _PATTERN_RE.fullmatch(pattern) else DEFAULT_SECRET_PATTERN
    names = [pattern.replace("{identifier}", row["identifier"])]
    owner = cluster_of.get(row["identifier"])
    if owner and owner != row["identifier"]:
        names.append(pattern.replace("{identifier}", owner))
    return names
