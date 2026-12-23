"""MySQL 세션 종료(kill_blocking_query)의 실행 직전 확인. 실제 DB · AWS 호출 없음.

실환경(2026-12-04): performance_schema 가 꺼진 Aurora MySQL 에서 승인한 세션 종료가 "현재 다른 세션을 blocking 하고
있지 않습니다" 로 건너뛰어졌다. 그 DB 에서는 performance_schema.data_lock_waits 가 늘 비어 있기 때문이다.
"""
import importlib.machinery
import importlib.util
import os
import sys
import types
from unittest import mock

import pytest

AI = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, AI)


def _stub(name):
    module = types.ModuleType(name)
    module.__spec__ = importlib.machinery.ModuleSpec(name, None)      # 뒤에 수집되는 테스트의 find_spec 이 실패하지 않게
    module.__path__ = []
    module.__getattr__ = lambda attribute: mock.MagicMock()
    return module


_MISSING = set()
for _top in ("psycopg2", "structlog"):
    try:
        if importlib.util.find_spec(_top) is None:
            _MISSING.add(_top)
    except ValueError:              # 다른 테스트 파일이 이미 스텁을 넣어 두었다
        pass
for _name in ("psycopg2", "psycopg2.sql", "psycopg2.extras", "psycopg2.extensions", "structlog"):
    if _name.split(".")[0] in _MISSING:
        sys.modules[_name] = _stub(_name)                       # 설치되지 않은 환경용 (DB 호출 없음)
if "strands" not in sys.modules and importlib.util.find_spec("strands") is None:
    _strands = types.ModuleType("strands")
    _strands.__spec__ = importlib.machinery.ModuleSpec("strands", None)
    _strands.tool = lambda fn: fn
    sys.modules.setdefault("strands", _strands)

from tools import mysql_action_tools as tools  # noqa: E402

FAKE_LOCK_ID = "tok"  # 가짜 액션 잠금 식별자

TRX = {"trx_id": "4242", "trx_state": "RUNNING", "trx_started": "2026-12-04 03:00:00", "trx_query": None,
       "trx_mysql_thread_id": 77, "trx_rows_locked": 3, "trx_tables_locked": 1}


class Cursor:
    """질의문의 한 조각으로 무엇을 묻는지 알아보고 준비한 행을 돌려준다. 실행한 문장을 모두 적어 둔다."""

    def __init__(self, *, trx=TRX, performance_schema=1, lock_waits=0, waiters=0, after_target=0):
        self.rows = {"WHERE trx_mysql_thread_id = %s": trx, "@@performance_schema": {"ps": performance_schema},
                     "performance_schema.data_lock_waits": {"cnt": lock_waits},
                     "trx_state = 'LOCK WAIT'": {"waiters": waiters, "after_target": after_target}}
        self.executed, self._next = [], None

    def execute(self, sql, params=None):
        self.executed.append(" ".join(sql.split()))
        self._next = next((row for fragment, row in self.rows.items() if fragment in sql), None)

    def fetchone(self):
        return self._next

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def run(cursor):
    connection = mock.MagicMock()
    connection.cursor.return_value = cursor
    released = []
    with mock.patch.object(tools, "require_action_allowed", return_value={"lock_token": FAKE_LOCK_ID, "db_identifier": "db-1"}), \
            mock.patch.object(tools, "_get_mysql_action_connection", return_value=connection), \
            mock.patch.object(tools, "_release_action_lock", lambda *a: released.append(a)):
        result = tools.kill_blocking_query(77, "approved incident step", approval_id="INC-1-S1")
    return result, released, [sql for sql in cursor.executed if sql.startswith("KILL")]


def test_with_performance_schema_the_lock_wait_pairs_decide():
    result, released, kills = run(Cursor(lock_waits=2))
    assert result["status"] == "success" and kills == ["KILL 77"] and released == []
    assert result["recheck"] == "performance_schema.data_lock_waits"
    result, released, kills = run(Cursor(lock_waits=0))
    assert result["status"] == "skipped" and kills == [] and len(released) == 1
    assert "blocking 하고 있지 않습니다" in result["message"] and result["recheck"] == "performance_schema.data_lock_waits"


def test_without_performance_schema_an_approved_kill_is_not_skipped_for_an_empty_table():
    """data_lock_waits 는 늘 비어 있다: 그 표를 근거로 "막고 있지 않다" 고 하지 않는다."""
    cursor = Cursor(performance_schema=0, lock_waits=0, waiters=2, after_target=2)
    result, released, kills = run(cursor)
    assert result["status"] == "success" and kills == ["KILL 77"] and released == []
    assert result["recheck"] == "information_schema.INNODB_TRX (performance_schema 꺼짐)"
    assert not any("data_lock_waits" in sql for sql in cursor.executed)


@pytest.mark.parametrize("change, words", [
    ({"trx": {**TRX, "trx_state": "LOCK WAIT"}, "waiters": 1, "after_target": 1}, "잠금을 기다리는 쪽"),
    ({"trx": {**TRX, "trx_rows_locked": 0, "trx_tables_locked": 0}, "waiters": 1, "after_target": 1}, "쥐고 있는 잠금이 없습니다"),
    ({"waiters": 0, "after_target": 0}, "지금 잠금을 기다리는 세션이 없습니다"),
    ({"waiters": 2, "after_target": 0}, "시작되기 전부터 기다리고"),
])
def test_without_performance_schema_the_kill_still_needs_the_necessary_conditions(change, words):
    result, released, kills = run(Cursor(performance_schema=0, **change))
    assert result["status"] == "skipped" and kills == [] and len(released) == 1, result
    assert words in result["message"] and "performance_schema 꺼짐" in result["recheck"]


def test_a_session_without_a_transaction_is_skipped_before_any_recheck():
    cursor = Cursor(trx=None)
    result, released, kills = run(cursor)
    assert result["status"] == "skipped" and kills == [] and len(released) == 1
    assert "활성 트랜잭션이 없습니다" in result["message"]
    assert not any("@@performance_schema" in sql for sql in cursor.executed)
