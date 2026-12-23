"""
Harness lifecycle hook(harness-project/hook/hook.py) 오프라인 시험: 도구 결과 원본 S3 저장.

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests
"""

import importlib.util
import json
import os
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "harness-project" / "hook" / "hook.py"
INC = "INC-20261108T015236Z-87482ca6"


class FakeTable:
    def __init__(self):
        self.updates, self.puts = [], []

    def update_item(self, **kw):
        self.updates.append(kw)
        return {"Attributes": {"calls": 1}}

    def put_item(self, **kw):
        self.puts.append(kw)


class FakeS3:
    def __init__(self, fail=False):
        self.objects, self.fail = {}, fail

    def put_object(self, **kw):
        if self.fail:
            raise RuntimeError("AccessDenied")
        self.objects[kw["Key"]] = kw


@pytest.fixture
def hook(monkeypatch):
    monkeypatch.setenv("JOURNAL_TABLE", "t")
    monkeypatch.setenv("JOURNAL_BUCKET", "b")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    spec = importlib.util.spec_from_file_location("hook_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._table, mod._s3 = FakeTable(), FakeS3()
    return mod


def _after(result, use_id="tooluse_abc123"):
    return {"event": "after_tool_call", "sessionId": f"{INC}-verify-h1",
            "context": {"toolUseId": use_id, "toolName": "diag___get_os_metrics",
                        "toolInput": {"metric_group": "cpu"}, "toolResult": result}}


def _envelope(n):
    inner = {"metric_group": "cpu", "datapoints": [{"timestamp": f"t{i}", "value": i * 1.5} for i in range(n)]}
    return {"status": "success", "toolUseId": "tooluse_abc123", "content": [{"text": json.dumps(inner)}]}


def test_full_result_saved_and_referenced(hook):
    res = _envelope(200)          # 미리보기(1,500자)보다 긴 결과
    assert hook.lambda_handler(_after(res), None) == {"decision": "allow"}
    key = f"journal/{INC}/tool/tooluse_abc123.json"
    obj = json.loads(hook._s3.objects[key]["Body"])
    assert obj["result"] == res and obj["truncated"] is False and obj["phase"] == "verify-h1"
    assert hook._s3.objects[key]["ServerSideEncryption"] == "AES256"
    upd = hook._table.updates[-1]
    assert upd["ExpressionAttributeValues"][":ref"] == key
    assert len(upd["ExpressionAttributeValues"][":r"]) <= hook.PREVIEW_CHARS


def test_oversized_result_is_truncated_as_text(hook, monkeypatch):
    monkeypatch.setattr(hook, "RESULT_MAX_BYTES", 500)
    hook.lambda_handler(_after(_envelope(200)), None)
    obj = json.loads(next(iter(hook._s3.objects.values()))["Body"])
    assert obj["truncated"] is True and isinstance(obj["result"], str) and obj["bytes"] > 500


def test_save_failure_does_not_block(hook):
    hook._s3 = FakeS3(fail=True)
    assert hook.lambda_handler(_after(_envelope(5)), None) == {"decision": "allow"}
    upd = hook._table.updates[-1]
    assert ":ref" not in upd["ExpressionAttributeValues"] and "#ref" not in upd["ExpressionAttributeNames"]


def test_unsafe_tool_use_id_not_used_as_key(hook):
    hook.lambda_handler(_after(_envelope(5), use_id="../../etc"), None)
    assert hook._s3.objects == {}


def _before(n_calls, extra=None, session="verify-h1"):
    class T(FakeTable):
        def update_item(self, **kw):
            self.updates.append(kw)
            attrs = {"calls": n_calls}
            if extra is not None:
                attrs["extra_budget"] = extra
            return {"Attributes": attrs}
    return T(), {"event": "before_tool_call", "sessionId": f"{INC}-{session}",
                 "context": {"toolUseId": "tooluse_x", "toolName": "diag___get_pg_locks", "toolInput": {}}}


def test_verify_budget_and_reverify_extra(hook):
    t, ev = _before(hook.BUDGET["verify"] + 1)
    hook._table = t
    assert hook.lambda_handler(ev, None)["decision"] == "deny"          # 기본 예산 초과
    t, ev = _before(hook.BUDGET["verify"] + 1, extra=4)
    hook._table = t
    assert hook.lambda_handler(ev, None)["decision"] == "allow"         # 재검증 몫이 있으면 허용
    t, ev = _before(hook.BUDGET["verify"] + 5, extra=4)
    hook._table = t
    assert hook.lambda_handler(ev, None)["decision"] == "deny"          # 재검증 몫도 상한이 있다


def test_postcheck_session_has_its_own_budget(hook):
    t, ev = _before(hook.BUDGET["postcheck"], session="postcheck")
    hook._table = t
    assert hook.lambda_handler(ev, None)["decision"] == "allow"
    t, ev = _before(hook.BUDGET["postcheck"] + 1, session="postcheck")
    hook._table = t
    assert hook.lambda_handler(ev, None)["decision"] == "deny"
