# DynamoDB 모니터링: AWS 기본 관측, 통합 수집, API·애플리케이션 보강

> 대상: Amazon DynamoDB. 현행화: 2026-10-15 KST. 코드 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`. 근거: 공식 문서와 WORKSHOP/PRODUCTION 로컬 코드의 정적 확인. 실제 AWS 배포·메트릭 수신·부하 측정은 이번 문서 작업에서 수행하지 않았다.

## 핵심 결론과 이전 설명 정정

**최종 코드 재검토, 신규 구현 아님**: 이번 최종 수집기 동기화 notes에는 DynamoDB 변경이 없고, 아래 YACE/API 경로와 잔여 과제를 최종 배포 스크립트에서 다시 대조했다. 문서 수정은 코드·배포·AWS 호출 또는 P0/P1 과제 구현 완료를 의미하지 않는다. E0 → E+ → CW Advanced → Custom 선호는 의미·단위·차원이 동등한 직접 DB 지표에만 적용한다. DynamoDB는 DI 대상이 아니며 YACE가 CW API를 사용하므로 API 호출을 없애는 대체 수집기가 아니다. 기능표에서 중복 지원은 유지한다.

**DynamoDB에는 SQL 엔진 내부 접속형 모니터링이 없지만, CloudWatch 서비스 메트릭만이 관측의 전부는 아니다.** CloudWatch에 DynamoDB 제어 API, Contributor Insights 보고서, CloudTrail, 애플리케이션 SDK 계측을 더할 수 있다. 따라서 “전용 Agent 체크가 없으니 양사와 격차가 없다”는 이전 결론을 철회한다. Datadog은 공식 통합에서 `DescribeTable` 기반 테이블·GSI 크기 및 아이템 수, 태그, CloudTrail 로그 연계를 명시한다. [[D1]](https://docs.datadoghq.com/integrations/amazon-dynamodb.md)

기존 문서의 두 단계는 **CloudWatch 시계열을 Prometheus로 옮기는 경로**를 설명할 때만 유효하다. 전체 관측 범위는 다음처럼 나눈다.

| 관측 층 | 얻을 수 있는 정보 | 얻을 수 없는 정보 |
|---|---|---|
| AWS 서비스 메트릭 | 용량 소비, 스로틀 원인별 카운터, 서비스 처리 지연, 오류, 복제 | 개별 요청의 전체 왕복시간·재시도 상세, DB 내부 버퍼·세션·SQL 실행계획 |
| Prometheus/Grafana 통합 | 수집한 원본 시계열의 공통 대시보드·알림·보존 | exporter를 추가하는 것만으로 원본에 없는 지표를 생성하지 않음 |
| 제어 API·Contributor Insights·로그·SDK 보강 | 메타데이터, 핫키 보고서, 설정 변경 관리 이벤트·항목 API 데이터 이벤트 감사, 요청별 지연·재시도·스로틀 사유 | 관리형 엔진 내부 구현 자체는 여전히 비공개 |

이 세 번째 층은 MySQL의 `performance_schema` 같은 내부 진단 SQL과는 다른 보강이다. 서버리스라는 이유로 커스텀 관측이 불가능하다고 설명하지 않는다. 애플리케이션 계측, 추가 API 수집 및 CloudTrail 데이터 이벤트는 별도 권한·비용·개인정보 검토가 필요하다.

## 1. AWS 기본 관측으로 답할 수 있는 질문

### 1.1 지표와 차원 계약

CloudWatch에서 지표를 고를 때는 **이름 + 차원 조합 + 통계 + period + 단위**를 함께 맞춰야 한다. 이름이 맞아도 차원이 다르면 무데이터가 될 수 있다. 아래 차원은 대표적인 조회 단위이며 전체 발행 조합은 AWS 공식 레퍼런스로 확인한다. [[D2]](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html)

| 질문 | 대표 지표·소스 | 해석과 주의 |
|---|---|---|
| 용량을 얼마나 쓰는가? | `ConsumedReadCapacityUnits`, `ConsumedWriteCapacityUnits`, `ProvisionedReadCapacityUnits`, `ProvisionedWriteCapacityUnits` | 소비 `Sum / period(초)`와 프로비저닝 초당 용량을 비교. 온디맨드에는 프로비저닝 사용률을 적용하지 않음. 테이블과 GSI 분리 |
| 무엇 때문에 스로틀되는가? | `Read/WriteThrottleEvents`, `Read/WriteKeyRangeThroughputThrottleEvents`, `Read/WriteProvisionedThroughputThrottleEvents`, `Read/WriteAccountLimitThrottleEvents`, `Read/WriteMaxOnDemandThroughputThrottleEvents` | 키 범위·프로비저닝·계정 한도·온디맨드 사용자 상한을 구분. SDK 예외의 `ThrottlingReasons`와 대상 ARN으로 확인 |
| 느린 위치가 서비스인가 클라이언트인가? | `SuccessfulRequestLatency` | 성공한 서비스 내부 요청의 지연. 네트워크·클라이언트 처리·전체 재시도 시간을 포함하지 않음. 일반 테이블 요청은 `TableName, Operation`을 구분 |
| 서비스 오류인가? | `SystemErrors` | DynamoDB/Streams의 HTTP 500 관련. 모든 종류의 5xx라는 포괄 표현을 피함. 해당 Operation·테이블/스트림 차원 확인 |
| 클라이언트 오류가 늘었는가? | `UserErrors` | 계정·리전 집계. 테이블별 값이라고 표시하거나 임의의 `TableName, Operation`으로 조회하지 않음 |
| 조건부 쓰기·트랜잭션 충돌인가? | `ConditionalCheckFailedRequests`, `TransactionConflict` | 정상적인 동시성 제어에서도 발생할 수 있어 곧바로 서비스 장애로 단정하지 않음 |
| Query/Scan 결과 규모는? | `ReturnedItemCount` | 반환 개수이며 평가한 개수와 다름. FilterExpression으로 제거된 항목까지 나타내는 값이 아님 |
| 스트림 반환량은? | `ReturnedBytes`, `ReturnedRecordsCount` | **존재하는 공식 지표**이며 `GetRecords`용. `Operation, StreamLabel, TableName` 차원. 일반 Query/Scan 반환 바이트로 해석하지 않음 |
| GSI 생성 상태는? | `OnlineIndexPercentageProgress`, `OnlineIndexConsumedWriteCapacity`, `OnlineIndexThrottleEvents` | GSI 생성 중 지표와 평시 용량/스로틀 지표를 구분 |
| 글로벌 테이블 복제는? | `ReplicationLatency`, 조건에 따라 `PendingReplicationCount` | 글로벌 테이블 버전·기능별 적용 여부 확인. 모든 테이블에 데이터가 있어야 한다고 가정하지 않음 |
| 스트리밍 대상 복제가 지연되는가? | `AgeOfOldestUnreplicatedRecord` | 적용되는 복제/스트리밍 대상 및 차원 확인. 일반적인 모든 Streams 소비자의 backlog 지표로 사용하지 않음 |
| TTL 삭제는? | `TimeToLiveDeletedItemCount` | TTL 삭제 활동 추세. 개별 항목이 만료 즉시 삭제된다는 보장은 아님 |
| 어느 키가 쏠리는가? | Contributor Insights 규칙과 보고서 | 표준 지표의 단순 변환이 아님. 보고서 조회 및 키 정보 보호 필요 |

**원본 해상도와 수집 주기는 다르다.** AWS는 공식 목록의 주요 지표를 1분으로 집계하고, 그 외 DynamoDB 지표는 5분 집계라고 명시한다. exporter를 15초마다 읽어도 1초 원본이 만들어지지 않는다. 서비스 지연과 API 전송/수집 지연도 별개다. [[D2]](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html)

### 1.2 핫키와 요청 단위 증거

- Contributor Insights의 **throttled keys** 모드는 스로틀된 키를, **accessed and throttled keys** 모드는 접근량이 큰 키와 스로틀된 키를 보여준다. 모드·추가 비용을 확인하고 활성화한다. 키 값이 보고서에 드러날 수 있어 접근 권한과 마스킹 정책이 필요하다. [[D3]](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/contributorinsights_HowItWorks.html)
- `DescribeContributorInsights`는 상태와 규칙 이름을 알려줄 뿐 실제 Top-N 핫키를 반환하지 않는다. 실제 순위는 CloudWatch `GetInsightRuleReport` 경로가 필요하다. DynamoDB 생성 규칙은 유효 통계와 최대 기여자 수에 제약이 있다. [[D3]](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/contributorinsights_HowItWorks.html) [[D4]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetInsightRuleReport.html)
- 스로틀 예외에서 `ThrottlingReasons`와 resource ARN을 보존하면 Table/Index, Read/Write, 제한 원인을 구분할 수 있다. 실제 키나 요청 페이로드 전체를 무조건 로그에 남기지는 않는다. [[D5]](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/throttling-diagnosing-workflow.html)
- SDK/애플리케이션 계측으로 전체 요청 지연·재시도와 서비스 지연을 대조할 수 있다. 이 문서는 특정 APM 라이브러리의 언어별 지원이나 자동 수집 필드까지 검증한 것은 아니다.

## 2. 현재 DBOPS 구현: 무엇이 있고 무엇이 없는가

### 2.1 배포 코드가 사용하는 경로

현재 배포 코드의 DynamoDB 수집 경로는 **YACE v0.55.0 → Prometheus/Grafana**다. WORKSHOP `deploy-all.sh`의 DynamoDB discovery job, PRODUCTION `deploy.sh`의 `DDB_METRICS`와 job 생성 분기에서 확인했다. job의 `period: 60`, `length: 300`은 조회 집계/범위이며 원본 서비스의 실제 발행 해상도나 전체 end-to-end 지연을 보장하지 않는다.

- WORKSHOP: 테이블 감지 시 DynamoDB job을 추가하며 용량·총 스로틀·요청 지연·오류·조건부 실패·충돌·ReturnedItemCount 등을 구성한다. Operation 차원 job도 있다.
- PRODUCTION: `essential` 모드에서는 Operation job을 제외한다. `full`/`exclusive`는 ReturnedRecordsCount·일부 계정/GSI·복제 지표까지 더 선언한다. **TimeToLiveDeletedItemCount(TTL)는 두 모드와 WORKSHOP 현재 job 모두에 선언되어 있지 않다.** 다만 공통 TableName 차원 요구와 각 지표의 발행 차원이 맞는지 별도 검증이 필요하며, 선언만으로 정상 수신이 입증되지는 않는다.
- WORKSHOP `dynamodb/discovery-dynamodb-patch.sh`는 파일 첫머리에 **OBSOLETE/참고용, 현재는 YACE**라고 명시한다. `dynamodb/dynamodb-cloudwatch-receiver.yaml`은 현행 배포 증거로 사용하지 않는다.
- ADOT/OTel CloudWatch receiver를 대안으로 채택하려면 실제 사용 버전에 포함되는지, 해당 버전의 설정 schema·출력 이름·권한을 검증해야 한다. 현재 upstream은 `metrics.queries`/`metrics.discovery` 구조를 문서화하며 과거 참고 YAML의 `metrics.named`와 다르다. 현재 ADOT가 그 upstream 기능을 모두 포함한다고 추정하지 않는다. [[D6]](https://raw.githubusercontent.com/open-telemetry/opentelemetry-collector-contrib/main/receiver/awscloudwatchreceiver/README.md)

운영 확인은 YACE 기동 성공만으로 끝내지 않는다. 실제 원시 시계열의 label·단위·신선도를 recording rule 입력과 대조하고, 무데이터·권한오류·진짜 0을 분리해야 한다. 외부 제품의 `aws.dynamodb.*`와 우리 `aws_dynamodb_*`는 이름만 치환하면 동등한 값이라는 뜻이 아니다.

### 2.2 진단 API와 잔여 정확성 문제

확인 범위: 양 저장소 `ai-agent/tools/dynamodb_diagnostic_tools.py`와 배포 코드(PRODUCTION `deploy.sh`, WORKSHOP `deploy-all.sh`). `dynamodb/amp-recording-rules-dynamodb.yaml`, `dynamodb/grafana-dashboard-dynamodb.json`, obsolete patch/receiver 파일은 **WORKSHOP 경로**다. PRODUCTION의 별도 대시보드/템플릿과 같은 파일로 간주하지 않는다.

| 현재 코드 근거 | 실제 범위 | 문서상 판단 및 개선 과제 |
|---|---|---|
| `list_dynamodb_tables()` | ListTables 페이지 순회 후 최대 50개에 DescribeTable, 테이블 item_count/size/billing mode 등을 반환 | 메타데이터 조회는 이미 존재. 모든 테이블·GSI에 대한 지속 시계열은 별도 확인/구현 필요 |
| `get_dynamodb_table_metrics()` | 300초 period의 최신 datapoint를 조회. 일부 Operation 지표는 여러 작업을 순회 | 전체 lookback 합계가 아님. Average의 Operation 간 max는 최악 작업 평균이며 전 요청 평균이나 p99가 아님 |
| `get_dynamodb_gsi_metrics()` | GSI 용량·스로틀 등의 온디맨드 조회 | GSI 데이터가 대시보드에 지속 적재되는 것과 별개 |
| `get_dynamodb_contributor_insights()` | `describe_contributor_insights`의 status, rule_list만 반환 | “핫키 자동 식별 완료” 아님. 실제 report 수집·순위·근거 보존은 공백 |
| `UserErrors` 조회에 Operation scope 적용 | 코드가 TableName+Operation 조합을 사용 | 공식 계정·리전 지표 계약과 다름. 무데이터 가능성을 우선 교정해야 함 |
| `ReturnedBytes`를 일반 Operation 목록으로 조회 | 목록에 GetItem/PutItem/Query/Scan 등만 포함 | Streams GetRecords와 StreamLabel 계약에 맞춰 분리할 필요 |
| 총 스로틀 상태 판정 | API 예외는 UNKNOWN 처리하지만 datapoint 부재는 결과 사전에 없을 수 있음 | 빈 결과가 후속 `.get(..., 0)`에서 정상 0으로 읽히는 경로가 남음. NO_DATA와 OK 분리 필요 |
| Grafana `Consumed RCU/WCU` panel | period Sum과 초당 프로비저닝 값을 같은 패널에 사용 | raw Sum을 period로 나누고 축 단위를 통일해야 비교 가능 |
| Grafana 지연 panel | 제목은 Average/P50/P99이나 targets에 p99가 두 번 들어 있음 | p50이 실제 수집되는지 확인 후 제목·시계열을 일치시켜야 함 |
| recording rule의 ReturnedBytes 삭제 주석 | “DynamoDB CloudWatch에 존재하지 않음”이라고 적음 | 공식 지표는 존재. 삭제 여부보다 Streams 적용 범위 설명을 정정할 필요 |

**위 항목은 이번 정적 검토에서 확인한 수정 대상이며, 코드 수정 완료를 의미하지 않는다.** 실운영 AWS 호출 없이 발견을 문서화했다. 문서의 “수집 가능”과 “현재 배포에서 정상 수신 검증 완료”를 구분한다.

## 3. Datadog·New Relic 대비 격차

### 3.1 수집 방식과 기능 비교

| 영역 | DBOPS 현행 확인 | Datadog 공식 확인 | New Relic 공식 확인 | 판단 |
|---|---|---|---|---|
| 서비스 메트릭 | YACE에 명시한 부분집합 | AWS integration의 DynamoDB 지표 목록 | DynamoDB integration 목록; 현재 Metric Streams 우선 권고 | 모두 AWS 원천 지표 기반이지만 선택 목록·차원·통계·전달주기가 달라 동등성 실측 필요 |
| 메타데이터 | 온디맨드 DescribeTable, 최대 50개 | 테이블·GSI item_count/size 지표 및 태그 | 문서에 서비스/메타데이터 설명, 상세 필드의 동등성은 이번 검증에서 미확인 | 우리에 지속 적재·GSI 세분화·대상수 확장이 필요 |
| 원인별 스로틀 | 배포 job은 총 스로틀 중심 | read/write key-range throttle 지표 명시 | 읽은 개별 integration 목록에는 원인별 전부가 명시되지 않음; Metric Streams는 별도 검증 | 표준 AWS 원인별 지표를 먼저 추가할 가치가 큼 |
| 핫키 보고서 | 상태·규칙 목록까지만 구현 | 이 DynamoDB integration 문서에서 Top-N 보고서 자동 수집은 미확인 | 동일하게 미확인 | 제품 전체에 없다고 단정하지 않음. 우리 report 기능은 명확한 미완성 |
| 로그 | DynamoDB 전용 CloudTrail 수집·연계가 이 경로에서 미확인 | CloudTrail→S3→Forwarder→Logs 경로 명시 | 이 integration 페이지에서 같은 경로는 미확인 | Datadog 대비 제품 통합 기능의 차이. CloudTrail 데이터 이벤트는 별도 선택/비용 확인 |
| 요청과 서비스 상관분석 | 앱 계측 별도 과제 | 별도 APM 계측과 이 integration을 구분해야 함 | 별도 APM 계측과 구분해야 함 | 전용 SQL DBM 기능과 DynamoDB AWS integration을 혼동하지 않음 |
| 원본 해상도·수집주기 | 설정 period와 실제 수신 지연 별도 | 해당 DynamoDB 문서만으로 polling 주기 확정하지 않음 | legacy integration 기본 polling 5분, AWS 원본 1분/5분; Metric Streams는 별도 경로 | “둘 다 1분” 또는 “항상 5분” 일괄 표현 금지 |

Datadog 근거는 공식 DynamoDB integration의 metric/permission/log 목록이다. 사람이 보는 페이지는 `https://docs.datadoghq.com/integrations/amazon_dynamodb/`, 검증에 읽은 본문은 아래 Markdown URL이다. New Relic은 현재 문서가 개별 polling integration보다 CloudWatch Metric Streams를 권고함을 반영했다. [[D1]](https://docs.datadoghq.com/integrations/amazon-dynamodb.md) [[D7]](https://docs.newrelic.com/docs/infrastructure/amazon-integrations/aws-integrations-list/aws-dynamodb-monitoring-integration/)

### 3.2 오픈소스 체크 조사에서 알 수 있는 한계

앞선 `integrations-core` 조사에서 확인한 `dynamo`는 NVIDIA Dynamo 추론 프레임워크용이며 AWS DynamoDB가 아니었다. 그러나 전용 DB 접속형 Agent 체크를 그 저장소에서 발견하지 못했다는 사실만으로 **AWS 통합·백엔드 수집·로그·APM 기능이 없다**고 결론 내릴 수 없다. New Relic도 조직 저장소 이름 검색만으로 수집기가 없음을 증명할 수 없다. 공개 코드 비교는 공개된 모듈에 한정하고, DynamoDB 기능 비교의 주 근거는 양사 공식 AWS integration 문서로 삼는다.

## 4. 권장 극복 순서와 합격 기준

**우선 새 제품 기능을 늘리기보다 현재 수집의 차원·단위·무데이터 처리를 먼저 정확하게 만든다.** 다음은 구현 제안이며 이번 작업에서 배포하지 않았다.

| 순위 | 개선 내용 | 수용 기준 |
|---|---|---|
| P0 | UserErrors/ReturnedBytes 차원 계약, 무데이터 처리, obsolete ADOT 문서 구분 | 계정·테이블·GSI·Operation·Streams fixture별 기대값 검증. AccessDenied/빈 배열을 OK로 표시하지 않음 |
| P0 | 원시 시계열→recording rule→Grafana 연결 확인 | 모든 panel의 실제 source series 존재, 단위 및 labels 일치, essential/full/exclusive 차이를 문서와 UI에 표시 |
| P1 | 원인별 throttle, TTL, 글로벌 테이블/GSI 필요한 지표 추가 | 적용 가능한 리소스에서만 수집. 원인별 스로틀이 SDK ThrottlingReasons와 일치하는 재현 시험 |
| P1 | Contributor Insights 실제 Top-N 보고서 수집 | status 조회와 report 조회 분리, 제한된 키/기간, 권한·비용 승인, 민감한 키 보호 |
| P1 | DescribeTable 메타데이터 캐시·지속 적재 | 테이블/GSI 분리, 50개 제한에 대한 누락 표시/페이지 정책, 관측시간과 원본 갱신주기 표시 |
| P2 | SDK 지연·재시도·throttle 사유 및 감사 로그 연결 | 실제 앱 요청에서 서비스 지연과 전체 지연을 구별, 비밀·키 값 마스킹, 비용 상한 |

`DescribeTable`의 ItemCount/TableSizeBytes 및 GSI 통계는 약 6시간 단위로 갱신되는 근사치다. 수집기를 매초 실행해도 실시간 카운터가 되지 않으므로 느린 주기의 메타데이터 캐시가 적절하다. [[D8]](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TableDescription.html)

CloudWatch API 비용은 대상 리소스 수뿐 아니라 metric·통계·차원 조합·조회주기·pagination·재시도에 따라 달라진다. 기존 YAML 주석의 월 비용 예시는 여기서 검증된 견적으로 재사용하지 않는다. YACE 버전·운영 모드·수집 신선도를 고정한 뒤 CloudWatch/API 사용량을 측정한다. 장기 보존도 Prometheus/AMP를 추가했다고 자동으로 CloudWatch보다 길어지는 것이 아니며, 실제 retention 설정과 필요한 원본 해상도를 확인한다.

## 결론

DynamoDB의 내부 SQL 진단은 제공되지 않지만 관측 보강은 가능하다. 현재 DBOPS는 YACE 서비스 메트릭과 일부 온디맨드 API 진단을 갖추었으며, Datadog 대비 메타데이터 시계열·로그 통합 등에서 차이가 있다. 최우선은 정확한 차원과 무데이터 처리, 그다음은 원인별 스로틀과 실제 핫키 보고서다. 공개 수집기 부재를 제품 동등성의 근거로 사용하지 않는다.

## 검증 범위

- 기존 공식 AWS/Datadog/New Relic 조사 근거를 보존하고, 최종 로컬 배포 스크립트·진단 도구·WORKSHOP 규칙/대시보드를 다시 대조했다. 이번 재검토가 외부 공식 문서 전체를 새로 조회했다는 뜻은 아니다.
- AWS 계정 호출, 배포, 실제 핫키/스로틀 재현, 과금·성능 측정은 하지 않았다.
- Workshop의 독립 시연용 부하 생성과 Production 운영 배포는 분리한다. Production에는 샘플 DB·부하 생성기를 배포 구성 자체에서 제외하는 원칙을 유지한다.


## 상용 비교표·출처와 함께 읽기

CloudWatch Database Insights, Datadog, New Relic, Grafana Cloud의 수집 항목과 제품 기능 비교는 `db-monitoring-platform-comparison_ko.md`를 따른다. 공개 수집기 GitHub 파일·고정 버전·실제 열람 URL은 `db-monitoring-collector-sources_ko.md`에 수록했다. 동일 기능은 AWS와 Exporter 양쪽에 표시하고, 실제 수집 경로는 의미·단위·차원이 동등할 때 직접 DB 접속형 Exporter를 우선한다. YACE는 CloudWatch API 기반이므로 이 방식만으로 호출 비용이 줄지 않는다.
