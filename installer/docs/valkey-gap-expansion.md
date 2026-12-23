# Valkey/Redis 커스텀 메트릭 공백·보완 확장 (2026-10-14)

## 현재 수집기 적용 상태

**현재 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd` (2026-10-15).** 코드·파일의 정적 대조이며 실제 DB·Exporter 실행, AWS/Kubernetes 배포, 부하·비용 측정 완료를 뜻하지 않는다.

이 문서는 기존 확장 분석과 현재 구현 경계를 함께 제공한다. 아래의 격리 클론 경로·행 번호·테스트 로그는 **2026-10-14 분석 당시 근거**이며 현재 저장소에서 다시 실행한 결과가 아니다. 최신 기능 설명은 [문서 목차](db-monitoring-document-index_ko.md), 최종 코드 변경 범위는 [COLLECTOR_SYNC_NOTES](../custom-metrics/COLLECTOR_SYNC_NOTES_ko.md)를 따른다.

### Valkey/Redis: 클러스터 상태 토큰 교정

`redis/redis-custom-metrics.lua`는 CLUSTER NODES의 쉼표 구분 flags를 정확한 토큰으로 읽는다. `fail?`을 `fail`에 섞어 세지 않는다.

| 최종 `redis_script_values{key="..."}` 키 | 의미 |
|---|---|
| `cluster_nodes_fail_flagged` | 정확한 `fail` 토큰을 가진 FAIL 노드 수 |
| `cluster_nodes_pfail_flagged` | 정확한 `fail?` 토큰을 가진 PFAIL 노드 수 |
| `cluster_nodes_handshake_flagged` | 정확한 `handshake` 토큰을 가진 노드 수 |
| `cluster_myself_migrating_slots` / `cluster_myself_importing_slots` | myself 노드의 진행 중 슬롯 수 집계 |

출력은 **상태별 집계**이며 개별 노드 ID나 슬롯→노드 매핑을 보존하는 기능이 아니다. 비클러스터, 명령 거부, known_nodes 상한 64 초과 시 기존 보호 동작을 유지한다. `cap_cluster_nodes=0`/지표 부재를 정상 상태 0으로 오해하지 않는다.

실행 파일은 단일 Lua이고 tier YAML은 카탈로그다. 아래 2026-10-14의 PASS 수·시계열 수·라인 번호는 당시 fixture 기록이며 최종 결과 수치로 재사용하지 않는다. 새 FAIL/PFAIL/handshake fixture는 `scripts/tests/test_redis_lua_metrics.py`에 있으며 실 Redis/Valkey 엔진 검증과 구분한다.

[최신 Valkey 3계층 설명](engine-monitoring-3tier-narrative-valkey_ko.md)

---

작업 범위: 격리 클론 `advanced-review/production` · `advanced-review/workshop` 양쪽 동일 반영.
최초 분석 당시 실제 깃 소스는 참조·수정하지 않았다. 현재 반영 상태는 위 최종 적용 상태를 따른다.

**검증 성격 고지**: 아래 결과는 전부 **정적 소스 확인 + 오프라인/mock 실행** 검증이다.
실제 ElastiCache/Valkey 인스턴스, 실제 redis_exporter 컨테이너, 실제 Prometheus/AMP 에 대해서는
아무것도 실행하지 않았다. "실환경 검증 완료"가 아니다.

## 0. 1차 근거 (직접 열어 확인한 소스)

| 구분 | 출처 | 확인 내용 |
|---|---|---|
| 베이스 exporter 메트릭 카탈로그 | `oliver006/redis_exporter` **v1.62.0** `exporter/exporter.go:116`(metricMapGauges) / `:272`(metricMapCounters) / `:349`(metricDescriptions, 실제 태그 소스 fetch) | INFO 필드 → 메트릭 매핑 전수. 배포 이미지 태그는 `production/exporters/redis/deployment.yaml:67` 과 일치 |
| slowlog 수집 깊이 | `exporter/slowlog.go:4`(SLOWLOG LEN) `:9`(SLOWLOG **GET 1**) | 노출은 `slowlog_length`, `slowlog_last_id`, `last_slow_execution_duration_seconds` 3종뿐 |
| latency 수집 | `exporter/latency.go` (LATENCY LATEST/HISTOGRAM, 기본 활성 — `exporter.go:642` 에서 `ExcludeLatencyHistogramMetrics` 만 off 조건) | `redis_commands_latencies_usec{cmd}` 히스토그램이 기본 제공 |
| CONFIG 수집 | `exporter/exporter.go:501`~`:546` | CONFIG GET * 는 **항상** 실행. 단 `config_key_value`/`config_value` 노출은 `--include-config-metrics` 필요(본 저장소 미설정), `maxclients/maxmemory/io-threads` 3종만 무조건 게이지 |
| CLIENT LIST | `exporter/clients.go:99`, 게이팅 `exporter.go:671` | `--export-client-list` 필요(본 저장소 미설정), 노출 형태는 `redis_connected_clients_details` **연결 1개=시계열 1개**(고카디널리티) |
| Lua 스크립트 계약 | `exporter/lua.go:13`(`EVAL script 0 0` → `redis.StringMap`) `:17`(에러 시 `return err`) | 반환은 짝수 길이 평면 키/값, 값은 전부 ParseFloat 가능해야 하며 **스크립트가 에러를 올리면 스크레이프 전체가 실패(redis_up=0)** |
| 스크립트 호출 제한 | `valkey-io/valkey` 8.1 `src/script.c:554` (`CMD_NOSCRIPT` 만 차단) + `src/commands/*.json` 플래그 | 호출 가능: `INFO`, `SLOWLOG GET/LEN`(ADMIN이지만 NOSCRIPT 아님), `MEMORY STATS`(플래그 없음), `CLUSTER INFO/NODES`. 호출 불가(NOSCRIPT): `CONFIG GET`, `CLIENT LIST/INFO`, `LATENCY LATEST/HISTOGRAM` |
| INFO 필드 정의·단위 | Redis 공식 INFO 문서(필드별 설명 원문 확인) | `total_blocking_keys`(7.2), `watching_clients`/`pubsub_clients`(7.4), `evicted_clients`(7.0), `total/current_eviction_exceeded_time`(ms), `eventloop_duration_sum`(usec), `expired_subkeys` |
| CW 네이티브 네임스페이스 | `advanced-review/research/aws-redis-metrics.txt`(AWS/ElastiCache 메트릭 표 전문) | SlowLog·EventLoop·ReplicationBacklog·eviction-exceeded-time·blocking-keys·슬롯 마이그레이션 관련 **메트릭 없음**. `MemoryFragmentationRatio`, `Evictions`, `SaveInProgress`, `ReplicationLag/Bytes`, `BlockedConnections`, `DB0AverageTTL`, `CurrVolatileItems` 등은 존재 |
| 저장소 배선 | `production/deploy.sh:1841`(ConfigMap) `:1877`(`--script=`) `:1884`(`--check-key-groups` = config.yaml 지정 시에만), `workshop/deploy-all.sh:1562`, `workshop/helm-charts/redis-exporter/values.yaml:97`(script.configmap/keyname) | 두 저장소 모두 **단일 Lua 파일 1벌**을 마운트 → 본 작업은 그 파일만 고쳐도 양쪽에 반영됨(배포 스크립트 수정 불필요) |

## 1. 작업 A — 기존 커스텀 항목 재분류

변경 전 `custom-metrics/redis/redis-custom-metrics.lua`(HEAD) 는 INFO 3회 호출로 5종을 노출했다.

| 기존 키 | 현재 어디서 수집되나 | 판정 | 근거 |
|---|---|---|---|
| `used_cpu_sys_main_thread_seconds`, `used_cpu_user_main_thread_seconds` (HEAD lua:21-25) | **exporter 기본**이 동일 INFO 필드를 이미 노출: `exporter.go:290` → `redis_cpu_sys_main_thread_seconds_total` / `..._user_...` | **중복(duplicate)** — target/definition/unit/time-semantics/scope 전부 일치 | exporter metricMapCounters 직접 확인 |
| `used_cpu_*_io_thread*_seconds` (동일 루프) | exporter 맵에 io-thread CPU 필드 없음, CW 는 `EngineCPUUtilization`(엔진 전체 CPU%) | **공백형** (단, 해당 INFO 필드를 노출하는 엔진 버전에서만 값이 생김) | exporter.go:272~340 전수 확인 |
| `allocator_frag_ratio`, `allocator_frag_bytes` (HEAD lua:30-31) | **exporter 기본** `exporter.go:140,141` → `redis_allocator_frag_ratio`, `redis_allocator_frag_bytes`. CW 도 `AllocatorFragmentationRatio` 제공 | **중복** | 동일 |
| `mem_not_counted_for_evict_bytes` (HEAD lua:32) | **exporter 기본** `exporter.go:171` → `redis_mem_not_counted_for_eviction_bytes` | **중복** | 동일 |
| `dbN_expires_ratio` (HEAD lua:35-40) | **exporter 기본** `info.go:129,130` → `redis_db_keys` / `redis_db_keys_expiring` (비율은 PromQL 나눗셈), CW 는 `CurrItems`/`CurrVolatileItems` | **중복(파생)** — 단 "한 스크레이프 안에서 원자적으로 계산된 비율"이라는 time-semantics 차이는 있음 | 동일 |

결론: 기존 5종 중 4종이 베이스 exporter 기본 메트릭과 **중복**이다(기존 문서가 "커스텀만의 가치"로 설명해온 부분의 정정).
다만 **삭제는 하지 않았다** — `realtime.yaml`/`standard.yaml`/`docs/engine-monitoring-*valkey_ko.md` 가 이 키를 참조하고 있어
제거는 대시보드·문서 동반 수정이 필요한 별건이다. 중복이라는 라벨만 스크립트 주석과 본 문서에 명시했고,
신규 항목은 이 수치들을 **다시 만들지 않는다**.

## 2. 작업 B — 추가 후보 10+2건 판정

판정 기준: target+definition+unit+time-semantics+statistical-scope 전부 일치 → 중복. 비용 때문에 안 켠 것은 policy-choice.

| # | 후보 | 현재 수집 위치 | 부족한 점 | 판정 | 채택 |
|---|---|---|---|---|---|
| 1 | keyspace notification 지연 | 서버 측 어디에도 없음. 관련 수치는 `pubsub_channels`(exporter.go:222 영역), `notify-keyspace-events` 설정은 exporter `--include-config-metrics` 로 노출 가능하나 **미설정** | "알림 전달 지연"을 계산할 서버 측 필드가 INFO/CW/exporter 전체에 존재하지 않음(소비자 지연은 애플리케이션 영역) | **수집 불가** + 설정 노출은 **policy-choice**(exporter 플래그 미사용) | ✗ (대신 구독자 수 `pubsub_clients`/`watching_clients` 를 공백형으로 채택) |
| 2 | slow log 명령/클라이언트 IP 귀속 | exporter `slowlog.go:4,9` — LEN + **GET 1** 만. CW: slowlog 메트릭 없음(로그 딜리버리는 로그 경로) | 건수·마지막 1건 지속시간만 있고 "어느 명령이 몇 건/몇 클라이언트에 몰렸나"가 없음 | **보완형** | ✓ 집계만(명령 상위 3종, 클라이언트는 개수·최다 점유 건수. IP 라벨 미노출) |
| 3 | 메모리 단편화 slab별 분포 | `mem_fragmentation_ratio`·`allocator_*`(exporter.go:140-167) 전부 기본 노출, CW `MemoryFragmentationRatio`·`AllocatorFragmentationRatio` | jemalloc bin/slab 단위 분포는 `MEMORY MALLOC-STATS`(대용량 텍스트, 관리형 제한) 외 경로가 없고 Prometheus 집계 계약과도 안 맞음 | 단편화 비율 자체는 **중복**, slab 분포는 **수집 불가(비채택)** | ✗ → 대체로 `MEMORY STATS` 기반 해시테이블 오버헤드/키당 바이트(공백형) 채택 |
| 4 | 복제 백로그 버퍼 압박도 | exporter 기본: `repl_backlog_history_bytes`(exporter.go:231), `master_repl_offset`, `connected_slave_offset_bytes`(metricDescriptions), `mem_total_replication_buffers`. CW `ReplicationLag`(초)·`ReplicationBytes` | "부분 재동기화 여유가 바이트로 얼마 남았나"는 메트릭 간 조인이 필요하고 복제본 탈락 시 시계열이 사라져 계산 불가 | **보완형**(원시 수치 재노출 없이 파생만) | ✓ |
| 5 | 클러스터 슬롯 마이그레이션 상태 | exporter: CLUSTER INFO 파생(`cluster_slots_ok/fail`, `known_nodes`) — `exporter.go:629`. CW: 슬롯 마이그레이션 메트릭 없음 | migrating/importing 슬롯 수는 CLUSTER NODES 만 알고, 어디서도 수집되지 않음 | **공백형** | ✓ (`cluster_enabled:1` + 노드 수 ≤64 가드) |
| 6 | client-output-buffer-limit 도달 카운트 | exporter: `client_recent_max_output_buffer_bytes`(현재 최댓값)만. CW: 해당 카운터 없음 | 실제로 **끊긴 횟수**(`evicted_clients`, maxmemory-clients/OBUF 한계)가 어디에도 없음 | **공백형** | ✓ `evicted_clients_total`(+`evicted_scripts_total`) |
| 7 | Lua 스크립트 실행시간 분포 | exporter 기본: `redis_commands_duration_seconds_total{cmd="eval"}`/`redis_commands_total{cmd}` + `redis_commands_latencies_usec{cmd}` 히스토그램(latency.go, 기본 활성) | 명령별 지연 분포라는 target/unit/scope 가 그대로 일치 | **중복** | ✗ (LATENCY 계열은 NOSCRIPT 라 Lua 로 재구현도 불가 — exporter 경로가 유일하고 충분) |
| 8 | 만료키: active-expire 지연 vs lazy expire | exporter 기본: `expired_keys_total`, `expired_stale_percentage`, `expired_time_cap_reached_total`, `db_keys_expiring`, `db_avg_ttl_seconds`. CW `Reclaimed`, `DB0AverageTTL`, `CurrVolatileItems` | active/lazy **분리 카운터가 엔진 INFO 자체에 없음** → 분리는 수집 불가. 해시필드 TTL 이벤트(`expired_subkeys`)는 exporter 맵에 없음 | 분리는 **수집 불가**, `expired_subkeys` 는 **공백형** | 부분 ✓ (`expired_subkeys_total`) |
| 9 | RDB/AOF 저장 소요시간·최종저장 경과시간 | exporter 기본: `rdb_last_bgsave_duration_sec`, `rdb_current_bgsave_duration_sec`, `rdb_last_save_timestamp_seconds`(exporter.go:191 → 경과시간은 `time()-ts`), `aof_last_rewrite_duration_sec`(:202), `latest_fork_usec`(:221). CW `SaveInProgress` | 추가로 필요한 수치가 없음 | **중복** | ✗ |
| 10 | 블로킹 클라이언트(BLPOP 등) 상세 | exporter 기본 `blocked_clients`(exporter.go:124), CW `BlockedConnections` | 개수만 있고 "몇 개 키에 걸려 있나/WATCH·pubsub 대기 규모"가 없음. 클라이언트 단위 상세는 CLIENT LIST(NOSCRIPT, 고카디널리티) → Prometheus 계약 밖 | **공백형**(집계 범위 지표), 클라이언트 단위 상세는 **ai-agent/tools 온디맨드 레이어 역할** | ✓ `blocking_keys_total`, `blocking_keys_on_nokey_total`, `watched_keys_total`, `watching_clients`, `pubsub_clients` |
| +11 | 이벤트루프 포화(추가 발굴) | exporter 맵에 `eventloop_cycles`/`eventloop_duration_sum`/`instantaneous_eventloop_*` 없음. CW 는 `EngineCPUUtilization`(CPU 백분율) | 싱글스레드 엔진의 "루프 1회 평균 소요(usec)"는 CPU% 와 정의·단위가 다르고 어디에도 없음 | **공백형** | ✓ 4종 |
| +12 | maxmemory 초과 체류시간(추가 발굴) | exporter 맵 없음. CW `DatabaseMemoryUsagePercentage`/`Evictions` 는 순간값/건수 | "used_memory 가 maxmemory 를 넘긴 상태로 머문 시간(ms)"이 없음 | **공백형** | ✓ `eviction_exceeded_time_total_ms` / `_current_ms` |
| +13 | 키스페이스 메타데이터 오버헤드(추가 발굴) | exporter `memory_used_overhead_bytes`(총합)까지. MEMORY STATS 의 `overhead.hashtable.*`, `keys.bytes-per-key` 는 어디에도 없음 | "데이터는 그대로인데 메모리가 는다"를 해시테이블 오버헤드/키당 바이트로 분리할 수 없음 | **공백형** | ✓ 3종(MEMORY STATS 1회, 키 순회 없음) |

## 3. 구현 (두 클론 동일)

편집 파일(양쪽 동일):
- `custom-metrics/redis/redis-custom-metrics.lua` — 재작성(기존 5종 키는 하위호환 유지)
- `custom-metrics/redis/realtime.yaml` / `standard.yaml` / `deep.yaml` — 신규 항목 카탈로그 추가(라벨 명시)
- `scripts/tests/test_redis_lua_metrics.py`, `scripts/tests/run-valkey-offline-tests.sh` — 오프라인 테스트 신규

배포 스크립트(`deploy.sh`, `deploy-all.sh`, helm values)는 **수정하지 않았다** — 두 저장소 모두 동일 Lua 파일 1벌을
ConfigMap 으로 마운트하므로 파일 수정만으로 반영된다(블라스트 반경 최소화).

신규 노출 키(전부 `redis_script_values{key="…"}`, 집계값만):

| 섹션(lua 라인) | 키 | 라벨 |
|---|---|---|
| `:113` INFO clients | `blocking_keys_total`, `blocking_keys_on_nokey_total`, `watched_keys_total`, `watching_clients`, `pubsub_clients` | 공백형 |
| `:123` INFO stats | `evicted_clients_total`, `evicted_scripts_total`, `eviction_exceeded_time_total_ms`, `eviction_exceeded_time_current_ms`, `expired_subkeys_total`, `eventloop_cycles_total`, `eventloop_duration_usec_total`, `eventloop_cycles_per_sec`, `eventloop_duration_usec_avg` | 공백형 |
| `:138` INFO replication 파생 | `repl_max_slave_lag_bytes`, `repl_backlog_pressure_ratio`(>1 이면 부분 재동기화 불가 구간), `repl_backlog_margin_bytes` | 보완형 |
| `:162` SLOWLOG GET ≤32 | `slowlog_sampled_entries`, `slowlog_max_duration_usec`, `slowlog_sum_duration_usec`, `slowlog_distinct_cmds`, `slowlog_cmd_entries_<상위3>`, `slowlog_distinct_clients`, `slowlog_top_client_entries`, `cap_slowlog` | 보완형 |
| `:227` MEMORY STATS | `mem_overhead_hashtable_bytes`, `mem_overhead_hashtable_share`, `mem_bytes_per_key`, `cap_memory_stats` | 공백형 |
| `:267` CLUSTER INFO/NODES | `cluster_myself_migrating_slots`, `cluster_myself_importing_slots`, `cluster_nodes_fail_flagged`, `cluster_nodes_pfail_flagged`, `cluster_nodes_handshake_flagged`, `cap_cluster_nodes` | 공백형, 상태별 집계 |
| `:82` | `script_info_ok` | 수집 자기진단 |

### 안전 설계 (전부 코드로 강제)
- **read-only 전용**: 호출 명령은 `INFO`, `SLOWLOG GET`, `MEMORY STATS`, `CLUSTER INFO`, `CLUSTER NODES` 다섯 뿐.
  KILL/CONFIG SET/FLUSH/VACUUM 류 자동 조치 없음(report_only 유지). 정적 테스트(T8)가 이 집합을 고정한다.
- **KEYS·SCAN 모두 미사용**: 키스페이스 순회 명령이 0건이다(기존 exporter 의 `--check-key-groups` 는 그대로 config.yaml 명시 시에만 켜지는 opt-in, `deploy.sh:1884`).
- **상한**: `SLOWLOG GET 32`, 상위 명령 시계열 3종, `CLUSTER NODES` 는 `cluster_known_nodes ≤ 64` 일 때만, INFO 는 1회(기존 3회에서 통합 → 호출 수 감소).
- **타임아웃 대응**: Lua 는 단일 왕복이라 SQL 식 statement_timeout 이 없다. 대신 상한 + O(1)~O(32) 명령만 사용해
  스크립트 실행 시간을 유계로 묶었고(엔진 싱글스레드 점유 최소화), `busy-reply-threshold`(기본 5s)에 걸릴 연산을 넣지 않았다.
- **장애 격리**: `exporter/lua.go:17` 때문에 스크립트 에러는 **스크레이프 전체 실패(redis_up=0)** 를 유발한다.
  따라서 INFO 외 모든 명령은 `redis.pcall` + `pcall` 2중 보호이고, 거부/부재 시 `cap_*=0` 으로 degrade 하며
  나머지 INFO 기반 지표는 계속 나온다. ElastiCache 가 특정 명령을 제한하더라도 수집 전체가 죽지 않는다.
  (ElastiCache 제한 명령 공식 목록은 문서 페이지가 JS 렌더링이라 **직접 확인 실패** → 런타임 자기진단 플래그로 설계했다.)
- **값 계약 준수**: 모든 값은 숫자 문자열로 포맷(`NaN/Inf` 차단, 정수는 절삭) — ParseFloat 실패로 스크레이프가 죽는 경로 제거.
- **저카디널리티**: 1 인스턴스당 신규 시계열 ≈ 30종(클러스터 포함 ~34종), 라벨은 `key` 하나. 엔트리 덤프·IP·키 이름 미노출.
- **레이어 분리**: 개별 slowlog 엔트리 원문, 클라이언트 IP/명령, 키 단위 메모리 등 **상세 증거는 Prometheus 가 아니라
  `ai-agent/tools` 온디맨드 레이어** 담당. 본 변경은 집계 신호만 제공한다.

## 4. 오프라인 테스트

`scripts/tests/test_redis_lua_metrics.py` — Lua 런타임(lupa, Lua 5.4)에서 실제 스크립트를 실행하고
`redis.call/pcall` 을 고정 INFO/SLOWLOG/MEMORY STATS/CLUSTER NODES 픽스처로 교체한다. 네트워크·AWS·kubectl 미사용.

검사 항목: exporter 계약(짝수 길이·숫자 전용·키 유일), INFO 1회 통합, cluster 게이트, 신규 지표 값,
파생식(백로그 압박/슬로우로그 집계), 상한·카디널리티 가드, 노드 수 가드, 명령 거부 시 degrade,
INFO 실패 시 안전 종료, 금지 명령 정적 검사, tier YAML 배선.

실행 로그(production 클론, 동일 스크립트로 workshop 클론도 PASS 22/FAIL 0):

```
== T1 비클러스터 기본 경로
  PASS  T1: exporter 계약(짝수 길이 80, 값 전부 float 파싱 가능, 키 유일)
  PASS  T1 호출 명령 = ['INFO', 'MEMORY STATS', 'SLOWLOG GET'] (INFO 1회 통합, 키스페이스 순회 없음)
  PASS  T1 INFO 호출 1회
  PASS  T1 cluster_enabled:0 → 클러스터 지표 미수집
== T2 신규 공백형 지표 값
  PASS  T2 공백형 지표 16종 값 일치
  PASS  T2 mem_overhead_hashtable_share = 51200/1048576 (0.048828)
== T3 보완형 파생 지표 (복제 백로그 압박도 / SLOWLOG 귀속)
  PASS  T3 복제 백로그: max_lag=61000, margin=339000, pressure=0.152500
  PASS  T3 SLOWLOG 집계: 엔트리 5, max 150000us, distinct cmd 4, 클라이언트 2(IP 미노출)
  PASS  T3 클라이언트 IP 가 키/라벨로 노출되지 않음
== T4 상한/카디널리티 가드
  PASS  T4 SLOWLOG GET 샘플 상한 = 32 (<=32)
  PASS  T4 상위 명령 시계열 3종 (<=3)
  PASS  T4 총 시계열 40종 (저카디널리티 유지)
== T5 클러스터 경로
  PASS  T5: exporter 계약(짝수 길이 88, 값 전부 float 파싱 가능, 키 유일)
  PASS  T5 migrating=1, importing=1, fail 플래그 노드=1
  PASS  T5 known_nodes=500 > 상한 64 → CLUSTER NODES 생략, cap_cluster_nodes=0
== T6 명령 거부 시 degrade (ElastiCache 제한 가정)
  PASS  T6: exporter 계약(짝수 길이 58, 값 전부 float 파싱 가능, 키 유일)
  PASS  T6 거부된 수집기는 cap_*=0, INFO 기반 지표는 정상 유지 (29종)
  PASS  T6 부분 실패가 다른 지표를 죽이지 않음
== T7 INFO 실패 시
  PASS  T7 INFO 실패 → script_info_ok=0 만 반환(에러 없이 종료, redis_up 보존)
== T8 금지 명령 정적 검사
  PASS  T8 호출 명령 = [('CLUSTER', 'INFO'), ('CLUSTER', 'NODES'), ('INFO', None), ('MEMORY', 'STATS'), ('SLOWLOG', 'GET')] (허용 집합 내)
  PASS  T8 금지 명령(KEYS/SCAN/CONFIG/CLIENT/LATENCY/DEBUG/쓰기) 미사용
== T9 tier YAML 카탈로그 배선
  PASS  T9 신규 키 전부 tier YAML 에 카탈로그됨 (44종 확인)

결과: PASS 22 / FAIL 0
OK: Valkey Lua 오프라인 테스트 전원 통과 (정적/mock 검증)
```

## 5. 한계 · 미검증 (그대로 보고)

1. **실환경 미검증**: 실제 ElastiCache/Valkey, 실제 redis_exporter v1.62.0 컨테이너, 실제 Prometheus 스크레이프를
   한 번도 실행하지 않았다. 지표가 실제로 노출되는지는 미확인이다.
2. **ElastiCache 제한 명령 공식 목록 미확인**: AWS 문서 페이지가 JS 셸이라 본문 확보 실패. `SLOWLOG`/`MEMORY STATS`/
   `CLUSTER NODES` 가 관리형에서 허용되는지는 **런타임 `cap_*` 플래그로 자기진단**하도록 설계했을 뿐 확인된 사실이 아니다.
3. **Lua 버전 차이**: 테스트 런타임은 Lua 5.4(lupa), Redis/Valkey 내장은 5.1 이다. 5.1/5.4 양쪽에서 동일 동작하도록
   `%d` 포맷 전 명시적 절삭 등을 적용했으나, 엔진 내장 인터프리터에서의 실행은 미검증이다.
4. **엔진 버전 의존**: `total_blocking_keys`(7.2+), `watching_clients`/`pubsub_clients`(7.4+), `evicted_scripts`,
   `expired_subkeys`, `eventloop_*` 는 구버전에 없으면 해당 키가 조용히 빠진다(에러 없음, no-data).
5. **중복 키 제거 미수행**: 기존 4종 중복 키는 참조처(tier yaml·docs) 동반 수정이 필요해 삭제하지 않았다 — 별건 승인 대상.
6. **후속 미반영**: Grafana 패널, 알림 규칙(`alerting/`), `metric-action-catalog.yaml` 확장은 이번 범위 밖이다
   (`custom-metrics/README-extension-workflow.md` [4][5] 단계).
7. **tier YAML 사전 drift**: `realtime/standard/deep.yaml` 은 이번 작업 **이전부터** 두 클론 간 주석이 서로 달랐다.
   신규 블록은 양쪽 동일하게 추가했고, 기존 주석 drift 는 정보 손실을 피하려고 건드리지 않았다.
