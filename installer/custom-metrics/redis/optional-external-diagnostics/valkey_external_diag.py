#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""valkey_external_diag.py — Valkey/Redis 외부 읽기전용 진단 수집기 (옵트인 D, 기본 미배포).

왜 별도 스크립트인가
--------------------
redis_exporter --script 로 돌리는 Lua(custom-metrics/redis/redis-custom-metrics.lua)에서는
다음 명령이 구조적으로 호출 불가하다(NOSCRIPT 플래그):
  LATENCY LATEST / LATENCY HISTORY, CLIENT LIST, ACL LOG, CONFIG GET
  (근거: valkey 8.1 src/commands/{latency-latest,latency-history,client-list,acl-log,config-get}.json
   command_flags 에 NOSCRIPT 포함)
이 영역은 "지연 스파이크 이력", "어느 클라이언트가 자원을 점유하는가", "권한 거부 사유",
"설정 드리프트"처럼 장애 원인 추적에 필요한 정보인데, exporter 기본/CW/New Relic 어디에도 없다.
따라서 외부 프로세스로만 수집 가능하며, 비용이 상시 수집에 맞지 않아 **기본 비활성**이다.

안전 원칙
---------
* 읽기 전용. 명령 allowlist 방식 — 목록에 없는 명령은 전송 자체를 거부한다(예외 발생).
  LATENCY RESET / CONFIG SET / CLIENT KILL / CLIENT PAUSE / ACL SETUSER / DEBUG / FLUSH* 는 전부 거부.
* KEYS / SCAN / 키 접근 명령 0건. 키 이름·값·클라이언트 IP·ACL 사용자명은 출력하지 않는다(집계만).
* 모든 호출에 상한: 소켓 타임아웃, 응답 바이트 상한, 행(row) 상한, 대상(target) 수 상한, 이벤트 수 상한.
* 기본 비활성: --enable 없이는 소켓을 열지 않고 종료코드 3 으로 끝낸다.

출력
----
Prometheus textfile collector 형식(stdout 또는 --output <file> 원자적 쓰기).
메트릭 접두사 valkey_diag_. 라벨은 --alias(사용자 지정 별칭) + 집계용 item 만 사용한다.
item 값은 엔진이 정의한 열거값(이벤트명/명령명/ACL reason·context/설정 파라미터명)만 쓰며,
사용자 데이터에서 파생되는 클라이언트 name 라벨은 기본적으로 내보내지 않는다
(--name-allowlist 로 운영자가 명시한 이름만 허용 — 그 외는 item="other" 로 합산).
새니타이즈(_san)는 익명화가 아니라 라벨 형식·카디널리티 가드일 뿐이므로, 원문 파생 값은
allowlist 통과분에 한해서만 노출한다. 호스트/IP(addr/laddr)·키 이름·ACL username 은 미노출.
"""
from __future__ import annotations

import argparse
import os
import re
import socket
import sys
import tempfile
import time

PREFIX = "valkey_diag_"

# ---------------------------------------------------------------------------
# 상한 (하드 캡 — CLI 로 더 크게 올릴 수 없다)
# ---------------------------------------------------------------------------
HARD_TIMEOUT_MAX = 10.0        # 초
HARD_ROWS_MAX = 1000           # 명령 1건이 돌려주는 집계 대상 행 수 상한
HARD_TARGETS_MAX = 5           # 한 번 실행에서 접속 가능한 노드 수
HARD_REPLY_BYTES_MAX = 4 << 20 # 응답 1건 4 MiB 상한 (CLIENT LIST 폭주 방지)
HARD_EVENTS_MAX = 16           # LATENCY HISTORY 를 조회할 이벤트 수 상한
HARD_DEADLINE_MAX = 60.0       # 1회 실행 전체 시간 상한(초) — 소켓 타임아웃과 별개
HARD_DEPTH_MAX = 8             # RESP 중첩 배열 깊이 상한 (재귀 폭주 차단)
TOP_N = 5                      # 상위 N 집계 (카디널리티 가드)
CMD_LABEL_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,31}$")  # 명령명 라벨 허용 형식

CONFIG_ALLOWLIST = (
    "maxclients", "maxmemory", "maxmemory-policy", "maxmemory-clients",
    "timeout", "tcp-keepalive", "appendonly", "activedefrag",
    "repl-backlog-size", "slowlog-log-slower-than", "slowlog-max-len",
    "latency-monitor-threshold", "io-threads",
    "commandlog-execution-slower-than", "commandlog-request-larger-than",
    "commandlog-reply-larger-than",
)

# (argv[0], argv[1]) 단위 allowlist. argv[2] 이후는 호출부에서 별도 검증한다.
COMMAND_ALLOWLIST = {
    ("INFO", "SERVER"),
    ("LATENCY", "LATEST"),
    ("LATENCY", "HISTORY"),
    ("CLIENT", "LIST"),
    ("ACL", "LOG"),
    ("CONFIG", "GET"),
}


class DiagError(Exception):
    pass


class Deadline(object):
    """1회 실행 전체에 걸리는 단조시계(monotonic) 하드 데드라인.

    소켓 타임아웃은 '읽기 1회' 상한이라 명령 수 x 타임아웃만큼 전체 실행이 늘어날 수 있다.
    이 객체는 실행 총 시간을 직접 제한한다. clock 은 테스트 주입용.
    """

    def __init__(self, budget, clock=time.monotonic):
        self.clock = clock
        self.budget = min(float(budget), HARD_DEADLINE_MAX)
        self.start = clock()

    def remaining(self):
        return self.budget - (self.clock() - self.start)

    def expired(self):
        return self.remaining() <= 0

    def check(self, what="operation"):
        if self.expired():
            raise DiagError("hard deadline exceeded (%.1fs budget) before %s" % (self.budget, what))


class CommandRefused(DiagError):
    """allowlist 밖의 명령을 보내려 한 경우 (쓰기/관리 명령 차단)."""


def assert_allowed(argv):
    if not argv:
        raise CommandRefused("empty command")
    head = (str(argv[0]).upper(), str(argv[1]).upper() if len(argv) > 1 else "")
    if head not in COMMAND_ALLOWLIST:
        raise CommandRefused("command not in read-only allowlist: %s" % " ".join(str(a) for a in argv[:2]))
    if head == ("CONFIG", "GET"):
        if len(argv) != 3 or str(argv[2]) not in CONFIG_ALLOWLIST:
            raise CommandRefused("CONFIG GET parameter not allowlisted: %r" % (argv[2:],))
    if head == ("LATENCY", "HISTORY"):
        if len(argv) != 3 or not re.match(r"^[a-z0-9-]{1,32}$", str(argv[2])):
            raise CommandRefused("LATENCY HISTORY event name rejected: %r" % (argv[2:],))
    if head == ("ACL", "LOG"):
        if len(argv) != 3 or not str(argv[2]).isdigit() or int(argv[2]) > HARD_ROWS_MAX:
            raise CommandRefused("ACL LOG count rejected: %r" % (argv[2:],))
    return True


# ---------------------------------------------------------------------------
# 최소 RESP2 클라이언트 (transport 주입 가능 = 오프라인 테스트용)
# ---------------------------------------------------------------------------
class RespClient(object):
    def __init__(self, transport, max_reply_bytes=HARD_REPLY_BYTES_MAX, deadline=None):
        self.t = transport
        self.buf = b""
        self.max_reply_bytes = min(int(max_reply_bytes), HARD_REPLY_BYTES_MAX)
        self.read_bytes = 0
        self.deadline = deadline
        self.failed = None   # 설정되면 이후 모든 명령을 소켓 접근 없이 거절한다

    # -- 실패 처리 ---------------------------------------------------------
    def fail(self, reason):
        """타임아웃·프로토콜 오류 후 같은 소켓을 계속 쓰면 응답 경계가 어긋난다(desync).

        한 번 어긋난 연결은 복구하지 않고 닫고, 이후 명령은 DiagError 로만 응답한다.
        """
        if self.failed is None:
            self.failed = str(reason)
            sys.stderr.write("warn: connection degraded, discarding socket: %s\n" % self.failed)
            try:
                close = getattr(self.t, "close", None)
                if close:
                    close()
            except Exception:
                pass
        return DiagError("connection unusable: %s" % self.failed)

    # -- 내부 버퍼 ---------------------------------------------------------
    def _fill(self):
        if self.deadline is not None:
            self.deadline.check("socket read")
        try:
            chunk = self.t.recv(65536)
        except (socket.timeout, OSError) as exc:
            raise DiagError("socket read failed: %s" % exc)
        if not chunk:
            raise DiagError("connection closed mid-reply (truncated)")
        self.read_bytes += len(chunk)
        if self.read_bytes > self.max_reply_bytes:
            raise DiagError("reply exceeded byte cap (%d)" % self.max_reply_bytes)
        self.buf += chunk

    def _read_line(self):
        while b"\r\n" not in self.buf:
            self._fill()
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def _read_exact(self, n):
        while len(self.buf) < n + 2:
            self._fill()
        data, self.buf = self.buf[:n], self.buf[n + 2:]
        return data

    # -- 파서 -------------------------------------------------------------
    @staticmethod
    def _int(rest, what):
        try:
            return int(rest)
        except (TypeError, ValueError):
            raise DiagError("malformed %s length: %r" % (what, rest[:32]))

    def read_reply(self, depth=0):
        if depth > HARD_DEPTH_MAX:
            raise DiagError("RESP nesting deeper than %d" % HARD_DEPTH_MAX)
        line = self._read_line()
        if not line:
            raise DiagError("empty protocol line")
        kind, rest = line[:1], line[1:]
        if kind == b"+":
            return rest.decode("utf-8", "replace")
        if kind == b"-":
            return DiagError(rest.decode("utf-8", "replace"))
        if kind == b":":
            return self._int(rest, "integer")
        if kind == b"$":
            n = self._int(rest, "bulk")
            if n == -1:
                return None
            if n < -1:
                raise DiagError("negative bulk length: %d" % n)
            if n > self.max_reply_bytes:
                raise DiagError("bulk length %d exceeds byte cap" % n)
            return self._read_exact(n).decode("utf-8", "replace")
        if kind == b"*":
            n = self._int(rest, "array")
            if n == -1:
                return None
            if n < -1:
                raise DiagError("negative array length: %d" % n)
            if n > HARD_ROWS_MAX * 32:
                raise DiagError("array too large: %d" % n)
            return [self.read_reply(depth + 1) for _ in range(n)]
        raise DiagError("unknown RESP type: %r" % kind)

    def command(self, *argv):
        assert_allowed(argv)
        if self.failed is not None:
            return DiagError("connection unusable: %s" % self.failed)
        if self.deadline is not None:
            try:
                self.deadline.check("%s" % str(argv[0]).upper())
            except DiagError as exc:
                return self.fail(exc)
        parts = [b"*%d\r\n" % len(argv)]
        for a in argv:
            b = str(a).encode("utf-8")
            parts.append(b"$%d\r\n" % len(b) + b + b"\r\n")
        try:
            self.t.sendall(b"".join(parts))
        except (socket.timeout, OSError) as exc:
            return self.fail("send failed: %s" % exc)
        self.read_bytes = 0
        try:
            reply = self.read_reply()
        except DiagError as exc:
            # 응답을 끝까지 읽지 못했다 = 스트림 경계 소실 → 연결 폐기
            return self.fail(exc)
        return reply


# ---------------------------------------------------------------------------
# 집계 (IP·키·사용자명 미노출)
# ---------------------------------------------------------------------------
def _san(name, limit=24):
    s = re.sub(r"[^a-z0-9_]", "_", str(name).lower())
    return s[:limit] or "unknown"


def aggregate_latency(latest, histories):
    """LATENCY LATEST + 이벤트별 LATENCY HISTORY → 이벤트 단위 집계."""
    out = {}
    events = 0
    if isinstance(latest, list):
        for row in latest:
            if not isinstance(row, list) or len(row) < 4:
                continue
            ev = _san(row[0])
            out[("latency_event_last_ms", ev)] = float(row[2])
            out[("latency_event_max_ms", ev)] = float(row[3])
            events += 1
    out[("latency_events", None)] = events
    for ev, hist in (histories or {}).items():
        if not isinstance(hist, list):
            continue
        samples = [float(r[1]) for r in hist if isinstance(r, list) and len(r) >= 2]
        ev = _san(ev)
        out[("latency_history_samples", ev)] = len(samples)
        if samples:
            out[("latency_history_max_ms", ev)] = max(samples)
            out[("latency_history_sum_ms", ev)] = sum(samples)
            out[("latency_history_span_seconds", ev)] = float(hist[-1][0]) - float(hist[0][0])
    return out


def _cmd_label(raw):
    """CLIENT LIST 의 cmd= 는 엔진이 정의한 명령명 열거값이므로 형식 검증 후 라벨로 쓴다."""
    c = str(raw or "").split("|")[0].lower()
    return c if CMD_LABEL_RE.match(c) else "other"


def aggregate_client_list(text, omem_warn_bytes=1 << 20, max_rows=HARD_ROWS_MAX,
                          name_allowlist=()):
    """CLIENT LIST 평문 → 집계.

    addr/laddr 는 수집·출력하지 않는다. name= 은 애플리케이션이 지정하는 자유 문자열이라
    _san() 을 거쳐도 익명화가 아니므로(원문에서 파생된 값) 기본적으로 라벨로 내보내지 않고
    distinct 개수만 집계한다. 운영자가 --name-allowlist 로 명시한 이름만 라벨로 노출하며
    나머지는 item="other" 로 합산한다."""
    allow = set(str(n) for n in (name_allowlist or ()))
    out = {}
    if not isinstance(text, str):
        out[("clients_scraped", None)] = 0
        return out
    rows = [ln for ln in text.splitlines() if "id=" in ln][:max_rows]
    cmd_count, name_count, flag_count = {}, {}, {}
    distinct_names = set()
    maxima = {"age": 0.0, "idle": 0.0, "qbuf": 0.0, "omem": 0.0, "tot_mem": 0.0, "multi": 0.0, "watch": 0.0}
    sums = {"tot_mem": 0.0, "omem": 0.0}
    over = 0
    for ln in rows:
        kv = {}
        for tok in ln.split():
            if "=" in tok:
                k, v = tok.split("=", 1)
                kv[k] = v
        cmd = _cmd_label(kv.get("cmd") or "unknown")
        cmd_count[cmd] = cmd_count.get(cmd, 0) + 1
        nm = kv.get("name") or ""
        distinct_names.add(nm if nm else "")
        if allow:
            key = nm if nm in allow else ("unnamed" if not nm else "other")
            name_count[key] = name_count.get(key, 0) + 1
        for fl in (kv.get("flags") or "N"):
            flag_count[fl] = flag_count.get(fl, 0) + 1
        for key, field in (("age", "age"), ("idle", "idle"), ("qbuf", "qbuf"),
                           ("omem", "omem"), ("tot_mem", "tot-mem"),
                           ("multi", "multi"), ("watch", "watch")):
            try:
                v = float(kv.get(field, 0) or 0)
            except ValueError:
                continue
            if v > maxima[key]:
                maxima[key] = v
        for key, field in (("tot_mem", "tot-mem"), ("omem", "omem")):
            try:
                sums[key] += float(kv.get(field, 0) or 0)
            except ValueError:
                pass
        try:
            if float(kv.get("omem", 0) or 0) >= omem_warn_bytes:
                over += 1
        except ValueError:
            pass
    out[("clients_scraped", None)] = len(rows)
    out[("clients_max_age_seconds", None)] = maxima["age"]
    out[("clients_max_idle_seconds", None)] = maxima["idle"]
    out[("clients_max_qbuf_bytes", None)] = maxima["qbuf"]
    out[("clients_max_omem_bytes", None)] = maxima["omem"]
    out[("clients_max_tot_mem_bytes", None)] = maxima["tot_mem"]
    out[("clients_max_multi_queued", None)] = maxima["multi"]
    out[("clients_max_watched_keys", None)] = maxima["watch"]
    out[("clients_sum_tot_mem_bytes", None)] = sums["tot_mem"]
    out[("clients_sum_omem_bytes", None)] = sums["omem"]
    out[("clients_over_omem_threshold", None)] = over
    out[("clients_distinct_last_cmds", None)] = len(cmd_count)
    out[("clients_distinct_names", None)] = len(distinct_names)
    pairs = [(cmd_count, "clients_by_last_cmd"), (flag_count, "clients_by_flag")]
    if allow:
        pairs.append((name_count, "clients_by_name"))
    for d, metric in pairs:
        for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]:
            out[(metric, esc_label(k)[:40])] = v
    return out


def aggregate_acl_log(entries, max_rows=HARD_ROWS_MAX):
    """ACL LOG → 사유/컨텍스트별 개수. username/object 는 출력하지 않는다."""
    out = {}
    if not isinstance(entries, list):
        out[("acl_log_entries", None)] = 0
        return out
    reasons, contexts, users = {}, {}, set()
    maxage = 0.0
    total = 0
    for e in entries[:max_rows]:
        if not isinstance(e, list):
            continue
        kv = {}
        for i in range(0, len(e) - 1, 2):
            kv[str(e[i])] = e[i + 1]
        total += 1
        r = _san(kv.get("reason", "unknown"))
        c = _san(kv.get("context", "unknown"))
        reasons[r] = reasons.get(r, 0) + 1
        contexts[c] = contexts.get(c, 0) + 1
        if kv.get("username"):
            users.add(str(kv["username"]))
        try:
            maxage = max(maxage, float(kv.get("age-seconds", 0) or 0))
        except ValueError:
            pass
    out[("acl_log_entries", None)] = total
    out[("acl_log_distinct_users", None)] = len(users)
    out[("acl_log_max_age_seconds", None)] = maxage
    for d, metric in ((reasons, "acl_log_by_reason"), (contexts, "acl_log_by_context")):
        for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]:
            out[(metric, k)] = v
    return out


def aggregate_config(pairs):
    """CONFIG GET 결과(flat kv) → 숫자형은 값, 비숫자형은 라벨 플래그."""
    out = {}
    if not isinstance(pairs, list):
        return out
    for i in range(0, len(pairs) - 1, 2):
        k, v = str(pairs[i]), pairs[i + 1]
        if k not in CONFIG_ALLOWLIST:
            continue
        key = _san(k, 40)
        try:
            out[("config_value", key)] = float(v)
        except (TypeError, ValueError):
            out[("config_info", "%s__%s" % (key, _san(v, 24)))] = 1
    return out


# ---------------------------------------------------------------------------
# 렌더링
# ---------------------------------------------------------------------------
def esc_label(v):
    """Prometheus 텍스트 포맷 라벨 값 이스케이프 (노출 형식 파손/라인 주입 방지).

    사양상 백슬래시, 이중 인용부호, 개행을 이스케이프해야 한다. --alias 는 사용자 입력이므로
    반드시 이 함수를 통과해야 한다(캐리지리턴은 줄 경계를 깨므로 함께 처리).
    """
    s = str(v)
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("\n", "\\n").replace("\r", "\\r")
    return s


def render_prom(alias, metrics):
    a = esc_label(alias)
    lines = []
    for (name, label), value in sorted(metrics.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        if label is None:
            lines.append('%s%s{alias="%s"} %s' % (PREFIX, name, a, _fmt(value)))
        else:
            lines.append('%s%s{alias="%s",item="%s"} %s' % (PREFIX, name, a, esc_label(label), _fmt(value)))
    return "\n".join(lines) + "\n"


def _fmt(v):
    f = float(v)
    if f == int(f) and abs(f) < 1e15:
        return str(int(f))
    return repr(f)


# ---------------------------------------------------------------------------
# 수집 본체
# ---------------------------------------------------------------------------
def collect(client, args):
    """4개 수집기를 순서대로 실행한다.

    각 수집기는 독립적으로 보호된다: 명령 거부(ACL/ElastiCache 제한)는 물론
    프로토콜 오류·연결 끊김도 해당 수집기만 cap_*=0 으로 떨어뜨리고 나머지 결과는 보존한다.
    """
    metrics = {}
    cap = {"latency": 0, "clients": 0, "acl": 0, "config": 0}

    def section(name, fn):
        failed_before = getattr(client, "failed", None)
        try:
            ok = fn()
        except DiagError as exc:
            sys.stderr.write("warn: %s section degraded: %s\n" % (name, exc))
            return
        if getattr(client, "failed", None) and not failed_before:
            # 섹션 도중 연결이 폐기됐다 = 수집이 중간에 끊겼다 → 부분 성공을 신뢰로 올리지 않는다
            sys.stderr.write("warn: %s section degraded: connection discarded mid-section\n" % name)
            return
        if ok:
            cap[name] = 1

    def _latency():
        latest = client.command("LATENCY", "LATEST")
        if isinstance(latest, DiagError):
            return False
        histories = {}
        if isinstance(latest, list):
            for row in latest[: min(args.max_events, HARD_EVENTS_MAX)]:
                if isinstance(row, list) and row and re.match(r"^[a-z0-9-]{1,32}$", str(row[0])):
                    h = client.command("LATENCY", "HISTORY", str(row[0]))
                    if not isinstance(h, DiagError):
                        histories[str(row[0])] = h
        metrics.update(aggregate_latency(latest, histories))
        return True

    def _clients():
        if not args.client_list:
            return False
        cl = client.command("CLIENT", "LIST")
        if isinstance(cl, DiagError):
            return False
        metrics.update(aggregate_client_list(cl, args.omem_warn_bytes, args.max_rows,
                                             getattr(args, "name_allowlist", ()) or ()))
        return True

    def _acl():
        acl = client.command("ACL", "LOG", str(min(args.max_rows, HARD_ROWS_MAX)))
        if isinstance(acl, DiagError):
            return False
        metrics.update(aggregate_acl_log(acl, args.max_rows))
        return True

    def _config():
        got_any = False
        for param in CONFIG_ALLOWLIST:
            got = client.command("CONFIG", "GET", param)
            if isinstance(got, DiagError):
                continue
            metrics.update(aggregate_config(got))
            got_any = True
        return got_any

    section("latency", _latency)
    section("clients", _clients)
    section("acl", _acl)
    section("config", _config)

    for k, v in cap.items():
        metrics[("cap_%s" % k, None)] = v
    return metrics


def connect(host, port, timeout, use_tls, password, user):
    """소켓 타임아웃은 '읽기 1회' 상한이다. 실행 전체 상한은 Deadline(--deadline)이 담당한다."""
    s = socket.create_connection((host, port), timeout=timeout)
    s.settimeout(timeout)
    if use_tls:
        import ssl
        ctx = ssl.create_default_context()
        if os.environ.get("VALKEY_DIAG_TLS_INSECURE") == "1":
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        s = ctx.wrap_socket(s, server_hostname=host)
    if password:
        # AUTH 는 접속 수립용으로만 사용하며 allowlist 검사를 우회하지 않도록 직접 전송한다.
        argv = ["AUTH"] + ([user] if user else []) + [password]
        parts = [b"*%d\r\n" % len(argv)]
        for a in argv:
            b = str(a).encode("utf-8")
            parts.append(b"$%d\r\n" % len(b) + b + b"\r\n")
        s.sendall(b"".join(parts))
        tmp = RespClient(s)
        r = tmp.read_reply()
        if isinstance(r, DiagError):
            raise DiagError("AUTH failed: %s" % r)
    return s


def build_parser():
    p = argparse.ArgumentParser(
        description="Valkey/Redis 외부 읽기전용 진단 수집기 (옵트인 D, 기본 미배포)")
    p.add_argument("--enable", action="store_true",
                   help="필수. 지정하지 않으면 접속하지 않고 종료코드 3 (기본 비활성 보호장치)")
    p.add_argument("--host", action="append", default=[], help="대상 호스트 (최대 %d회)" % HARD_TARGETS_MAX)
    p.add_argument("--port", type=int, default=6379)
    p.add_argument("--alias", action="append", default=[],
                   help="--host 와 같은 순서의 별칭 라벨. 생략 시 target0.. (호스트/IP 는 출력하지 않음)")
    p.add_argument("--tls", action="store_true")
    p.add_argument("--timeout", type=float, default=2.0, help="소켓 타임아웃 초 (하드 상한 %.0f)" % HARD_TIMEOUT_MAX)
    p.add_argument("--max-rows", type=int, default=200, help="집계 대상 행 상한 (하드 상한 %d)" % HARD_ROWS_MAX)
    p.add_argument("--max-events", type=int, default=8, help="LATENCY HISTORY 이벤트 수 상한 (하드 상한 %d)" % HARD_EVENTS_MAX)
    p.add_argument("--omem-warn-bytes", type=int, default=1 << 20)
    p.add_argument("--client-list", action="store_true",
                   help="CLIENT LIST 집계 포함 (O(연결수) — 연결 수가 많은 노드에서는 비용 주의)")
    p.add_argument("--deadline", type=float, default=20.0,
                   help="1회 실행 전체 시간 상한 초 (하드 상한 %.0f). 소켓 타임아웃과 별개로 "
                        "단조시계 기준 총 실행 시간을 제한한다" % HARD_DEADLINE_MAX)
    p.add_argument("--name-allowlist", default="",
                   help="CLIENT LIST name= 중 라벨로 노출을 허용할 이름 목록(콤마 구분). "
                        "기본은 비어 있어 name 파생 라벨을 내보내지 않는다")
    p.add_argument("--output", help="Prometheus textfile 경로 (원자적 교체). 생략 시 stdout")
    return p


def main(argv=None, connect_fn=connect):
    args = build_parser().parse_args(argv)
    if not args.enable:
        sys.stderr.write(
            "disabled: 이 수집기는 기본 비활성(옵트인 D)입니다. 활성화하려면 --enable 을 명시하세요.\n"
            "비활성 상태에서는 어떤 소켓도 열지 않습니다. 자세한 내용: OPTIONAL-D-README.md\n")
        return 3
    if not args.host:
        sys.stderr.write("error: --host 가 필요합니다\n")
        return 2
    if len(args.host) > HARD_TARGETS_MAX:
        sys.stderr.write("error: 대상 수 상한 %d 초과\n" % HARD_TARGETS_MAX)
        return 2
    args.timeout = min(max(args.timeout, 0.1), HARD_TIMEOUT_MAX)
    args.max_rows = min(max(args.max_rows, 1), HARD_ROWS_MAX)
    args.max_events = min(max(args.max_events, 1), HARD_EVENTS_MAX)
    args.deadline = min(max(args.deadline, 0.5), HARD_DEADLINE_MAX)
    args.name_allowlist = tuple(
        n.strip() for n in str(args.name_allowlist or "").split(",") if n.strip())

    password = os.environ.get("VALKEY_DIAG_PASSWORD")
    user = os.environ.get("VALKEY_DIAG_USER")
    chunks, rc = [], 0
    deadline = Deadline(args.deadline)
    for i, host in enumerate(args.host):
        alias = args.alias[i] if i < len(args.alias) else "target%d" % i
        try:
            sock = connect_fn(host, args.port, args.timeout, args.tls, password, user)
        except Exception as exc:  # 접속 실패는 다른 대상 수집을 막지 않는다
            sys.stderr.write("warn: connect failed (%s): %s\n" % (alias, exc))
            chunks.append(render_prom(alias, {("up", None): 0}))
            rc = 1
            continue
        try:
            client = RespClient(sock, deadline=deadline)
            metrics = collect(client, args)
            metrics[("up", None)] = 1
            chunks.append(render_prom(alias, metrics))
        except Exception as exc:
            sys.stderr.write("warn: collect failed (%s): %s\n" % (alias, exc))
            chunks.append(render_prom(alias, {("up", None): 0}))
            rc = 1
        finally:
            try:
                sock.close()
            except Exception:
                pass
    text = "".join(chunks)
    if args.output:
        d = os.path.dirname(os.path.abspath(args.output)) or "."
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".valkey_diag_", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, args.output)
    else:
        sys.stdout.write(text)
    return rc


if __name__ == "__main__":
    sys.exit(main())
