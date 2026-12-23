"""진단 백엔드(central-console/dbops_console/diagnosis.py) 를 직접 불러 설정을 검증한다.

설치기가 자체 검사만 하면 '배포는 성공, 콘솔은 기동 실패' 가 난다. 그래서 렌더링한
diagnosis.json 을 **실제 DiagnosisConfig** 에 통과시켜, 백엔드가 거부하는 설정이면
적용 전에 멈춘다. 백엔드는 표준 라이브러리만 쓰므로(boto3 는 런타임 주입) 설치 환경에서
그대로 import 할 수 있다.
"""
import importlib.util
import sys

from .bundle import DIAGNOSIS_REL
from .errors import DeployError

MODULE_NAME = "dbops_console_diagnosis_backend"


def load_module(source_root):
    """스테이징된 소스 트리의 diagnosis.py 를 모듈로 올린다(설치기 프로세스 안에서만)."""
    module_path = source_root / DIAGNOSIS_REL
    if not module_path.is_file():
        raise DeployError(
            "diagnosis_backend_missing",
            "진단 백엔드가 없습니다: " + str(module_path),
            "스테이징된 소스 트리에 " + DIAGNOSIS_REL + " 가 있어야 합니다(없으면 UI 만 배포됩니다).",
        )
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]
    package_root = str(source_root / "central-console")
    if package_root not in sys.path:
        sys.path.insert(0, package_root)
    spec = importlib.util.spec_from_file_location(MODULE_NAME, module_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(MODULE_NAME, None)
        raise DeployError(
            "diagnosis_backend_unloadable",
            "진단 백엔드를 불러올 수 없습니다: " + type(exc).__name__ + ": " + str(exc),
            "백엔드 모듈이 손상됐거나 이 파이썬 버전에서 동작하지 않습니다. python3 --version 과 모듈 상태를 확인하세요.",
        ) from None
    for name in ("DiagnosisConfig", "DiagnosisService", "ConfigError"):
        if not hasattr(module, name):
            raise DeployError(
                "diagnosis_contract_mismatch",
                "진단 백엔드에 " + name + " 가 없습니다.",
                "설치기는 백엔드의 DiagnosisConfig/DiagnosisService 로 설정을 검증합니다. 백엔드 버전을 맞추세요.",
            )
    return module


def validate_document(document, source_root):
    """렌더링된 diagnosis.json 을 실제 DiagnosisConfig 로 검증한다.

    반환: (module, DiagnosisConfig). 백엔드가 거부하면 exit 30(설정 무효)으로 멈춘다.
    """
    module = load_module(source_root)
    try:
        config = module.DiagnosisConfig(document)
    except module.ConfigError as exc:
        raise DeployError(
            "diagnosis_backend_rejected",
            "진단 백엔드가 이 설정을 거부했습니다: " + str(exc),
            "management.yaml 의 diagnosis 블록을 고치세요. 이 검사를 건너뛰면 파드는 뜨지만 콘솔이 기동하지 못합니다"
            "(백엔드 계약: targets=[{id, engine, labels}], DB 축은 db_instance, DynamoDB 는 table_name).",
        ) from None
    return module, config
