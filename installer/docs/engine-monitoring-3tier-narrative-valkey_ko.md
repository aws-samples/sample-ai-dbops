# Valkey/Redis 모니터링 3단계 강화 서사: AWS 기본 → +Exporter → +커스텀

> **대상**: Amazon ElastiCache for Valkey/Redis (및 EC2/온프레미스 자체구축 Valkey/Redis)
> **작성일**: 2026-09-27 · **현행화**: 2026-10-15 KST · **최종 코드 기준**: PRODUCTION `04e1021` / WORKSHOP `edca4dd`
> **관점**: 관측 수단을 누적적으로 쌓아 올릴 때, 각 단계가 **앞 단계에서 못하던 어느 영역을 새로 강화하는가**를 서술한다.
> **원칙**: 표준 Valkey/Redis 명령·공식 도구(CloudWatch, oliver006/redis_exporter)만 언급한다.

---

## 2026-10-15 판독 기준과 수집 원칙

이 문서는 **수집 가능한 원천**, **현재 저장소에 정의된 쿼리**, **운영 환경에서 실제 수신한 데이터**를 구분한다. 이번 검증은 공식 문서·공개 코드·로컬 YAML의 정적 대조이며 실제 배포·DB 실행·부하/비용 측정을 하지 않았다. 뒤의 관측 목록에는 온디맨드 진단 가능 항목도 포함되므로, 모든 항목이 현재 숫자 메트릭으로 상시 저장된다는 뜻은 아니다.

- **기능표는 중복 지원을 모두 표시한다.** 실제 수집에서는 의미·단위·차원·집계·측정범위가 동등한 지표를 **E0 → E+ → CloudWatch Database Insights Advanced → Custom 순서로 선택**해 CloudWatch API 호출을 줄인다. API 호출/비용 감소는 목표이며 실측 성과가 아니다. 이 순서는 동등한 값에만 적용하며 Valkey에는 SQL Database Insights 대신 ElastiCache 서비스 메트릭을 구분해 적용한다. YACE는 CloudWatch API를 호출하므로 같은 절감 논리를 적용하지 않는다. AWS 호스트·서비스 고유 지표는 별도 유지한다.
- CloudWatch 서비스 메트릭, Enhanced Monitoring, Database Insights Standard/Advanced는 소스·활성화·요금이 다른 계층이다. 통합 화면이 있다는 이유로 모두 무료 또는 자동 활성이라고 하지 않는다. 일반 DB exporter와 RDS 호스트 OS 관측도 구분한다.
- **숫자 집계 / 온디맨드 전문 / 전문의 지속 저장·검색 UI**는 서로 다른 기능이다. 명령 원문·클라이언트 IP·키 이름을 현재 Lua의 Prometheus label로 저장하지 않는다. 수집하지 않은 과거 사건은 복원할 수 없다.
- 표의 기본/옵션은 collector 버전과 실제 실행 플래그에 따라 다르다. SQL 그룹 키와 최종 `/metrics` 이름도 다를 수 있다. 주기는 예시이며 scrape·캐시·DB 쿼리 실행 간격을 각각 확인한다.
- 이후의 '보강'은 앞 단계나 상용 제품에 기능이 없다는 뜻이 아니다. 상세 상용 비교와 근거는 `db-monitoring-platform-comparison_ko.md`, `db-monitoring-collector-sources_ko.md`를 따른다.

### AWS 기능 범위 확인

Valkey/Redis는 SQL Database Insights Advanced 비교 대상이 아니다. ElastiCache CloudWatch 메트릭·허용된 로그 전달·엔진 명령과 Datadog Redis/ElastiCache integration을 비교한다. 명령 전문을 읽을 수 있는 것과 상시 보존하는 기능은 다르며 관리형 서비스·버전·ACL별 명령 지원을 확인한다.

근거: [[AWS]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html)


## 들어가며: 왜 "3단계 누적"인가

Valkey/Redis는 인메모리 KV 저장소이며, 주요 엔진 카운터를 `INFO` 명령으로 제공한다. 명령 실행과 I/O·백그라운드 작업의 스레드 구조는 엔진 버전과 설정에 따라 다르므로 전체 서버를 단일 스레드로 간주하지 않는다. 이 특성 때문에 관측 수단은 다음 3단계로 누적된다.

| 단계 | 수단 | 데이터 원천 | 접속 필요 | 주기 조정 |
|------|------|-----------|:---------:|:---------:|
| **1단계** | AWS 기본 (ElastiCache CloudWatch) | host-level 계측 + `INFO` 파생 엔진 메트릭 + ElastiCache 고유 네트워크/트래픽 | 불필요(관리형) | 미지원 AWS 관리(60초 고정) |
| **2단계** | +기본 Prometheus Exporter (redis_exporter, oliver006) | 주로 `INFO`를 파싱해 대부분의 필드를 Prometheus로 export | 필요 | 지원 scrape_interval 분리로 제어 |
| **3단계** | +커스텀 숫자 집계 / 별도 수동 진단 | 상시 Lua: INFO·제한된 SLOWLOG GET·MEMORY STATS·CLUSTER INFO/NODES. LATENCY·CLIENT LIST·COMMANDLOG·ACL LOG·SCAN은 별도 옵션/수동 | 필요 | Lua 전체는 exporter 매 scrape 실행, tier YAML은 명령별 스케줄러가 아님 |

> **주의: 핵심 전제: ElastiCache는 CloudWatch Database Insights(Performance Insights)를 지원하지 않는다.** RDS/Aurora와 달리 DB Load(AAS)·Top SQL·Wait Event 같은 세션 프로파일링 계층이 **존재하지 않는다**. ElastiCache는 **CloudWatch 서비스 메트릭(호스트 + 엔진)**과 지원 환경에서 별도 활성화하는 로그 전달 등을 제공한다. SQL Database Insights는 아니다.
>
> 또한 **1단계의 여러 엔진 메트릭과 2단계는 `INFO`를 공통 원천으로 사용한다. 중복 비율은 실측하지 않았다.** AWS 공식 문서는 *"ReplicationLag, EngineCPUUtilization, SuccessfulWriteRequestLatency, SuccessfulReadRequestLatency를 제외한 나머지 메트릭은 `info` 명령에서 파생된다"* 고 밝힌다. 따라서 각 단계의 "강화"는 겹침이 아니라 **그 단계만의 고유 영역**으로 서술한다.

---

## 1단계: AWS 기본 모니터링으로 가능한 것

**수단**: `AWS/ElastiCache` 네임스페이스의 CloudWatch 표준 메트릭. 수집 주기 60초, 캐시 노드별. 사용자 에이전트 설치는 불필요하다. 서비스 기본 메트릭 게시와 외부 API 조회·경보·추가 로그의 요금은 구분하며, 전체 모니터링 비용이 0이라는 뜻은 아니다.

### 1.1 감지·진단 가능한 상황 (상세)

CloudWatch는 (a) 호스트 레벨 계측(OS 수준), (b) `INFO` 파생 엔진 메트릭, (c) **ElastiCache 고유** 네트워크 allowance·트래픽·내구성·인증 메트릭의 세 부류를 제공한다.

- **메모리 압박·축출**: `BytesUsedForCache`(used_memory)와 `DatabaseMemoryUsagePercentage`(used_memory/maxmemory)로 maxmemory 임박을 감지하고, `Evictions`(evicted_keys) 급증으로 축출 정책 발동 → 데이터 손실 신호를 잡는다. `MemoryFragmentationRatio`·`AllocatorFragmentationRatio`로 단편화를, `FreeableMemory`·`SwapUsage`로 OS 관점 메모리 압박(스왑 발생 = 성능 급락)을 본다.
- **CPU / 엔진 병목**: `CPUUtilization`(호스트 전체, 2vCPU 이하 노드에서 핵심)과 **`EngineCPUUtilization`(엔진 단일 스레드 CPU, 4vCPU+ 노드에서 병목 판단의 핵심)**을 분리 관측한다. 주 실행 경로와 I/O·백그라운드 작업의 CPU를 구분하고 지연·처리량과 교차 확인한다. `CPUCreditBalance`로 버스트 인스턴스 크레딧 소진도 본다.
- **캐시 효율**: `CacheHitRate`, `CacheHits`/`CacheMisses`(keyspace_hits/misses)로 히트율 저하(0.8 미만 경보)를 감지한다.
- **연결**: `CurrConnections`(현재 연결), `NewConnections`(신규 연결률/커넥션 스톰), `BlockedConnections`(BLPOP 등 대기), `RejectedConnections`(maxclients 초과 거부)로 커넥션 포화·풀 누수를 본다.
- **복제**: `ReplicationLag`(밀리초 정밀, INFO 비파생 직접 계측), `ReplicationBytes`, `IsMaster`로 replica 지연·페일오버를 감지한다.
- **처리량·요청 지연**: `ProcessedCommands`, `ErrorCount`, 그리고 INFO 비파생 직접 계측인 **`SuccessfulReadRequestLatency`/`SuccessfulWriteRequestLatency`(p0~p100 백분위)**로 요청 레벨 지연 분포를 본다.
- **네트워크 처리량·한도 (ElastiCache 고유)**: `NetworkBytesIn/Out`, `NetworkPacketsIn/Out`에 더해 **`NetworkBandwidthIn/OutAllowanceExceeded`, `NetworkPacketsPerSecondAllowanceExceeded`, `NetworkConntrackAllowanceExceeded`, `NetworkBaselineUsage*`** 로 버스트 크레딧 소진 → 패킷 드롭·연결추적 상한 도달을 감지한다. 이 계열은 CloudWatch만의 고유 영역이다.
- **관리형·인프라 상태 (ElastiCache 고유)**: `TrafficManagementActive`(노드 언더스케일 신호), `SaveInProgress`(RDB 스냅샷 중), `MajorPageFaults`, `DurabilityLag`/`DurabilityBufferExceededErrorCount`(Multi-AZ 내구성), Data Tiering 디스크 I/O(`BytesRead/WrittenToDisk`).
- **보안·권한 (ElastiCache 고유)**: `AuthenticationFailures`, `Command/Key/Channel/DatabaseAuthorizationFailures`, `IamAuthentication*`로 비인가 접근·ACL 위반의 **집계 카운트**를 감지한다.
- **명령 카테고리 요약**: `GetTypeCmds`, `SetTypeCmds`, `HashBasedCmds` 등 유형별 호출 수/지연을 **카테고리 요약** 수준으로 제공한다(개별 명령 아님).

### 1.2 표: 모니터링 범주 → 감지 가능 상황 → 사용 지표

| 모니터링 범주 | 감지 가능 상황 | 사용 지표 (CloudWatch 메트릭명) |
|--------------|--------------|--------------------------------|
| 메모리 사용률 | maxmemory 임박, 데이터 손실 위험 | `DatabaseMemoryUsagePercentage`, `BytesUsedForCache`, `FreeableMemory` |
| 축출/만료 | 축출 정책 발동, TTL 회수 | `Evictions`, `Reclaimed` |
| 메모리 단편화·스왑 | 단편화 악화, 스왑 발생 | `MemoryFragmentationRatio`, `AllocatorFragmentationRatio`, `SwapUsage` |
| CPU (호스트) | 노드 전체 CPU 포화 | `CPUUtilization`, `CPUCreditBalance/Usage` |
| CPU (엔진) | 단일 스레드 처리 한계 | **`EngineCPUUtilization`** |
| 캐시 효율 | 히트율 저하 | `CacheHitRate`, `CacheHits`, `CacheMisses` |
| 연결 수 | 커넥션 포화, 풀 누수, 거부 | `CurrConnections`, `NewConnections`, `BlockedConnections`, `RejectedConnections` |
| 복제 지연 | replica 뒤처짐, 페일오버 | `ReplicationLag`, `ReplicationBytes`, `IsMaster` |
| 요청 지연 | 읽기/쓰기 요청 백분위 지연 | `SuccessfulReadRequestLatency`, `SuccessfulWriteRequestLatency` |
| 네트워크 처리량 | 대역폭 처리량 | `NetworkBytesIn/Out`, `NetworkPacketsIn/Out` |
| 네트워크 한도 (고유) | 대역폭·PPS·연결추적 상한 도달, 패킷 드롭 | `NetworkBandwidthIn/OutAllowanceExceeded`, `NetworkPacketsPerSecondAllowanceExceeded`, `NetworkConntrackAllowanceExceeded` |
| 관리형 상태 (고유) | 언더스케일, 스냅샷 중, 내구성 지연 | `TrafficManagementActive`, `SaveInProgress`, `DurabilityLag` |
| 보안 (고유) | 비인가·ACL 위반 (집계) | `AuthenticationFailures`, `*AuthorizationFailures` |
| 명령 유형 (요약) | 유형별 부하·지연 | `GetTypeCmds`, `SetTypeCmds`, `*BasedCmds`(+`*Latency`) |

### 1.3 1단계의 한계

- **Database Insights 미지원** → DB Load(AAS)/Top SQL/Wait Event 같은 세션·명령 프로파일링 계층 자체가 없다.
- **서비스 숫자 메트릭은 개별 명령 전문이 아니다**. 지원 환경의 slow log delivery는 별도 로그 설정·저장·권한·비용 경로로 다룬다.
- **서비스 메트릭만으로 LATENCY 원인 태그·CLIENT LIST·MEMORY DOCTOR·per-key 메모리·슬롯-노드 매핑 상세를 얻지 못한다**. SLOWLOG 로그 전달과 메트릭은 구분한다.
- **수집 주기 60초 고정**: AWS 관리 영역이라 조정 불가. 초 단위 급변 이벤트 해상도 부족.
- 보안 메트릭은 **집계 카운트만**: 어떤 사용자/명령/키가 위반했는지 상세 없음.

---

## 2단계: +기본 Prometheus Exporter(redis_exporter, oliver006) 추가 시 강화되는 영역

**수단**: oliver006/redis_exporter. Valkey 7.x/8.x/9.x + Redis 호환. 기본 포트 9121(`/metrics`). Redis `INFO` 명령을 파싱해 대부분의 필드를 Prometheus 포맷으로 노출한다("Most items from the INFO command are exported").

### 2.1 redis_exporter가 INFO로 수집하는 것: CloudWatch보다 세밀한 지점

일부 INFO 계열 지표가 겹치지만 중복률을 실측하지 않았으며, CloudWatch가 **요약하거나 아예 노출하지 않던** 다음 INFO 필드를 세밀하게 강화한다.

- **per-command 세분화 (핵심 강화)**: CloudWatch는 `GetTypeCmds` 같은 **카테고리 요약**만 준다. redis_exporter는 `INFO commandstats`를 파싱해 **개별 명령(cmd 라벨)** 단위로 `redis_commands_total{cmd}`, `redis_commands_duration_seconds_total{cmd}`, `redis_commands_failed_calls_total{cmd}`, `redis_commands_rejected_calls_total{cmd}`를 노출한다. "어느 명령이 부하·지연·오류를 유발하나"를 명령별로 본다.
- **명령별 지연 백분위**: `redis_latency_percentiles_usec{cmd}`는 `INFO latencystats`의 p50/p99/p99.9 계열이다. 별도 `LATENCY HISTOGRAM`의 누적 버킷과 동일하지 않다. 실제 exporter 버전·설정·latency tracking을 확인하며 CloudWatch 서비스 요청 지연과도 동등성을 가정하지 않는다.
- **per-db keyspace 세밀**: `redis_db_keys{db}`, `redis_db_keys_expiring{db}`, `redis_db_avg_ttl_seconds{db}`: DB별 키/만료 키/평균 TTL을 db 라벨로. CloudWatch는 `CurrItems` 합산·`DB0AverageTTL` 정도만.
- **blocked_clients·tracking_clients**: `redis_blocked_clients`, `redis_tracking_clients`: 블로킹 대기·클라이언트 사이드 캐싱 사용량.
- **RDB/AOF 상태 상세**: `redis_rdb_bgsave_in_progress`, `redis_rdb_changes_since_last_save`, `redis_rdb_last_bgsave_status`, `redis_aof_enabled`, `redis_aof_rewrite_in_progress`, `redis_aof_last_write_status`, `redis_*_last_cow_size_bytes`(fork COW) 등: EC2 자체구축에서 특히 중요(ElastiCache는 host-level을 CloudWatch가 대체).
- **메모리 분해 세밀**: `redis_memory_used_overhead_bytes`, `redis_memory_used_dataset_bytes`, `redis_memory_used_lua_bytes`, `redis_allocator_*` 계열.
- **defrag 상세**: `redis_active_defrag_running`, `redis_active_defrag_hits/misses` 등.
- **가용성·초 단위 해상도**: `redis_up`(접속 성공 1/0), `redis_instantaneous_ops_per_sec`, `redis_instantaneous_input/output_kbps`를 **scrape_interval을 초 단위로 분리 제어**해 CloudWatch 60초보다 촘촘히 관측.

> **플래그로 확장 가능(기본 아님)**: `--export-client-list`(A7/A8 클라이언트 상세·출력버퍼), `--count-keys`/`--check-key-groups`(패턴별 키 수·메모리, SCAN+MEMORY USAGE 기반 Lua), `--check-keys`/`--check-single-keys`(특정 키 값/크기), `--include-config-metrics`, `--check-streams`(스트림 소비자 그룹 lag). 이들은 3단계 커스텀 영역을 일부 대체하나 별도 활성화가 필요하다.

### 2.2 CloudWatch에서 못 보던 것 → Exporter로 보이는 것

| CloudWatch에서 못 보던 것 | Exporter로 보이는 것 |
|--------------------------|----------------------|
| 명령 카테고리 요약뿐 (`GetTypeCmds` 등) | **개별 명령별** 호출 수·지연·실패·거부 (`redis_commands_total{cmd}` …) |
| 명령별 지연 분포 없음 | **명령별 지연 백분위** p50/p99/p99.9 (`redis_latency_percentiles_usec{cmd}`) |
| `CurrItems` 합산·`DB0AverageTTL`만 | **db별** keys/expiring/avg_ttl (`redis_db_keys{db}` …) |
| 60초 고정 | **초 단위 scrape** 해상도 (ops/sec, input/output kbps) |
| RDB `SaveInProgress` 단일 플래그 | RDB/AOF **세부 상태**(bgsave status, changes_since_save, COW, aof_rewrite) |
| 메모리 총량 위주 | 메모리 **분해**(overhead/dataset/lua/allocator) |

### 2.3 표: 강화 영역 → 메트릭 → 진단 가능 상황

| 강화 영역 | 메트릭 | 진단 가능 상황 |
|-----------|--------|--------------|
| per-command 프로파일 | `redis_commands_total{cmd}`, `redis_commands_duration_seconds_total{cmd}` | 특정 명령의 호출 급증·평균 지연 상승 원인 지목 |
| 명령별 오류율 | `redis_commands_failed_calls_total{cmd}`, `redis_commands_rejected_calls_total{cmd}` | 특정 명령의 실패/거부 급증 |
| 명령별 지연 분포 | `redis_latency_percentiles_usec{cmd}` (7.0+) | 꼬리 지연(p99.9) 유발 명령 식별 |
| per-db keyspace | `redis_db_keys{db}`, `redis_db_keys_expiring{db}`, `redis_db_avg_ttl_seconds{db}` | DB별 키 증가·만료 정책 건강성 |
| 블로킹/트래킹 | `redis_blocked_clients`, `redis_tracking_clients` | BLPOP 대기 폭증, 클라이언트 캐싱 부하 |
| RDB/AOF 상태 | `redis_rdb_last_bgsave_status`, `redis_aof_rewrite_in_progress`, `redis_*_last_cow_size_bytes` | 스냅샷/AOF 재작성 실패·fork COW 비용 |
| 메모리 분해 | `redis_memory_used_overhead/dataset/lua_bytes`, `redis_allocator_frag_ratio` | 오버헤드 대비 실데이터 비중, 해결 가능한 단편화 |
| 초 단위 해상도·가용성 | `redis_up`, `redis_instantaneous_ops_per_sec`, `redis_instantaneous_input/output_kbps` | 초 단위 트래픽 급변·인스턴스 다운 즉시 감지 |

### 2.4 2단계의 한계

- 여전히 **SLOWLOG 전문(느린 명령+인자)을 수집하지 않는다**.
- **LATENCY LATEST/HISTORY/DOCTOR**의 원인 진단과 `INFO latencystats` 백분위·`LATENCY HISTOGRAM` 버킷은 별도 기능이다. exporter 버전별 옵션 범위를 확인하며 여기서 전문 진단 리포트가 자동 저장된다고 보지 않는다.
- **CLIENT LIST 상세**는 `--export-client-list` 플래그 필요(기본 아님), **CLUSTER INFO 요약은 기본 제공**하나 SLOTS/NODES의 슬롯-노드 매핑 상세와 다르다. per-key 메모리는 명시적 key 옵션 범위로 제한된다.
- ElastiCache에서는 host-level(FreeableMemory/Swap/네트워크 allowance)을 못 봐 CloudWatch와 병용 필요(EC2는 node_exporter 별도).

---

## 3단계: +커스텀 스크립트(명령 기반) 추가 시 강화되는 영역

**수단과 실행 경계**: 실제 상시 정의는 `custom-metrics/redis/redis-custom-metrics.lua`를 redis_exporter `--script`로 연결하는 숫자 집계다. 아래 cli 명령 목록은 별도의 수동 진단 방법도 포함한다. Lua는 INFO 1회, SLOWLOG GET 최대 32건, MEMORY STATS 1회, 조건부 CLUSTER INFO/NODES만 호출한다. CLIENT LIST·LATENCY·ACL LOG·COMMANDLOG·SCAN·MEMORY DOCTOR를 현재 Lua가 자동 실행하거나 원문을 저장하는 것으로 읽지 않는다.

### 3.1 Valkey/Redis 고유 심층 관측

- **SLOWLOG 전문 (최고 가치)**: `SLOWLOG GET`은 임계 초과 명령의 **실제 명령·인자·소요 마이크로초·타임스탬프·클라이언트**를 준다. `SLOWLOG LEN`은 현재 제한된 로그 버퍼 길이이지 누적 발생 카운터가 아니므로 증가율을 전체 느린 명령 발생률로 쓰지 않는다. 기본 숫자 메트릭은 전문이 아니다. ElastiCache slow log delivery 등 로그 경로의 별도 활성화를 확인한다.
- **LATENCY 진단**: `LATENCY LATEST`(최신 지연 스파이크 이벤트), `LATENCY HISTORY <event>`(fork/expire-cycle/aof-write 원인별 시계열), `LATENCY DOCTOR`(원인 자동 분석·권고). 현재 Lua에는 이 진단 호출이 없다. 지원 명령·ACL·`latency-monitor-threshold > 0`을 확인한 후 수동 조회한다.
- **INFO commandstats (per-command 프로파일)**: 명령별 calls/usec/usec_per_call/rejected_calls/failed_calls: 개별 명령 프로파일 원본이며 E0와 같은 값은 E0 우선으로 선택한다. 직접 조회는 수동 대체 방법이지 별도 standard tier 자동 구현이 아니다.
- **INFO latencystats (지연 백분위, 7.0+)**: `latency_percentiles_usec_get:p50/p99/p99.9` 명령별 지연 백분위(지수 히스토그램). latency tracking 설정과 ACL을 확인한다. 이 문서 작업은 CONFIG SET을 실행하지 않으며 설정 변경은 별도 승인 대상이다.
- **CLIENT LIST omem/qbuf**: `CLIENT LIST`로 연결별 omem(출력버퍼 메모리)/obl/oll을 정렬해 **출력버퍼 큰 클라이언트(느린 소비자·pub/sub 적체)**를 찾고, idle 필드로 좀비 커넥션을, flags/cmd로 블로킹 대기 주체를 판별.
- **bigkeys / per-key MEMORY USAGE**: `SCAN`(절대 `KEYS *` 금지) + `MEMORY USAGE <key>` + `TYPE`로 키/패턴별 메모리 점유를, `redis-cli --bigkeys`/`--memkeys`로 타입별 최대 키를 탐지. "무엇이 메모리를 점유하는가".
- **MEMORY DOCTOR / MEMORY STATS**: `MEMORY DOCTOR`(단편화·큰 키·클라이언트 버퍼 자동 진단 리포트), `MEMORY STATS`(dataset/overhead/keys.bytes-per-key 상세 분해).
- **CLUSTER NODES 상세**: `CLUSTER INFO`(cluster_state, slots_assigned/ok/fail), `CLUSTER SLOTS`/`CLUSTER SHARDS`(슬롯-노드 매핑·리샤딩), `CLUSTER NODES`는 정확한 flag token `fail`(FAIL), `fail?`(PFAIL), `handshake`를 사용한다. 상세 매핑은 수동 조회이며 Lua는 상태별 노드 수와 myself 슬롯 마이그레이션 개수만 반환한다.
- **COMMANDLOG (Valkey 9.x+, 고유)**: `COMMANDLOG GET N slow`/`COMMANDLOG LEN slow`: SLOWLOG를 일반화해 느린 명령 외에 큰 요청/응답 유형별 로그. 9.0 미만은 SLOWLOG로 대체.
- **엔진 스레드 CPU (필드·버전 조건부)**: E0에도 지원 엔진의 main-thread 누적 CPU 필드가 있다. Lua는 INFO 응답에 존재하는 `used_cpu_*main_thread`/`*io_thread`만 반환하며 `INFO threads`를 호출하지 않는다. 누적 CPU는 rate()·단위·정규화 확인 후 해석하고, CloudWatch `EngineCPUUtilization`과 같은 지표로 단정하지 않는다. 9.1 미만 모든 스레드 분리가 불가능하다는 이전 주장은 정정한다.
- **ACL LOG (보안, 고유)**: `ACL LOG N`: 인증 실패·권한 없는 명령/키/채널 접근 시도를 reason(auth/command/key/channel)·object·username·client-info와 함께 기록. CloudWatch는 집계 카운트만, 이 명령은 **누가·무엇을** 위반했는지 상세. brute force·오설정 클라이언트·권한 상승 시도 탐지.
- **THP 지연 (고유)**: Transparent Huge Pages는 fork 시 CoW 페이지 폭증으로 지연을 유발. `LATENCY HISTORY fork`·`LATENCY DOCTOR`로 Valkey 관점 관찰, 호스트 관점은 `/sys/kernel/mm/transparent_hugepage/enabled`(EC2/온프레미스). ElastiCache는 호스트 THP 접근 불가이며 fork 지연만으로 THP 원인을 확정할 수 없다. 이 진단은 Lua 상시 구현이 아니다.

### 3.2 표: 수동 진단 방법과 숫자 수집 원천 (전체 자동 실행 목록 아님)

| 커스텀 보강 관측 | 데이터소스(명령) | 진단 가능 상황 |
|-----------------|-----------------|--------------|
| 느린 명령 전문 | `SLOWLOG GET` / `SLOWLOG LEN` | 어떤 명령이 인자와 함께 실제로 느렸나 |
| 명령 로그(9.x+) | `COMMANDLOG GET N slow` / `COMMANDLOG LEN slow` | 느린 명령 + 큰 요청/응답 유형별 로그 |
| 지연 스파이크 원인 | `LATENCY LATEST` / `LATENCY HISTORY <event>` / `LATENCY DOCTOR` | fork/expire/AOF-fsync 등 원인 태그별 지연 |
| per-command 프로파일 | `INFO commandstats` | 명령별 calls·usec_per_call·실패/거부 |
| 명령별 지연 백분위 | `INFO latencystats` (7.0+) | 명령별 p50/p99/p99.9 |
| 출력버퍼 큰 클라이언트 | `CLIENT LIST` (omem/obl/oll) | 느린 소비자·pub/sub 적체로 메모리 압박 |
| 좀비/블로킹 연결 | `CLIENT LIST` (idle/flags/cmd) | 오래 유휴 연결, 블로킹 대기 주체 |
| 키별 메모리 | `SCAN` + `MEMORY USAGE` / `--bigkeys` / `--memkeys` | 빅키·핫 네임스페이스가 메모리 점유 |
| 메모리 자동 진단 | `MEMORY DOCTOR` / `MEMORY STATS` | 단편화·큰 키·버퍼·오버헤드 분해 |
| 클러스터 헬스 상세 | `CLUSTER INFO` / `CLUSTER SLOTS` / `CLUSTER NODES` | 슬롯 커버리지, 노드 fail/pfail/handshake |
| 엔진 스레드 CPU(필드 조건부) | Lua는 `INFO` 내 main_thread/io_thread 필드만, INFO threads 직접 진단은 별도 | E0 중복과 CW 직접계측을 구분하여 CPU 병목 후보 확인 |
| 보안 위반 상세 | `ACL LOG` | brute force·권한 상승·오설정 클라이언트 |
| THP 지연 리스크 | `LATENCY HISTORY fork` / OS THP 상태 | fork 시 CoW 폭증 지연 |

### 3.3 실제 실행 주기와 별도 진단

`redis/{realtime,standard,deep}.yaml`은 메트릭 범주와 해석 주기 권고다. **Lua는 연결된 redis_exporter의 매 scrape마다 전체 실행**되며 YAML에 deep으로 적었다고 MEMORY STATS만 1시간마다 실행되는 것은 아니다. 여러 scrape job의 중복 호출 여부, CFG 스위치, exporter 주기를 따로 검토해야 한다. 명령별 실제 분리 실행이 필요하면 별도 설계·검증 과제다.

- **상시 숫자 정의**: INFO의 CPU/클라이언트/이벤트루프/복제 파생값, SLOWLOG 최대 32건·명령 Top3 집계, MEMORY STATS 오버헤드, 조건부 클러스터 상태별 개수. 원문·클라이언트 IP·키 이름은 이 Lua 출력에 없다.
- **Exporter 내장 opt-in**: client list·key-group 관련 옵션은 명시 활성화·부하/카디널리티 검토가 필요하다. E0/E+와 동등한 값이면 우선 선택한다. main-thread CPU·단편화·TTL 비율 등 기존 Lua 중복값은 하위호환으로 남아 있어 자동 중복 제거가 완료된 것은 아니다.
- **수동/별도 진단**: LATENCY·CLIENT LIST·MEMORY DOCTOR·ACL LOG·COMMANDLOG·SLOWLOG 전문·슬롯-노드 매핑·SCAN 키 조사. 기본 Lua 실행 목록이나 자동 전문 저장 기능이 아니다.

> SCAN 기반 조사는 COUNT 힌트뿐 아니라 전체 샘플·시간·요청 간격 상한을 둔다. KEYS 및 대형 HGETALL/SMEMBERS를 진단 편의상 실행하지 않는다. 읽기 명령도 비용이 0은 아니다. 이 문서는 설정 변경·명령 실행을 수행하지 않았다.

### 3.4 ElastiCache 제약

`CONFIG`/`DEBUG` 등 일부 관리 명령이 제한될 수 있으나(파라미터 그룹으로 설정), `SLOWLOG GET/LEN/RESET`, `LATENCY *`, `CLIENT LIST`, `MEMORY *`, `CLUSTER *`의 허용 여부를 엔진·버전·배포형태·ACL별로 확인해야 한다. 특히 RESET 등 상태 변경 명령은 읽기전용 진단으로 분류하지 않는다. 접속은 TLS + AUTH 토큰 필요, 클러스터 모드는 노드별 접속(`CLUSTER NODES`로 노드 목록 확보 후 순회).

### 3.5 (2026-10-14 추가) 신규 커스텀 메트릭: gap-expansion

> 2026-10-14 gap-expansion 작업으로 `custom-metrics/redis/redis-custom-metrics.lua`가 재작성되어 숫자 시계열 정의를 보강했다(추가 진단 식별자는 `key`, job/instance 등 타깃 라벨은 별도). 실제 시계열 개수는 엔진 필드·권한·설정과 Top3 명령에 따라 달라진다. 전부 `INFO`/`SLOWLOG GET`/`MEMORY STATS`/`CLUSTER INFO`/`CLUSTER NODES` read-only 호출 기반이며, KEYS/SCAN 등 키스페이스 순회는 0건이다. 근거: `docs/valkey-gap-expansion.md`.

| 지표 그룹 (대표 키) | 수집 방법 | 수치 변화가 의미하는 상황(의심 포인트) |
|---|---|---|
| 블로킹/구독 (`blocking_keys_total`, `watching_clients`, `pubsub_clients` 등) | `INFO clients` | blocking_keys_total↑ → BLPOP 등으로 대기 중인 키가 늘고 있음(소비자 처리 지연 또는 생산 중단 의심). watching_clients↑ → WATCH 트랜잭션 재시도가 몰리고 있을 가능성. |
| 클라이언트/스크립트 축출 (`evicted_clients_total`, `evicted_scripts_total`, `eviction_exceeded_time_total_ms`, `expired_subkeys_total`) | `INFO stats` | evicted_clients_total↑ → maxmemory-clients/output-buffer 한계로 클라이언트 연결이 강제 종료되는 중(연결 끊김 민원의 서버측 원인). eviction_exceeded_time_current_ms>0 → **지금** used_memory가 maxmemory를 넘긴 상태로 머물고 있다는 뜻. |
| 이벤트루프 포화 (`eventloop_cycles_total`, `eventloop_duration_usec_avg`, `eventloop_cycles_per_sec`) | `INFO stats` | eventloop_duration_usec_avg↑ → 싱글스레드 루프 1회당 처리 시간이 늘어남(CPU%와는 다른 신호: 느린 커맨드나 대형 응답이 루프를 길게 점유 중일 수 있음). |
| 복제 백로그 압박 (`repl_backlog_pressure_ratio`, `repl_backlog_margin_bytes`, `repl_max_slave_lag_bytes`) | `INFO replication` 파생(원시 수치 재노출 없이 계산만) | repl_backlog_pressure_ratio > 1 → 부분 재동기화(PSYNC) 여유가 없는 구간(복제본 재연결 시 풀 동기화로 전환될 위험). |
| Slowlog 귀속 보강 (`slowlog_distinct_cmds`, `slowlog_cmd_entries_<상위3>`, `slowlog_distinct_clients`, `slowlog_top_client_entries`) | `SLOWLOG GET` 최대 32건 집계(개별 엔트리 원문은 비노출) | slowlog_top_client_entries가 특정 값에 집중 → 느린 명령이 소수 클라이언트에서 몰리고 있다는 귀속 신호(기존 exporter는 건수·마지막 1건 지속시간만 제공). |
| 메모리 오버헤드 분리 (`mem_overhead_hashtable_bytes`, `mem_bytes_per_key`) | `MEMORY STATS` 1회 | mem_bytes_per_key↑는 키당 메모리 변화 신호다. hashtable_bytes/share·키 수·dataset을 교차해 오버헤드 증가를 조사하며 원인을 단독 확정하지 않는다. |
| 클러스터 슬롯 마이그레이션 (`cluster_myself_migrating_slots`, `cluster_myself_importing_slots`, `cluster_nodes_fail_flagged`, `cluster_nodes_pfail_flagged`, `cluster_nodes_handshake_flagged`) | `CLUSTER INFO`/`CLUSTER NODES` (cluster_enabled, known_nodes ≤64 가드) | 정확한 쉼표 토큰 fail/ fail?/handshake를 따로 센 상태별 노드 수. PFAIL은 FAIL에 섞지 않는다. migrating/importing은 myself 슬롯 개수이며 노드 ID·슬롯 매핑 수집이 아니다. 지속 시 리샤딩 지연 후보를 수동 조사한다. |

**07 Lock Blocking Chain 대응 항목 없음(설계상)**: Valkey/Redis의 명령 실행 모델에는 SQL 계열의 "블로킹 체인"과 1:1 대응하는 개념이 없다. 대신 이벤트루프 포화·블로킹 커맨드 적체가 가장 근접한 등가 신호다.

---

## Valkey/Redis: Datadog 대비 실제 격차

### 비교 축 (혼동 주의)
narrative(`engine-monitoring-3tier-narrative-valkey_ko.md`)의 "확인 고유" 표기는 **AWS CloudWatch ↔ Redis exporter 기본 ↔ 우리 custom-metrics**라는 narrative 자체 3-tier 내부 비교축이며, 이 문서가 다루는 **Datadog `redisdb` integration과의 비교는 별개의 축**이다. 두 축을 같은 "고유/격차" 표로 섞지 않는다.

Datadog "Database Monitoring(DBM)"의 공식 지원 엔진 목록([[E1]](https://docs.datadoghq.com/database_monitoring.md): Postgres/MySQL/MariaDB/Oracle/SQL Server/MongoDB/DocumentDB/ClickHouse)에는 Redis/Valkey가 없다. `redisdb` integration의 manifest `owner`도 `agent-integrations`로, DBM 대상 엔진들의 `owner: database-monitoring`과 다르다([[C1]](https://raw.githubusercontent.com/DataDog/integrations-core/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/manifest.json)). 즉 SQL Server/Oracle 섹션의 "Datadog DBM 구독 게이팅"(Datadog 제품 구독 여부에 따른 기능 on/off) 개념 자체가 Redis/Valkey에는 적용되지 않으며, 이 비교는 **표준 redisdb integration의 확인 코드 범위**다. 별도 ElastiCache AWS integration·로그·APM 제품 전체의 부재를 뜻하지 않는다.

### 1. `redisdb.py`(511줄 전체)·`constants.py`(274줄 전체) 코드 확인 결과

| 기능 | 코드 근거 | 실제 동작: 수집 형태 |
|---|---|---|
| 느린 명령 모니터링 | `_check_slowlog()`([[C2]](https://raw.githubusercontent.com/DataDog/integrations-core/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/datadog_checks/redisdb/redisdb.py) 398~474행) | `SLOWLOG GET`으로 최대 `slowlog-max-len`(기본 128건, [[C3]](https://raw.githubusercontent.com/DataDog/integrations-core/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/datadog_checks/redisdb/constants.py) 4~5행)을 가져와 **엔트리마다** `redis.slowlog.micros` 히스토그램을 `command:<명령어 종류>` 태그로 전송한다. 이는 **명령 종류별 집계 메트릭(command-level aggregated metric)**이며, 개별 엔트리의 전체 인자·클라이언트 정보를 메트릭 태그로 노출하지는 않는다. |
| 클라이언트 연결 | 198~206행 | `CLIENT LIST` 호출 후 **이름별 연결 수**만 `redis.net.connections` 게이지로 전송(집계). 개별 연결의 `omem`/`qbuf`/`idle` 등 필드는 코드에서 읽지 않음. |
| CLUSTER 상태 | `_check_cluster_info()`(378~396행) | `CLUSTER INFO`의 `cluster_state`, `slots_{assigned,ok,pfail,fail}`, `known_nodes`, `cluster_size`, `current_epoch` 7개 게이지(집계 상태값). `CLUSTER NODES`/`CLUSTER SLOTS`(노드별 토폴로지) 호출은 확인범위 미발견. |
| 키 길이 | `_check_key_lengths()`(227행~) | **설정 파일에 명시한 키 목록**에 대해서만 `redis.key.length` 수집. 키스페이스 전체를 SCAN하는 자동 탐색은 확인범위 미발견. |
| INFO 파생 게이지 70여종 | `constants.py` 전체 | `blocked_clients`/`evicted_clients`/`watching_clients`→`redis.clients.*`, `eventloop_*`/`instantaneous_eventloop_*` 다수(constants.py 본문에 개별 나열, 숫자 단정 생략), `acl_access_denied_{auth,channel,cmd,key}`→`redis.acl.denied.*`(4종 집계), `aof_*`, `active_defrag_*` 등. 전부 `INFO` 명령 한 번으로 나오는 **집계 카운터**다. |

### 2. 핵심 구분: "명령어 단위 집계 메트릭" vs "온디맨드 전문(全文) 로그"

Datadog `redisdb`가 SLOWLOG/CLUSTER INFO/CLIENT LIST/ACL 관련 카운터를 "본다"는 것과, 우리 `redis-custom-metrics.lua`/narrative가 설명하는 심층 관측이 "같은 기능"인 것은 **아니다**. 둘의 설계가 다르다:

- **Datadog 쪽**: SLOWLOG/CLUSTER/CLIENT 명령을 호출하되, 결과를 **명령어 종류·클러스터 상태값·클라이언트 이름 단위로 집계한 시계열 메트릭**으로 변환해 저장한다(코드상 `self.gauge`/`self.histogram` 호출). 개별 사건의 전체 맥락(어떤 클라이언트가 어떤 인자로 느렸는지, 어떤 노드가 어떤 슬롯을 가졌는지)은 메트릭 레벨에서 버려진다.
- **우리 custom-metrics/narrative 쪽**: `slowlog_distinct_cmds`/`slowlog_top_client_entries`(§3.5의 Lua 집계) 등의 **제한된 클라이언트 수·집중도 숫자 정의가 있으며**, 이 역시 "집계"이며 narrative가 설명하는 `SLOWLOG GET` 자체의 "실제 명령·인자·타임스탬프·클라이언트" **원문 레벨 접근**(온디맨드, 사람이 직접 조회)과는 또 다르다.

확인한 redisdb 코드 범위에서 아래 항목들은 "Datadog에 없다/있다"의 단순 이분법이 아니라, **"Datadog은 명령어 단위 집계 메트릭만 제공하고, 전문(全文)·토폴로지 상세·개별 위반 로그는 온디맨드 조회 영역으로 남아있다"**로 서술한다:

| 영역 | Datadog redisdb의 수집 형태 | 전문/상세 조회 가능 여부 |
|---|---|---|
| 느린 명령 | 명령어별 집계 히스토그램(위 표) | 개별 엔트리 전문(인자 포함)은 메트릭화되지 않음: 온디맨드로 `SLOWLOG GET` 직접 조회해야 확인 가능. 코드상 Datadog도 이 조회를 **매 체크 주기마다 수행**하지만 메트릭으로 전환하는 시점에 전문이 사라짐 |
| CLUSTER 토폴로지 | 상태값 7개 게이지 | 노드/슬롯 소유권 상세(`CLUSTER NODES`/`SLOTS`)는 Datadog 코드에 확인범위 미발견 |
| ACL 위반 | 집계 카운터 4종(auth/channel/cmd/key 거부 횟수) | 개별 위반의 reason/object/username/client-info(`ACL LOG`)는 확인범위 미발견 |
| COMMANDLOG(Valkey 9.x+) | 확인범위 미발견 | Valkey 9.x 신규 명령이라 Datadog 미지원일 수 있으나, "Datadog이 아직 안 함"과 "우리가 더 낫다"는 다른 주장이며 이번 조사에서는 전자(Datadog 코드에 문자열 없음)만 확인함 |
| MEMORY DOCTOR/STATS, LATENCY HISTORY/DOCTOR | 확인범위 미발견(단, `redis.ping.latency_ms`/`redis.info.latency_ms`는 Agent 자신의 명령 응답시간 측정이며 Valkey의 `LATENCY HISTORY` 이벤트별 지연 원인 분석과는 다른 기능: 명칭 유사성으로 혼동 주의) | 확인범위 미발견 |

blocked/watching/evicted clients, eventloop 계열 메트릭은 Datadog 쪽에도 동일한 INFO 집계 카운터로 존재함을 코드로 확인했다(§1 표, 개수는 세지 않음). 이는 narrative가 "AWS/exporter 대비 고유"라 표기한 것과 모순되지 않는다: narrative가 비교한 대상이 Datadog이 아니었기 때문이다.

### 3. 설계 권고 (3가지, 신규 구현 없음)

Datadog redisdb와의 비교에서 드러난 구조적 차이(같은 명령을 호출하지만 메트릭화 방식이 다름)를 "격차"로 환산한 우선순위표는 제시하지 않되, 비교 과정에서 식별된 현실적 보완 지점 3가지를 설계 권고로 남긴다(코드 신규 구현 없음, 설계 수준 권고).

1. **버전/권한 명령 계약 검증**: SLOWLOG·CLUSTER·COMMANDLOG 등 호출 전 Valkey 버전과 ACL 권한이 명령 계약(지원 서브커맨드, 반환 포맷)과 일치하는지 사전 검증하는 절차를 설계에 포함한다. Datadog redisdb도 버전 분기 코드를 두고 있어([[C2]](https://raw.githubusercontent.com/DataDog/integrations-core/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/datadog_checks/redisdb/redisdb.py)), 동일한 전제가 필요하다.
2. **SLOWLOG 전문 별도 로그 설계**: Datadog redisdb의 SLOWLOG 처리는 메트릭(카운트/최대 지연 등)으로만 환산하고 명령 전문(args)은 버린다. 느린 명령의 실제 인자·쿼리 패턴을 분석하려면 SLOWLOG GET 원문을 메트릭 경로와 분리된 별도 로그(온디맨드 또는 샘플링)로 수집하는 설계가 필요하다.
3. **앱 end-to-end 계측**: Redis/Valkey 측 메트릭만으로는 지연의 원인이 앱 로직인지 캐시 계층인지 구분할 수 없다. 애플리케이션 쪽 호출 구간에 end-to-end 계측(trace/latency)을 추가해 Redis 메트릭과 상관분석할 수 있는 설계를 권고한다.

### References
- [[C1]](https://raw.githubusercontent.com/DataDog/integrations-core/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/manifest.json) redisdb manifest.json
- [[C2]](https://raw.githubusercontent.com/DataDog/integrations-core/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/datadog_checks/redisdb/redisdb.py) redisdb.py(511줄 전체)
- [[C3]](https://raw.githubusercontent.com/DataDog/integrations-core/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/datadog_checks/redisdb/constants.py) constants.py(274줄 전체)
- [[E1]](https://docs.datadoghq.com/database_monitoring.md) Datadog 공식 DBM 지원 엔진 목록
- 로컬 최종 코드: 양 저장소 `custom-metrics/redis/redis-custom-metrics.lua`, `redis/{realtime,standard,deep}.yaml`, `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`. 문서 개정 기준 PRODUCTION `04e1021`, WORKSHOP `edca4dd`.


## 결론

| 관측 범주 | ElastiCache/AWS | 기본 redis_exporter | 커스텀 집계 / 별도 진단 |
|---|---|---|---|
| 메모리·연결·히트율·복제 | 제공 | INFO 기반 상당 부분 제공 | 같은 의미 값의 중복 수집 최소화 |
| 엔진 CPU·호스트·네트워크 allowance | 서비스 고유 지표 제공 | 일부 엔진 CPU만, host 전체 아님 | 자체관리 OS는 node_exporter |
| 명령별 통계·지연 | 카테고리/서비스 지표와 범위 상이 | commandstats/latency 관련 내장 기능·옵션 | 이름·단위·분포동등성 확인 |
| 느린 명령 | 지원되는 slow log delivery 설정 | 요약 수치·전문 보존 구분 | 제한된 SLOWLOG 집계 정의, 전문 저장은 별도 |
| 클라이언트·키·클러스터 | 서비스 지표·관리형 제약 | client/key 관련 opt-in 포함 | 권한·샘플 상한·민감정보 검토 후 제한 조회 |
| COMMANDLOG 등 신버전 명령 | 버전/관리형별 확인 | 실제 exporter 버전 지원 확인 | 가능성 소개와 현재 활성 구현을 구분 |
| SQL DBM 플랜·세션 체인 | SQL 비교 대상 아님 | 해당 없음 | 앱 요청 지연·재시도는 별도 계측 |

ElastiCache에서도 의미가 동등한 INFO 기반 값은 redis_exporter로 우선 수집해 외부 CloudWatch API 호출을 줄인다. AWS 호스트·네트워크·서비스 고유 지표는 유지한다. 중복률이나 비용 절감률은 측정하지 않았으므로 비율을 제시하지 않는다. 느린 명령 전문·과거 사건 분석·요청 trace 연결은 숫자 지표만 추가해 해결되지 않는다.



## 상용 비교표·출처와 함께 읽기

CloudWatch Database Insights, Datadog, New Relic, Grafana Cloud의 수집 항목과 제품 기능 비교는 `db-monitoring-platform-comparison_ko.md`를 따른다. 공개 수집기 GitHub 파일·고정 버전·실제 열람 URL은 `db-monitoring-collector-sources_ko.md`에 수록했다. 동일 기능은 AWS와 Exporter 양쪽에 표시하고, 실제 수집 경로는 의미·단위·차원이 동등할 때 직접 DB 접속형 Exporter를 우선한다. YACE는 CloudWatch API 기반이므로 이 방식만으로 호출 비용이 줄지 않는다.
