"""
Executor Lambda 빌드.

패키지 = executor.py + workflow/src/actions.py + 1030 tools/security/policy/config + 의존성(gateway 와 같음).
config/db_config.yaml 에는 PG/MySQL 클러스터의 action credential 만 넣는다 (readonly 는 넣지 않음).
빌드 시 workflow 의 params_hash 와 security/action_guard 의 params_hash 가 같은지 검사한다.

실행: python build.py   (AWS_PROFILE, AWS_REGION 필요)
"""

import functools
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

DIR = Path(__file__).resolve().parent
AGENT_DIR = DIR.parent
BUILD_DIR = DIR / "build"
PKG_DIR = BUILD_DIR / "package"
ENV_NAME = os.environ.get("ENV_NAME", "dbops-agent")
INFRA_PREFIX = os.environ.get("INFRA_PREFIX", "integrated-db-monitoring")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gw = _load("gateway_build", AGENT_DIR / "gateway" / "build.py")


def zip_dir(src: Path, out: Path) -> None:
    import zipfile
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(src.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                # 빌드마다 해시가 바뀌지 않도록 타임스탬프 고정
                info = zipfile.ZipInfo(str(f.relative_to(src)), date_time=(2020, 1, 1, 0, 0, 0))
                info.external_attr = 0o644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, f.read_bytes())


def check_hash_parity() -> None:
    """승인 레코드 hash(워크플로)와 실행 시 hash(action_guard) 계산이 같아야 승인이 통과한다."""
    sys.path[:0] = [str(AGENT_DIR / "gateway" / "src"), str(AGENT_DIR)]
    from security.action_guard import params_hash as guard_hash
    actions = _load("wf_actions", AGENT_DIR / "workflow" / "src" / "actions.py")
    samples = {"PG_TERMINATE_BACKEND": {"pid": 123}, "PG_VACUUM_ANALYZE": {"schema": "s", "table": "t"},
               "MY_ADD_INDEX_INPLACE": {"schema": "s", "table": "t", "index_name": "i", "columns": ["a", "b"]}}
    for action, p in samples.items():
        spec = actions.ACTIONS[action]
        g = spec["guard_params"](p)
        assert actions.params_hash(spec["policy_action"], "db", g) == guard_hash(spec["policy_action"], "db", g), action
    print("params_hash parity: ok")


def render_config() -> None:
    import boto3
    import yaml

    session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"),
                            region_name=os.environ.get("AWS_REGION"))
    outs = {o["OutputKey"]: o["OutputValue"] for o in
            session.client("cloudformation").describe_stacks(StackName=f"{ENV_NAME}-bootstrap")["Stacks"][0]["Outputs"]}
    targets = {}
    rds = session.client("rds")
    if os.environ.get("TARGET_SOURCE", "prefix") == "monitoring":
        # 조치 대상은 기반 스택이 조치 계정을 만든 DB 뿐이다 (ACTION_TARGETS). 접두사로 찾지 않는다.
        #   모니터링 대상 목록의 다른 DB 에는 조치 계정이 없으므로, 조치 실행기는 그 DB 에 접속할 수 없다.
        listed = [item for item in gw.action_targets(os.environ.get("ACTION_TARGETS", "")) if item["engine"] != "sqlserver"]
        # 엔진마다 첫 대상은 엔진 단위 조치 계정 시크릿, 같은 엔진의 그 뒤 대상은 그 DB 의 시크릿 (gateway/build.py)
        secrets = gw.account_secrets(listed, outs, "Action")
        for item in listed:
            if item["id"] not in secrets:
                print(f"  skip {item['id']}: {item['engine']} is not enabled in {ENV_NAME}-bootstrap")
                continue
            targets[item["id"]] = {"engine": item["engine"], "endpoints": [gw.describe_action_target(rds, item)["endpoint"]],
                                   "aliases": [], "kind": item["kind"], "action": {"secret_arn": secrets[item["id"]]}}
    else:
        for c in rds.describe_db_clusters()["DBClusters"]:
            engine = {"aurora-postgresql": "postgresql", "aurora-mysql": "mysql"}.get(c["Engine"])
            if c["DBClusterIdentifier"].startswith(INFRA_PREFIX) and engine:
                key = "Pg" if engine == "postgresql" else "Mysql"
                if f"{key}ActionSecretArn" not in outs:
                    # 기반 스택이 이 엔진을 켜지 않았다: 조치 계정이 없으므로 접두사가 같아도 대상에 넣지 않는다
                    print(f"  skip {c['DBClusterIdentifier']}: {engine} is not enabled in {ENV_NAME}-bootstrap")
                    continue
                targets[c["DBClusterIdentifier"]] = {"engine": engine, "endpoints": [c["Endpoint"]], "aliases": [],
                                                     "action": {"secret_arn": outs[f"{key}ActionSecretArn"]}}
        for d in rds.describe_db_instances()["DBInstances"]:
            # 클러스터가 아닌 RDS for MySQL / PostgreSQL 인스턴스 (주소는 인스턴스 엔드포인트)
            engine = None if d.get("DBClusterIdentifier") else {"mysql": "mysql", "postgres": "postgresql"}.get(d["Engine"])
            if d["DBInstanceIdentifier"].startswith(INFRA_PREFIX) and engine:
                key = "Pg" if engine == "postgresql" else "Mysql"
                if f"{key}ActionSecretArn" not in outs:
                    print(f"  skip {d['DBInstanceIdentifier']}: {engine} is not enabled in {ENV_NAME}-bootstrap")
                    continue
                targets[d["DBInstanceIdentifier"]] = {"engine": engine, "endpoints": [d["Endpoint"]["Address"]], "aliases": [],
                                                      "kind": "rds_instance", "action": {"secret_arn": outs[f"{key}ActionSecretArn"]}}
    cfg = yaml.safe_load((AGENT_DIR / "config" / "db_config.yaml").read_text(encoding="utf-8")) or {}
    cfg["targets"] = targets
    cfg.pop("credentials", None)
    (PKG_DIR / "config" / "db_config.yaml").write_text(
        "# 빌드 시 생성 (ai-agent/executor/build.py). 직접 수정하지 마세요.\n"
        + yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    print(f"targets: {sorted(targets)}")


def bundle_activity_policy(pkg_dir: Path, source: str | None) -> str:
    """항목별 활동 정책(제한 전용)을 패키지 스냅샷으로 넣는다. source 가 없으면 넣지 않는다(미연결).

    Lambda 는 콘솔 호스트의 파일을 볼 수 없으므로 빌드 시점의 사본이다. 콘솔에서 정책을 바꾸면
    다시 빌드·배포해야 반영된다. 형식이 틀리면 실행기가 fail-closed 로 막히므로 빌드를 실패시킨다.
    """
    if not source:
        return "not_bundled"
    sys.path[:0] = [str(AGENT_DIR)]
    from security.console_policy import load_activity_modes
    load_activity_modes(source)
    target = pkg_dir / "config" / "activity-policies.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return "bundled"


def _run(argv, **kwargs):
    """argv 를 셸 없이 실행한다 (subprocess.run 과 같은 인자 · 반환값). 목록이 아닌 argv 와 shell=True 는 거부한다."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def main() -> None:
    check_hash_parity()
    if PKG_DIR.exists():
        shutil.rmtree(PKG_DIR)
    PKG_DIR.mkdir(parents=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copy2(DIR / "src" / "executor.py", PKG_DIR / "executor.py")
    shutil.copy2(AGENT_DIR / "workflow" / "src" / "actions.py", PKG_DIR / "actions.py")
    shutil.copytree(AGENT_DIR / "gateway" / "src" / "strands", PKG_DIR / "strands", ignore=ignore)
    for d in gw.COPY_DIRS:
        shutil.copytree(AGENT_DIR / d, PKG_DIR / d, ignore=ignore)
    render_config()
    print("activity policy:", bundle_activity_policy(PKG_DIR, os.environ.get("ACTIVITY_POLICY_FILE")))
    _run(
        [sys.executable, "-m", "pip", "install", "--quiet", "--target", str(PKG_DIR),
         "--platform", "manylinux2014_aarch64", "--platform", "manylinux_2_28_aarch64",
         "--implementation", "cp", "--python-version", "3.12", "--only-binary=:all:", *gw.LAMBDA_DEPS],
        check=True,
    )
    zip_dir(PKG_DIR, BUILD_DIR / "dbops-executor.zip")
    print(f"package: dbops-executor.zip ({(BUILD_DIR / 'dbops-executor.zip').stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    main()
