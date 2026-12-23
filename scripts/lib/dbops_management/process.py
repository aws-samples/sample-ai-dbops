"""외부 명령 실행 경계. 테스트와 오프라인 검증은 이 클래스만 교체한다.

여기를 통하지 않는 subprocess 호출을 다른 모듈에 두지 않는다 —
그래야 '오프라인 검증(AWS/kubectl/docker 호출 0회)' 을 구조적으로 보장할 수 있다.
"""
import shutil
import subprocess

from .errors import DeployError, OfflineRefused

SECRET_ARG_HINTS = ("password", "secret", "token", "--from-literal")


def _redact(argv):
    """로그에 남길 argv. 비밀값이 섞일 수 있는 인자는 값을 지운다."""
    safe = []
    for item in argv:
        lowered = item.lower()
        if any(hint in lowered for hint in SECRET_ARG_HINTS) and "=" in item:
            safe.append(item.split("=", 1)[0] + "=***")
        else:
            safe.append(item)
    return safe


class Result:
    def __init__(self, argv, code, out, err):
        self.argv, self.code, self.out, self.err = argv, code, out, err

    @property
    def ok(self):
        return self.code == 0


class Runner:
    """실제 실행기. stdin 으로만 비밀값을 넘긴다(명령행·임시파일 금지)."""

    def __init__(self, echo=None, timeout=900):
        self.echo, self.timeout = echo, timeout

    def available(self, tool):
        return shutil.which(tool) is not None

    def require(self, tool, remedy):
        if not self.available(tool):
            raise DeployError("tool_missing", tool + " 명령을 찾을 수 없습니다.", remedy)

    def run(self, argv, stdin=None, check=True, secret_stdin=False):
        if self.echo:
            shown = " ".join(_redact(argv))
            self.echo("$ " + shown + (" <<< (표준입력으로 비밀값 전달)" if secret_stdin else ""))
        run_args = [argv]  # the single positional argument: the caller's exec-form argv list (shell=False)
        try:
            done = subprocess.run(
                *run_args,
                input=stdin.encode() if isinstance(stdin, str) else stdin,
                capture_output=True,
                timeout=self.timeout,
            )
        except FileNotFoundError:
            raise DeployError("tool_missing", argv[0] + " 명령을 찾을 수 없습니다.", "해당 CLI 를 설치하고 PATH 에 두세요.") from None
        except subprocess.TimeoutExpired:
            raise DeployError("command_timeout", " ".join(_redact(argv)) + " 가 시간 내에 끝나지 않았습니다.", "네트워크·클러스터 상태를 확인하고 다시 실행하세요.") from None
        out = done.stdout.decode("utf-8", "replace")
        err = done.stderr.decode("utf-8", "replace")
        result = Result(argv, done.returncode, out, err)
        if check and not result.ok:
            raise DeployError(
                "command_failed",
                " ".join(_redact(argv)) + " 실패 (exit " + str(done.returncode) + ")",
                (err.strip() or out.strip() or "출력 없음")[:1200],
            )
        return result


class OfflineRunner(Runner):
    """오프라인 검증용. 모든 실행을 거부한다(도구 존재 여부만 보고)."""

    def run(self, argv, stdin=None, check=True, secret_stdin=False):
        raise OfflineRefused(argv)


class FakeRunner(Runner):
    """테스트용. (명령 접두사 → Result|예외) 매핑을 선언적으로 받는다."""

    def __init__(self, responses=None, tools=("aws", "kubectl", "docker", "openssl")):
        super().__init__(echo=None)
        self.responses = dict(responses or {})
        self.tools = set(tools)
        self.calls = []
        self.stdins = []

    def available(self, tool):
        return tool in self.tools

    def key(self, argv):
        for size in range(min(len(argv), 6), 0, -1):
            candidate = " ".join(argv[:size])
            if candidate in self.responses:
                return candidate
        return None

    def run(self, argv, stdin=None, check=True, secret_stdin=False):
        self.calls.append(list(argv))
        self.stdins.append(stdin)
        key = self.key(argv)
        if key is None:
            raise AssertionError("FakeRunner 에 등록되지 않은 명령: " + " ".join(argv))
        value = self.responses[key]
        if isinstance(value, BaseException):
            raise value
        code, out, err = value if isinstance(value, tuple) else (0, value, "")
        result = Result(argv, code, out, err)
        if check and not result.ok:
            raise DeployError("command_failed", " ".join(argv) + " 실패", err or out)
        return result
