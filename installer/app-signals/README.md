# CloudWatch Application Signals + App → DB RCA / 앱 → DB까지 이어 보는 RCA

> Optional **add-on module**. Like the other modules it is run separately — `deploy.sh` / `cleanup.sh` do not call it.
> 선택 **애드온 모듈**입니다. 다른 모듈처럼 따로 실행하며, `deploy.sh`·`cleanup.sh`는 이 모듈을 부르지 않습니다.

The platform already collects engine-level DB metrics (exporters → AMP). That tells you *the DB was busy*, but not
*which request of which service was slow, and why*. This module adds the application side — Application Signals
golden metrics, service dependencies and traces — and a rule-based RCA CLI that walks from an app operation down to
the SQL statement and the DB engine state, using this platform's HA-deduplicated `dbha:*` series.

이 플랫폼은 DB 엔진 지표(exporter → AMP)를 이미 모읍니다. 그것만으로는 "DB가 바빴다"까지만 보이고, 어느 서비스의 어느 요청이
왜 느렸는지는 이어지지 않습니다. 이 모듈은 앱 쪽 신호(Application Signals 골든 지표·의존성·트레이스)를 더하고, 앱 오퍼레이션
→ 의존성 호출 → SQL 문장 → DB 엔진 상태까지 짚는 규칙 기반 RCA CLI를 제공합니다. 엔진 지표는 이 플랫폼의 HA 정규 시계열
(`dbha:*`, exporter replica 2개 중복 제거)을 씁니다.

```
customer app (annotated) ──ADOT SDK (injected by add-on)──▶ CloudWatch agent ──▶ Application Signals / X-Ray
        │  SQL / Redis calls                                                              │
        ▼                                                                                 │
existing RDS · Aurora · ElastiCache ◀── exporters (replica 2) ──▶ Prometheus ──▶ AMP (dbha:*)
                                                                                          ▼
                                                          app-signals/rca/rca.py reads both (read-only)
```

## What it does / 하는 일

| Step | `enable-app-signals.sh` (called by `deploy-app-signals.sh` per cluster) |
|---|---|
| 0 | Checks the **application** EKS cluster has an IAM OIDC provider. If not — or if the check itself fails (e.g. AccessDenied) — stops without changing anything / OIDC 공급자가 없거나 확인할 수 없으면 아무것도 바꾸지 않고 멈춤 |
| 1 | If `amazon-cloudwatch-observability` already exists and is **not ours** (no platform tag, or another `project_name`): the add-on and IAM role are not created or changed, warning only (steps 4–5 are account-wide and still run) / 원래 있던 add-on이면 add-on·역할은 만들거나 바꾸지 않음 |
| 2 | Checks before any change: an IAM role with the same name that is not ours → stop (its trust policy is not modified); add-on version — not configured: cluster default for a new install, **the installed version for an update** (never moved back); the config keys against the add-on schema / 바꾸기 전에 모두 확인 |
| 3 | IRSA role `${project}-${cluster}-cw-agent` (64-char IAM limit; override with `ROLE_NAME`) (CloudWatchAgentServerPolicy + AWSXrayWriteOnlyAccess), then the add-on with Application Signals on, **container logs off**, **auto-monitor-all off** (only annotated workloads are instrumented), `--resolve-conflicts NONE` |
| 4 | `application-signals start-discovery` (once per account/region) |
| 5 | *(opt-in, account-wide)* Transaction Search: X-Ray spans → CloudWatch Logs `aws/spans`. **Skipped if already enabled, or if the current setting cannot be read** (your indexing rate is kept) |

Ownership is decided by the AWS tags `ManagedBy=db-monitoring-platform` **and** `Project=<project_name>` (two deployments
with different project names sharing an app cluster do not take over each other's add-on). A marker
`.generated/app-signals/<cluster>.{addon,role}` (`account|region|name|project`) is written *before* each create, so an
interrupted run can still be cleaned up; `cleanup-app-signals.sh` deletes a resource only if the marker matches the current
account/region **and** the resource still carries both tags. A failed delete, or a marker from another account/region,
keeps the marker (exit 1) so you can re-run with the right credentials. A failure on one cluster does not stop the
others; failed clusters are listed and the run exits 1.
소유는 AWS 태그(ManagedBy + Project)로 판단합니다. 표시 파일은 만들기 직전에 남기고, 정리는 표시의 계정·리전과 태그가 모두
맞을 때만 합니다. 삭제가 실패했거나 다른 계정의 표시면 표시를 남겨 다시 실행할 수 있습니다.

## Enable / 켜기

```bash
./deploy.sh                                       # 1) base pipeline, unchanged / 기본 파이프라인 (그대로)
./app-signals/deploy-app-signals.sh --dry-run     # 2) this module: plan / 계획만
./app-signals/deploy-app-signals.sh               #    apply to config.yaml eks.cluster_name
./app-signals/deploy-app-signals.sh my-app-eks other-app-eks   # or the application clusters / 앱 클러스터 지정
```

Defaults come from `config.yaml` (`project_name`, `aws_region`, `eks.cluster_name`); override with environment
variables / 환경 변수로 바꿀 수 있습니다:

| Variable | Default | |
|---|---|---|
| `APP_SIGNALS_CLUSTERS` | `eks.cluster_name` | space-separated application clusters / 공백 구분 |
| `ADDON_VERSION` | install: cluster default · update: installed version | pin in production / 운영에서는 고정 권장 |
| `CONTAINER_LOGS` | `false` | Fluent Bit container logs (CloudWatch Logs billing) |
| `TRANSACTION_SEARCH` / `SPAN_INDEXING_PERCENT` | `false` / `1` | **account-wide** / 계정 단위 변경 |
| `ROLE_NAME` | `${project}-${cluster}-cw-agent` | if the name exceeds 64 chars / 64자를 넘을 때 |

Then annotate the workloads you want to trace and restart them — nothing is patched automatically.
그다음 추적할 워크로드에 주석을 붙이고 재시작합니다. 자동으로 patch하지 않습니다.

```yaml
spec:
  template:
    metadata:
      annotations:
        instrumentation.opentelemetry.io/inject-python: "true"   # or inject-java / inject-nodejs / inject-dotnet
```

Gunicorn/uWSGI (pre-fork) Python apps also need `OTEL_AWS_PYTHON_DEFER_TO_WORKERS_ENABLED=true` and the SDK started in
each worker (AWS docs: Application Signals, Python). / pre-fork Python 서버는 워커마다 SDK를 시작해야 합니다.

## RCA

```bash
pip install boto3 pyyaml
python3 app-signals/rca/rca.py --environment eks:my-app-eks/my-namespace --service checkout \
    --operation "POST /orders" --start 2026-11-02T05:10:00Z --end 2026-11-02T05:20:00Z --output rca.md
# times without a zone are UTC; default end = now - 3 min (CloudWatch lag)
# --format json  for automation / 자동화·에이전트 입력용
# --no-logs-insights  skip aws/spans queries (billed by data scanned) / 스캔량 과금 질의 생략
```

1. **Golden metrics** of the entry service (latency p99·avg, traffic, fault, error, runtime/Container Insights CPU), incident vs baseline window
2. **Dependency ranking** from `ListServiceDependencies` metric references
3. **Walk down** to the worst instrumented downstream service (host:port remote names are matched to `ListServices`)
4. **Traces**: slow `db.statement` from Transaction Search (if enabled), X-Ray root causes
5. **DB engine** via the dependency's `RemoteResourceIdentifier`:
   - endpoint listed in `config.yaml` `databases.*` → its `name` (= this platform's `db_instance` label)
   - otherwise RDS cluster → writer/reader instance IDs **and** the cluster ID (auto-discovery cluster fallback label),
     ElastiCache replication group → members
   - order: AMP `dbha:*` for those instances (default workspace `.generated/amp-workspace-id`) → CloudWatch for the RDS/
     ElastiCache IDs → last resort engine-wide AMP values. Engine-wide values may belong to another DB, so they are
     listed as "참고(근거로 세지 않음)" only: they **never decide the cause** (→ `db_wait_unconfirmed`) or the confidence
6. **Hypotheses + confidence** (lock → scan → cache → saturation → load), confidence = number of evidence layers.
   This is the rule engine's own grading; it is not an independent confirmation.
   확신도는 규칙 엔진의 자체 판정입니다. 근거 출처가 많다고 해서 독립적으로 확인됐다는 뜻은 아닙니다.

| Engine | Lock / scan evidence used | Needs |
|---|---|---|
| Aurora MySQL | `dbha:mysql_global_status_innodb_row_lock_*`, slow queries, rows read | default exporter |
| Aurora PostgreSQL | `pg_stat_user_tables_seq_tup_read` (dedup at query time), `dbha:pg_stat_*`, active sessions | default exporter |
| RDS SQL Server | `dbha:sqlserver_rt_blocking_sessions_blocked_count`, `dbha:sqlserver_std_wait_stats_wait_time_ms{wait_type=~"LCK_M_.*"}` | custom grade **bronze+** (blocking) / **silver+** (wait stats) |
| ElastiCache Valkey/Redis | `dbha:redis_keyspace_*`, evictions, clients, memory | default exporter |

Oracle and DynamoDB are not covered by the RCA walk yet. / Oracle·DynamoDB는 아직 RCA 경로에 없습니다.

Read-only permissions / 필요한 권한(읽기 전용): `cloudwatch:GetMetricData`, `application-signals:ListServices`,
`application-signals:ListServiceDependencies`, `logs:StartQuery`, `logs:GetQueryResults` (aws/spans),
`xray:GetTraceSummaries`, `rds:DescribeDBClusters`, `rds:DescribeDBInstances`, `elasticache:DescribeReplicationGroups`,
`aps:QueryMetrics`. Missing sources are skipped and listed under "data sources" in the report.

## SLO, alarm, dashboard / SLO·알람·대시보드

```bash
# per service/operation, after it has reported metrics for ~10 minutes / 지표가 나온 뒤 서비스·오퍼레이션마다
aws cloudformation deploy --stack-name my-db-monitoring-slo-checkout-post-orders \
  --template-file app-signals/slo/app-signals-slo-cfn.yaml \
  --parameter-overrides Environment=eks:my-app-eks/my-namespace ServiceName=checkout "OperationName=POST /orders" \
      SloNamePrefix=checkout-post-orders AlarmTopicArn=$(cat .generated/sns-topic-arn)
```

Use one stack per service/operation (the stack name includes the prefix). These stacks are yours: the cleanup does not
delete them — `aws cloudformation delete-stack --stack-name <name>`. / SLO 스택은 직접 지웁니다.

`dashboards/grafana-rca-app-to-db.json` is **not** auto-imported (it needs a CloudWatch data source, which `deploy.sh`
does not create). Add a CloudWatch data source in AMG, then import it and set `environment`, `service`, `cluster`,
`namespace`. / CloudWatch 데이터소스를 AMG에 추가한 뒤 직접 가져옵니다.

## Cleanup / 정리

```bash
./app-signals/cleanup-app-signals.sh --dry-run    # every cluster with an ownership marker / 표시 파일이 있는 클러스터 전부
./app-signals/cleanup-app-signals.sh
./cleanup.sh                                      # base pipeline afterwards / 기본 파이프라인은 그다음
```

Removes the add-on and IAM role this module created (marker + tags checked). It keeps SLO stacks, start-discovery,
Transaction Search settings (account-wide) and your workload annotations. If it fails, `.generated/app-signals/` is kept
for a re-run. Run it before `./cleanup.sh` if the monitoring cluster is also an application cluster (the IAM role
survives cluster deletion). / IAM 역할은 클러스터를 지워도 남으므로 `./cleanup.sh` 전에 실행합니다.

## Verification status / 검증 범위

| Evidence | What | Strength |
|---|---|---|
| **This module on a live EKS (2026-11-04, us-west-2, 1 run)** | `deploy-app-signals.sh` (dry-run → apply, settings read from `config.yaml`) on the AWS_AI_DBOPS_WORKSHOP cluster: add-on v7.0.0-eksbuild.1 ACTIVE with tags `ManagedBy`/`Project`, IRSA role, markers. The WORKSHOP demo apps (Python·Node.js) were auto-instrumented by this add-on; a second installer with another project name left it untouched. `rca.py` on real fault runs: mysql-lock → **lock contention [high]** (AMP `dbha:*` via `--config` mapping), app-cpu → **app CPU, not the DB [medium]**. `cleanup-app-signals.sh` (all markers) removed the add-on, role and markers | 1 live run |
| Same code, WORKSHOP repo, live (same day) | 5 fault scenarios with the same `rca.py`: lock (MySQL), blocking (SQL Server), cache miss, app CPU as expected; pg-slow-query not, because the WORKSHOP PostgreSQL exporter scrape failed (`up=0`, no `pg_*` in AMP) | 1 live run |
| This repo, offline | `python3 scripts/tests/app_signals_wiring_test.py` — 87 checks with a fake `aws` (macOS bash 3.2): OIDC gate, foreign or other-project add-on/role untouched, schema checked before any change, installed version kept on update, Transaction Search untouched when unreadable, tag-checked cleanup, failed delete / cross-account / empty marker keeps markers with exit 1, `deploy.sh`/`cleanup.sh`/config do not reference this module, runner cluster selection and failure handling, all-markers cleanup. Reverting each safety fix makes it fail. `python3 -m unittest discover -s app-signals/rca/tests` — 31 tests incl. every `dbha:*` name is defined in `prometheus/recording-rules-*.yaml`, dedup labels follow `contract.stripped_labels`, engine-wide values never decide the cause, pod CPU preferred over Python runtime CPU | static / offline |

Found on the live run: with pre-fork Python servers (gunicorn) the Application Signals runtime CPU metric stays near 0, so
`rca.py` uses Container Insights pod CPU first (measured 0.23% → ~10%). Not yet run with this repo's own `deploy.sh`
environment (the live run used the WORKSHOP cluster and DBs). / 이 저장소 `deploy.sh`로 만든 환경에서는 아직 돌려 보지 않았습니다.

## Cost / 요금

Application Signals, Container Insights (enhanced observability) metrics, X-Ray span ingestion and — if enabled —
Transaction Search indexing and `aws/spans` logs. Indexing up to 1% has no additional charge (AWS docs). Container
logs are off by default. / 컨테이너 로그는 기본으로 꺼져 있습니다.
