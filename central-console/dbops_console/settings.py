"""Central console configuration domain: platform settings section.

Read / validate / build_changes only. This module never writes a file, never
shells out and never calls AWS, kubectl or helm. The console store performs the
transactional write of the returned changes, and apply_config builds the apply
plan. Returned payloads always carry the "saved != deployed" note: persisting a
value only edits the repository source of truth.

Production stores settings in tracked YAML (config.yaml, custom-metrics/
monitoring-config.yaml, ai-agent/config/ai-trigger-rules.yaml). Workshop has no
config.yaml: its knobs are shell environment variables read by the workshop
deploy script (deploy-all.sh), so they are persisted as validated scalars in
central-console/state/console-settings.json and exported by
scripts/console-settings-env.py / .sh (data only, no shell syntax, no eval).
A tree that does not ship deploy-all.sh has no reader for those variables:
SOURCE_REFS still names it, the reader check fails, and the rows are served
read-only (UNWIRED_REASON) instead of accepting values nothing consumes.
"""
from __future__ import annotations

import json
import re

from .notification_threshold import addressing, specs
from .collection import (
    CONFIG_REL,
    ConfigError,
    TIERS,
    file_change,
    load_repo_module,
    read_text,
    repo_root,
    safe_repo_path,
    safe_yaml,
)

PROD_CONFIG_REL = "config.yaml"
AI_RULES_REL = "ai-agent/config/ai-trigger-rules.yaml"
MANAGEMENT_REL = specs.MANAGEMENT_REL
WORKSHOP_ALERT_REL = specs.WORKSHOP_ALERT_REL
STATE_REL = "central-console/state/console-settings.json"
MAX_STATE_BYTES = 64 * 1024
GRADES = ("gold", "silver", "bronze", "none")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
CW_ENGINES = ("aurora-mysql", "aurora-postgresql", "rds-sqlserver")
SAVED_NOT_DEPLOYED = ("저장 != 배포: 저장은 리포지토리 설정 파일만 바꾼다. 실제 배포 반영은 apply_config "
                      "플랜을 사람이 실행한 뒤에 일어난다.")
SAVED_NOT_SUBSCRIBED = specs.SAVED_NOT_SUBSCRIBED

#: 노드 스케일링 허용 범위. 근거: scripts/lib/dbops_autoscaler/config.py 의
#: MIN_NODES_FLOOR / MAX_NODES_CEILING. 콘솔이 더 넓은 값을 받아 주면 렌더 단계에서
#: config_invalid(exit 6) 로만 드러나므로 같은 경계를 입력 단계에서 쓴다.
EKS_NODES_FLOOR = 3
EKS_NODES_CEILING = 100
#: 초기 3대 / 기본 최대 총 5대. 5 는 기본값이고 상한은 최대 항목에서만 조정한다.
EKS_DEFAULT_NODE_MIN = 3
EKS_DEFAULT_NODE_COUNT = 3
EKS_DEFAULT_NODE_MAX = 5
#: 네 항목이 공유하는 사실만 담는다. 항목별 역할(최소/초기/최대/ON) 설명은 아래에서 각각 붙인다 —
#: 공통 문구에 "최대값은 이 항목으로 조정한다" 를 두면 최소·초기·ON 행에서도 상한 조정으로 읽힌다.
#: 숫자 3행(최소/초기/최대)에만 붙인다. ON/OFF 행에 숫자 범위를 붙이면 bool 이 상한 조정처럼 읽힌다.
EKS_NODE_RANGE_NOTE = (
    "허용 범위는 %d~%d 이고 scripts/lib/dbops_autoscaler/config.py 의 "
    "MIN_NODES_FLOOR/MAX_NODES_CEILING 과 같은 경계다. "
    % (EKS_NODES_FLOOR, EKS_NODES_CEILING)
)
EKS_SCALING_NOTE_COMMON = (
    "자동 증설은 기본 ON, 자동 축소는 OFF 이며 콘솔에 축소 설정을 두지 않는다. "
    "이 화면의 검증은 실제 AWS/EKS 를 조회하지 않는 설정 계약 검증이므로 현재 라이브 노드 상태를 "
    "확인했다는 뜻이 아니다. 라이브 maxSize/desiredSize 보다 낮은 최대값은 적용 단계에서 런타임이 "
    "라이브 상태를 다시 조회해 max_decrease_refused / max_below_live_desired 로 거부한다. "
) + SAVED_NOT_DEPLOYED
EKS_MAX_ROW_LABEL = "EKS 노드 최대(총 대수)"
EKS_NOTE_NODE_MIN = (
    "이 항목은 노드그룹 최소 대수(기본 %d)다. 자동 축소가 OFF 이므로 평소 대수가 이 값 아래로 "
    "내려가지 않는 바닥값이며, 증설 상한은 이 항목이 아니라 '%s' 항목에서 조정한다. "
    % (EKS_DEFAULT_NODE_MIN, EKS_MAX_ROW_LABEL)
) + EKS_NODE_RANGE_NOTE + EKS_SCALING_NOTE_COMMON
EKS_NOTE_NODE_COUNT = (
    "이 항목은 배포 시 초기 희망 대수(기본 %d, desiredCapacity)다. 상한이 아니므로 증설 상한은 "
    "'%s' 항목에서 조정한다. "
    % (EKS_DEFAULT_NODE_COUNT, EKS_MAX_ROW_LABEL)
) + EKS_NODE_RANGE_NOTE + EKS_SCALING_NOTE_COMMON
EKS_NOTE_NODE_MAX = (
    "이 항목이 자동 증설 총 대수 상한이다(기본 %d). 최대값을 바꿀 때 고치는 항목은 이것 하나다. "
    % EKS_DEFAULT_NODE_MAX
) + EKS_NODE_RANGE_NOTE + EKS_SCALING_NOTE_COMMON
EKS_NOTE_AUTOSCALER = (
    "이 항목은 cluster-autoscaler 설치 여부 ON/OFF 스위치이며 숫자 상한을 조정하지 않는다. "
    "ON 이면 증설만 수행하고 축소는 하지 않는다. 상한 변경은 '%s' 항목에서 한다. "
    % EKS_MAX_ROW_LABEL
) + EKS_SCALING_NOTE_COMMON


def _spec(key, label, description, kind, target, **extra):
    row = {"key": key, "label": label, "description": description, "type": kind,
           "target": target, "min": None, "max": None, "options": None,
           "apply_mode": extra.pop("apply_mode", "redeploy"), "editable": True,
           "noneditable_reason": None, "default": extra.pop("default", None)}
    row.update(extra)
    return row


def _locked(key, label, description, reason, target=None):
    row = _spec(key, label, description, "locked", target)
    row["editable"] = False
    row["noneditable_reason"] = reason
    row["apply_mode"] = "none"
    return row


# --- 공통(두 리포 동일) -------------------------------------------------------
COMMON_SPECS = [
    _spec("grades.%s.tiers" % grade, "등급 %s 수집 티어" % grade,
          "등급 %s 가 수집하는 tier 집합. 중앙 ConfigMap 재발행과 등급 일치 exporter 재시작으로 반영된다." % grade,
          "tier_set", ("yaml", CONFIG_REL, "grades.%s.tiers" % grade),
          options=list(TIERS), apply_mode="worker")
    for grade in GRADES
] + [
    _spec("ai_trigger.enabled", "AI 트리거 활성", "AI 트리거 루프 활성화 여부.", "bool",
          ("yaml", AI_RULES_REL, "enabled"), apply_mode="restart"),
    _spec("ai_trigger.poll_seconds", "폴링 주기(초)", "신호 폴링 간격.", "int",
          ("yaml", AI_RULES_REL, "poll_seconds"), min=1, max=60, apply_mode="restart"),
    _spec("ai_trigger.ingestion_delay_seconds", "수집 지연 보정(초)",
          "메트릭 적재 지연을 감안한 조회 지연.", "int",
          ("yaml", AI_RULES_REL, "ingestion_delay_seconds"), min=1, max=300, apply_mode="restart"),
    _spec("ai_trigger.backlog_seconds", "백로그 창(초)", "재시작 후 되짚는 신호 범위.", "int",
          ("yaml", AI_RULES_REL, "backlog_seconds"), min=1, max=86400, apply_mode="restart"),
    _spec("ai_trigger.replay_seconds", "리플레이 창(초)", "중복 판정 재생 범위.", "int",
          ("yaml", AI_RULES_REL, "replay_seconds"), min=1, max=3600, apply_mode="restart"),
    _spec("ai_trigger.context_lookback_seconds", "컨텍스트 조회 범위(초)",
          "프롬프트 컨텍스트로 가져오는 과거 구간.", "int",
          ("yaml", AI_RULES_REL, "context_lookback_seconds"), min=1, max=86400, apply_mode="restart"),
    _spec("ai_trigger.max_workers", "동시 작업 수", "트리거 워커 동시 실행 수.", "int",
          ("yaml", AI_RULES_REL, "max_workers"), min=1, max=32, apply_mode="restart"),
    _spec("ai_trigger.max_prompt_signals", "프롬프트 신호 상한",
          "한 번의 분석에 넣는 최대 신호 수.", "int",
          ("yaml", AI_RULES_REL, "max_prompt_signals"), min=1, max=500, apply_mode="restart"),
    _spec("ai_trigger.summary_seconds", "요약 주기(초)", "요약 생성 간격.", "int",
          ("yaml", AI_RULES_REL, "summary_seconds"), min=60, max=86400, apply_mode="restart"),
    _spec("ai_trigger.notify_retry_seconds", "알림 재시도 간격(초)",
          "알림 outbox 재시도 간격. 런타임에서 최소 300초로 하한 보정된다.", "int",
          ("yaml", AI_RULES_REL, "notify_retry_seconds"), min=1, max=86400, apply_mode="restart"),
    _spec("ai_trigger.max_notify_attempts", "알림 최대 시도", "알림 재시도 최대 횟수.", "int",
          ("yaml", AI_RULES_REL, "max_notify_attempts"), min=1, max=100, apply_mode="restart"),
    _locked("ai_trigger.targets", "AI 분석 대상",
            "AI 트리거가 분석하는 server_id/db_identifier 목록.",
            "대상 인벤토리는 설정 화면이 아니라 대상 등록 경로에서만 바뀐다. server_id 는 account/region/identifier "
            "3분절 검증을 통과해야 하므로 자유 입력 대상이 아니다.", ("yaml", AI_RULES_REL, "targets")),
    _locked("ai.operation_mode", "AI 운영 모드",
            "관찰/제안/자동 등 AI 운영 모드.",
            "런타임은 ai-agent/config/operation_modes.yaml 이 아니라 배포 시 환경변수 OPERATION_MODE 로 모드를 "
            "결정한다. 파일을 고쳐도 런타임이 바뀌지 않아 콘솔에서 편집을 막는다."),
    # 근거: ai-agent/security/human_only_guard.py 모듈 docstring — 범위는 서버/클러스터
    #   파라미터·설정 변경, 재시작, 페일오버다. SQL 액션(인덱스, 세션 종료, VACUUM/ANALYZE,
    #   읽기 전용 진단)의 auto/approval/blocked 분류는 policy/action_policy.yaml 이 계속 결정한다.
    _locked("ai.server_config_changes", "서비스 DB 서버 설정 변경",
            "서비스 DB 서버/클러스터의 파라미터·설정 변경, 재시작, 페일오버 실행.",
            "human_only_guard.py 의 HUMAN_EXECUTION_ONLY 가 SSOT 다. 서버/클러스터 파라미터 변경·재시작·"
            "페일오버는 report_only/auto_execute/사람 승인 어느 경로로도 플랫폼이 실행하지 않는다. "
            "SQL 액션(인덱스·세션 종료·VACUUM 등) 정책은 이 항목이 아니라 policy/action_policy.yaml 이 "
            "그대로 결정하며 이 잠금으로 바뀌지 않는다."),
    _locked("collection.intervals", "수집 주기", "realtime/standard/deep 수집 주기.",
            "수집 주기는 설정 섹션이 아니라 수집 주기 섹션(collection)에서 SPEC 범위 검증과 함께 편집한다."),
]


# --- Production 전용(config.yaml) --------------------------------------------
# deploy.sh 가 알림 룰 생성 시 실제로 읽는 퍼센트 임계값만 편집 대상이다.
#   근거: deploy.sh L3782-3806 (yq '.alerting.thresholds.<key>').
_THRESHOLD_PERCENT = ("cpu_warning", "cpu_critical", "memory_warning",
                      "connections_warning", "connections_critical")
#: config.yaml 에 선언돼 있으나 어떤 코드도 읽지 않는 임계값(미배선).
_THRESHOLD_UNWIRED = ("memory_critical", "disk_usage_warning", "disk_usage_critical")

PRODUCTION_SPECS = [
    # 근거: deploy.sh L2330-2343 — 허용값은 off/exclusive/essential/full 이고
    #   그 밖의 값은 경고 후 off 로 간주된다.
    _spec("monitoring.cloudwatch.mode", "CloudWatch 수집 모드",
          "off=수집 안 함, exclusive=CloudWatch 전용 대상만, essential=필수 지표, full=확장 지표까지.",
          "enum", ("yaml", PROD_CONFIG_REL, "monitoring.cloudwatch.mode"),
          options=["off", "exclusive", "essential", "full"]),
    _spec("monitoring.cloudwatch.scrape_interval_seconds", "CloudWatch 수집 주기(초)",
          "YACE scrape 주기. CloudWatch API 호출 비용과 직결된다.", "int",
          ("yaml", PROD_CONFIG_REL, "monitoring.cloudwatch.scrape_interval_seconds"),
          min=60, max=3600),
    _spec("monitoring.cloudwatch.namespaces.rds", "CloudWatch RDS 네임스페이스", "AWS/RDS 수집 여부.",
          "bool", ("yaml", PROD_CONFIG_REL, "monitoring.cloudwatch.namespaces.rds")),
    _spec("monitoring.cloudwatch.namespaces.elasticache", "CloudWatch ElastiCache 네임스페이스",
          "AWS/ElastiCache 수집 여부.", "bool",
          ("yaml", PROD_CONFIG_REL, "monitoring.cloudwatch.namespaces.elasticache")),
    _spec("monitoring.cloudwatch.namespaces.dynamodb", "CloudWatch DynamoDB 네임스페이스",
          "AWS/DynamoDB 수집 여부.", "bool",
          ("yaml", PROD_CONFIG_REL, "monitoring.cloudwatch.namespaces.dynamodb")),
    # 근거: deploy.sh L314-334 — exporter_ha 기본 true, false 를 '명시'해야 1개로 내려가고
    #   그 경우 Exporter Pod 1개 장애로 해당 DB 메트릭이 끊긴다. 사용자 확정 정책이 HA 유지이므로 잠근다.
    _locked("monitoring.exporter_ha", "Exporter HA", "exporter 다중 복제 활성화.",
            "사용자 확정 정책은 Exporter HA 유지(replica 2 이상)다. false 를 명시하면 Exporter Pod 1개 "
            "장애로 해당 DB 메트릭이 끊겨 차트·AI 판정에 공백이 생기므로 콘솔에서 끄지 못한다.",
            ("yaml", PROD_CONFIG_REL, "monitoring.exporter_ha")),
    # 근거: deploy.sh L324-328 — HA 모드에서는 2 이상의 정수만 허용한다.
    _spec("monitoring.default_replicas", "Exporter 기본 복제 수",
          "HA 모드 exporter 기본 replica 수. deploy.sh 가 2 이상만 허용한다.", "int",
          ("yaml", PROD_CONFIG_REL, "monitoring.default_replicas"), min=2, max=5),
    _spec("monitoring.auto_discovery.enabled", "자동 탐색 활성",
          "RDS/Aurora 자동 탐색 CronJob 활성화.", "bool",
          ("yaml", PROD_CONFIG_REL, "monitoring.auto_discovery.enabled")),
    _spec("monitoring.auto_discovery.auto_cleanup", "자동 탐색 정리",
          "사라진 인스턴스의 exporter 자동 삭제.", "bool",
          ("yaml", PROD_CONFIG_REL, "monitoring.auto_discovery.auto_cleanup")),
    _spec("monitoring.auto_discovery.mysql_enable_events_statements", "MySQL statements 수집",
          "performance_schema events_statements 기반 수집 활성(부하 주의).", "bool",
          ("yaml", PROD_CONFIG_REL, "monitoring.auto_discovery.mysql_enable_events_statements")),
    _spec("monitoring.auto_discovery.mysql_enable_table_locks", "MySQL table lock 수집",
          "table lock 대기 수집 활성(부하 주의).", "bool",
          ("yaml", PROD_CONFIG_REL, "monitoring.auto_discovery.mysql_enable_table_locks")),
    _spec("monitoring.auto_discovery.pg_enable_wal_receiver", "PostgreSQL WAL receiver 수집",
          "pg_stat_wal_receiver 수집 활성(복제 수신 측에서만 유효).", "bool",
          ("yaml", PROD_CONFIG_REL, "monitoring.auto_discovery.pg_enable_wal_receiver")),
    _spec("alerting.enabled", "알림 활성", "SNS 기반 알림 활성화.", "bool",
          ("yaml", PROD_CONFIG_REL, "alerting.enabled")),
] + [
    _spec("alerting.thresholds.%s" % name, "임계값 %s" % name,
          "알림 임계값(%). warning 은 critical 보다 작아야 한다.", "int",
          ("yaml", PROD_CONFIG_REL, "alerting.thresholds.%s" % name), min=1, max=100)
    for name in _THRESHOLD_PERCENT
] + [
    _spec("alerting.thresholds.replication_lag_warning", "임계값 복제 지연 warning(초)",
          "복제 지연 경고 임계값(초).", "int",
          ("yaml", PROD_CONFIG_REL, "alerting.thresholds.replication_lag_warning"),
          min=1, max=86400),
    _spec("alerting.thresholds.replication_lag_critical", "임계값 복제 지연 critical(초)",
          "복제 지연 심각 임계값(초).", "int",
          ("yaml", PROD_CONFIG_REL, "alerting.thresholds.replication_lag_critical"),
          min=1, max=86400),
] + [
    _locked("alerting.thresholds.%s" % name, "임계값 %s (미배선)" % name,
            "config.yaml 에 선언된 임계값이나 알림 룰 생성에 쓰이지 않는다.",
            "deploy.sh 의 알림 룰 생성은 이 키를 읽지 않는다(선언만 존재). 값을 바꿔도 알람 임계값이 "
            "바뀌지 않아 설정과 실제가 어긋나므로 콘솔에서 편집을 막는다.",
            ("yaml", PROD_CONFIG_REL, "alerting.thresholds.%s" % name))
    for name in _THRESHOLD_UNWIRED
] + [
    _locked("monitoring.shard_count", "Prometheus 샤드 수", "수집 샤딩 수.",
            "deploy.sh 는 1 이외의 값을 무시한다(샤딩 미구현). 콘솔에서 바꾸면 설정과 실제가 어긋난다.",
            ("yaml", PROD_CONFIG_REL, "monitoring.shard_count")),
    _locked("monitoring.secret_provider", "시크릿 공급자", "k8s_secret 또는 CSI.",
            "csi 선택 시 SecretProviderClass/IRSA 를 사람이 선행 구성해야 하며 deploy.sh 가 자동 생성하지 않는다.",
            ("yaml", PROD_CONFIG_REL, "monitoring.secret_provider")),
    _locked("monitoring.auto_discovery.image", "자동 탐색 이미지", "자동 탐색 CronJob 이미지.",
            "이미지는 sha256 다이제스트 고정 정책 대상이다. 태그 변경은 중앙 이미지 배포 경로"
            "(central-sync.sh set-image)에서만 처리한다.",
            ("yaml", PROD_CONFIG_REL, "monitoring.auto_discovery.image")),
    _locked("monitoring.auto_discovery.secret_name_pattern", "시크릿 이름 패턴",
            "자동 탐색이 찾는 Secrets Manager 경로 패턴.",
            "패턴이 바뀌면 기존 자격증명 전체가 조회 불능이 된다. 자유 문자열 편집은 콘솔에서 막는다.",
            ("yaml", PROD_CONFIG_REL, "monitoring.auto_discovery.secret_name_pattern")),
    # 블록 전체 잠금을 유지하되, 자동 증설 상한만 개별 키로 열어 둔다. 근거: deploy.sh L285-287 이
    #   yq 로 .eks.node_count/.eks.node_min/.eks.node_max 를 읽어 L494-496 의
    #   desiredCapacity/minSize/maxSize 로 렌더하므로, node_max 저장은 CA 상한과 같은 값을 소비한다.
    _spec("eks.node_max", EKS_MAX_ROW_LABEL,
          "자동 증설이 올릴 수 있는 총 노드 수 상한. 기본 5 이며 이 값으로 조정한다.", "int",
          ("yaml", PROD_CONFIG_REL, "eks.node_max"),
          min=EKS_NODES_FLOOR, max=EKS_NODES_CEILING,
          default=EKS_DEFAULT_NODE_MAX, note=EKS_NOTE_NODE_MAX),
    # 선언은 하지만 config.yaml 에 키가 없거나 deploy.sh 가 읽지 않으면 fail closed 로 잠긴다.
    _spec("eks.autoscaler.enabled", "클러스터 오토스케일러",
          "cluster-autoscaler 설치 ON/OFF. ON 이면 자동 증설만 하고 축소는 하지 않는다. "
          "숫자 상한은 이 항목이 아니라 노드 최대 항목에서 조정한다.", "bool",
          ("yaml", PROD_CONFIG_REL, "eks.autoscaler.enabled"),
          default=True, note=EKS_NOTE_AUTOSCALER),
    _locked("eks", "EKS 클러스터", "클러스터 이름/버전/노드그룹/VPC.",
            "클러스터 토폴로지(cluster_name/version/node_instance_type/vpc_id/subnet_ids)는 "
            "Terraform/eksctl 선행 작업과 묶여 있어 콘솔 저장만으로는 반영되지 않는다. 자동 증설 상한 "
            "eks.node_max 만 개별 키로 편집 대상이고, node_min/node_count 를 포함한 나머지 키는 이 "
            "블록에서 계속 잠긴다.",
            ("yaml", PROD_CONFIG_REL, "eks")),
    _locked("prometheus", "Prometheus 리소스", "scrape 기본값과 리소스 요청/제한.",
            "DB job 의 scrape_interval 은 수집 주기 섹션이 SSOT 이고, 리소스 값은 Helm 재배포 영역이다.",
            ("yaml", PROD_CONFIG_REL, "prometheus")),
    _locked("amp_grafana", "AMP/Grafana 워크스페이스", "AMP·Grafana 워크스페이스와 권한 그룹.",
            "워크스페이스와 IAM Identity Center 그룹 매핑은 사람이 승인하는 계정 수준 변경이다.",
            ("yaml", PROD_CONFIG_REL, "amp")),
    _locked("databases", "대상 DB 인벤토리", "모니터링 대상 DB 목록.",
            "대상 인벤토리는 대상 등록 경로(자동 탐색 또는 대상 관리)에서만 바뀐다.",
            ("yaml", PROD_CONFIG_REL, "databases")),
    _locked("network", "네트워크", "VPC 피어링과 보안그룹.",
            "피어링·보안그룹 변경은 네트워크 승인 절차가 필요한 계정 수준 변경이다.",
            ("yaml", PROD_CONFIG_REL, "network")),
    _locked("aws_identity", "계정/리전/태그", "project_name, aws_region, aws_account_id, tags.",
            "식별자와 리전은 이미 만들어진 리소스 이름에 박혀 있어 사후 변경이 안전하지 않다."),
]


# --- Workshop 전용(deploy-all.sh 환경변수) ------------------------------------
WORKSHOP_SPECS = [
    # 근거: deploy-all.sh L2900-2915 — 기본 native, 허용값 native|full, 폐지값은 native 로 강등.
    _spec("env.CLOUDWATCH_MODE", "CloudWatch 수집 모드",
          "native=Database Insights 기본 지표(기본 필수), full=확장 지표까지 수집.", "enum",
          ("env", "CLOUDWATCH_MODE"), options=["native", "full"], default="native"),
    _spec("env.CLOUDWATCH_SCRAPE_INTERVAL", "CloudWatch 수집 주기(초)",
          "YACE scrape 주기. CloudWatch API 호출 비용과 직결된다.", "int",
          ("env", "CLOUDWATCH_SCRAPE_INTERVAL"), min=60, max=3600, default=300),
    _spec("env.CLOUDWATCH_ENGINES", "CloudWatch 수집 엔진",
          "CloudWatch 로 수집할 엔진 목록(쉼표 구분).", "csv",
          ("env", "CLOUDWATCH_ENGINES"), options=list(CW_ENGINES),
          default=",".join(CW_ENGINES)),
    _spec("env.EKS_NODE_MIN", "EKS 노드 최소",
          "노드그룹 최소 노드 수. 자동 축소가 OFF 이므로 평소 유지 대수의 바닥값이고 상한이 아니다.",
          "int",
          ("env", "EKS_NODE_MIN"), min=EKS_NODES_FLOOR, max=EKS_NODES_CEILING,
          default=EKS_DEFAULT_NODE_MIN, note=EKS_NOTE_NODE_MIN),
    _spec("env.EKS_NODE_COUNT", "EKS 노드 초기/희망",
          "노드그룹 초기 희망 노드 수(desiredCapacity). 상한이 아니다.", "int",
          ("env", "EKS_NODE_COUNT"), min=EKS_NODES_FLOOR, max=EKS_NODES_CEILING,
          default=EKS_DEFAULT_NODE_COUNT, note=EKS_NOTE_NODE_COUNT),
    _spec("env.EKS_NODE_MAX", EKS_MAX_ROW_LABEL,
          "자동 증설이 올릴 수 있는 총 노드 수 상한. 기본 5 이며 이 값으로 조정한다.", "int",
          ("env", "EKS_NODE_MAX"), min=EKS_NODES_FLOOR, max=EKS_NODES_CEILING,
          default=EKS_DEFAULT_NODE_MAX, note=EKS_NOTE_NODE_MAX),
    _spec("env.EKS_AUTOSCALER_ENABLED", "클러스터 오토스케일러",
          "cluster-autoscaler 설치 ON/OFF. ON 이면 자동 증설만 하고 축소는 하지 않는다. "
          "숫자 상한은 이 항목이 아니라 노드 최대 항목에서 조정한다.",
          "bool", ("env", "EKS_AUTOSCALER_ENABLED"), default=True,
          note=EKS_NOTE_AUTOSCALER),
    _spec("env.AUTO_CLEANUP", "자동 탐색 정리", "사라진 인스턴스의 exporter 자동 삭제.", "bool",
          ("env", "AUTO_CLEANUP"), default=False),
    _spec("env.MYSQL_ENABLE_EVENTS_STATEMENTS", "MySQL statements 수집",
          "performance_schema events_statements 기반 수집 활성(부하 주의).", "bool",
          ("env", "MYSQL_ENABLE_EVENTS_STATEMENTS"), default=False),
    _spec("env.MYSQL_ENABLE_TABLE_LOCKS", "MySQL table lock 수집",
          "table lock 대기 수집 활성(부하 주의).", "bool",
          ("env", "MYSQL_ENABLE_TABLE_LOCKS"), default=False),
    _spec("env.PG_ENABLE_WAL_RECEIVER", "PostgreSQL WAL receiver 수집",
          "pg_stat_wal_receiver 수집 활성(복제 수신 측에서만 유효).", "bool",
          ("env", "PG_ENABLE_WAL_RECEIVER"), default=False),
    _spec("env.CENTRAL_SYNC_ENABLED", "중앙 동기화", "중앙 ConfigMap 동기화 설치 여부.", "bool",
          ("env", "CENTRAL_SYNC_ENABLED"), default=True),
    _spec("env.DBOPS_EC_TIERING_ENABLED", "ElastiCache 티어링", "Redis tier 수집 활성.", "bool",
          ("env", "DBOPS_EC_TIERING_ENABLED"), default=False),
    _locked("env.AWS_REGION", "AWS 리전", "워크숍 배포 리전.",
            "리전은 이미 생성된 워크숍 리소스 이름과 엮여 있어 사후 변경이 안전하지 않다."),
    _locked("workshop.config_yaml", "config.yaml", "Production 의 선언형 설정 파일.",
            "Workshop 리포에는 config.yaml 이 없다. 워크숍 노브는 deploy-all.sh 가 읽는 환경변수이며, "
            "콘솔은 central-console/state/console-settings.json 에 검증된 스칼라만 저장한다."),
]


def variant(repo) -> str:
    """Return "production" when the repo ships config.yaml, else "workshop"."""
    root = repo_root(repo)
    return "production" if (root / PROD_CONFIG_REL).is_file() else "workshop"


def _optional_doc(repo, relative):
    """Parsed document, or None when the file is not in this repo."""
    path = safe_repo_path(repo, relative)
    if not path.is_file():
        return None
    return safe_yaml(read_text(path), relative)


def _dynamic_specs(repo, kind):
    """Rows built from the documents the alert/trigger runtime actually reads.

    No row is emitted for a key the file does not declare, so an untouched
    repository (enabled: false, targets: []) yields no threshold row at all.
    """
    rows = specs.ai_rule_specs(_optional_doc(repo, AI_RULES_REL))
    management = _optional_doc(repo, MANAGEMENT_REL)
    rows += specs.notification_specs(kind, management, management is not None,
                                     _optional_doc(repo, PROD_CONFIG_REL))
    if kind == "workshop":
        rows += specs.workshop_alert_specs(_optional_doc(repo, WORKSHOP_ALERT_REL))
    return rows


def _specs(repo):
    kind = variant(repo)
    rows = list(COMMON_SPECS)
    rows += PRODUCTION_SPECS if kind == "production" else WORKSHOP_SPECS
    rows += _dynamic_specs(repo, kind)
    return kind, rows


def _spec_index(repo):
    kind, rows = _specs(repo)
    return kind, {row["key"]: row for row in rows}


def _doc_cache(repo, cache, relative):
    if relative not in cache:
        path = safe_repo_path(repo, relative)
        if not path.is_file():
            raise ConfigError("missing settings file: %s" % relative)
        text = read_text(path)
        cache[relative] = (text, safe_yaml(text, relative))
    return cache[relative]


def _dig(node, dotted):
    return addressing.dig(node, dotted)


def _state(repo) -> dict:
    path = safe_repo_path(repo, STATE_REL)
    if not path.is_file():
        return {}
    text = read_text(path, limit=MAX_STATE_BYTES)
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise ConfigError("invalid console settings state: %s" % str(exc)[:200])
    if not isinstance(data, dict):
        raise ConfigError("console settings state must be a JSON object")
    return data


ABSENT_REASON = ("설정 파일에 이 키가 선언돼 있지 않다(런타임 기본값으로만 동작). 콘솔은 주석을 보존하는 "
                 "한 줄 치환만 하므로 없는 키를 새로 끼워 넣지 않는다. 파일에 키를 먼저 추가하면 편집 "
                 "대상이 된다.")


_MISSING = object()

UNWIRED_REASON = ("현재 배포 코드에 연결되지 않은 설정입니다. 파일에 저장해도 실제 배포에는 적용되지 않으므로 "
                  "편집을 차단합니다.")
UNDECLARED_READER_REASON = ("이 값을 실제로 읽는 코드가 선언돼 있지 않습니다. 저장이 배포에 닿는지 확인할 수 "
                            "없어 편집을 차단합니다(소비 근거를 선언하면 편집 대상이 된다).")

#: deploy-all.sh L1601 `if [ -n "${ALERT_EMAIL:-}" ]` — 빈 값은 "이메일 구독 없음(Alertmanager 미등록)"
#: 이라는 실제 소비 동작이다. state 에 저장된 적 없는 env 이메일은 None 이 아니라 이 값으로 보여 주고
#: 저장 입력으로도 같은 값을 받는다(설정 파일에 가상 주소를 심지 않는다).
ENV_EMAIL_UNSET = ""


def _env_email(row) -> bool:
    return row["type"] == "email" and bool(row["target"]) and row["target"][0] == "env"


def _reader_carries(repo, cache, relative, token) -> bool:
    """True when `relative` exists in this repo and still contains `token`."""
    slot = ("reader", relative)
    if slot not in cache:
        path = safe_repo_path(repo, relative)
        cache[slot] = read_text(path) if path.is_file() else None
    text = cache[slot]
    return text is not None and token in text


UNADDRESSABLE_REASON = ("이 줄을 주석 보존 한 줄 치환으로 지정할 수 없습니다(선언 들여쓰기가 라이터가 "
                        "다루는 형태와 다름). 저장이 실패할 행이므로 편집을 차단합니다.")


def _addressable(repo, row, cache) -> bool:
    """인덱스 경로 행은 라이터가 그 줄을 실제로 짚을 수 있을 때만 편집 대상이다.

    파싱된 문서에 값이 있어도 라이터가 줄을 못 찾으면 저장이 실패한다. 편집 가능으로
    내보내는 대신 카탈로그 단계에서 잠근다.
    """
    target = row["target"]
    if not target or target[0] != "yaml" or "[" not in target[2]:
        return True
    try:
        text, _ = _doc_cache(repo, cache, target[1])
        addressing.locate(text.split("\n"), target[2])
    except (ConfigError, addressing.PathError):
        return False
    return True


def _resolve(repo, row, cache, state):
    """Return (value, editable, noneditable_reason) for one spec row.

    An editable row must name the code that reads it (source_ref) and that code
    must still carry the token, otherwise the row is served read-only: saving a
    value whose reader is gone or unknown would never reach the deployment.
    """
    value = _current(repo, row, cache, state)
    if row["editable"]:
        reference = source_ref(row)
        if reference is None:
            return value, False, UNDECLARED_READER_REASON
        if not _reader_carries(repo, cache, reference[0], reference[1]):
            return value, False, UNWIRED_REASON
        if value is None and row["target"] and row["target"][0] == "yaml":
            return value, False, ABSENT_REASON
        if not _addressable(repo, row, cache):
            return value, False, UNADDRESSABLE_REASON
    return value, row["editable"], row["noneditable_reason"]


def _current(repo, row, cache, state):
    target = row["target"]
    if not target:
        return None
    if target[0] == "env":
        stored = state.get(target[1], row["default"])
        if stored is None and _env_email(row):
            return ENV_EMAIL_UNSET
        return stored
    if not row["editable"] and not safe_repo_path(repo, target[1]).is_file():
        return None
    _, doc = _doc_cache(repo, cache, target[1])
    return _dig(doc, target[2])


def catalog(repo) -> list:
    """Rows describing every setting of this repo variant with its current value.

    Returns a list (contract shape). Each row carries variant, source and the
    code location that actually reads the value, plus noneditable_reason when
    the setting is exposed read-only.
    """
    kind, rows = _specs(repo)
    cache, state = {}, _state(repo)
    out = []
    for row in rows:
        item = {k: row[k] for k in ("key", "label", "description", "type", "min", "max",
                                    "options", "editable", "apply_mode", "noneditable_reason")}
        item["variant"] = kind
        item["value"], item["editable"], item["noneditable_reason"] = _resolve(
            repo, row, cache, state)
        item["default"] = row["default"]
        reference = source_ref(row)
        item["source_ref"] = reference[0] if reference else None
        target = row["target"]
        if not target:
            item["source"] = "runtime"
        elif target[0] == "env":
            item["source"] = "%s (env %s, deploy-all.sh)" % (STATE_REL, target[1])
        else:
            item["source"] = "%s:%s" % (target[1], target[2])
        item["note"] = row.get("note") or SAVED_NOT_DEPLOYED
        out.append(item)
    return out


def _check_value(row, raw):
    key, kind = row["key"], row["type"]
    if kind == "bool":
        if not isinstance(raw, bool):
            raise ConfigError("%s must be true or false" % key)
        return raw
    if kind == "int":
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ConfigError("%s must be an integer" % key)
        if raw < row["min"] or raw > row["max"]:
            raise ConfigError("%s must be between %d and %d" % (key, row["min"], row["max"]))
        return raw
    if kind == "enum":
        if raw not in row["options"]:
            raise ConfigError("%s must be one of %s" % (key, ", ".join(row["options"])))
        return raw
    if kind == "email" and _env_email(row) and raw == ENV_EMAIL_UNSET:
        return ENV_EMAIL_UNSET
    if kind in specs.CHECKS:
        try:
            return specs.check_value(row, raw)
        except specs.SpecError as exc:
            raise ConfigError(str(exc))
    if kind in ("csv", "tier_set"):
        if isinstance(raw, str):
            items = [part.strip() for part in raw.split(",") if part.strip()]
        elif isinstance(raw, list) and all(isinstance(part, str) for part in raw):
            items = [part.strip() for part in raw]
        else:
            raise ConfigError("%s must be a list or comma separated string" % key)
        if len(set(items)) != len(items):
            raise ConfigError("%s must not repeat an entry" % key)
        unknown = [part for part in items if part not in row["options"]]
        if unknown:
            raise ConfigError("%s has unsupported entries: %s" % (key, ", ".join(unknown[:5])))
        if kind == "csv":
            if not items:
                raise ConfigError("%s must list at least one engine" % key)
            return ",".join(items)
        return [tier for tier in row["options"] if tier in items]
    raise ConfigError("%s is not an editable setting" % key)


def _pair_checks(effective, notes):
    for name, unit in (("cpu", "%"), ("memory", "%"), ("connections", "%"),
                       ("disk_usage", "%"), ("replication_lag", "s")):
        warning = effective.get("alerting.thresholds.%s_warning" % name)
        critical = effective.get("alerting.thresholds.%s_critical" % name)
        if isinstance(warning, int) and isinstance(critical, int) and warning >= critical:
            raise ConfigError("alerting.thresholds.%s_warning must be lower than %s_critical (%s)"
                              % (name, name, unit))


def _eks_scaling(repo, kind, effective, cache):
    """(min, desired, max) 세 값. 편집 가능한 행은 저장될 값, 나머지는 설정 파일 선언값.

    Production 은 node_min/node_count 가 eks 블록 잠금 아래 남아 있어 config.yaml 선언값을
    읽어 불변식을 검사한다(콘솔이 그 키를 쓰지는 않는다).
    """
    if kind != "production":
        return (effective.get("env.EKS_NODE_MIN"), effective.get("env.EKS_NODE_COUNT"),
                effective.get("env.EKS_NODE_MAX"))
    try:
        _, doc = _doc_cache(repo, cache, PROD_CONFIG_REL)
    except ConfigError:
        return (None, None, None)
    high = effective.get("eks.node_max", _MISSING)
    if high is _MISSING:
        high = _dig(doc, "eks.node_max")
    return (_dig(doc, "eks.node_min"), _dig(doc, "eks.node_count"), high)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _eks_checks(repo, kind, effective, notes, cache):
    """3 <= min <= 초기(desired) <= max <= 100 을 오토스케일러 계약과 같은 경계로 검사한다."""
    low, want, high = _eks_scaling(repo, kind, effective, cache)
    if not (_is_int(low) and _is_int(want) and _is_int(high)):
        return
    names = (("eks.node_min", "eks.node_count", "eks.node_max") if kind == "production"
             else ("EKS_NODE_MIN", "EKS_NODE_COUNT", "EKS_NODE_MAX"))
    if not low <= want <= high:
        raise ConfigError("EKS node sizes must satisfy %s <= %s <= %s (현재 %d/%d/%d)"
                          % (names + (low, want, high)))
    if high > EKS_NODES_CEILING:
        raise ConfigError("%s must not exceed %d" % (names[2], EKS_NODES_CEILING))
    if low < EKS_NODES_FLOOR and (kind != "production" or "eks.node_max" in effective):
        # 잠긴 키라 콘솔이 고칠 수 없다. 저장을 막는 대신 렌더 단계 거부를 미리 알린다.
        notes.append("%s=%d 은 오토스케일러 계약 하한 %d 보다 낮다. 설정 파일에서 %d 이상으로 올리기 "
                     "전에는 렌더 단계가 config_invalid 로 거부한다."
                     % (names[0], low, EKS_NODES_FLOOR, EKS_NODES_FLOOR))


def _cross_checks(repo, kind, effective, notes, cache):
    if kind == "production":
        _pair_checks(effective, notes)
        if effective.get("monitoring.cloudwatch.mode") != "off" and not any(
                effective.get("monitoring.cloudwatch.namespaces." + ns) for ns in ("rds", "elasticache", "dynamodb")):
            raise ConfigError("cloudwatch.mode is enabled but every namespace is disabled")
    _eks_checks(repo, kind, effective, notes, cache)
    tiers = {grade: effective.get("grades.%s.tiers" % grade) for grade in GRADES}
    if isinstance(tiers.get("none"), list) and tiers["none"]:
        raise ConfigError("grades.none.tiers must stay empty (기본 exporter 메트릭만 수집하는 등급)")
    for lower, upper in (("bronze", "silver"), ("silver", "gold")):
        small, big = tiers.get(lower), tiers.get(upper)
        if isinstance(small, list) and isinstance(big, list) and not set(small) <= set(big):
            raise ConfigError("grades.%s.tiers must be a subset of grades.%s.tiers" % (lower, upper))
    for key, value in effective.items():
        if key.startswith("ai_trigger.targets[") and key.endswith(".rule.min") and value == 0:
            notes.append("%s=0 은 상승형 판정의 하한 게이트를 없앤다(감소형에는 적용되지 않는다)." % key)
    if effective.get("ai_trigger.enabled") and not effective.get("_ai_targets"):
        notes.append("ai_trigger.enabled 를 켜도 분석 대상(targets)이 비어 있으면 아무 분석도 수행되지 않는다.")


def validate(repo, payload) -> dict:
    """Validate {"values": {...}} against this variant's spec and cross-rules."""
    if not isinstance(payload, dict):
        raise ConfigError("payload must be an object")
    values = payload.get("values")
    if not isinstance(values, dict) or not values:
        raise ConfigError("values must be a non-empty object")
    kind, index = _spec_index(repo)
    cache, state, notes = {}, _state(repo), []
    normalized = {}
    for key in sorted(values):
        row = index.get(key)
        if row is None:
            raise ConfigError("unknown setting: %s" % str(key)[:80])
        _, editable, reason = _resolve(repo, row, cache, state)
        if not editable:
            raise ConfigError("%s is not editable: %s" % (key, reason))
        normalized[key] = _check_value(row, values[key])
    effective = {}
    for key, row in index.items():
        if row["editable"]:
            effective[key] = _current(repo, row, cache, state)
    effective.update(normalized)
    try:
        _, ai_doc = _doc_cache(repo, cache, AI_RULES_REL)
        effective["_ai_targets"] = ai_doc.get("targets") or []
    except ConfigError:
        effective["_ai_targets"] = []
    _cross_checks(repo, kind, effective, notes, cache)
    changed = {}
    for key, value in normalized.items():
        target = index[key]["target"]
        if target and target[0] == "env":
            # 저장된 state 에 키가 없으면 기본값과 같아도 "state 파일을 새로 만드는 변경"이다.
            stored = state.get(target[1], _MISSING)
            if stored is _MISSING or stored != value:
                changed[key] = value
        elif value != _current(repo, index[key], cache, state):
            changed[key] = value
    notes.append(SAVED_NOT_DEPLOYED)
    return {"variant": kind, "values": normalized, "changed": sorted(changed),
            "no_op": not changed, "notes": notes}


#: 편집 가능한 키마다 "그 값을 실제로 읽는 코드" 위치. tests 가 파일·토큰 존재를 검증한다.
#: (행 번호는 참고용이고, 테스트는 파일 안에 해당 토큰이 있는지만 확인한다.)
SOURCE_REFS = {
    "env.ALERT_EMAIL": ("deploy-all.sh", "ALERT_EMAIL"),
    "grades.gold.tiers": ("custom-metrics/monitoring-config.yaml", "gold"),
    "grades.silver.tiers": ("custom-metrics/monitoring-config.yaml", "silver"),
    "grades.bronze.tiers": ("custom-metrics/monitoring-config.yaml", "bronze"),
    "grades.none.tiers": ("custom-metrics/monitoring-config.yaml", "none"),
    "monitoring.cloudwatch.mode": ("deploy.sh", ".monitoring.cloudwatch.mode"),
    "monitoring.cloudwatch.scrape_interval_seconds":
        ("deploy.sh", ".monitoring.cloudwatch.scrape_interval_seconds"),
    "monitoring.cloudwatch.namespaces.rds": ("deploy.sh", ".monitoring.cloudwatch.namespaces.rds"),
    "monitoring.cloudwatch.namespaces.elasticache":
        ("deploy.sh", ".monitoring.cloudwatch.namespaces.elasticache"),
    "monitoring.cloudwatch.namespaces.dynamodb":
        ("deploy.sh", ".monitoring.cloudwatch.namespaces.dynamodb"),
    "monitoring.default_replicas": ("deploy.sh", ".monitoring.default_replicas"),
    "monitoring.auto_discovery.enabled": ("deploy.sh", ".monitoring.auto_discovery.enabled"),
    "monitoring.auto_discovery.auto_cleanup": ("deploy.sh", ".monitoring.auto_discovery.auto_cleanup"),
    "monitoring.auto_discovery.mysql_enable_events_statements":
        ("deploy.sh", ".monitoring.auto_discovery.mysql_enable_events_statements"),
    "monitoring.auto_discovery.mysql_enable_table_locks":
        ("deploy.sh", ".monitoring.auto_discovery.mysql_enable_table_locks"),
    "monitoring.auto_discovery.pg_enable_wal_receiver":
        ("deploy.sh", ".monitoring.auto_discovery.pg_enable_wal_receiver"),
    "alerting.enabled": ("deploy.sh", ".alerting.enabled"),
}
SOURCE_REFS.update({"alerting.thresholds.%s" % name: ("deploy.sh", ".alerting.thresholds.%s" % name)
                    for name in _THRESHOLD_PERCENT + ("replication_lag_warning",
                                                      "replication_lag_critical")})
SOURCE_REFS.update({"ai_trigger.%s" % name: ("ai-agent/trigger/config.py", name) for name in (
    "enabled", "poll_seconds", "ingestion_delay_seconds", "backlog_seconds", "replay_seconds",
    "context_lookback_seconds", "max_workers", "max_prompt_signals", "summary_seconds",
    "notify_retry_seconds", "max_notify_attempts")})
SOURCE_REFS.update({"env.%s" % name: ("deploy-all.sh", name) for name in (
    "CLOUDWATCH_MODE", "CLOUDWATCH_SCRAPE_INTERVAL", "CLOUDWATCH_ENGINES", "EKS_NODE_MIN",
    "EKS_NODE_COUNT", "EKS_NODE_MAX", "EKS_AUTOSCALER_ENABLED", "AUTO_CLEANUP",
    "MYSQL_ENABLE_EVENTS_STATEMENTS", "MYSQL_ENABLE_TABLE_LOCKS", "PG_ENABLE_WAL_RECEIVER",
    "CENTRAL_SYNC_ENABLED", "DBOPS_EC_TIERING_ENABLED")})
SOURCE_REFS.update({
    # 근거: ai-agent/setup/deploy-trigger.sh L82·L98 이 REPORT_TOPIC_ARN 을 필수 입력으로 검증하고
    #   trigger/runtime.py 가 그 토픽으로 publish 한다.
    "notifications.report_topic_arn": ("ai-agent/setup/deploy-trigger.sh", "REPORT_TOPIC_ARN"),
    # 근거: deploy.sh L3663-3671 이 yq '.alerting.email_endpoints' 로 읽어 aws sns subscribe 한다.
    "alerting.email_endpoints": ("deploy.sh", ".alerting.email_endpoints"),
    # 근거: deploy.sh L287 `EKS_NODE_MAX=$(yq '.eks.node_max' "$CONFIG_FILE")` → L496 maxSize.
    "eks.node_max": ("deploy.sh", ".eks.node_max"),
    # 설치 배선이 생기기 전에는 토큰이 없어 UNWIRED 로 잠긴다(선언만으로 동작 주장 금지).
    "eks.autoscaler.enabled": ("deploy.sh", ".eks.autoscaler.enabled"),
})

#: 동적 행(파일에 선언된 것만 보고 만드는 인덱스 경로 행)의 소비 근거. 고정 dict 로는 인덱스를 미리
#: 적을 수 없으므로 키 패턴으로 선언하고, SOURCE_REFS 와 똑같이 "그 파일에 그 토큰이 실제로 있는지"
#: 검사를 거친다. 어느 쪽에도 걸리지 않는 편집 가능 행은 fail closed 된다.
_RULE_READER_RE = re.compile(r"^ai_trigger\.targets\[\d+\]\.metrics\[\d+\]\.rule\.([a-z_]+)$")
_ALERT_FOR_READER_RE = re.compile(r"^alert_rules\.groups\[\d+\]\.rules\[\d+\]\.for$")


def _pattern_source_ref(key):
    hit = _RULE_READER_RE.match(key)
    if hit:
        # 근거: ai-agent/trigger/rules.py validate_rule 허용키 집합에 그 이름이 선언돼 있어야 한다.
        return ("ai-agent/trigger/rules.py", '"%s"' % hit.group(1))
    if _ALERT_FOR_READER_RE.match(key):
        # 근거: deploy-all.sh 가 이 파일을 fileb:// 로 AMP 룰 그룹에 그대로 업로드하므로 for 값이
        #   배포된 룰 그룹에 그대로 닿는다.
        return ("deploy-all.sh", WORKSHOP_ALERT_REL)
    return None


def source_ref(row):
    """Return (reader path, token that must still be in it) for a spec row, else None.

    행이 직접 들고 있는 ref 가 우선하고, 그다음이 SOURCE_REFS, 마지막이 인덱스 경로용 패턴이다.
    """
    return (row.get("source_ref") or SOURCE_REFS.get(row["key"])
            or _pattern_source_ref(row["key"]))


#: YAML 1.1 에서 불리언/널/숫자로 재해석되는 문자열. 반드시 인용해서 써야 한다
#: (예: mode: off 는 False 로 읽혀 '.monitoring.cloudwatch.mode' 비교가 깨진다).
_AMBIGUOUS = {"y", "yes", "n", "no", "true", "false", "on", "off", "null", "none", "~"}


def _render_scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if not isinstance(value, str):
        raise ConfigError("unsupported scalar value")
    plain = re.fullmatch(r"[A-Za-z0-9_./:+-]+", value) and value.lower() not in _AMBIGUOUS
    if plain:
        try:
            float(value)
            plain = False
        except ValueError:
            pass
    return value if plain else json.dumps(value)


_KEY_RE = re.compile(r"^(?P<indent>\s*)(?P<key>[A-Za-z0-9_][A-Za-z0-9_.-]*):(?P<rest>.*)$")


def _locate(lines, dotted):
    """Return the index of the line declaring `dotted`, tracking indentation."""
    parts = dotted.split(".")
    stack = []
    for index, line in enumerate(lines):
        match = _KEY_RE.match(line)
        if not match or line.lstrip().startswith("#"):
            continue
        indent, key = len(match.group("indent")), match.group("key")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key))
        if [item[1] for item in stack] == parts:
            return index, indent, match.group("rest")
    raise ConfigError("setting path not found in source: %s" % dotted)


def _strip_comment(rest: str) -> tuple:
    body = rest
    comment = ""
    hit = re.search(r"\s+#", rest)
    if hit and '"' not in rest[:hit.start()] and "'" not in rest[:hit.start()]:
        body, comment = rest[:hit.start()], rest[hit.start():]
    return body, comment


def set_yaml_value(text: str, dotted: str, value) -> str:
    """Replace one scalar or one list under `dotted`, preserving every comment."""
    if "[" in dotted:
        if isinstance(value, list):
            raise ConfigError("list values are not supported inside a sequence path")
        try:
            return addressing.set_path_value(text, dotted, value)
        except addressing.PathError as exc:
            raise ConfigError(str(exc))
    lines = text.split("\n")
    index, indent, rest = _locate(lines, dotted)
    _, comment = _strip_comment(rest)
    if isinstance(value, list):
        inline = rest.strip()
        if inline.startswith("["):
            rendered = "[" + ", ".join(_render_scalar(item) for item in value) + "]"
            lines[index] = " " * indent + dotted.split(".")[-1] + ": " + rendered + comment
            return "\n".join(lines)
        end = index + 1
        item_indent = indent + 2
        while end < len(lines):
            stripped = lines[end].strip()
            if not stripped or stripped.startswith("#"):
                break
            current = len(lines[end]) - len(lines[end].lstrip())
            if current < indent or not stripped.startswith("- "):
                break
            item_indent = current
            end += 1
        block = [" " * item_indent + "- " + _render_scalar(item) for item in value]
        if not block:
            lines[index] = " " * indent + dotted.split(".")[-1] + ": []" + comment
            return "\n".join(lines[:index + 1] + lines[end:])
        lines[index] = " " * indent + dotted.split(".")[-1] + ":" + comment
        return "\n".join(lines[:index + 1] + block + lines[end:])
    lines[index] = (" " * indent + dotted.split(".")[-1] + ": " + _render_scalar(value) + comment)
    return "\n".join(lines)


def _expected_document(doc, updates):
    """Deep copy of `doc` with every dotted update applied, for the equality guard."""
    try:
        return addressing.expected_document(doc, updates)
    except addressing.PathError as exc:
        raise ConfigError(str(exc))


def build_changes(repo, payload) -> list:
    """Return file changes for the validated settings payload. Writes nothing."""
    result = validate(repo, payload)
    kind, index = _spec_index(repo)
    cache = {}
    per_file = {}
    env_values = {}
    for key, value in result["values"].items():
        target = index[key]["target"]
        if target[0] == "env":
            env_values[target[1]] = value
        else:
            per_file.setdefault(target[1], []).append((target[2], value))
    changes = []
    for relative in sorted(per_file):
        text, doc = _doc_cache(repo, cache, relative)
        updated = text
        for dotted, value in per_file[relative]:
            updated = set_yaml_value(updated, dotted, value)
        expected = _expected_document(doc, per_file[relative])
        if safe_yaml(updated, relative) != expected:
            raise ConfigError("rendered %s does not match the expected document" % relative)
        if updated != text:
            changes.append(file_change(repo, relative, updated))
    if env_values:
        state = _state(repo)
        merged = dict(state)
        merged.update(env_values)
        text = json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if len(text.encode("utf-8")) > MAX_STATE_BYTES:
            raise ConfigError("console settings state would exceed %d bytes" % MAX_STATE_BYTES)
        if merged != state:
            changes.append(file_change(repo, STATE_REL, text))
    for change in changes:
        change["note"] = SAVED_NOT_DEPLOYED
    return changes


def load_env(repo) -> dict:
    """Validated workshop environment exports for scripts/console-settings-env.py.

    Values are plain scalars with no shell quoting: the caller renders
    "KEY=value" lines and never evaluates them. Unknown or out-of-range stored
    keys raise, so a tampered state file stops the deploy instead of silently
    exporting a bad value. Production returns {} (its settings live in
    config.yaml, which deploy.sh reads directly).
    """
    kind, index = _spec_index(repo)
    if kind != "workshop":
        return {}
    env_rows = {row["target"][1]: row for row in index.values()
                if row["editable"] and row["target"] and row["target"][0] == "env"}
    out = {}
    for name in sorted(_state(repo)):
        if not isinstance(name, str) or not ENV_NAME_RE.match(name):
            raise ConfigError("invalid setting name in state: %s" % str(name)[:60])
        row = env_rows.get(name)
        if row is None:
            raise ConfigError("unknown workshop setting in state: %s" % name)
        out[name] = _check_value(row, _state(repo)[name])
    return out
