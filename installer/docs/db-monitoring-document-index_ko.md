# DB 모니터링 문서 모음: 최종 수집기 코드 기준

> 문서 개정: 2026-10-15 17:56 KST | 코드 기준: PRODUCTION `04e1021`, WORKSHOP `edca4dd` (2026-10-15 17:41 KST 커밋).
> 오전 09:30 상세문서와 오후 13시 매트릭스·가이드의 후속 현행화본이다. 파일 존재·사본 일치와 최종 코드 반영을 별도로 검증한다.

## 먼저 읽을 문서

1. [기능별 세부 매트릭스](db-monitoring-feature-matrix_ko.md), [Excel](db-monitoring-feature-matrix_ko.xlsx): CloudWatch Database Insights, Exporter 기본(E0)·확장(E+), Custom 및 상용 3개 제품의 세부 비교.
2. [종합 플랫폼 비교](db-monitoring-platform-comparison_ko.md): 프로젝트 중심 비교와 수집 경로 선택 원칙.
3. [수집기 소스 출처](db-monitoring-collector-sources_ko.md): 소스·버전·확인한 범위와 검증하지 못한 범위.

**기능 지원 비교와 수집 경로 선택은 다르다.** 양쪽에서 제공하는 기능은 양쪽에 표시한다. 실제 수집은 의미·단위·차원·시간 집계가 동등할 때 E0 → E+ → CloudWatch 보강 → Custom 순서로 중복을 줄인다. AWS 고유 데이터와 PI AAS를 임의의 DB 스냅샷으로 대체하지 않는다. API 호출·비용 감소는 설계 목표이며 측정된 성과가 아니다.

## 엔진별 상세 문서

| 엔진 | 기능·수집 상세 | self-managed 가이드 |
|---|---|---|
| MySQL | [상세](engine-monitoring-3tier-narrative-mysql_ko.md) | [가이드](custom-script-self-managed-guide-mysql_ko.md) |
| PostgreSQL | [상세](engine-monitoring-3tier-narrative-postgresql_ko.md) | [가이드](custom-script-self-managed-guide-postgresql_ko.md) |
| SQL Server | [상세](engine-monitoring-3tier-narrative-sqlserver_ko.md) | [가이드](custom-script-self-managed-guide-sqlserver_ko.md) |
| Oracle | [상세](engine-monitoring-3tier-narrative-oracle_ko.md) | [가이드](custom-script-self-managed-guide-oracle_ko.md) |
| Valkey/Redis | [상세](engine-monitoring-3tier-narrative-valkey_ko.md) | [가이드](custom-script-self-managed-guide-valkey_ko.md) |
| DynamoDB | [상세](engine-monitoring-3tier-narrative-dynamodb_ko.md) | 관리형 서비스이므로 해당 없음 |

DynamoDB의 self-managed 가이드는 제공하지 않는다. EC2 자체관리 PostgreSQL의 CloudWatch agent 기반 Database Insights 경험은 RDS의 Standard/Advanced 모드와 구분한다. self-managed라는 이유만으로 모든 CloudWatch 관측 경로가 없다고 단정하지 않는다.

## 장애 진단과 상용 수집기 비교

- [Application Signals + 앱→DB RCA (선택 애드온 모듈)](../app-signals/README.md): `deploy.sh`와 따로 실행해 앱 클러스터에 앱 계측을 설치하고, 앱 골든 지표·트레이스와 DB 엔진 지표(`dbha:*`)를 이어 원인 가설을 만든다. 실제 EKS 1회 확인(2026-11-04).

- [Aurora MySQL 장애 진단 가이드](diagnosis-guides/aurora-mysql-fault-diagnosis-guide_ko.md)
- [Grafana Cloud·Alloy 상세](db-monitoring-grafana-comparison_ko.md)

SELECT 진단과 운영 변경을 구분한다. on-demand SQL도 부하·권한·민감정보 검토 후 실행한다. 문서 제작 중 실제 장애 재현이나 SQL 실행은 하지 않았다. 상용 비교는 Datadog·New Relic·Grafana Cloud 3개만 다루며, 미확인은 미지원이 아니다.

## 검증과 한계

Word는 Markdown에서, Excel은 매트릭스에서, 발표 원고는 같은 슬라이드 내용에서 생성해 형식별 내용 차이를 검사한다.

이번 현행화는 문서 작업이며 수집기 코드·DB 설정·배포를 변경하지 않는다. 앞선 수집기 코드는 17:41에 커밋됐지만 문서 수정은 그 이후의 별도 작업이다. 문서 저장은 Git 커밋·푸시를 뜻하지 않는다. 실제 DB 접속, exporter 실행·Kubernetes 배포, 권한·라이선스 충족 확인, 부하·비용 측정은 하지 않았다.
