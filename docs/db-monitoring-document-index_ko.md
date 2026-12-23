# DB 모니터링 문서 모음

**한국어** | [English](db-monitoring-document-index_en.md)

`docs/` 아래의 엔진별 수집 설명, 수집 주기와 등급, 확장 분석, 진단 가이드, 비교 자료의 목차입니다. 통합 콘솔 설치와 사용법은 저장소 루트의 [README](../README_ko.md)에서 시작합니다.

## 먼저 읽을 문서

1. [기능별 세부 매트릭스](db-monitoring-feature-matrix_ko.md), [Excel](db-monitoring-feature-matrix_ko.xlsx): CloudWatch Database Insights, Exporter 기본(E0)·확장(E+), Custom Script와 상용 3개 제품(Datadog, New Relic, Grafana Cloud)을 엔진별 세부 기능 단위로 비교합니다. PostgreSQL 수집기 보충(PG-095~PG-102)이 끝에 붙어 있습니다.
2. [종합 플랫폼 비교](db-monitoring-platform-comparison_ko.md): CloudWatch Database Insights + Exporter + 커스텀 메트릭 구성이 무엇을 제공하고 무엇이 한계로 남는지를 상용 제품과 견주어 설명합니다.
3. [수집기 소스 출처](db-monitoring-collector-sources_ko.md): 비교에 쓴 상용 수집기(Datadog, New Relic, Grafana Alloy)의 공개 소스·문서 출처와 확인 강도, 확인하지 못한 범위입니다.

**기능 지원 비교와 수집 경로 선택은 다릅니다.** 양쪽에서 제공하는 기능은 양쪽에 표시합니다. 실제 수집은 의미·단위·차원·시간 집계가 동등할 때 E0 → E+ → CloudWatch 보강 → Custom 순서로 중복을 줄입니다. AWS 고유 데이터와 PI AAS를 임의의 DB 스냅샷으로 대체하지 않습니다. API 호출·비용 감소는 설계 목표이며 측정된 성과가 아닙니다.

## 엔진별 상세 문서

| 엔진 | 기능·수집 상세 | self-managed 가이드 |
|---|---|---|
| MySQL | [상세](engine-monitoring-3tier-narrative-mysql_ko.md) | [가이드](custom-script-self-managed-guide-mysql_ko.md) |
| PostgreSQL | [상세](engine-monitoring-3tier-narrative-postgresql_ko.md) | [가이드](custom-script-self-managed-guide-postgresql_ko.md) |
| SQL Server | [상세](engine-monitoring-3tier-narrative-sqlserver_ko.md) | [가이드](custom-script-self-managed-guide-sqlserver_ko.md) |
| Oracle | [상세](engine-monitoring-3tier-narrative-oracle_ko.md) | [가이드](custom-script-self-managed-guide-oracle_ko.md) |
| Valkey/Redis | [상세](engine-monitoring-3tier-narrative-valkey_ko.md) | [가이드](custom-script-self-managed-guide-valkey_ko.md) |
| DynamoDB | [상세](engine-monitoring-3tier-narrative-dynamodb_ko.md) | 관리형 서비스이므로 해당 없음 |

상세 문서는 AWS 기본 관측, Exporter, 커스텀 수집이 단계마다 무엇을 더 보여 주는지를 엔진별로 설명합니다(DynamoDB는 AWS 기본 관측, 통합 수집, API·애플리케이션 보강 순서). self-managed 가이드는 EC2 자체관리형·온프레미스·타 클라우드 DB에 커스텀 스크립트를 적용할 때의 수집 경로와 경계를 다룹니다.

DynamoDB의 self-managed 가이드는 없습니다. EC2 자체관리 PostgreSQL의 CloudWatch agent 기반 Database Insights 경험은 RDS의 Standard/Advanced 모드와 구분합니다. self-managed라는 이유만으로 모든 CloudWatch 관측 경로가 없다고 단정하지 않습니다.

## 수집 주기와 등급

- [커스텀 메트릭 수집 주기: 현재 적용 경로](custom-metrics-3tier-interval-implementation_ko.md): realtime·standard·deep 주기의 기본값과 범위, 주기를 정하는 입력 파일, 변경 절차입니다.
- [커스텀 스크립트 서비스 영향도별 수집 주기 배치](custom-metrics-tier-placement_ko.md): 스크립트를 DB 부하에 따라 세 tier에 배치한 결과와 배치 원칙입니다.
- [등급별 커스텀 수집 범위 분리](grade-split-custom-metrics_ko.md): gold·silver·bronze·none 등급이 포함하는 tier와 엔진별 적용 방식입니다.

## 수집 항목 확장 분석

기본 Exporter와 CloudWatch가 채우지 못하는 항목을 커스텀 수집으로 보완한 분석 기록입니다. 각 문서의 앞부분은 현재 수집기 적용 상태이고, 뒤의 경로·행 번호·시험 기록은 분석 당시(2026-10-14~15)의 근거입니다.

- [MySQL](mysql-gap-expansion.md)
- [PostgreSQL](postgresql-gap-expansion.md)
- [SQL Server · Oracle](sqlserver-oracle-gap-expansion.md)
- [Valkey/Redis](valkey-gap-expansion.md)
- [Oracle 보강](oracle-gap-completion-20261015.md): 기본 수집에 넣은 context와 기본 비활성으로 둔 Custom-D 2종, 그 활성화·비활성화 명령입니다.

## 장애 진단과 상용 수집기 비교

- [Aurora MySQL 장애 진단 가이드](diagnosis-guides/aurora-mysql-fault-diagnosis-guide_ko.md): 장애 유형별로 CloudWatch Database Insights, Exporter, 커스텀 메트릭이 각각 무엇을 감지하는지와 분석 방법입니다. 부록 A의 장애 재현 스크립트는 테스트·워크숍 전용 DB에서만 실행합니다.
- [MySQL 커스텀 메트릭 데이터 소스](diagnosis-guides/mysql-custom-metrics-datasources_ko.md): 커스텀 메트릭이 읽는 MySQL 내부 소스(performance_schema, information_schema, SHOW ENGINE INNODB STATUS, sys 스키마)와 장애별 매핑입니다.
- [Aurora MySQL Performance Schema 심화 활성화 가이드](diagnosis-guides/mysql-performance-schema-enablement-guide_ko.md): 기본 비활성인 consumer/instrument를 켤 때 얻는 수집 항목과 오버헤드입니다.
- [Grafana Cloud·Alloy 상세](db-monitoring-grafana-comparison_ko.md): Grafana Alloy `database_observability` 수집기의 공개 소스를 읽어 정리한 조사 보고서입니다.

진단 가이드 세 문서는 같은 폴더에 영어(`_en`)와 일본어(`_ja`) 판이 있습니다. 상용 비교는 Datadog·New Relic·Grafana Cloud 3개만 다루며, 미확인은 미지원이 아닙니다.

## 운영 도구와 실습

- [일일 설정·스키마 수집과 SNS 종합 보고](daily-reporting_ko.md): 하루 한 번 실제 적용 파라미터와 스키마를 수집해 변경을 이메일로 보고하는 기능의 설치, 중앙 관리 설정 순서, 수집 기준입니다. `ai-agent/docs/daily-reporting_ko.md`와 같은 내용입니다.
- [DB 메트릭 수집 계약 도구](db-metrics-contract_ko.md): 기존 DB 수집 job을 Prometheus에 연결할 때 쓰는 독립 CLI(`scripts/db_metrics_contract.py`)와 오프라인 검사기입니다.
- [pglast 로컬 통합 테스트 가이드](pglast-integration-test-guide_ko.md): `ai-agent/security/sql_validator.py`의 SQL 안전성 검증을 DB 없이 로컬에서 시험하는 방법입니다.
- [AgentCore Harness 운영 모드 설정 실습](workshop-agentcore-mode-setup-guide_ko.md): 장애 유형별로 자동 조치와 수동 가이드 중 방침을 정하는 실습입니다.
- [시나리오 07 부하 생성기](workshop-loadgen-cli_ko.md): 잠금 블로킹 체인 시나리오를 기존 EKS에서 유한 Job으로 실행하는 절차입니다.
- [중앙 관리 콘솔 배포 가이드](README_ko.md): 중앙 관리 콘솔을 EKS 안에 따로 올리는 절차입니다.

## 다른 형식의 사본

- 이름이 같은 `.docx`는 해당 Markdown 문서의 Word 사본이고, `db-monitoring-feature-matrix_ko.xlsx`는 매트릭스의 Excel 사본입니다. 이 목차는 Markdown을 기준으로 합니다.
- `aws-db-monitoring-intro.pptx`(영문), `aws-db-monitoring-intro-kr.pptx`, `aws-db-monitoring-platform.pptx`는 모니터링 플랫폼 소개 슬라이드입니다. 슬라이드가 설명하는 원클릭 배포 스크립트(`deploy-all.sh`)는 이 저장소에 없습니다.

## 읽을 때 주의

- 엔진별 문서와 비교 문서에 적힌 코드 기준(`PRODUCTION`·`WORKSHOP` 커밋)은 이 저장소로 합치기 전 두 저장소의 커밋입니다. 문서의 행 번호와 경로는 그 시점 기준일 수 있습니다.
- 이 문서들은 소스·설정을 정적으로 대조한 설명입니다. 실제 DB 접속, exporter 실행, Kubernetes 배포, 권한·라이선스 충족 확인, 부하·비용 측정 결과가 아닙니다.
- 진단 가이드와 self-managed 가이드의 SQL은 읽기 전용 진단과 운영 변경을 구분해서 읽습니다. on-demand SQL도 부하·권한·민감정보를 검토한 뒤 실행합니다.
