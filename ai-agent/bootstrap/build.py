"""
DB 계정 부트스트랩 Lambda 패키지 빌드.

산출물: ai-agent/bootstrap/build/db-bootstrap.zip (arm64 / python3.12)
실행: python3 build.py
"""

import functools
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

DIR = Path(__file__).resolve().parent
BUILD_DIR = DIR / "build"
PKG_DIR = BUILD_DIR / "package"

# 마스터 접속용 드라이버 (boto3 는 Lambda 런타임 내장)
LAMBDA_DEPS = ["psycopg2-binary==2.9.13", "pymysql==1.2.3", "pymssql==2.4.6"]


def _run(argv, **kwargs):
    """argv 를 셸 없이 실행한다 (subprocess.run 과 같은 인자 · 반환값). 목록이 아닌 argv 와 shell=True 는 거부한다."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def main() -> None:
    if PKG_DIR.exists():
        shutil.rmtree(PKG_DIR)
    PKG_DIR.mkdir(parents=True)
    shutil.copy2(DIR / "src" / "bootstrap.py", PKG_DIR / "bootstrap.py")
    # Lambda python3.12 = Amazon Linux 2023 (glibc 2.34) arm64 바이너리 휠
    _run(
        [sys.executable, "-m", "pip", "install", "--quiet", "--target", str(PKG_DIR),
         "--platform", "manylinux2014_aarch64", "--platform", "manylinux_2_28_aarch64",
         "--implementation", "cp", "--python-version", "3.12", "--only-binary=:all:", *LAMBDA_DEPS],
        check=True,
    )
    zip_path = BUILD_DIR / "db-bootstrap.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(PKG_DIR.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                zf.write(f, f.relative_to(PKG_DIR))
    print(f"package: {zip_path} ({zip_path.stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    main()
