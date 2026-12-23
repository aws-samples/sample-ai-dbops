# 엔진별 공통배포 + 비동기 동기화 (CENTRAL-SYNC v2)

DB 서버가 많을 때 exporter마다 스크립트·파라미터를 따로 배포하지 않고,
**엔진별 중앙본(SSOT) 1벌만 게시**하면 CronJob이 같은 엔진의 모든 exporter에 **비동기·배치로 반영**합니다.

## 중앙본 구성 (엔진별 게시 단위, ConfigMap)
| 이름 | 내용 |
|---|---|
| `{engine}-exporter-params` | `SYNC_VERSION`(게시 버전), `IMAGE`(exporter 이미지 고정), 게시 시각/게시자 |
| `{engine}-exporter-env` | 모든 exporter에 공통 주입할 환경변수 |
| `{engine}-custom-queries-{realtime,standard,deep}` | tier별 커스텀 쿼리 |
| `postgresql-custom-queries-<grade>` | PostgreSQL `--extend.query-path` 파일 (모든 PG exporter가 직접 마운트) |
| `mysql-collectors` | MySQL sql_exporter용 생성 collector 세 tier (기본 mysqld_exporter가 읽는 파일 아님) |
| `oracle-custom-metrics` | 공식 Oracle Exporter의 `oracle/official/` 세 tier |
| `redis-custom-lua` | 실제 실행되는 `redis/redis-custom-metrics.lua` |
| `mssql-collectors` | SQL Server sql_exporter 사이드카 collector (모든 SQL Server Pod가 직접 마운트) |

## 동작
1. `central-sync.sh publish` → 중앙본 갱신 + 이력 스냅샷 저장
2. CronJob `custom-metrics-propagate`(10분 주기)가 중앙 checksum과 각 exporter의 `custom-metrics/applied-checksum` 비교
3. 다른 exporter만 20%씩 배치 반영: 이미지·환경변수·template checksum 갱신 → rollout → 상태 대기
4. 실패 시 해당 Deployment `rollout undo` + `sync-status=failed`, 그 엔진의 남은 배치 중단
5. 성공 시 `applied-version` / `sync-status=synced` / `synced-at` 기록
- 최초 배포 직후 exporter는 baseline만 기록(불필요한 재시작 없음)

## 명령
```bash
scripts/central-sync.sh install                                  # deploy 스크립트가 자동 실행
scripts/central-sync.sh publish postgresql --version v1.3        # custom-metrics/ 수정 후 게시
scripts/central-sync.sh publish mysql --image prom/mysqld-exporter:v0.16.0 --version v2
scripts/central-sync.sh set-env redis REDIS_EXPORTER_CHECK_KEYS=session:*
scripts/central-sync.sh status            # exporter별 반영 버전/상태
scripts/central-sync.sh history postgresql
scripts/central-sync.sh rollback postgresql [v1.2]   # 이전 게시본 복원 → 배치 재반영
scripts/central-sync.sh sync-now          # 다음 주기 기다리지 않고 즉시 실행
```
설치 끄기: `CENTRAL_SYNC_ENABLED=false`. 배치 비율/간격: CronJob env `BATCH_PERCENT`, `BATCH_INTERVAL`.

## 제약
- **MySQL**: 공식 mysqld_exporter는 임의 SQL을 읽지 않는다. 현재 `publish mysql`은 변환기를 실행하고 sql_exporter용 realtime/standard/deep을 `mysql-collectors`로 게시한다. 생성된 nonaws 파일은 기본 게시 목록에서 제외된다.
- **Oracle**: PRODUCTION `deploy.sh`는 등록된 Oracle 타깃에 공식 Exporter와 `oracle-custom-metrics`를 연결한다. 타깃 미등록이면 실제 수집 대상이 없다.
- tier별 커스텀 쿼리의 등급(gold/silver/bronze) 마운트는 기존 `deploy-custom-metrics.sh set-grade`가 담당하며, 이후 내용 변경은 이 동기화로 전파됩니다.
- PROD auto-discovery로 생성된 exporter도 라벨 `app=*-exporter`로 자동 포함됩니다.

## 최종 collector 게시 경계

**소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 아래 내용은 코드 정적 대조이며 DB·Exporter 실행, 배포, 부하·비용 측정 완료를 뜻하지 않는다.

PG 게시본은 legacy + grade tier 병합이며 gold/silver/bronze/none=62/46/20/18쿼리다. PG optional fsync/pgstattuple, Oracle nonaws/ASH, SQL Server optional/수동 SQL은 자동 게시·활성화 대상이 아니다. community Oracle 파일에 공식 `scrapeinterval` 주입을 적용하지 않는다. [전체 적용 경계](COLLECTOR_SYNC_NOTES_ko.md)를 확인한다.
