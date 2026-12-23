"""
Application Signals MCP 런타임 패키지 빌드 스크립트 (AgentCore Runtime direct code).

산출물 (ai-agent/appsignals-mcp/build/):
  - appsignals-mcp.zip : 루트에 main.py + 의존성 (linux aarch64 / Python 3.13 휠)

같은 requirements.txt 와 소스면 같은 zip 이 나오도록 만든다 (타임스탬프·권한 고정, 정렬,
설치 경로가 섞이는 파일 제외). deploy.sh 가 sha256 앞 12자를 S3 키에 넣는다.

실행 (AWS 접근 없음, PyPI 다운로드만):
  python build.py           # 패키지 빌드, 크기와 sha256 출력
"""

import functools
import hashlib
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

MCP_DIR = Path(__file__).resolve().parent
BUILD_DIR = MCP_DIR / "build"
PKG_DIR = BUILD_DIR / "package"
ZIP_PATH = BUILD_DIR / "appsignals-mcp.zip"
REQUIREMENTS = MCP_DIR / "requirements.txt"

# zip 루트에 놓는 런타임 소스. 진입점은 main.py (template.yaml 의 EntryPoint)
RUNTIME_SOURCES = ["main.py", "tool_policy.py", "trace_finder.py", "operation_filter.py"]
# AgentCore Runtime PYTHON_3_13 = linux arm64. 네이티브 휠(pydantic_core, cryptography, rpds, cffi)이 있다
PYTHON_VERSION = "3.13"
PLATFORMS = ["manylinux2014_aarch64", "manylinux_2_28_aarch64"]
# 설치한 머신의 경로·시각이 들어가 해시를 바꾸는 파일 (런타임에는 필요 없음)
SKIP_DIST_INFO = {"RECORD", "INSTALLER", "REQUESTED", "direct_url.json"}
ZIP_LIMIT_BYTES = 250 * 1024 * 1024  # direct code 배포 상한 (zip 기준)


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pinned_requirements() -> dict[str, str]:
    """requirements.txt 의 `이름==버전` 줄 → {정규화 이름: 버전}. 고정되지 않은 줄은 허용하지 않는다."""
    pins: dict[str, str] = {}
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"([A-Za-z0-9._-]+)==([A-Za-z0-9._+!-]+)", line)
        if not m:
            raise SystemExit(f"requirements.txt: 버전이 고정되지 않은 줄: {raw!r}")
        pins[_canonical(m.group(1))] = m.group(2)
    return pins


def installed_distributions() -> dict[str, str]:
    found: dict[str, str] = {}
    for meta in PKG_DIR.glob("*.dist-info/METADATA"):
        text = meta.read_text(encoding="utf-8")
        name = re.search(r"^Name: (.+)$", text, re.M).group(1).strip()
        version = re.search(r"^Version: (.+)$", text, re.M).group(1).strip()
        found[_canonical(name)] = version
    return found


def _packaged(path: Path) -> bool:
    rel = path.relative_to(PKG_DIR)
    if "__pycache__" in rel.parts or path.suffix in (".pyc", ".pyo"):
        return False
    if rel.parts[0] == "bin":  # console script: shebang 에 빌드 머신의 python 경로가 들어간다
        return False
    if len(rel.parts) == 2 and rel.parts[0].endswith(".dist-info") and rel.parts[1] in SKIP_DIST_INFO:
        return False
    return True


def _run(argv, **kwargs):
    """argv 를 셸 없이 실행한다 (subprocess.run 과 같은 인자 · 반환값). 목록이 아닌 argv 와 shell=True 는 거부한다."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def build_package() -> None:
    if PKG_DIR.exists():
        shutil.rmtree(PKG_DIR)
    PKG_DIR.mkdir(parents=True)

    platform_args = [arg for p in PLATFORMS for arg in ("--platform", p)]
    _run(
        [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-compile",
         "--target", str(PKG_DIR), *platform_args, "--implementation", "cp",
         "--python-version", PYTHON_VERSION, "--only-binary=:all:", "-r", str(REQUIREMENTS)],
        check=True,
    )
    pins, found = pinned_requirements(), installed_distributions()
    if pins != found:
        extra = {k: v for k, v in found.items() if pins.get(k) != v}
        missing = {k: v for k, v in pins.items() if found.get(k) != v}
        raise SystemExit(f"설치 결과가 requirements.txt 와 다릅니다. 고정 누락/불일치: {extra} 설치 안 됨: {missing}")

    for name in RUNTIME_SOURCES:
        if (PKG_DIR / name).exists():
            raise SystemExit(f"의존성과 이름이 겹칩니다: {name}")
        shutil.copyfile(MCP_DIR / name, PKG_DIR / name)

    files = sorted((f for f in PKG_DIR.rglob("*") if f.is_file() and _packaged(f)),
                   key=lambda f: f.relative_to(PKG_DIR).as_posix())
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for f in files:
            # 해시가 빌드마다 바뀌지 않도록 타임스탬프·권한 고정
            info = zipfile.ZipInfo(f.relative_to(PKG_DIR).as_posix(), date_time=(2020, 1, 1, 0, 0, 0))
            info.external_attr = (0o755 if f.suffix == ".so" else 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, f.read_bytes(), compresslevel=9)

    size = ZIP_PATH.stat().st_size
    if size > ZIP_LIMIT_BYTES:
        raise SystemExit(f"zip 이 direct code 상한(250 MB)을 넘습니다: {size} bytes")
    unzipped = sum(f.stat().st_size for f in files)
    digest = hashlib.sha256(ZIP_PATH.read_bytes()).hexdigest()
    natives = sorted(f.relative_to(PKG_DIR).as_posix() for f in files if f.suffix == ".so")
    print(f"package: {ZIP_PATH.name} ({size} bytes, {size / 1048576:.1f} MiB; "
          f"unzipped {unzipped / 1048576:.1f} MiB; {len(files)} files; {len(found)} distributions)")
    print(f"native: {', '.join(natives)}")
    print(f"sha256: {digest}")


if __name__ == "__main__":
    BUILD_DIR.mkdir(exist_ok=True)
    build_package()
