"""
AI 스택 배포 작업 공간(aideploy/workspace.py)과 빌드 요구 사항(aideploy/requirements-build.txt) 오프라인 시험.

실제 venv 를 만들지 않고 pip 도 실행하지 않는다: 외부 명령은 주입한 run_cmd 가 받아 적기만 한다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_workspace.py
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.markers import Marker

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import runner_kit as kit  # noqa: E402
from aideploy import contract, workspace  # noqa: E402

REPO = kit.REPO
PLANTED_MARK = "planted"        # 운영자 셸에서 새어 들어오면 안 되는 가짜 값
REQUIREMENTS = CONSOLE / "aideploy" / "requirements-build.txt"
FROZEN_REQUIREMENTS = REPO / "ai-agent" / "gateway" / "requirements-build.txt"


class Commands:
    """run_cmd 대역: 명령을 적고, `python -m venv <dir>` 은 디렉터리만 만든다."""

    def __init__(self, codes=(0, 0)):
        self.calls, self.codes = [], list(codes)

    def __call__(self, argv, env, cwd):
        self.calls.append({"argv": list(argv), "env": dict(env), "cwd": cwd})
        code = self.codes[min(len(self.calls) - 1, len(self.codes) - 1)]
        if argv[1:3] == ["-m", "venv"] and code == 0:
            (Path(argv[3]) / "bin").mkdir(parents=True)
            os.symlink(sys.executable, Path(argv[3]) / "bin" / "python")
        return code


@pytest.fixture
def site(tmp_path):
    release = kit.make_release(tmp_path / "release")
    state = kit.make_state(tmp_path / "state")
    bin_dir = kit.fake_bin(tmp_path / "realbin")
    environ = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "AWS_SECRET_ACCESS_KEY": PLANTED_MARK,
               "HTTPS_PROXY": "http://proxy.example.internal:3128", "HARNESS_NAME": "planted"}

    def prepare(run_cmd=None, **overrides):
        args = {"release_root": release, "work_dir": state / "work" / kit.DEPLOYMENT_ID, "venv_root": state / "venv",
                "pip_cache": state / "pip-cache", "mode": "web", "profile": contract.WEB_PROFILE,
                "region": kit.REGION, "environ": environ, "run_cmd": run_cmd or Commands()}
        args.update(overrides)
        return workspace.prepare(**args)

    return release, state, prepare, tmp_path


def files_under(root: Path) -> set:
    return {p.relative_to(root).as_posix() for p in Path(root).rglob("*") if p.is_file() or p.is_symlink()}


# ───────────────────────────── 소스 사본 ─────────────────────────────

def test_workspace__copies_exactly_the_subset(site):
    release, state, prepare, _ = site
    made = prepare()
    copied = files_under(Path(made["src"]))
    expected = set(contract.COPY_FILES)
    for rel in contract.COPY_DIRS:
        expected |= {f"{rel}/template.yaml", f"{rel}/src/module.py"}
    expected |= set(contract.SCRIPTS.values())
    assert copied == expected
    assert made["files"] == len(expected)
    for rel in expected:                                                      # 내용이 같다
        assert (Path(made["src"]) / rel).read_bytes() == (release / rel).read_bytes()
    parts = {part for rel in copied for part in Path(rel).parts}
    assert not parts & set(contract.COPY_SKIP_DIRS)                           # build, .venv, __pycache__, tests, node_modules
    assert not [p for p in Path(made["src"]).rglob("*") if p.is_symlink()]    # 링크는 복사하지 않는다
    assert not (Path(made["src"]) / "ai-agent" / "console").exists()
    assert not (Path(made["src"]) / "custom-metrics" / "not-copied.yaml").exists()


def test_workspace__real_release_copy_is_the_tracked_files_of_the_copied_directories(tmp_path):
    """실제 저장소를 릴리스 루트로: 사본은 git 이 아는 파일(건너뛸 디렉터리 제외)과 같다. 저장소에는 쓰지 않는다.

    git 이 아는 파일 = 추적 중인 파일과 아직 커밋하지 않은 새 파일 (무시되는 파일은 아니다). 릴리스 묶음
    (unified-console/host/package.py) 이 파일을 고르는 방법과 같다.
    """
    assert len(contract.COPY_DIRS) == 11 and "ai-agent/appsignals-mcp" in contract.COPY_DIRS      # 서비스 조사 도구 포함
    listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-c", "-o", "--exclude-standard", "--",
                             *contract.COPY_DIRS, *contract.COPY_FILES],
                            capture_output=True, text=True, check=True).stdout.split("\n")
    tracked = {rel for rel in listed if rel and not set(Path(rel).parts[:-1]) & set(contract.COPY_SKIP_DIRS)}
    before = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"], capture_output=True, text=True).stdout
    src = tmp_path / "src"
    copied = workspace.copy_sources(REPO, src)
    untracked = set(copied) - tracked            # 무시되는 로컬 파일(.DS_Store 등)이 있을 수는 있다. 추적 파일은 빠짐없이 있어야 한다
    assert tracked <= set(copied)
    assert not [rel for rel in untracked if rel.endswith((".py", ".sh", ".yaml", ".json", ".md"))], untracked
    for script in contract.SCRIPTS.values():
        assert script in copied and (src / Path(script).parent / "template.yaml").is_file()
    assert "ai-agent/deploy-common.sh" in copied and "custom-metrics/monitoring-config.yaml" in copied
    # 서비스 조사 도구: 콘솔 작업용 스크립트가 부르는 파일이 사본에 있고, 시험 폴더는 복사하지 않는다
    tool = "ai-agent/appsignals-mcp/"
    for name in ("deploy-console.sh", "build.py", "requirements.txt", "main.py", "smoke.py", "console_calls.py"):
        assert tool + name in copied, name
    assert not [rel for rel in copied if rel.startswith(tool + "tests/")]
    assert contract.APP_SERVICES_FILE in copied                 # 워크플로 빌드가 읽는 서비스 목록 (기본값은 빈 목록)
    assert subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"], capture_output=True, text=True).stdout == before


def test_workspace__missing_directory_or_file_in_the_release_is_an_error(site):
    release, state, prepare, _ = site
    (release / "custom-metrics" / "monitoring-config.yaml").unlink()
    with pytest.raises(workspace.WorkspaceError):
        prepare()
    assert not (state / "venv").exists()                                      # 사본이 안 되면 venv 까지 가지 않는다


def test_workspace__source_digest_is_deterministic_and_follows_content(site):
    release, state, prepare, _ = site
    first = prepare()["source_digest"]
    assert re.fullmatch(r"[0-9a-f]{64}", first)
    assert prepare()["source_digest"] == first
    assert workspace.source_digest(state / "work" / kit.DEPLOYMENT_ID / "src") == first      # 경로 목록 없이도 같다
    (release / "ai-agent" / "gateway" / "src" / "module.py").write_text("NAME = 'changed'\n", encoding="utf-8")
    changed = prepare()["source_digest"]
    assert changed != first
    (release / "ai-agent" / "gateway" / "build" / "left-out.txt").write_text("changed too\n", encoding="utf-8")
    assert prepare()["source_digest"] == changed                              # 복사하지 않는 파일은 지문에 없다


# ───────────────────────────── 쓰는 범위 ─────────────────────────────

def test_workspace__never_writes_outside_the_state_directory(site):
    release, state, prepare, tmp_path = site
    before_release, before_bin = kit.tree(release), kit.tree(tmp_path / "realbin")
    outside = (tmp_path / "outside-of-release.txt").read_bytes()
    prepare()
    assert kit.tree(release) == before_release                                # 릴리스 트리는 그대로다
    assert kit.tree(tmp_path / "realbin") == before_bin
    assert (tmp_path / "outside-of-release.txt").read_bytes() == outside
    assert {p.name for p in tmp_path.iterdir()} == {"release", "state", "realbin", "outside-of-release.txt"}
    assert {p.name for p in state.iterdir()} == {"requests", "work", "venv", "pip-cache"}
    assert {p.name for p in (state / "work").iterdir()} == {kit.DEPLOYMENT_ID}
    assert {p.name for p in (state / "work" / kit.DEPLOYMENT_ID).iterdir()} == {
        "src", "bin", "libexec", "aws-config", "aws-credentials"}


def test_workspace__work_directory_is_recreated_every_time(site):
    _, state, prepare, _ = site
    made = prepare()
    stale = Path(made["work_dir"]) / "src" / "ai-agent" / "gateway" / "build"
    stale.mkdir()
    (stale / "old.zip").write_text("old", encoding="utf-8")
    (Path(made["work_dir"]) / "leftover").write_text("old", encoding="utf-8")
    prepare()
    assert not stale.exists() and not (Path(made["work_dir"]) / "leftover").exists()
    assert oct((state / "work").stat().st_mode & 0o777) == oct(0o700)
    assert oct(Path(made["work_dir"]).stat().st_mode & 0o777) == oct(0o700)


def test_workspace__refuses_a_symlinked_work_directory(site):
    _, state, prepare, tmp_path = site
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious.txt").write_text("keep me", encoding="utf-8")
    os.symlink(victim, state / "work")                                        # work/ 자체가 링크
    with pytest.raises(workspace.WorkspaceError):
        prepare()
    assert (victim / "precious.txt").read_text(encoding="utf-8") == "keep me" and list(victim.iterdir()) == [victim / "precious.txt"]

    (state / "work").unlink()
    (state / "work").mkdir()
    os.symlink(victim, state / "work" / kit.DEPLOYMENT_ID)                    # work/<id> 가 링크
    with pytest.raises(workspace.WorkspaceError):
        prepare()
    assert list(victim.iterdir()) == [victim / "precious.txt"]

    with pytest.raises(workspace.WorkspaceError):                             # work/ 아래가 아닌 자리
        workspace.recreate_work_dir(victim)
    assert list(victim.iterdir()) == [victim / "precious.txt"]


def test_workspace__refuses_symlinked_venv_or_pip_cache(site):
    _, state, prepare, tmp_path = site
    victim = tmp_path / "victim"
    victim.mkdir()
    os.symlink(victim, state / "venv")
    commands = Commands()
    with pytest.raises(workspace.WorkspaceError):
        prepare(commands)
    assert commands.calls == [] and list(victim.iterdir()) == []


# ───────────────────────────── aws / shasum 문, AWS 설정 ─────────────────────────────

def test_workspace__launchers_are_executable_and_private(site):
    _, _, prepare, _ = site
    made = prepare()
    for name, shim_file in workspace.SHIMS.items():
        launcher = Path(made["bin"]) / name
        assert os.access(launcher, os.X_OK) and oct(launcher.stat().st_mode & 0o777) == oct(0o700)
        assert launcher.read_text(encoding="utf-8") == workspace.launcher_text(shim_file)
        assert (Path(made["libexec"]) / shim_file).read_bytes() == (CONSOLE / "aideploy" / shim_file).read_bytes()
    assert sorted(p.name for p in Path(made["bin"]).iterdir()) == ["aws", "shasum"]
    # 진짜 aws 는 원래 PATH 에서 찾은 것이고, 우리 bin/aws 가 아니다
    assert made["real_aws"].endswith("/realbin/aws")


def test_workspace__real_aws_is_never_the_shim_itself(site, tmp_path):
    _, state, prepare, _ = site
    made = prepare()
    stale_path = os.pathsep.join([made["bin"], "relative/dir", "", str(tmp_path / "realbin")])
    assert workspace.find_real_aws(stale_path, made["work_dir"]) == str(tmp_path / "realbin" / "aws")
    assert workspace.find_real_aws(made["bin"], made["work_dir"]) is None
    with pytest.raises(workspace.WorkspaceError):                             # aws 가 없으면 venv 를 만들기 전에 멈춘다
        prepare(environ={"PATH": "/nonexistent-bin"})


def test_workspace__aws_config_for_web_mode_is_region_only_with_empty_credentials(site):
    _, _, prepare, _ = site
    made = prepare()
    config, credentials = Path(made["aws_config"]), Path(made["aws_credentials"])
    assert config.read_text(encoding="utf-8") == f"[profile {contract.WEB_PROFILE}]\nregion = {kit.REGION}\n"
    assert credentials.read_bytes() == b""
    for path in (config, credentials):
        assert oct(path.stat().st_mode & 0o777) == oct(0o600)
    text = config.read_text(encoding="utf-8")
    assert "aws_access_key_id" not in text and "role_arn" not in text and "credential" not in text


def test_workspace__aws_config_for_local_mode_is_passed_through(site):
    _, _, prepare, _ = site
    made = prepare(mode="local", profile="operator-profile")
    assert made["aws_config"] is None and made["aws_credentials"] is None
    assert sorted(p.name for p in Path(made["work_dir"]).iterdir()) == ["bin", "libexec", "src"]
    environ = {"AWS_PROFILE": "operator-profile", "AWS_CONFIG_FILE": "/home/op/.aws/config", "HOME": "/home/op",
               "AWS_SHARED_CREDENTIALS_FILE": "/home/op/.aws/credentials", "AWS_SECRET_ACCESS_KEY": PLANTED_MARK,
               "AWS_SESSION_TOKEN": PLANTED_MARK, "MODEL_ID": "planted"}
    assert workspace.base_env(environ, local=True) == {
        "HOME": "/home/op", "AWS_CONFIG_FILE": "/home/op/.aws/config",
        "AWS_SHARED_CREDENTIALS_FILE": "/home/op/.aws/credentials"}
    assert workspace.base_env(environ) == {"HOME": "/home/op"}                # 웹 모드: 작업자 설정도 넘기지 않는다


# ───────────────────────────── 빌드 인터프리터 ─────────────────────────────

def test_workspace__venv_is_created_once_and_reused_by_digest(site):
    _, state, prepare, _ = site
    commands = Commands()
    first = prepare(commands)
    assert [c["argv"][1:3] for c in commands.calls] == [["-m", "venv"], ["-m", "pip"]]
    assert first["venv_reused"] is False
    venv = Path(first["venv"])
    assert venv.parent == state / "venv" and venv.name == first["venv_key"] == workspace.venv_key(sys.executable)
    assert (venv / workspace.COMPLETE_MARK).is_file() and first["venv_python"] == str(venv / "bin" / "python")
    assert commands.calls[0]["argv"] == [sys.executable, "-m", "venv", str(venv)]

    again = Commands()
    second = prepare(again)
    assert again.calls == [] and second["venv_reused"] is True and second["venv"] == first["venv"]

    (venv / workspace.COMPLETE_MARK).unlink()                                 # 만들다 만 venv: 지우고 다시 만든다
    (venv / "half-installed").write_text("x", encoding="utf-8")
    third = Commands()
    prepare(third)
    assert len(third.calls) == 2 and not (venv / "half-installed").exists() and (venv / workspace.COMPLETE_MARK).is_file()


def test_workspace__venv_key_follows_requirements_and_python(tmp_path):
    other = tmp_path / "requirements-build.txt"
    other.write_bytes(REQUIREMENTS.read_bytes() + b"# changed\n")
    key = workspace.venv_key(sys.executable)
    assert re.fullmatch(r"[0-9a-f]{24}", key)
    assert workspace.venv_key(sys.executable, other) != key
    assert workspace.venv_key("/usr/bin/another-python") != key
    assert workspace.venv_key(sys.executable) == key


def test_workspace__failed_venv_or_pip_leaves_no_complete_marker(site):
    _, state, prepare, _ = site
    for codes in ((1, 0), (0, 1)):
        with pytest.raises(workspace.WorkspaceError):
            prepare(Commands(codes))
        assert not list((state / "venv").glob(f"*/{workspace.COMPLETE_MARK}"))
    commands = Commands()
    assert prepare(commands)["venv_reused"] is False and len(commands.calls) == 2


def test_workspace__pip_command_line_requires_hashes_and_binary_wheels(site):
    _, state, prepare, _ = site
    commands = Commands()
    made = prepare(commands)
    pip = commands.calls[1]
    assert pip["argv"] == workspace.pip_install_argv(made["venv_python"])
    assert pip["argv"][:4] == [made["venv_python"], "-m", "pip", "install"]
    assert "--require-hashes" in pip["argv"] and "--only-binary=:all:" in pip["argv"]
    assert pip["argv"][-2:] == ["-r", str(REQUIREMENTS)]
    assert not any(arg.startswith(("--index-url", "--extra-index-url", "--trusted-host", "--no-deps")) for arg in pip["argv"])
    for call in commands.calls:                                               # venv·pip 의 환경도 허용 목록이다
        env = call["env"]
        assert env["PIP_CACHE_DIR"] == str(state / "pip-cache") and env["PIP_NO_INPUT"] == "1"
        assert env["HTTPS_PROXY"] == "http://proxy.example.internal:3128"
        assert "AWS_SECRET_ACCESS_KEY" not in env and "HARNESS_NAME" not in env
        assert not [name for name in env if name.startswith("AWS_") and name != "AWS_CA_BUNDLE"]


# ───────────────────────────── requirements-build.txt ─────────────────────────────

def requirement_lines(path: Path) -> list:
    """→ [(이름, 버전 지정, 마커, [해시])]. 주석과 줄 이음을 정리한 논리 줄 단위."""
    text = path.read_text(encoding="utf-8").replace("\\\n", " ")
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        hashes = re.findall(r"--hash=(\S+)", line)
        spec = re.sub(r"--hash=\S+", "", line).strip()
        spec, _, marker = (part.strip() for part in spec.partition(";"))
        match = re.fullmatch(r"([A-Za-z0-9._-]+)\s*(.*)", spec)
        out.append((match.group(1).lower().replace("_", "-"), match.group(2).strip(), marker, hashes))
    return out


def test_workspace__every_requirement_line_is_pinned_and_hashed():
    lines = requirement_lines(REQUIREMENTS)
    assert len(lines) >= 15
    for name, spec, _, hashes in lines:
        assert re.fullmatch(r"==[0-9][0-9A-Za-z.]*", spec), (name, spec)       # 정확한 버전 하나
        assert hashes, name
        for value in hashes:
            assert re.fullmatch(r"sha256:[0-9a-f]{64}", value), (name, value)
        assert len(set(hashes)) == len(hashes)
    names = [name for name, _, _, _ in lines]
    assert sorted(names) == sorted([*set(names), "numpy"])                    # numpy 만 두 줄, 나머지는 한 줄씩
    text = REQUIREMENTS.read_text(encoding="utf-8")
    assert "--index-url" not in text and "http" not in text.replace("https://pypi.org", "")


def test_workspace__pins_equal_the_frozen_build_requirements_except_boto3():
    ours = {(name, marker): spec for name, spec, marker, _ in requirement_lines(REQUIREMENTS)}
    frozen = {name: spec for name, spec, _, _ in requirement_lines(FROZEN_REQUIREMENTS)}
    frozen_numpy = {(spec, marker) for name, spec, marker, _ in requirement_lines(FROZEN_REQUIREMENTS) if name == "numpy"}
    assert set(frozen) == {"boto3", "pyyaml", "psycopg2-binary", "pymysql", "requests", "structlog", "numpy", "pglast",
                           "pytest"}                                          # 고정 파일이 바뀌면 여기서 걸린다
    for name, spec in frozen.items():
        if name in ("numpy", "boto3", "pytest"):
            continue
        assert ours[(name, "")] == spec, name
    assert not [key for key in ours if key[0] == "pytest"]                    # pytest 는 넣지 않는다
    assert ours[("boto3", "")] == "==1.44.4" and frozen["boto3"] == ">=1.43.122"
    assert ours[("botocore", "")] == "==1.44.4"
    assert frozen_numpy == {(spec, marker) for name, spec, marker, _ in requirement_lines(REQUIREMENTS) if name == "numpy"}
    assert ours[("numpy", 'python_version < "3.12"')] == "==2.4.6"
    assert ours[("numpy", 'python_version >= "3.12"')] == "==2.5.4"


def test_workspace__requirements_cover_every_package_the_frozen_file_would_pull_in():
    """전이 의존성까지 고정: --require-hashes 는 목록에 없는 패키지를 하나라도 만나면 설치를 거부한다."""
    names = {name for name, _, _, _ in requirement_lines(REQUIREMENTS)}
    assert {"botocore", "jmespath", "s3transfer", "python-dateutil", "six", "urllib3", "certifi", "charset-normalizer",
            "idna"} <= names
    assert names == {"boto3", "pyyaml", "psycopg2-binary", "pymysql", "requests", "structlog", "numpy", "pglast",
                     "botocore", "jmespath", "s3transfer", "python-dateutil", "six", "urllib3", "certifi",
                     "charset-normalizer", "idna", "pip"}


def test_workspace__requirements_pin_a_pip_that_honours_the_target_python_version():
    """호스트 기본 pip 22.3.1 은 --python-version 3.12 설치에서 numpy 2.5.4 를 거부했다 (실환경 2026-11-18)."""
    pins = {name: spec for name, spec, _, _ in requirement_lines(REQUIREMENTS)}
    assert pins["pip"] == "==26.3"


@pytest.mark.parametrize("version, expected", [("3.11", "==2.4.6"), ("3.12", "==2.5.4"),
                                                     ("3.13", "==2.5.4")])
def test_gateway_build_numpy_matches_supported_python_branch(version, expected):
    lines = requirement_lines(FROZEN_REQUIREMENTS)
    numpy = [spec for name, spec, marker, _ in lines
             if name == "numpy" and (not marker or Marker(marker).evaluate({"python_version": version}))]
    assert numpy == [expected]
    assert {(spec, marker) for name, spec, marker, _ in lines if name == "numpy"} == {
        ("==2.4.6", 'python_version < "3.12"'), ("==2.5.4", 'python_version >= "3.12"')}


def test_gateway_build_bootstraps_the_same_pinned_pip_as_aideploy():
    pins = {name: spec for name, spec, _, _ in requirement_lines(REQUIREMENTS)}
    deploy = (REPO / "ai-agent/gateway/deploy.sh").read_text(encoding="utf-8")
    command = f'"$PY" -m pip install --quiet "pip{pins["pip"]}"'
    assert command in deploy
    assert deploy.index(command) < deploy.index('-r "${DIR}/requirements-build.txt"')
