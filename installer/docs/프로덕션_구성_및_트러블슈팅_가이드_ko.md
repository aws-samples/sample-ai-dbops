# AI DBOps 모니터링 플랫폼 — 프로덕션 구성 및 트러블슈팅 가이드

## 최종 collector 배포 전후 확인 (2026-10-15)

**수집기 소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 정적 코드 대조이며 실제 DB·Exporter 실행, 배포, 부하·비용 검증 완료를 의미하지 않는다.

PRODUCTION은 실제 서비스 DB 이식용이며 샘플 DB·부하 생성기는 배포 구성에서 제외한다. 현재 `deploy.sh`에서 MySQL은 기본 Exporter와 sql_exporter를 같은 Pod로 배선하고, custom Service는 `mysql-sqlexporter-<name>:9399`다. SQL Server도 같은 Pod의 사이드카이며 `mssql-sqlexporter-<name>:9399`를 사용한다. Oracle은 `config.yaml`에 타깃을 등록한 경우의 경로다.

| 확인 대상 | 현재 기준 |
|---|---|
| MySQL custom | 공식 mysqld_exporter는 임의 SQL 미지원. `mysql/{tier}.yaml` 원본 → `scripts/convert-mysql-collectors.py` → `mysql/sql-exporter/{tier}.yaml`의 sql_exporter 경로 확인. standard의 Buffer Pool 수치·full-scan digest 라벨/값이 생성물에 있는지 확인 |
| PostgreSQL | `scripts/build-pg-queries.py`가 legacy + grade tier를 단일 파일로 병합. gold/silver/bronze/none=56/42/23/17쿼리. `none`도 legacy를 포함하며 PG16+ legacy I/O와 기존 확장 조건이 남음 |
| SQL Server | awaragi 기본 4000과 sql_exporter custom 9399를 각각 확인. 최상위 queries/metrics, query_ref 연결, 값 컬럼별 이름 사용. Version Store 누적 KB는 `rate()`로, conflict ratio는 base로 나눈 값으로 해석 |
| Oracle | 공식 `oracle/official/`과 community 형식을 혼용하지 않음. community `scrapeinterval` 미지원, Prometheus `scrape_interval`로 설정. plan 단계는 추정 숫자이며 SQL/XML 원문 아님. autoextend headroom은 실제 디스크 여유 보증 아님 |
| Redis/Valkey | `redis_script_values`의 `cluster_nodes_fail_flagged` / `cluster_nodes_pfail_flagged` / `cluster_nodes_handshake_flagged`를 구분. FAIL/PFAIL은 각각 `fail`/`fail?` 정확 토큰. 상태별 집계이며 개별 노드/슬롯 매핑 아님. 비클러스터/거부/상한에서는 부재를 정상 0으로 간주하지 않음 |

**기본 배포 제외**: MySQL `mysql/sql-exporter/nonaws.yaml`, Oracle nonaws 두 형식, SQL Server nonaws/AG, Oracle Diagnostics Pack opt-in, PG `optional-pg16-io-fsync.yaml`/`optional-pgstattuple-bloat.yaml`은 별도 조건·연결을 확인한다. PG nonaws **legacy 파일은 예외적으로 기본 병합 포함**이다. PG `ondemand-sql/`, MySQL `optional-session-diagnostics.sql`, SQL Server `optional-*-ondemand.sql`은 수동 자료이며 배포 시 자동 실행하지 않는다.

운영 승인을 거친 배포 후 실제 Custom endpoint의 지표·타입·라벨, Prometheus target, 수집 오류와 쿼리 비용을 확인한다. 기본 Exporter의 `up=1` 또는 30초 경과만으로 전체 커스텀 성공을 판정하지 않는다. 아래 기존 배포 절차/기대값은 실행 결과가 아니다.

[최종 적용 경계](../custom-metrics/COLLECTOR_SYNC_NOTES_ko.md) · [현재 수집 주기](custom-metrics-3tier-interval-implementation_ko.md) · [문서 목차](db-monitoring-document-index_ko.md)

---

> 대상: **자사 실제 서비스 환경에 이 모니터링 플랫폼을 적용하려는 고객/운영자**
> 목적: 플랫폼의 구성 요소를 이해하고, 배포·운영 중 흔히 발생하는 문제(수집 실패, 컴포넌트 장애 등)를
>       스스로 진단하고 대처할 수 있도록 상세한 절차를 제공합니다.
> 기준 리포지토리: `AWS_AI_DBOPS_PRODUCTION` (기존 DB에 모니터링 인프라만 배포하는 프로덕션용)

---

## 목차

1. 플랫폼 아키텍처와 구성 요소
2. 배포 전 사전 점검 체크리스트
3. 데이터 흐름과 "어디서 끊기는가" 진단 지도
4. 컴포넌트별 트러블슈팅
   - 4.1 EKS (클러스터/노드/Pod)
   - 4.2 Exporter (지표 수집)
   - 4.3 Prometheus / Amazon Managed Prometheus(AMP)
   - 4.4 Amazon Managed Grafana(AMG)
   - 4.5 알림 (Alertmanager / SNS)
   - 4.6 Bedrock AgentCore (AI 진단 에이전트)
   - 4.7 네트워크 (VPC/보안그룹/피어링)
   - 4.8 Auto-Discovery (자동 대상 등록)
5. 엔진별 수집 실패 대표 원인
6. 운영 점검 루틴 (일/주/월)
7. 부록: 자주 쓰는 진단 명령 모음

---

## 1. 플랫폼 아키텍처와 구성 요소

```
[기존 고객 DB]            [EKS = 수집 계층]              [저장/시각화/알림]           [AI 진단]
 Aurora/RDS MySQL ─┐    ┌ mysql-exporter ─┐
 Aurora/RDS PG    ─┼──▶ ├ postgres-exporter┼─(remote_write, SigV4)─▶ AMP ─▶ AMG 대시보드
 RDS SQL Server   ─┤    ├ mssql-exporter  ─┤                          │
 ElastiCache/Redis─┤    ├ redis-exporter  ─┤                          ├─ Alertmanager ─▶ SNS ─▶ Email/Slack
 DynamoDB(CW)     ─┘    └ CW receiver     ─┘                          │
                          (Prometheus / ADOT)                          └─ (알람) ─▶ EventBridge ─▶ Lambda ─▶ Bedrock AgentCore
```

| 구성 요소 | 리포지토리 위치 | 역할 |
|-----------|----------------|------|
| Exporter Deployment | `exporters/{engine}/` | 각 DB 지표 수집 (Multi-DB Factory) |
| Prometheus 설정 | `prometheus/values.yaml`, `recording-rules*.yaml` | 스크레이프·remote_write·집계 규칙 |
| Target Sharding | `prometheus/target-sharding.yaml` | 50+ 인스턴스 분산 수집 |
| Grafana 대시보드 | `grafana/dashboards/*.json` | 엔진별 시각화 |
| 알림 | `alerting/alert-rules/*.yaml`, `sns-topics.yaml` | 이상 감지·알림 |
| AI 에이전트 | `ai-agent/` | EventBridge→Lambda→AgentCore 진단 |
| 네트워크 | `network/` | VPC 피어링·보안그룹 |
| Auto-Discovery | `auto-discovery/` | 신규 DB 자동 탐지·Exporter 배포 |
| 커스텀 메트릭 | `custom-metrics/` | 3계층(초/분/시간) 커스텀 수집 |
| 배포/정리 | `deploy.sh`, `cleanup.sh`, `config.yaml` | 선언적 배포 |

> **핵심**: 이 플랫폼은 **기존 DB를 건드리지 않고**(읽기 전용 모니터링 계정으로) 지표만 수집합니다.
> 조치(AI 에이전트 Action)는 별도의 권한 분리된 자격증명으로만 수행됩니다.

---

## 2. 배포 전 사전 점검 체크리스트

| 항목 | 확인 내용 |
|------|-----------|
| **네트워크** | EKS가 있는 VPC ↔ 각 DB의 VPC 간 통신 경로(피어링/TGW) 존재, 보안그룹에 Exporter→DB 포트 인바운드 허용 |
| **DB 계정** | 모니터링 전용 **읽기 계정**을 각 엔진에 생성 (권한 최소화) |
| **Secrets** | DB 자격증명을 AWS Secrets Manager에 저장, ARN을 `config.yaml`에 참조 |
| **IAM/IRSA** | Exporter/에이전트 Pod의 ServiceAccount에 IRSA로 AMP remote_write, Secrets 읽기 권한 부여 |
| **AMP 워크스페이스** | 생성 후 remote_write 엔드포인트 확보 |
| **AMG** | 워크스페이스 생성, AMP 데이터소스 연결, 인증(AWS SSO/SAML — IAM은 미지원) |
| **config.yaml** | 사용하는 엔진만 활성화, 엔드포인트·Secret ARN 정확히 기입 |

---

## 3. 데이터 흐름과 "어디서 끊기는가" 진단 지도

지표가 대시보드에 안 보일 때, **흐름을 따라 앞에서부터** 확인하면 원인을 빠르게 좁힐 수 있습니다.

```
① DB 살아있나 → ② Exporter가 DB에 붙나 → ③ Exporter /metrics 나오나
   → ④ Prometheus가 Exporter를 스크레이프하나 → ⑤ AMP로 remote_write 되나
   → ⑥ AMG가 AMP를 쿼리하나 → ⑦ 대시보드 패널 쿼리가 맞나
```

각 단계 확인 명령은 4장·7장에 있습니다. **증상이 "그래프가 비어있다"면 대개 ②③④⑤ 중 하나입니다.**

---

## 4. 컴포넌트별 트러블슈팅

### 4.1 EKS (클러스터 / 노드 / Pod)

**증상: Pod가 Running이 아니다**

| 상태 | 원인 | 대처 |
|------|------|------|
| `Pending` | 노드 리소스 부족 / PVC 미바인딩 | `kubectl describe pod` 이벤트 확인, 노드 스케일업, `server.persistentVolume.enabled=false`(StorageClass 없을 때) |
| `ImagePullBackOff` | 프라이빗 서브넷에서 Docker Hub 접근 불가 | NAT 게이트웨이/ECR 미러 구성, `imagePullPolicy: IfNotPresent`, 이미지 태그 오타 확인(예: `awaragi/prometheus-mssql-exporter`) |
| `CrashLoopBackOff` | 설정/자격증명 오류로 컨테이너 즉시 종료 | `kubectl logs <pod> --previous` 로 종료 직전 로그 확인 |
| `CreateContainerConfigError` | Secret/ConfigMap 참조 실패 | `secretKeyRef` 이름·키 일치 확인, Secret 존재 확인 |

**진단 명령**
```bash
kubectl get pods -n monitoring -o wide
kubectl describe pod <pod> -n monitoring        # 하단 Events 확인
kubectl logs <pod> -n monitoring [--previous]
kubectl get events -n monitoring --sort-by=.lastTimestamp | tail -30
```

**노드 자체 문제**
```bash
kubectl get nodes
kubectl describe node <node>     # MemoryPressure/DiskPressure/NotReady 확인
```

---

### 4.2 Exporter (지표 수집) — 가장 흔한 트러블 지점

**증상 A: Exporter Pod는 Running인데 지표가 0 / `up=0`**

| 원인 | 확인 | 대처 |
|------|------|------|
| DB 접속 실패 | `kubectl logs`에 `connection refused`/`timeout`/`access denied` | 보안그룹·엔드포인트·자격증명 점검 |
| 잘못된 접속 방식 | mysqld_exporter는 v0.15부터 `DATA_SOURCE_NAME` 제거 | `.my.cnf` 파일 마운트 + `--config.my-cnf` + `--mysqld.address` 사용 |
| 권한 부족 | 모니터링 계정에 필요한 권한 없음 | 5장 엔진별 권한 참조 |
| DNS 미해석 | Pod에서 DB 엔드포인트 이름 해석 실패 | `kubectl exec`로 `nslookup <endpoint>` |

**진단 명령**
```bash
# Exporter가 실제로 지표를 내보내는지 (Pod 안에서)
kubectl exec -it <exporter-pod> -n monitoring -- wget -qO- localhost:9104/metrics | head
# DB까지 네트워크 도달성
kubectl exec -it <exporter-pod> -n monitoring -- nc -zv <db-endpoint> 3306
# Prometheus 타깃 상태
# (Prometheus UI 또는) up{job="mysql"} 쿼리로 1/0 확인
```

**증상 B: 일부 커스텀 지표만 안 나온다**
- 기본 Exporter는 되는데 커스텀 쿼리 지표가 없음 → `custom-metrics/{engine}/{realtime,standard,deep}.yaml` 마운트 여부, 해당 tier가 grade에 포함됐는지(`monitoring-config.yaml`), 쿼리 권한(perf_schema/DMV/V$) 확인
- MySQL: `performance_schema` consumer/instrument 활성 필요한 지표는 기본 OFF일 수 있음
- SQL Server: awaragi exporter는 커스텀 쿼리 미지원 → `sql_exporter`(burningalchemist)로 전환 필요

**증상 C: MSSQL/Oracle Exporter만 실패**
- MSSQL 이미지 태그 오타(`awaragi/prometheus-mssql-exporter:0.7.1`), 프라이빗 서브넷 이미지 pull
- Oracle: `iamseth/oracledb_exporter`는 유지보수 중단 → 공식 `oracle-db-appdev-monitoring`로 이전 권장

---

### 4.3 Prometheus / Amazon Managed Prometheus(AMP)

**증상: Prometheus는 수집하는데 AMP에 안 들어간다 (remote_write 실패)**

| 원인 | 확인 | 대처 |
|------|------|------|
| SigV4 서명 실패 | Prometheus 로그에 `403`/`AccessDenied` | IRSA 역할에 `aps:RemoteWrite` 권한, `sigv4.region` 설정 확인 |
| 엔드포인트 오타 | remote_write URL 오류 | AMP 워크스페이스의 정확한 `/api/v1/remote_write` URL |
| 시계 편차 | 노드 시간 불일치로 서명 만료 | 노드 NTP 동기화 |
| 카디널리티 초과 | AMP 쓰기 제한/스로틀 | `recording-rules`로 사전 집계, go_*/process_* 드롭, target-sharding 적용 |

**진단 명령**
```bash
kubectl logs <prometheus-pod> -n monitoring | grep -i "remote_write\|403\|sigv4"
# 로컬 Prometheus UI에서 타깃 up 상태, 큐 지연(prometheus_remote_storage_*) 확인
```

> **참고**: AMP는 내부적으로 Cortex 기반이며 보존기간은 고정입니다. 장기 보관이 필요하면
> S3 아카이브(Lambda 내보내기 + Glacier 계층화)를 별도 구성합니다.

**증상: 50+ 인스턴스에서 수집이 밀린다**
- `prometheus/target-sharding.yaml`의 hashmod 기반 샤딩(StatefulSet, `POD_SHARD_ID`)으로 부하 분산

---

### 4.4 Amazon Managed Grafana(AMG)

| 증상 | 원인 | 대처 |
|------|------|------|
| 대시보드 패널 "No data" | 데이터소스 미연결/쿼리 오류 | AMP 데이터소스 연결·`Test`, 패널 PromQL 점검 |
| **403 Access Denied** | Grafana에 AMP 쿼리 권한 없음 | `aws grafana update-permissions`로 Admin 등록, 워크스페이스 IAM 역할에 `aps:QueryMetrics` |
| 로그인 불가 | 인증 방식 | AMG는 `--authentication-providers`에 **AWS_SSO/SAML만** 허용 (AWS_IAM 불가) |
| 지표는 있는데 패널만 빔 | 레코딩 룰 메트릭명 불일치 | 대시보드가 참조하는 `db:` 프리픽스 메트릭이 실제 생성되는지 확인 |

---

### 4.5 알림 (Alertmanager / SNS)

| 증상 | 원인 | 대처 |
|------|------|------|
| 알림이 안 온다 | 알림 규칙 미로딩 | `alerting/alert-rules/*.yaml`이 AMP rule-groups-namespace에 등록됐는지 |
| SNS 미수신 | 구독 미승인/권한 | SNS 토픽 구독 확인(이메일 confirm), 토픽 정책, `ACCOUNT_ID`는 STS로 동적 확보 |
| 알림 폭주 | 그룹핑/억제 미설정 | `group_by(db_instance)`, inhibit(Critical이 Warning 억제), repeat_interval 조정 |

**진단**
```bash
# AMP 알림 규칙 네임스페이스 확인
aws amp list-rule-groups-namespaces --workspace-id <ws-id>
# SNS 구독 상태
aws sns list-subscriptions-by-topic --topic-arn <arn>
```

---

### 4.6 Bedrock AgentCore (AI 진단 에이전트)

이 플랫폼은 **관리형 Harness(선언적 config)** 방식이며, 흐름은
`CloudWatch Alarm → EventBridge → Lambda → InvokeHarness` 입니다.

| 증상 | 원인 | 대처 |
|------|------|------|
| 에이전트가 트리거 안 됨 | EventBridge 규칙 매칭 실패 | 알람 이름 prefix(`aiops-`) 확인, `eventbridge/*_rule.json` 패턴 점검 |
| InvokeHarness 실패 | ARN 형식/권한 | `arn:aws:bedrock-agentcore:...:harness/<id>` 형식 확인, Lambda 실행역할에 invoke 권한 |
| 진단은 되는데 조치 안 됨 | 자격증명 분리 | readonly와 action Secret 분리(`readonly_secret_arn`/`action_secret_arn`), Policy Engine 허용 여부 |
| 응답 지연/과금 과다 | 대용량 시계열 | 시계열 압축(LTTB, `MAX_DATAPOINTS`), CloudWatch GetMetricData batch |
| 위험 조치 실행 우려 | 정책 미분리 | Policy Engine이 LLM 추천을 별도 검증(CRITICAL=차단, EXPLAIN ANALYZE=승인 필요, VACUUM FULL 차단) |

**진단**
```bash
aws logs tail /aws/lambda/<invoke-harness-fn> --follow    # Lambda 호출 로그
# EventBridge 규칙/타깃 확인
aws events list-rules --name-prefix aiops-
```

> **HITL(Human-in-the-loop)**: 파괴적 조치는 SNS/Slack 승인 후에만 수행되도록 구성돼 있습니다.
> 운영 초기에는 **Report-Only 모드**(조치 미수행, 권고 리포트만)로 시작해 신뢰를 쌓은 뒤
> Hybrid/Auto-Execute로 단계적 전환을 권장합니다(`ai-agent/config/operation_modes.yaml`).

---

### 4.7 네트워크 (VPC / 보안그룹 / 피어링)

수집 실패의 상당수는 네트워크입니다. `network/connectivity-guide.md` 참조.

| 증상 | 확인 | 대처 |
|------|------|------|
| Exporter→DB 타임아웃 | 보안그룹 인바운드 | DB SG에 EKS 노드 SG(또는 CIDR)에서 해당 포트 허용 |
| 다른 VPC의 DB 안 붙음 | 피어링/TGW 경로·라우팅 | `network/vpc-peering.yaml`, 양쪽 라우트 테이블 |
| DynamoDB만 됨 | DynamoDB는 네트워크 불필요(CloudWatch API) | 정상 — 나머지 엔진의 네트워크만 점검 |
| DNS 이름 해석 실패 | 프라이빗 호스팅 존/enableDnsHostnames | VPC DNS 설정, 피어링 DNS resolution 활성 |

```bash
kubectl exec -it <exporter-pod> -n monitoring -- nc -zv <db-endpoint> <port>
kubectl exec -it <exporter-pod> -n monitoring -- nslookup <db-endpoint>
```

---

### 4.8 Auto-Discovery (자동 대상 등록)

CronJob이 주기적으로 신규 DB를 탐지해 Exporter를 배포합니다(`auto-discovery/`).

| 증상 | 원인 | 대처 |
|------|------|------|
| 신규 DB가 자동 등록 안 됨 | CronJob 실패/권한 | `kubectl get cronjob,job -n monitoring`, `auto-discovery/discovery.sh` 로그, `ai-agent/setup/iam_policy.json`의 describe 권한 |
| EC2/온프레미스 DB 미탐지 | Auto-Discovery는 AWS 리소스 대상 | 수동 등록 사용(`scripts/add-target.sh`, `config/manual_targets.yaml`) |
| 인스턴스별 Secret 충돌 | 동적 Secret 이름 | md5 해시 기반 인스턴스 전용 Secret 생성 확인 |

---

## 5. 엔진별 수집 실패 대표 원인

| 엔진 | 대표 실패 원인 | 대처 |
|------|---------------|------|
| **MySQL** | `DATA_SOURCE_NAME` 제거(v0.15+) | `.my.cnf` Secret 마운트 + `--config.my-cnf` |
| **PostgreSQL** | `DATA_SOURCE_URI/USER/PASS` 미설정, `pg_stat_statements` 미설치 | 환경변수 확인, `CREATE EXTENSION pg_stat_statements` |
| **SQL Server** | 이미지 태그 오타, 커스텀 쿼리 미지원 | `awaragi/...:0.7.1`, 커스텀은 `sql_exporter` |
| **Oracle** | exporter 유지보수 중단, RDS vs ODB 차이 | 공식 `oracle-db-appdev-monitoring`, ODB@AWS는 네트워크 구조 상이 |
| **Valkey/Redis** | TLS/AUTH, ElastiCache 일부 CONFIG 제한 | TLS 옵션, 파라미터 그룹으로 설정, 클러스터 모드는 노드별 접속 |
| **DynamoDB** | (네트워크 불필요) IRSA 권한 | CloudWatch/`cloudwatch:GetMetricData` 권한, YACE/CW receiver 설정 |

---

## 6. 운영 점검 루틴

**매일**
- `kubectl get pods -n monitoring` — 전 Exporter Running/Ready
- AMG 핵심 대시보드 — 엔진별 `up`, 알림 발생 여부

**매주**
- AMP 카디널리티/쓰기 사용량 추세
- 알림 발생 이력 리뷰 (오탐/누락 튜닝)
- Auto-Discovery 신규/삭제 대상 반영 확인

**매월**
- 커스텀 메트릭 수집 주기(초/분/시간) 부하 대비 재조정 (`custom-metrics/monitoring-config.yaml`)
- IRSA/Secret 로테이션 점검
- AI 에이전트 진단 이력·조치 승인 로그 감사

---

## 7. 부록: 자주 쓰는 진단 명령 모음

```bash
# --- EKS / Pod ---
kubectl get pods -n monitoring -o wide
kubectl describe pod <pod> -n monitoring
kubectl logs <pod> -n monitoring --previous
kubectl get events -n monitoring --sort-by=.lastTimestamp | tail -30

# --- Exporter 지표/네트워크 ---
kubectl exec -it <pod> -n monitoring -- wget -qO- localhost:<port>/metrics | head
kubectl exec -it <pod> -n monitoring -- nc -zv <db-endpoint> <port>
kubectl exec -it <pod> -n monitoring -- nslookup <db-endpoint>

# --- Prometheus remote_write / AMP ---
kubectl logs <prometheus-pod> -n monitoring | grep -i "remote_write\|403\|sigv4"
aws amp list-rule-groups-namespaces --workspace-id <ws-id>

# --- Grafana 권한 ---
aws grafana list-permissions --workspace-id <amg-ws-id>

# --- 알림 ---
aws sns list-subscriptions-by-topic --topic-arn <arn>

# --- AI 에이전트 ---
aws events list-rules --name-prefix aiops-
aws logs tail /aws/lambda/<invoke-harness-fn> --follow
```

---

## 8. 문제 해결 순서 요약 (한 장 요약)

1. **증상 정의** — "무엇이 안 보이나/안 되나"
2. **흐름 지도(3장)** 로 끊긴 단계 좁히기 (①DB→⑦패널)
3. 해당 **컴포넌트 절(4장)** 의 표에서 원인 후보 확인
4. **진단 명령(7장)** 으로 사실 확인
5. 대처 적용 → 재확인 (`up` 지표, 대시보드)
6. 재발 방지 — 알림 규칙/샤딩/권한/네트워크 근본 수정

> 이 플랫폼은 오픈소스 + AWS 관리형만으로 구성되어 벤더 종속이 없으며,
> 문제 대부분은 **네트워크·권한(IRSA/Secret)·Exporter 설정** 세 범주에서 발생합니다.
> 이 세 가지를 먼저 의심하면 빠르게 해결할 수 있습니다.
