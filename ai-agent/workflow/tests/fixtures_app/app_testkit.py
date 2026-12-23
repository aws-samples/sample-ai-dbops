"""
test_app_*.py 공용 도구. 모두 합성 값이고 AWS 를 호출하지 않는다.

  - 자리표시자 프롬프트 디렉터리 (실제 application 프롬프트 파일이 없어도 시험이 돈다)
  - 빌드를 임시 디렉터리로 돌리는 도우미 (workflow/build/ 를 건드리지 않는다)
  - Journal 테이블 대역, Harness 출력 모양, PROGRESS 행
"""

import copy
import functools
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

WF = Path(__file__).resolve().parents[2]
ACCOUNT = "111122223333"
REGION = "ap-northeast-2"
ENVIRONMENT = "eks:example-eks/shop"
APP_SERVICES = Path(__file__).resolve().parent / "app_services.json"     # 예시 서비스 세 개 (배포본의 목록은 비어 있다)
INCIDENT = "INC-20261118T010000Z-0a1b2c3d"
DB_PROMPT_NAMES = ("hypothesize", "verify", "judge", "planner", "postcheck")
APP_PROMPT_NAMES = ("hypothesize", "verify", "judge")

# Gateway 대상 appsignals 가 내보내는 도구 12개 (MCP 래퍼의 이름과 같아야 한다. 패키지 간 대조는 평가 쪽 계약 시험이 한다)
APPSIGNALS_TOOLS = ("list_monitored_services", "audit_services", "audit_service_operations", "audit_slos",
                    "query_service_metrics", "get_endpoint_performance", "list_slos", "get_slo",
                    "get_group_dependencies", "list_change_events", "get_xray_trace", "find_traces")

# 빌드 시험용 DB 대상 (실제 discover_targets 결과와 같은 모양)
DB_TARGETS = {
    "example-mysql-cluster": {"kind": "aurora_cluster", "engine": "mysql", "amp_label": "example-mysql-writer",
                              "grade": "gold", "grade_basis": "WORKSHOP_GRADE=gold"},
    "example-postgresql-cluster": {"kind": "aurora_cluster", "engine": "postgresql",
                                   "amp_label": "example-postgresql-writer", "grade": "gold",
                                   "grade_basis": "WORKSHOP_GRADE=gold"},
    "example-sqlserver": {"kind": "rds_instance", "engine": "sqlserver", "amp_label": "example-sqlserver",
                          "grade": "gold", "grade_basis": "WORKSHOP_GRADE=gold"},
    "example-valkey-cluster": {"kind": "replication_group", "engine": "valkey", "amp_label": "",
                               "grade": "gold", "grade_basis": "WORKSHOP_GRADE=gold"},
}

# 자리표시자 케이스 카탈로그 (실제 파일은 harness-project/catalog/cases_application.json)
APP_CASES = {"source": "placeholder", "engine": "application",
             "cases": [{"case_id": f"AP-TS-{i:03d}", "engine": "application", "title": f"자리표시자 케이스 {i}",
                        "situation": f"자리표시자 상황 {i}", "actions": []} for i in range(1, 9)]}


FAKE_AWS_CREDENTIAL = "test"  # 더미 자격 증명 값 (실제 키가 아니다)


def set_test_env() -> None:
    """모듈을 불러올 때 AWS 를 찾지 않도록 더미 자격 증명·리전을 둔다 (기존 시험과 같은 값)."""
    os.environ.update({"AWS_ACCESS_KEY_ID": FAKE_AWS_CREDENTIAL, "AWS_SECRET_ACCESS_KEY": FAKE_AWS_CREDENTIAL, "AWS_REGION": "us-east-1",
                       "AWS_DEFAULT_REGION": "us-east-1", "ACCOUNT_ID": "123456789012"})
    os.environ.pop("AWS_PROFILE", None)
    os.environ.pop("AWS_DEFAULT_PROFILE", None)


def db_prompts() -> dict:
    return {name: f"DB {name} prompt (placeholder)" for name in DB_PROMPT_NAMES}


def app_prompts() -> dict:
    return {name: f"APPLICATION {name} prompt (placeholder)" for name in APP_PROMPT_NAMES}


def make_prompts_dir(root: Path, with_app: bool = True) -> Path:
    """자리표시자 프롬프트 파일을 만든다. 반환: 프롬프트 디렉터리."""
    root.mkdir(parents=True, exist_ok=True)
    for name, text in db_prompts().items():
        (root / f"{name}.md").write_text(text, encoding="utf-8")
    (root / "investigator.md").write_text("placeholder", encoding="utf-8")
    if with_app:
        (root / "application").mkdir(exist_ok=True)
        for name, text in app_prompts().items():
            (root / "application" / f"{name}.md").write_text(text, encoding="utf-8")
    return root


def run_build(build_mod, monkeypatch, tmp_path: Path, environment: str | None = None, db_targets: dict | None = None,
              with_app_prompts: bool = True) -> Path:
    """build.main() 을 임시 디렉터리로 돌린다 (AWS 조회는 합성 대상으로 대체). 반환: 빌드 디렉터리."""
    prompts = make_prompts_dir(tmp_path / "prompts", with_app=with_app_prompts)
    out = tmp_path / "build"
    monkeypatch.setattr(build_mod, "BUILD_DIR", out)
    monkeypatch.setattr(build_mod, "PKG_DIR", out / "package")
    monkeypatch.setattr(build_mod, "PROMPT", prompts / "investigator.md")
    monkeypatch.setattr(build_mod, "discover_targets", lambda: copy.deepcopy(DB_TARGETS if db_targets is None else db_targets))
    monkeypatch.setattr(build_mod, "APP_SERVICES", APP_SERVICES)      # 배포본의 기본 목록은 비어 있다 → 시험용 목록
    if environment is None:
        monkeypatch.delenv("APP_SIGNALS_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", environment)
    build_mod.main()
    return out


def unzip(zip_path: Path, out_dir: Path) -> Path:
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(out_dir)
    return out_dir


def run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def run_python(code: str, path: list, **env) -> subprocess.CompletedProcess:
    """다른 프로세스에서 code 를 돌린다 (같은 이름의 모듈이 이미 올라와 있는 시험 프로세스와 분리)."""
    full_env = {**os.environ, "AWS_ACCESS_KEY_ID": FAKE_AWS_CREDENTIAL, "AWS_SECRET_ACCESS_KEY": FAKE_AWS_CREDENTIAL,
                "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1", "ACCOUNT_ID": "123456789012",
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": os.pathsep.join(str(p) for p in path), **env}
    for key in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        full_env.pop(key, None)
    argv = [sys.executable, "-c", code]
    return run_argv(argv, env=full_env, capture_output=True, text=True, timeout=120)


def harness_output(doc) -> dict:
    """Harness 최종 메시지 모양."""
    text = doc if isinstance(doc, str) else json.dumps(doc, ensure_ascii=False)
    return {"Output": {"Message": {"Content": [{"Text": text}]}}, "Usage": {"InputTokens": 10, "OutputTokens": 5}}


def progress_row(key: str, tool: str, phase: str = "verify-h1", **extra) -> dict:
    """hook 이 남기는 PROGRESS 행 (성공 호출)."""
    return {"sk": f"PROGRESS#{key}", "tool": tool, "phase": phase, "status": "done", "result_has_error": False,
            "started_at": "2026-11-18T01:01:00Z", "ended_at": "2026-11-18T01:01:05Z",
            "input": '{"service_name":"order-api"}', "result_ref": f"s3://journal/{key}",
            "result_preview": '{"status": "success", "content": [{"text": "ok"}]}', **extra}


class FakeJournal:
    """Journal 테이블 대역. get/put/update/delete 만 지원하고, 쓰기는 기록해 둔다."""

    def __init__(self):
        self.items = {}
        self.updates = []
        self.deletes = []

    def put(self, pk: str, sk: str, data: dict) -> None:
        self.items[(pk, sk)] = {"pk": pk, "sk": sk, **copy.deepcopy(data)}

    def get_item(self, Key, **_):
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def put_item(self, Item, **_):
        self.items[(Item["pk"], Item["sk"])] = copy.deepcopy(Item)

    def update_item(self, Key, **kwargs):
        self.updates.append((Key["pk"], Key["sk"], kwargs))

    def delete_item(self, Key, **kwargs):
        self.deletes.append((Key["pk"], Key["sk"]))

    def sort_keys(self, pk: str) -> set:
        return {sk for (p, sk) in self.items if p == pk}


class NoAws:
    """어떤 메서드든 부르면 시험이 실패하는 AWS 클라이언트 대역 (AWS 조회가 없어야 하는 경로 확인용)."""

    def __init__(self, name: str):
        self._name = name

    def __getattr__(self, attr):
        raise AssertionError(f"AWS 호출이 없어야 합니다: {self._name}.{attr}")


def app_target(service: str = "order-api", environment: str = ENVIRONMENT) -> dict:
    """Intake 가 만드는 application 대상 (SPEC 3.1 의 모양)."""
    depends = {"order-api": ["inventory-service", "payment-service"]}.get(service, [])
    stores = {"order-api": ["Aurora MySQL (database shop)", "Valkey (keys product:*)"],
              "inventory-service": ["Aurora PostgreSQL (database inventory)"],
              "payment-service": ["RDS SQL Server (database payments)"]}[service]
    key = {"Type": "Service", "Name": service, "Environment": environment}
    return {"target_id": f"svc-{service}", "engine": "application", "server_id": f"{ACCOUNT}/{REGION}/svc-{service}",
            "amp_instance_label": "", "grade": "gold", "grade_basis": "app_services.json",
            "service": service, "environment": environment, "namespace": environment.split("/", 1)[1],
            "depends_on": depends, "stores": stores, "role": "service", "status": "n/a",
            "tool_args": {"service_name": service, "environment": environment, "service_key_attributes": key,
                          "service_targets": json.dumps([{"Type": "service", "Data": {"Service": key}}],
                                                        separators=(",", ":"))}}
