"""Reject malformed model results before SQLite writes; fake backends only."""
import json
from pathlib import Path
import sys
from unittest.mock import Mock
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dbops_console.errors import ConsoleError
from dbops_console.service import Service
from dbops_console.store import Store
USER = {"name": "admin", "role": "admin"}
BACKEND_METHODS = ["diagnose", "diagnose_fleet", "targets"]

def setup_app(tmp_path, value):
    """실제 작업 트리가 아니라 tmp 저장소를 repo 로 쓴다(단위시험이 트리를 건드리지 않게)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    store = Store(tmp_path / "state" / "console.sqlite3", repo)
    backend = Mock(spec_set=BACKEND_METHODS)
    backend.diagnose.return_value = value
    backend.diagnose_fleet.return_value = value
    return Service(repo, store, live_enabled=True, diagnosis_backend=backend), store

def request(scope):
    return ({"scope": "fleet", "engine": "all", "question": "현재 상태"}
            if scope == "fleet" else {"target_id": "mysql-a", "question": "현재 상태"})

def assert_refused(app, store, scope, code="diagnosis_invalid_result"):
    with pytest.raises(ConsoleError) as caught:
        app.diagnose(USER, request(scope))
    assert caught.value.status == 502
    assert caught.value.code == code
    assert "private-marker" not in caught.value.message
    assert "not-for-browser" not in caught.value.message
    assert store.diagnoses() == []
    with store.transaction() as db:
        assert db.execute(
            "SELECT count(*) FROM audit WHERE event='diagnosis_recorded'").fetchone()[0] == 0
    return caught.value

@pytest.mark.parametrize("scope", ["target", "fleet"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), object()])
def test_invalid_nested_values_are_safe_502_and_never_persisted(tmp_path, scope, bad):
    app, store = setup_app(tmp_path, {"status": "ok", "private-marker": "not-for-browser",
                                      "evidence": [{"value": bad}]})
    assert_refused(app, store, scope)

@pytest.mark.parametrize("scope", ["target", "fleet"])
@pytest.mark.parametrize("bad", [None, [], "private-not-for-browser"])
def test_non_object_backend_result_is_safe_502(tmp_path, scope, bad):
    app, store = setup_app(tmp_path, bad)
    assert_refused(app, store, scope)

@pytest.mark.parametrize("scope", ["target", "fleet"])
@pytest.mark.parametrize("shape", ["non_string_key", "tuple_value", "bool_key"])
def test_values_that_change_shape_when_serialized_are_refused(tmp_path, scope, shape):
    """json.dumps 가 조용히 형태를 바꾸는 값은 저장본과 응답본이 달라지므로 거부한다."""
    payloads = {
        "non_string_key": {"status": "ok", "private-marker": "not-for-browser",
                           "evidence": {1: "first"}},
        "tuple_value": {"status": "ok", "private-marker": "not-for-browser",
                        "evidence": ("a", "b")},
        "bool_key": {"status": "ok", "private-marker": "not-for-browser",
                     "evidence": {True: 1}},
    }
    app, store = setup_app(tmp_path, payloads[shape])
    assert_refused(app, store, scope)

@pytest.mark.parametrize("scope", ["target", "fleet"])
def test_circular_reference_is_refused_not_a_crash(tmp_path, scope):
    cyclic = {"status": "ok", "private-marker": "not-for-browser"}
    cyclic["self"] = cyclic
    app, store = setup_app(tmp_path, cyclic)
    assert_refused(app, store, scope)

@pytest.mark.parametrize("scope", ["target", "fleet"])
def test_deeply_nested_result_is_refused_not_a_crash(tmp_path, scope):
    """직렬화가 재귀 한도를 넘기는 결과도 ConsoleError 로만 나와야 한다."""
    deep = cursor = {"status": "ok", "private-marker": "not-for-browser"}
    for _ in range(20000):
        cursor["n"] = {}
        cursor = cursor["n"]
    app, store = setup_app(tmp_path, deep)
    assert_refused(app, store, scope)

@pytest.mark.parametrize("scope", ["target", "fleet"])
def test_finite_and_missing_values_round_trip_unchanged(tmp_path, scope):
    value = {"status": "partial", "evidence": [{"value": None}, {"value": 2.5}],
             "criteria": {"condition_id": "cpu_high"}}
    app, store = setup_app(tmp_path, value)
    saved = app.diagnose(USER, request(scope))
    assert saved["result"] == value
    assert saved["scope"] == scope
    assert saved["condition_id"] == ("cpu_high" if scope == "fleet" else None)
    assert saved["target_id"] == (None if scope == "fleet" else "mysql-a")
    assert saved["report_only"] is True
    stored = store.diagnoses()[0]
    assert stored["result"] == value
    assert stored["condition_id"] == saved["condition_id"]
    json.dumps(saved, allow_nan=False)

@pytest.mark.parametrize("scope", ["target", "fleet"])
def test_existing_size_guard_is_preserved(tmp_path, scope):
    app, store = setup_app(tmp_path, {"status": "ok", "answer": "x" * (512 * 1024),
                                      "criteria": {"condition_id": "cpu_high"}})
    assert_refused(app, store, scope, code="diagnosis_too_large")
