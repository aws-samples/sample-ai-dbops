# Oracle Gap-Completion 보강 (2026-10-15, 최종) — 기본편입 2종 + Custom-D 2종

격리 branch `aki/collector-completion-20261015`. 범위: `custom-metrics/oracle/**`,
`custom-metrics/oracle-nonaws-custom-metrics.yaml`, 본 문서, 테스트. **shared `deploy.sh` /
`scripts/central-sync.sh` 자체는 수정하지 않음** — 아래 3절 "D 활성화" 명령은 기존 ConfigMap을
수동으로 patch하는 방식으로, deploy.sh 코드 수정 없이 사용자가 그대로 실행 가능하다.

## 0. 2026-10-15 재검수 반영 사항
- 1차 버전은 저부하 단일집계(V$TRANSACTION/V$SYSSTAT)까지 전부 D로 유보했으나, 저부하 기본원칙에 맞춰
  E0/E+/CW 등가 비교 후 true gap으로 확정되고 저부하임이 확인된 2개(OR-045, OR-066/067/069)는
  기본(O)편입했다 — `custom-metrics/oracle/standard.yaml` + `custom-metrics/oracle/official/standard.yaml`.
- `custom-metrics/oracle-nonaws-custom-metrics.yaml`에 신규 context를 추가했던 1차 버전은
  `scripts/tests/test_collector_matrix_sync.py`의 엄격한 1:1 패리티 계약(`official/nonaws.yaml`과
  길이 10·필드 전체 동일)을 깨뜨리는 실제 결함이었음을 재검수에서 발견 — 전부 되돌리고
  해당 파일은 원본 10개 context 그대로 유지한다(코드로 재확인, 테스트로 고정).
- 포맷 호환성: `custom-metrics/oracle/official/*.yaml`은 대시(-) 0-indent, `custom-metrics/oracle/*.yaml`
  (소스)은 대시 2-indent로 서로 다른 관례를 쓴다. 1차 버전은 이 차이를 놓쳐 official 파일이 실제로
  파싱 불가능한 상태였다 — 재검수에서 발견·수정, `scripts/tests/test_collector_matrix_sync.py`의 실제
  검증기(oracle())와 `scripts/render-tier-intervals.py`의 실제 정규식 치환으로 재확인했다(테스트에 포함).

## 1. 기본(O)편입 3개 context — OR-045, OR-066/067/069 (OR-067은 counter/gauge 2개 context에 걸쳐 커버)
`custom-metrics/oracle/standard.yaml` + `custom-metrics/oracle/official/standard.yaml`에 추가, scrapeinterval 60s/querytimeout 10s(해당 tier 관례와 동일). deploy.sh 수정 없이 이미 기본 배포 경로에 포함된다(official/standard.yaml은 deploy.sh의 `deploy_oracle_exporters()`가 항상 렌더링).

| context | 커버 OR-row | 진단 가치 | 부하 원천 | 한계 |
|---|---|---|---|---|
| gapc_active_transactions | OR-045 | 장시간 열린 트랜잭션 조기 식별(ORA-01555 위험, 락 보유 연장) | V$TRANSACTION이 현재 열린 트랜잭션으로만 범위 제한 -- 상대적 저비용 예상(실측 전), 보통 수십~수백 행 | SQL 식별자 미노출, 세션 매핑 없음 |
| gapc_sysstat_extended (counter) | OR-066,067-cumulative,069 | 사용자 호출/로그온누적/SQL*Net 트래픽 추세 | V$SYSSTAT 고정 소수 행(인스턴스 카운터) -- 상대적 저비용 예상(실측 전) | 누적 카운터, rate() 처리 위임 |
| gapc_sysstat_current_gauge (gauge) | OR-067-current | 현재 접속 세션 수(logons current, 접속 종료 시 감소) | V$SYSSTAT 고정 1행 -- 상대적 저비용 예상(실측 전) | gauge, counter와 다른 metric type이라 별도 context로 분리 |

## 2. Custom-D(기본 비활성, 보류) 2개 — OR-052, OR-053
`custom-metrics/oracle/optional-gap-completion-20261015.yaml`에만 존재. 기본 배포 경로(deploy.sh의 `_render_cm oracle <tier>`, `scripts/central-sync.sh`의 `_render_to oracle <tier>`) 어디에도 참조되지 않음 — 테스트로 고정.

| context | 커버 OR-row | 보류 이유(부하 아님, 환경/실측 불확실성) |
|---|---|---|
| gapc_archive_log_generation | OR-052 | completion_time 1시간 bound의 인덱스 활용 여부가 환경마다 달라, 저부하 보증에 운영자 실측(쿼리 플랜) 필요 |
| gapc_archive_gap | OR-053 | RDS Oracle이 네이티브 Data Guard 미지원 — EC2/self-managed Data Guard 환경 전용, RDS에서 조회 시 ORA-오류/0행 가능(미검증) |

## 3. D 활성화 / 비활성화 — 사용자가 그대로 실행하는 명령

### 전제 조건 확인
대상 Oracle 인스턴스가 monitoring-config.yaml에서 grade: gold인지 확인한다(deep tier가 마운트되어 있어야 아래 방법이 통함). gold가 아니면(silver/bronze/none) 이 방법은 적용되지 않으며, 코드(deploy.sh) 수정이 필요하다.

```
yq ".databases.rds_oracle[] | select(.name==\"<INSTANCE_NAME>\") | .grade" monitoring-config.yaml
```

### 활성화 (기존 oracle-custom-metrics ConfigMap의 deep.yaml 키에 2개 context 추가)

1) 현재 deep.yaml 백업(롤백용):
```
kubectl get configmap oracle-custom-metrics -n <NAMESPACE> -o jsonpath={.data[\"deep\\.yaml\"]} > deep.yaml.bak-20261015
```

2) 추가할 2개 context 블록을 별도 파일로 저장(0-indent 대시 — official 포맷과 동일하게 맞춤), 파일명 `gapc-append-20261015.yaml`:
```
- context: "gapc_archive_log_generation"
  metricsdesc:
    log_count: "Archived logs generated in the last hour / 최근 1시간 생성된 아카이브 로그 수"
    total_bytes: "Total bytes archived in the last hour / 최근 1시간 아카이브 총 바이트"
  request: |
    SELECT COUNT(*) AS log_count, COALESCE(SUM(blocks * block_size), 0) AS total_bytes
    FROM v$archived_log WHERE completion_time > SYSDATE - 1/24
  scrapeinterval: 3600s
  querytimeout: 10s
- context: "gapc_archive_gap"
  metricsdesc:
    gap_count: "Archive gap entries (standby only; 0 on primary) / 아카이브 갭 건수(standby 전용, primary는 보통 0)"
  labels:
  - thread_num
  request: |
    SELECT TO_CHAR(thread#) AS thread_num, COUNT(*) AS gap_count
    FROM v$archive_gap GROUP BY thread#
  scrapeinterval: 3600s
  querytimeout: 10s
  ignorezeroresult: true
```

3) 두 파일을 합쳐 ConfigMap의 deep.yaml 키를 교체(realtime.yaml/standard.yaml 키는 그대로 유지):
```
cat deep.yaml.bak-20261015 gapc-append-20261015.yaml > deep.yaml.with-gap-completion-20261015
kubectl get configmap oracle-custom-metrics -n <NAMESPACE> -o json > cm.json
jq --rawfile new deep.yaml.with-gap-completion-20261015 ".data[\"deep.yaml\"] = \$new" cm.json | kubectl apply -f -
```

4) gold grade 인스턴스의 exporter pod 재시작(ConfigMap은 자동 리로드되지 않음):
```
kubectl rollout restart deployment oracle-exporter-<INSTANCE_NAME> -n <NAMESPACE>
```

5) 확인(2분 뒤, scrape 1회 이상 지난 후):
```
kubectl exec -n <NAMESPACE> deploy/oracle-exporter-<INSTANCE_NAME> -- wget -qO- localhost:9161/metrics | grep gapc_
```

### 비활성화 / 롤백
deep.yaml 키를 백업본으로 원복한다:
```
kubectl get configmap oracle-custom-metrics -n <NAMESPACE> -o json > cm.json
jq --rawfile orig deep.yaml.bak-20261015 ".data[\"deep.yaml\"] = \$orig" cm.json | kubectl apply -f -
kubectl rollout restart deployment oracle-exporter-<INSTANCE_NAME> -n <NAMESPACE>
```
상태 없는(stateless) 조회 쿼리이므로 DB 측 정리 작업은 불필요하다.

### gold가 아닌 인스턴스(silver/bronze/none)
위 방법이 적용되지 않는다(deep.yaml 자체가 마운트되지 않음). 아래 중 하나가 필요하며, 두 경로 모두 공유 코드 변경이다:
1. 대상 인스턴스를 grade: gold로 재분류(monitoring-config.yaml 변경 + 재배포) — 가장 간단하나 deep tier 전체가 추가로 켜짐(비용 증가).
2. deploy.sh의 _render_cm oracle <tier>/scripts/central-sync.sh의 _render_to oracle <tier>에 custom-metrics/oracle/optional-gap-completion-20261015.yaml을 별도 tier/ConfigMap 키로 추가하는 코드 변경.

## 4. 라이선스 게이트(OR-004)와의 구분 — 동일 필수정보로 별도 설명
OR-004(ASH, V$ACTIVE_SESSION_HISTORY)는 custom-metrics/oracle/optional-diagnostics-pack.yaml에 이미 D로 존재. 게이트 종류가 다름(라이선스 vs 부하/환경 불확실성)을 명확히 구분한다.

| 항목 | OR-052/053 (본 문서) | OR-004 ASH (기존) |
|---|---|---|
| collects_and_diagnoses | 아카이브 로그 생성량/갭 | 세션 레벨 대기 이벤트 시계열(AAS) |
| script_path | custom-metrics/oracle/optional-gap-completion-20261015.yaml | custom-metrics/oracle/optional-diagnostics-pack.yaml |
| default_off_reason | 환경별 실측 필요(archive_log) / RDS 플랫폼 미지원(archive_gap) — 부하/환경 | Oracle Diagnostics/Tuning Pack 라이선스 필요 — 비용/컴플라이언스 |
| enable | 위 3절 kubectl 명령(코드 변경 없음, gold grade 전제) | 라이선스 보유를 먼저 확인 → optional-diagnostics-pack.yaml을 동일한 ConfigMap patch 방식으로 추가 |
| disable | 위 3절 롤백 명령 | ConfigMap 키 원복 + pod 재시작 |
| version | Oracle 11g+ | Oracle 11g+ (ASH 자체는 버전 무관하나 라이선스 보유가 전제) |

## 5. 검증 한계
- 실제 Oracle(RDS/EC2) 접속 실행 검증 없음 — YAML 구조·scripts/tests/test_collector_matrix_sync.py의 실제 검증기(oracle()) 및 scripts/render-tier-intervals.py의 실제 정규식 치환 재사용 검증만 수행.
- 3절의 kubectl 활성화 절차 자체는 실제 클러스터에 적용해보지 않았다(문법/로직 검토만) — 최초 적용 시 --dry-run=client로 먼저 확인 권장.
- RDS 관리형 인스턴스에서 gapc_archive_gap의 실제 동작(오류/0행)은 미검증.


## 6. 리드 QA 반영(2026-10-16) 및 별도 후속 제안
- **gapc_sysstat_extended 타입 분리**: 'logons current'는 접속 종료 시 감소하는 GAUGE이고 나머지는
  COUNTER다. 분리 전에는 하나의 context에서 전부 'counter'로 노출해 rate()/increase() 해석이 깨질
  위험이 있었다 — `gapc_sysstat_extended`(counter, 5개 통계명)와 `gapc_sysstat_current_gauge`(gauge,
  'logons current' 1개)로 분리했다(OR-067은 두 context에 걸쳐 커버: cumulative는 counter, current는 gauge).
- **NULL-safety**: V$TRANSACTION이 빈 결과일 때 `SUM(CASE...)`는 Oracle에서 NULL을 반환한다(COUNT(*)는
  0을 반환하지만 SUM은 그렇지 않음) — `long_running_count`에 COALESCE(...,0)을 추가했다. V$SYSSTAT 조회도
  COALESCE(value, 0)으로 보강했다.
- **"무오버헤드" 단정 표현 삭제**: 실측 없이 "사실상 무오버헤드"라고 단정했던 코멘트를 "저부하로
  예상되나 실측 전"으로 수정했다 — 고정 소수 행 조회라는 구조적 근거는 유지하되, 실제 측정값이
  아님을 명확히 한다.
- **별도 후속 제안(이번 작업 범위 아님, 삭제 없음)**: 기존 `sup_sql_plan_steps`(standard.yaml, 60s
  scrapeinterval)은 V$SQL을 elapsed_time 기준 전체 정렬 후 상위 5개의 실행계획 단계를
  V$SQL_PLAN_STATISTICS_ALL과 조인해 조회한다 — ROWNUM 제한(5)이 있으나 정렬 자체가 V$SQL 전체를
  스캔하므로 60s 주기 기본값에서 비용이 환경에 따라 높을 수 있다. 이 기능은 **이번 작업으로 삭제·변경
  하지 않았다**(기존 기능 유지) — 리드가 별도로 (a) opt-in 전환 검토 또는 (b) scrapeinterval 연장 검토를
  진행할지 결정할 별도 후속 제안으로 남긴다. 이번 gapc_* 승격/D 작업과는 독립적인 사안이다.
