"""
운영자 안내서(ai-agent/AI_STACK_DEPLOYER_ko.md)에 빠진 것이 없는지 확인하는 오프라인 시험.

이 시험이 증명하는 것은 "있어야 할 말이 있다"와 "있으면 안 되는 모양이 없다"뿐이다.
문장이 정확하고 읽기 쉬운지는 사람이 읽어서 확인한다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_guide.py
"""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))
import shape_kit  # noqa: E402

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parents[1]
GUIDE = REPO / "ai-agent" / "AI_STACK_DEPLOYER_ko.md"

# 범위 밖(v1)으로 정한 제한 하나 → 안내서에 모두 있어야 하는 말
LIMITS = {
    "고정 파일을 고치지 않는다": ["수정하지 않고", "수정하거나 대체하지 않습니다"],
    "이 기능으로 배포하지 않은 스택": ["외부에서 배포", "가져오거나 업데이트하거나 제거하지 않습니다"],
    "다른 곳에서 배포한 스택에 다시 연결": ["다시 연결하는 기능도 없습니다"],
    "다른 방법으로 만든 Application Signals MCP 스택": ["ai-agent/appsignals-mcp/deploy.sh", "바꾸거나 지우지 않습니다",
                                                 "서비스 조사를 이 화면에서 켤 수 없습니다"],
    # 엔진은 고른다: 하나 이상이면 되고, 쓰지 않는 엔진의 것은 만들지 않는다. 배포한 뒤에는 바꿀 수 없다
    "쓰는 엔진": ["엔진은 하나 이상 필요합니다", "사용 안 함", "세 엔진의 DB가 하나도 없는 환경",
               "쓰지 않는 엔진의 Export·계정 시크릿·DB 계정·IAM 권한은 만들지 않습니다",
               "배포한 뒤에 쓰는 엔진을 바꾸는 것", "SQL Server만 쓰는 배포는 진단만 합니다"],
    "공통 접두사": ["공통 접두사가 없는 환경"],
    "기본 포트": ["기본 포트가 아닌 DB", "5432", "3306", "1433"],
    "VPC 하나, CIDR 하나": ["하나의 VPC", "CIDR 블록 하나", "둘 이상의 VPC 또는 VPC CIDR"],
    "고객 관리형 KMS 키": ["고객 관리형 KMS 키"],
    "Aurora 클러스터": ["Aurora 클러스터가 아닌 PostgreSQL·MySQL"],
    "Aurora PostgreSQL 17": ["Aurora PostgreSQL 17 이상", "Aurora PostgreSQL 17 미만", "pg_maintain"],
    "보안 그룹을 바꾸지 않는다": ["DB 보안 그룹을 바꾸지 않", "운영자가 직접 추가합니다"],
    "AMP 를 만들지 않는다": ["AMP 워크스페이스", "remote write"],
    "NAT·엔드포인트를 만들지 않는다": ["NAT 게이트웨이", "VPC 엔드포인트"],
    "제거해도 계정과 버킷은 남는다": ["DB 계정을 삭제하지 않고 아티팩트 버킷을 지우지 않습니다"],
    "스모크 테스트 없음": ["스모크 테스트를 하지 않습니다", "gateway/test_gateway.py"],
    "호스트 역할·템플릿을 바꾸지 않는다": ["호스트 역할, 호스트 템플릿, 가드 파일을 바꾸지 않습니다"],
    "실환경 검증을 하지 않았다": ["실환경 검증을 하지 않았습니다", "실제 계정에 배포해 본 적은 아직 없습니다"],
    "중앙 관리의 인시던트 보기": ["중앙 관리의 인시던트 보기", "시작 접두사를 계속 쓰고"],
    "모델과 기본 등급": ["모델과 기본 등급을 고를 수 없습니다", "고정된 템플릿의 기본값"],
    "AMP 라벨 추천 없음": ["라벨 방식을 추천하는 기능"],
    "기존 스택으로 미리 채우지 않는다": ["미리 채우는 기능"],
    "가져온 배포는 다시 실행할 수 없다": ["다시 실행할 수는 없습니다", "입력 기록 없이 가져온 배포를 다시 실행하는 기능"],
    "고정 빌드의 전이 의존성": ["전이 의존성 wheel", "버전을 고정하지 않은 채"],
    "접두사 범위가 다른 환경에 닿는다": ["다른 환경에도 닿습니다", "더 좁힐 수 없습니다"],
    "PyPI": ["PyPI", "우회 방법이 없습니다"],
}
# 제거 뒤에 남는 것 하나 → 안내서에 모두 있어야 하는 말 (무엇이 남는지와 직접 지우는 방법)
RETAINED = {
    "아티팩트 버킷": ["아티팩트 버킷", "모든 객체 버전", "비우기", "버킷을 **삭제**"],
    "롤백에서 남은 버킷": ["롤백되면서 남은 버킷"],
    "DB 계정과 권한": ["DB 계정과 권한", "DROP OWNED BY", "DROP ROLE", "DROP USER", "DROP LOGIN"],
    "다시 배포할 때의 계정 이름": ["_g2"],
    "기반 스택": ["기반 스택은 건드리지 않습니다"],
    "서비스가 만든 로그 그룹": ["로그 그룹이 남을 수 있습니다"],
}
# 그 밖에 안내서가 다뤄야 하는 주제
TOPICS = {
    "권한": ["dbops-installers"],
    "여섯 스택": ["<ENV>-ai-deployer", "<ENV>-bootstrap", "<ENV>-gateway", "<ENV>-harness", "<ENV>-executor",
               "<ENV>-workflow"],
    "CloudFormation 전용 역할": ["cloudformation.amazonaws.com", "관리자와 동등합니다"],
    "두 방식": ["기존 인프라 Export 사용", "이 콘솔이 Export 게시"],
    "마스터 시크릿": ["콘솔은 시크릿의 값을 읽지 않습니다", "username", "password"],
    "중단과 다시 실행": ["중단됨", "다시 실행"],
    "가져오기": ["이 콘솔로 가져오기"],
    "완전히 삭제되는 것": ["조사 이력", "승인 기록", "복구 기간 없이"],
    "수동 롤백": ["`<ENV>-ai-deployer`는 마지막에 지웁니다"],
    "Application Signals MCP": ["<ENV>-appsignals-mcp", "APP_SIGNALS_ENVIRONMENT", "EnableGatewayTarget",
                                "AllowedEnvironments", "appsignals-mcp/deploy.sh cleanup",
                                "스스로 켜거나 끄지 않습니다", "지금 배포된 workflow", "이 콘솔 릴리스의 소스로 다시 빌드"],
    # 배포 마법사의 "서비스 조사": 무엇이 필요하고, 켜면·끄면·제거하면 무슨 일이 일어나는지
    "서비스 조사": ["서비스 조사 (선택)", "svc-<서비스>", "애드온 설치", "앱 등록", "appsignals-mcp/deploy-console.sh",
               "Gateway 대상을 끈 채로", "점검", "Gateway에 붙이지 않고", "app_services.json",
               "ServiceInvestigationPolicy", "맨 먼저 지웁니다", "분기를 뺀 workflow", "네임스페이스 하나",
               "InvokeAgentRuntime"],
    "끝나지 않은 제거": ["제거 이어서 실행", "다시 배포", "방금 지운 스택을 다시 만드는 일"],
    "기록되지 않은 제거": ["지난 배포로 보고"],
    "다른 계정의 기록 (로컬 실행)": ["다른 AWS 계정", "덮어쓰지도 않으며"],
    "화면의 이름": ["읽기 전용 계정", "조치 계정", "지표 원본", "중앙 관리의 인시던트 보기"],
    "실환경 검증": ["실행 1", "실행 2", "실행 3", "실행 4", "미리 알릴 부작용", "아직 확인되지 않은 것"],
}
REMOVAL_ORDER = ["<ENV>-workflow", "<ENV>-executor", "<ENV>-harness", "<ENV>-gateway", "<ENV>-bootstrap",
                 "<ENV>-ai-deployer"]
UNVERIFIED_ITEMS = 9          # 명세 10.4 의 "확인되지 않은 가정" 수


@pytest.fixture(scope="module")
def text() -> str:
    return GUIDE.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    """제목 줄(## 또는 ###)부터 같은 수준 이상의 다음 제목 전까지."""
    lines = text.split("\n")
    start = next(i for i, line in enumerate(lines) if line.lstrip("#").strip() == heading and line.startswith("#"))
    level = len(lines[start]) - len(lines[start].lstrip("#"))
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith("#") and len(lines[i]) - len(lines[i].lstrip("#")) <= level), len(lines))
    return "\n".join(lines[start:end])


def _slug(heading: str) -> str:
    """GitHub 이 제목에 붙이는 앵커: 소문자, 글자·숫자·하이픈·밑줄·공백만 남기고, 공백은 하이픈."""
    kept = "".join(ch for ch in heading.strip().lower() if ch.isalnum() or ch in "-_ ")
    return kept.replace(" ", "-")


def _missing(text: str, table: dict) -> list:
    return [f"{topic}: {word}" for topic, words in table.items() for word in words if word not in text]


def test_guide__names_every_limit_of_the_first_version(text):
    assert _missing(text, LIMITS) == []


def test_guide__names_every_retained_resource_and_its_manual_cleanup(text):
    assert _missing(text, RETAINED) == []
    # 남는 것은 "남는 것과 수동 정리" 절 안에서 설명한다 (다른 절에 흩어져 있으면 운영자가 찾지 못한다)
    kept = _section(text, "남는 것과 수동 정리")
    for word in ("아티팩트 버킷", "DB 계정과 권한", "DROP ROLE", "DROP USER", "DROP LOGIN", "비우기"):
        assert word in kept, word


def test_guide__covers_the_required_topics(text):
    assert _missing(text, TOPICS) == []


def test_guide__removal_order_is_the_reverse_of_deployment(text):
    order = _section(text, "삭제 순서")
    numbered = [line for line in order.split("\n") if re.match(r"\d+\. ", line)]
    assert [re.search(r"`(<ENV>-[a-z-]+)`", line).group(1) for line in numbered] == REMOVAL_ORDER
    # 만들어지는 순서는 그 반대다 (표의 첫 열이 순서)
    created = _section(text, "3. 만들어지는 것")
    rows = [re.match(r"\| (\d) \| `(<ENV>-[a-z-]+)` \|", line) for line in created.split("\n")]
    assert [(row.group(1), row.group(2)) for row in rows if row] == \
        [(str(i + 1), name) for i, name in enumerate(reversed(REMOVAL_ORDER))]
    # 수동 롤백도 같은 순서이고 배포 전용 스택이 마지막이다
    manual = _section(text, "8. 제거가 멈췄을 때의 수동 롤백")
    assert "workflow → executor → harness → gateway → bootstrap" in manual
    assert manual.index("workflow → executor") < manual.index("`<ENV>-ai-deployer`는 마지막에 지웁니다")
    assert "`cleanup` 모드는 쓰지 않습니다" in manual


def test_guide__runbook_lists_the_unverified_assumptions_and_four_runs(text):
    runbook = _section(text, "10. 실환경 검증 절차")
    unverified = _section(runbook, "아직 확인되지 않은 것")
    assert len(re.findall(r"(?m)^\d+\. ", unverified)) == UNVERIFIED_ITEMS
    runs = re.findall(r"(?m)^### 실행 (\d) ", runbook)
    assert runs == ["1", "2", "3", "4"]
    for heading in ("환경", "미리 알릴 부작용", "비용과 시간", "롤백"):
        assert _section(runbook, heading).strip().count("\n") >= 1, heading
    # 다른 환경에서 한 번 잰 값을 호스트의 측정값처럼 옮기지 않는다
    assert "측정한 적이 없습니다" in runbook
    assert "565" not in text


def test_guide__says_what_was_not_tried(text):
    # 실행해 보지 않은 절차는 그렇게 적혀 있어야 한다
    assert "실제 DB에 실행해 보지는 않았습니다" in _section(text, "남는 것과 수동 정리")
    assert "실행해 보지는 않았습니다" in _section(text, "8. 제거가 멈췄을 때의 수동 롤백")
    assert "확인하지 않았습니다" in _section(text, "남는 것과 수동 정리")


def test_guide__links_resolve(text):
    headings = [line.lstrip("#").strip() for line in text.split("\n") if re.match(r"#{1,6} ", line)]
    anchors = {_slug(heading) for heading in headings}
    assert len(anchors) == len(headings)            # 같은 앵커가 둘이면 링크가 엉뚱한 곳으로 간다
    targets = re.findall(r"\]\(([^)\s]+)\)", text)
    assert targets
    for target in targets:
        if target.startswith("#"):
            assert target[1:] in anchors, target
        else:
            assert not re.match(r"[a-z]+:", target), target       # 외부 주소는 쓰지 않는다
            assert (GUIDE.parent / target.split("#")[0]).is_file(), target


def test_guide__names_no_environment_of_ours(text):
    """안내서는 추적되는 파일이다. 검증에 쓸 환경의 이름(콘솔 스택, DB 식별자, 접두사, AMP 별칭)과 그 환경에서 조회한
    사실은 적지 않고 자리표시자(<ENV>, <접두사>)로 쓴다. 예시는 example-… 이름만 쓴다."""
    runbook = _section(text, "10. 실환경 검증 절차")
    assert "이 저장소에 적지 않습니다" in runbook and "<접두사>" in runbook and "<ENV>-ai-deployer" in runbook
    # 자리표시자와 예시가 아닌 이름: 소문자·숫자·하이픈으로 된, 스택·DB·별칭처럼 보이는 백틱 속 낱말
    names = set(re.findall(r"`([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`", text))
    allowed_prefixes = ("example-", "dbops-installers", "dbops-monitoring")
    generic = {"console-host", "ai-deployer", "pg-maintain", "cluster-endpoint", "per-instance"}
    stray = sorted(name for name in names if not name.startswith(allowed_prefixes) and name not in generic)
    assert stray == [], stray
    assert not re.search(r"\(20\d\d-\d\d-\d\d 조회\)", text)            # 어느 날 조회한 환경의 사실을 옮겨 적지 않는다
    assert "진단 계정" not in text and "지표 소스" not in text and "장애 주입 랩" not in text      # 화면과 다른 이름


def test_guide__has_no_identifier_shape(text):
    assert shape_kit.find_identifiers(text) == []
    assert shape_kit.public_shapes(text) == []
    # 위의 식보다 넓게: 어디에 붙어 있든 12자리 숫자, 계정이 들어갈 자리가 채워진 ARN, 호스트 이름, 비밀번호 대입
    assert re.findall(r"(?<!\d)\d{12}(?!\d)", text) == []
    assert re.findall(r"arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:\d", text) == []
    assert re.findall(r"[a-z0-9-]+\.(?:rds|cache|elb)\.amazonaws\.com|\.cloudfront\.net|\.amazoncognito\.com", text) == []
    assert re.findall(r"(?i)(?:password|passwd|secret_?access_?key|token)\s*[:=]\s*\S", text) == []
