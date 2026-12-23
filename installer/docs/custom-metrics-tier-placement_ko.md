# 커스텀 스크립트 서비스 영향도별 수집 주기 배치 (2026-09-27)

**소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 아래 내용은 코드 정적 대조이며 DB·Exporter 실행, 배포, 부하·비용 측정 완료를 뜻하지 않는다.

최종 수집기에서 세션 원문·메모리 상세·XML/XEL은 수동 진단으로 분리했다. PG fsync 보강과 pgstattuple, Oracle ASH 등 opt-in 파일은 이 tier 배치표의 자동 활성화 대상이 아니다. PG legacy 버전/확장 조건과 기존 MySQL 세션 라벨 제약은 남아 있다. 자세한 실행 경로는 [수집 주기 안내](custom-metrics-3tier-interval-implementation_ko.md)를 따른다.

## 개요

기본 tier에 연결된 커스텀 모니터링 스크립트를 **서비스 영향도(DB 부하)**에 따라 3단계 tier로 배치하고,
각 tier의 실행 주기를 **사용자가 자유롭게 조정**할 수 있도록 구성했다.

## 3단계 Tier 정의 (사용자 조정 가능)

| Tier | 단위 | 기본값 | 조정 범위 | DB 부하 | 대상 |
|------|------|--------|-----------|---------|------|
| **realtime** | 초 | 10초 | 1~60초 | 낮은 부하 목표, 실측 필요 | 경량 카운터 (메모리 카운터, 세션 상태) |
| **standard** | 분 | 1분 | 1~60분 | 낮은 부하 목표, 실측 필요 | 집계 뷰 (Top SQL, Lock 분포, 복제) |
| **deep** | 시간 | 1시간 | 1~24시간 | 중간 | 무거운 분석 (bloat, 샘플링 프로파일, 페이지 물리구조) |

## 실행 주기 조정 방법 (사용자)

```bash
# tier별 주기 변경 — 범위 벗어나면 배포 거부(검증)
./scripts/deploy-custom-metrics.sh set-interval realtime 5    # 5초
./scripts/deploy-custom-metrics.sh set-interval standard 10   # 10분
./scripts/deploy-custom-metrics.sh set-interval deep 6        # 6시간

# 실제 Exporter 입력 게시 예(MySQL), 필요한 엔진별로 수행
./scripts/central-sync.sh publish mysql
./scripts/central-sync.sh status
```

주기 값은 `custom-metrics/monitoring-config.yaml`의 `tiers.{realtime,standard,deep}.interval`에서도
직접 편집 가능하며, deploy 스크립트가 엔진별 Exporter 주기 메커니즘으로 자동 변환한다:
- **PostgreSQL**: `cache_seconds` (쿼리별)
- **MySQL**: `mysql/sql-exporter/{tier}.yaml` 생성물의 sql_exporter collector `min_interval` (공식 mysqld_exporter는 임의 SQL 미지원)
- **Oracle**: 공식 Exporter `oracle/official/`의 `scrapeinterval`; community 형식은 미지원이므로 Prometheus `scrape_interval` 사용
- **SQL Server**: `min_interval` (collector별)
- **Redis/Valkey**: 단일 Lua를 scrape마다 실행. tier YAML은 카탈로그이며 세 독립 실행 주기가 아님

## 신규 항목 tier 배치 결과 (2026-09-27 추가분)

이번에 추가한 관측 항목을 영향도에 맞게 다음과 같이 배치했다.

### PostgreSQL
| Tier | 신규 항목 |
|------|-----------|
| standard(분) | Fast-Path Locking 상태, HOT Update 비율, Database Horizon(VACUUM 차단요인), Standby 복제 충돌 |
| deep(시간) | Wait Event 샘플링 프로파일(pg_wait_sampling), 공유 메모리 할당(pg_shmem_allocations) |
| 온디맨드 | 행 수준 락(pgrowlocks), 힙 페이지 물리구조(pageinspect), FSM/VM(pg_visibility) — 대상 지정 필요 |

### MySQL
| Tier | 신규 항목 |
|------|-----------|
| standard(분) | SQL 문별 획득 잠금(스캔 과잉 잠금), 활성 ReadView 최장 보유 트랜잭션, Undo/Purge 지연 |
| (기존 존재) | InnoDB TX 상태분포·Redo·Buffer Pool·Lock 분포는 이미 realtime/deep에 배치됨 |

### Oracle
| Tier | 신규 항목 |
|------|-----------|
| realtime(초) | Consistent Read/CR Block 생성, Redo Log Buffer 경합(strands) |
| standard(분) | Block Cleanout, Buffer Cache free buffer/LRU 경합, Shared Pool 재적재 |

### Valkey/Redis
| Tier | 신규 항목 |
|------|-----------|
| realtime(초) | 엔진 스레드 CPU 사용률(메인/IO, 9.1+) |
| standard(분) | COMMANDLOG(느린 명령), ACL LOG(인증·권한 위반) |
| deep(시간) | THP 지연 리스크(LATENCY fork + OS THP) |

## 배치 원칙

1. **부하 등급 → tier 매핑**: L1(메모리 카운터)→realtime, L2(집계 뷰)→standard, L3/L4(전체 스캔·물리구조·샘플링)→deep
2. **대상 지정 필요 항목은 온디맨드**: 특정 테이블/페이지를 지정해야 하는 pgrowlocks·pageinspect·pg_visibility는 정기 수집 대신 AI Agent/수동 온디맨드로 분리
3. **중복 배제**: 기존 tier에 이미 있는 개념(MySQL TX 상태분포 등)은 재추가하지 않음
4. **AWS 기본 메트릭은 조정 대상 아님**: CloudWatch/Database Insights는 AWS 관리형(약 60초 고정)
5. **DynamoDB 제외**: 전용 Exporter 없음(CloudWatch 전용)

## 적용 대상

- WORKSHOP·PRODUCTION 두 repo 모두 `custom-metrics/{engine}/{realtime,standard,deep}.yaml`에 반영
- 5개 엔진(MySQL, PostgreSQL, SQL Server, Oracle, Valkey/Redis)
