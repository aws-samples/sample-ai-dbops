# Valkey/Redis self-managed 모니터링 Custom Script 가이드

> 대상: EC2 자체구축·온프레미스·타 클라우드 자체관리 Valkey/Redis. 개정: 2026-10-15 KST. 최종 코드 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.
> 근거: 양 저장소 `custom-metrics/redis/redis-custom-metrics.lua`, `redis/{realtime,standard,deep}.yaml`, `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`와 실제 exporter 배포 인자. 정적 대조이며 실DB·배포·비용/부하 검증은 수행하지 않았다.

## 0. 먼저 구분할 수집 경로

ElastiCache도 SQL Database Insights Advanced 대상이 아니다. self-managed에는 `AWS/ElastiCache` 서비스 지표가 자동으로 게시되지 않지만 엔진 INFO 수치는 E0 redis_exporter로 상당 부분 관측할 수 있다. EC2 인프라에는 별도의 CloudWatch/호스트 계측이 존재할 수 있으므로 CloudWatch 전체가 사라졌다고 표현하지 않는다.

**기능표의 중복 지원과 실제 경로 선택을 구분한다.** 전체 프로젝트의 E0 → E+ → CW Advanced → Custom 선호는 의미·단위·차원·집계·관측 범위가 동등한 지표에만 적용한다. 이 엔진의 CW 단계는 ElastiCache 서비스 지표 비교로 한정하며 self-managed에는 해당 서비스 계층이 없다. 동일 INFO 값은 E0, 필요한 내장 옵션은 E+를 먼저 선택하고 그 공백만 Custom으로 보강한다. AAS·서비스 고유 지표와 같은 다른 정의의 값을 비슷한 숫자로 대체하지 않는다. 비용 절감은 목표이며 측정 성과가 아니다.

| 경로 | 현재 제공 상태 | 실행·저장 경계 |
|---|---|---|
| E0 redis_exporter | INFO memory/commandstats/replication 및 지원 CPU 필드 등의 숫자 | exporter 버전·ACL·실제 메트릭명을 확인. 기본이라고 부하가 0인 것은 아님 |
| E+ | client list/key-group 등 내장 옵션 | 별도 활성화, 부하·민감정보·카디널리티 검토. 모든 옵션을 일괄 켜지 않음 |
| 프로젝트 Lua | INFO 1회, 제한 SLOWLOG GET, MEMORY STATS, 조건부 CLUSTER INFO/NODES | `--script`로 연결된 exporter의 매 scrape 전체 실행. 숫자 집계만, 원문·IP·키 이름 저장 안 함 |
| 수동 진단 | SLOWLOG 전문, LATENCY, CLIENT LIST, ACL LOG, COMMANDLOG, 슬롯-노드 매핑, 키 조사 | 명령 지원·권한·비용 확인 후 요청 시 실행. 기본 Lua/자동 원문 저장 기능과 구분 |
| 호스트 계측 | CPU·메모리·스왑·NIC·THP 등 | node_exporter/동급 host agent의 별도 설치·권한·배포 범위. DB Lua에 포함 안 됨 |

## 1. 엔진 CPU: E0 지원 필드를 먼저 확인

E0에도 지원 엔진의 `used_cpu_sys_main_thread`/`used_cpu_user_main_thread` 기반 누적 CPU 메트릭이 있다. 이전 가이드의 “9.1 미만은 모든 스레드 분리 불가”, “Custom만 유일한 수단”은 정정한다.

Lua는 **INFO 응답에 실제 존재하는** main_thread/io_thread CPU 필드를 숫자로 반환한다. `INFO threads`를 호출하지 않으며 버전 이름만으로 I/O 스레드 값 존재를 보장하지 않는다. 누적 초 값은 `rate()`·코어 정규화와 함께 해석한다. CloudWatch `EngineCPUUtilization`과 정의가 같다는 보장은 없다. E0와 중복되는 main-thread 값은 E0 우선으로 선택하되, 현재 Lua에는 하위호환 중복 키가 남아 있어 자동 중복 제거가 끝난 것은 아니다.

## 2. ACL LOG: 수동 증거와 자동 보안 로그를 분리

self-managed에는 ElastiCache의 AuthenticationFailures/AuthorizationFailures 서비스 지표가 없지만, 엔진·exporter 버전별 INFO ACL 카운터와 기존 보안 로그 경로를 먼저 확인한다. “아무 집계 대체재도 없음”으로 단정하지 않는다.

**현재 Lua는 ACL LOG를 호출하지 않는다.** `standard.yaml`도 미지원 항목으로 표시한다. 지원 엔진/ACL에서 `ACL LOG N` 수동 조회는 가능하지만 reason/object/username/client-info의 60초 주기 저장은 현재 구현이 아니다. 지속 보안 로그가 필요하면 별도 저장·마스킹·보존기간·접근통제 설계를 승인 후 추가한다. 이 문서에서는 설정이나 ACL을 변경하지 않는다.

## 3. 복제: byte 차이를 ms 지연으로 바꾸지 않음

E0의 replication offset과 Lua의 `repl_max_slave_lag_bytes`, `repl_backlog_pressure_ratio`, `repl_backlog_margin_bytes`는 byte 기반 복제 여유·압박 수치다. ElastiCache `ReplicationLag` 시간 지연을 그대로 재현하지 않는다. 재연결 시 PSYNC 여유 부족을 의심하는 보강 신호로 사용하며 backlog 값만으로 실제 전체 재동기화 발생을 확정하지 않는다.

Lua 전체가 exporter 매 scrape에서 실행되므로 “이 그룹은 standard tier로 설정했으니 60초에만 실행”이라고 하지 않는다. 원하는 실제 실행 주기·중복 scrape를 배포 설정에서 확인한다.

## 4. 메모리: 기본 총량과 MEMORY STATS 보강

E0의 used_memory, overhead/dataset 및 allocator 값을 먼저 본다. Lua의 `mem_overhead_hashtable_bytes`, `mem_overhead_hashtable_share`, `mem_bytes_per_key`는 MEMORY STATS 1회로 얻는 숫자다. 키 수·dataset과 교차해 오버헤드 증가를 조사하며 키당 평균 상승만으로 원인을 확정하지 않는다. `cap_memory_stats`와 결측을 함께 확인한다.

`deep.yaml` 분류는 MEMORY STATS 명령 자체를 시간 단위로 분리 실행하는 스케줄러가 아니다. 비용·실행 빈도는 Lua 연결과 실제 scrape 기준으로 검토한다.

## 5. CLIENT LIST·키 조사: 내장 옵션과 수동 Runbook

`--export-client-list`, key-group/key 관련 E+는 필요한 범위만 명시 활성화한다. 현재 배포 기본 client-list는 꺼져 있고 키 그룹은 설정된 경우에만 연결되는 경로다. 숫자 메트릭과 연결별 원문 전체를 동등하게 보지 않는다.

Lua는 **CLIENT LIST·KEYS·SCAN을 호출하지 않는다**. 알려지지 않은 빅키를 찾는 cli `--bigkeys`/`--memkeys` 또는 SCAN+MEMORY USAGE는 요청 시 별도 Runbook이다. COUNT는 힌트이므로 전체 샘플·시간·요청 간격 상한도 둔다. KEYS 및 대형 HGETALL/SMEMBERS를 진단 편의상 사용하지 않는다. 읽기 명령도 대형 키스페이스에서는 서비스 부하를 만들 수 있다.

## 6. THP: 별도 호스트 진단

self-managed에서는 권한이 있으면 `/sys/kernel/mm/transparent_hugepage/enabled` 등의 호스트 상태를 읽을 수 있다. 해당 textfile/host 수집기가 현재 Lua에 포함된 것은 아니다. E0 fork 시간·수동 LATENCY HISTORY/DOCTOR와 교차하여 원인을 조사하며 fork 지연만으로 THP 문제를 확정하지 않는다. THP 설정 변경은 운영체제 변경 작업이므로 별도 검토·승인 없이 수행하지 않는다.

## 7. 유지되는 기본 지표와 클러스터 보강

- 캐시 hit/miss·연결 총수·commandstats는 의미가 동등하면 E0 우선이다. INFO latencystats 백분위와 LATENCY HISTOGRAM 누적 버킷은 구분한다.
- SLOWLOG Lua는 최대 32건, 상위 3개 명령의 건수·최대/합계 지속시간·클라이언트 수/집중도만 출력한다. 전문·클라이언트 IP·명령 인자는 저장하지 않는다. LATENCY/COMMANDLOG 상세도 수동 방법이지 기본 자동 원문 수집이 아니다.
- **CLUSTER NODES의 정확한 쉼표 토큰** `fail`(FAIL), `fail?`(PFAIL), `handshake`를 각각 `cluster_nodes_fail_flagged`, `cluster_nodes_pfail_flagged`, `cluster_nodes_handshake_flagged`로 센다. PFAIL을 FAIL에 섞지 않는다. 결과는 상태별 노드 수이며 노드 ID·슬롯 매핑이 아니다.
- `cluster_myself_migrating_slots/importing_slots`는 myself 행의 이동 슬롯 개수다. cluster_enabled·known_nodes≤64 가드 및 명령 거부 시 cap_cluster_nodes 보호를 유지한다. 실제 소유권 상세는 허용된 CLUSTER NODES/SHARDS 등 수동 조회로 확인한다.

## 8. 실행 전 체크리스트

1. E0 메트릭·host agent와 실제 버전·ACL·단위·차원을 확인한다. 필요한 E+만 선택한다.
2. Lua `--script` 연결, CFG 범위, 매 scrape 실행 비용과 여러 job의 중복 호출을 점검한다. tier 파일 존재를 실행 주기 보장으로 읽지 않는다.
3. 숫자 경보와 수동 증거 Runbook을 분리한다. 상세 전문이 필요하면 별도 보존·마스킹·접근통제를 설계한다.
4. cap 플래그·접속 오류·결측과 실제 0을 구분한다. 명령 미지원으로 값을 못 얻었다고 정상 0으로 표시하지 않는다.
5. 비운영 환경에서 실제 엔진/버전·권한·수집부하를 검증한 후 운영 적용한다. 이 문서 개정에서는 그런 실행 검증을 하지 않았다.

관련 상세: `engine-monitoring-3tier-narrative-valkey_ko.md`, `db-monitoring-feature-matrix_ko.md`, `db-monitoring-collector-sources_ko.md`.
