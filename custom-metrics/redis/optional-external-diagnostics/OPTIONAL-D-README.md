# 옵트인(D) 외부 진단 수집기 — valkey_external_diag.py

상태: **스크립트 작성 완료 / 기본 배포 제외(D)**. 기본 번들·YAML·배포 매니페스트 어디에서도
이 스크립트를 참조하지 않으며, `--enable` 없이는 소켓조차 열지 않는다(종료코드 3).
사용자가 명시적으로 추가·활성화할 때만 동작한다. 실 서비스 실행/배포는 별도 승인 사안이다.

본 문서는 매트릭스의 D 셀 `d_requirements` 9개 필드를 그대로 서술한다.

---

## 1. collects_and_diagnoses — 무엇을 수집하고 무엇을 진단하는가

| 섹션 | 명령 | 대표 메트릭 | 진단 가치 |
|---|---|---|---|
| latency | `LATENCY LATEST`, 이벤트별 `LATENCY HISTORY` | `valkey_diag_latency_event_last_ms`, `_latency_event_max_ms`, `_latency_history_samples`, `_latency_history_max_ms`, `_latency_history_sum_ms`, `_latency_history_span_seconds` (라벨 `item=<event>`), `_latency_events` | 어느 내부 이벤트(fork/expire/aof-write/command 등)가 스파이크를 만들었는지, 1회성인지 반복인지. INFO·CW·exporter 기본에 없는 정보. |
| clients | `CLIENT LIST` (`--client-list` 필요) | `_clients_scraped`, `_clients_max_{age,idle}_seconds`, `_clients_max_{qbuf,omem,tot_mem}_bytes`, `_clients_max_multi_queued`, `_clients_max_watched_keys`, `_clients_sum_{tot_mem,omem}_bytes`, `_clients_over_omem_threshold`, `_clients_distinct_{last_cmds,names}`, 상위 5 `_clients_by_{last_cmd,flag}`(+ allowlist 지정 시 `_clients_by_name`) | "메모리/출력버퍼를 점유하는 쪽이 어느 유형의 커넥션인가", MULTI·WATCH 적체, 유휴 커넥션 누수. |
| acl | `ACL LOG <n>` | `_acl_log_entries`, `_acl_log_distinct_users`, `_acl_log_max_age_seconds`, 상위 5 `_acl_log_by_reason`, `_acl_log_by_context` | INFO의 `acl_access_denied_*` 누적 카운터로는 알 수 없는 "거부 사유(auth/command/key/channel)와 발생 컨텍스트". |
| config | `CONFIG GET` (17개 파라미터 allowlist) | `_config_value{item=<param>}`, 비숫자 값은 `_config_info{item=<param>__<value>}` | 설정 드리프트(노드 간 maxmemory-policy/maxclients/appendonly 불일치) 탐지. |

운영 플래그: `valkey_diag_cap_{latency,clients,acl,config}` = 해당 섹션 수집 성공 여부(0/1).
섹션은 서로 격리되어, 한 섹션이 ACL/ElastiCache 제한·프로토콜 오류로 실패해도
`cap_*=0` + stderr `degraded` 경고만 남고 다른 섹션 결과는 보존된다.

**노출하지 않는 것**: 키 이름·값, 클라이언트 IP(`addr`/`laddr`), ACL username 원문, 호스트명.
라벨은 사용자가 지정한 `--alias`와 집계용 `item`만 사용한다(개수·최대·합계만 노출).

라벨 정책(리드 코드리뷰 반영): 문자 치환(`_san`)은 **익명화가 아니라 형식·카디널리티 가드**다.
따라서 애플리케이션이 자유롭게 정하는 `CLIENT LIST` 의 `name=` 은 기본적으로 라벨로 내보내지
않고 **distinct 개수만** 집계한다. 운영자가 `--name-allowlist app-writer,batch` 로 명시한 이름만
라벨이 되고, 그 외는 `item="other"`(이름 없음은 `"unnamed"`)로 합산된다. `cmd=` 는 엔진이
정의한 명령명 열거값이므로 형식 검증(`^[a-z][a-z0-9_.-]{0,31}$`) 후 라벨로 쓰고, 형식 밖은
`other` 로 치환한다. 모든 라벨 값은 Prometheus 텍스트 포맷 규칙대로 이스케이프된다.

왜 Lua 상시 수집기로 못 하는가: 위 4개 명령은 모두 `NOSCRIPT` 플래그라 `redis_exporter --script`
경로(`custom-metrics/redis/redis-custom-metrics.lua`)에서 호출이 구조적으로 불가능하다.
근거: valkey 8.1 `src/commands/{latency-latest,latency-history,client-list,acl-log,config-get}.json`.

## 2. script_path

`custom-metrics/redis/optional-external-diagnostics/valkey_external_diag.py`
(양 repo 동일 바이트. 표준 라이브러리만 사용 — 추가 패키지 없음, RESP2 직접 구현.)

테스트: `scripts/tests/test_valkey_external_diag.py` (주입형 mock 트랜스포트, 실 Redis 미접속),
묶음 실행 `scripts/tests/run-valkey-offline-tests.sh`.

## 3. enable — 활성화 방법

```bash
# 1) 기본: latency + acl + config (CLIENT LIST 제외)
python3 custom-metrics/redis/optional-external-diagnostics/valkey_external_diag.py \
  --enable --host <node-endpoint> --port 6379 --alias cache-a \
  --timeout 2 --deadline 20 --max-events 8 \
  --output /var/lib/node_exporter/textfile/valkey_diag.prom

# 2) 클라이언트 점유 분석까지 (고비용 — 조사 기간에만)
...  --enable --client-list --max-rows 200 --omem-warn-bytes 1048576 \
     --name-allowlist app-writer,batch-loader
```

* `--timeout` 은 **읽기 1회** 상한, `--deadline` 은 **실행 전체**(단조시계) 상한이다. 둘은 별개이며
  데드라인이 지나면 그 뒤로는 바이트를 전송하지 않고 연결을 닫는다.

* `--enable` 필수. 없으면 **소켓을 열지 않고** 종료코드 3.
* 다중 노드는 `--host`/`--alias`를 쌍으로 반복(최대 5개, `HARD_TARGETS_MAX`).
* 주기 실행은 cron/systemd timer + node_exporter textfile collector 조합을 권장(아래 6·7항).

## 4. disable — 비활성화 방법

cron/timer 항목 삭제 또는 `--enable` 제거. 배포물에서 파일을 지울 필요도 없다
(기본 상태 자체가 "참조 0건"). 생성된 textfile(`*.prom`)을 삭제하면 지표도 사라진다.
이 스크립트는 서버 상태를 바꾸지 않으므로 롤백 작업이 없다(읽기 전용, 7항 참조).

## 5. default_off_reason — 기본 제외 이유

1. **비용 구조가 상시 수집에 맞지 않음**: `CONFIG GET`은 파라미터당 1 왕복(17회),
   `LATENCY HISTORY`는 이벤트당 1 왕복(최대 8~16회)으로, 1회 실행이 최대 ~40 왕복이다.
   상시 15초 스크레이프에 넣으면 왕복 수가 기본 수집기(INFO 1회) 대비 수십 배가 된다.
2. **`CLIENT LIST`는 O(커넥션 수)** 이고 단일 응답이 수 MB까지 커질 수 있다(응답 4 MiB 상한으로 차단).
   커넥션이 많은 노드에서는 직렬화 중 이벤트 루프를 점유한다.
3. **권한 요구**: `ACL LOG`·`CONFIG GET`·`CLIENT LIST`는 ADMIN 성격 권한이 필요하고
   ElastiCache 등 관리형에서는 거부될 수 있다(거부 시 `cap_*=0`으로 degrade).
4. 평시 가치가 낮다 — 장애·조사 구간에서만 해석 가치가 커지는 "사후 추적" 지표다.

즉 D 표시는 미구현/미확인이 아니라 **작성·테스트 완료 후 기본 적용 보류**를 뜻한다.

## 6. load_source — 부하 원인과 예상 부하

| 원인 | 비용 | 예상 부하(상한 설정 기준) |
|---|---|---|
| `CONFIG GET` 17회 | 파라미터당 1 왕복, 각 O(1) | 왕복 17회, 응답 수백 바이트 |
| `LATENCY LATEST` 1회 + `HISTORY` N회 | O(이벤트 수), 각 O(샘플 수 ≤160) | 왕복 ≤1+8(기본) / ≤1+16(하드 상한) |
| `ACL LOG <n>` 1회 | O(n), n ≤ `--max-rows`(기본 200) | 왕복 1회, 응답 수십 KB |
| `CLIENT LIST` 1회(옵트인) | **O(커넥션 수)**, 서버측 문자열 생성 | 왕복 1회, 응답 최대 4 MiB에서 절단 |

기본 조합(latency+acl+config)은 실행당 왕복 ~26회, 서버 CPU 점유는 모두 O(1)~O(작은 n)이다.
`--client-list`를 켜면 커넥션 수에 비례한 단발 부하가 추가된다.

## 7. interval — 권장 주기

* 기본 조합: **10~15분**. 15초·1분 스크레이프 대열에 넣지 않는다.
* `--client-list` 포함: **15~60분**, 또는 장애 조사 기간 한정 수동 실행.
* 설정 드리프트(config 섹션)만 필요하면 1시간 이상도 충분하다.

## 8. scope — 적용 범위

* 대상 노드 **최대 5개**(`HARD_TARGETS_MAX`) — 전 노드 상시 수집용이 아니라
  프라이머리/의심 노드 표본 수집용이다.
* 읽기 전용 명령 allowlist 밖의 명령은 전송 자체가 거부된다(예외).
  거부 대상 예: `CONFIG SET`, `LATENCY RESET`, `CLIENT KILL`, `CLIENT PAUSE`,
  `ACL SETUSER`, `DEBUG *`, `FLUSHALL/FLUSHDB`, `SHUTDOWN`, `BGSAVE`, `KEYS`, `SCAN`, `MEMORY USAGE`.
* 키 공간 접근 0건이므로 데이터 유출·변경 경로가 없다.
* 엔진 범위: Valkey 전 버전 및 Redis 프로토콜 호환 엔진. 관리형(ElastiCache)에서는
  일부 섹션이 권한으로 막힐 수 있고, 그 경우 `cap_*=0`으로 표시된다.

## 9. timeout_and_guards — 타임아웃과 보호장치

하드 상한(CLI로 더 크게 올릴 수 없음):

| 상수 | 값 | 역할 |
|---|---|---|
| `HARD_TIMEOUT_MAX` | 10.0초 | 소켓 타임아웃 상한(기본 `--timeout 2`) |
| `HARD_ROWS_MAX` | 1000행 | `CLIENT LIST`/`ACL LOG` 집계 행 상한(기본 200) |
| `HARD_TARGETS_MAX` | 5노드 | 1회 실행 접속 노드 수 |
| `HARD_REPLY_BYTES_MAX` | 4 MiB | 응답 1건 바이트 상한 초과 시 중단 |
| `HARD_EVENTS_MAX` | 16 | `LATENCY HISTORY` 조회 이벤트 수(기본 8) |
| `HARD_DEADLINE_MAX` | 60.0초 | 실행 전체 시간 상한(기본 `--deadline 20`, 단조시계 기준) |
| `HARD_DEPTH_MAX` | 8 | RESP 중첩 배열 깊이 상한(재귀 폭주 차단) |
| `TOP_N` | 5 | 상위 N 집계 — 라벨 카디널리티 가드 |

추가 보호장치:
* 명령 allowlist(`COMMAND_ALLOWLIST`) + `CONFIG GET` 파라미터 allowlist(17개).
* 이벤트 이름 정규식 `^[a-z0-9-]{1,32}$` 통과분만 `LATENCY HISTORY` 호출(명령 주입 차단).
* 라벨 값 새니타이즈(`_san`, 길이 절단) — 카디널리티·형식 오염 방지.
* 섹션 단위 격리 — 실패는 `cap_*=0` + stderr 경고로만 전파, 프로세스는 정상 종료.
* `--output` 은 임시파일 + `os.replace` 원자적 교체 — 스크레이프 중 반쪽 파일을 읽지 않는다.
* `--enable` 게이트 — 미지정 시 소켓 미개방, 종료코드 3.
* **fail-closed 연결 처리**: 소켓 타임아웃·절단 응답·프로토콜 오류가 한 번 발생하면 응답 경계가
  어긋나므로(desync) 그 연결을 즉시 닫고, 이후 명령은 바이트 전송 없이 `DiagError` 로만 응답한다.
  권한 거부(`-NOPERM`)처럼 **완전히 읽은 에러 응답은 desync 가 아니므로** 연결을 유지한다.
  섹션 도중 연결이 폐기되면 부분 성공을 신뢰로 올리지 않고 `cap_*=0` 으로 내린다.
* RESP 입력 검증: 음수/비숫자 길이, 응답 바이트 상한 초과 길이, 중첩 깊이 초과를 모두 거부.
* 라벨 값 이스케이프(`esc_label`) — `--alias` 등 사용자 입력으로 출력 행을 주입할 수 없다.

## 검증 상태

`scripts/tests/test_valkey_external_diag.py` **55케이스 전원 통과**(P1 RESP2 파서 / P2 allowlist·거부 /
P3 집계·라벨 정책 / P4 섹션 격리·degrade / P5 CLI 가드·출력 / P6 소스 정적 검사·기본 배포 제외 /
P7 리뷰 반영 하드닝: 라벨 이스케이프·하드 데드라인·RESP 길이·깊이 검사·desync fail-closed).
상시 Lua 수집기 테스트 43케이스와 합쳐 `scripts/tests/run-valkey-offline-tests.sh` 로 98케이스 전원 통과.
모두 주입형 mock 트랜스포트 기반의 **오프라인·정적 검증**이며, 실 Redis/Valkey·AWS 접속 검증은 아니다.
