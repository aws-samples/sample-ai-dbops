# 우리 DBOPS 구성의 기능·한계 비교: Database Insights·Exporter·커스텀 메트릭

> **최종 코드 기준**: PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` / WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`. **문서 개정**: 2026-10-15 18:03 KST. `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`와 최종 SQL·수집기 입력·배포 참조를 대조했다. 정적 확인이며 실제 DB 실행·Exporter 수신·배포·부하/비용 실측 증거는 없다.

핵심 구성: CloudWatch Database Insights + 기본 Exporter + 커스텀 메트릭

상용 비교 기준: Datadog / New Relic / Grafana Cloud

기준일: 2026-10-15. 대상: Aurora/RDS MySQL·PostgreSQL, RDS SQL Server·Oracle. Valkey/Redis와 DynamoDB는 SQL DBM 비교 밖의 별도 절로 구분한다. 공식 문서와 공개 소스, 실제 DBOPS 저장소를 대조했다. 운영 환경이나 유료 제품을 가동한 성능·비용 실측 보고서는 아니다.

## 1. 먼저 결론

**이 문서의 중심은 우리 프로젝트의 CloudWatch Database Insights + Exporter + 커스텀 메트릭 구성이다.** 무엇을 이미 제공하고, 어떤 질문을 추가 집계로 보완하며, 그래도 남는 한계가 무엇인지 밝히는 것이 목적이다. Datadog·New Relic·Grafana Cloud는 그 구성을 평가하는 상용 비교 기준이며, 제품 소개나 구매 순위가 문서의 목적은 아니다.

상용 비교는 3개로 한정한다. 추가 한 제품인 Grafana Cloud는 공개 Alloy 수집기의 실제 SQL·계획 수집 코드와 글로벌 플랫폼 사용 사례를 확인했다. 다만 플랫폼 고객 사례와 최신 DB 전용 기능 채택은 다른 근거이며 DB 전용 기능 보급률·사용량 순위는 미확인이다. 선정 근거는 §7을 따른다.

**RDS/Aurora에서는 동등한 엔진 지표를 기본 Exporter로 우선 수집하고, Database Insights Advanced의 고유 분석 기능과 AWS 전용 원천을 함께 활용하는 구성을 권장한다.** 이미 AWS가 제공하는 DB Load·Top SQL·지원 엔진의 락/계획 분석을 재구현할 필요는 없다. 반면 이 조합을 Datadog 전체와 동등하다고 설명해서는 안 된다.

기본 Exporter는 엔진 카운터와 내장 collector를, 커스텀 메트릭은 특정 운영 질문에 필요한 제한된 집계를 보강한다. **쿼리·계획·사건의 이력 검색, 특정 trace와 SQL의 연결, 지원 범위 밖 DB까지 일관된 제품 화면으로 운영하는 요구는 숫자 지표만 더해서 해결되지 않는다.** 일부는 AWS의 다른 서비스나 자체 개발로 추가 구현할 수 있지만, 이는 별도 범위·비용이다.

또한 Advanced가 항상 Datadog보다 부족한 것은 아니다. AWS는 공식 표에서 지원 엔진의 lock/plan 이력을 15개월로 명시하며, Datadog은 query metrics 15개월과 query samples 15일을 구분한다. 서로 다른 데이터 유형이므로 보존 일수만으로 승자를 정하지 않는다. [[1]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html) [[2]](https://docs.datadoghq.com/database_monitoring/data_collected.md)

## 2. 비교 범위와 표기

### 2.1 동일하지 않은 상품을 섞지 않는다

| 비교 대상 | 포함 범위 | 자동으로 포함되지 않는 것 |
|---|---|---|
| CloudWatch 기본 서비스 메트릭 | RDS/ElastiCache/DynamoDB 등의 AWS 서비스 지표 | DB 내부 모든 SQL, 상세 OS 프로세스, 실행계획 전문 |
| Enhanced Monitoring | 별도 활성화한 RDS OS·프로세스 관측 | 앱 계측, 모든 엔진의 계획·락 이력 |
| Database Insights Advanced | 관리형 DB 분석 UI, fleet, 상세 쿼리 통계, 엔진별 lock/plan, calling services 등 | 모든 엔진의 동일 심화 기능, Application Signals의 앱 계측이나 로그 export 설정 자동 완료 |
| Datadog DBM | 지원 DB의 query metrics, samples, explain plans 및 DB 전용 분석 | APM/Logs/인프라 전체가 별도 설정·계약 없이 모두 포함된다는 보장 |
| New Relic DPM / 일반 통합 | MySQL·PG·SQL Server 쿼리 분석과 엔진별 별도 통합 | 모든 통합에 동일한 plan·샘플 기능이 있는 것은 아님 |
| Datadog 일반 Integration | 엔진 또는 AWS 서비스 지표, 관련 통합 | SQL DBM과 같은 기능이라고 간주하지 않음 |
| 기본 Prometheus Exporter | upstream에 내장된 collector로 메트릭 생성 | 저장소·Grafana·알림·전문 이벤트 검색 UI. 해당 인프라는 별도로 필요 |
| 커스텀 메트릭 스크립트 | SQL/API/명령으로 추가 **숫자 집계** 수집 | 반환된 SQL·JSON·로그 전문을 영구 저장·검색하는 제품 기능 |

Prometheus Exporter는 CloudWatch Database Insights 화면에 자동으로 메트릭을 삽입하는 플러그인이 아니다. 여기서 “보완”은 **Grafana 등 별도 화면·알림에서 함께 진단하는 구성**을 뜻한다. Prometheus/AMP 저장과 Grafana 구성이 있다는 전제이며, AWS 관리형 기능을 그 화면 안에서 확장했다는 뜻은 아니다.

### 2.2 기능 지원과 수집 경로 선택은 별개

**비교표에는 중복 기능도 양쪽 모두 표시한다.** CloudWatch와 Exporter에 같은 지표가 있더라도 한쪽을 미지원으로 표기하지 않는다. 표는 기능 비교이지 실제 중복 수집 지시가 아니다.

실제 수집 권고는 다음과 같다. 의미·단위·통계·차원·측정 범위가 동등하면 **Exporter 우선**으로 CloudWatch API 호출을 줄인다. DB 엔진 직접 접속형 Exporter에 해당하는 원칙이며, **YACE처럼 CloudWatch API를 대신 호출하는 exporter는 이 원칙만으로 API 비용이 줄지 않는다.** Native AWS 대시보드 사용과 외부 GetMetricData/PI API 폴링도 구분한다. Advanced 구독료, AMP 저장 및 수집기 DB 부하는 별도 비용이다. 실제 절감률은 미측정이다.

### 2.3 판정 코드

- **A: AWS에서 이미 제공**. 활성화·권한·로그 export 같은 전제조건 충족 여부를 확인한다.
- **E: 기본 Exporter로 보완**. E0는 upstream 기본 활성, E+는 내장 collector의 opt-in이다. 사용자 SQL 개발과 구분한다.
- **C: 커스텀 숫자 메트릭으로 부분 보완**. 지표로 원인 후보를 좁힐 수 있으나 사건 전문·이력 UI는 별도다.
- **X: 이 구성만으로 대체 불가**. 앱 계측·전문 저장소·분석 UI 등 별도 구축이 필요하다.
- **조건부 / 미확인**. 엔진·버전·리전·권한 조건 또는 이번 자료의 확인 한계다. 미확인을 미지원으로 바꾸지 않는다.

프로젝트 코드 상태는 위 기능 판정과 별도다. **정의 있음**은 쿼리/파일 존재, **배포 참조 있음**은 렌더·선택·마운트 경로 존재, **기본 미연결**은 명시적 opt-in 작업이 필요한 상태다. **실제 수신 검증**은 별도 단계이며 이번 문서의 모든 프로젝트 경로에서 미실시다. 파일이 존재한다고 운영 활성화로 올리지 않는다.

## 3. Advanced의 실제 지원 범위

### 3.1 엔진별 심화 기능

아래는 CloudWatch의 **현행 모드 비교표**를 우선 근거로 한 범위다. 모든 엔진 마이너 버전·인스턴스 클래스·리전이 같다는 뜻은 아니다. 배포 전에 해당 상세 설정 문서를 다시 확인한다. [[1]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html)

| 환경 | DB Load / Top SQL | Advanced lock 분석·이력 | Advanced 실행계획 분석·이력 | 해석 |
|---|---|---|---|---|
| Aurora MySQL / RDS MySQL | 지원 범위 내 제공 | 현행 전용 lock 기능 지원표 밖 | 현행 plan 기능 지원표 밖 | 기본 신호 부족과 전문·제품 기능 공백을 구분. 이 공백은 exporter만으로 안 메워짐 |
| Aurora PostgreSQL | 제공 | 제공(조건부) | 제공(조건부) | 락·실행계획이 AWS에 없다는 주장은 틀림 |
| RDS PostgreSQL | 제공 | 제공(조건부) | 현행 plan 기능 지원표 밖 | Aurora PG의 plan 기능을 RDS PG에도 일반화하지 않음 |
| RDS SQL Server | 제공 | 현행 전용 lock 기능 지원표 밖 | 제공(조건부) | plan 분석을 커스텀 고유 기능이라고 하지 않음 |
| RDS Oracle | 제공 | 현행 전용 lock 기능 지원표 밖 | 제공(조건부) | 라이선스·권한·계획 수집 조건 확인 필요 |
| EC2 자체관리 PostgreSQL | CloudWatch agent 기반 AAS·wait·쿼리 통계 및 fleet 통합 제공 | Advanced 모드의 표를 적용하지 않음 | Advanced 모드의 표를 적용하지 않음 | **Standard/Advanced 모드 구분 없는 별도 경험**, 메트릭 15개월 보존 |
| Valkey/Redis, DynamoDB | 이 SQL DB 분석표 대상 아님 | 해당 없음 | 해당 없음 | 각 AWS 서비스 메트릭·API·일반 Integration으로 별도 비교 |

EC2 PostgreSQL은 공식 self-managed 문서에서 같은 Database Insights fleet에 표시된다고 명시한다. 따라서 “Database Insights는 RDS/Aurora 전용”이라는 오래된 설명도 그대로 쓰면 안 된다. 이 문서만으로 온프레미스 전체나 자체관리 MySQL·Oracle까지 지원된다고 확대하지 않는다. [[3]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights-Self-Managed.html)

### 3.2 이미 AWS가 제공하므로 격차로 세지 않을 항목

- DB Load(AAS), wait·SQL·사용자 등 차원 분석, per-query 통계와 fleet view.
- 지원 PG 환경의 SQL lock 분석, 지원 엔진의 execution plan 분석 및 guided UI.
- Enhanced Monitoring이 켜진 경우 OS 프로세스 상세. DB 로그를 CloudWatch Logs로 export한 경우 관련 로그·slow SQL 분석.
- **CloudWatch Application Signals를 통한 calling services 연계**. “AWS에는 APM 연계가 없다”는 설명은 틀리다. 앱 계측 전제와 특정 trace↔query 연결의 세부 범위는 별도 비교한다.
- On-demand 분석 및 RDS 이벤트 연계. 엔진·리전 조건과 추천 기능의 범위를 확인하고 무조건 전 엔진 동일이라고 하지 않는다.

### 3.3 보존·설정 문서의 시점 차이

현재 CloudWatch 개요는 Standard의 상세 DB/쿼리 메트릭을 **7일까지 기본 포함, 1~24개월은 유료**로, Advanced에서는 **1~24개월을 모드 요금에 포함**한다고 설명한다. Advanced 기능 자체가 무료라는 뜻은 아니다. 또한 lock/plan 기능의 보존은 **15개월**로 적는다. 상세 RDS 고려사항에는 PI retention을 최소 **465일**로 설정해야 Advanced를 활성화할 수 있다는 문구도 남아 있다. 보존 데이터 유형과 API 설정 조건을 구분해 대상 DB의 실제 설정으로 확인한다. 오래된 “Advanced는 모든 데이터 15개월 고정” 문구를 재사용하지 않는다. [[1]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html) [[4]](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_DatabaseInsights.Considerations.html)

Multi-AZ DB cluster의 멤버 인스턴스를 개별적으로 설정할 수 없다는 제약은 **Multi-AZ DB instance 형태 자체가 미지원이라는 뜻이 아니다**. 원문의 관리 단위를 확인한다. 기본 모드와 일부 plan 지원표에는 페이지별 차이가 있어 여기서는 기본값을 단정하지 않으며, CloudWatch의 현행 기능표와 상세 기능 문서를 기준으로 비교한다.

## 4. 모니터링 항목 비교: 어떤 지표를 누가 채우는가

| 항목 | Database Insights Advanced / AWS 원천 | 기본 Exporter 가능 범위 | 커스텀 메트릭 가능 범위 | Datadog DBM·Integration | New Relic DPM·Integration | 최종 판단·한계 |
| --- | --- | --- | --- | --- | --- | --- |
| CPU·메모리·스토리지·I/O | CW 서비스 지표, EM 프로세스 상세 | DB 카운터 중심. OS는 node/windows exporter 별도이며 RDS 호스트 설치 불가 | 특별한 엔진별 집계 외 중복 최소화 | 엔진/인프라/AWS 통합. 제품·권한별 | 엔진·호스트·AWS 통합. DB 수집기만으로 RDS 호스트 OS를 직접 수집하는 것은 아님 | **A**, 주로 통합/해상도 선택이며 원천 공백 아님 |
| DB Load·wait·Top SQL 부하 귀속 | 이미 제공 | 일부 wait 누적 카운터와 statement collector(E+) | 제한된 active session/wait 집계 가능 | DBM 쿼리·wait 분석 | MySQL/PG/SQL Server DPM의 slow-query·wait 분석. AAS 수치 계약 동등성 미확인 | **A+C**, 순간 count를 시간평균 AAS와 동일하게 취급 금지 |
| 커넥션·버퍼·엔진 상태 상세 | 요약 및 PI counter 일부 | **E0/E+**로 global status, pg_stat 등 세부 카운터 | 지원 목록에 없는 업무별 집계 | 엔진 metric 목록 제공 | nri-* 엔진별 상태 카운터. DPM과 일반 integration 구분 | **E** 효과가 큼. AWS에 있는 같은 값까지 전부 재수집할 필요 없음 |
| SQL 실행 수·누적시간·rows·temp | Top SQL와 per-query 통계 | statement collector **E+**, 버전·권한 필요 | 현재 MySQL/PG Top20 집계 쿼리 정의 존재 | 정규화 쿼리별 metrics·전용 UI | MySQL/PG/SQL Server의 query metrics. 엔진별 조회·상한 다름 | **A+E+/C**. 최근구간 순위·정규화·보존 범위가 달라 동등성 아님 |
| MySQL HLL·purge | Aurora HLL 및 버전별 purge 관련 지표 존재 | HLL·일부 purge 카운터는 innodb_metrics **E+**로도 가능 | 오래된 TX 후보·purge 진행 교차집계 | 엔진 관련 metric 수집 | MySQL 세부 HLL·purge 메트릭의 동등 범위는 이번 비교에서 미확인 | **A+C**. HLL 자체를 AWS 공백으로 쓰지 않음 |
| MySQL row lock / MDL / blocker | 카운트·wait 신호. PG용 lock UI를 MySQL에 적용하지 않음 | table lock 집계와 row-wait 관계는 다른 자료. 기본 collector가 관계 전문을 저장하지 않음 | edge/blocker/waiter 수, MDL 객체별 집계 | DBM의 엔진별 분석/샘플 범위 확인 필요 | DPM wait 지원과 상세 row-lock/MDL 관계 이력은 별개, 후자는 미확인 | **C 부분**, 전체 관계 이력·재생은 **X** |
| PG blocker / idle-in-tx | 지원 PG의 Advanced lock 분석, wait·세션 신호 | locks count **E0**, 관련 collector **E+** | xmin holder·blocked scalar·온디맨드 관계 조회 | DBM 세션·차단 분석 | PG pg_stat_activity·blocking 조회 확인. RDS와 비RDS 샘플 경로 구분 | **A+C**. 커스텀을 AWS에 없는 고유기능으로 일괄표기 금지 |
| PG vacuum·XID·slot·WAL | 원천 AWS 및 DB 통계 일부 | replication_slot, table stats 등 E0/E+ | horizon 원인별 XID age, slot risk, worker queue | PG 통합/DBM 지표 | PG 기본 통계와 DPM 외 세부 horizon/slot 위험 동등성 미확인 | **C**로 운영질문 보강. 숫자만 보고 slot 삭제 안전을 확정할 수 없음 |
| SQL Server TempDB·log·version store·AO | RDS/PI counter 및 서비스 지표 | exporter 구현별 내장 목록 다름 | tier DMV 집계, Version Store 누적 rate/base 분모 교정. AO는 기본 미연결 opt-in | SQL Server 통합/DBM 지표, AO 포함 | nri-mssql DMV·Query Store/활동 폴링 확인. 항목별 상세 동등성 미확인 | **E/C**, Datadog에도 중복 지원이 있으므로 우리만의 기능이라고 하지 않음 |
| Oracle tablespace·resource·ASM·undo·latch | CW/PI 요약과 엔진별 native 분석 | exporter의 기본 context와 옵션에 따름 | V$ 기반 risk·대기 세분화, deep 미사용 인덱스 count/파일 확장 설정. 디스크 여유 보증 아님 | Oracle 통합/DBM 엔진 지표 | Oracle OTel 일반 통합. DPM 3엔진과 같은 plan 기능으로 일반화 금지 | **E/C**, ASM/Data Guard 접근성과 라이선스 조건 별도 |
| 테이블·인덱스 크기·사용·bloat | 엔진별 통계와 쿼리 분석 범위 | tables/stat_user_tables/statio 등 E0/E+ | 미사용 후보·의존성·통계최신성·bloat 대리값 | 지원 엔진의 테이블·인덱스 분석 | 일반 통합·쿼리 분석과 삭제안전/bloat 실측은 별개, 세부 동등성 미확인 | **E/C 부분**, 미사용=삭제 가능 아님, bloat 추정=실측 아님 |
| 자체 지표 임계경보 | CloudWatch metrics/alarms 조합 | 숫자 원천 제공, PromQL/알림 별도 | 업무별 risk 집계 | Datadog monitors | NRQL alert condition 및 임계값 공식 지원. DB별 룰셋 동등성 미확인 | **E/C**, 경보 룰·튜닝·운영은 별도 구현 |

Datadog의 일반 수집 범위와 query 데이터 유형은 [[2]](https://docs.datadoghq.com/database_monitoring/data_collected.md), 전용 query UI·계획 비교는 [[5]](https://docs.datadoghq.com/database_monitoring/query_metrics.md) 기준이다. 엔진별 세부 비교 및 코드 근거는 `engine-monitoring-3tier-narrative-{mysql,postgresql,sqlserver,oracle}_ko.md`를 함께 본다.

## 5. 제공 기능 비교: 지표 수집과 제품 대체는 다르다

| 기능 | AWS Advanced | 기본 Exporter | 커스텀 숫자 메트릭 | Datadog | New Relic DPM·Integration | 남는 판단 |
| --- | --- | --- | --- | --- | --- | --- |
| 장기 query metrics | 현행 1~24개월 정책 | 저장 기능 없음, Prometheus/AMP가 별도 담당 | 지표 저장 경로 설정에 따름 | 15개월 query metrics | 데이터 유형·계약별 보존 정책 확인 필요, DPM 전체 고정기간은 미확인 | **A**, 보존 비용·해상도·카디널리티 구분 |
| 개별 query samples 검색 | slow log·엔진별 분석 전제. Datadog과 샘플 계약 동등성 미확인 | 전문 샘플 저장 안 함 | 집계만으로 개별 실행 복원 안 됨 | snapshots/필터/전용 UI, query samples 15일. 모든 실행 아님 | 3엔진 쿼리 샘플 수집 확인. 제한/필터 존재, 모든 실행 아님 | **X**인 공백 존재, 로그/이벤트 저장 별도 |
| 실행계획 캡처·이력·계획별 비교 | Aurora PG/RDS Oracle/RDS SQL Server 등 지원 조건별 | 계획 JSON 이력 제공 안 함 | Oracle 단계별 수치 구현, SQL Server nonaws XML bytes·수동 XML 조회 제공. 전문 지속 보존·비교 UI는 없음 | 지속 수집·정규화한 plan별 보기. 일부 쿼리는 계획 누락 가능 | MySQL/PG EXPLAIN, SQL Server 캐시 XML 조회 확인. 이력·계획 비교 UI 동등성 미확인 | 지원 환경은 **A**, MySQL/RDS PG 등 공백에는 **X**, 별도 plan pipeline 필요 |
| lock 관계 이력·분석 UI | 지원 PG에 15개월·guided UI | scalar/count와 관계 이력은 다름 | count·깊이 징후만으로 과거 그래프 재현 안 됨 | 엔진별 세션·blocking 기능 | PG/SQL Server blocking 조회 확인. 관계 이력·guided UI 계약 미확인 | PG는 **A**, 나머지 전문 이력은 **X** |
| 데드락 전문·victim·원인 SQL | lock 기능과 deadlock 전용 보존은 별개. DB 로그 설정 검토 | 카운트로 전문 대체 불가 | SQL Server 현재 XEL 1개 수동 조회·victim-list 판정 제공. 전체 그래프 자동 보존 없음 | 엔진별 지원 확인, SQL Server XEvent 등 | 이번 조사에서 엔진별 deadlock 전문 보존 계약 미확인 | **X**인 범위는 이벤트/로그 수집·검색 필요 |
| 호출 서비스 → DB | Application Signals 연계 이미 제공 | 불가 | service label만으로 앱 trace 안 생김 | APM+DBM 연계, 지원 tracer/엔진 필요 | APM UI의 DB 성능 분석 제공. 앱 계측 필요 | **A**, 어느 쪽도 앱 측 설정 없이 완성되지 않음 |
| 특정 trace ↔ query 양방향 연결 | calling services 지원을 넘어 세부 동등성은 별도 검증 | 불가 | 불가 | 공식 full/service propagation, 언어·드라이버·엔진별 조건 명시 | 일반 APM 연결과 특정 query↔trace 양방향 계약의 동등성은 미확인 | 공백이 있다면 **X**, 앱 context 전파·trace 저장 필요 |
| 로그·변경 이벤트·메트릭 통합 | 로그 export와 RDS 이벤트 연계 제공 | 원천 metric만 | 전문 로그와 변경 이력 불가 | Logs/인프라/DBM 제품 연계, 별도 설정 | 플랫폼 연계와 각 DB 로그/변경 이벤트 자동상관 범위는 구분, 세부 미확인 | **A**인 범위 인정, 추가 전용 연계는 **X** |
| fleet / 여러 계정·리전 | 기본 fleet 및 cross-account/cross-region 지원 문서 존재 | Grafana labels로 자체 구성 | 중앙 메타데이터·계정표준 별도 | 태그 기반 host/query 그룹·여러 환경 | 플랫폼 자산 관측은 가능하나 AWS fleet와 세부 UX 동등성 미확인 | **A**, “AWS는 fleet가 없다”는 틀림 |
| 이기종·여러 클라우드 일관된 DBM 경험 | AWS 지원환경 및 EC2 PG 범위 | 여러 환경의 숫자는 수집 가능 | 추가 집계 가능 | 지원 엔진의 self-hosted/cloud 조합 | DPM 3엔진과 기타 엔진 integration의 깊이 차이. 전 엔진 동급은 아님 | 데이터 일부 **E/C**, 동일 DBM 제품 경험은 **X** |
| 자동 추천·이상 분석 | on-demand·proactive 기능 조건부 | 제공 안 함 | 임계/규칙 일부 작성 가능 | DBM 분석·모니터·제품 기능 | 쿼리 최적화 권고 기능 공식 설명 존재. 자동 이상분석·RCA 동등성 미확인 | 규칙 몇 개로 자동 RCA 동등성 주장 불가. 실효성 PoC 필요 |

Datadog의 Query Samples는 snapshot이며 전수 기록이 아니고, per-query metrics는 기본 수집 구간의 Top200 중심이다. 계획 미수집 쿼리도 있다. 따라서 Datadog도 “모든 사건의 완전한 과거 재현”을 보장한다고 설명하지 않는다. [[2]](https://docs.datadoghq.com/database_monitoring/data_collected.md) [[6]](https://docs.datadoghq.com/database_monitoring/query_samples.md)

Datadog trace 연계도 단일 SQL 주석 방식으로만 설명하면 부정확하다. 공식 문서는 MySQL/PG의 comment propagation 외에 SQL Server full mode의 `context_info` 및 추가 round-trip, Oracle의 `V$SESSION.ACTION` 활용과 덮어쓰기 주의를 명시한다. 기존 앱 계측과 충돌 여부를 확인해야 한다. [[7]](https://docs.datadoghq.com/database_monitoring/connect_dbm_and_apm.md)

## 6. Valkey/Redis와 DynamoDB는 별도 비교

| 엔진 | AWS | Datadog 비교 대상 | New Relic 비교 대상 | Exporter·커스텀으로 보완 | 그래도 남는 한계 |
|---|---|---|---|---|---|
| Valkey/Redis | ElastiCache CW·지원되는 로그 전달·엔진 명령 | 일반 Redis/ElastiCache Integration. SQL DBM과 동일시하지 않음 | nri-redis 일반 통합. Valkey 버전별 호환 미확인 | redis_exporter, INFO·command·memory/cluster 지표. Lua의 fail/ fail?/handshake는 상태별 노드 개수, 개별 노드/슬롯 매핑 아님 | 명령 전문·이력·앱 요청과의 연계는 별도 로그/APM. Valkey 신버전 명령을 Redis호환이라고 무조건 지원 가정 금지 |
| DynamoDB | CW + DescribeTable + Contributor Insights + CloudTrail + 앱 SDK | AWS DynamoDB Integration 및 별도 Logs/APM | AWS integration/Metric Streams. SQL DPM 3엔진 기능과 구분 | YACE는 CW 재수집. 제어API 메타데이터 캐시, 실제 InsightRuleReport, 원인별 throttle 보강 | DB 내부 세션·SQL플랜은 양쪽 모두 관측 대상 아님. 요청별 end-to-end 지연·retry는 앱 계측 필요 |

우리 DynamoDB 도구의 Contributor Insights 기능은 현재 상태·규칙 목록 조회까지이며 Top-N 실제 핫키 report가 아니다. PRODUCTION `deploy.sh`의 `DDB_METRICS`는 full/exclusive에 복제 지표(`ReplicationLatency`, `PendingReplicationCount` 등)가 있으나 TTL 삭제 수 `TimeToLiveDeletedItemCount`는 없다. WORKSHOP의 `dynamodb/` recording rules·dashboard 파일을 PRODUCTION에도 공통 배포된 것으로 보지 않는다. `DescribeTable`의 item count/size는 느리게 갱신되는 근사치다. API가 있다는 이유로 실시간 관측이 완성됐다고 하지 않는다. 상세 근거·현재 코드 수정 대상은 `engine-monitoring-3tier-narrative-dynamodb_ko.md`에 정리했다. [[8]](https://docs.datadoghq.com/integrations/amazon-dynamodb.md)


New Relic 근거: [[NR1]](https://docs.newrelic.com/docs/infrastructure/infrastructure-data/query-performance-monitoring/), [[NR2]](https://docs.newrelic.com/docs/alerts/create-alert/create-alert-condition/create-nrql-alert-conditions/), [[NR3]](https://docs.newrelic.com/docs/alerts/create-alert/set-thresholds/set-thresholds-alert-condition/). PG 상세 호출 경로는 엔진별 문서, MySQL/SQL Server 포함 고정 소스는 `db-monitoring-collector-sources_ko.md`를 따른다.

## 7. 추가 상용 제품은 Grafana Cloud 하나로 한정

| 제품 | 이번 비교 범위 | 직접 확인한 수집기 | 글로벌 사례와 한계 |
|---|---|---|---|
| Datadog | MySQL/PG/SQL Server/Oracle DBM. Redis·DynamoDB 일반 통합은 별도 | integrations-core, Oracle datadog-agent 코드 | 이번 문서는 고객 수·시장점유율 순위를 비교하지 않음 |
| New Relic | MySQL/PG/SQL Server DPM, 기타 엔진 일반 통합 | nri-mysql/nri-postgresql/nri-mssql 코드. 고정 SHA·열람 방법은 출처 목록 참조 | bigbasket/Turo는 DB 이슈를 찾은 플랫폼/APM 사례, 최신 DPM 채택 증거는 아님 |
| Grafana Cloud | 공식 DBO 안내 MySQL/PG. SQL Server 소스 존재와 정식 지원은 구분 | Alloy SQL·샘플·계획 함수. 핵심 6파일 고정 SHA 재검증, 나머지는 main 열람 | LATAM Airlines는 Grafana Cloud 플랫폼 사례. DBO 전용 실명 사례와 보급률은 미확인 |

**Grafana Cloud 선정 이유**: 공개 Alloy 수집기의 SQL·EXPLAIN 처리와 부하 제어를 분석할 수 있고 글로벌 플랫폼 사용 사례가 있어 비교 가치가 있다. 다만 최신 DBO가 Datadog DBM만큼 널리 도입됐다고 판단한 것은 아니다. SQL Server 코드 존재를 GA로, DBO 전용 디렉터리 부재를 Grafana 전체 제품 미지원으로 확대하지 않는다.

사례: [[N1]](https://newrelic.com/customers/bigbasket), [[N2]](https://newrelic.com/customers/turo), [[G1]](https://grafana.com/blog/2025/03/07/how-latam-airlines-uses-grafana-cloud-for-real-time-observability-that-improves-customers-experiences/). 공식 기능 범위: [[N3]](https://docs.newrelic.com/docs/infrastructure/infrastructure-data/query-performance-monitoring/), [[G2]](https://grafana.com/docs/grafana-cloud/monitor-applications/database-observability/introduction/).

### 7.1 Grafana Cloud 수집 항목

앞의 §4와 같은 질문을 적용한다. 표 폭을 줄이기 위해 별도로 배치했으며 “미확인”은 미지원이 아니다.

| 수집 항목 | Grafana Cloud DBO |
| --- | --- |
| CPU·메모리·스토리지·I/O | DBO SQL 수집기 외 호스트/클라우드 통합 범위 별도 확인 |
| 쿼리 실행 수·시간·Top SQL | MySQL performance_schema, PG pg_stat_statements |
| 활성 세션·wait | MySQL events_waits_history, PG pg_stat_activity |
| row lock·blocker | MySQL data_locks/data_lock_waits, PG 상세 범위는 소스 문서 참조 |
| HLL·purge / vacuum·XID·slot | DBO만의 전체 세부 계약 미확인 |
| 테이블·인덱스 | index_stats 등 수집 경로 |
| 자체 임계경보 | 이번 DBO 소스 조사로 룰·UI 검증 안 함 |

### 7.2 Grafana Cloud 제공 기능

| 제공 기능 | Grafana Cloud DBO |
| --- | --- |
| 실행계획 캡처 | MySQL/PG EXPLAIN 코드 확인. SQL Server Query Store 경로 소스 존재, 제품 지원단계 별도 |
| 개별 샘플과 이력 | 샘플·계획 수집은 확인. 보존기간·plan 비교 UX 동등성 미확인 |
| lock 관계의 과거 분석 | 원천 수집과 과거 관계 재생 기능을 구분, 동등성 미확인 |
| 앱 trace ↔ SQL | Beyla/APM과 DBO의 자동 상관 세부 미확인 |
| 자동 추천 | DBO 제품 설명과 백엔드 알고리즘 검증은 별개 |
| 여러 엔진·클라우드 | 제품 공식 지원표와 Alloy 소스 존재를 구분 |
| 비용·부하 우열 | 실측 없음 |

수집기의 소스 공개는 SaaS UI·추천 알고리즘·전체 서비스의 공개와 다르다. Grafana Beyla/APM과 DB 내부 DBO 수집기의 역할 및 자동 상관 기능도 구분한다.

### 7.3 수집 부하 비교에서 확인한 설계 차이

| 제품/경로 | 확인한 제어 방식 | 숫자만 보고 결론내리면 안 되는 부분 |
|---|---|---|
| New Relic MySQL | count 기본 20/최대30 상수, SELECT/WITH 계획 대상, 일반 5초/계획10초 timeout | 반환 건수가 DB 스캔 비용 상한은 아님. PG와 SQL Server 경로는 별도 |
| Datadog MySQL/PG | query signature별 재EXPLAIN cooldown 및 query/plan별 sample cooldown, 실패 캐시 | 모든 신규 쿼리의 총비용을 제한하는 단일 전역 quota와 다름 |
| Grafana Alloy | PG EXPLAIN 배치 비율·denylist, 엔진별 별도 계획 수집 | LIMIT 리터럴 부재가 부하 제어 부재를 뜻하지 않음 |

EXPLAIN(ANALYZE 없음)은 일반적으로 쿼리 본문을 실행해 시간을 측정하지 않는 계획 요청이다. 그러나 계획 생성·카탈로그 조회에도 비용이 있으며, 확장 함수·권한·엔진별 동작까지 포함해 “절대 부작용 없음”을 보장하지 않는다. **EXPLAIN ANALYZE는 실제 실행을 수반하므로 별도 승인·환경·timeout 기준이 필요하다.** SQL Server의 캐시된 계획 XML 조회는 이 두 방식과도 구분한다.

이번 비교에서는 다음을 주장하지 않는다: 시장점유율 순위, 성능/부하 우열, 절감률, SQL·계획 전수 보존, 기본 Exporter+스크립트의 상용 제품 완전 대체. 미확인 셀을 낮은 점수나 미지원으로 바꾸지 않는다.


## 8. 현재 저장소의 구현 범위와 남는 한계

### 8.1 실제 DBOPS 수집 코드 대응표

아래는 최종 커밋의 **SQL 정의·배포 연결·실제 수신 증거**를 분리한 표다. 쿼리 그룹명과 최종 시계열명은 다를 수 있다. SQL Server와 MySQL sql_exporter는 반환값별 metric 정의를 따르고 Oracle은 context와 값 이름을 조합한다. 이번 검토에서 실DB SQL/Exporter 실행·배포·수신은 검증하지 않았다.

| 엔진 / 코드 경로 | 정의된 수집과 최종 수정 | 연결 상태 | 남는 범위 |
|---|---|---|---|
| MySQL `mysql/standard.yaml` → `mysql/sql-exporter/standard.yaml` | Top SQL TOP20, Buffer Pool 세부 8개 값, full-table-scan digest/schema 라벨과 5개 값의 변환 일치 | 양쪽 tier sql_exporter 입력. 공식 mysqld_exporter가 원본 사용자 SQL을 직접 읽는 구조 아님 | SQL 전문·테이블 귀속·플랜 이력 없음. 누적 Top-N과 최근 악화 순위는 다름 |
| MySQL `mysql/realtime.yaml`, `standard.yaml` | lock edge/blocker/waiter·MDL count, readview holder·purge 관련 수치 | 생성된 sql_exporter tier 입력 | 관계 전문의 과거 재생·원흉 자동 확정 없음 |
| MySQL `mysql-nonaws-custom-queries.yaml` → `mysql/sql-exporter/nonaws.yaml` | 계측 연결 제외, 빈 상태를 CPU 대신 active_unclassified, 미완료 wait만, PFS 숫자 메모리 bytes | 변환 생성물 있음, 기본 tier 배포 미연결. min_interval=30s | SQL·세션·메모리 상세와 GTID는 `mysql/optional-session-diagnostics.sql` 수동 조회. GTID 일치 자동 판정 아님 |
| PostgreSQL legacy 2개 + `postgresql/{realtime,standard,deep}.yaml` | build-pg-queries.py 병합. 중복 DB counter/checkpointer 제거, 기존 PG17 분기 유지. Top SQL/vacuum horizon/slot risk/인덱스 검토 집계 유지 | 양쪽 등급별 병합 입력. optional 파일은 자동 포함하지 않음 | 기존 모든 SQL의 버전 호환 보증은 아님. Top SQL 일부 시간 컬럼의 버전 전제와 확장 권한 확인 |
| PostgreSQL `postgresql/ondemand-sql/*.sql` | 활성 세션·blocking 관계·idle-in-tx·자기 backend memory SELECT 4개 | 수동 전용, 기본 tier에서 분리 | 다른 backend 메모리·과거 세션 이력·자동 취소/종료 기능 아님 |
| PostgreSQL `optional-pg16-io-fsync.yaml`, `optional-pgstattuple-bloat.yaml` | PG16+ fsync 보강, 확장·권한 전제 물리 bloat | 기본 빌드/배포 미연결 opt-in | pgstattuple 대상 선별·5개 제한·relpages 상한·1일 cache도 무부하 보증 아님. 기존 bloat 대리값과 구분 |
| SQL Server `sqlserver/{realtime,standard,deep}.yaml` | 23/38/36개 metric 정의, queries/query_ref 공유·값별 분리. Version Store 누적 counter와 대응 base 분모, scheduler standard 집계 | 양쪽 sql_exporter sidecar tier 입력 | XML/세션 원문 이력 아님. query_hash 집계 DB 귀속·Query Store 평균 계약·대상 DB 확인 |
| SQL Server `mssql-nonaws-custom-collectors.yaml` | 21개 metric 정의. Job 최근 5분 실패 gauge(step_id=0 별도), CPU TOP20 plan XML bytes | 기본 미연결, min_interval 미지정 | 잡 증분이력·원문 저장 아님. mixed perf-counter gauge와 빈 instance 필터, sql_handle 라벨 충돌 가능성 검증 필요 |
| SQL Server `optional-queryplan-xml-ondemand.sql`, `optional-deadlock-xel-ondemand.sql` | DB별 XML 원문 TOP20, 현재 XEL 1개에서 victim-list 기반 참여자/input buffer 조회 | 수동 전용. AlwaysOn YAML도 별도 기본 미연결 opt-in | 사건 전체·과거 롤오버·원문 자동 저장/UI 없음. 비피해자를 승자로 단정하지 않음 |
| Oracle community/official `standard.yaml`, `deep.yaml` | `sup_sql_plan_steps`: 상위5 child cursor의 cost/cardinality/depth. `deep_unused_indexes`, `deep_datafile_autoextend` 추가 | PRODUCTION은 공식 tier 렌더/Pod 마운트. WORKSHOP은 central-sync.sh 게시 경로 확인, deploy-all.sh의 Oracle 초기 workload 연결은 확인되지 않음 | 숫자는 전체 plan tree·predicate·actual rows·이력 UI 아님. datafile max는 실제 디스크 여유 아님 |
| Oracle `oracle-nonaws-custom-metrics.yaml`, `oracle/official/nonaws.yaml` | 각 단일 metrics 목록, 동일 10 context·SQL/라벨/값. 세션/wait·Top SQL·sysstat·redo·plan 단계 수치 | 둘 다 기본 미연결. exporter에 맞춰 하나 선택 | ASH는 일반 파일에서 제외. 순간 세션·누적 wait를 PI AAS와 동일시 금지 |
| Oracle `optional-diagnostics-pack.yaml` | `optpack_ash_aas_by_event`, ASH 최근5분 wait_class 집계 | 기본 렌더/마운트 미연결, 라이선스·권한·이용 조건 확인 후 별도 작업 | 원본 세션 스트림 저장 아님. 라이선스 보유를 자동 검사하거나 승인하지 않음 |
| Redis/Valkey `redis/redis-custom-metrics.lua`, `redis/standard.yaml` | CLUSTER NODES의 정확한 fail(FAIL)/fail?(PFAIL)/handshake 토큰별 count | 양쪽 Lua 배포 참조 있음. cluster 설정·명령 허용·상한 조건 필요 | 노드 ID·슬롯 상세 매핑/이력 없음. PFAIL을 FAIL에 합산하지 않음 |

**Top SQL 숫자 지표는 tier 수집 구성에 이미 들어 있다.** 반대로 모든 nonaws/optional 파일이 자동 배포되거나 수동 SQL 결과가 상시 저장되는 것은 아니다. 플랜 단계 숫자·XML bytes·온디맨드 원문을 전문 보존/UI와 구분한다. top-N 교체·통계 reset·캐시 축출은 rate와 과거 비교에 영향을 주고, 정의된 metric 수를 실제 시계열 수로 세지 않는다.

#### 기본 Exporter와 현재 템플릿은 같은 뜻이 아니다

- **기본 제공, 기본 활성, 우리 템플릿 활성**을 분리한다. upstream에 내장된 collector를 켜는 것은 커스텀 SQL 개발이 아니다. 다만 설치만 하면 자동으로 수집되는 것도 아니다.
- MySQL v0.16.0 upstream 기본 활성은 `global_status`, `global_variables`, `slave_status`다. 현재 `auto-discovery/exporter-templates/mysql-exporter-template.yaml`은 tables, innodb_metrics, processlist, engine_innodb_status, eventswaits, file_events, tableiowaits, tablelocks 등을 추가 활성화한다. `perf_schema.eventsstatements`는 이 템플릿에 명시되지 않았으며, 현재 커스텀 Top SQL과 별도로 켤 경우 중복을 검토한다.
- PostgreSQL exporter의 `stat_statements`는 upstream 문서상 opt-in이고, 현재 PostgreSQL 템플릿에는 명시적으로 켜져 있다. 이를 “기본 Exporter로는 Top SQL 수집 불가능”이라고 쓰지 않는다. extension 설치·권한·버전 호환성은 별도 전제다.
- 템플릿의 `${EXPORTER_IMAGE}`는 실제 치환된 이미지 digest로 최종 확인한다. upstream master의 기능을 고정된 구버전 이미지 기능으로 간주하지 않는다.

근거: [[P1]](https://raw.githubusercontent.com/prometheus/mysqld_exporter/v0.16.0/README.md), [[P2]](https://raw.githubusercontent.com/prometheus-community/postgres_exporter/v0.16.0/README.md), 로컬 WORKSHOP의 `auto-discovery/exporter-templates/`, PRODUCTION의 `auto-discovery/templates/`, 양쪽 `custom-metrics/`. 템플릿 옵션 서술은 WORKSHOP 기준이며 운영 배포의 활성 옵션을 별도 확인한다.

### 8.2 저부하 수집 원칙과 현실적인 운영 비용

**SELECT만 실행한다고 비용이 0인 것은 아니다.** 통계 뷰 조회, 집계 정렬, 계획 생성도 DB CPU·메모리·락·네트워크를 쓴다. 샘플링을 빠르게 하면 더 짧은 사건을 볼 가능성은 올라가지만 누락 0을 보장하지 않는다.

1. **동등한 중복 지표는 Exporter를 우선한다.** CloudWatch API 호출 감소가 목적이다. 이름뿐 아니라 의미·단위·통계·차원·측정범위가 일치하는지 확인한다. AAS, RDS 호스트 OS, AWS 서비스 전용 지표는 일반 DB exporter 카운터로 임의 대체하지 않는다. YACE는 CloudWatch API 기반이므로 직접 DB 접속형 exporter와 구분한다.
2. **주기와 캐시를 구분한다.** Prometheus scrape, DB SQL 실행, 수집기 캐시, AWS 발행주기는 서로 다르다. scrape만 5초로 줄여도 cache가 60초면 새로운 DB 관측은 60초다. `/metrics` readiness probe가 DB 쿼리를 발생시키는 exporter는 probe 트래픽도 비용에 포함한다.
3. **결과 LIMIT는 스캔 비용 상한이 아니다.** 통계 테이블 전체를 집계·정렬한 뒤 LIMIT 20을 적용하면 반환은 작아도 DB 작업은 클 수 있다. 대상 DB·테이블 allowlist, SQL timeout, 수집 동시성, 전체 cycle 시간예산을 함께 둔다.
4. **전문을 label로 넣지 않는다.** SQL 텍스트, 실행계획 JSON, 모든 세션 ID, DynamoDB 키 값은 높은 cardinality와 정보 유출을 만든다. 지표에는 제한된 집계, 전문은 별도 접근제어 저장소로 나눈다. 최종 MySQL non-AWS 설정은 원시 세션 ID label을 제거하고 SQL 샘플 대신 digest hash를 사용한다. `sql_digest`·PostgreSQL `queryid`처럼 쿼리 식별자를 남긴 경로도 시간에 따라 늘어나는 series 수를 측정해야 한다.
5. **실패와 0을 분리한다.** UNSUPPORTED, NO_DATA, ACCESS_DENIED, TIMEOUT, scope_skipped와 실제 정상 0을 구분한다. 수집기 `up=1`은 모든 DB 쿼리의 성공을 뜻하지 않는다.
6. **변경 전후를 같은 부하에서 측정한다.** app p95/p99·오류율, DB CPU·wait, scrape duration·timeout, sample/series 수를 비교한다. 부하 허용치는 업무 SLO와 기준선에 맞춰 정하며 보편적인 “1% 미만”을 보장하지 않는다.

Exporter/스크립트에는 별도 상용 DBM 라이선스가 없을 수 있지만 무료 운영은 아니다. 수집 컴퓨팅, AMP·Grafana·로그·객체 저장, API 호출, 네트워크, 보안 및 버전 유지보수, 온콜 비용이 남는다. Advanced, Datadog DBM, APM/Logs의 계약·포함량도 분리해야 한다. **이번 조사에서는 실제 비용 절감률과 성능 오버헤드를 측정하지 않았다.**

### 8.3 최종 판단: 이렇게 해도 안 되는 부분

| 요구 | Advanced + 기본 Exporter + 커스텀 숫자 메트릭만으로 가능한가? | 현실적인 이유와 추가 구성 |
|---|---|---|
| 수집하지 않은 과거 실행계획·세션·데드락 사건 복원 | **불가** | 사전에 해당 이벤트·샘플을 저장하지 않았다면 사후 SELECT로 복원할 수 없다. 지원되는 AWS/Datadog 기능도 실제 수집·보존 조건 내에서만 가능 |
| 모든 SQL 실행의 정확한 p99와 모든 단발성 이상치 기록 | **불가** | 누적 평균·Top-N·주기 스냅샷은 개별 실행 분포가 아니다. 요청 계측/히스토그램/로그·샘플 저장이 별도로 필요하며 샘플링 시 여전히 전수 보장은 없음 |
| 모든 엔진에서 같은 실행계획 이력·plan regression 전용 UI | **불가** | AWS의 엔진별 계획 지원 차이를 exporter 숫자로 없앨 수 없다. 미지원 범위에는 별도 plan 수집기·버전별 parser·정규화·저장·비교 UI가 필요 |
| 기존 Application Signals 연계 범위를 넘어 특정 trace ↔ SQL 연결을 추가 | **메트릭만으로 불가** | AWS의 calling services 연계는 이미 지원한다. 그 이상의 query/trace 식별 연결에 공백이 있다면 앱 계측·context 전파·trace 저장이 필요. 지표 label만으로 대체되지 않음 |
| SQL 전문·플랜 JSON·데드락 그래프의 검색/마스킹/접근통제/이력 | **불가** | Prometheus 숫자 시계열만으로는 부적절. 별도 이벤트 저장소와 보안·검색 UI가 필요 |
| Database Insights 미지원 엔진·배포 환경을 같은 화면에 편입 | **불가** | EC2 자체관리 PostgreSQL은 이미 CloudWatch agent 기반 네이티브 지원(Advanced 모드와는 별도)한다. 그 밖의 미지원 조합을 일반 exporter가 Database Insights 지원으로 바꿔 주지는 않음 |
| 상용 제품의 통합 UX·지원·업그레이드 호환성까지 확보 | **불가** | 데이터 일부를 수집하는 것과 지속적으로 운영되는 제품을 만드는 것은 범위가 다름. 직접 구축하면 팀이 책임져야 함 |

여기서 **불가**는 기술적으로 영원히 구현할 수 없다는 의미가 아니다. 사용자가 요청한 **Advanced + 기본 Exporter + 커스텀 메트릭 스크립트**라는 구성만으로는 충족하지 못한다는 뜻이다. 별도 애플리케이션 계측·이벤트 저장·분석 UI를 개발하면 일부 격차를 줄일 수 있지만, 그 시점부터는 단순한 지표 보강이 아니라 별도 모니터링 제품 개발이다.


## 9. 읽는 순서와 검증 범위

- 엔진별 세부 메트릭·제약: `engine-monitoring-3tier-narrative-{mysql,postgresql,sqlserver,oracle,valkey,dynamodb}_ko.md`
- 장애 진단: `diagnosis-guides/aurora-mysql-fault-diagnosis-guide_ko.md`
- 수집기 GitHub·실제 열람 URL·고정 버전: `db-monitoring-collector-sources_ko.md`
- 추가 제품 상세: `db-monitoring-grafana-comparison_ko.md`

문서와 코드의 정적 검토 결과다. 유료 제품 설치·AWS 배포·장애 재현·실측 성능/비용 비교는 수행하지 않았다. 수집기/SQL/YAML을 읽은 범위와 실제 운영 수신 검증은 다르다. 공개 문서도 갱신되므로 도입 시 대상 버전·리전·권한·계약을 확인한다.
