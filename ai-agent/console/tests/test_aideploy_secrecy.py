"""
AI 스택 배포(aideploy) 의 비밀·식별자 규칙을 파일 단위로 확인하는 오프라인 시험. AWS 호출 없음.

  (a) 패키지(ai-agent/console/aideploy)의 어떤 파일에도 시크릿 값을 읽는 API 이름이 없다
      → 마스터 자격 증명은 ARN 으로만 다루고, 값은 VPC 안의 부트스트랩 Lambda 만 읽는다
  (b) 시험 대역(fixtures_aideploy)과 화면의 응답 예시에 자리표시자가 아닌 12자리 숫자가 없다
  (c) 이 기능이 새로 만든 모든 파일에 식별자 모양이 없다
      (계정 ID, 계정이 들어간 ARN, 사설 주소, DB·캐시 호스트 이름, 액세스 키, 개인 키)

모양은 tests/fixtures_aideploy/shape_kit.py 에 정의해 둔 것으로 본다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_secrecy.py
"""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))
import shape_kit  # noqa: E402

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parents[1]
PACKAGE = CONSOLE / "aideploy"
FIXTURES = CONSOLE / "tests" / "fixtures_aideploy"
WEB_SRC = CONSOLE / "web" / "src"

# 이 시험 파일에도 그 이름을 그대로 적지 않는다 (c 가 이 파일도 훑는다. 이름 자체는 식별자 모양이 아니지만
# "패키지 밖에서만 그 이름이 나온다"는 사실을 grep 한 번으로 볼 수 있게 한다)
SECRET_VALUE_OPERATION = "get" + "secret" + "value"
SKIP_DIRS = {"__pycache__", "node_modules", ".pytest_cache"}
# 이 기능이 새로 만드는 파일 (명세 11절의 소유 표). 묶음마다 하나 이상 있어야 한다: 아무것도 훑지 않고 통과하지 않게
NEW_FILE_GROUPS = {
    "패키지": lambda: _files(PACKAGE),
    "콘솔 시험": lambda: sorted((CONSOLE / "tests").glob("test_aideploy_*.py")),
    "시험 대역": lambda: _files(FIXTURES),
    "화면": lambda: [WEB_SRC / "pages" / "AiDeploy.jsx", *_files(WEB_SRC / "components" / "aideploy")],
    "화면 로직·시험": lambda: sorted(WEB_SRC.glob("ai-deploy-*.js")),
    "호스트 시험": lambda: [REPO / "unified-console" / "host" / "tests" / "test_aideploy_package.py"],
    "안내서": lambda: [REPO / "ai-agent" / "AI_STACK_DEPLOYER_ko.md"],
    # 배포 마법사의 "서비스 조사" 가 쓰는 파일: 도구 스택의 콘솔 작업용 스크립트, 점검 호출 목록, 그 시험
    "서비스 조사 도구 (콘솔 작업용)": lambda: [REPO / "ai-agent" / "appsignals-mcp" / name for name in (
        "deploy-console.sh", "console_calls.py", "tests/test_console.py")],
}
# 응답 예시: 화면 시험이 쓰는 API 응답 대역
RESPONSE_EXAMPLES = WEB_SRC / "ai-deploy-fixtures.js"


def _files(root: Path) -> list:
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file() and not SKIP_DIRS.intersection(p.relative_to(root).parts)
                  and p.suffix not in (".pyc", ".pyo"))


def _read(path: Path) -> str:
    data = path.read_bytes()
    return data.decode("latin-1") if b"\0" in data[:8192] else data.decode("utf-8", "replace")


def _rel(path: Path) -> str:
    return path.relative_to(REPO).as_posix()


@pytest.fixture(scope="module")
def new_files() -> dict:
    return {group: [p for p in listed()] for group, listed in NEW_FILE_GROUPS.items()}


# ───────────────────────────── (a) 시크릿 값 API ─────────────────────────────

def _names_the_operation(text: str) -> bool:
    """GetSecretValue / get_secret_value / get-secret-value / BatchGetSecretValue 를 모두 같은 것으로 본다."""
    return SECRET_VALUE_OPERATION in re.sub(r"[_-]", "", text).lower()


def test_secrecy__operation_matcher_sees_every_spelling():
    camel = "Get" + "Secret" + "Value"
    for spelled in (camel, "secretsmanager:" + camel, "get_" + "secret_" + "value", "get-" + "secret-" + "value",
                    "Batch" + camel, "client." + "get_" + "secret_" + "value(SecretId=arn)"):
        assert _names_the_operation(spelled), spelled
    for harmless in ("describe_secret", "ListSecrets", "secretsmanager:GetRandomPassword", "get_secret_names",
                     "the secret value is read by the bootstrap Lambda only", "does not get secret values"):
        assert not _names_the_operation(harmless), harmless


def test_secrecy__package_never_names_the_secret_value_operation():
    files = _files(PACKAGE)
    assert [p.name for p in files if p.suffix == ".py"], "aideploy 패키지에 파이썬 파일이 없다"
    assert [_rel(p) for p in files if _names_the_operation(_read(p))] == []


def test_secrecy__package_has_no_credential_or_secret_literal():
    """패키지 파일에 자격 증명 값 모양(액세스 키, 개인 키, 토큰, 서명된 주소)이 없다."""
    found = []
    for path in _files(PACKAGE):
        text = _read(path)
        for rx in shape_kit.CREDENTIAL_PATTERNS:
            found += [f"{_rel(path)}: {rx.pattern[:30]}" for _ in rx.finditer(text)]
    assert found == []


# ───────────────────────────── (b) 대역과 응답 예시 ─────────────────────────────

def test_secrecy__fixtures_and_response_examples_have_no_account_number():
    allowed = set(shape_kit.PLACEHOLDER_ACCOUNTS)
    assert allowed == {"111122223333", "123456789012", "000000000000"}
    examples = [*_files(FIXTURES), RESPONSE_EXAMPLES]
    assert RESPONSE_EXAMPLES.is_file(), "화면의 응답 예시 파일이 없다 (ai-deploy-fixtures.js)"
    assert _files(FIXTURES), "시험 대역 디렉터리가 비어 있다 (fixtures_aideploy)"
    found = [f"{_rel(path)}: {match.group(0)[:4]}…" for path in examples
             for match in shape_kit.LOOSE_ACCOUNT_RE.finditer(_read(path)) if match.group(0) not in allowed]
    assert found == []


# ───────────────────────────── (c) 새 파일 전체 ─────────────────────────────

def test_secrecy__every_group_of_new_files_exists(new_files):
    missing = [group for group, files in new_files.items() if not [p for p in files if p.is_file()]]
    assert missing == []


def test_secrecy__new_files_have_no_identifier_shape(new_files):
    found, scanned = [], 0
    for files in new_files.values():
        for path in files:
            if not path.is_file():
                continue
            scanned += 1
            text = _read(path)
            kinds = sorted({kind for kind, _ in shape_kit.find_identifiers(text)})
            found += [f"{_rel(path)}: {kind}" for kind in kinds]
    assert scanned >= 40, f"훑은 파일이 {scanned}개뿐이다"
    assert found == []


def test_secrecy__identifier_patterns_still_catch_the_shapes():
    """식이 아무것도 잡지 못하면 위 시험은 뜻이 없다."""
    account = "9" * 4 + "8" * 4 + "7" * 4
    samples = {
        "account_id": "account " + account,
        "account_in_name": "example-artifacts-" + account,
        "arn_with_account": "arn:aws:iam::" + "111122223333" + ":role/x",
        "private_ipv4": "host 10." + "20.30.40",
        "rds_host": "db.cluster-x.ap-northeast-2" + ".rds." + "amazonaws.com",
        "cache_host": "clustercfg.x" + ".cache." + "amazonaws.com",
        "access_key": "AK" + "IA" + "ABCDEFGHIJKLMNOP",
    }
    samples["private_key"] = "-----BEGIN " + "RSA PRIVATE " + "KEY-----"      # 조각을 이어 만든다: 이 파일도 훑는 대상이다
    for kind, text in samples.items():
        assert kind in {found for found, _ in shape_kit.find_identifiers(text)}, kind
    assert shape_kit.find_identifiers("account 111122223333, cidr 100.64.0.0/16, db.example.internal") == []
    assert shape_kit.find_identifiers("bucket example-artifacts-111122223333") == []
    assert [kind for kind, _ in shape_kit.public_shapes("node ip-10-" + "20-30-40, peer 52." + "95.110.1, v1.2.3.400")] \
        == ["private_dns", "ipv4"]

