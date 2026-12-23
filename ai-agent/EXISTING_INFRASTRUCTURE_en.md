# Connect AI to an existing monitoring infrastructure

[한국어](EXISTING_INFRASTRUCTURE.md) | **English**

The AI screens of the unified console use the five CloudFormation stacks `bootstrap → gateway → harness + executor → workflow`. This document is the procedure for running the five `deploy.sh` scripts in order from a workstation to connect those stacks to an existing DB and AMP. The connection contract is different from the method used by `setup/deploy.sh` and `lambda/invoke_harness.py`, which specifies only an AgentCore Runtime ARN. For the actual deployment templates and model settings, the `template.yaml` in each subfolder is the reference.

In the unified console, the **AI incident response › AI stack deployment** screen runs the same scripts for you ([AI_STACK_DEPLOYER_en.md](AI_STACK_DEPLOYER_en.md)). That screen first creates a deployment-only stack (`<ENV_NAME>-ai-deployer`), and also creates `<ENV_NAME>-appsignals-mcp` when you turn on service investigation. Stacks that you create from a workstation with the procedure in this document are shown on that screen as "Deployed externally", and you cannot change or delete them on that screen.

First check the AWS CLI profile and the Region to use, the outputs of the existing infrastructure, and the model access. You need the CloudFormation Exports `VpcId` and `PrivateSubnets` of `INFRA_PREFIX`, and the endpoint Exports of the engines in use (the applicable ones among `postgresql-cluster-endpoint`, `mysql-cluster-endpoint`, and `sqlserver-endpoint`). The endpoint Exports of the engines you do not use are not needed. The private subnets where the Lambdas are placed must be able to reach the DB ports and the AWS APIs.

The deployment scripts specify the profile and the Region on every CLI call. If you set `EXPECTED_AWS_ACCOUNT` and `EXPECTED_AWS_ROLE`, the scripts check the target account and the assumed role again with STS before a change request.

```bash
export AWS_PROFILE=<deployment-profile>
export AWS_REGION=<deployment-region>
export EXPECTED_AWS_ACCOUNT=<12-digit-account-ID>
export EXPECTED_AWS_ROLE=<deployment-role-name>
export ENV_NAME=<new-AI-stack-prefix>
export INFRA_PREFIX=<existing-monitoring-prefix>
```

The defaults when you do not set them are `ENV_NAME=dbops-agent` and `INFRA_PREFIX=integrated-db-monitoring`. The stack names are `<ENV_NAME>-bootstrap`, `-gateway`, `-harness`, `-executor`, and `-workflow`.

In an environment that has only some of the engines, list the engines in use in `DB_ENGINES`, separated by commas (one or more of `postgresql`, `mysql`, and `sqlserver`). If you omit it, all three engines are used. Only `bootstrap/deploy.sh` reads this value. It passes the value to the foundation stack as the `EnablePostgreSQL` · `EnableMySQL` · `EnableSQLServer` parameters, and the account secrets, DB accounts, and Exports of the engines that are turned off are not created. The later `gateway` · `executor` · `workflow` look at the secrets that the foundation stack exports and handle only the same engines, so you do not set it for them separately. DBs of an engine that is turned off are not included in the investigation targets even if they have the same prefix. Removing an engine from a stack that is already deployed deletes the account secrets of that engine, so when you change the engines, remove the stacks and then deploy again.

```bash
export DB_ENGINES=postgresql,mysql      # example: an environment without SQL Server
```

By default, the investigation targets are found among the DBs whose names start with `INFRA_PREFIX` (they are put into the package at build time, so when targets are added or removed, you must build and deploy again for the change to apply). Aurora MySQL · PostgreSQL clusters, RDS MySQL · PostgreSQL instances that are not in a cluster, RDS SQL Server instances, and ElastiCache replication groups become targets.

The **AI stack deployment** wizard of the unified console separately provides a method that sets the investigation targets to "DBs monitored by this console" (section 4-1 of [AI_STACK_DEPLOYER_en.md](AI_STACK_DEPLOYER_en.md)). In that case, the console passes the variables below to the scripts. This method works only when the console uploads the target list file (`config/targets.json` in the artifact bucket) and keeps updating it, so it is not meant to be set directly from a workstation. If you do not set them, the prefix method above is used.

| Variable | Scripts that take it | Meaning |
|---|---|---|
| `TARGET_SOURCE=monitoring` | bootstrap, gateway, executor, workflow | The Lambdas read the target list file at run time. The DBs found by the prefix are not put into the package. |
| `ACTION_TARGETS` | gateway, executor, workflow | The DBs where the agent accounts were created. Join `<engine>:<kind>:<identifier>` entries with commas (the kind is `aurora_cluster` or `rds_instance`). Actions run only on these DBs. When the same engine appears more than once, the first one is the DB chosen for each engine (the foundation stack creates its account secrets), and the later ones are the additional DBs chosen (the bootstrap Lambda creates their account secrets `<environment name>/db/<identifier>/readonly` and `…/action`). |
| `EXTRA_ACTION_TARGETS` | bootstrap | The additional DBs chosen for the same engine. Join `<engine>!<kind>!<identifier>!<address>!<port>` entries with commas. The engine is `postgresql` or `mysql`. The bootstrap Lambda creates the accounts and the account secrets for each of these DBs. |
| `EXTRA_RETIRED_TARGETS` | bootstrap | The identifiers of the DBs that were in `EXTRA_ACTION_TARGETS` before and were removed (separated by commas). The account secrets of those DBs are kept, and the bootstrap Lambda deletes them when the stack is deleted. The console fills this in from the deployment records. |
| `EXTRA_MASTER_SECRET_ARNS` | bootstrap | The master secret ARNs of the DBs above. Join them with commas in the same order. The bootstrap Lambda role reads these secrets. |
| `MONITORING_SECRET_ARNS` | gateway | The ARNs of the monitoring account secrets whose names do not start with `db-monitoring/…` or `/db-monitoring/…` (separated by commas) |
| `DB_ENGINES=none` | bootstrap | There is no engine to create agent accounts for (diagnosis only). It is accepted only when `TARGET_SOURCE=monitoring`. |

If the existing DBs use different master secrets, set the variables below for the engines in use to the respective Secrets Manager ARNs. Do not copy the password values. The `username` and `password` of the JSON secret are used to connect to that engine. An existing environment that omits the variables uses `MASTER_PASSWORD_SECRET_NAME` and `MASTER_USERNAME`.

```bash
export POSTGRESQL_MASTER_SECRET_ARN=<PostgreSQL-master-secret-ARN>
export MYSQL_MASTER_SECRET_ARN=<MySQL-master-secret-ARN>
export SQLSERVER_MASTER_SECRET_ARN=<SQL-Server-master-secret-ARN>
export READONLY_USERNAME=<diagnosis-DB-user-name-of-this-installation>
export ACTION_USERNAME=<action-DB-user-name-of-this-installation>
```

A DB user name is 2 to 32 characters of lowercase letters, digits, and underscores, and starts with a lowercase letter (`dbagent_readonly` and `dbagent_action` if you do not set them). Choose names that are different from those of an existing installation. A read-only account and an action account are created on PostgreSQL and MySQL, and only a read-only account (login) on SQL Server. PostgreSQL must be 17 or later, because the action account is granted `pg_maintain`. A user that already exists is reused only when it can log in with the secret of this stack, and the password of another installation is not overwritten. The existing master accounts, passwords, and DB security groups are not changed.

```bash
bash ai-agent/bootstrap/deploy.sh
export AMP_WORKSPACE_ID=<existing-AMP-workspace-ID>
bash ai-agent/gateway/deploy.sh
export HARNESS_NAME=<name-of-letters-digits-underscores-starting-with-a-letter>
bash ai-agent/harness-project/deploy.sh
bash ai-agent/executor/deploy.sh
export ALARM_TRIGGER_STATE=DISABLED
export ALLOWED_APPROVER_PREFIXES=arn:aws:sts::<account-ID>:assumed-role/<approver-role>/
bash ai-agent/workflow/deploy.sh
```

If the existing exporters connect to each DB instance separately, set `AMP_LABEL_MODE=per_instance` before you deploy workflow. In this mode, the label of the actual writer is used even when an instance named `reader` becomes the writer after a failover. If the exporters connect to the cluster endpoint and attach a fixed `*-writer` label, keep the default `cluster_endpoint`. If you deployed the collectors with the installation wizard of the unified console, set `AMP_LABEL_MODE=target_id` (the `db_instance` label is a name made from the registered identifier). Set `REDIS_JOB` to the actual Valkey exporter job name that you confirmed in AMP. The unified console reads these settings from the workflow Exports.

In an environment where application service investigation (Application Signals) is connected, set `APP_SIGNALS_ENVIRONMENT` every time you deploy workflow. The value has the form `eks:<cluster-name>/<namespace>` and must be the same as the environment name that the MCP server and the console use.

```bash
export APP_SIGNALS_ENVIRONMENT=eks:<cluster-name>/<namespace>
bash ai-agent/workflow/deploy.sh
```

`ai-agent/workflow/deploy.sh` rebuilds every time it runs, and the build adds the `svc-<service>` targets and the application branch of the state machine only when this variable is set. **If you redeploy workflow without this variable, the application branch is removed without a warning.** In that state, a service investigation from the console is answered with `workflow_not_ready`. The DB investigation path is the same whether the variable is set or not. Do not set the variable in an environment that does not use this feature.

List the services to investigate in `ai-agent/workflow/app_services.json`. The default in the repository is an empty list, and the build stops if you set this variable while the list is empty. How to check after you redeploy workflow is in the [Application Signals operations guide](APPLICATION_SIGNALS_en.md).

You can specify the Harness model with `MODEL_ID` and `INFERENCE_PROFILE_MODEL_NAME`. The defaults are `global.anthropic.claude-sonnet-5` and `anthropic.claude-sonnet-5` from the template (`harness-project/template.yaml`). First check the model profile and the account's access in the Region you chose. Turn on automatic alarm start when you need it, after you finish verifying manual investigations (`ALARM_TRIGGER_STATE=ENABLED`. The template default is `ENABLED`, so to turn it off, specify `DISABLED` as above).

The language of the investigation result (the text the model writes) follows `language` in the request that started the investigation. The console sends the screen language (`ko` or `en`) of the person who started the investigation. When the request has no language, as in an investigation started by an alarm or the threshold trigger, the workflow stack parameter `InvestigationLanguage` (default `ko`) is used. To change it, set `INVESTIGATION_LANGUAGE=en` when you deploy workflow.

If you set `NOTIFY_EMAIL`, an email subscription is created on the notification topic (`<ENV_NAME>-notify`). `workflow/deploy.sh` does not pass the optional variables that you did not set as parameters, so an existing stack keeps its current values and a new stack uses the template defaults.

After you create the web Cognito, set the same pool ID and client ID in `COGNITO_USER_POOL_ID` and `COGNITO_CLIENT_ID` and run the workflow deployment again. The default of `COGNITO_APPROVER_GROUP` is `dbops-approver`. Only the users in this group can approve actions, and the approval Lambda verifies the user's ID token directly. The template puts the IAM role of the web host (`<ENV_NAME>-console-web`) into the denied prefixes of the approval Lambda (`DENIED_APPROVER_PREFIXES`), so that the server itself cannot create a local approval proof.

The re-query of MySQL blocking sessions on the approval screen uses the `SessionReadFunctionName` Export. This function takes only the incident ID and the step ID, and determines the target DB and the thread ID from the plan stored in the Journal. Only `lambda:InvokeFunction` on this function is added to the web role, and the denial of direct calls to general diagnosis, workflow steps, and the Executor is kept.

After deployment, use `gateway/test_gateway.py` (`list`, `smoke`) to check the actual queries and the rejection behavior, and then check, in order, the READY state of the Harness and actual tool calls, and the completion of a manual investigation. If there are no metrics, or if Performance Insights or MySQL `performance_schema` is turned off, the corresponding evidence is shown as not collected. `SKIP` in the smoke test does not mean that the query verification is complete. Do not judge that a DB action succeeded from the model response alone.

Even if the Aurora WAL tool returns an error saying that some functions are not supported, do not conclude from that error alone that the connection went to a reader. Check the tool's `role_evidence.in_recovery` together with the current writer in RDS. WAL values that could not be measured are left as `None` with a compatibility note.

The console has no fault injection screen. Run the lock scenarios for integration tests (MY07, PG07) from a terminal. The procedure is in the [Load generator guide](../docs/workshop-loadgen-cli_ko.md) (Korean).

The artifact bucket is private, encrypted, and versioned. Only the `journal/` records expire after 30 days, and the code artifacts needed to redeploy the Lambdas, the workflow, and the web console are kept.

## Stack deletion order

Each stack references the CloudFormation Exports of the stacks deployed before it, so delete the stacks in the reverse order of deployment. Use `deploy.sh cleanup` in each folder.

| Order | Stack | Command | Why it must be deleted first |
|---|---|---|---|
| 0 | Web console (if you deployed it) | `bash ai-agent/web/deploy.sh cleanup` | The console stack of `ai-agent/web` references the Exports of workflow, harness, executor, and bootstrap. If it remains, deletion is blocked starting with the workflow stack. The unified console host stack (`unified-console/host/console-host.json`) references the `ArtifactsBucket` Export of bootstrap, so delete it before bootstrap. |
| 1 | workflow | `bash ai-agent/workflow/deploy.sh cleanup` | It references the Exports of executor and harness. |
| 2 | executor, harness | `bash ai-agent/executor/deploy.sh cleanup`, `bash ai-agent/harness-project/deploy.sh cleanup` | harness references the Exports of gateway. |
| 3 | Application Signals MCP (if you deployed it) | `bash ai-agent/appsignals-mcp/deploy.sh cleanup` | The `<ENV_NAME>-appsignals-mcp` stack references the `GatewayId` Export of gateway and the `ArtifactsBucket` Export of bootstrap. If you do not delete it **before gateway and bootstrap**, the deletion of those two stacks is blocked. |
| 4 | gateway | `bash ai-agent/gateway/deploy.sh cleanup` | It references the Exports of bootstrap. |
| 5 | bootstrap | `bash ai-agent/bootstrap/deploy.sh cleanup` | Delete it last. The template is set to retain the artifact bucket, so it remains even after the stack is deleted. If you do not need it, empty all versions and then delete it yourself. The DB accounts also remain. |

When you delete only the Application Signals MCP and keep the workflow stack, there is one more step in the order. First redeploy workflow without `APP_SIGNALS_ENVIRONMENT` to remove the application branch, and then delete the Gateway target and the stack of the MCP. If the order is reversed, investigations of `svc-*` targets call tools that no longer exist and fail. For the full cleanup order, follow the cleanup section of the [Application Signals operations guide](APPLICATION_SIGNALS_en.md).
