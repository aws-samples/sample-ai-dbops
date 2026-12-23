"""Explicit loopback trust boundary for the authenticated unified-console BFF.

No incoming browser identity or role is trusted by default. This adapter is
enabled only with a private shared-secret file and a loopback listener. The BFF
must authenticate its browser session, enforce its public Origin, discard all
incoming X-DBOps-* headers, and provide the four headers below itself.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat

from .auth import ROLES
from .errors import ConsoleError

_FEDERATION_AUTH_HEADER_NAME = "X-DBOps-Federation-Secret"
SECRET_HEADER = _FEDERATION_AUTH_HEADER_NAME
USER_HEADER = "X-DBOps-User"
ROLE_HEADER = "X-DBOps-Role"
SESSION_HEADER = "X-DBOps-Session"
VERIFIED_EMAIL_HEADER = "X-DBOps-Verified-Email"
_EMAIL_RE = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+\Z")
_SESSION_RE = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
_USER_RE = re.compile(r"[\x21-\x7e][\x20-\x7e]{0,199}\Z")


def loopback_host(host):
    """Do not accept DNS names: the listener must bind an explicit local IP."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Federation:
    def __init__(self, secret_file):
        path = Path(secret_file)
        try:
            # A symlink or a group-readable secret would widen the trust boundary.
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode)
                        or stat.S_IMODE(info.st_mode) != 0o600
                        or info.st_uid != os.geteuid()
                        or not 32 <= info.st_size <= 513):
                    raise ValueError("private secret file required")
                raw = stream.read(514)
            secret = raw.rstrip(b"\r\n")
            if not 32 <= len(secret) <= 512 or any(c < 33 or c > 126 for c in secret):
                raise ValueError("invalid shared secret")
            self._secret = secret
        except (OSError, ValueError):
            raise ConsoleError(
                "invalid_federation_secret",
                "현재 실행 사용자 소유의 0600 권한 공유 비밀 파일이 필요합니다.",
            ) from None

    @staticmethod
    def _one(headers, name):
        values = headers.get_all(name, [])
        if len(values) != 1:
            raise ConsoleError("federation_refused", "공통 콘솔을 통해 접속하세요.", 403)
        return values[0]

    def session(self, headers, client_address):
        if not loopback_host(client_address[0]):
            raise ConsoleError("federation_refused", "공통 콘솔을 통해 접속하세요.", 403)
        secret = self._one(headers, SECRET_HEADER)
        # HTTP header values can be Latin-1; compare bytes without exceptions or
        # reflecting the value in an error response.
        if not secrets.compare_digest(secret.encode("latin-1"), self._secret):
            raise ConsoleError("federation_refused", "공통 콘솔을 통해 접속하세요.", 403)
        name = self._one(headers, USER_HEADER)
        role = self._one(headers, ROLE_HEADER)
        sid = self._one(headers, SESSION_HEADER)
        if not _USER_RE.fullmatch(name) or role not in ROLES or not _SESSION_RE.fullmatch(sid):
            raise ConsoleError("federation_refused", "공통 로그인 사용자 정보를 확인할 수 없습니다.", 403)
        # A role change or a new browser session invalidates the prior CSRF token.
        message = json.dumps(
            ["central-csrf-v1", name, role, sid], ensure_ascii=True,
            separators=(",", ":"),
        ).encode()
        csrf = hmac.new(self._secret, message, hashlib.sha256).hexdigest()
        user = {"name": name, "role": role}
        # Optional; trusted only because it arrived with the shared secret. Absent = no verified e-mail.
        emails = headers.get_all(VERIFIED_EMAIL_HEADER, [])
        if len(emails) > 1:
            raise ConsoleError("federation_refused", "공통 로그인 사용자 정보를 확인할 수 없습니다.", 403)
        if emails:
            if len(emails[0]) > 254 or not _EMAIL_RE.fullmatch(emails[0]):
                raise ConsoleError("federation_refused", "공통 로그인 사용자 정보를 확인할 수 없습니다.", 403)
            user["verified_email"] = emails[0].lower()
        return {"user": user, "csrf_token": csrf,
                "authentication": "unified"}
