"""AI 스택 배포 작업에서 고정된 배포 스크립트가 부르는 `aws` 를 대신 받는 얇은 문.

스크립트는 `command aws --profile … --region … <서비스> <작업> …` 으로 부른다 (ai-agent/deploy-common.sh).
작업의 PATH 맨 앞에 있는 bin/aws 가 이 파일을 실행하고, 이 파일은 네 가지 중 하나만 한다.

  role    cloudformation deploy: --stack-name 이 이 작업이 배포하는 스택 이름(AI_DEPLOY_STACKS: 다섯 스택, 그리고
          서비스 조사를 켠 배포에서는 <ENV>-appsignals-mcp) 중 하나일 때만
          --role-arn <배포 전용 역할> 을 붙여 진짜 CLI 로 넘긴다 (이미 --role-arn 이 있으면 거절)
  refuse  그 밖에 스택을 바꾸는 CloudFormation 작업 (create-stack, update-stack, delete-stack, 변경 세트,
          스택 정책, 종료 보호, 롤백 제어 등 읽기 전용이 아닌 모든 것) → 종료 코드 64
  answer  amp list-workspaces 이고 AI_DEPLOY_AMP_NONE=1 일 때: AWS 를 부르지 않고 `None` 한 줄을 낸다
          (gateway/deploy.sh 가 별칭으로 워크스페이스를 스스로 고르지 못하게 한다)
  pass    나머지는 그대로 진짜 CLI 로 넘긴다 (os.execv)

TLS 인증서 검증을 끄는 옵션(--no-v 로 시작하는 모든 옵션: 줄여 쓴 형태 포함)은 위치와 서비스에 관계없이 거절한다.

표준 라이브러리만 쓰고 다른 모듈을 import 하지 않는다: 작업 디렉터리의 libexec/ 로 복사되어 혼자 실행된다.
환경 변수: AI_DEPLOY_REAL_AWS (진짜 aws 의 절대 경로), AI_DEPLOY_CFN_ROLE_ARN, AI_DEPLOY_STACKS (쉼표로 이은
스택 이름), AI_DEPLOY_AMP_NONE.
"""
import os
import sys

REFUSED = 64

# 서비스 이름 앞에 올 수 있는 전역 옵션. 값이 따라오는 것과 아닌 것을 구분해야 서비스·작업을 찾을 수 있다.
GLOBAL_WITH_VALUE = frozenset({
    "--profile", "--region", "--endpoint-url", "--output", "--query", "--color", "--ca-bundle",
    "--cli-read-timeout", "--cli-connect-timeout", "--cli-binary-format",
})
GLOBAL_FLAGS = frozenset({
    "--debug", "--no-paginate", "--no-sign-request", "--no-cli-pager", "--cli-auto-prompt",
    "--no-cli-auto-prompt", "--version",
})

# 인증서 검증을 끄는 CLI 전역 옵션과 그 줄임 형태는 모두 이 머리로 시작한다 (다른 전역 옵션은 이 머리를 쓰지 않는다).
# 배포 작업은 언제나 TLS 를 검증한다: 이 머리로 시작하는 인자는 어디에 있든 거절한다.
TLS_VERIFY_OFF_PREFIX = "--no-v"

# CloudFormation 은 읽기 전용만 그대로 넘긴다. 목록에 없는 작업은 모두 거절한다 (새로 생긴 변경 작업 포함).
CFN_READ_PREFIXES = ("describe-", "list-", "get-")
CFN_READ_EXACT = frozenset({"wait", "validate-template", "estimate-template-cost", "help"})


def _next_word(argv, i):
    """i 부터 전역 옵션(값이 따라오면 그 값까지)을 건너뛰고 첫 낱말의 위치를 돌려준다. 없으면 None.

    모르는 옵션을 만나면 ValueError: 값이 따라오는지 알 수 없어서 그다음 낱말이 무엇인지 말할 수 없다.
    """
    while i < len(argv):
        arg = argv[i]
        if not arg.startswith("-"):
            return i
        name = arg.split("=", 1)[0]
        if name in GLOBAL_WITH_VALUE:
            i += 1 if "=" in arg else 2
        elif arg in GLOBAL_FLAGS:
            i += 1
        else:
            raise ValueError("unknown option before the service or operation name")
    return None


def split_command(argv):
    """→ (service, operation, 서비스 뒤 인자). 서비스 앞의 전역 옵션은 건너뛴다. 모르는 옵션이 앞에 있으면 ValueError.

    작업 이름은 서비스 뒤에서 전역 옵션을 건너뛴 첫 낱말이다 ("대시로 시작하지 않는 첫 인자" 가 아니다:
    `cloudformation --query describe-stacks delete-stack` 의 작업은 delete-stack 이다). 서비스와 작업 사이에
    모르는 옵션이 있으면 작업을 알 수 없다 (None): cloudformation 이면 거절되고 다른 서비스는 그대로 넘어간다.
    """
    at = _next_word(argv, 0)
    if at is None:
        return None, None, []
    service, rest = argv[at], argv[at + 1:]
    try:
        op_at = _next_word(rest, 0)
    except ValueError:
        op_at = None
    return service, (rest[op_at] if op_at is not None else None), rest


def _option_values(rest, option):
    """`--opt 값` 과 `--opt=값` 을 모두 찾는다. 줄여 쓴 형태(--stack, --role 등)가 보이면 ValueError."""
    values, i = [], 0
    while i < len(rest):
        arg = rest[i]
        name = arg.split("=", 1)[0]
        if name == option:
            if "=" in arg:
                values.append(arg.split("=", 1)[1])
            elif i + 1 < len(rest):
                values.append(rest[i + 1])
                i += 1
            else:
                raise ValueError(f"{option} without a value")
        elif len(name) > 2 and name.startswith("--") and option.startswith(name):
            raise ValueError(f"abbreviated {option}")      # --r, --ro … 도 CLI 는 --role-arn 으로 받아들일 수 있다
        i += 1
    return values


def classify(argv, environ):
    """→ ("pass", argv) | ("role", argv + --role-arn) | ("answer", text) | ("refuse", 이유)."""
    if any(str(arg).startswith(TLS_VERIFY_OFF_PREFIX) for arg in argv):
        return "refuse", "TLS certificate verification cannot be turned off in a deployment job"
    try:
        service, operation, rest = split_command(list(argv))
    except ValueError as error:
        return "refuse", str(error)
    if service == "cloudformation":
        if operation == "deploy":
            try:
                names = _option_values(rest, "--stack-name")
                roles = _option_values(rest, "--role-arn")
            except ValueError as error:
                return "refuse", str(error)
            allowed = [name for name in (environ.get("AI_DEPLOY_STACKS") or "").split(",") if name]
            role = environ.get("AI_DEPLOY_CFN_ROLE_ARN") or ""
            if roles:
                return "refuse", "cloudformation deploy already carries --role-arn"
            if len(names) != 1 or names[0] not in allowed:
                return "refuse", "cloudformation deploy for a stack outside this deployment"
            if not role:
                return "refuse", "the stack operation role is not set"
            return "role", [*argv, "--role-arn", role]
        if operation and (operation in CFN_READ_EXACT or operation.startswith(CFN_READ_PREFIXES)):
            return "pass", list(argv)
        return "refuse", f"cloudformation {operation or '(no operation)'} is not allowed in a deployment job"
    if service == "amp" and operation == "list-workspaces" and environ.get("AI_DEPLOY_AMP_NONE") == "1":
        return "answer", "None"
    return "pass", list(argv)


def real_aws(environ):
    """→ (진짜 aws 의 절대 경로, None) | (None, 표준 오류에 쓸 거절 문장). AI_DEPLOY_REAL_AWS 는 실행할 수 있는 절대 경로여야 하고
    이 문 자신(bin/aws)을 가리키면 안 된다."""
    real = environ.get("AI_DEPLOY_REAL_AWS") or ""
    if not os.path.isabs(real) or not os.access(real, os.X_OK):
        return None, "aws (ai-deploy): 진짜 aws CLI 의 경로(AI_DEPLOY_REAL_AWS)가 없습니다"
    libexec = os.path.dirname(os.path.realpath(__file__))
    if os.path.realpath(real) == os.path.join(os.path.dirname(libexec), "bin", "aws"):
        return None, "aws (ai-deploy): AI_DEPLOY_REAL_AWS 가 이 문 자신을 가리킵니다"
    return real, None


def _exec_real_aws(path, argv):
    """이 프로세스를 진짜 aws 로 바꾼다 (os.execv: 같은 PID, 셸 없음, 돌아오지 않는다).
    path 는 real_aws() 가 확인한 절대 경로, argv 는 목록이다."""
    if not os.path.isabs(path) or not isinstance(argv, list) or not argv:
        raise ValueError("an absolute executable path and a non-empty argv list are required")
    replace_process = os.execv      # 표준 라이브러리만 쓴다 (테스트가 import 목록을 고정한다)
    replace_process(path, argv)


def main(argv=None, environ=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if environ is None else environ
    action, value = classify(argv, environ)
    if action == "refuse":
        sys.stderr.write(f"aws (ai-deploy): 거절했습니다 — {value}\n")
        return REFUSED
    if action == "answer":
        sys.stdout.write(value + "\n")
        sys.stdout.flush()
        return 0
    real, problem = real_aws(environ)
    if problem:
        sys.stderr.write(problem + "\n")
        return REFUSED
    sys.stdout.flush()
    _exec_real_aws(real, ["aws", *value])
    return REFUSED      # 닿지 않는다 (execv 는 돌아오지 않는다)


if __name__ == "__main__":
    sys.exit(main())
