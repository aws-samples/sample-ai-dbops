"""Origin checks for an IP-restricted CloudFront entry point.

The viewer-request function admits the operator's IPv4 address and overwrites
the viewer-host header. API Gateway reaches the private BFF through a VPC link.
The BFF requires the distribution's secret origin header as a second boundary.
No user directory or separate login service is used.
"""
import json
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


def equal(left, right):
    return secrets.compare_digest(str(left).encode(), str(right).encode())


# CloudFront address (*.cloudfront.net) or the stack's optional custom domain (DomainName parameter):
# lowercase DNS labels only, so the value cannot carry ports, paths or nginx/header syntax.
PUBLIC_HOST_PATTERN = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]"


@dataclass(frozen=True)
class PublicEntry:
    public_origin: str
    origin_secret: str
    account_id: str
    region: str

    def __post_init__(self):
        u = urlparse(self.public_origin)
        if (u.scheme != "https" or u.netloc != u.hostname or u.path or u.query or u.fragment
                or not re.fullmatch(PUBLIC_HOST_PATTERN, u.hostname or "")):
            raise ValueError("Expected the HTTPS CloudFront origin")
        if not re.fullmatch(r"[A-Za-z0-9]{32,128}", self.origin_secret):
            raise ValueError("Missing origin proof")
        if not re.fullmatch(r"\d{12}", self.account_id):
            raise ValueError("Invalid deployment account")
        if not re.fullmatch(r"[a-z]{2}-[a-z]+-\d", self.region):
            raise ValueError("Invalid deployment region")

    @property
    def host(self):
        return urlparse(self.public_origin).hostname

    def trusted(self, headers):
        return (equal(headers.get("X-Installer-Viewer-Host", ""), self.host)
                and equal(headers.get("X-Installer-Origin", ""), self.origin_secret))

    def origin_allowed(self, headers, method):
        origin = headers.get("Origin")
        return (method == "GET" and origin is None) or equal(origin, self.public_origin)

    @classmethod
    def load(cls, path):
        data = json.loads(Path(path).read_text())
        return cls(**{field: data[field] for field in cls.__dataclass_fields__})
