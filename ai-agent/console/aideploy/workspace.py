"""AI 스택 배포 작업의 개인 작업 공간.

고정된 배포 스크립트는 자기 옆에 build/ 와 .venv 를 쓴다. 릴리스 트리(또는 체크아웃)에서 그대로 돌리면 트리가
더러워지고, 호스트에서는 업데이트가 작업 중간에 트리를 바꿀 수 있다. 그래서 작업마다 다음을 새로 만든다.

  <work>/src/…           릴리스 루트에서 복사한 고정 소스 (contract.COPY_DIRS / COPY_FILES, COPY_SKIP_DIRS 제외)
  <work>/bin/aws|shasum  두 줄짜리 실행 파일 → <work>/libexec/aws_shim.py | shasum_shim.py
  <work>/aws-config      [profile dbops-ai-deploy] 에 region 만 (웹 모드). 자격 증명은 인스턴스 역할에서 온다
  <work>/aws-credentials 빈 파일 (웹 모드)
  <venv_root>/<key>/     빌드 인터프리터. requirements-build.txt 와 Python 이 같으면 다시 쓴다 (.complete 표시)

이 모듈은 작업 디렉터리, venv 루트, pip 캐시 밖에는 아무것도 쓰지 않는다. 외부 명령(venv, pip)은 호출하는 쪽이
준 run_cmd 로만 실행한다 (러너가 시간 제한·취소·실행 잠금을 건다).
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import sys
from pathlib import Path

from . import contract

HERE = Path(__file__).resolve().parent
REQUIREMENTS = HERE / "requirements-build.txt"
SHIMS = {"aws": "aws_shim.py", "shasum": "shasum_shim.py"}
COMPLETE_MARK = ".complete"
# 러너의 환경에서 자식(스크립트, venv, pip)으로 넘겨도 되는 것 전부. AWS 자격 증명과 스크립트 입력은 없다.
PASS_ENV = ("HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "USER", "LOGNAME", "SSL_CERT_FILE", "AWS_CA_BUNDLE",
            "REQUESTS_CA_BUNDLE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")
LOCAL_PASS_ENV = ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE")      # 로컬 모드: 작업자 자신의 설정


class WorkspaceError(Exception):
    """작업 공간을 만들지 못했다. 문장은 고정된 설명이고 경로나 환경 값을 담지 않는다."""


# ───────────────────────────── 디렉터리 ─────────────────────────────

def _is_link(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def recreate_work_dir(work_dir) -> Path:
    """<state>/work/<배포 id> 를 비우고 새로 만든다. work/ 나 그 아래 디렉터리가 심볼릭 링크면 건드리지 않고 거절한다."""
    work_dir = Path(work_dir)
    parent = work_dir.parent
    if _is_link(parent) or _is_link(work_dir):
        raise WorkspaceError("작업 디렉터리가 심볼릭 링크입니다")
    if parent.name != "work" or not work_dir.name or work_dir.name in (".", ".."):
        raise WorkspaceError("작업 디렉터리 위치가 올바르지 않습니다")
    _private_dir(parent)
    if work_dir.exists():
        if not work_dir.is_dir():
            raise WorkspaceError("작업 디렉터리 자리에 파일이 있습니다")
        shutil.rmtree(work_dir)            # 링크를 따라가지 않는다 (위에서 work_dir 자체가 링크가 아님을 확인)
    work_dir.mkdir(mode=0o700)
    os.chmod(work_dir, 0o700)
    return work_dir


# ───────────────────────────── 소스 사본 ─────────────────────────────

def _copy_file(source: Path, target: Path) -> None:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copyfile(source, target, follow_symlinks=False)
    os.chmod(target, 0o700 if os.access(source, os.X_OK) else 0o600)


def copy_sources(release_root, src_dir) -> list[str]:
    """릴리스 루트의 고정 소스를 src_dir 로 복사한다. → 복사한 파일의 상대 경로 (정렬).

    일반 파일만 복사한다. 심볼릭 링크와 COPY_SKIP_DIRS 이름의 디렉터리는 건너뛴다.
    """
    root, src_dir = Path(release_root), Path(src_dir)
    copied = []
    for rel in contract.COPY_DIRS:
        base = root / rel
        if not base.is_dir() or _is_link(base):
            raise WorkspaceError(f"릴리스에 {rel} 디렉터리가 없습니다")
        for current, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in contract.COPY_SKIP_DIRS and not _is_link(Path(current, d)))
            for name in sorted(files):
                source = Path(current, name)
                if _is_link(source) or not source.is_file():
                    continue
                relpath = source.relative_to(root).as_posix()
                _copy_file(source, src_dir / relpath)
                copied.append(relpath)
    for rel in contract.COPY_FILES:
        source = root / rel
        if not source.is_file() or _is_link(source):
            raise WorkspaceError(f"릴리스에 {rel} 파일이 없습니다")
        _copy_file(source, src_dir / rel)
        copied.append(rel)
    return sorted(copied)


def source_digest(src_dir, relpaths=None) -> str:
    """사본의 지문: 정렬한 경로와 각 파일의 SHA-256 을 이어 다시 SHA-256."""
    src_dir = Path(src_dir)
    if relpaths is None:
        relpaths = [p.relative_to(src_dir).as_posix() for p in src_dir.rglob("*") if p.is_file() and not _is_link(p)]
    total = hashlib.sha256()
    for rel in sorted(relpaths):
        total.update(rel.encode("utf-8") + b"\0" + hashlib.sha256((src_dir / rel).read_bytes()).hexdigest().encode() + b"\n")
    return total.hexdigest()


# ───────────────────────────── aws / shasum 문 ─────────────────────────────

def launcher_text(shim_file: str) -> str:
    """bin/<이름> 의 내용 (두 줄). 경로는 작업 환경 변수에서 읽으므로 따옴표 문제가 없다."""
    return f'#!/bin/sh\nexec "$AI_DEPLOY_PYTHON" -I "$AI_DEPLOY_LIBEXEC/{shim_file}" "$@"\n'


def write_shims(work_dir) -> dict:
    work_dir = Path(work_dir)
    bin_dir, libexec = work_dir / "bin", work_dir / "libexec"
    for directory in (bin_dir, libexec):
        directory.mkdir(mode=0o700)
    for name, shim_file in SHIMS.items():
        shutil.copyfile(HERE / shim_file, libexec / shim_file)
        os.chmod(libexec / shim_file, 0o600)
        launcher = bin_dir / name
        launcher.write_text(launcher_text(shim_file), encoding="utf-8")
        os.chmod(launcher, 0o700)
    return {"bin": str(bin_dir), "libexec": str(libexec)}


# ───────────────────────────── AWS 설정 ─────────────────────────────

def aws_config_text(profile: str, region: str) -> str:
    return f"[profile {profile}]\nregion = {region}\n"


def write_aws_files(work_dir, mode: str, profile: str, region: str) -> dict:
    """웹 모드: region 만 있는 프로파일과 빈 자격 증명 파일. 로컬 모드: 아무것도 쓰지 않는다 (작업자 설정을 그대로 쓴다)."""
    if mode != "web":
        return {"aws_config": None, "aws_credentials": None}
    work_dir = Path(work_dir)
    config, credentials = work_dir / "aws-config", work_dir / "aws-credentials"
    for path, text in ((config, aws_config_text(profile, region)), (credentials, "")):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    return {"aws_config": str(config), "aws_credentials": str(credentials)}


# ───────────────────────────── 환경 ─────────────────────────────

def base_env(environ, *, local: bool = False) -> dict:
    """자식 프로세스 환경의 바탕: 허용 목록에 있는 것만 러너의 환경에서 가져온다."""
    names = PASS_ENV + (LOCAL_PASS_ENV if local else ())
    return {name: environ[name] for name in names if environ.get(name)}


def find_real_aws(path_value: str, work_dir) -> str | None:
    """원래 PATH 에서 찾은 진짜 aws. 작업 디렉터리 안의 것(우리 bin/aws)은 아니다."""
    work = str(Path(work_dir).resolve())
    for directory in (path_value or "").split(os.pathsep):
        if not directory or not os.path.isabs(directory):
            continue
        candidate = os.path.join(directory, "aws")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK) \
                and not os.path.realpath(candidate).startswith(work + os.sep):
            return candidate
    return None


# ───────────────────────────── 빌드 인터프리터 ─────────────────────────────

def venv_key(python: str, requirements: Path = REQUIREMENTS) -> str:
    """venv 디렉터리 이름: requirements-build.txt 내용 + 이 Python(버전, 구현, 경로)의 지문."""
    info = "\n".join([sys.version, sys.implementation.cache_tag or "", os.uname().machine, os.path.realpath(python)])
    h = hashlib.sha256()
    h.update(Path(requirements).read_bytes())
    h.update(b"\0" + info.encode("utf-8"))
    return h.hexdigest()[:24]


def pip_install_argv(venv_python: str, requirements: Path = REQUIREMENTS) -> list[str]:
    return [venv_python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--only-binary=:all:",
            "--require-hashes", "-r", str(requirements)]


def ensure_venv(venv_root, pip_cache, *, python: str, environ, run_cmd, say=lambda text: None,
                requirements: Path = REQUIREMENTS) -> dict:
    """venv_root/<key> 를 만들거나 다시 쓴다. → {"venv", "python", "key", "reused"}.

    run_cmd(argv, env, cwd) → 종료 코드. 0 이 아니면 WorkspaceError.
    """
    venv_root, pip_cache = Path(venv_root), Path(pip_cache)
    if _is_link(venv_root) or _is_link(pip_cache):
        raise WorkspaceError("venv 또는 pip 캐시 디렉터리가 심볼릭 링크입니다")
    _private_dir(venv_root)
    _private_dir(pip_cache)
    key = venv_key(python, requirements)
    venv = venv_root / key
    venv_python = venv / "bin" / "python"
    if _is_link(venv):
        raise WorkspaceError("venv 디렉터리가 심볼릭 링크입니다")
    if (venv / COMPLETE_MARK).is_file() and os.access(venv_python, os.X_OK):
        say(f"빌드 환경을 다시 씁니다 (venv {key})")
        return {"venv": str(venv), "python": str(venv_python), "key": key, "reused": True}
    if venv.exists():
        shutil.rmtree(venv)                # 만들다 만 것: 지우고 다시 만든다
    env = base_env(environ)
    env.update({"PATH": environ.get("PATH", ""), "PIP_CACHE_DIR": str(pip_cache), "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "PIP_NO_INPUT": "1", "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1"})
    say(f"빌드 환경을 만듭니다 (venv {key})")
    if run_cmd([python, "-m", "venv", str(venv)], env, str(venv_root)) != 0:
        raise WorkspaceError("python -m venv 가 실패했습니다")
    if run_cmd(pip_install_argv(str(venv_python), requirements), env, str(venv_root)) != 0:
        raise WorkspaceError("빌드 패키지 설치(pip install --require-hashes)가 실패했습니다")
    (venv / COMPLETE_MARK).write_text(key + "\n", encoding="utf-8")
    return {"venv": str(venv), "python": str(venv_python), "key": key, "reused": False}


# ───────────────────────────── 전체 ─────────────────────────────

def prepare(*, release_root, work_dir, venv_root, pip_cache, mode: str, profile: str, region: str, environ,
            run_cmd, python: str | None = None, say=lambda text: None) -> dict:
    """작업 공간 전체를 만든다 (deploy 작업의 workspace 단계).

    → {"work_dir", "src", "bin", "libexec", "aws_config", "aws_credentials", "source_digest", "files",
       "venv", "venv_python", "venv_key", "venv_reused", "real_aws", "python"}
    """
    python = python or sys.executable
    work = recreate_work_dir(work_dir)
    src = work / "src"
    src.mkdir(mode=0o700)
    files = copy_sources(release_root, src)
    digest = source_digest(src, files)
    say(f"소스 사본: 파일 {len(files)}개, 지문 {digest}")
    out = {"work_dir": str(work), "src": str(src), "source_digest": digest, "files": len(files), "python": python}
    out.update(write_shims(work))
    out.update(write_aws_files(work, mode, profile, region))
    real_aws = find_real_aws(environ.get("PATH", ""), work)
    if not real_aws:
        raise WorkspaceError("PATH 에서 aws CLI 를 찾지 못했습니다")
    out["real_aws"] = real_aws
    venv = ensure_venv(venv_root, pip_cache, python=python, environ=environ, run_cmd=run_cmd, say=say)
    out.update({"venv": venv["venv"], "venv_python": venv["python"], "venv_key": venv["key"],
                "venv_reused": venv["reused"]})
    return out
