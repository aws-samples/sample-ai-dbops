# Oracle 자체관리 환경: 최종 수집기와 Diagnostics Pack 경계

> **최종 코드 기준**: PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` / WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`. **문서 개정**: 2026-10-15 18:05 KST. `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`와 최종 SQL·수집기 입력·배포 참조를 대조했다. 정적 확인이며 실제 DB 실행·Exporter 수신·배포·부하/비용 실측 증거는 없다.

대상은 EC2 자체설치·온프레미스·타 클라우드 Oracle이다. RDS Oracle의 Database Insights/PI를 이 환경의 기본 기능으로 간주하지 않는다. ODB@AWS도 RDS용 PI 경로와 구분한다. 자체관리 호스트의 CloudWatch Agent나 별도 OS 모니터링 가능성까지 부정하지 않는다.

## 1. 권장 구성: 공식 nonaws 파일을 필요한 경우에만 명시적으로 연결

신규 Oracle exporter 구성은 공식 exporter용 `custom-metrics/oracle/official/nonaws.yaml`을 우선 검토한다. community exporter를 유지한다면 `custom-metrics/oracle-nonaws-custom-metrics.yaml`을 사용한다. **동일 SQL을 두 exporter로 중복 수집하지 않는다.** 두 파일은 각각 단일 YAML 문서의 `metrics` 목록이며 같은 10개 context, SQL, 라벨·값 계약을 가진다.

두 nonaws 파일 모두 기본 realtime/standard/deep 배포에 연결되지 않는다. PRODUCTION 기본 배포는 `oracle/official/{realtime,standard,deep}.yaml`을 렌더링·마운트한다. WORKSHOP은 central-sync.sh 게시 경로를 확인했지만 deploy-all.sh에서 Oracle 초기 workload 연결은 확인되지 않았다. 파일 존재가 배포 완료를 뜻하지 않으며, 기존 tier와 nonaws의 중복 context 의미도 비교한 뒤 필요한 것만 연결한다.

| nonaws context | 소스 / 실제 제공값 | 중요한 한계 |
|---|---|---|
| `active_sessions_by_wait` | V$SESSION의 wait_class/event별 활성 사용자 세션 count, 계측 SID 제외 | 순간 스냅샷. PI AAS 또는 실제 CPU 시간 아님 |
| `sessions_summary` | 활성·CPU 분류·blocked 수, 최대 blocked wait, 총 사용자 세션 | `cpu_sessions`는 wait_class NULL 기준의 코드 분류. CPU 실측값 아님 |
| `wait_events_total` | V$SYSTEM_EVENT 누적 대기 상위 30 event | 누적 대기와 최근 AAS를 혼동하지 않음 |
| `wait_class_summary` | Idle 제외 wait class별 누적 횟수·시간 | `rate`와 기간·reset 해석 별도 |
| `top_sql_by_time` | V$SQL, sql_id/plan_hash_value별 합산, 누적 elapsed 상위 20 | 최근 구간 delta 순위·SQL 전문·모든 실행 이력 아님 |
| `top_sql_by_io` | V$SQL, sql_id별 disk reads 상위 20 | 캐시 수명과 top-N 교체 영향 |
| `sysstat_counters` | V$SYSSTAT allowlist 누적 값 | 통계별 단위 확인 필요 |
| `redo_log_status` | V$LOG 그룹 수·상태·bytes | 아카이빙 병목 자동 확정 아님 |
| `log_switches` | V$LOG_HISTORY 최근 1시간 전환 수 | 공식 파일 scrapeinterval=300s |
| `sql_plan_steps` | V$SQL_PLAN_STATISTICS_ALL 단계별 cost/cardinality/depth | 상위 5개 sql_id/child_number 대상. 전문 계획 이력/actual rows 저장 아님 |

공식 nonaws의 scrapeinterval은 세션 2개 10s, log_switches 300s, 나머지 60s이며 querytimeout은 10s다. community에는 공식 전용 scrapeinterval/querytimeout 필드를 넣지 않는다. Prometheus scrape_interval과 exporter 동작으로 주기를 설정한다. 하나의 scrape 입력에 모두 넣으면 context별 공식 주기와 같아진다고 가정하지 않는다.

## 2. DB 부하: AAS 새 구현보다 기존 스냅샷의 의미 확인이 우선

nonaws의 위 세션 2개뿐 아니라 기본 realtime에도 `rt_active_sessions_by_wait`, `rt_sessions_summary`가 있다. “활성 세션을 정량화할 방법이 아예 없다”거나 “새 V$SESSION 쿼리를 반드시 만들어야 한다”는 설명은 현행 코드와 다르다.

샘플 count의 시간평균은 제한적인 부하 근사다. V$SYSTEM_EVENT 누적 시간은 같은 표본의 AAS 분해가 아니다. nonaws는 계측 SID를 제외하지만 wait_class/event의 NULL을 CPU로 분류하고 `state='WAITING'`으로 현재 대기를 판별하지 않는다. 기본 realtime은 state 기반 분기가 있지만 계측 SID 제외가 동일하지 않다. 두 정의나 PI AAS를 무조건 동등하다고 표기하지 않으며 짧은 사건 누락·이전 wait 정보·계측 영향은 실DB 검증 과제다.

## 3. 실행계획: 단계별 수치는 이미 정의됨, 전문 이력은 남음

기본 community/official standard에 `sup_sql_plan_steps`, 두 nonaws 파일에 `sql_plan_steps`가 있다. `V$SQL`의 누적 elapsed 상위 5개 **child cursor**를 고른 뒤 `V$SQL_PLAN_STATISTICS_ALL`의 단계별 cost/cardinality/depth를 내보낸다. 라벨은 sql_id, child_number, step_id, plan_hash, operation, options, object_name이다.

따라서 현재 기능을 `deep_sql_plan_changes`의 plan_count 집계만으로 설명하면 누락이다. 다만 다음 경계는 유지한다.

- 상위 5개는 플랜 대상 수이며 반환 단계 행 수가 5개라는 뜻이 아니다. 플랜 단계가 많거나 top-N이 교체되면 시계열이 늘어난다.
- cost/cardinality는 옵티마이저 추정값이다. SQL 원문, predicate, parent_id를 포함한 전체 트리, 실제 실행행 수의 완전 보존이 아니다. NVL로 0을 채운 추정값은 실제 비용/행 수 0의 증거가 아니다.
- `deep_sql_plan_changes`는 현재 V$SQL 캐시의 복수 plan_hash 수와 elapsed 범위다. 변경 시각의 완전한 이력이나 회귀 원인 확정이 아니다.
- 숫자 메트릭의 지속 수집과 전문 계획의 정규화·버전별 저장·비교 UI는 다르다. 후자는 아직 별도 구현 과제다. Top-N은 DB 조회/정렬 전체 비용 상한도 아니다.

## 4. ASH는 Diagnostics Pack 확인 후 별도 opt-in

일반 10개 nonaws context와 기본 tier는 V$ACTIVE_SESSION_HISTORY, DBA_HIST_*, DBMS_WORKLOAD_REPOSITORY를 조회하는 경로와 분리돼 있다. 제거된 `oracledb_ash_aas`를 일반 nonaws 기능으로 다시 안내하지 않는다.

`custom-metrics/oracle/optional-diagnostics-pack.yaml`의 `optpack_ash_aas_by_event`는 최근 5분 ASH 행을 wait_class별 `COUNT(*)/300`으로 집계한다. 이름에 event가 있어도 실제 라벨은 wait_class이며 세션 원본 스트림은 저장하지 않는다. 샘플 범위·보존·CPU 분류 조건을 확인해야 하며 PI와 동일한 수치 계약을 보증하지 않는다.

**라이선스 보유뿐 아니라 해당 환경의 에디션·이용 조건과 권한을 운영자가 확인해야 한다.** 일반 파일을 배포하면 자동 포함되거나 플래그 하나로 이미 연결되는 구조가 아니다. 기본 렌더 목록·ConfigMap 키·마운트/입력 연결에 이 파일이 없으므로 별도 배포 구성 작업이 필요하다. 이 문서는 활성화·권한 부여·라이선스 판단을 대신하지 않는다.

## 5. 용량과 권한의 오독 방지

기본 exporter의 tablespace/resource/ASM context는 실제 exporter 버전·권한·ASM 사용 여부에 따라 확인한다. “7개 context가 있으니 모든 자체관리 환경에서 완전히 커버된다”는 보장은 없다.

기본 deep의 `deep_unused_indexes`는 DBA_OBJECT_USAGE에 기록된 모니터링 대상 수/미사용 수이며 모니터링 미설정 인덱스 전체를 평가하지 않는다. `deep_datafile_autoextend`는 DBA_DATA_FILES의 설정상 max/headroom이며 실제 디스크 여유나 확장 성공을 보증하지 않는다. Data Guard와 ASM도 해당 배포 형태와 권한에서 행이 반환되는지 확인해야 한다.

모니터링 전용 계정에는 필요한 V_$SESSION, V_$SQL, V_$SQL_PLAN_STATISTICS_ALL, V_$SYSSTAT, V_$SYSTEM_EVENT, V_$LOG, V_$LOG_HISTORY 등 선택한 SQL의 최소 SELECT 권한만 검토한다. 자체관리라는 이유로 전 뷰 접근이 자동 허용되는 것은 아니다.

## 6. 적용 순서와 검증 범위

1. 실제 exporter 종류·버전과 사용 tier를 확정한다. 기존 수집과 중복되는 SQL은 우선 통합한다.
2. 필요한 nonaws context만 선정하고 반환량·timeout·주기를 검토한다. 공식/community 형식을 섞지 않는다.
3. 별도 운영 승인 아래 연결·권한·실제 SQL 결과와 `/metrics`를 검증한다. 미수집/권한 오류를 정상 0으로 채우지 않는다.
4. ASH는 일반 수집과 별도로 계약 확인 및 배포 변경을 진행한다. SQL/플랜 전문의 저장·접근통제는 별도 과제다.

이번 문서 개정은 정적 검토다. 실DB 실행, exporter 프로세스 실행, 배포·성능 검증은 하지 않았다. 상세 비교는 `engine-monitoring-3tier-narrative-oracle_ko.md`, `db-monitoring-platform-comparison_ko.md`를 따른다.
