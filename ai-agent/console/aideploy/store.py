"""AI 스택 배포(aideploy): 상태 디렉터리의 파일 (초안, 배포 기록, 이력, 작업 요청, 작업 결과).

표준 라이브러리만 쓴다. 규칙 (SPEC 2.3):
- 읽기(effective_prefix, load_*, view_record, history, read_result)는 디렉터리를 만들지 않고 아무것도 쓰지 않는다.
- 쓰기는 임시 파일에 쓴 뒤 이름을 바꾼다 (원자적). 디렉터리는 0700, 파일은 0600.
- 깨진 파일은 없는 것으로 본다.
쓰는 쪽(서버의 POST 처리와 작업 종료 콜백)이 서버 잠금을 잡고 부른다. 여기에는 잠금이 없다.
"""
from __future__ import annotations

import copy
import json
import os
import stat
import tempfile

from . import contract as c
from . import model

DRAFT_FILE = "draft.json"
RECORD_FILE = "deployment.json"
_PATHS = {
    "state": "", "draft": DRAFT_FILE, "record": RECORD_FILE, "history": "history", "requests": "requests",
    "results": "results", "lock": "run.lock", "jobs_root": "jobs", "work": "work", "venv": "venv",
    "pip_cache": "pip-cache",
    # 이 콘솔이 배포한 조사 대상 서비스 목록 (워크플로의 app_services.json 과 같은 모양). 콘솔의 Application Signals
    # 화면과 서비스 조사 시작이 릴리스 폴더의 파일보다 먼저 읽는다 (업데이트로 릴리스가 바뀌어도 남는다)
    "app_services": "app_services.json",
}
_STARTED_STATUSES = ("running", "succeeded", "failed")


def merge_result(record: dict, result: dict | None) -> dict:
    """배포 기록에 작업 결과 파일의 내용을 합친 사본 (입출력 없음).

    - 배포 결과: pending · skipped 가 아닌 스택 단계는 "만들기 시작함" 이다. 실행 중(running)이던 단계도 센다:
      콘솔이 멈추면 실행기는 결과를 고쳐 쓸 틈 없이 죽으므로 running 인 채로 남는다.
    - 그런 단계가 적어 둔 스택 id 로 기록의 id 를 바꾼다. 다시 만들려고 지운 스택은 id 가 None 으로 적혀 있다.
    - 서비스 역할 ARN, 남은 버킷, 제거 결과의 retained 를 옮긴다. retained 는 기록에 있던 것과 합친다
      (앞선 제거 시도가 적어 둔 버킷·DB 계정을 뒤의 시도가 지우지 않는다).
    이 기록의 요청이 아닌 결과는 무시한다.
    """
    merged = copy.deepcopy(record)
    if not isinstance(merged, dict) or not isinstance(result, dict):
        return merged
    request_id = result.get("request_id")
    if not request_id or (request_id != merged.get("last_request") and request_id not in (merged.get("tokens") or [])):
        return merged
    stack_ids = {key: (merged.get("stack_ids") or {}).get(key) for key in c.MANAGED_KEYS}
    for key in c.OPTIONAL_KEYS:          # 서비스 조사 도구 스택: 만든 적이 있는 배포의 기록에만 있다
        if (merged.get("stack_ids") or {}).get(key):
            stack_ids[key] = merged["stack_ids"][key]
    started = [key for key in merged.get("started") or [] if key in c.TRACKED_KEYS]
    deploying = result.get("action") == "deploy"
    for step in result.get("steps") or []:
        if not isinstance(step, dict) or step.get("id") not in c.TRACKED_KEYS:
            continue
        key = step["id"]
        if not deploying or step.get("status") not in _STARTED_STATUSES:
            continue
        if key not in started:
            started.append(key)
        stack = step.get("stack")
        if isinstance(stack, dict) and "stack_id" in stack:
            stack_id = stack.get("stack_id")
            stack_ids[key] = stack_id if isinstance(stack_id, str) and stack_id else None
    for key in c.OPTIONAL_KEYS:
        # 옵션을 끈 배포가 도구 스택을 지웠다 (단계는 끝났고 스택 id 가 없다): 기록에서 뺀다. 만들다 멈춘 단계는
        # (running · failed) id 가 없어도 "만들기 시작함" 으로 남긴다
        step = next((s for s in result.get("steps") or [] if isinstance(s, dict) and s.get("id") == key), None)
        if deploying and step and step.get("status") == "succeeded" and not stack_ids.get(key):
            started = [item for item in started if item != key]
        if not stack_ids.get(key):
            stack_ids.pop(key, None)
    merged["stack_ids"] = stack_ids
    merged["started"] = [key for key in c.TRACKED_KEYS if key in started]
    if isinstance(result.get("role_arn"), str) and result["role_arn"]:
        merged["role_arn"] = result["role_arn"]
    buckets = [b for b in merged.get("retained_buckets") or [] if isinstance(b, str)]
    for bucket in result.get("retained_buckets") or []:
        if isinstance(bucket, str) and bucket and bucket not in buckets:
            buckets.append(bucket)
    merged["retained_buckets"] = buckets
    if isinstance(result.get("retained"), dict):
        merged["retained"] = merge_retained(merged.get("retained"), result["retained"])
    return merged


def merge_retained(previous, latest, extra_buckets=()) -> dict:
    """제거가 남긴 것: 이번 것(latest) + 이미 적혀 있던 것(previous) + 롤백이 남긴 버킷(extra_buckets). 입출력 없음.

    제거가 bootstrap 스택을 지운 뒤에 멈추면, 다시 실행한 제거는 그 스택을 읽을 수 없어서 버킷과 DB 계정을
    비운 채로 적는다. 앞선 시도가 적어 둔 것을 덮어쓰면 "남은 리소스" 와 다음 배포의 계정 이름 확인이 사라진다.
    같은 것을 여러 번 합쳐도 결과는 같다.
    """
    def items(value) -> list:
        return value if isinstance(value, list) else []

    out = copy.deepcopy(latest) if isinstance(latest, dict) else {}
    previous = previous if isinstance(previous, dict) else {}
    buckets = [b for b in items(out.get("buckets")) if isinstance(b, str) and b]
    for bucket in [*items(previous.get("buckets")), *items(list(extra_buckets or ()))]:
        if isinstance(bucket, str) and bucket and bucket not in buckets:
            buckets.append(bucket)
    users = [u for u in items(out.get("db_users")) if isinstance(u, dict)]
    for item in items(previous.get("db_users")):
        if isinstance(item, dict) and item not in users:
            users.append(copy.deepcopy(item))
    out["buckets"], out["db_users"] = buckets, users
    if not out.get("notes") and previous.get("notes"):
        out["notes"] = copy.deepcopy(previous["notes"])
    return out


class Store:
    """상태 디렉터리 하나. 만들 때는 아무 입출력도 하지 않는다."""

    def __init__(self, state_dir):
        self.root = os.fspath(state_dir)

    # ── 경로 ──
    def path(self, name: str) -> str:
        if name not in _PATHS:
            raise ValueError(f"unknown state path: {name}")
        return os.path.join(self.root, _PATHS[name]) if _PATHS[name] else self.root

    # ── 읽기 (만들지 않고 쓰지 않는다) ──
    @staticmethod
    def _read(path: str) -> dict | None:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None

    def load_draft(self) -> dict | None:
        return self._read(self.path("draft"))

    def load_record(self) -> dict | None:
        return self._read(self.path("record"))

    def read_result(self, request_id: str) -> dict | None:
        if not isinstance(request_id, str) or not c.REQUEST_ID_RE.fullmatch(request_id):
            return None
        return self._read(os.path.join(self.path("results"), f"{request_id}.json"))

    def view_record(self) -> dict | None:
        """배포 기록에 마지막 작업 결과를 합친 모습. 메모리에서만 합친다 (GET 은 아무것도 쓰지 않는다)."""
        record = self.load_record()
        if record is None:
            return None
        return merge_result(record, self.read_result(record.get("last_request")))

    def effective_prefix(self, env_name: str, region: str) -> str | None:
        """이 콘솔의 배포가 쓰는 접두사. 기록이 없거나 다른 환경·리전의 기록이면 None."""
        record = self.load_record()
        if not record or record.get("env_name") != env_name or record.get("region") != region:
            return None
        prefix = record.get("infra_prefix")
        return prefix if model.valid_prefix(prefix) else None

    def history(self) -> list[dict]:
        """제거가 끝난 배포의 기록 (오래된 것부터). 다음 배포의 세대 번호와 "남은 계정 이름" 확인에 쓴다."""
        try:
            names = sorted(os.listdir(self.path("history")))
        except OSError:
            return []
        out = []
        for name in names:
            if name.endswith(".json") and c.JOB_ID_RE.fullmatch(name[:-5]):
                record = self._read(os.path.join(self.path("history"), name))
                if record is not None:
                    out.append(record)
        return out

    # ── 쓰기 ──
    def _ensure(self, directory: str) -> None:
        for path in ([self.root] if directory == self.root else [self.root, directory]):
            if not os.path.isdir(path):
                os.makedirs(path, mode=0o700, exist_ok=True)
                os.chmod(path, 0o700)
            elif stat.S_IMODE(os.stat(path).st_mode) & 0o077:
                # 다른 곳에서 먼저 만든 디렉터리가 열려 있으면 닫는다 (호스트는 UMask=0077 이지만 그것에 기대지 않는다)
                os.chmod(path, 0o700)

    def _write(self, path: str, value: dict, *, exclusive: bool = False) -> None:
        directory = os.path.dirname(path)
        self._ensure(directory)
        body = json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        fd, temp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            if exclusive:
                os.link(temp, path)         # 이미 있으면 FileExistsError: 요청 파일은 덮어쓰지 않는다
            else:
                os.replace(temp, path)
                temp = None
        finally:
            if temp is not None:
                try:
                    os.unlink(temp)
                except OSError:
                    pass

    def save_draft(self, draft: dict) -> None:
        self._write(self.path("draft"), draft)

    def save_record(self, record: dict) -> None:
        self._write(self.path("record"), record)

    def archive_record(self, record: dict) -> None:
        """제거가 끝난 기록을 history/<배포 id>.json 으로 옮기고 deployment.json 을 지운다."""
        deployment_id = (record or {}).get("deployment_id")
        if not isinstance(deployment_id, str) or not c.JOB_ID_RE.fullmatch(deployment_id):
            raise ValueError("deployment id outside the allowed pattern")
        self._write(os.path.join(self.path("history"), f"{deployment_id}.json"), record)
        try:
            os.unlink(self.path("record"))
        except FileNotFoundError:
            pass

    def save_app_services(self, namespace: str, names: list[str]) -> None:
        """배포가 끝난 조사 대상 서비스 목록을 적는다 (ai-agent/workflow/app_services.json 과 같은 모양)."""
        self._write(self.path("app_services"), {
            "version": 1, "namespace": namespace, "target_prefix": c.SERVICE_TARGET_PREFIX,
            "services": [{"name": name, "depends_on": [], "stores": []} for name in names]})

    def clear_app_services(self) -> None:
        try:
            os.unlink(self.path("app_services"))
        except FileNotFoundError:
            pass

    def write_request(self, request: dict) -> str:
        """작업 요청 파일을 쓰고 경로를 돌려준다. 같은 id 의 파일이 있으면 FileExistsError (요청은 바뀌지 않는다)."""
        request_id = (request or {}).get("request_id")
        if not isinstance(request_id, str) or not c.REQUEST_ID_RE.fullmatch(request_id):
            raise ValueError("request id outside the allowed pattern")
        path = os.path.join(self.path("requests"), f"{request_id}.json")
        self._write(path, request, exclusive=True)
        return path
