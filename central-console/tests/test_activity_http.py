"""central-console 활동 API 통합 회귀 — 실제 service.py/server.py 를 그대로 구동한다.

범위
  - GET /api/state 의 diagnostic_catalog 섹션(summary 286건)
  - GET /api/activities (목록)
  - GET /api/activities/<ACTION_ID> (상세 전체)
  - 미등록 404 / 미인증 401 / viewer 읽기 허용 / POST 실행 경로 없음 / 수정 권한 미확대
  - 카탈로그 root 선택: fixture root 실제 사용 여부, 잘못된 root 의 조용한 fallback 위험

배치
  최종 목적지는 각 edition 의 ``central-console/tests/test_activity_http.py`` 다. 경로를
  하드코딩하지 않고 아래 순서로 central-console 루트를 찾으므로, 단독 edition 배포본에서도
  그대로 동작한다.
    1) 환경변수 ``DBOPS_CONSOLE_ROOT``
    2) 이 파일의 상위 디렉터리 역탐색(tests/ 가 central-console 안에 있는 정상 배치)
    3) 상위 트리의 ``*/central-console`` 탐색(패치 번들에서 그대로 실행할 때)
  cross-edition 미러 비교는 다른 edition 이 함께 있는 통합 트리에서만 수행하고, 단독 배포본
  에서는 unavailable 로 skip 한다.

원칙
  - 공용 파일(dbops_console/*, web/*)은 읽기만 한다. 이 파일은 테스트만 추가한다.
  - repo fixture 는 임시 디렉터리로 독립 구성한다. 기존 HTTP 테스트가 실제 repo 의
    custom-metrics/monitoring-config.yaml 등을 요구해 실패한 방식을 쓰지 않는다
    (활동 API 와 무관한 state 섹션은 테스트 쪽에서 주입 대체한다).
  - fixture 카탈로그에는 revision marker 를 넣어 "어느 root 를 읽었는지"를 응답으로 확인한다.
  - 외부 호출 차단: loopback(127.0.0.1) 외 연결은 테스트가 즉시 실패시킨다.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest

# 공용 트리에 .pyc 를 새로 쓰지 않는다.
sys.dont_write_bytecode = True

ENV_CONSOLE_ROOT = "DBOPS_CONSOLE_ROOT"
CATALOG_REL = "data/diagnostic_action_catalog.json"
_MARKERS = ("dbops_console/service.py", "dbops_console/server.py",
            "dbops_console/diagnostic_catalog.py")


def _is_console_root(candidate: Path) -> bool:
    return all((candidate / rel).is_file() for rel in _MARKERS)


def _resolve_console_root() -> Path:
    here = Path(__file__).resolve()
    override = os.environ.get(ENV_CONSOLE_ROOT)
    if override:
        root = Path(override).expanduser().resolve()
        if not _is_console_root(root):
            raise RuntimeError(f"{ENV_CONSOLE_ROOT}={override} 는 central-console 루트가 아닙니다")
        return root
    for parent in here.parents:                       # 정상 배치: <edition>/central-console/tests
        if _is_console_root(parent):
            return parent
    for parent in here.parents[:6]:                   # 패치 번들에서 실행할 때
        for candidate in sorted(parent.glob("*/central-console")) + [parent / "central-console"]:
            if _is_console_root(candidate):
                return candidate.resolve()
    raise RuntimeError(
        "central-console 루트를 찾지 못했습니다. "
        f"{ENV_CONSOLE_ROOT} 로 경로를 지정하거나 central-console/tests/ 아래에서 실행하세요.")


CONSOLE_ROOT = _resolve_console_root()
EDITION_ROOT = CONSOLE_ROOT.parent


sys.path.insert(0, str(CONSOLE_ROOT))

from dbops_console import diagnostic_catalog as catalog_mod  # noqa: E402
from dbops_console.auth import Auth  # noqa: E402
from dbops_console.server import Server  # noqa: E402
from dbops_console.service import Service  # noqa: E402
from dbops_console.store import Store  # noqa: E402

LOGIN_PW = "Local-test-password-123"
EXPECTED_TOTAL = 286
CATALOG_NAME = "diagnostic_action_catalog.json"
FIXTURE_MARKER = "fixture-root-marker"
ENGINE_SAMPLES = {
    "mysql": "MY-TS-001-A01",
    "postgresql": "PG-TS-001-A01",
    "sqlserver": "SS-TS-001-A01",
    "oracle": "OR-TS-001-A01",
    "redis": "VK-TS-001-A01",
    "dynamodb": "DY-TS-001-A01",
}
EXTENSION_ID = "DY-TS-EXT-001-X01"


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ── 외부 호출 차단(loopback only) ───────────────────────────────────────
@pytest.fixture(autouse=True)
def block_external_sockets(monkeypatch):
    real_connect = socket.socket.connect
    real_create = socket.create_connection

    def allowed(address):
        host = address[0] if isinstance(address, tuple) else address
        return str(host) in ("127.0.0.1", "::1", "localhost")

    def guard_connect(self, address, *args, **kwargs):
        if not allowed(address):
            raise AssertionError(f"외부 연결 시도 차단: {address!r}")
        return real_connect(self, address, *args, **kwargs)

    def guard_create(address, *args, **kwargs):
        if not allowed(address):
            raise AssertionError(f"외부 연결 시도 차단: {address!r}")
        return real_create(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guard_connect)
    monkeypatch.setattr(socket, "create_connection", guard_create)


# ── repo fixture: 활동 카탈로그만 들어 있는 독립 디렉터리 ───────────────
@pytest.fixture(scope="module")
def catalog_source() -> Path:
    source = CONSOLE_ROOT / CATALOG_REL
    if not source.is_file():
        pytest.skip(f"이 배포본에 활동 카탈로그 데이터가 없습니다: {source}")
    return source


@pytest.fixture(scope="module")
def fixture_repo(tmp_path_factory, catalog_source) -> Path:
    """stage 데이터를 복사하고 revision 에만 marker 를 붙인다(items 는 그대로)."""
    repo = tmp_path_factory.mktemp("activity-repo")
    target = repo / "central-console" / CATALOG_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    doc = json.loads(catalog_source.read_text(encoding="utf-8"))
    doc["revision"] = f"{doc.get('revision')}+{FIXTURE_MARKER}"
    target.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return repo


# 활동 API 와 무관한 state 섹션은 테스트 쪽에서 대체한다(공용 파일은 수정하지 않는다).
STUB_SECTIONS = {
    "collection.read": {"tiers": {}, "daily": {}},
    "custom_scripts.catalog": {"scripts": []},
    "settings.catalog": {"settings": []},
    "targets.list_targets": [],
    "targets.catalog": {"engines": []},
    "ai_bridge.policy_sections": {"policies": []},
    "ai_bridge.runtime_requirements": {"requirements": []},
    "connections.read": {"connections": []},
}


class Client:
    def __init__(self, server, port, origin, store, repo):
        self.server, self.port, self.origin = server, port, origin
        self.store, self.repo = store, repo
        self.cookie = ""
        self.csrf = ""

    def request(self, method, path, doc=None, *, auth=True, csrf=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Origin": self.origin, "Content-Type": "application/json"}
        if auth and self.cookie:
            headers["Cookie"] = self.cookie
        if csrf and self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        conn.request(method, path, None if doc is None else json.dumps(doc), headers)
        response = conn.getresponse()
        status, raw_headers, raw = response.status, dict(response.getheaders()), response.read()
        conn.close()
        try:
            body = json.loads(raw)
        except ValueError:
            body = raw
        return status, body, raw_headers

    def login(self, role):
        status, doc, headers = self.request(
            "POST", "/api/login", {"username": role, "password": LOGIN_PW}, auth=False)
        assert status == 200, doc
        self.cookie = headers["Set-Cookie"].split(";")[0]
        self.csrf = doc["csrf_token"]
        return doc


def _start(repo: Path, tmp_path: Path):
    store = Store(tmp_path / "console.sqlite3", repo)
    auth = Auth(store)
    for role in ("admin", "viewer"):
        try:
            auth.add_user(role, LOGIN_PW, role)
        except Exception:
            pass
    app = Service(repo, store, live_enabled=True)
    server = Server(("127.0.0.1", 0), app, auth, CONSOLE_ROOT / "web", "http://127.0.0.1")
    port = server.server_address[1]
    origin = f"http://127.0.0.1:{port}"
    server.origin = origin
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return Client(server, port, origin, store, repo), server, thread


def _stubs():
    patches = []
    for dotted, value in STUB_SECTIONS.items():
        module, attribute = dotted.split(".")
        patches.append(mock.patch(f"dbops_console.{module}.{attribute}", return_value=value))
    for patch in patches:
        patch.start()
    return patches


@pytest.fixture
def console(fixture_repo, tmp_path):
    patches = _stubs()
    client, server, thread = _start(fixture_repo, tmp_path)
    try:
        client.login("admin")
        yield client
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        for patch in reversed(patches):
            patch.stop()


# ── 배치/이식성 ────────────────────────────────────────────────────────
def test_console_root_is_discovered_without_hardcoded_paths():
    assert _is_console_root(CONSOLE_ROOT)
    assert (CONSOLE_ROOT / "dbops_console" / "diagnostic_catalog.py").is_file()
    assert catalog_mod.__file__.startswith(str(CONSOLE_ROOT))


def test_console_root_env_override_is_honoured(monkeypatch):
    monkeypatch.setenv(ENV_CONSOLE_ROOT, str(CONSOLE_ROOT))
    assert _resolve_console_root() == CONSOLE_ROOT
    monkeypatch.setenv(ENV_CONSOLE_ROOT, str(CONSOLE_ROOT / "dbops_console"))
    with pytest.raises(RuntimeError):
        _resolve_console_root()


# ── 카탈로그 root 선택과 조용한 fallback 위험 ──────────────────────────
def test_data_path_selects_the_fixture_root(fixture_repo):
    resolved = catalog_mod.data_path(fixture_repo, env={})
    assert resolved.resolve() == (fixture_repo / "central-console" / CATALOG_REL).resolve()


def test_wrong_root_fails_closed_without_console_local_fallback(tmp_path, catalog_source):
    """잘못된 명시 root는 동봉 카탈로그로 대체하지 않고 미사용 상태를 반환한다."""
    bogus = tmp_path / "root-without-catalog"
    (bogus / "central-console" / "data").mkdir(parents=True)
    resolved = catalog_mod.data_path(bogus, env={})
    assert resolved.resolve() != catalog_source.resolve()
    assert resolved == bogus / catalog_mod.DATA_RELPATHS[0]
    assert not resolved.exists()
    section = catalog_mod.state_section(bogus, env={})
    assert section["status"] == "unavailable"
    assert section["items"] == []
    assert section["notes"]["error_code"] == "catalog_unavailable"
    assert str(bogus) not in json.dumps(section, ensure_ascii=False)


def test_env_override_beats_repo_root(fixture_repo, tmp_path, catalog_source):
    alternate = tmp_path / "alternate.json"
    alternate.write_text(catalog_source.read_text(encoding="utf-8"), encoding="utf-8")
    resolved = catalog_mod.data_path(fixture_repo, env={catalog_mod.DATA_ENV: str(alternate)})
    assert resolved == alternate
    doc = catalog_mod.state_section(fixture_repo,
                                    env={catalog_mod.DATA_ENV: str(alternate)})
    assert FIXTURE_MARKER not in str(doc["source"]["revision"])


# ── /api/state diagnostic_catalog 섹션 ──────────────────────────────────
def test_state_exposes_catalog_summary_of_286(console):
    status, doc, _ = console.request("GET", "/api/state")
    assert status == 200, doc
    section = doc["diagnostic_catalog"]
    assert section["status"] == "ok"
    assert len(section["items"]) == EXPECTED_TOTAL
    assert section["counts"]["total_entries"] == EXPECTED_TOTAL
    assert sum(section["counts"]["by_engine"].values()) == EXPECTED_TOTAL
    assert sum(section["counts"]["by_display_class"].values()) == EXPECTED_TOTAL
    assert section["notes"]["detail_endpoint"] == "/api/activities/{action_id}"
    assert Path(section["source"]["catalog_file"]).name == CATALOG_NAME


def test_state_reads_the_fixture_root_not_the_console_copy(console):
    section = console.request("GET", "/api/state")[1]["diagnostic_catalog"]
    assert FIXTURE_MARKER in str(section["source"]["revision"]), (
        "fixture repo 의 카탈로그를 읽어야 한다(repo 독립 구성 + root 선택 확인)")


def test_state_summary_items_carry_only_summary_fields(console):
    status, doc, _ = console.request("GET", "/api/state")
    assert status == 200
    items = doc["diagnostic_catalog"]["items"]
    for item in items[:20] + items[-20:]:
        assert set(item) == set(catalog_mod.SUMMARY_FIELDS)
        assert item["detail_endpoint"] == f"/api/activities/{item['action_id']}"
    assert len({item["action_id"] for item in items}) == EXPECTED_TOTAL


# ── GET /api/activities ────────────────────────────────────────────────
def test_activities_list_matches_state_section(console):
    status, listing, _ = console.request("GET", "/api/activities")
    assert status == 200, listing
    status, state, _ = console.request("GET", "/api/state")
    assert status == 200
    assert listing == state["diagnostic_catalog"]
    assert len(listing["items"]) == EXPECTED_TOTAL


def test_activities_list_is_read_only_and_stable(console):
    first = console.request("GET", "/api/activities")[1]
    second = console.request("GET", "/api/activities")[1]
    assert first == second
    assert console.store.changes() == []


# ── GET /api/activities/<ID> 상세 전체 ─────────────────────────────────
@pytest.mark.parametrize("engine_key, action_id", sorted(ENGINE_SAMPLES.items()))
def test_activity_detail_returns_full_item(console, engine_key, action_id):
    status, doc, _ = console.request("GET", f"/api/activities/{action_id}")
    assert status == 200, doc
    activity = doc["activity"]
    assert activity["action_id"] == action_id
    assert activity["engine_key"] == engine_key
    assert activity["detail_endpoint"] == f"/api/activities/{action_id}"
    for field in ("engine", "case_id", "case_title", "title", "action", "entry_kind",
                  "support", "historical_support", "render_kind", "source_slides",
                  "metric_ids", "evidence", "limitations", "reason"):
        assert field in activity, field
    assert set(activity["support"]) >= {"display_class", "display_label_ko", "raw_stage",
                                        "is_live_judgement", "source"}


def test_activity_detail_is_superset_of_summary_row(console):
    action_id = ENGINE_SAMPLES["mysql"]
    listing = console.request("GET", "/api/activities")[1]
    row = next(item for item in listing["items"] if item["action_id"] == action_id)
    activity = console.request("GET", f"/api/activities/{action_id}")[1]["activity"]
    for key, value in row.items():
        assert activity[key] == value, key
    assert set(activity) > set(row)


def test_extension_activity_is_served(console):
    status, doc, _ = console.request("GET", f"/api/activities/{EXTENSION_ID}")
    assert status == 200, doc
    assert doc["activity"]["action_id"] == EXTENSION_ID


def test_every_listed_activity_has_a_detail(console):
    listing = console.request("GET", "/api/activities")[1]
    sample = listing["items"][::37]
    assert len(sample) >= 7
    for item in sample:
        status, doc, _ = console.request("GET", item["detail_endpoint"])
        assert status == 200, (item["action_id"], doc)
        assert doc["activity"]["action_id"] == item["action_id"]


# ── 미등록 / 형식 오류 ─────────────────────────────────────────────────
@pytest.mark.parametrize("action_id, code", [
    ("MY-TS-999-A99", "activity_not_found"),
    ("NOPE", "activity_not_found"),
    ("my-ts-001-a01", "activity_not_found"),
])
def test_unknown_activity_is_404(console, action_id, code):
    status, doc, _ = console.request("GET", f"/api/activities/{action_id}")
    assert status == 404, doc
    assert doc["error"]["code"] == code


@pytest.mark.parametrize("path", [
    "/api/activities/MY%20TS",
    "/api/activities/" + "A" * 101,
    "/api/activities/MY-TS-001-A01/extra",
    "/api/activities/",
])
def test_malformed_activity_paths_are_404(console, path):
    status, doc, _ = console.request("GET", path)
    assert status == 404, doc
    assert doc["error"]["code"] in ("not_found", "activity_not_found")


# ── 미인증 401 ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", [
    "/api/state", "/api/activities", f"/api/activities/{ENGINE_SAMPLES['mysql']}"])
def test_unauthenticated_requests_are_401(console, path):
    status, doc, _ = console.request("GET", path, auth=False)
    assert status == 401, doc
    assert doc["error"]["code"] == "unauthorized"


def test_expired_or_bogus_cookie_is_401(console):
    console.cookie = "dbops_session=" + "0" * 64
    status, doc, _ = console.request("GET", "/api/activities")
    assert status == 401, doc


# ── viewer 읽기 허용 / 수정 권한 미확대 ────────────────────────────────
def test_viewer_can_read_activities(console):
    console.login("viewer")
    status, listing, _ = console.request("GET", "/api/activities")
    assert status == 200, listing
    assert len(listing["items"]) == EXPECTED_TOTAL
    status, doc, _ = console.request(
        "GET", f"/api/activities/{ENGINE_SAMPLES['postgresql']}")
    assert status == 200, doc


@pytest.mark.parametrize("path, payload", [
    ("/api/changes", {"section": "intervals", "payload": {}, "reason": "활동 목록 확인"}),
    ("/api/refresh", {}),
])
def test_viewer_still_cannot_mutate(console, path, payload):
    console.login("viewer")
    status, doc, _ = console.request("POST", path, payload)
    assert status == 403, doc
    assert doc["error"]["code"] == "forbidden"


# ── POST 실행 경로 없음 ────────────────────────────────────────────────
@pytest.mark.parametrize("method, path", [
    ("POST", "/api/activities"),
    ("POST", f"/api/activities/{ENGINE_SAMPLES['mysql']}"),
    ("POST", f"/api/activities/{ENGINE_SAMPLES['mysql']}/execute"),
    ("POST", f"/api/activities/{ENGINE_SAMPLES['mysql']}/approve"),
])
def test_activity_api_has_no_execution_route(console, method, path):
    status, doc, _ = console.request(method, path, {})
    assert status == 404, doc
    assert doc["error"]["code"] == "not_found"


def test_reads_do_not_change_revision_or_audit_trail(console):
    before_revision = console.request("GET", "/api/state")[1]["revision"]
    before_audit = len(console.store.audits())
    console.request("GET", "/api/activities")
    console.request("GET", f"/api/activities/{ENGINE_SAMPLES['oracle']}")
    console.request("POST", f"/api/activities/{ENGINE_SAMPLES['oracle']}", {})
    after = console.request("GET", "/api/state")[1]
    assert after["revision"] == before_revision
    assert len(console.store.audits()) == before_audit
    assert after["changes"] == []


def test_catalog_file_is_never_written(console, fixture_repo, catalog_source):
    data_file = fixture_repo / "central-console" / CATALOG_REL
    before = (sha256(data_file), data_file.stat().st_size)
    console_before = sha256(catalog_source)
    console.request("GET", "/api/state")
    console.request("GET", "/api/activities")
    console.request("GET", f"/api/activities/{ENGINE_SAMPLES['dynamodb']}")
    console.request("POST", "/api/activities", {"action_id": ENGINE_SAMPLES["dynamodb"]})
    assert (sha256(data_file), data_file.stat().st_size) == before
    assert sha256(catalog_source) == console_before, "콘솔 트리의 원본도 변하지 않아야 한다"


# ── 데이터 파일 없음(fail-closed, 정상으로 위장하지 않음) ───────────────
def test_missing_catalog_is_reported_not_hidden(tmp_path, monkeypatch):
    monkeypatch.setenv(catalog_mod.DATA_ENV, str(tmp_path / "absent.json"))
    patches = _stubs()
    client, server, thread = _start(tmp_path, tmp_path)
    try:
        client.login("admin")
        status, doc, _ = client.request("GET", "/api/state")
        assert status == 200, doc
        section = doc["diagnostic_catalog"]
        assert section["status"] == "unavailable"
        assert section["items"] == [] and section["counts"] == {}
        assert "error" in section["notes"] and catalog_mod.DATA_ENV in section["notes"]["hint"]
        status, doc, _ = client.request("GET", "/api/activities")
        assert status == 200 and doc["status"] == "unavailable"
        status, doc, _ = client.request(
            "GET", f"/api/activities/{ENGINE_SAMPLES['mysql']}")
        assert status == 503, doc
        assert doc["error"]["code"] == "catalog_unavailable"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        for patch in reversed(patches):
            patch.stop()


# ── 서버는 loopback 에만 바인딩된다 ────────────────────────────────────
def test_server_binds_loopback_only(console):
    assert console.server.server_address[0] == "127.0.0.1"
    assert console.origin.startswith("http://127.0.0.1:")
