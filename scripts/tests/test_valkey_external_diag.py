#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""custom-metrics/redis/optional-external-diagnostics/valkey_external_diag.py 오프라인 검증.

실제 Valkey/ElastiCache/AWS 에 접속하지 않는다. 소켓 대신 바이트 큐를 돌려주는 가짜 transport 를
주입하여 RESP 파서 엣지케이스, 읽기전용 allowlist, 상한/가드, 집계 결과, 기본 비활성 보호장치,
출력 포맷(민감정보 미노출)을 검증한다. 전부 정적/오프라인/mock 검증이며 실환경 검증이 아니다.
"""
import io
import os
import re
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
MOD_DIR = os.path.join(ROOT, "custom-metrics", "redis", "optional-external-diagnostics")
sys.path.insert(0, MOD_DIR)

import valkey_external_diag as D  # noqa: E402

PASS, FAIL = [], []


def ok(name):
    PASS.append(name)
    print("  PASS  %s" % name)


def bad(name, detail=""):
    FAIL.append(name)
    print("  FAIL  %s" % name)
    if detail:
        print("        %s" % detail)


class FakeTransport(object):
    """보낸 명령을 기록하고, 큐에 넣어둔 바이트를 chunk 단위로 돌려준다."""

    def __init__(self, replies=b"", chunk=65536):
        self.sent = []
        self.data = replies
        self.chunk = chunk
        self.closed = False

    def sendall(self, payload):
        self.sent.append(payload.decode("utf-8", "replace"))

    def recv(self, _n):
        if not self.data:
            return b""
        out, self.data = self.data[: self.chunk], self.data[self.chunk:]
        return out

    def close(self):
        self.closed = True

    def argv_list(self):
        out = []
        for raw in self.sent:
            parts = raw.split("\r\n")
            out.append([p for i, p in enumerate(parts) if p and not p.startswith(("*", "$"))])
        return out


def client(replies, chunk=65536, **kw):
    t = FakeTransport(replies, chunk)
    return D.RespClient(t, **kw), t


# ---------------------------------------------------------------------------
def test_resp_parser():
    print("== P1 RESP2 파서 엣지케이스")
    cases = [
        (b"+OK\r\n", "OK"),
        (b":42\r\n", 42),
        (b":-1\r\n", -1),
        (b"$5\r\nhello\r\n", "hello"),
        (b"$0\r\n\r\n", ""),
        (b"$-1\r\n", None),
        (b"*-1\r\n", None),
        (b"*0\r\n", []),
        (b"*2\r\n$3\r\nfoo\r\n:7\r\n", ["foo", 7]),
        (b"*2\r\n*2\r\n:1\r\n:2\r\n$-1\r\n", [[1, 2], None]),
        (b"$12\r\nline1\r\nline2\r\n", "line1\r\nline2"),  # 벌크 내부 CRLF
    ]
    fails = []
    for raw, expect in cases:
        c, _ = client(raw)
        got = c.read_reply()
        if got != expect:
            fails.append((raw, got, expect))
    if fails:
        bad("P1 기본 타입 파싱", str(fails[:3]))
    else:
        ok("P1 단순/정수/벌크/nil벌크/nil배열/빈배열/중첩/CRLF포함벌크 %d케이스 파싱" % len(cases))

    c, _ = client(b"-WRONGTYPE nope\r\n")
    r = c.read_reply()
    if isinstance(r, D.DiagError) and "WRONGTYPE" in str(r):
        ok("P1 에러 응답은 예외를 던지지 않고 DiagError 값으로 반환(부분 degrade 가능)")
    else:
        bad("P1 에러 응답 처리", repr(r))

    # 1바이트씩 끊어서 전달 — 버퍼 경계 처리
    c, _ = client(b"*2\r\n$3\r\nfoo\r\n$3\r\nbar\r\n", chunk=1)
    if c.read_reply() == ["foo", "bar"]:
        ok("P1 1바이트 chunk 로 쪼개진 스트림도 동일 결과(소켓 경계 무관)")
    else:
        bad("P1 chunk 경계")

    for raw, label in ((b"$10\r\nshort\r\n", "벌크 길이 미달"),
                       (b"*3\r\n:1\r\n", "배열 요소 부족"),
                       (b"", "응답 없음")):
        c, _ = client(raw)
        try:
            c.read_reply()
            bad("P1 절단 응답 감지(%s)" % label)
        except D.DiagError:
            ok("P1 절단 응답 → DiagError (%s)" % label)
        except Exception as exc:
            bad("P1 절단 응답(%s) 예외 종류" % label, repr(exc))

    c, _ = client(b"@bogus\r\n")
    try:
        c.read_reply()
        bad("P1 알 수 없는 RESP 타입 거부")
    except D.DiagError:
        ok("P1 알 수 없는 RESP 타입 → DiagError")

    c, _ = client(b"$100000\r\n" + b"x" * 100000 + b"\r\n", max_reply_bytes=4096)
    try:
        c.read_reply()
        bad("P1 응답 바이트 상한")
    except D.DiagError as exc:
        ok("P1 응답 바이트 상한 초과 → DiagError (%s)" % str(exc)[:40])

    c, _ = client(b"*%d\r\n" % (D.HARD_ROWS_MAX * 64))
    try:
        c.read_reply()
        bad("P1 과대 배열 길이 거부")
    except D.DiagError:
        ok("P1 과대 배열 길이(> HARD_ROWS_MAX*32) 거부")


def test_allowlist():
    print("== P2 읽기전용 allowlist (쓰기·관리 명령 전송 차단)")
    refused = [
        ("CONFIG", "SET", "maxmemory", "0"), ("CONFIG", "REWRITE"), ("CONFIG", "RESETSTAT"),
        ("CLIENT", "KILL", "ID", "1"), ("CLIENT", "PAUSE", "100"), ("CLIENT", "NO-EVICT", "on"),
        ("LATENCY", "RESET"), ("ACL", "SETUSER", "x"), ("ACL", "DELUSER", "x"),
        ("DEBUG", "SLEEP", "1"), ("FLUSHALL",), ("FLUSHDB",), ("KEYS", "*"), ("SCAN", "0"),
        ("SHUTDOWN",), ("SLAVEOF", "NO", "ONE"), ("REPLICAOF", "NO", "ONE"), ("SET", "k", "v"),
        ("DEL", "k"), ("MEMORY", "PURGE"), ("SCRIPT", "FLUSH"), ("INFO", "ALL"), ("INFO",),
    ]
    leaks = []
    for argv in refused:
        try:
            D.assert_allowed(argv)
            leaks.append(argv)
        except D.CommandRefused:
            pass
    if leaks:
        bad("P2 차단되지 않은 명령", str(leaks))
    else:
        ok("P2 쓰기/관리/키순회/비allowlist 명령 %d종 전부 전송 거부" % len(refused))

    allowed = [("INFO", "server"), ("LATENCY", "LATEST"), ("LATENCY", "HISTORY", "command"),
               ("CLIENT", "LIST"), ("ACL", "LOG", "10"), ("CONFIG", "GET", "maxclients")]
    bad_ones = []
    for argv in allowed:
        try:
            D.assert_allowed(argv)
        except D.CommandRefused as exc:
            bad_ones.append((argv, str(exc)))
    if bad_ones:
        bad("P2 허용 명령이 거부됨", str(bad_ones))
    else:
        ok("P2 허용된 읽기 명령 6종만 통과 (NOSCRIPT 라서 Lua 로는 불가능한 영역)")

    sub_refused = [("CONFIG", "GET", "requirepass"), ("CONFIG", "GET", "*"),
                   ("LATENCY", "HISTORY", "../etc"), ("LATENCY", "HISTORY", "A" * 40),
                   ("ACL", "LOG", "RESET"), ("ACL", "LOG", str(D.HARD_ROWS_MAX + 1))]
    leaks = []
    for argv in sub_refused:
        try:
            D.assert_allowed(argv)
            leaks.append(argv)
        except D.CommandRefused:
            pass
    if leaks:
        bad("P2 인자 검증 누락", str(leaks))
    else:
        ok("P2 인자 검증: CONFIG GET 비allowlist/와일드카드, 이벤트명 패턴 위반, ACL LOG RESET·과대 count 거부")

    c, t = client(b"+OK\r\n")
    try:
        c.command("FLUSHALL")
        bad("P2 RespClient.command 가 allowlist 를 우회")
    except D.CommandRefused:
        if not t.sent:
            ok("P2 거부 시 소켓으로 아무 바이트도 전송되지 않음")
        else:
            bad("P2 거부 후 전송 발생", str(t.sent))


def test_aggregations():
    print("== P3 집계 (IP/키/사용자명 미노출, 상위 N 가드)")
    cl = "\n".join([
        "id=1 addr=10.0.1.5:51000 laddr=10.0.0.2:6379 fd=8 name=app-writer age=120 idle=0 flags=N db=0 "
        "sub=0 psub=0 ssub=0 multi=-1 watch=0 qbuf=26 qbuf-free=20448 argv-mem=10 multi-mem=0 "
        "tot-net-in=100 tot-net-out=200 rbs=1024 rbp=0 obl=0 oll=0 omem=2097152 tot-mem=2100000 events=r cmd=set resp=2",
        "id=2 addr=10.0.1.6:51002 laddr=10.0.0.2:6379 fd=9 name= age=5000 idle=4000 flags=N db=0 "
        "sub=0 psub=0 ssub=0 multi=3 watch=7 qbuf=0 qbuf-free=0 argv-mem=0 multi-mem=0 "
        "tot-net-in=1 tot-net-out=1 rbs=1024 rbp=0 obl=0 oll=0 omem=0 tot-mem=20512 events=r cmd=client|list resp=2",
        "id=3 addr=10.0.1.7:51004 laddr=10.0.0.2:6379 fd=10 name=app-writer age=9 idle=1 flags=S db=0 "
        "sub=0 psub=0 ssub=0 multi=-1 watch=0 qbuf=1 qbuf-free=0 argv-mem=0 multi-mem=0 "
        "tot-net-in=1 tot-net-out=1 rbs=1024 rbp=0 obl=0 oll=0 omem=512 tot-mem=1000 events=r cmd=psync resp=2",
    ])
    agg = D.aggregate_client_list(cl, omem_warn_bytes=1 << 20)
    expect = {
        ("clients_scraped", None): 3,
        ("clients_max_age_seconds", None): 5000.0,
        ("clients_max_idle_seconds", None): 4000.0,
        ("clients_max_omem_bytes", None): 2097152.0,
        ("clients_max_tot_mem_bytes", None): 2100000.0,
        ("clients_max_multi_queued", None): 3.0,
        ("clients_max_watched_keys", None): 7.0,
        ("clients_over_omem_threshold", None): 1,
        ("clients_distinct_names", None): 2,
        ("clients_distinct_last_cmds", None): 3,
        ("clients_by_last_cmd", "client"): 1,
    }
    diff = {k: (agg.get(k), v) for k, v in expect.items() if agg.get(k) != v}
    if diff:
        bad("P3 CLIENT LIST 집계", str(diff))
    else:
        ok("P3 CLIENT LIST: 연결 3건, max age/idle/omem/multi/watch, omem 임계 초과 1건, 명령명 라벨 집계")
    # 리드 검토 반영: name= 은 애플리케이션 자유 문자열이므로 _san() 을 거쳐도 익명화가 아니다.
    name_labels = [k for k in agg if k[0] == "clients_by_name"]
    if not name_labels:
        ok("P3 기본값에서는 name 파생 라벨을 내보내지 않음 (distinct 개수만 집계)")
    else:
        bad("P3 name 파생 라벨 노출", str(name_labels))
    allowed = D.aggregate_client_list(cl, omem_warn_bytes=1 << 20, name_allowlist=("app-writer",))
    if allowed.get(("clients_by_name", "app-writer")) == 2 \
            and allowed.get(("clients_by_name", "unnamed")) == 1 \
            and not [k for k in allowed if k[0] == "clients_by_name" and k[1] not in ("app-writer", "unnamed")]:
        ok("P3 --name-allowlist 통과 이름만 라벨 노출, 미허용은 other/unnamed 로 합산")
    else:
        bad("P3 name allowlist", str({k: v for k, v in allowed.items() if k[0] == "clients_by_name"}))
    other = D.aggregate_client_list(
        cl.replace("name=app-writer", "name=secret-tenant-42"), name_allowlist=("app-writer",))
    if other.get(("clients_by_name", "other")) == 2 and "secret" not in D.render_prom("a", other):
        ok("P3 미허용 이름은 원문·파생형 모두 노출되지 않고 other 로만 집계")
    else:
        bad("P3 미허용 이름 처리", str({k: v for k, v in other.items() if k[0] == "clients_by_name"}))
    cmd_odd = D.aggregate_client_list(
        "id=9 addr=1.2.3.4:1 name= age=1 idle=0 flags=N cmd=WEIRD;rm$ -rf omem=0 tot-mem=0")
    if cmd_odd.get(("clients_by_last_cmd", "other")) == 1:
        ok("P3 명령명 라벨 형식 검증 — 허용 형식 밖은 other 로 치환")
    else:
        bad("P3 명령명 라벨 검증", str({k: v for k, v in cmd_odd.items() if k[0] == "clients_by_last_cmd"}))
    rendered = D.render_prom("prod0", agg)
    leak = re.findall(r"10\.0\.\d+\.\d+", rendered)
    if leak:
        bad("P3 클라이언트 IP 노출", str(leak[:3]))
    else:
        ok("P3 출력에 클라이언트 IP/laddr 문자열 없음 (집계값만)")

    latest = [["command", 1760000000, 12, 300], ["expire-cycle", 1760000001, 4, 40]]
    hist = {"command": [[1760000000, 12], [1760000030, 300], [1760000060, 7]]}
    la = D.aggregate_latency(latest, hist)
    if (la.get(("latency_events", None)) == 2
            and la.get(("latency_event_max_ms", "command")) == 300
            and la.get(("latency_history_samples", "command")) == 3
            and la.get(("latency_history_max_ms", "command")) == 300
            and la.get(("latency_history_span_seconds", "command")) == 60):
        ok("P3 LATENCY LATEST/HISTORY: 이벤트 2종, 이력 3샘플, max 300ms, span 60s (Lua 불가 영역)")
    else:
        bad("P3 LATENCY 집계", str(la))

    acl = [
        ["count", 3, "reason", "auth", "context", "toplevel", "object", "AUTH", "username", "svc_a",
         "age-seconds", "12.5", "client-info", "id=5 addr=10.0.9.9:1"],
        ["count", 1, "reason", "command", "context", "lua", "object", "flushall", "username", "svc_b",
         "age-seconds", "2.0", "client-info", "id=6 addr=10.0.9.8:1"],
        ["count", 1, "reason", "auth", "context", "toplevel", "object", "AUTH", "username", "svc_a",
         "age-seconds", "1.0", "client-info", "id=7 addr=10.0.9.7:1"],
    ]
    aa = D.aggregate_acl_log(acl)
    if (aa.get(("acl_log_entries", None)) == 3 and aa.get(("acl_log_by_reason", "auth")) == 2
            and aa.get(("acl_log_by_context", "lua")) == 1
            and aa.get(("acl_log_distinct_users", None)) == 2
            and aa.get(("acl_log_max_age_seconds", None)) == 12.5):
        ok("P3 ACL LOG: 3건, 사유별(auth=2)·컨텍스트별 집계, 사용자 수만(이름 미노출)")
    else:
        bad("P3 ACL LOG 집계", str(aa))
    rendered = D.render_prom("prod0", aa)
    if "svc_a" not in rendered and "svc_b" not in rendered and "flushall" not in rendered:
        ok("P3 출력에 ACL 사용자명/객체명 없음")
    else:
        bad("P3 ACL 민감정보 노출", rendered)

    cfg = D.aggregate_config(["maxclients", "65000"])
    cfg.update(D.aggregate_config(["maxmemory-policy", "volatile-lru"]))
    cfg.update(D.aggregate_config(["requirepass", "hunter2"]))
    if (cfg.get(("config_value", "maxclients")) == 65000.0
            and cfg.get(("config_info", "maxmemory_policy__volatile_lru")) == 1
            and not any("hunter2" in str(k) for k in cfg)):
        ok("P3 CONFIG GET: 숫자형은 값, 문자형은 라벨 플래그, 비allowlist 키(requirepass)는 무시")
    else:
        bad("P3 CONFIG 집계", str(cfg))


def _encode(reply):
    """파이썬 값 → RESP2 바이트 (테스트 픽스처 생성용)."""
    if reply is None:
        return b"$-1\r\n"
    if isinstance(reply, D.DiagError):
        return b"-ERR " + str(reply).encode() + b"\r\n"
    if isinstance(reply, bool):
        raise TypeError("bool unsupported")
    if isinstance(reply, int):
        return b":%d\r\n" % reply
    if isinstance(reply, float):
        return _encode(str(reply))
    if isinstance(reply, str):
        b = reply.encode("utf-8")
        return b"$%d\r\n" % len(b) + b + b"\r\n"
    if isinstance(reply, list):
        return b"*%d\r\n" % len(reply) + b"".join(_encode(x) for x in reply)
    raise TypeError(type(reply))


class Args(object):
    max_events = 4
    max_rows = 50
    omem_warn_bytes = 1 << 20
    client_list = True


def test_collect_and_caps():
    print("== P4 collect() 종단 경로 · degrade · 상한")
    replies = [
        [["command", 1760000000, 12, 300]],           # LATENCY LATEST
        [[1760000000, 12], [1760000060, 300]],        # LATENCY HISTORY command
        "id=1 addr=10.0.1.5:51000 name=app age=1 idle=0 flags=N omem=0 tot-mem=100 qbuf=1 multi=-1 watch=0 cmd=get",
        [["count", 1, "reason", "key", "context", "toplevel", "username", "u", "age-seconds", "1"]],
        ]
    replies += [["maxclients", "65000"]] + [D.DiagError("unknown param")] * (len(D.CONFIG_ALLOWLIST) - 1)
    c, t = client(b"".join(_encode(r) for r in replies))
    metrics = D.collect(c, Args())
    caps = {k[0]: v for k, v in metrics.items() if k[0].startswith("cap_")}
    if caps == {"cap_latency": 1, "cap_clients": 1, "cap_acl": 1, "cap_config": 1}:
        ok("P4 4개 수집기 전부 cap=1, 집계 %d종" % len(metrics))
    else:
        bad("P4 cap 플래그", str(caps))
    argvs = t.argv_list()
    sent_heads = sorted({" ".join(a[:2]).upper() for a in argvs})
    if sent_heads == ["ACL LOG", "CLIENT LIST", "CONFIG GET", "LATENCY HISTORY", "LATENCY LATEST"]:
        ok("P4 전송 명령 집합 = %s (키 접근·쓰기 0건)" % sent_heads)
    else:
        bad("P4 전송 명령 집합", str(sent_heads))
    acl_counts = [a[2] for a in argvs if a[0].upper() == "ACL"]
    if acl_counts == ["50"]:
        ok("P4 ACL LOG count 는 --max-rows(50) 로 제한되어 전송")
    else:
        bad("P4 ACL LOG count 상한", str(acl_counts))

    # 전부 에러 응답 → 예외 없이 cap=0
    errs = [D.DiagError("NOPERM")] * (4 + len(D.CONFIG_ALLOWLIST))
    c, _ = client(b"".join(_encode(e) for e in errs))
    metrics = D.collect(c, Args())
    caps = {k[0]: v for k, v in metrics.items() if k[0].startswith("cap_")}
    if caps == {"cap_latency": 0, "cap_clients": 0, "cap_acl": 0, "cap_config": 0} and len(metrics) == 4:
        ok("P4 전 명령 거부(ElastiCache/ACL 제한 가정) → 예외 없이 cap_*=0 만 출력")
    else:
        bad("P4 전면 degrade", str(metrics))

    # LATENCY HISTORY 이벤트 수 상한
    many = [[["ev-%d" % i, 1760000000, 1, 2] for i in range(12)]]
    many += [[[1760000000, 1]]] * 12
    c, t = client(b"".join(_encode(r) for r in many))
    args = Args()
    args.max_events = 3
    args.client_list = False
    errbuf = io.StringIO()
    old_err = sys.stderr
    sys.stderr = errbuf
    try:
        metrics = D.collect(c, args)
    finally:
        sys.stderr = old_err
    hist_calls = [a for a in t.argv_list() if " ".join(a[:2]).upper() == "LATENCY HISTORY"]
    if len(hist_calls) == 3:
        ok("P4 LATENCY HISTORY 호출이 --max-events(3) 로 제한됨 (이벤트 12종 중 3종)")
    else:
        bad("P4 이벤트 수 상한", str(len(hist_calls)))
    if not any(a[0].upper() == "CLIENT" for a in t.argv_list()):
        ok("P4 --client-list 미지정 시 CLIENT LIST 미전송(기본 제외, O(연결수) 비용 회피)")
    else:
        bad("P4 client-list 기본 제외")
    # 픽스처가 CONFIG GET 응답을 주지 않아 연결이 중간에 끊긴 상황을 재현한다.
    if metrics.get(("cap_latency", None)) == 1 and metrics.get(("cap_config", None)) == 0 \
            and "degraded" in errbuf.getvalue():
        ok("P4 수집 중 연결 끊김/프로토콜 오류는 해당 섹션만 cap=0, 앞서 모은 지표는 보존")
    else:
        bad("P4 섹션 단위 격리", str({k: v for k, v in metrics.items() if k[0].startswith("cap_")}))


def test_cli_guards():
    print("== P5 기본 비활성 · CLI 가드 · 출력")

    def forbidden_connect(*a, **k):
        raise AssertionError("connect 가 호출되면 안 된다")

    err = io.StringIO()
    old = sys.stderr
    sys.stderr = err
    try:
        rc = D.main([], connect_fn=forbidden_connect)
        rc_host = D.main(["--enable"], connect_fn=forbidden_connect)
        rc_many = D.main(["--enable"] + sum([["--host", "h%d" % i] for i in range(6)], []),
                         connect_fn=forbidden_connect)
    finally:
        sys.stderr = old
    if rc == 3 and "disabled" in err.getvalue():
        ok("P5 --enable 없이 실행 → 종료코드 3, 소켓 미개방 (기본 비활성 보호장치)")
    else:
        bad("P5 기본 비활성", "rc=%s msg=%s" % (rc, err.getvalue()[:80]))
    if rc_host == 2:
        ok("P5 --host 누락 → 종료코드 2")
    else:
        bad("P5 --host 검증", str(rc_host))
    if rc_many == 2:
        ok("P5 대상 %d개 초과 → 종료코드 2 (대상 수 상한)" % D.HARD_TARGETS_MAX)
    else:
        bad("P5 대상 수 상한", str(rc_many))

    captured = {}

    def fake_connect(host, port, timeout, use_tls, password, user):
        captured["timeout"] = timeout
        replies = [[["command", 1760000000, 1, 2]], [[1760000000, 1]],
                   [["count", 1, "reason", "auth", "context", "toplevel", "username", "u", "age-seconds", "1"]]]
        replies += [["maxclients", "65000"]] + [D.DiagError("x")] * (len(D.CONFIG_ALLOWLIST) - 1)
        return FakeTransport(b"".join(_encode(r) for r in replies))

    out = io.StringIO()
    old = sys.stdout
    sys.stdout = out
    try:
        rc = D.main(["--enable", "--host", "10.1.2.3", "--alias", "prod0", "--timeout", "99"],
                    connect_fn=fake_connect)
    finally:
        sys.stdout = old
    text = out.getvalue()
    if captured.get("timeout") == D.HARD_TIMEOUT_MAX:
        ok("P5 --timeout 99 → 하드 상한 %.0fs 로 클램프" % D.HARD_TIMEOUT_MAX)
    else:
        bad("P5 timeout 클램프", str(captured))
    if rc == 0 and 'valkey_diag_up{alias="prod0"} 1' in text:
        ok("P5 정상 수집 → rc=0, valkey_diag_up=1 출력")
    else:
        bad("P5 정상 경로 출력", text[:200] + " rc=%s" % rc)
    if "10.1.2.3" not in text:
        ok("P5 출력에 대상 호스트/IP 없음 (alias 라벨만)")
    else:
        bad("P5 호스트 노출", text[:200])
    body_ok = all(re.match(r'^valkey_diag_[a-z0-9_]+\{alias="[^"]+"(,item="[^"]+")?\} -?[\d.e+]+$', ln)
                  for ln in text.strip().splitlines())
    if body_ok:
        ok("P5 모든 출력 행이 Prometheus textfile 형식 + 라벨은 alias/item 뿐")
    else:
        bad("P5 출력 포맷", text[:300])

    def failing_connect(*a, **k):
        raise OSError("timed out")

    out, errbuf = io.StringIO(), io.StringIO()
    so, se = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out, errbuf
    try:
        rc = D.main(["--enable", "--host", "h1", "--alias", "a1"], connect_fn=failing_connect)
    finally:
        sys.stdout, sys.stderr = so, se
    if rc == 1 and 'valkey_diag_up{alias="a1"} 0' in out.getvalue():
        ok("P5 접속 실패 → up=0 발행 + rc=1 (no-data 와 구분 가능)")
    else:
        bad("P5 접속 실패 처리", out.getvalue()[:120] + " rc=%s" % rc)


def test_static_source_guards():
    print("== P6 소스 정적 검사")
    src = open(os.path.join(MOD_DIR, "valkey_external_diag.py"), encoding="utf-8").read()
    banned = [w for w in ("FLUSHALL", "FLUSHDB", "CONFIG SET", "CLIENT KILL", "CLIENT PAUSE",
                          "LATENCY RESET", "ACL SETUSER", "DEBUG ", "SHUTDOWN", "BGSAVE",
                          '"KEYS"', '"SCAN"', "MEMORY USAGE")
              if re.search(r'command\(\s*"%s' % re.escape(w.strip('"')), src)]
    if not banned:
        ok("P6 소스에 쓰기/관리/키순회 명령 호출 코드 없음")
    else:
        bad("P6 금지 명령 호출", str(banned))
    if D.HARD_TIMEOUT_MAX <= 10 and D.HARD_ROWS_MAX <= 1000 and D.HARD_TARGETS_MAX <= 5 \
            and D.HARD_REPLY_BYTES_MAX <= (4 << 20) and D.HARD_EVENTS_MAX <= 16:
        ok("P6 하드 상한값(timeout<=10s, rows<=1000, targets<=5, reply<=4MiB, events<=16)")
    else:
        bad("P6 하드 상한값")
    deploy_refs = []
    for dirpath, _dirs, files in os.walk(ROOT):
        if os.sep + ".git" in dirpath:
            continue
        for fn in files:
            if fn.endswith((".yaml", ".yml", ".sh")) and "optional-external-diagnostics" not in dirpath \
                    and os.path.join("scripts", "tests") not in dirpath:
                p = os.path.join(dirpath, fn)
                try:
                    txt = open(p, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if "valkey_external_diag" in txt:
                    deploy_refs.append(os.path.relpath(p, ROOT))
    if not deploy_refs:
        ok("P6 배포 매니페스트/배포 스크립트(테스트 하네스 제외) 참조 0건 = 기본 배포 제외 확인")
    else:
        bad("P6 기본 배포 제외 위반", str(deploy_refs))


# ---------------------------------------------------------------------------
def test_review_hardening():
    """리드 코드리뷰 지적 4건(에스케이프/하드 데드라인/RESP 검사/desync) 검증."""
    print("== P7 리뷰 반영 하드닝 (라벨 에스케이프 · 하드 데드라인 · RESP 검사 · desync 차단)")

    # (1) Prometheus 라벨 에스케이프 — alias 는 사용자 입력이다
    nasty = 'a"b\\c\nvalkey_diag_fake{alias="x"} 9'
    rendered = D.render_prom(nasty, {("up", None): 1, ("clients_by_last_cmd", 'q"z'): 2})
    body = [ln for ln in rendered.strip().split("\n") if ln]
    if len(body) == 2 and all(ln.startswith("valkey_diag_up{") or ln.startswith("valkey_diag_clients_by_last_cmd{")
                              for ln in body) and '\\"' in rendered and "\\n" in rendered:
        ok("P7 alias/item 라벨 에스케이프 — 따옴표/백슬래시/개행이 이스케이프되어 행 주입 불가")
    else:
        bad("P7 라벨 에스케이프", repr(rendered))
    if D.esc_label('x"y') == 'x\\"y' and D.esc_label("a\\b") == "a\\\\b" and D.esc_label("a\r\nb") == "a\\r\\nb":
        ok("P7 esc_label 단위 동작(따옴표/백슬래시/CR/LF)")
    else:
        bad("P7 esc_label", repr(D.esc_label('x"y')))

    # (2) 단조시계 하드 데드라인 — 소켓 타임아웃(읽기 1회)과 별개로 총 실행시간 제한
    clk = {"t": 0.0}
    dl = D.Deadline(5.0, clock=lambda: clk["t"])
    c, t = client(b"".join(_encode(r) for r in ([["fork", 1, 2, 3]], [[1, 2]])), **{"deadline": dl})
    first = c.command("LATENCY", "LATEST")
    clk["t"] = 6.0
    second = c.command("LATENCY", "LATEST")
    if not isinstance(first, D.DiagError) and isinstance(second, D.DiagError) and t.closed:
        ok("P7 하드 데드라인 초과 후 명령은 소켓 접근 없이 거절되고 연결이 닫힘")
    else:
        bad("P7 하드 데드라인", "%r / %r / closed=%s" % (first, second, t.closed))
    if D.Deadline(999.0, clock=lambda: 0.0).budget == D.HARD_DEADLINE_MAX:
        ok("P7 데드라인 하드 상한 %.0fs 로 클램프" % D.HARD_DEADLINE_MAX)
    else:
        bad("P7 데드라인 클램프")
    sent_before = len(t.sent)
    c.command("ACL", "LOG", "10")
    if len(t.sent) == sent_before:
        ok("P7 데드라인 초과 이후에는 어떤 바이트도 전송하지 않음")
    else:
        bad("P7 데드라인 초과 후 전송 발생")

    # (3) RESP 길이/깊이 검사
    deep = b"*1\r\n" * (D.HARD_DEPTH_MAX + 3) + b":1\r\n"
    c2, _ = client(deep)
    r = c2.command("LATENCY", "LATEST")
    if isinstance(r, D.DiagError) and "nesting" in str(r).lower() + str(c2.failed).lower():
        ok("P7 RESP 중첩 깊이 상한(%d) 초과 → 재귀 폭주 전에 차단" % D.HARD_DEPTH_MAX)
    else:
        bad("P7 RESP 깊이 상한", repr(r))
    for raw, label in ((b"$-7\r\n", "음수 벌크 길이"),
                       (b"*-9\r\n", "음수 배열 길이"),
                       (b"$abc\r\nxx\r\n", "비숫자 길이"),
                       (b"$99999999\r\n", "응답 바이트 상한 초과 길이")):
        c3, t3 = client(raw)
        rr = c3.command("LATENCY", "LATEST")
        if isinstance(rr, D.DiagError) and t3.closed:
            ok("P7 %s 거부 + 연결 폐기" % label)
        else:
            bad("P7 %s" % label, repr(rr))

    # (4) desync 차단 — 프로토콜 오류/타임아웃 후 같은 소켓 재사용 금지
    c4, t4 = client(b"*2\r\n$3\r\nabc\r\n")   # 두 번째 원소가 오지 않는 절단 응답
    r1 = c4.command("LATENCY", "LATEST")
    r2 = c4.command("ACL", "LOG", "10")
    if isinstance(r1, D.DiagError) and isinstance(r2, D.DiagError) and t4.closed \
            and len(t4.sent) == 1:
        ok("P7 절단 응답 후 연결 폐기 — 후속 명령은 전송 없이 DiagError (응답 경계 어긋남 방지)")
    else:
        bad("P7 desync 차단", "%r / %r / sent=%d closed=%s" % (r1, r2, len(t4.sent), t4.closed))

    class TimeoutTransport(FakeTransport):
        def recv(self, _n):
            raise socket.timeout("timed out")

    tt = TimeoutTransport(b"")
    c5 = D.RespClient(tt)
    r5 = c5.command("LATENCY", "LATEST")
    r6 = c5.command("CONFIG", "GET", "maxclients")
    if isinstance(r5, D.DiagError) and isinstance(r6, D.DiagError) and tt.closed and len(tt.sent) == 1:
        ok("P7 소켓 타임아웃도 연결 폐기로 처리 — 같은 소켓에서 다음 응답을 읽지 않음")
    else:
        bad("P7 타임아웃 desync 차단", "%r / %r / sent=%d" % (r5, r6, len(tt.sent)))

    # RESP 에러 응답(-ERR)은 desync 가 아니므로 연결을 유지해야 한다
    c6, t6 = client(b"-NOPERM denied\r\n" + _encode([["fork", 1, 2, 3]]))
    e1 = c6.command("ACL", "LOG", "10")
    e2 = c6.command("LATENCY", "LATEST")
    if isinstance(e1, D.DiagError) and not isinstance(e2, D.DiagError) and not t6.closed:
        ok("P7 -ERR/NOPERM 응답은 정상 소비 — 연결 유지(권한 거부와 프로토콜 파손을 구분)")
    else:
        bad("P7 에러응답 구분", "%r / %r / closed=%s" % (e1, e2, t6.closed))

    import tempfile as _tf
    _fd, _out = _tf.mkstemp(prefix="valkey_diag_test_", suffix=".prom")
    os.close(_fd)
    if D.main(["--enable", "--host", "h", "--deadline", "9999", "--output", _out],
              connect_fn=lambda *a, **k: FakeTransport(b"")) in (0, 1):
        ok("P7 --deadline 과대 입력도 클램프되어 실행 자체는 안전하게 끝남")
    else:
        bad("P7 --deadline CLI 처리")
    try:
        os.unlink(_out)
    except OSError:
        pass


def main():
    PASS.clear()
    FAIL.clear()
    test_resp_parser()
    test_allowlist()
    test_aggregations()
    test_collect_and_caps()
    test_cli_guards()
    test_static_source_guards()
    test_review_hardening()
    print("\n결과: PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


def test_main():
    assert main() == 0, "offline diagnostic checks failed: %s" % FAIL


if __name__ == "__main__":
    sys.exit(main())
