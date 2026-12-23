"""
웹 콘솔 EC2 배포 묶음(zip) 만들기. AWS 호출 없음.

  python3 package.py                  → build/console-web-<sha12>.zip 경로를 출력
  BOTO3_VERSION=1.43.122 python3 package.py

묶음 안 구조 (EC2 의 /opt/dbops-console/app 에 그대로 풀린다)
  ai-agent/console/{server.py, module_gateway.py, agent_api.py, web_auth.py, tool_view.py, web/dist/**}
  ai-agent/workflow/src/{checks.py, cognito_jwt.py}     ← agent_api·web_auth 가 파일로 불러온다
  ai-agent/harness-project/prompts/ask.md                ← 후속 질문 프롬프트
  ai-agent/console/{appsignals_api.py, appsignals_routes.py}
  ai-agent/workflow/app_services.json, ai-agent/harness-project/prompts/application/ask.md
                                                          ← 애플리케이션(Application Signals) 화면과 그 후속 질문
  wheels/*.whl, requirements-web.txt                      ← EC2 에서 PyPI 없이 설치 (pip --no-index)
같은 입력이면 같은 zip(같은 해시)이 나오도록 파일 순서와 시각을 고정한다.
"""

import functools
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

DIR = Path(__file__).resolve().parent
AGENT = DIR.parent
BUILD = DIR / "build"
_BOTO3_VERSION_RE = re.compile(r"[0-9]+(\.[0-9]+){0,3}", re.ASCII)


def _boto3_version() -> str:
    """BOTO3_VERSION 환경 변수 (기본 1.43.122). pip 요구 사항 한 줄에 들어가므로 숫자 릴리스 번호만 받는다."""
    value = os.environ.get("BOTO3_VERSION", "1.43.122")
    if not _BOTO3_VERSION_RE.fullmatch(value):
        raise SystemExit(f"BOTO3_VERSION must be a release number like 1.43.122 (got {value!r})")
    return value


BOTO3_VERSION = _boto3_version()
FILES = [
    "console/server.py",
    "console/module_gateway.py",
    "console/agent_api.py",
    "console/web_auth.py",
    "console/tool_view.py",
    "workflow/src/checks.py",
    "workflow/src/cognito_jwt.py",
    "harness-project/prompts/ask.md",
    # 애플리케이션(Application Signals) 화면: server.py main() 이 파일 경로로 불러온다
    "console/appsignals_api.py",
    "console/appsignals_routes.py",
    "workflow/app_services.json",
    "harness-project/prompts/application/ask.md",
]
FIXED_TIME = (2020, 1, 1, 0, 0, 0)


def _run(argv, **kwargs):
    """argv 를 셸 없이 실행한다 (subprocess.run 과 같은 인자 · 반환값). 목록이 아닌 argv 와 shell=True 는 거부한다."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def _wheels(dest: Path) -> list[Path]:
    """EC2(AL2023 arm64, Python 3.11)용 boto3 휠. boto3 와 의존성은 모두 순수 Python 휠이다."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    _run([sys.executable, "-m", "pip", "download", "--quiet", "--only-binary=:all:",
          "--platform", "manylinux2014_aarch64", "--python-version", "3.11", "--implementation", "cp",
          "-d", str(dest), f"boto3=={BOTO3_VERSION}"], check=True)
    return sorted(dest.glob("*.whl"))


def main() -> Path:
    dist = AGENT / "console" / "web" / "dist"
    if not (dist / "index.html").is_file():
        raise SystemExit("화면 빌드 결과가 없습니다: cd ai-agent/console/web && npm ci && npm run build")
    BUILD.mkdir(exist_ok=True)
    wheels = _wheels(BUILD / "wheels")
    entries: list[tuple[str, bytes]] = []
    for rel in FILES:
        entries.append((f"ai-agent/{rel}", (AGENT / rel).read_bytes()))
    for f in sorted(dist.rglob("*")):
        if f.is_file():
            entries.append((f"ai-agent/console/web/dist/{f.relative_to(dist).as_posix()}", f.read_bytes()))
    for w in wheels:
        entries.append((f"wheels/{w.name}", w.read_bytes()))
    entries.append(("requirements-web.txt", f"boto3=={BOTO3_VERSION}\n".encode()))

    tmp = BUILD / "console-web.zip"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in sorted(entries):
            info = zipfile.ZipInfo(name, FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, data)
    sha = hashlib.sha256(tmp.read_bytes()).hexdigest()[:12]
    out = BUILD / f"console-web-{sha}.zip"
    for old in BUILD.glob("console-web-*.zip"):
        old.unlink()
    tmp.rename(out)
    return out


if __name__ == "__main__":
    print(main())
