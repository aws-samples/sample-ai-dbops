"""포트포워드 전용 self-signed TLS 인증서 생성.

왜 필요한가: 콘솔 서버는 비루프백 바인드(0.0.0.0)에 TLS 를 요구한다(기존 guard 유지).
guard 를 우회하는 새 HTTP 모드를 만들지 않고, 대신 '127.0.0.1 로만 접속되는' 인증서를 쓴다.
  - SAN: DNS:localhost, IP:127.0.0.1  → 공인 도메인에 쓸 수 없는 인증서다
  - 외부 공개 경로가 없다(Ingress/LB 없음, 접속은 kubectl port-forward 뿐)
  - 브라우저는 self-signed 경고를 띄운다. 운영자는 아래 지문(SHA-256)으로 신원을 확인한다
키는 파일로 만들어진 뒤 Secret 적용 직후 삭제한다(0700 디렉터리, 로그 출력 없음).
"""
import re

from .errors import DeployError

SUBJECT = "/CN=127.0.0.1/O=DBOps Management Console (port-forward only)"
SAN = "subjectAltName=DNS:localhost,IP:127.0.0.1"
DAYS = "397"


def generate(runner, workdir):
    """openssl 로 키/인증서를 만들고 (cert_pem, key_pem, fingerprint) 를 돌려준다."""
    runner.require("openssl", "openssl 을 설치하거나 CloudShell 에서 실행하세요(CloudShell 에는 포함되어 있습니다).")
    key_path = workdir / "tls.key"
    cert_path = workdir / "tls.crt"
    runner.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes",
            "-days", DAYS,
            "-subj", SUBJECT,
            "-addext", SAN,
            "-addext", "keyUsage=critical,digitalSignature,keyEncipherment",
            "-addext", "extendedKeyUsage=serverAuth",
            "-keyout", str(key_path),
            "-out", str(cert_path),
        ]
    )
    cert = cert_path.read_text(encoding="utf-8")
    key = key_path.read_text(encoding="utf-8")
    if "BEGIN CERTIFICATE" not in cert or "PRIVATE KEY" not in key:
        raise DeployError("tls_generate_failed", "openssl 이 인증서/키를 만들지 못했습니다.", "openssl 버전을 확인하세요(-addext 는 OpenSSL 1.1.1 이상 필요).")
    return cert, key, fingerprint(runner, cert_path)


def fingerprint(runner, cert_path):
    result = runner.run(["openssl", "x509", "-noout", "-fingerprint", "-sha256", "-in", str(cert_path)])
    match = re.search(r"=\s*([0-9A-Fa-f:]{95})", result.out)
    if not match:
        raise DeployError("tls_fingerprint_failed", "인증서 지문을 읽지 못했습니다.", "openssl x509 -fingerprint -sha256 출력 형식을 확인하세요.")
    return match.group(1).upper()


def trust_notice(fp):
    """브라우저 경고 안내문. 지문만 출력하고 인증서/키 본문은 출력하지 않는다."""
    return "\n".join(
        [
            "이 콘솔은 self-signed 인증서를 사용합니다(포트포워드 전용, 외부 공개 없음).",
            "브라우저가 '주의 요함/안전하지 않음' 경고를 띄우는 것이 정상입니다.",
            "  1) https://127.0.0.1:8765 접속",
            "  2) 인증서 세부정보에서 SHA-256 지문이 아래와 같은지 확인한 뒤에만 진행하세요",
            "     " + fp,
            "  3) 지문이 다르면 즉시 중단하고 port-forward 대상과 네임스페이스를 확인하세요",
            "인증서는 SAN 이 localhost/127.0.0.1 뿐이므로 공개 도메인·LB 에 재사용할 수 없습니다.",
        ]
    )
