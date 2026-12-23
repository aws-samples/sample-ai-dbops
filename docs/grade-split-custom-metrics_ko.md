# 등급별 커스텀 수집 범위 분리 (GRADE-SPLIT, 2026-10-08)

**소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 아래 내용은 코드 정적 대조이며 DB·Exporter 실행, 배포, 부하·비용 측정 완료를 뜻하지 않는다.

PG `none`도 legacy를 병합하며, legacy `pg_stat_io`(PG16+) 등의 조건은 남는다. 새 `optional-pg16-io-fsync.yaml`/`optional-pgstattuple-bloat.yaml` 및 수동 SQL은 grade를 gold로 바꿔도 자동 포함되지 않는다. MySQL nonaws·Oracle nonaws/ASH·SQL Server opt-in도 별도 연결 대상이다. 아래 과거 구문 검사 기록은 실환경 재검증 결과가 아니다.

R2 보류 항목 결정: **등급별 중앙본 분리** · 정적 수정 (실배포 검증 전)

## 등급 정의
| 등급 | 포함 tier | 비고 |
|---|---|---|
| gold | realtime + standard + deep | 기본값 |
| silver | realtime + standard | |
| bronze | realtime | |
| none | tier 커스텀 없음 | PG는 legacy 기본 쿼리만, sql_exporter는 collector 1개 이상 필요해 realtime 최소 수집 |

## 등급 지정
- PRODUCTION: `config.yaml` → `monitoring.default_grade` (기본 gold), DB별 `databases.<engine>[i].grade` 로 개별 지정
- WORKSHOP: 환경변수 `WORKSHOP_GRADE` (기본 gold)

## 엔진별 적용 방식
| 엔진 | 방식 |
|---|---|
| PostgreSQL | 등급별 중앙본 4벌 `postgresql-custom-queries-{gold,silver,bronze,none}` — exporter는 자기 등급 ConfigMap 마운트 (쿼리 수 56/42/23/17) |
| MySQL·SQL Server | collector 파일은 공용 중앙본 1벌 유지, 인스턴스별 sql_exporter `collectors:` 목록을 등급 tier로 제한 |
| Oracle | 공용 tier 파일 1벌, 인스턴스별 `metrics.custom` 목록을 등급 tier로 제한 |
| Valkey/Redis | 단일 Lua의 INFO 1회 + 보호된 SLOWLOG/MEMORY/CLUSTER 집계(tier별 실행 분리 없음) → 등급 무관 |
| DynamoDB | 커스텀 대상 아님 |

Deployment에 `monitoring-grade` 라벨을 남김.

## 변경 파일
- 공통: `scripts/build-pg-queries.py` (`--tiers` 옵션), `scripts/central-sync.sh` (PG 등급별 4벌 게시), `custom-metrics/custom-metrics-propagate.sh`·`scripts/deploy-custom-metrics.sh` (중앙본 목록·checksum에 4벌 반영 — 세 곳 동일 목록 유지)
- P: `deploy.sh` (grade_of/grade_tiers/grade_collectors/build_pg_grade_cms, MySQL·PG·SQL Server·Oracle 적용), `config.example.yaml`
- W: `deploy-all.sh` (WORKSHOP_GRADE, PG 4벌 + Helm extraVolumes override, sql_exporter collectors), `helm-charts/postgres-exporter/values.yaml`
- 문서: `custom-metrics/README-central-propagation.md` 이름 갱신

## 운영 참고
- 등급 변경: config의 `grade` 수정 후 deploy.sh 재실행 (PG는 마운트 ConfigMap, MySQL·SQL Server·Oracle은 인스턴스 설정이 바뀌어 롤링 재시작)
- 기존 `postgresql-custom-queries-central` ConfigMap은 더 이상 참조되지 않음 — 재배포 후 `kubectl delete configmap postgresql-custom-queries-central` 로 정리 가능

## 현재 정적 확인 및 과거 기록
- PG 병합 결과: 현재 파일을 `build-pg-queries.py.build()`로 읽은 결과 gold 56 / silver 42 / bronze 23 / none 17 (쿼리 수, 시계열 수 아님)
- 두 repo YAML/Python 구문 0 오류, 수정 .sh LF, 마스킹 손상 0, `-central` 잔존 참조 0
