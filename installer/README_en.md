# AWS database monitoring installer

[한국어](README.md) | **English**

This installer attaches engine-level monitoring to AWS databases that are already in operation. `deploy.sh` deploys Prometheus, Exporters, alerts and dashboards on EKS, and `cleanup.sh` cleans up only what this installation created. It does not create sample DBs or load generators.

This directory is a tree that used to be a separate repository and was moved to `installer/` ([source and boundary](INTEGRATION_SOURCE.md)). All commands and paths in this document are relative to `installer/`, so run `cd installer` from the repository root before you run them.

[Installer console (web UI)](console/README_en.md) · [CloudFront installer console quick start](console/QUICK_START_en.md) · [Step-by-step workshop source](workshop/installer/README.md) (Korean) · [Application Signals add-on](app-signals/README.md) · [Auto-discovery](auto-discovery/README.md) (Korean) · [Collector application boundary](custom-metrics/COLLECTOR_SYNC_NOTES_ko.md) (Korean) · [Collection intervals](docs/custom-metrics-3tier-interval-implementation_ko.md) (Korean) · [Document index](docs/db-monitoring-document-index_ko.md) (Korean)

---

> ## ⚠️ Sample Code Disclaimer
>
> This is **sample code**, provided for **non-production, educational/demonstration
> purposes only**. It is not intended for production use without further review,
> hardening, and testing. You are responsible for reviewing, securing, and adapting
> this code before any production use. Provided under the **MIT-0** license with no
> warranty. Always run `cleanup` after testing to avoid ongoing AWS charges.

[![License: MIT-0](https://img.shields.io/badge/License-MIT--0-yellow.svg)](LICENSE)

---

## Three ways to install

You can run the same `deploy.sh` and `cleanup.sh` in three ways.

| Method | Where to open it | Guide |
|---|---|---|
| Unified console | The **Install · deploy** menu of the unified console. It uses the same sign-in as AI incident response and Central management | [Workshop guide](https://d31cbprld1nms3.cloudfront.net/en/index.html) (follow the screens from the beginning), [Install the unified console with one CloudFormation stack](../unified-console/host/QUICK_CREATE_en.md), [Running the unified console](../unified-console/README_en.md) |
| Standalone installer console | A web console that has only the installation screens. You open it through a CloudFront address, SSM port forwarding or a local run | [CloudFront quick start](console/QUICK_START_en.md), [installer console README](console/README_en.md) |
| CLI | You write `config.yaml` yourself and run `./deploy.sh` | This document |

The console builds `config.yaml` from the wizard input and passes it to `deploy.sh --config`. The screen layout and the menu names are in the [installer console README](console/README_en.md).

## Architecture

```
┌──────────────────────────────── EKS cluster ─────────────────────────────────┐
│ namespace: db-monitoring                                                     │
│                                                                              │
│  Prometheus ──(rules)──▶ Alertmanager ──▶ SNS topic ──▶ email subscription   │
│      ▲    └─ kept on a PV (gp3)                                              │
│      │                                   Grafana (ClusterIP, 9 dashboards)   │
│      │ scrape                                                                │
│  ┌───┴──────────────────────────────────────────────────────────────────┐    │
│  │ Exporter Deployment per DB (2 by default, on different nodes)        │    │
│  │  mysqld_exporter + sql_exporter   postgres_exporter                  │    │
│  │  mssql exporter + sql_exporter    oracle exporter    redis_exporter  │    │
│  └───┬──────────────────────────────────────────────────────────────────┘    │
│      │ YACE (CloudWatch metrics, optional) CronJob: central sync             │
│      │                                     CronJob: auto-discovery (optional)│
└──────┼───────────────────────────────────────────────────────────────────────┘
       ▼ DB ports (the installation adds security group rules and VPC peering)
  Aurora / RDS MySQL · PostgreSQL · SQL Server · Oracle, ElastiCache
```

The diagram above shows the default backend (`backend.type: eks`). If you choose `managed`, Prometheus sends metrics to Amazon Managed Service for Prometheus (AMP) with remote_write, the rules and Alertmanager are in AMP, and the dashboards are in Amazon Managed Grafana (AMG). The differences are described in [Metrics backend](#metrics-backend).

## Supported engines

| Engine | `config.yaml` key | Collector (image version) | Port |
|---|---|---|---|
| MySQL / Aurora MySQL | `databases.aurora_mysql` | mysqld_exporter v0.16.0 + sql_exporter 0.14.3 sidecar (custom SQL) | 9104 / 9399 |
| PostgreSQL / Aurora PostgreSQL | `databases.aurora_postgresql` | postgres_exporter v0.16.0 | 9187 |
| SQL Server (RDS) | `databases.rds_sqlserver` | awaragi prometheus-mssql-exporter v1.3.0 + sql_exporter 0.14.3 sidecar | 4000 / 9399 |
| Oracle (RDS) | `databases.rds_oracle` | Oracle observability-exporter 2.5.0 (change it with `ORACLE_EXPORTER_IMAGE`) | 9161 |
| ElastiCache (Redis / Valkey) | `databases.elasticache_redis` | redis_exporter v1.62.0 | 9121 |
| DynamoDB | `databases.dynamodb` | YACE v0.55.0 (CloudWatch metrics) | 5000 |

- The installer console also puts plain RDS MySQL and PostgreSQL under the `aurora_mysql` and `aurora_postgresql` keys. An Aurora cluster is registered as one entry with its writer endpoint.
- DynamoDB has no connection information. It is collected only when `monitoring.cloudwatch.mode` is not `off`.
- The engines that auto-discovery finds are mysql, postgresql, sqlserver, redis and dynamodb. Register Oracle directly in `config.yaml`.

## Prerequisites

When it starts, `deploy.sh` checks the following and does not start the deployment if anything is missing.

| Item | What is checked |
|---|---|
| CLI | `aws`, `kubectl`, `eksctl`, `helm`, `python3`, `jq` |
| Python module | PyYAML (`python3 -c 'import yaml'`) |
| `yq` | If it is missing, it is downloaded and installed into `~/.local/bin` (`wget` required). `cleanup.sh` does not install it automatically, so `yq` must be present |
| AWS credentials | `aws sts get-caller-identity` must succeed |
| IAM Identity Center | Required only for `backend.type: managed` (AMG). The `eks` backend does not need it |

Other things to prepare:

- An **existing VPC** for EKS and 2 or more private subnets in different Availability Zones. `deploy.sh` does not create a VPC. The subnets need an outbound path to download images and Helm charts.
- A read-only **monitoring account** for each DB, and a Secrets Manager secret that holds its password. The secret value is either the plain password string or JSON with a `password` field.
- A network path from the EKS nodes to the DB ports. The installation can add the DB security group inbound rules and VPC peering within the same account through the `network` settings.

## Quick start (CLI)

```bash
cd installer
cp config.example.yaml config.yaml
vi config.yaml                      # fill in the account, Region, VPC, subnets and DBs

./deploy.sh --dry-run               # checks only the tools, credentials and settings, then exits
./deploy.sh                         # from EKS creation to collection verification
```

| Option | Behavior |
|---|---|
| `--dry-run` | Checks the prerequisites, loads and validates the settings, and then exits. It does not create resources such as EKS or IAM (it does call STS to check the credentials) |
| `--skip-eks` | Does not create EKS and uses the existing cluster named in `eks.cluster_name`. It stops if that cluster does not exist. Use this option for a redeployment too |
| `--config FILE` | Uses another settings file instead of `config.yaml` |
| `--help` | Prints the list of options |

You can create the monitoring accounts with `scripts/create-monitoring-user.sh` (`mysql`, `postgresql`, `sqlserver`, `redis`). Pass the administrator password as an environment variable, and wrap it in single quotes if it contains special characters.

```bash
ADMIN_PASSWORD='<administrator password>' ./scripts/create-monitoring-user.sh mysql -h <DB endpoint> -u admin
./scripts/create-monitoring-user.sh postgresql -h <DB endpoint> --dry-run   # only prints the SQL to run
```

This script only creates the account. You must store the password in Secrets Manager separately; the **Create monitoring accounts** screen of the installer console does both.

When the deployment finishes, check the `수집 경로 검증` (collection path verification) result at the end of the log. `./scripts/check-status.sh [config.yaml]` shows EKS, Pods, Prometheus targets, AMP and recent alerts at once.

## config.yaml

`config.example.yaml` contains all keys and their descriptions. The keys that you change most often are these.

| Key | Default | Meaning |
|---|---|---|
| `project_name` | `my-db-monitoring` | Prefix of resource names such as IAM roles and the SNS topic |
| `aws_region`, `aws_account_id` | None (required) | Region to deploy to and the 12-digit account ID |
| `eks.cluster_name` | `db-monitoring-eks` | Cluster to create (without `--skip-eks`) or to reuse |
| `eks.version`, `eks.node_instance_type` | `1.32`, `m5.large` | Version and node type of a new cluster |
| `eks.node_count` / `node_min` / `node_max` | 3 / 2 / 5 | Size of the managed node group `monitoring-nodes` |
| `eks.vpc_id`, `eks.subnet_ids` | None (required) | Existing VPC and private subnets |
| `backend.type` | `eks` | `eks` or `managed` |
| `backend.eks.retention` / `prometheus_storage` | `15d` / `100Gi` | Retention period and Prometheus PV size of the EKS backend |
| `backend.eks.grafana_storage` / `alertmanager_storage` | `10Gi` / `2Gi` | Grafana and Alertmanager PV sizes |
| `backend.eks.amp_mirror.enabled` | `false` | Also sends the metrics of the EKS backend to AMP |
| `monitoring.exporter_ha`, `monitoring.default_replicas` | `true`, 2 | Places 2 Exporters per DB on different nodes |
| `monitoring.default_grade` | `gold` | Scope of custom metrics. A per-DB `grade` overrides it |
| `monitoring.cloudwatch.mode` | `off` | `off` / `exclusive` / `essential` / `full` |
| `monitoring.cloudwatch.scope` | `declared` | `declared` or `account` |
| `monitoring.auto_discovery.enabled` | `false` | Auto-discovery |
| `monitoring.daily_reporting.enabled` | `false` | Daily change report collector |
| `alerting.enabled`, `alerting.email_endpoints` | `true`, `[]` | SNS topic and email subscriptions |
| `network.db_security_group_ids`, `network.create_vpc_peering`, `network.db_vpc_ids` | `[]`, `false`, `[]` | Path to reach the DBs |

Format of the DB entries:

```yaml
databases:
  aurora_mysql:
    - name: "orders-mysql"                 # db_instance in dashboards and metrics; also used as the Kubernetes name
      endpoint: "orders.cluster-xxxx.ap-northeast-2.rds.amazonaws.com"
      port: 3306
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:orders-monitor"
      grade: "silver"                      # optional. If absent, monitoring.default_grade
  aurora_postgresql:
    - name: "billing-pg"
      endpoint: "billing.cluster-xxxx.ap-northeast-2.rds.amazonaws.com"
      port: 5432
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:billing-monitor"
  rds_sqlserver:
    - name: "game-mssql"
      endpoint: "game.xxxx.ap-northeast-2.rds.amazonaws.com"
      port: 1433
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:game-monitor"
      database: "payments"                 # optional. Default DB of the collection connection (if empty, the login's default DB)
  rds_oracle:
    - name: "erp-oracle"
      endpoint: "erp.xxxx.ap-northeast-2.rds.amazonaws.com"
      port: 1521
      service_name: "ORCL"
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:erp-monitor"
  elasticache_redis:
    - name: "session-cache"
      endpoint: "master.session.xxxx.apn2.cache.amazonaws.com"
      port: 6379
      tls_enabled: true
      auth_token_secret_arn: ""            # leave empty if you do not use AUTH
  dynamodb:
    - table_name: "UserSessions"           # "*" means every table in the Region
```

Do not write passwords directly in this file. When you deploy with the installer console, the console regenerates this file, so for console deployments change the values on the screen.

## Metrics backend

| | `eks` (default) | `managed` |
|---|---|---|
| Storage | Prometheus inside EKS, kept on a gp3 PV for `backend.eks.retention` | Prometheus sends remote_write to AMP (SigV4) |
| Rules and alerts | Prometheus rules + Alertmanager inside EKS → SNS | AMP rule namespaces + AMP Alertmanager → SNS |
| Dashboards | Grafana inside EKS (ClusterIP, not exposed externally) | AMG |
| Requirements | Works without IAM Identity Center | IAM Identity Center and a Grafana administrator group |

- A settings file without the `backend.type` key is read as `managed` if there is a trace of an AMP deployment (`.generated/amp-workspace-id` or `amp.existing_workspace_id`), and as `eks` if there is none.
- Open Grafana of the EKS backend with port forwarding. The deployment log prints the `kubectl port-forward` command and the command that retrieves the administrator password. If you use a console host, run `console/host/open-grafana.sh <host instance ID> [Region] [local port] --password` on your PC (AWS CLI v2 and the Session Manager plugin are required).
- The dashboards are 6 in `grafana/dashboards/` and 3 in `dashboards/`. If you deploy with `DASHBOARD_LANGUAGE=en`, the panel titles and descriptions are changed to English with `i18n/en.json` in each folder and then installed. The installer console uses the language of the screen that started the deployment.

### Metric mirror for AI incident response (`backend.eks.amp_mirror`)

AI incident response in the unified console reads its Prometheus evidence from AMP. With the `eks` backend, if you set `amp_mirror.enabled: true`, Prometheus inside EKS also sends the same metrics to an AMP workspace. Retention, Alertmanager and Grafana stay in EKS, and no rules or Alertmanager definition are loaded into AMP.

- `scope: database` (default) sends only the series that have the `db_engine` label, recording rule results (such as `dbha:*`), `aws_*` series and `ALERTS`. `scope: all` also sends the node and Kubernetes series.
- The default workspace alias is `<eks.cluster_name>-metrics`. You can specify an existing workspace with `existing_workspace_id`; a workspace that you specify is not deleted during cleanup.
- AMP ingestion, storage and query charges are added.
- The workspace gets the tag `MetricsMirrorOf=<EKS name>`. The **AI stack deployment** screen of the unified console selects the workspace by this tag and sets the metric label mode to "Installation wizard collector (identifier as is)".
- The wizard of the installer console turns this option on for a new installation. The CLI default is off.

## CloudWatch metric collection and storage scope

When `monitoring.cloudwatch.mode` is `off` (default), YACE is not deployed. `exclusive` collects only the CloudWatch-specific metrics that Exporters cannot provide, `essential` collects only the key metrics of each engine, and `full` collects everything. Rules that use CloudWatch metrics, such as the CPU utilization alert, are not evaluated with `off`.

`monitoring.cloudwatch.scope` sets the **scope to store** among the collected series.

- `declared` (default, also when the key is absent): stores only the series of the RDS and ElastiCache resources declared in `config.yaml` and of the DynamoDB tables that are named there. A cluster endpoint includes its member instances at deployment time. To include a new Aurora reader or cache node, redeploy.
- `account`: stores the series of the whole account.
- When `declared` is applied, the deployment calls STS `GetCallerIdentity` and the RDS and ElastiCache Describe operations to resolve the endpoints. A Describe permission error stops the deployment. The installation does not add these read permissions.
- A target whose endpoint could not be resolved or was not found (a custom CNAME, RDS Proxy and so on) is left out of storage with a warning.
- When auto-discovery is on, the RDS and ElastiCache filter is not applied, and the DynamoDB table selection is kept. `table_name: "*"` stores every table.
- This filter drops series before they are stored, so it does not reduce the API calls that YACE makes to discover and query the whole account, or their cost.

The installer console screen has no scope option. The console regenerates the YAML from the saved draft, so to use `account` in a console deployment, set `monitoring.cloudwatch_scope` to `account` in `draft.json` in the console data folder (only `declared` and `account` are accepted). If you edit only the generated YAML, the next deployment overwrites it.

## Collection paths and grades by engine

Custom metrics are divided into three tiers, and the grade decides which tiers are included.

| Grade | Tiers included |
|---|---|
| `gold` | realtime + standard + deep |
| `silver` | realtime + standard |
| `bronze` | realtime |
| `none` | No tier custom metrics. The default metrics of the Exporter are still collected |

| Engine | Path through which custom metrics are collected |
|---|---|
| MySQL | mysqld_exporter does not read arbitrary SQL, so sql_exporter in the same Pod collects them. `scripts/convert-mysql-collectors.py` converts the source `custom-metrics/mysql/{tier}.yaml` into `custom-metrics/mysql/sql-exporter/{tier}.yaml`, and the deployment loads this generated output into the ConfigMap `mysql-collectors`. The dedicated Service is `mysql-sqlexporter-<name>:9399`. The `none` grade also keeps the realtime collector |
| PostgreSQL | `scripts/build-pg-queries.py` merges the 2 base query files (`custom-metrics/postgresql-custom-queries.yaml`, `postgresql-nonaws-custom-queries.yaml`) and the tier files of the grade into one file and creates the ConfigMap `postgresql-custom-queries-{gold,silver,bronze,none}`. The merged query counts are gold 62, silver 46, bronze 20 and none 18. `none` also includes the base queries |
| SQL Server | The awaragi exporter (4000) collects the default metrics, and sql_exporter in the same Pod collects the custom metrics with `custom-metrics/sqlserver/{tier}.yaml`. The dedicated Service is `mssql-sqlexporter-<name>:9399` |
| Oracle | Uses `custom-metrics/oracle/official/{tier}.yaml`. With the `none` grade, the custom list is empty |
| Redis / Valkey | redis_exporter runs the script `custom-metrics/redis/redis-custom-metrics.lua` (ConfigMap `redis-custom-lua`) and exports the results as `redis_script_values{key=...}` |

- The default tier intervals are 10 seconds for realtime, 60 seconds for standard and 3600 seconds for deep; change them in `custom-metrics/monitoring-config.yaml`. For MySQL and SQL Server they go into `min_interval` of sql_exporter, and for Oracle into `scrapeinterval`. PostgreSQL runs realtime on every scrape and uses 60 and 3600 seconds as the cache time for standard and deep.
- The base deployment does not load the `optional-*`, `*nonaws*` (except the PostgreSQL base query file above), `ondemand-sql/` and `*.sql` files under `custom-metrics/`. The conditions for turning them on are in the [extension workflow](custom-metrics/README-extension-workflow.md) (Korean) and in the comments of each file.
- Among the built-in collectors of the Exporters, the ones with a heavy load are off and are turned on only with environment variables ([Environment variables](#environment-variables)).

## Add-ons

These are features that you choose to turn on on top of the base deployment. In the console, each add-on has its own screen; in the CLI, use the settings or scripts below.

| Add-on | How to turn it on in the CLI | What it does |
|---|---|---|
| Custom metrics grade | `monitoring.default_grade`, per-DB `grade` → redeploy | Applies the grades in the table above to each DB |
| Central sync | Included in the base deployment. Exclude it with `CENTRAL_SYNC_ENABLED=false` | The CronJob `custom-metrics-propagate` applies the common settings of each engine to the Exporters every 10 minutes. Operate it with `scripts/central-sync.sh status`, `sync-now`, `publish` and so on |
| Network connectivity | `network.*` → redeploy | Adds inbound rules from EKS to the DB security groups, and creates peering and routes to other VPCs in the same account. It records the IDs of the rules, routes and peering that it added in `.generated/` and deletes only those during cleanup |
| Auto-discovery | `monitoring.auto_discovery.{enabled,image,...}` → redeploy | The CronJob `db-discovery` finds DBs through the AWS API and attaches Exporters to them. It collects only from DBs that have a `/db-monitoring/<DB identifier>/credentials` secret (JSON `username` and `password`) in Secrets Manager. `image` must have the form `registry/repo@sha256:<64 characters>`, and `deploy.sh` does not build the image. The default schedule is `*/5 * * * *` |
| Multi-account | `monitoring.auto_discovery.accounts` | Auto-discovery assumes a read-only role in another account and finds the DBs in that account and Region. Create the role in the target account with `multi-account/target-role-cfn.yaml`. The default ExternalId is `db-monitoring-<target account ID>`. For the network path, see the [separate guide](multi-account/network-guide.md) (Korean) |
| Daily change report collector | `monitoring.daily_reporting.{enabled,image}` → redeploy | Compares DB parameter and schema changes once a day and reports them through SNS. It can be turned on only in a unified release that also contains the repository-root `ai-agent/`. The procedure is in the "Daily change report collector" section of the [installer console README](console/README_en.md) |
| Application Signals | `./app-signals/deploy-app-signals.sh [--dry-run] [cluster ...]` | Installs the CloudWatch Observability add-on on app clusters. `deploy.sh` and `cleanup.sh` do not call this module; remove it separately with `./app-signals/cleanup-app-signals.sh` |
| AI agent (legacy) | `ai-agent/setup/deploy.sh` | Connects an alert-handling Lambda to an AgentCore Runtime ARN that you prepared in advance. It is separate from the AI stack of the unified console and does not appear in the unified console menu |

## What the deployment does

`deploy.sh` proceeds in the following order and writes a `[STEP]` log line at each step.

1. **Preparation**: checks the tools and credentials, and loads and validates the settings. `--dry-run` ends here.
2. **Infrastructure**: creates the EKS cluster with `eksctl` (managed node group `monitoring-nodes`, OIDC, and the vpc-cni, coredns, kube-proxy and aws-ebs-csi-driver add-ons). With `--skip-eks`, this is skipped. It then creates the namespace `db-monitoring`, AMP and AMG or the metric mirror workspace depending on the backend, and the IRSA roles.
3. **Prometheus**: the Helm release `prometheus` (prometheus-community/prometheus chart).
4. **Exporters**: deploys only the engines in the settings, in the order MySQL → PostgreSQL → SQL Server → Oracle → Redis → CloudWatch.
5. **Wiring**: network rules, scrape configuration, central sync and recording rules. Then auto-discovery (if it is off, the CronJob that this installation created is suspended).
6. **Alerts and dashboards**: the SNS topic and email subscriptions, alert rules, the daily change report collector (0 replicas if it is off), and the Grafana or AMG dashboards.
7. **Collection path verification** and a summary of the results.

### Collection path verification

Creating resources is not the same as metrics coming in, so the deployment checks actual collection at the end.

- It restarts all collector Deployments and waits until they are ready. If one does not become ready, it adds the last error line of that container and the probable cause (connection limit, authentication failure, network) to the result.
- It checks the current scrape targets of Prometheus and the DB connection status.
- For each Exporter Pod, it checks that `mysql_up`, `pg_up`, `mssql_up`, `oracledb_up` or `redis_up` is 1 and was updated within the last 5 minutes.
- It checks that the representative metrics of each engine exist and were updated within the last 5 minutes. Missing custom metrics are recorded only as a warning.
- With the `managed` backend and the metric mirror, there must be no remote_write failures. With `managed`, it also checks that the latest metrics can be queried from AMP and from the AMG data source.

If any required item fails, the script ends with exit code 1 and prints `리소스는 배포했지만 수집 검증에 실패했습니다` (the resources were deployed, but collection verification failed). When a collector that auto-discovery attached cannot reach its DB, it is recorded only as a `⚠️` warning and is not counted as a failure.

### Files the deployment leaves

- `deploy-<date-time>.log`, `cleanup-<date-time>.log`: run logs.
- `.generated/`: IDs and ownership records of the created resources (AMP and AMG workspaces, the SNS topic, the security group rules, routes and peering that were added, the deployment identifier `deploy-fingerprint` and so on). `cleanup.sh` decides what to delete from these records, so do not delete them.

## Cleanup

```bash
./cleanup.sh --dry-run        # only shows what would be deleted
./cleanup.sh                  # deletes, asking for confirmation at each step
```

| Option | Behavior |
|---|---|
| `--dry-run` | Only logs the delete commands that it would run |
| `--keep-data` | Keeps the AMP workspace |
| `--force`, `-f` | Skips all confirmation prompts. It also deletes an EKS cluster with the same name without asking, so do not use it if you installed on a cluster that this installation did not create |
| `--delete-reused` | Also deletes the AMP and AMG workspaces that were specified with `existing_workspace_id` and reused |
| `--skip-fingerprint-check` | Continues even when `.generated/deploy-fingerprint` is missing |
| `--config FILE` | Uses another settings file |

- The order is the reverse of the deployment: legacy AI agent (only when this installation has an ownership record for it) → alerts → Exporters → daily change report collector → Prometheus, Grafana, PVCs and the namespace → network → IAM roles and image repositories → AMG → AMP → EKS → `.generated/`.
- It stops if the account, Region, project or cluster in the settings differs from `deploy-fingerprint`. This keeps it from deleting the resources of another deployment.
- For security group rules, routes and peering, it deletes only the recorded IDs. Rules that existed before the deployment remain.
- If any delete command in an earlier step fails, it keeps EKS and the deployment records and ends with exit code 1. Fix the cause and run it again.
- It does not delete the S3 bucket, KMS key and report topic of the daily change report, and it prints the commands to delete them yourself. If the state PVC (`app=ai-daily-reporting`) remains, the whole cleanup stops.
- It does not delete your business DBs or Application Signals.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `PG_ENABLE_WAL_RECEIVER` | `false` | The `stat_wal_receiver` collector of postgres_exporter |
| `MYSQL_ENABLE_EVENTS_STATEMENTS` | `false` | The statement digest collector of mysqld_exporter (limited to the top 20, the last 1 hour, and no SQL text) |
| `MYSQL_ENABLE_TABLE_LOCKS` | `false` | The table lock collector of mysqld_exporter |
| `ORACLE_EXPORTER_IMAGE` | Oracle observability-exporter 2.5.0 | Oracle collector image |
| `PROMETHEUS_CHART_VERSION` | `25.27.0` | Prometheus Helm chart version |
| `GRAFANA_CHART_VERSION` | `10.5.15` | Grafana Helm chart version (EKS backend) |
| `DASHBOARD_LANGUAGE` | Korean | `en` installs the English dashboards |
| `CENTRAL_SYNC_ENABLED` | `true` | `false` does not install central sync |

The first three variables accept only `true` or `false`; any other value stops the deployment.

## Directory layout

| Path | Contents |
|---|---|
| `deploy.sh`, `cleanup.sh`, `config.example.yaml` | Deployment and cleanup scripts and the settings template |
| `console/` | Installer console: server (`server.py`, `lib/`), screens (`web/`), host templates and release tools (`host/`), tests (`tests/`) |
| `scripts/` | Helpers that the deployment calls (CloudWatch scope, PostgreSQL query merge, network setup, collection verification and so on) and operation scripts (`create-monitoring-user.sh`, `central-sync.sh`, `check-status.sh`) |
| `custom-metrics/` | Tier queries and generated files for each engine, and the central sync CronJob |
| `prometheus/` | Recording rules (including the HA canonical series) |
| `alerting/alert-rules/` | Alert rules for each engine |
| `grafana/dashboards/`, `dashboards/` | Grafana dashboard JSON and the English dictionary (`i18n/en.json`) |
| `auto-discovery/` | Discovery script, CronJob and RBAC manifests, Exporter templates, and the Dockerfile of the discovery image |
| `multi-account/` | Target account role template and network guide |
| `app-signals/` | Application Signals add-on scripts, and dashboard and SLO examples |
| `ai-agent/` | The legacy AI agent. The AI stack of the unified console uses the repository-root `../ai-agent/` |
| `infrastructure/`, `network/`, `exporters/` | Reference templates and manifests for manual setup. `deploy.sh` does not call these files and creates the same resources itself |
| `workshop/installer/` | Source and screenshots of the standalone installer console workshop |
| `docs/` | Collection descriptions and guides for each engine |

## Components that incur charges

Amounts depend on the Region and usage, so they are not listed here. The items that incur charges are these.

- The EKS cluster and the node group instances (`eks.node_count` of them), and a 50GiB gp3 volume for each node.
- `eks` backend: the gp3 PVs of Prometheus, Grafana and Alertmanager. If you turn on the metric mirror, AMP charges are added.
- `managed` backend: AMP and AMG.
- CloudWatch API calls by YACE, if `monitoring.cloudwatch.mode` is not `off`.
- SNS notifications, Secrets Manager secrets, and existing network charges such as the NAT of the subnets.
- What the add-ons create: the ECR repositories of auto-discovery and the daily report, the S3, KMS and SNS resources of the daily report, and Application Signals.

The node type list in the console shows only x86_64, because the Exporter images are built for amd64.

## FAQ

### How is this different from CloudWatch?

CloudWatch service metrics give instance-level observation. This installer collects engine-internal metrics with Exporters and custom SQL, and brings in CloudWatch metrics only as far as needed through `monitoring.cloudwatch.mode`. The recommended value `exclusive` brings in only the metrics that Exporters cannot provide.

### Does it affect the performance of existing DBs?

The load depends on the collectors that are on, the query scope and the interval. A lower grade runs fewer queries. Built-in collectors with a heavy load and opt-in queries are off by default. This document does not contain actual load measurements.

### Can I see multiple Regions and accounts at once?

The settings of the base deployment cover one Region (`aws_region`). Auto-discovery queries the Regions listed in `accounts[].regions` for each account in turn, so attach DBs in other Regions and accounts with auto-discovery and multi-account. You must prepare the network path to those DBs separately.

### How do I add a custom query?

Follow the source and conversion path for each engine in the [extension workflow](custom-metrics/README-extension-workflow.md) (Korean). Adding only a scrape target does not run the SQL.

## Known limitations

- To check the settings in advance, use `./deploy.sh --dry-run`. `scripts/validate-config.sh` looks for the `secret_arn` key in the DB entries, so it reports settings written in the format of this document (`password_secret_arn`) as failures.
- Even when `monitoring.shard_count` is not 1, a single Prometheus is deployed, and `monitoring.secret_provider: csi` is also deployed with Kubernetes Secrets. Both only print a warning.
- Of the alerting settings, `deploy.sh` uses `enabled`, `sns_topic_name`, `email_endpoints` and `thresholds`. `slack_webhook_url` is not connected automatically, and a warning is printed.
- Exporter HA always places the 2 Exporters of the same DB on different nodes. With 1 node, the second Exporter stays Pending.
- The daily change report collector can be turned on only with the namespace `db-monitoring` and in a unified release.

## Tests

The tests of the installer console are in `console/tests/`, and the screen tests are in `console/web/tests/`. For how to run them, see the "Tests" section of the [installer console README](console/README_en.md). The tests that check the collection definitions and the wiring are in `scripts/tests/`.

## License

MIT-0 (MIT No Attribution). You can use, modify and distribute it freely. [LICENSE](LICENSE)
