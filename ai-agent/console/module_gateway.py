"""Authenticated, fixed-destination loopback bridges for the unified console.

No AWS credentials, OAuth tokens or upstream session tokens reach the browser.
The caller must validate the public Host/Origin and authenticate before dispatch.
"""
from __future__ import annotations

import hashlib
import re
import http.client
import json
import os
from pathlib import Path
import stat
from urllib.parse import urlsplit

MAX_REQUEST = 1024 * 1024
MAX_RESPONSE = 16 * 1024 * 1024


def private_text(path):
    file = Path(path)
    info = file.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Module secret must be an owner-only regular file")
    value = file.read_text().strip()
    if not 32 <= len(value) <= 512 or not value.isascii() or not value.isprintable():
        raise ValueError("Invalid module secret")
    return value


_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")


def verified_email(claims):
    """The Cognito email claim, only when Cognito marks it verified (email_verified is true)."""
    if not isinstance(claims, dict) or (claims.get("email_verified") is not True and claims.get("email_verified") != "true"):
        return None
    email = claims.get("email")
    if not isinstance(email, str) or len(email) > 254 or not _EMAIL.fullmatch(email):
        return None
    return email.lower()


class Modules:
    def __init__(self, config):
        self.endpoints = {}
        self.groups = config.get("groups", {})
        for name in ("installer", "central"):
            item = config.get(name)
            if not item:
                continue
            parsed = urlsplit(item["origin"])
            if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1"
                    or not parsed.port or parsed.path or parsed.query or parsed.fragment
                    or parsed.username or parsed.password):
                raise ValueError("Module origins must be fixed IPv4 loopback HTTP origins")
            self.endpoints[name] = (parsed, private_text(item["secret_file"]))

    @classmethod
    def load(cls, filename):
        return cls(json.loads(Path(filename).read_text()))

    def roles(self, claims=None):
        if claims is None:  # Local token mode: authenticated workstation operator.
            return True, "admin"
        groups = claims.get("cognito:groups", [])
        groups = set(groups) if isinstance(groups, list) else set()
        install = self.groups.get("installer", "dbops-installers") in groups
        for role in ("admin", "approver", "editor"):
            if self.groups.get("central_" + role, "dbops-central-" + role) in groups:
                return install, role
        return install, "viewer"

    def capabilities(self, claims=None):
        install, role = self.roles(claims)
        return {
            "installer": {"enabled": "installer" in self.endpoints, "can_write": install},
            "central": {"enabled": "central" in self.endpoints, "role": role},
        }

    def handle(self, handler, *, claims=None, session_id="local"):
        parsed = urlsplit(handler.path)
        pieces = parsed.path.split("/")
        if len(pieces) < 3 or pieces[2] not in ("installer", "central"):
            return False
        name = pieces[2]
        handler.close_connection = True
        if name not in self.endpoints:
            handler._json(503, {"error": f"{name} 서비스가 구성되지 않았습니다.", "code": "module_unavailable"})
            return True
        if handler.command not in ("GET", "POST"):
            handler._json(405, {"error": "method not allowed"})
            return True
        can_install, central_role = self.roles(claims)
        if name == "installer" and handler.command == "POST" and not can_install:
            handler._json(403, {"error": "설치 실행 권한이 없습니다.", "code": "installer_forbidden"})
            return True
        # Cookie-authenticated writes require same-origin, not only absence of a bad origin.
        if claims is not None and handler.command == "POST" and not handler.headers.get("Origin"):
            handler._json(403, {"error": "Origin required"})
            return True
        streaming = False
        try:
            lengths = handler.headers.get_all("Content-Length", [])
            if len(lengths) > 1 or handler.headers.get("Transfer-Encoding"):
                raise ValueError("Invalid request framing")
            size = int(lengths[0]) if lengths else 0
            if size < 0 or size > MAX_REQUEST or (handler.command == "GET" and size):
                raise ValueError("Invalid request length")
            if handler.command == "POST" and "application/json" not in handler.headers.get("Content-Type", ""):
                raise ValueError("Content-Type must be application/json")
            body = handler.rfile.read(size) if size else None
            endpoint, secret = self.endpoints[name]
            origin = f"http://127.0.0.1:{endpoint.port}"
            headers = {"Host": endpoint.netloc, "Origin": origin, "Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            if name == "installer":
                headers["X-Console-Token"] = secret
            else:
                # Cognito sub is immutable; do not accept browser-supplied identity headers.
                subject = str(claims.get("sub", "")) if claims is not None else "local-operator"
                if not subject or not subject.isascii() or not subject.isprintable() or len(subject) > 200:
                    raise ValueError("Invalid authenticated subject")
                # Only a Cognito-verified address is forwarded; it is never taken from the browser.
                verified = verified_email(claims)
                if verified:
                    headers["X-DBOps-Verified-Email"] = verified
                headers.update({
                    "X-DBOps-Federation-Secret": secret,
                    "X-DBOps-User": subject,
                    "X-DBOps-Role": central_role,
                    "X-DBOps-Session": hashlib.sha256(session_id.encode()).hexdigest(),
                    "X-CSRF-Token": handler.headers.get("X-CSRF-Token", ""),
                })
            path = "/api/" + "/".join(pieces[3:])
            if parsed.query:
                path += "?" + parsed.query
            connection = http.client.HTTPConnection("127.0.0.1", endpoint.port, timeout=120)
            try:
                connection.request(handler.command, path, body=body, headers=headers)
                response = connection.getresponse()
                content_type = response.getheader("Content-Type", "application/json")
                if response.status == 200 and content_type.startswith("text/event-stream"):
                    streaming = True
                    handler._sse_headers()
                    while chunk := response.read1(16384):
                        handler.wfile.write(chunk)
                        handler.wfile.flush()
                else:
                    data = response.read(MAX_RESPONSE + 1)
                    if len(data) > MAX_RESPONSE:
                        raise OSError("Upstream response too large")
                    # Never forward Set-Cookie, redirects, hop-by-hop or upstream auth headers.
                    handler._send(response.status, data, content_type)
            finally:
                connection.close()
        except ValueError as error:
            handler._json(400, {"error": str(error)})
        except (OSError, http.client.HTTPException):
            if not streaming:
                handler._json(503, {"error": f"{name} 서비스에 연결할 수 없습니다. 잠시 후 다시 시도하세요.",
                                    "code": "module_unavailable"})
        return True
