# DB 메트릭 수집 계약 도구

## 현재 상태
이 도구는 기존 DB 수집 job을 현재 Prometheus에 연결할 수 있도록 준비하는 독립 CLI와 오프라인 검사기입니다. 저장소에 포함되었지만 플랫폼 설치·배포 설정을 바꾸지 않으며, 어떤 배포 스크립트도 이 도구를 자동 호출하지 않습니다. 피어의 Prometheus 구성에 실제 반영하는 단계와 실수집 검증은 남아 있습니다.

- `scripts/db_metrics_contract.py`: 렌더된 DB scrape job 추출, cluster 라벨 연결, 저장된 API 응답 검사.
- `scripts/tests/test_db_metrics_contract.py`와 `scripts/tests/fixtures/`: 네트워크·외부 명령·DB 없이 실행하는 시험. fixtures는 실제 소스에서 추출하고 합성 식별자로 치환한 자료입니다.
- `scripts/examples/db-metrics/`: 합성 예시입니다. 운영 DB 목록·실환경 연결 증거가 아닙니다. 포함된 30s/25s를 운영 기본값으로 복사하지 마십시오.
- 시험·소스 대조 원시 근거는 저장소에 넣지 않았습니다. 옛 시험 결과와 현재 결과를 합산하지 않습니다.

## 피어가 연결할 부분

1. **현재 실행 중인 Prometheus의 유효 설정**에서 DB 수집 job을 가져옵니다. 전체 `scrape_configs`+`global`, raw job 배열, 또는 문자열 `extraScrapeConfigs`를 입력으로 받을 수 있습니다. ConfigMap/ADOT receivers 전체 문서는 지원하지 않습니다.
2. 실제 EKS 클러스터 식별자를 `--cluster`로 전달합니다. 분석 측에서 사용하는 cluster 필터와 정확히 같은 값이어야 합니다. `external_labels`만 설정하면 로컬 Prometheus 조회에는 적용되지 않으므로 target relabel에 기록합니다.
3. 생성한 DB job은 **같은 이름의 기존 DB job을 대체**합니다. 기존 job 뒤에 추가하거나 전체 scrape 설정을 이 결과로 덮어쓰면 안 됩니다. DynamoDB/CloudWatch·Kubernetes·Prometheus 자체 수집 job은 이 도구 출력에 없으며 피어 설정에 보존해야 합니다.
4. 피어의 차트가 사용하는 추가 scrape 설정 경로에 연결하고, 같은 exporter endpoint를 범용 pod job/ServiceMonitor/다른 Prometheus가 중복 수집하지 않는지 확인합니다. 이 도구는 차트 종류나 설치 방식을 정하지 않습니다.
5. 기존 recording rules와 HA canonical/alias rules를 동일한 데이터 소스에서 평가해야 대시보드의 파생 지표가 유지됩니다. 이 도구는 규칙이나 Grafana를 설치하지 않습니다. `pod` 라벨을 없애거나 복제본 값을 단순 합산하지 않습니다.

## 보존하는 수집 계약

- 실제 라벨명은 `db_engine`, `db_instance`, `instance`, `pod`, `namespace`입니다. `engine`이나 `db_identifier`로 이름을 바꾸지 않습니다. `account_id`, `region`, Redis의 `cache_cluster`/`cache_shard` 등 기존 추가 라벨도 보존합니다.
- Pod별 discovery와 준비 상태/포트/managed-by 필터를 보존합니다. Service VIP로 바꾸지 않습니다.
- DB job에 지정된 scrape interval/timeout을 유지합니다. 없으면 **원래 global의 유효값**을 명시적으로 고정합니다. 원값을 모르면 중단합니다. 기존 15s/10s와 별도 30s/25s 등 경로별 차이를 임의 통일하지 않습니다.
- `honor_labels`가 없으면 그대로 두며(기본 false), true 입력은 거부합니다. cluster 값 충돌이나 동적 변환은 덮어쓰지 않습니다. 같은 정적 cluster 값은 보존하므로 재실행이 가능합니다.
- YAML은 구조적으로 재직렬화되므로 주석/공백의 바이트 동일성을 보장하지 않습니다. 기존 job 필드값·순서가 있는 목록은 보존하며, cluster 라벨과 누락된 주기의 명시화만 추가합니다.
- 기존 metric keep/drop 필터를 유지합니다. 따라서 필터가 custom 지표를 이미 제외한다면 이 도구가 복원해 주지는 않습니다. 기존 ADOT의 `pg_.*` 등 단순 필터가 전체 custom 지표까지 보존한다고 가정하지 마십시오.
- SQL/Lua, collector tier, 10s/60s/3600s 캐시·최소 실행 간격, 고부하 opt-in 기본값을 바꾸지 않습니다. scrape 주기와 DB 쿼리 실행 주기는 다른 설정입니다.

## 실행 예시 (오프라인 합성 자료만)
Python 3와 PyYAML(`PyYAML==6.0.3`으로 확인)이 필요합니다. 이번 작업에서 시스템 설치는 하지 않았습니다.

```bash
python3 -B scripts/db_metrics_contract.py render scripts/examples/db-metrics/workshop-synthetic-input.yaml --cluster fixture-cluster
python3 -B scripts/db_metrics_contract.py verify-snapshot scripts/examples/db-metrics/synthetic-snapshot.json --historical
python3 -B scripts/tests/test_db_metrics_contract.py
```

첫 명령은 DB job YAML을 표준출력, 범위/제외 목록을 표준오류로 출력할 뿐 파일·플랫폼을 바꾸지 않습니다. 실제 입력이 raw job 배열이면 원래 global 값을 `--inherited-interval`, `--inherited-timeout`으로 반드시 전달합니다. 예시 수치를 실제 값으로 추정하지 마십시오. 출력 저장/기존 설정 대체는 피어가 수행합니다.

## 실제 도착 확인용 JSON 계약
`scripts/examples/db-metrics/synthetic-snapshot.json`은 형식 예시입니다. 실제 검증에서는 운영자가 별도로 수집한 JSON으로 교체해야 합니다. 도구에는 HTTP/AWS/DB 요청 기능이 없습니다.

- `cluster`, `evaluated_at`(Unix 초), `max_age_seconds`를 지정합니다. 신선도 한도는 실제 scrape/cache 정책과 운영 허용 지연을 바탕으로 정합니다.
- `targets`: Prometheus `/api/v1/targets`의 성공 JSON입니다. 검사할 Prometheus의 **전체 activeTargets**를 넣어 중복 endpoint도 확인합니다.
- `expected`: 실제 DB 등록 목록 기준으로 DB×job마다 `labels`, `min_healthy_replicas`, `max_replicas`, `metrics`를 적습니다. 타깃 출력에서 보이는 DB만 역으로 등록하면 누락 DB를 검출할 수 없습니다.
- 필수 labels는 `job`, `cluster`, `namespace`, `db_instance`, `db_engine`입니다. 여러 계정/리전이 섞이면 `account_id`/`region`도 지정하십시오. 실제 샘플의 `instance`는 db_instance, `pod`는 복제본으로 구분합니다.
- `max_replicas`는 의도된 exporter 복제본 상한입니다. 정상적인 rolling update의 일시적 초과도 오류로 표시하므로 안정된 배포 시점에 검사합니다. 이것은 잘못된 DB 식별자 공유를 찾는 보조 기준이며 실제 DB 엔드포인트의 진위를 증명하지 않습니다.
- `metrics`에는 기본 지표와 **현재 활성화한 custom 지표의 원시 이름**을 넣습니다. 옵션 OFF/등급상 미수집 지표를 필수로 넣지 않습니다. 잠금 대기처럼 사건이 없으면 시계열이 없을 수 있는 지표는 재현 조건을 충족한 표본으로 별도 검사합니다. 어떤 지표가 하나 도착했다고 전체 SQL/collector 성공으로 보지 않습니다.
- `queries` 키는 라벨 키를 정렬해 만든 원시 selector 문자열입니다. 예시와 동일한 형식으로 `metric{label="value",...}`를 사용합니다. 각 항목에 `response`, `timestamp_query="timestamp("+selector+")"`, `timestamp_response`를 담습니다. 두 instant query는 같은 명시적 `time=evaluated_at`으로 실행한 JSON이어야 합니다. 실제 표본 시각은 timestamp() 응답값으로 확인하며 instant 결과의 평가시각과 구분합니다.
- 기본 검사는 실행 컴퓨터의 현재 시각과 스냅샷 나이를 비교합니다. 컴퓨터 시계가 정확해야 합니다. 오래된/미래 표본은 실패합니다. `--historical`은 과거 자료의 내부 일관성 재검토 전용이며 현재 상태 확인에 쓰면 안 됩니다.
- 반환코드: 0=제공된 선언·표본 범위 통과, 1=누락/중복/신선도 등 불일치, 2=입력·계약 오류. 결과의 `live_collection_verified`는 항상 false입니다. 입력 JSON의 출처/진위와 전수성은 인증하지 못합니다.

## 지원범위와 남은 부분
직접 DB job(MySQL/PostgreSQL/SQL Server/Redis·Valkey/Oracle와 지원 custom/manual job 이름)에 한정됩니다. 저장소 소스 추출 시험에서 Production 10개 job에는 조건부 Oracle도 포함했으며 실설치 개수가 아닙니다. Workshop 기본 소스는 6개입니다. 수동 등록 job은 이름만으로 배선 완성을 보장하지 않고 필수 라벨·Pod discovery 계약도 만족해야 합니다.

알 수 없는 job은 제외 목록에 표시합니다. 알려진 DB job이 한 개도 없으면 실패합니다. 따라서 excluded_jobs를 확인해 새 DB job을 빠뜨리지 않았는지 검토해야 합니다. 광역 labelmap/labeldrop/labelkeep은 식별자 보존을 일반적으로 입증하지 못하므로 이 버전에서는 거부합니다. 전체 Prometheus 문법 검사 대용이 아니며 피어 플랫폼의 설정 검사도 필요합니다.

DynamoDB/CloudWatch 이관, 플랫폼 선택·설치·인증·네트워크·스토리지·IAM, 자동 분석/관리 UI의 백엔드 전환은 이번 구현 범위가 아닙니다. 실제 수집 완료 판정은 피어 적용 후 DB별 target·원시/custom 표본·중복 수집·HA 규칙의 실데이터 확인까지 마쳐야 합니다.
