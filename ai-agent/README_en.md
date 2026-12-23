# AI incident response (ai-agent)

[한국어](README.md) | **English**

> A database incident investigation and action agent built with Amazon Bedrock AgentCore Harness and AWS Step Functions

This is the code of **AI incident response**, one of the three modules of the unified console. When a monitored DB shows a symptom, the agent collects evidence from metrics, logs, and DB queries, determines the cause, and makes a mitigation plan. It then runs **only the actions that a person approved** and verifies the result. An investigation is started by a person in the console, or by a CloudWatch alarm or the threshold trigger.

## Documents to read first

| What you want to do | Document |
|---|---|
| Deploy, check, and remove the AI stack from the unified console | [AI stack deployment guide](AI_STACK_DEPLOYER_en.md) |
| Deploy the five stacks from a workstation and connect them to an existing DB and AMP | [Connect AI to an existing monitoring infrastructure](EXISTING_INFRASTRUCTURE_en.md) |
| Test investigation, approval, and verification with the local console; golden set | [Runbook](RUNBOOK_dbops-agent_en.md) |
| Investigate application services (Application Signals) | [Application Signals operations guide](APPLICATION_SIGNALS_en.md), [MCP server](appsignals-mcp/README.md) (Korean) |
| Input formats of the workflow (console, T1, alarm, service) | [Entry points](workflow/ENTRYPOINTS_en.md) |
| Standalone deployment of the web console, production preparation | [web/README_ko.md](web/README_ko.md) (Korean), [production/README_ko.md](production/README_ko.md) (Korean) |

## Architecture

```
 Console (console/)           CloudWatch alarm (aiops-*)       Threshold trigger (trigger/)
   │ start · approve              │ EventBridge rule               │
   ▼                              ▼                                ▼
┌───────── Step Functions state machine <ENV>-incident (workflow/) ──────────┐
│ Intake → Health Check → Context → hypothesis generation                    │
│   → per-hypothesis verification → verdict → Plan → policy gate             │
│   → human approval → Execute → re-check → Verify → Report                  │
└──────┬──────────────────────┬──────────────────────────────┬───────────────┘
       │ step Lambdas         │ invokeHarness                │ approved steps only
       ▼                      ▼                               ▼
 Journal                AgentCore Harness               Executor Lambda (executor/)
 (DynamoDB + S3)        (harness-project/)                    │ action account
                              │ Gateway tools only            ▼
                              ▼                           target DB
                        AgentCore Gateway (gateway/)
                          ├─ target diag: diagnostic Lambda (54 read-only tools)
                          │     → direct DB queries, CloudWatch, Performance Insights, logs, AMP
                          └─ target appsignals (optional): Application Signals MCP runtime (appsignals-mcp/)
```

There are five CloudFormation stacks, and you deploy them in this order. The names are `<ENV_NAME>-…`, and the default of `ENV_NAME` is `dbops-agent`.

| Order | Folder | Stack | Contents |
|---|---|---|---|
| 1 | `bootstrap/` | `<ENV_NAME>-bootstrap` | Artifact bucket, security group for the agent, agent DB account secrets, DB account bootstrap Lambda |
| 2 | `gateway/` | `<ENV_NAME>-gateway` | Read-only diagnostic Lambda and AgentCore Gateway (IAM authentication, MCP) |
| 3 | `harness-project/` | `<ENV_NAME>-harness` | AgentCore Harness, hook Lambda for the tool budget and progress records |
| 4 | `executor/` | `<ENV_NAME>-executor` | Approval record table, Lambda that runs only approved actions |
| 5 | `workflow/` | `<ENV_NAME>-workflow` | State machine, Lambdas for the steps, approval, and session lookup, Journal table, notification topic, alarm rule |

The AI stack deployment screen of the unified console creates a deployment-only role stack (`<ENV_NAME>-ai-deployer`) before these five stacks, and also creates `<ENV_NAME>-appsignals-mcp` when you turn on service investigation.

### Harness and model

The Harness is configured by declaration, without deploying code (`harness-project/template.yaml`).

| Item | Value |
|---|---|
| Model | `global.anthropic.claude-sonnet-5` (in a workstation deployment, you can change it with `MODEL_ID` and `INFERENCE_PROFILE_MODEL_NAME`. A deployment from the unified console uses this default) |
| Tools | Only the tools of the AgentCore Gateway are allowed. The built-in shell and file tools are not used, and the Gateway has no action tools. |
| Memory | Off. Each investigation judges only from the current evidence, and the Journal keeps the records between incidents. |
| Prompts | They are in `harness-project/prompts/`. The default system prompt is `investigator`, and at each step the workflow passes the prompt of that step (`hypothesize`, `verify`, `judge`, `planner`, `postcheck`; for service investigation, `application/`). The console passes `ask` for follow-up questions. |
| Tool call budget | The hook Lambda counts per session: 6 calls for hypothesis generation, 6 for the verification of one hypothesis, 10 for a follow-up question |

## Investigation flow

1. **Intake**: Converts the input to a target ID and checks the target list against the actual resources. If an investigation is already in progress for the same target, the new signal is merged into that investigation. Sets the investigation time window.
2. **Health Check · Context** (no LLM): Runs the checks for each engine and collects the topology, recent changes, alarms, and past investigations.
3. **Hypothesis generation → per-hypothesis verification**: For each hypothesis, a separate session queries both supporting evidence and counter-evidence. The workflow takes a hypothesis out of the supported state if its counter-evidence was not checked.
4. **Verdict** (no tools): Separates the cause, contributing factors, and symptoms. The result is one of cause confirmed, healthy, and insufficient data.
5. **Plan → policy gate**: The planning agent (no tools) chooses steps from the catalog of executable actions, and the gate decides for each step: needs approval · human procedure · blocked.
6. **Human approval**: The approval wait is 1 hour. Only the approved steps are run.
7. **Execute → re-check after 60 seconds → Verify → Report**: Right before execution, the Executor repeats the pre-check, validates the approval record against the hash of the target, action, and arguments, and consumes it only once.

The final status of an investigation is one of `Resolved`, `Recommendation only` (no action run), `Not approved` (not run because no step was approved or the approval expired), `Healthy`, `Data insufficient`, and `Escalate` (needs human attention). The input formats and the investigation time window are in [Entry points](workflow/ENTRYPOINTS_en.md).

## Investigation targets and actions

| Target | Used for investigation | Actions |
|---|---|---|
| PostgreSQL (Aurora cluster, RDS instance) | Direct DB queries, CloudWatch, Performance Insights, logs, AMP | `ANALYZE`, `VACUUM (ANALYZE)`, `REINDEX INDEX CONCURRENTLY`, session termination. Adding an index appears only as a human procedure. |
| MySQL (Aurora cluster, RDS instance) | Direct DB queries, CloudWatch, Performance Insights, logs, AMP | `ANALYZE TABLE`, `OPTIMIZE TABLE`, online index addition, `KILL` of blocking sessions |
| RDS SQL Server | CloudWatch, Performance Insights, logs, AMP (no tools for direct DB queries) | None (diagnosis only) |
| ElastiCache Valkey replication group | CloudWatch, ElastiCache API, logs, AMP | None (diagnosis only) |
| Application service (`svc-<service>`) | Application Signals tools | None (up to the cause and recommendations) |

- Investigation targets are set in one of two ways. In the unified console, the DBs that the console monitors are the targets, and they follow changes to the monitored targets without redeploying. Otherwise, DBs whose names start with `INFRA_PREFIX` are put into the target list at build time (section 4-1 of the [AI stack deployment guide](AI_STACK_DEPLOYER_en.md)).
- Actions run only on the writer (or the single instance) of a DB where an action account was created. Read replicas and targets without an action account are diagnosed only. PostgreSQL must be 17 or later, because the action account is granted `pg_maintain`.
- The metrics of the collectors (exporters) are read from Amazon Managed Service for Prometheus (AMP). The Prometheus inside EKS is not read directly. If AMP is not connected, the PromQL checks and the AMP tools return no data.

## Security design

### DB account separation

The bootstrap Lambda connects with the master account and creates accounts dedicated to the agent. The default account names are `dbagent_readonly` and `dbagent_action`, and you can set them at deployment (the defaults in the unified console are `<environment name>_ro` and `<environment name>_act`).

| Purpose | Engine | Privileges |
|---|---|---|
| Diagnosis (read-only account) | PostgreSQL | `pg_monitor`, `pg_read_all_data`, read-only transactions by default, timeouts, connection limit |
| Diagnosis (read-only account) | MySQL | `PROCESS`, `REPLICATION CLIENT`, read access to `performance_schema` · `sys` · the InnoDB statistics tables, `SELECT` · `SHOW VIEW` on each user schema |
| Diagnosis (read-only account) | SQL Server | `VIEW SERVER STATE`, `VIEW ANY DEFINITION` |
| Action (action account) | PostgreSQL | `pg_monitor`, `pg_maintain`, `pg_signal_backend`, `pg_read_all_data` |
| Action (action account) | MySQL | `PROCESS`, read access to `performance_schema`, `SELECT` · `INSERT` · `ALTER` · `INDEX` on each user schema, `CONNECTION_ADMIN` |

No action account is created on SQL Server, and no account is created on Valkey. With the method that investigates the monitored DBs, a DB where no action account was created is queried with the monitoring account.

### Actions and approval

- The agent uses only read-only diagnostic tools. Actions are run only by the Executor Lambda, in the workflow step after approval, and the model cannot call the Executor.
- Only the actions in the catalog (`workflow/src/actions.py`) can be run, and **every action runs only after human approval.** An action that is not in the catalog stays in the plan only as a "human procedure". Actions such as `DROP`, `TRUNCATE`, `DELETE`, `VACUUM FULL`, and `FAILOVER` are removed from the plan.
- In the local console, the approver is the IAM principal that the approval Lambda confirms from an `sts:GetCallerIdentity` request signed with the console's credentials (restricted by `ALLOWED_APPROVER_PREFIXES`). In the web console and the unified console, the approver is a user in the Cognito approver group (default `dbops-approver`) whose ID token the approval Lambda verifies directly. The console host role cannot approve by itself.
- If you saved Per-action policies in Central management in the unified console, a copy of them goes into the Executor when the AI stack is deployed and restricts actions further (it does not relax them).

### SQL safety

- Identifiers are accepted only if they match the pattern `^[A-Za-z_][A-Za-z0-9_$]*$` (`security/sql_validator.py`, `workflow/src/actions.py`).
- Actions run from fixed templates, and the arguments are bound by the hash in the approval record. The arguments cannot be changed after approval.

## Language of investigation results

Change the screen language with the language menu (`한국어` (Korean) · English) at the top of the console. An investigation started from the console sends that person's screen language as `language` in the request, and the text the model writes (hypotheses, evidence summaries, plans, recommendations) comes out in that language. An investigation started by an alarm or the threshold trigger follows the workflow stack parameter `InvestigationLanguage` (default `ko`). The text the workflow writes itself (report headings, check names) is in Korean, and the English screen shows it translated with a dictionary.

## Folder structure

```
ai-agent/
├── bootstrap/            # Foundation stack: template, deploy.sh, account bootstrap Lambda (src/bootstrap.py)
├── gateway/              # Diagnostic Lambda and Gateway: template, build.py, tool registry (src/tool_registry.py), test_gateway.py
├── harness-project/      # Harness template, prompts/, catalog/ (cases per engine), hook/hook.py
├── executor/             # Action execution Lambda and approval table
├── workflow/             # State machine (statemachine.py), step Lambdas (src/), build.py, start_incident.py, tests/
├── appsignals-mcp/       # Application Signals MCP server (AgentCore Runtime)
├── console/              # Console server (server.py), screens (web/), AI stack deployment screen (aideploy/), tests/
├── web/                  # Standalone deployment of the web console (CloudFront → private EC2)
├── tools/                # Implementation of the diagnostic and action tools (per engine)
├── security/             # Target binding and action gate (action_guard.py), target list reader (target_registry.py), SQL validation
├── policy/, config/      # Action policy and settings (action_policy.yaml, db_config.yaml, thresholds.yaml, and so on)
├── promql/               # PromQL definitions per engine
├── diagnostics/          # Registry of read-only diagnostic tools (allow list)
├── trigger/              # Threshold trigger (T1): starts an investigation when a metric exceeds its threshold
├── daily/                # Collectors for daily collection and the daily change report
├── db_logs/              # DB log collection
├── evaluation/           # Golden set runner (golden.yaml, run_golden.py)
├── production/           # Production preparation: operator role, SCP
├── setup/                # Deployment script (deploy.sh) for the configuration that calls AgentCore Runtime directly, and deployment scripts for the trigger and daily collection
├── lambda/, eventbridge/ # Lambda of that configuration (invoke_harness.py) and EventBridge rule definitions
├── mcp-gateway/          # Gateway settings that expose the diagnostic tools over MCP
├── scenarios/, docs/     # Scenario descriptions; documents on the trigger, daily collection, and DB logs
├── tests/                # Tests for the tools, bootstrap, daily collection, and so on
├── console.sh            # Runs the local console
└── deploy-common.sh      # Profile and account checks shared by the deployment scripts
```

`setup/deploy.sh` does not create the Harness. Deploy the Harness and the other stacks with the `deploy.sh` of the five folders above or with the AI stack deployment screen of the unified console.

## Tests

The offline tests (no AWS needed) and the order of the console and golden set tests are in the [Runbook](RUNBOOK_dbops-agent_en.md).

```bash
(cd workflow && ../gateway/.venv/bin/python -m pytest -q tests)
(cd console && ../gateway/.venv/bin/python -m pytest -q tests)
(cd appsignals-mcp && python -m pytest -q tests)
```

## Appendix: AMP query failure results

- If any one of its 4 AMP instant queries fails, `get_window_top_sql` returns `{"error": ..., "error_code": "AMP_QUERY_FAILED", "query": ...}` and does not fill the failed part with empty values.
- If the root of an AMP tool result (`query_prometheus`, `get_window_top_sql`, `get_prometheus_engine_metrics`) has `error`, `error_code`, or a `status` other than `success`/`UNKNOWN`, the workflow does not count that call as successful evidence. `status: UNKNOWN` (no_data, coverage_gap) is not a failure but an "insufficient data" result.

## Appendix: Gateway build Python compatibility

A new build virtual environment for the Gateway installs `pip==26.3` first, and selects numpy `2.4.6` on Python earlier than 3.12 and `2.5.4` on Python 3.12 or later (`gateway/requirements-build.txt`). An existing `.venv` is not updated automatically, and if `BUILD_PYTHON` is set, the operator must first align the dependencies of that Python environment.

## Appendix: Diagnostic tool result fields

- `get_mysql_slow_query_log` returns, for each row, `ended_at` and `started_at` together with `timestamp`, `message`, `query_time`, and others. `started_at` is the end time in the log body (or the CloudWatch event time if there is none) minus `Query_time`. Without the two bases, the start time is not filled in arbitrarily. `min_query_time_sec` does not change the DB parameter `long_query_time`; it filters out the rows below the value from the rows that were queried. `dropped_below_min_query_time` is the number of rows excluded from the top 30 rows that were queried, and `result_limited_before_min_filter` marks the case where the result was first limited to the top 30 rows, so that a match of the whole result with the condition cannot be guaranteed.
- For PostgreSQL, `db_diagnostic_tools.get_unused_indexes` (Gateway tool `get_pg_unused_indexes`) returns `protected`, `protection_reasons`, and `drop_candidate` for each index, and `protected_size` and `protected_indexes_found` in the totals. `db_diagnostic_tools.get_unused_indexes` in the installer copy uses the same protection logic. `total_wasted_size` is only the size of the indexes to review, excluding the protected indexes (PK, UNIQUE, REPLICA IDENTITY); it is not an approval to DROP and not the total reclaimable space.
- For MySQL, `mysql_diagnostic_tools.get_unused_indexes` returns `is_unique`, `fk_related_table`, `drop_candidate`, and `protection_reasons` for each row. `drop_candidate` is only `False` (protection confirmed) or `None` (undetermined), and neither value means approval to drop.

## License

This code follows the `LICENSE` (MIT No Attribution) in the repository root.
