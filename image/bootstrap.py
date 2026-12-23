#!/usr/bin/env python3
"""컨테이너 기동 준비(이미지 안에서만 실행). 외부 호출 없음.

세 가지 일만 한다:
  sync-repo    이미지의 불변 소스 사본을 상태 볼륨의 repo 로 해시 기반 동기화
  sync-config  ConfigMap 의 diagnosis.json 을 상태 볼륨에 반영(no-clobber)
  init-admin   관리자 계정이 없을 때만 init-user 실행(SQLite 직접 조회로 판정)

동기화 규칙(덮어쓰기 금지):
  - 대상 파일이 없으면 복사한다
  - 대상 해시가 새 이미지 해시와 같으면 아무것도 하지 않는다
  - 대상 해시가 '이전에 동기화한 해시' 와 같으면 업그레이드로 보고 덮어쓴다
  - 그 외(운영자가 상태 볼륨에서 직접 고친 파일)는 덮지 않고 실패한다 - 충돌 목록을 출력한다
  - 이미지에서 사라진 파일은 삭제하지 않는다(보고만 한다)
"""
import argparse
import functools
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

MARKER_DIR = ".dbops-bundle"
MANIFEST_NAME = "SOURCE_MANIFEST.sha256"
# 컨테이너 안의 콘솔은 Pod 네트워크에서 받아야 하므로 기존과 같이 모든 IPv4 인터페이스("0.0.0.0")가 기본이다.
CONTAINER_BIND_ALL = str(ipaddress.IPv4Address(0))


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def _reexec(executable, argv):
    """os.execv(executable, argv) — 같은 PID 로 교체한다. 실행 파일 경로와 값 단위 str 리스트만 받는다(셸 없음)."""
    if (not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv)
            or not isinstance(executable, str) or not executable):
        raise ValueError("execv needs an executable path and a non-empty list of str arguments")
    functools.partial(os.execv, executable)(argv)


def _init_username():
    """초기 관리자 이름(Pod 환경변수, 기본 admin). console.py init-user 가 형식을 검증한다."""
    return os.environ.get("DBOPS_CONSOLE_INIT_USERNAME", "admin")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fail(message, remedy):
    print("ERROR: " + message, file=sys.stderr)
    print("  조치: " + remedy, file=sys.stderr)
    return 1


def read_manifest(path):
    entries = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        value, relative = line.split("  ", 1)
        entries[relative] = value
    return entries


def sync_repo(args):
    image_bundle = Path(os.environ.get("DBOPS_IMAGE_BUNDLE", "/app/bundle"))
    manifest_path = Path(args.manifest) if args.manifest else image_bundle.parent / MANIFEST_NAME
    if not image_bundle.is_dir() or not manifest_path.is_file():
        return fail(
            "이미지 소스 사본 또는 매니페스트가 없습니다: " + str(image_bundle) + ", " + str(manifest_path),
            "이미지를 deploy-patch/image/Dockerfile 로 빌드했는지 확인하세요(빌드 컨텍스트에 bundle/ 과 매니페스트가 필요합니다).",
        )
    repo = Path(args.repo)
    repo.mkdir(parents=True, exist_ok=True)
    marker = repo / MARKER_DIR
    marker.mkdir(parents=True, exist_ok=True)
    recorded_path = marker / "manifest.sha256"
    recorded = read_manifest(recorded_path) if recorded_path.is_file() else {}
    incoming = read_manifest(manifest_path)

    conflicts, copied, upgraded, unchanged = [], [], [], []
    for relative, expected in sorted(incoming.items()):
        source = image_bundle / relative
        target = repo / relative
        if not source.is_file():
            conflicts.append(relative + " (이미지 사본에 파일이 없습니다 - 번들이 손상되었습니다)")
            continue
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            copied.append(relative)
            continue
        current = digest(target)
        if current == expected:
            unchanged.append(relative)
            continue
        previous = recorded.get(relative)
        if previous is not None and current == previous:
            shutil.copyfile(source, target)
            upgraded.append(relative)
            continue
        conflicts.append(relative + " (상태 볼륨의 파일이 직접 수정되었습니다)")

    removed = sorted(set(recorded) - set(incoming))
    if conflicts:
        print("충돌 파일:", file=sys.stderr)
        for item in conflicts:
            print("   - " + item, file=sys.stderr)
        return fail(
            "상태 볼륨(" + str(repo) + ")의 파일을 덮어쓰지 않고 중단했습니다(" + str(len(conflicts)) + "건).",
            "운영자가 직접 수정한 파일이 있습니다. 백업 후 해당 파일을 지우거나 원본과 같게 되돌린 뒤 Pod 를 재시작하세요.\n"
            "        (이 Pod 는 기동하지 않습니다 - 설정이 조용히 되돌아가는 것을 막기 위한 의도된 실패입니다.)",
        )
    recorded_path.write_text("".join(value + "  " + key + "\n" for key, value in sorted(incoming.items())), encoding="utf-8")
    (marker / "bundle-hash").write_text((image_bundle.parent / "BUNDLE_HASH").read_text(encoding="utf-8") if (image_bundle.parent / "BUNDLE_HASH").is_file() else "", encoding="utf-8")
    print(json.dumps({
        "action": "sync-repo",
        "copied": len(copied),
        "upgraded": len(upgraded),
        "unchanged": len(unchanged),
        "removed_from_image": removed,
    }, ensure_ascii=False))
    return 0


def sync_config(args):
    source = Path(args.config_dir) / "diagnosis.json"
    state_dir = Path(args.state_dir)
    target = state_dir / "diagnosis.json"
    marker = state_dir / ".dbops-config"
    marker.mkdir(parents=True, exist_ok=True)
    recorded_path = marker / "diagnosis.sha256"
    if not source.is_file():
        if os.environ.get("DBOPS_MANUAL_AI_ENABLED", "true") != "true":
            # 의도적 비활성: 모델이 없으면 진단 설정 자체를 만들지 않는다(백엔드가 거부하는 설정을 넣지 않기 위해)
            print(json.dumps({"action": "sync-config", "result": "skipped_manual_ai_disabled"}, ensure_ascii=False))
            return 0
        return fail(
            "ConfigMap 에 diagnosis.json 이 없습니다: " + str(source),
            "ConfigMap dbops-console-config 가 /config 로 마운트돼 있는지 확인하세요(배포 도구가 생성합니다).\n"
            "        모델 미선정 상태로 UI 만 띄우려면 배포 설정에서 manual_ai.enabled: false 로 두세요.",
        )
    incoming = digest(source)
    try:
        json.loads(source.read_text(encoding="utf-8"))
    except ValueError as exc:
        return fail("ConfigMap 의 diagnosis.json 이 올바른 JSON 이 아닙니다: " + str(exc), "배포 도구로 ConfigMap 을 다시 생성하세요.")
    if not target.exists():
        shutil.copyfile(source, target)
        recorded_path.write_text(incoming + "\n", encoding="utf-8")
        print(json.dumps({"action": "sync-config", "result": "created"}, ensure_ascii=False))
        return 0
    current = digest(target)
    if current == incoming:
        recorded_path.write_text(incoming + "\n", encoding="utf-8")
        print(json.dumps({"action": "sync-config", "result": "unchanged"}, ensure_ascii=False))
        return 0
    previous = recorded_path.read_text(encoding="utf-8").strip() if recorded_path.is_file() else ""
    if previous and current == previous:
        shutil.copyfile(source, target)
        recorded_path.write_text(incoming + "\n", encoding="utf-8")
        print(json.dumps({"action": "sync-config", "result": "upgraded"}, ensure_ascii=False))
        return 0
    return fail(
        "진단 설정이 상태 볼륨에서 직접 수정되어 ConfigMap 값과 충돌합니다: " + str(target),
        "덮어쓰지 않았습니다. 상태 볼륨의 값을 보존하려면 ConfigMap 을 같은 내용으로 맞추고, "
        "ConfigMap 값을 쓰려면 상태 볼륨의 파일을 백업 후 삭제한 다음 Pod 를 재시작하세요.",
    )


def admin_exists(database):
    if not database.is_file():
        return False
    try:
        connection = sqlite3.connect("file:" + str(database) + "?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        row = connection.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone()
        return row is not None
    except sqlite3.Error:
        # users 테이블이 아직 없다 = 최초 기동
        return False
    finally:
        connection.close()


def init_admin(args):
    state_dir = Path(args.state_dir)
    database = state_dir / "console.sqlite3"
    if admin_exists(database):
        print(json.dumps({"action": "init-admin", "result": "skipped_existing_admin"}, ensure_ascii=False))
        return 0
    password = os.environ.get("DBOPS_CONSOLE_INIT_PASSWORD")
    if not password:
        return fail(
            "관리자 계정이 없는데 초기 비밀번호 환경변수가 비어 있습니다.",
            "Secret dbops-console-admin 의 initial-password 가 Pod 에 주입되는지 확인하세요(배포 도구가 표준입력으로 생성합니다).",
        )
    username = _init_username()
    console = Path(args.repo) / "central-console" / "console.py"
    if not console.is_file():
        return fail("콘솔 실행 파일이 없습니다: " + str(console), "sync-repo 가 성공했는지 확인하세요.")
    completed = _run(
        [sys.executable, str(console), "init-user", "--username", username, "--role", "admin",
         "--repo", str(args.repo), "--state-dir", str(state_dir),
         "--password-env", "DBOPS_CONSOLE_INIT_PASSWORD"],
        capture_output=True,
    )
    output = (completed.stdout or b"").decode("utf-8", "replace").strip()
    error = (completed.stderr or b"").decode("utf-8", "replace").strip()
    if completed.returncode != 0:
        # 비밀번호 값은 출력하지 않는다(console.py 는 환경변수로만 읽는다)
        return fail(
            "초기 관리자 계정 생성에 실패했습니다(exit " + str(completed.returncode) + "): " + (error or output)[:500],
            "비밀번호가 14자 이상인지, 상태 볼륨에 쓰기 권한(fsGroup 10001)이 있는지 확인하세요.",
        )
    print(json.dumps({"action": "init-admin", "result": "created", "username": username}, ensure_ascii=False))
    return 0


class ServeConfigError(Exception):
    """serve 인자 조립 단계에서 발견한 설정 오류(기동 전에 멈춘다)."""

    def __init__(self, message, remedy):
        super().__init__(message)
        self.message = message
        self.remedy = remedy


def serve_argv(env, repo, private_dir, state_dir, tls_cert, tls_key, port=8765,
               origin="https://127.0.0.1:8765", host=CONTAINER_BIND_ALL, exists=None):
    """console.py serve 인자를 '값 단위' 리스트로 조립한다(셸 문자열 전개 없음).

    서버 계약(server.py):
      --diagnosis-config 과 --execution-region 은 각각 --enable-live 를 요구한다.
      --health-region/--health-workspace-id/--health-cluster-name 도 같다 — 세 값이
      모두 있을 때만 붙이고 --enable-live 를 함께 요구한다(읽기 전용 고정 질의).
      진단이 클러스터 안 Prometheus(metrics_backend: eks)를 고르면 워크스페이스 ID 대신
      --health-prometheus-namespace/-service/-port 를 붙인다. 두 출처를 동시에 받지
      않는다 — 같은 화면의 숫자가 서로 다른 저장소에서 오는 상태를 만들지 않기 위해서다.
      --enable-live-writes 는 DBOPS_LIVE_WRITES=true(워크샵 매니페스트)일 때만 붙인다.
    승인 테이블은 기본값을 쓰지 않는다 — WORKSHOP/PRODUCTION 이름이 달라서, 틀린 테이블의
    빈 응답이 '승인 요청 없음' 으로 오독된다.
    """
    exists = exists or (lambda path: Path(path).is_file())
    console = Path(repo) / "central-console" / "console.py"
    argv = [
        sys.executable, str(console), "serve",
        "--repo", str(repo),
        "--state-dir", str(private_dir),
        "--host", str(host),
        "--port", str(int(port)),
        "--tls-cert", str(tls_cert),
        "--tls-key", str(tls_key),
        "--origin", str(origin),
    ]
    independent = (env.get("DBOPS_REQUIRE_INDEPENDENT_APPROVAL", "false") or "").strip()
    if independent not in {"true", "false"}:
        raise ServeConfigError(
            "DBOPS_REQUIRE_INDEPENDENT_APPROVAL 은 true 또는 false 여야 합니다.",
            "작성자/승인자 분리를 강제하려면 true, 기존 단일 운영자 경고 모드는 false 로 지정하세요.",
        )
    if independent == "true":
        argv += ["--require-independent-approval"]
    manual = (env.get("DBOPS_MANUAL_AI_ENABLED", "true") or "").strip() == "true"
    region = (env.get("DBOPS_EXECUTION_REGION") or "").strip()
    table = (env.get("DBOPS_APPROVAL_TABLE") or "").strip()
    group = (env.get("DBOPS_JOURNAL_LOG_GROUP") or "").strip()
    prometheus_namespace = (env.get("DBOPS_HEALTH_PROMETHEUS_NAMESPACE") or "").strip()
    prometheus_service = (env.get("DBOPS_HEALTH_PROMETHEUS_SERVICE") or "").strip()
    prometheus_port = (env.get("DBOPS_HEALTH_PROMETHEUS_PORT") or "").strip()
    workspace_id = (env.get("DBOPS_HEALTH_WORKSPACE_ID") or "").strip()
    if workspace_id and prometheus_namespace:
        raise ServeConfigError(
            "상태 조회 출처가 두 개 지정됐습니다(워크스페이스 ID 와 클러스터 내 Prometheus).",
            "DBOPS_HEALTH_WORKSPACE_ID 와 DBOPS_HEALTH_PROMETHEUS_NAMESPACE 중 하나만 채우세요. "
            "진단과 같은 출처를 쓰는 쪽을 남기면 됩니다(배포 도구는 metrics_backend 선택대로 하나만 채웁니다).",
        )
    if (prometheus_service or prometheus_port) and not prometheus_namespace:
        raise ServeConfigError(
            "클러스터 내 Prometheus 상태 조회에 네임스페이스가 비어 있습니다.",
            "DBOPS_HEALTH_PROMETHEUS_NAMESPACE 를 함께 지정하세요(서비스 이름/포트만으로는 주소를 만들 수 없습니다).",
        )
    health = {
        "DBOPS_HEALTH_REGION": (env.get("DBOPS_HEALTH_REGION") or "").strip(),
        "DBOPS_HEALTH_CLUSTER_NAME": (env.get("DBOPS_HEALTH_CLUSTER_NAME") or "").strip(),
    }
    health["DBOPS_HEALTH_PROMETHEUS_NAMESPACE" if prometheus_namespace
           else "DBOPS_HEALTH_WORKSPACE_ID"] = prometheus_namespace or workspace_id
    diagnosis = Path(state_dir) / "diagnosis.json"

    if manual:
        if not exists(diagnosis):
            raise ServeConfigError(
                "수동 AI 진단이 켜져 있는데 진단 설정이 없습니다: " + str(diagnosis),
                "sync-config 단계가 성공했는지, ConfigMap dbops-console-config 에 diagnosis.json 이 있는지 확인하세요.",
            )
        argv += ["--diagnosis-config", str(diagnosis)]
    if region and not table:
        raise ServeConfigError(
            "실행 이력 조회를 켜려면 승인 테이블 이름(DBOPS_APPROVAL_TABLE)이 필요합니다.",
            "테이블 이름에는 기본값이 없습니다. 틀린 테이블의 빈 응답이 '승인 없음' 으로 오독되므로 "
            "management.yaml 의 automatic_analysis.aiops_approval_table 에 실제 이름을 적으세요.",
        )
    if table and not region:
        raise ServeConfigError(
            "승인 테이블만 지정되고 실행 이력 리전(DBOPS_EXECUTION_REGION)이 비어 있습니다.",
            "automatic_analysis.console_execution_region 을 함께 지정하세요(둘 다 없으면 실행 이력은 '확인 불가' 로 표시됩니다).",
        )
    if region and table:
        argv += ["--execution-region", region, "--approval-table", table]
        if group:
            argv += ["--journal-log-group", group]
    missing = sorted(key for key, value in health.items() if not value)
    if missing and len(missing) != len(health):
        raise ServeConfigError(
            "플랫폼 상태 화면 설정이 일부만 지정됐습니다 — 비어 있는 값: " + ", ".join(missing),
            "DBOPS_HEALTH_REGION / DBOPS_HEALTH_CLUSTER_NAME 와 출처 한 개"
            "(DBOPS_HEALTH_WORKSPACE_ID 또는 DBOPS_HEALTH_PROMETHEUS_NAMESPACE)는 "
            "모두 있어야 합니다. 일부만 주면 남은 값을 추측해야 하므로 기동을 멈춥니다.\n"
            "상태 화면이 필요 없으면 값을 모두 비우세요(콘솔은 기동하고 UI 가 unavailable 로 표시합니다).",
        )
    if not missing:
        argv += [
            "--health-region", health["DBOPS_HEALTH_REGION"],
            "--health-cluster-name", health["DBOPS_HEALTH_CLUSTER_NAME"],
        ]
        if prometheus_namespace:
            argv += ["--health-prometheus-namespace", prometheus_namespace]
            if prometheus_service:
                argv += ["--health-prometheus-service", prometheus_service]
            if prometheus_port:
                argv += ["--health-prometheus-port", prometheus_port]
        else:
            argv += ["--health-workspace-id", workspace_id]
    if manual or (region and table) or not missing:
        argv += ["--enable-live"]
    # 인시던트 조사(피어 백엔드). --enable-live 가 붙은 경우에만 켠다(서버 계약)
    if (env.get("DBOPS_PEER_INCIDENTS") or "").strip() == "true" and "--enable-live" in argv:
        argv += ["--peer-incidents"]
    # 워크샵 전용: 조사 시작/질문/승인(Step Functions·DynamoDB 기록)을 허용한다.
    # DB 변경 조치는 여전히 '조치 계획 -> 사람 승인' 단계를 거친다. PRODUCTION 매니페스트에는 없다.
    if (env.get("DBOPS_LIVE_WRITES") or "").strip() == "true" and "--peer-incidents" in argv:
        argv += ["--enable-live-writes"]
    return argv


def serve(args):
    """기동 전 조립한 인자로 콘솔을 exec 한다(쉘 전개 없이 값 그대로 전달)."""
    try:
        argv = serve_argv(
            os.environ, args.repo, args.private_dir, args.state_dir,
            args.tls_cert, args.tls_key, port=args.port, origin=args.origin, host=args.host,
        )
    except ServeConfigError as exc:
        return fail(exc.message, exc.remedy)
    console = Path(args.repo) / "central-console" / "console.py"
    if not console.is_file():
        return fail("콘솔 실행 파일이 없습니다: " + str(console), "sync-repo 가 성공했는지 확인하세요.")
    print(json.dumps({
        "action": "serve",
        "diagnosis_config": "--diagnosis-config" in argv,
        "execution_history": "--execution-region" in argv,
        "live_enabled": "--enable-live" in argv,
        "live_writes": "--enable-live-writes" in argv,
        "health_enabled": "--health-region" in argv,
    }, ensure_ascii=False), flush=True)
    _reexec(sys.executable, argv)


def main(argv=None):
    parser = argparse.ArgumentParser(description="컨테이너 기동 준비(이미지 내부 전용)")
    sub = parser.add_subparsers(dest="command", required=True)
    repo_parser = sub.add_parser("sync-repo")
    repo_parser.add_argument("--repo", required=True)
    repo_parser.add_argument("--manifest")
    repo_parser.set_defaults(handler=sync_repo)
    config_parser = sub.add_parser("sync-config")
    config_parser.add_argument("--state-dir", required=True)
    config_parser.add_argument("--config-dir", required=True)
    config_parser.set_defaults(handler=sync_config)
    admin_parser = sub.add_parser("init-admin")
    admin_parser.add_argument("--repo", required=True)
    admin_parser.add_argument("--state-dir", required=True)
    admin_parser.set_defaults(handler=init_admin)
    serve_parser = sub.add_parser("serve")
    serve_parser.add_argument("--repo", required=True)
    serve_parser.add_argument("--private-dir", required=True)
    serve_parser.add_argument("--state-dir", required=True)
    serve_parser.add_argument("--tls-cert", required=True)
    serve_parser.add_argument("--tls-key", required=True)
    serve_parser.add_argument("--host", default=CONTAINER_BIND_ALL)
    serve_parser.add_argument("--port", type=int, default=8765)
    serve_parser.add_argument("--origin", default="https://127.0.0.1:8765")
    serve_parser.set_defaults(handler=serve)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
