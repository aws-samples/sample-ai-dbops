# DB monitoring documents

[한국어](db-monitoring-document-index_ko.md) | **English**

This is the table of contents for the documents under `docs/`: per-engine collection descriptions, collection intervals and grades, expansion analyses, diagnosis guides and comparison materials. For installing and using the unified console, start from the [README](../README.md) in the repository root.

## Documents to read first

1. [Detailed feature matrix](db-monitoring-feature-matrix_ko.md) (Korean), [Excel](db-monitoring-feature-matrix_ko.xlsx) (Korean): compares CloudWatch Database Insights, Exporter basic (E0) and extended (E+), Custom Script and three commercial products (Datadog, New Relic, Grafana Cloud) by detailed feature for each engine. The PostgreSQL collector supplement (PG-095 to PG-102) is appended at the end.
2. [Overall platform comparison](db-monitoring-platform-comparison_ko.md) (Korean): explains, in comparison with commercial products, what the CloudWatch Database Insights + Exporter + custom metrics configuration provides and what remains as a limitation.
3. [Collector source references](db-monitoring-collector-sources_ko.md) (Korean): the public source and documentation references of the commercial collectors used in the comparison (Datadog, New Relic, Grafana Alloy), the strength of the verification, and the scope that could not be verified.

**Comparing feature support is different from choosing a collection path.** A feature that both sides provide is marked on both sides. Actual collection reduces duplication in the order E0 → E+ → CloudWatch supplement → Custom when the meaning, unit, dimensions and time aggregation are equivalent. AWS-specific data and PI AAS are not replaced with arbitrary DB snapshots. Fewer API calls and lower cost are design goals, not measured results.

## Detailed documents by engine

| Engine | Feature and collection details | Self-managed guide |
|---|---|---|
| MySQL | [Details](engine-monitoring-3tier-narrative-mysql_ko.md) (Korean) | [Guide](custom-script-self-managed-guide-mysql_ko.md) (Korean) |
| PostgreSQL | [Details](engine-monitoring-3tier-narrative-postgresql_ko.md) (Korean) | [Guide](custom-script-self-managed-guide-postgresql_ko.md) (Korean) |
| SQL Server | [Details](engine-monitoring-3tier-narrative-sqlserver_ko.md) (Korean) | [Guide](custom-script-self-managed-guide-sqlserver_ko.md) (Korean) |
| Oracle | [Details](engine-monitoring-3tier-narrative-oracle_ko.md) (Korean) | [Guide](custom-script-self-managed-guide-oracle_ko.md) (Korean) |
| Valkey/Redis | [Details](engine-monitoring-3tier-narrative-valkey_ko.md) (Korean) | [Guide](custom-script-self-managed-guide-valkey_ko.md) (Korean) |
| DynamoDB | [Details](engine-monitoring-3tier-narrative-dynamodb_ko.md) (Korean) | Not applicable because it is a managed service |

The detailed documents explain, for each engine, what AWS basic observation, the Exporter and custom collection each add at every step (for DynamoDB the order is AWS basic observation, integrated collection, then API and application supplements). The self-managed guides cover the collection paths and boundaries when you apply custom scripts to self-managed DBs on EC2, on-premises DBs and DBs in other clouds.

There is no self-managed guide for DynamoDB. The CloudWatch agent-based Database Insights experience for self-managed PostgreSQL on EC2 is distinguished from the Standard/Advanced modes of RDS. The documents do not conclude that every CloudWatch observation path is absent just because a DB is self-managed.

## Collection intervals and grades

- [Custom metric collection intervals: current apply path](custom-metrics-3tier-interval-implementation_ko.md) (Korean): the defaults and ranges of the realtime, standard and deep intervals, the input files that set the intervals, and the change procedure.
- [Collection interval placement of custom scripts by service impact](custom-metrics-tier-placement_ko.md) (Korean): the result of placing the scripts in the three tiers according to DB load, and the placement principles.
- [Separation of the custom collection scope by grade](grade-split-custom-metrics_ko.md) (Korean): the tiers that the gold, silver, bronze and none grades include, and how they are applied for each engine.

## Collection item expansion analyses

These are analysis records of how custom collection supplements the items that the basic Exporter and CloudWatch do not cover. The first part of each document is the current state of application to the collectors, and the paths, line numbers and test records after it are the evidence at the time of the analysis (2026-10-14 to 15).

- [MySQL](mysql-gap-expansion.md) (Korean)
- [PostgreSQL](postgresql-gap-expansion.md) (Korean)
- [SQL Server · Oracle](sqlserver-oracle-gap-expansion.md) (Korean)
- [Valkey/Redis](valkey-gap-expansion.md) (Korean)
- [Oracle supplement](oracle-gap-completion-20261015.md) (Korean): the contexts added to the default collection, the two Custom-D items left disabled by default, and the commands that enable and disable them.

## Failure diagnosis and comparison with commercial collectors

- [Aurora MySQL fault diagnosis guide](diagnosis-guides/aurora-mysql-fault-diagnosis-guide_en.md): what CloudWatch Database Insights, the Exporter and custom metrics each detect for each failure type, and how to analyze it. Run the failure reproduction scripts in Appendix A only on DBs dedicated to tests or workshops.
- [MySQL custom metrics data sources](diagnosis-guides/mysql-custom-metrics-datasources_en.md): the MySQL internal sources that the custom metrics read (performance_schema, information_schema, SHOW ENGINE INNODB STATUS, the sys schema) and the mapping to each failure.
- [Aurora MySQL Performance Schema advanced enablement guide](diagnosis-guides/mysql-performance-schema-enablement-guide_en.md): the collection items you gain and the overhead when you turn on consumers/instruments that are disabled by default.
- [Grafana Cloud and Alloy details](db-monitoring-grafana-comparison_ko.md) (Korean): a research report compiled from reading the public source of the Grafana Alloy `database_observability` collector.

The three diagnosis guides have English (`_en`) and Japanese (`_ja`) versions in the same folder. The commercial comparison covers only three products, Datadog, New Relic and Grafana Cloud, and not verified does not mean not supported.

## Operations tools and hands-on exercises

- [Daily settings and schema collection and the SNS summary report](daily-reporting_ko.md) (Korean): the installation, the order of the central management settings and the collection criteria of the function that collects the actually applied parameters and schema once a day and reports changes by email. It has the same content as `ai-agent/docs/daily-reporting_ko.md`.
- [DB metrics collection contract tool](db-metrics-contract_ko.md) (Korean): a standalone CLI (`scripts/db_metrics_contract.py`) and an offline checker that you use when you connect an existing DB collection job to Prometheus.
- [pglast local integration test guide](pglast-integration-test-guide_ko.md) (Korean): how to test the SQL safety validation of `ai-agent/security/sql_validator.py` locally without a DB.
- [AgentCore Harness operation mode setup exercise](workshop-agentcore-mode-setup-guide_ko.md) (Korean): an exercise in which you decide, for each failure type, between automatic action and manual guidance.
- [Scenario 07 load generator](workshop-loadgen-cli_ko.md) (Korean): the procedure for running the lock blocking chain scenario as a finite Job on an existing EKS cluster.
- [Central management console deployment guide](README_en.md): the procedure for deploying the central management console separately in EKS.

## Copies in other formats

- A `.docx` with the same name is the Word copy of that Markdown document, and `db-monitoring-feature-matrix_ko.xlsx` is the Excel copy of the matrix. This table of contents is based on the Markdown files.
- `aws-db-monitoring-intro.pptx` (English), `aws-db-monitoring-intro-kr.pptx` and `aws-db-monitoring-platform.pptx` are slides that introduce the monitoring platform. The one-click deployment script (`deploy-all.sh`) that the slides describe is not in this repository.

## Notes for reading

- The code baselines written in the per-engine documents and the comparison documents (`PRODUCTION` and `WORKSHOP` commits) are commits of the two repositories before they were merged into this repository. Line numbers and paths in the documents may be as of that time.
- These documents are descriptions based on a static comparison of the source and settings. They are not the results of actual DB connections, exporter runs, Kubernetes deployments, checks that permissions and licenses are satisfied, or load and cost measurements.
- When you read the SQL in the diagnosis guides and the self-managed guides, distinguish read-only diagnosis from operational changes. Run on-demand SQL only after you review the load, permissions and sensitive information.
