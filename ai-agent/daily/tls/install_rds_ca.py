"""Build-time only (ai-agent/daily/Dockerfile): install the Amazon RDS global CA bundle pinned by SHA-256.

Writes the bundle as one PEM file for the drivers that take a CA path and every certificate as its
own .crt file for update-ca-certificates. Not copied into /app; nothing here runs in the pod.
"""
import argparse
import hashlib
import os
import re
import sys
import urllib.request

MAX_BUNDLE_BYTES = 4 * 1024 * 1024
PEM_RE = re.compile(rb"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+?-----END CERTIFICATE-----")
TRUST_PREFIX = "rds-global-"
UPDATE_STEPS = ("갱신 절차: 공식 URL 에서 번들을 받아 sha256 을 직접 확인하고, 바뀐 것이 맞으면 "
                "ai-agent/daily/Dockerfile 의 ARG RDS_CA_BUNDLE_SHA256 기본값을 새 값으로 바꾸는 커밋을 만든 뒤 "
                "다시 빌드한다.")


def _https_opener():
    """https 처리기만 가진 opener (urlopen 기본 opener 와 같은 프록시 · 리디렉트 · HTTP 오류 처리).
    file:// · ftp:// · data: 처리기가 없어 리디렉트로도 그쪽 주소는 열리지 않는다."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPRedirectHandler(),
                    urllib.request.HTTPErrorProcessor(), urllib.request.HTTPSHandler()):
        opener.add_handler(handler)
    return opener


def fetch(url, timeout=60):
    if not url.startswith("https://"):
        raise SystemExit("RDS_CA_BUNDLE_URL 은 https 주소여야 한다")
    with _https_opener().open(url, timeout=timeout) as response:
        data = response.read(MAX_BUNDLE_BYTES + 1)
    if len(data) > MAX_BUNDLE_BYTES:
        raise SystemExit(f"RDS CA 번들이 {MAX_BUNDLE_BYTES} bytes 를 넘는다")
    return data


def verify(data, expected):
    expected = (expected or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise SystemExit("RDS_CA_BUNDLE_SHA256 은 64자리 소문자 16진수여야 한다. " + UPDATE_STEPS)
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise SystemExit(f"RDS CA 번들 SHA-256 불일치: 기대값 {expected}, 실제값 {actual}. " + UPDATE_STEPS)
    return actual


def certificates(data):
    found = PEM_RE.findall(data)
    if not found:
        raise SystemExit("RDS CA 번들에서 인증서를 찾지 못했다")
    return [block.replace(b"\r\n", b"\n") + b"\n" for block in found]


def _write(path, data):
    partial = f"{path}.tmp"
    with open(partial, "wb") as handle:
        handle.write(data)
    os.chmod(partial, 0o644)
    os.replace(partial, path)


def install(data, bundle, trust_dir):
    certs = certificates(data)
    os.makedirs(os.path.dirname(bundle), mode=0o755, exist_ok=True)
    os.chmod(os.path.dirname(bundle), 0o755)
    _write(bundle, data)
    os.makedirs(trust_dir, exist_ok=True)
    for name in os.listdir(trust_dir):
        if name.startswith(TRUST_PREFIX) and name.endswith(".crt"):
            os.remove(os.path.join(trust_dir, name))
    for index, cert in enumerate(certs, 1):
        _write(os.path.join(trust_dir, f"{TRUST_PREFIX}{index:03d}.crt"), cert)
    return len(certs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--trust-dir", required=True)
    args = parser.parse_args(argv)
    data = fetch(args.url)
    digest = verify(data, args.sha256)
    count = install(data, args.bundle, args.trust_dir)
    print(f"RDS CA 번들 설치: {args.bundle} sha256={digest} bytes={len(data)} certificates={count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
