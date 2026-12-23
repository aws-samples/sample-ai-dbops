"""db_logs — 경계가 있는 CloudWatch DB 로그 증거 수집기.

공개 API
    from db_logs import collect_for_analysis, LOG_ANALYSIS_INSTRUCTION
    collect_for_analysis(context, interval=None, *, config_path=None,
                         client_factory=None, now=None) -> dict

배포/도구용 보조 API
    from db_logs.config import load_config, validate_config, log_group_resources

이 패키지는 '독립 import' 가능하다 — 모듈 import 시점에 boto3/PyYAML/strands 같은 외부
의존성을 요구하지 않는다(실제 호출 시 지연 import). ai-agent/tools 의 어떤 모듈에도 의존하지
않으므로, 도구 레이어 없이도 단독으로 검증·테스트할 수 있다.

DB 에 접속하지 않고 DB 설정을 바꾸지 않는다. 읽기 전용 CloudWatch Logs/RDS/ElastiCache/STS
describe·filter 호출만 수행한다.
"""

from .collector import LOG_ANALYSIS_INSTRUCTION, SCHEMA, collect_for_analysis
from .config import ConfigError, load_config, log_group_resources, validate_config

__all__ = [
    "collect_for_analysis",
    "LOG_ANALYSIS_INSTRUCTION",
    "SCHEMA",
    "load_config",
    "validate_config",
    "log_group_resources",
    "ConfigError",
]
