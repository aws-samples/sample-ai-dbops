"""DNS/TCP reachability probe for an already-registered target; never sends DB protocol bytes.

Standalone on purpose: the console runs this file as `python -I <path>` in a time-limited
subprocess, so it must import nothing from the package and nothing beyond the stdlib.
"""
import argparse
import errno
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
from datetime import datetime, timezone

SCHEMA = "network-probe/v1"
MIN_TIMEOUT, MAX_TIMEOUT, DEFAULT_TIMEOUT = 0.5, 10.0, 3.0
MAX_CIDRS = 16
MIN_PREFIX = {4: 8, 6: 32}
SUBPROCESS_SLACK = 2.0
UNVERIFIED = ("TLS", "DB 인증", "SQL 실행", "Exporter 스크레이프", "회사 보안 정책 준수")
RESULT_KEYS = {"schema", "ok", "stage", "code", "guide", "checked_at", "address", "unverified"}

METADATA_ADDRESSES = frozenset(ipaddress.ip_address(a) for a in (
    "169.254.169.254", "169.254.170.2", "169.254.169.123", "100.100.100.200",
    "fd00:ec2::254", "fd00:ec2::23", "fd00:ec2::123"))

_LABEL = r"(?!-)[A-Za-z0-9-]{1,63}(?<!-)"
_HOSTNAME_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$")

GUIDES = {
    "TCP_OK": "이 점검 위치에서 대상 DB 포트까지 TCP 연결이 열렸습니다. TLS·인증·SQL·Exporter 수집과 보안 정책 준수는 확인하지 않았습니다.",
    "INVALID_INPUT": "저장된 대상의 호스트·포트 또는 점검기 시작 옵션(허용 CIDR·제한시간)이 점검 조건에 맞지 않아 연결을 시도하지 않았습니다. 등록 값과 운영자 시작 옵션을 확인하세요.",
    "DNS_NOT_FOUND": "호스트 이름을 찾지 못했습니다. 등록 호스트 철자, 회사 DNS, Private hosted zone 연결, VPC 리졸버 설정을 확인하세요.",
    "DNS_TEMPORARY": "DNS가 일시적으로 응답하지 않았습니다. 회사 DNS·VPC 리졸버 상태와 점검 위치의 DNS 경로를 확인하세요.",
    "DNS_TIMEOUT": "DNS 조회가 제한시간 안에 끝나지 않았습니다. 회사 DNS·VPC 리졸버와 점검 위치에서 리졸버까지의 경로를 확인하세요.",
    "DNS_ERROR": "DNS 조회에 실패했습니다. 회사 DNS·Private hosted zone·VPC 리졸버 설정을 확인하세요.",
    "DNS_NO_ADDRESS": "DNS가 TCP 연결에 쓸 주소를 돌려주지 않았습니다. 레코드 종류와 Private hosted zone 내용을 확인하세요.",
    "ADDRESS_OUT_OF_SCOPE": "DNS 결과 또는 등록 주소에 허용망 밖·사설망이 아닌·loopback/link-local/metadata 등 금지 주소가 있어 연결하지 않았습니다. DNS 레코드, 운영자 허용 CIDR, 등록 호스트를 확인하세요.",
    "TCP_TIMEOUT": "TCP 연결이 제한시간 안에 응답하지 않았습니다. 출발/대상 VPC 라우팅, NACL, 보안 그룹, 방화벽, 대상 포트 개방을 순서대로 확인하세요.",
    "TCP_REFUSED": "대상 주소가 연결을 거부했습니다. 등록 호스트·포트가 맞는지, DB 리스너가 해당 포트에서 대기 중인지 확인하세요.",
    "TCP_UNREACHABLE": "대상 네트워크 또는 호스트로 가는 경로가 없습니다. 출발/대상 VPC 라우팅 테이블, 피어링·Transit Gateway, NACL을 확인하세요.",
    "TCP_ERROR": "TCP 연결 중 분류되지 않은 오류가 발생했습니다. 점검 위치의 네트워크 상태와 대상 포트·방화벽을 확인하세요.",
    "WORKER_TIMEOUT": "점검 프로세스가 전체 제한시간 안에 끝나지 않아 중단했습니다. DNS 또는 TCP 구간이 응답하지 않는지 확인하세요.",
    "WORKER_ERROR": "점검 프로세스 결과를 해석할 수 없어 실패로 처리했습니다. 점검기 배치와 시작 옵션을 확인하세요.",
}


class ProbeInputError(ValueError):
    pass


def validate_host(host):
    if not isinstance(host, str) or not host or len(host) > 253 or host != host.strip():
        raise ProbeInputError("host")
    if "%" in host:
        raise ProbeInputError("host")
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        pass
    if not _HOSTNAME_RE.match(host):
        raise ProbeInputError("host")
    lowered = host.lower()
    # A numeric last label lets inet_aton-style shorthand ("10.1", "0x7f.1") slip past as a name.
    if lowered.rsplit(".", 1)[-1].isdigit() or lowered == "localhost" or lowered.endswith(".localhost"):
        raise ProbeInputError("host")
    return lowered


def validate_port(port):
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ProbeInputError("port")
    return port


def validate_timeout(timeout):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ProbeInputError("timeout")
    value = float(timeout)
    if not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise ProbeInputError("timeout")
    return value


def _forbidden(addr):
    return (addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified
            or addr.is_reserved or addr in METADATA_ADDRESSES)


def parse_allow_cidrs(values):
    if isinstance(values, str) or not isinstance(values, (list, tuple)) or not 1 <= len(values) <= MAX_CIDRS:
        raise ProbeInputError("cidr")
    networks = []
    for value in values:
        if not isinstance(value, str) or "/" not in value:
            raise ProbeInputError("cidr")
        try:
            net = ipaddress.ip_network(value, strict=True)
        except ValueError:
            raise ProbeInputError("cidr") from None
        if (net.prefixlen < MIN_PREFIX[net.version] or not net.is_private
                or _forbidden(net.network_address) or _forbidden(net.broadcast_address)
                or net.is_link_local or net.is_loopback or net.is_multicast or net.is_reserved
                or any(m in net for m in METADATA_ADDRESSES if m.version == net.version)):
            raise ProbeInputError("cidr")
        networks.append(net)
    return tuple(networks)


def _normalize(addr):
    if addr.version == 6 and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def address_allowed(address, networks):
    try:
        addr = _normalize(ipaddress.ip_address(address))
    except ValueError:
        return False
    if _forbidden(addr) or not addr.is_private or addr.is_global:
        return False
    return any(addr.version == net.version and addr in net for net in networks)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _result(stage, code, address=None, clock=_now):
    return {"schema": SCHEMA, "ok": code == "TCP_OK", "stage": stage, "code": code,
            "guide": GUIDES[code], "checked_at": clock(), "address": address,
            "unverified": list(UNVERIFIED)}


def _dns_code(exc):
    if isinstance(exc, socket.gaierror):
        if exc.errno in (getattr(socket, "EAI_NONAME", None), getattr(socket, "EAI_NODATA", None)):
            return "DNS_NOT_FOUND"
        if exc.errno == getattr(socket, "EAI_AGAIN", None):
            return "DNS_TEMPORARY"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "DNS_TIMEOUT"
    return "DNS_ERROR"


def _tcp_code(exc):
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "TCP_TIMEOUT"
    if isinstance(exc, ConnectionRefusedError):
        return "TCP_REFUSED"
    unreachable = {getattr(errno, n, None) for n in ("EHOSTUNREACH", "ENETUNREACH")}
    unreachable |= {10065, 10051}  # WSAEHOSTUNREACH / WSAENETUNREACH
    if isinstance(exc, OSError) and exc.errno in unreachable:
        return "TCP_UNREACHABLE"
    return "TCP_ERROR"


def system_resolver(host, port):
    return socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)


def system_connector(address, port, timeout):
    addr = ipaddress.ip_address(address)
    family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    try:
        sock.settimeout(timeout)
        sock.connect((addr.compressed, port))
    finally:
        sock.close()


def _resolve_bounded(resolver, host, port, timeout):
    box = {}

    def run():
        try:
            box["value"] = resolver(host, port)
        except BaseException as exc:  # surfaced to the caller as a classified DNS code
            box["error"] = exc

    worker = threading.Thread(target=run, name="network-probe-dns", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise socket.timeout()
    if "error" in box:
        raise box["error"]
    return box["value"]


def _answer_addresses(answers):
    seen = []
    for item in answers or ():
        try:
            raw = item[4][0]
        except (TypeError, IndexError, KeyError):
            return None
        if not isinstance(raw, str):
            return None
        if raw not in seen:
            seen.append(raw)
    return seen


def probe(host, port, allow_cidrs, timeout=DEFAULT_TIMEOUT, *, resolver=system_resolver,
          connector=system_connector, clock=_now):
    try:
        host = validate_host(host)
        port = validate_port(port)
        networks = parse_allow_cidrs(allow_cidrs)
        timeout = validate_timeout(timeout)
    except ProbeInputError:
        return _result("input", "INVALID_INPUT", clock=clock)

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        candidates = [literal.compressed]
    else:
        try:
            candidates = _answer_addresses(_resolve_bounded(resolver, host, port, timeout))
        except Exception as exc:
            return _result("dns", _dns_code(exc), clock=clock)
        if candidates is None:
            return _result("dns", "ADDRESS_OUT_OF_SCOPE", clock=clock)
        if not candidates:
            return _result("dns", "DNS_NO_ADDRESS", clock=clock)

    # Fail closed on any out-of-scope answer: a mixed answer set is the DNS-rebinding shape.
    if not all(address_allowed(a, networks) for a in candidates):
        return _result("dns", "ADDRESS_OUT_OF_SCOPE", clock=clock)
    selected = _normalize(ipaddress.ip_address(candidates[0])).compressed

    try:
        connector(selected, port, timeout)
    except Exception as exc:
        return _result("tcp", _tcp_code(exc), address=selected, clock=clock)
    return _result("tcp", "TCP_OK", address=selected, clock=clock)


def worker_argv(python, script_path, host, port, allow_cidrs, timeout=DEFAULT_TIMEOUT):
    argv = [str(python), "-I", "-S", str(script_path), "--host", str(host), "--port", str(port),
            "--timeout", repr(float(timeout))]
    for cidr in allow_cidrs:
        argv += ["--allow-cidr", str(cidr)]
    return argv


def subprocess_timeout(timeout):
    return 2 * validate_timeout(timeout) + SUBPROCESS_SLACK


CODE_STAGES = {
    "INVALID_INPUT": "input",
    "DNS_NOT_FOUND": "dns", "DNS_TEMPORARY": "dns", "DNS_TIMEOUT": "dns", "DNS_ERROR": "dns",
    "DNS_NO_ADDRESS": "dns", "ADDRESS_OUT_OF_SCOPE": "dns",
    "TCP_OK": "tcp", "TCP_TIMEOUT": "tcp", "TCP_REFUSED": "tcp", "TCP_UNREACHABLE": "tcp", "TCP_ERROR": "tcp",
    "WORKER_ERROR": "worker",
}


def _expected_returncode(data):
    if data["ok"]:
        return 0
    return 2 if data["stage"] == "input" else 1


def parse_worker_output(stdout, *, returncode, allow_cidrs):
    """Fail-closed check of the worker's single JSON line against the parent's own inputs.

    The child is not trusted: the code/stage/address triple and the exit status must agree, and
    any reported address must sit inside the CIDRs the parent itself passed in.
    """
    try:
        networks = parse_allow_cidrs(allow_cidrs)
        text = stdout.decode("utf-8") if isinstance(stdout, bytes) else stdout
        lines = [line for line in text.splitlines() if line.strip()]
        if len(lines) != 1:
            raise ValueError
        data = json.loads(lines[0])
        if not isinstance(data, dict) or set(data) != RESULT_KEYS or data["schema"] != SCHEMA:
            raise ValueError
        code = data["code"]
        if not isinstance(code, str) or CODE_STAGES.get(code) != data["stage"] or data["guide"] != GUIDES[code]:
            raise ValueError
        if data["ok"] is not (code == "TCP_OK") or data["unverified"] != list(UNVERIFIED):
            raise ValueError
        if not isinstance(data["checked_at"], str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", data["checked_at"]):
            raise ValueError
        address = data["address"]
        if data["stage"] == "tcp":
            if (not isinstance(address, str) or ipaddress.ip_address(address).compressed != address
                    or not address_allowed(address, networks)):
                raise ValueError
        elif address is not None:
            raise ValueError
        if isinstance(returncode, bool) or returncode != _expected_returncode(data):
            raise ValueError
        return data
    except Exception:
        return _result("worker", "WORKER_ERROR")


def worker_env():
    # Windows Python cannot initialise sockets without SYSTEMROOT; nothing else is inherited.
    return {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}


def run_worker(python, script_path, host, port, allow_cidrs, timeout=DEFAULT_TIMEOUT, *, runner=None):
    import subprocess
    runner = runner or subprocess.run
    try:
        validate_host(host)
        validate_port(port)
        parse_allow_cidrs(allow_cidrs)
        limit = subprocess_timeout(timeout)
    except ProbeInputError:
        return _result("input", "INVALID_INPUT")
    argv = worker_argv(python, script_path, host, port, allow_cidrs, timeout)
    try:
        done = runner(argv, capture_output=True, timeout=limit, check=False, shell=False,
                      stdin=subprocess.DEVNULL, env=worker_env(), close_fds=True)
    except subprocess.TimeoutExpired:
        return _result("worker", "WORKER_TIMEOUT")
    except Exception:
        return _result("worker", "WORKER_ERROR")
    return parse_worker_output(done.stdout, returncode=done.returncode, allow_cidrs=allow_cidrs)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ProbeInputError("argv")


def main(argv=None, *, resolver=system_resolver, connector=system_connector, stdout=None, clock=_now):
    stdout = stdout or sys.stdout
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True)
    parser.add_argument("--timeout", default=str(DEFAULT_TIMEOUT))
    parser.add_argument("--allow-cidr", action="append", default=[])
    try:
        args = parser.parse_args(argv)
        if not re.fullmatch(r"[1-9]\d{0,4}", args.port) or not re.fullmatch(r"\d{1,2}(\.\d{1,3})?", args.timeout):
            raise ProbeInputError("argv")
        result = probe(args.host, int(args.port), args.allow_cidr, float(args.timeout),
                       resolver=resolver, connector=connector, clock=clock)
    except ProbeInputError:
        result = _result("input", "INVALID_INPUT", clock=clock)
    except Exception:
        result = _result("worker", "WORKER_ERROR", clock=clock)
    stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
    stdout.flush()
    if result["ok"]:
        return 0
    return 2 if result["stage"] == "input" else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
