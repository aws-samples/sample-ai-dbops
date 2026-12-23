"""deploy.sh 가 빌드용 파이썬(BUILD_PYTHON)을 찾는 규칙 (AWS 호출 없음, test_template.py 의 가짜 aws 를 쓴다).

  - BUILD_PYTHON 을 줬는데 실행할 수 없으면 바로 멈춘다. 쓰지 않을 .venv 를 만든 뒤 127 로 끝나지 않는다.
  - env.example 의 기본값처럼 저장소 루트 기준 상대 경로면 어느 디렉터리에서 불러도 찾는다.
  - BUILD_PYTHON 을 주지 않았을 때만 이 폴더의 .venv 를 쓴다 (없으면 만든다).
"""
import os
import sys

from test_template import commands, deploy, parameters  # noqa: F401  (deploy 는 pytest fixture)

ENVIRONMENT = {"APP_SIGNALS_ENVIRONMENT": "eks:shop-cluster/shop"}


def test_unresolvable_build_python_stops_before_anything_else(deploy):
    for value in ("ai-agent/gateway/.venv/bin/python", "/nonexistent/python", "no-such-python-anywhere"):
        code, output, calls = deploy(BUILD_PYTHON=value, **ENVIRONMENT)
        assert code == 1, (value, output)
        assert "BUILD_PYTHON 을 실행할 수 없습니다" in output and value in output
        assert "No such file or directory" not in output
        assert calls == []                                          # aws 를 한 번도 부르지 않았다
        assert not (deploy.package / ".venv").exists(), "쓰지 않을 가상 환경을 만들면 안 된다"
        assert not (deploy.package / "build").exists()


def test_repository_relative_build_python_is_found_from_any_directory(deploy, tmp_path, monkeypatch):
    # 저장소 루트 = 임시 폴더 (deploy.sh 는 <루트>/ai-agent/appsignals-mcp/ 에 복사돼 있다)
    relative = "ai-agent/gateway/.venv/bin/python"
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    os.symlink(sys.executable, target)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)                                    # 저장소 루트가 아닌 곳에서 부른다
    code, output, calls = deploy(BUILD_PYTHON=relative, **ENVIRONMENT)
    assert code == 0, output
    assert parameters(calls)[1] == "CREATE"
    assert (deploy.package / "build" / "appsignals-mcp.zip").exists()
    assert not (deploy.package / ".venv").exists()


def test_absolute_and_path_lookups_still_work(deploy):
    code, output, _ = deploy(BUILD_PYTHON=sys.executable, **ENVIRONMENT)
    assert code == 0, output
    code, output, _ = deploy(BUILD_PYTHON="python3", **ENVIRONMENT)   # PATH 에서 찾는 이름
    assert code == 0, output
    assert not (deploy.package / ".venv").exists()
