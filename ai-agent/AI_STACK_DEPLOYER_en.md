# Deploy the AI stack from the unified console

[한국어](AI_STACK_DEPLOYER_ko.md) | **English**

The **AI incident response › AI stack deployment** screen (`#/ai-deploy`) of the unified console deploys the CloudFormation stacks needed for AI incident response from the console, shows their status, and removes them. The console host runs, on your behalf, the procedure in which you run five `deploy.sh` scripts in order from a workstation ([Connect AI to an existing monitoring infrastructure](EXISTING_INFRASTRUCTURE_en.md)). The deployment scripts and templates are not modified; they run exactly as they are in the repository.

This document is a guide for operators. It describes what the screen does, what to prepare before deployment, what is created, what is not supported, removal and manual cleanup, and the procedure for verification in a real environment. The step-by-step procedure with screenshots is in [chapter 4 of the workshop](../unified-console/workshop/pages/en/04-ai-deploy.md).

> The verification runs in [section 10](#10-verification-procedure-in-a-real-environment) (four runs that start with the "Use existing infrastructure Exports" method) are a plan. The stack has not yet been deployed to a real account by following that procedure. The assumptions that are not confirmed are collected separately in section 10. What was confirmed by actually deploying in the test console and the lab environment is in [Real-environment verification records](docs/ai-stack-deployer-verification-records_ko.md) (Korean), by date.

## 1. What the screen does and permissions

| Feature | Description |
|---|---|
| Status | Shows the CloudFormation status and ownership ("Deployed by this console", "No record in this console", "Deployed externally", "None") of the stacks this feature manages (the six base stacks and, for a deployment with service investigation on, `<ENV>-appsignals-mcp`), the job that is running or was run last, and **Console connection** (whether the AI backend is connected, the number of investigation targets, whether AMP is connected, whether the Harness is confirmed, and the time of the last check). **Deployment information** lists the environment name, Region, DB prefix, AI stack engines, Foundation Exports, deployment ID and generation. **AI stack engines** are the engines for which a DB was chosen at deployment (SQL Server is shown as "investigation only"); they are not the list of investigation targets or the list of DBs where action accounts were created. The `<ENV>-appsignals-mcp` stack (Service investigation tools) is managed only when this console created it through "Service investigation" in the deployment wizard; a stack created another way is only shown as "Not created by this console (view only on this screen)" ([section 9](#9-service-investigation-application-signals-mcp-stack)). |
| Activity policy | Shows in one line whether the per-action policies of Central management are applied to the action executor ([Activity policy bundle](#activity-policy-bundle)). |
| Deployment wizard | Four steps. You choose how to determine the investigation targets and the DBs and master secrets for creating action accounts ("Do not use" for an engine you do not use), set the network, metrics, approval and notification options, and then, in the **Review and deploy** step, check the pre-check results and a preview of the stacks, IAM roles, Exports, secrets, DB accounts and privileges that will be created ([The four steps of the wizard](#the-four-steps-of-the-wizard)). |
| Deploy | Starts only after you type the environment name yourself. One job runs the five deployment scripts in order (six with service investigation on), and the screen shows the steps, the log and the result of each step. The job continues even if you close the browser. |
| Connection check | When the job succeeds, the console reconnects the AI backend in place. You do not need to restart the console or sign in again. You can retry with the **Refresh AI connection** button. |
| Run again | A button that appears after a failed or interrupted deployment. It opens the review step directly with the saved input and runs the same job again. To change options, open the wizard from step 1 with **Edit settings** (a deployment that did not finish) or **Change settings, then redeploy** (a deployed state). |
| Remove | Shows in advance what is deleted and what remains, and after you type the confirmation text, deletes the stacks this console created in the reverse order of deployment. |
| Import into this console | When a deployment made with this feature exists in AWS but this console has no record of it, registers that deployment as managed by this console. |

`<ENV>` is the console's environment name (`EnvName`). You cannot change it on the screen.

**Permissions.** Only users in the Cognito group **`dbops-installers`** can deploy, run again, remove, import, refresh the connection, save drafts, create previews, and view the job history and logs. It is the same group as for monitoring installation. Any signed-in user can see the status screen, but the buttons are not shown, and the resources left by an earlier removal (bucket names, DB account names) are not shown either. When you run the unified console locally on a workstation, anyone who has the console token has the same permissions. This screen works only in the unified console. If you run only the AI console by itself, it shows "AI stack deployment is not available with the way this console is run".

A person with this permission can, through CloudFormation, change the agent's Lambda code and create IAM roles under the AI stack names (see [3. What is created](#3-what-is-created)). Put only deployment administrators in the `dbops-installers` group.

**Screen language.** Change it with the language item in the top menu (한국어 · English). The default is Korean, and the language you choose is saved in the browser. Text that the server creates, such as pre-check results, job step names and guidance lines in the log, is stored in Korean, and the English screen looks that text up in a dictionary and shows it in English (a sentence that is not in the dictionary is shown in Korean as is). For the language of AI investigation results, see "Language of investigation results" in [section 5](#5-unsupported-items-and-limits).

### The four steps of the wizard

| Step | What you set |
|---|---|
| 1. Target DBs | **How to choose investigation targets** ("DBs monitored by this console" or "DBs whose names start with the prefix (legacy method)"). With the method that investigates the monitored DBs, you check the **Investigation targets** table and choose, under **DBs to create action accounts in (optional)**, a DB and a master secret for each engine and, under **Add more DBs of the same engine (optional)**, the additional DBs. With the prefix method, you set **Target DBs and master secrets**, **How to provide the Exports** and **DB prefix**. When you choose a DB, **DB account name** (read-only account, action account) appears. |
| 2. Network · metrics | **Lambda subnets** (1 to 6 with the "This console publishes Exports" method), **AMP workspace**, **Metric label mode**, **Valkey job name** |
| 3. Approval · notifications | **Approver group (Cognito)** (only shows the value from the console settings), **IAM approval role names (optional)**, **Alarm auto-start**, **Alert email (optional)**, **Service investigation (optional)**, and the Advanced item **Rerun DB account bootstrap** |
| 4. Review and deploy | **Prerequisite check**, **Stacks and resources to be created**, **Investigation targets** (with the method that investigates the monitored DBs), **DB accounts and privileges** and the master secrets, **Network · metrics · approval**, **Agent**, **Deployment script settings**, **What remains after removal** |

The draft is saved each time you move between steps. The browser sends only the names and IDs chosen from the lists. There is no field for a password, a secret value or an ARN. Once the alert email is set, you cannot clear it on this screen (if you leave it empty, the existing value is kept).

## 2. Prerequisites

In the review step, the console checks the items below with read-only queries. If even one item blocks deployment, the **Deploy** button is disabled and the screen shows what is missing. The console does not create or fix what is missing for you. The list of check items is at the end of this section.

### Databases

The requirements depend on how you choose the investigation targets ([section 4-1](#4-1-two-ways-to-choose-investigation-targets)).

- With **the method that investigates the DBs this console monitors**, it is enough to have one or more DBs monitored through this console's **Install · deploy**. You need neither a common prefix in the DB identifiers nor a choice of one DB per engine. Choose only the DBs where you also want to run actions under "DBs to create action accounts in (optional)"; if you choose none, the deployment only diagnoses.
- With **the method that investigates the DBs whose names start with the prefix**, **you choose only the engines you use. At least one engine is required.** Of PostgreSQL, MySQL and SQL Server, choose one DB for each engine you use, and choose "Do not use" in the wizard's DB list for an engine you do not use. For PostgreSQL and MySQL, choose an Aurora cluster or a non-cluster RDS instance; for SQL Server, choose an RDS instance. An engine that has no DB at all in the account and Region, while other engines have DBs, is shown as "Do not use" from the start. The Exports, account secrets, DB accounts and IAM permissions of an engine you do not use are not created.
- With the prefix method, the chosen DB identifiers must have a **common prefix** (3 characters or more). Example: `example-db` for `example-db-postgresql-cluster`, `example-db-mysql-cluster` and `example-db-sqlserver`. Of the DBs whose names start with this prefix, the agent takes the **DBs of the engines you use**, and the caches, as investigation targets. A DB of an engine you do not use is not an investigation target even if it has the same prefix. If you choose only one engine, the prefix only needs to be the leading part of that DB identifier, and the default when publishing new Exports is the whole identifier (make it shorter to include caches with the same prefix).
- **A deployment that uses only SQL Server only diagnoses.** The bootstrap creates only a read-only account in SQL Server, so there is no action account to run approved actions.

With both methods, the DBs you chose for creating accounts must meet the conditions below.

- PostgreSQL must be **17 or later** (Aurora PostgreSQL 17 or later; the same for RDS PostgreSQL). The account bootstrap always grants the `pg_maintain` privilege to the action account, and this privilege exists from PostgreSQL 17. On a version earlier than 17 the bootstrap fails, and the accounts created before the failure remain in the DB. For this reason, you cannot choose a DB earlier than 17 in the wizard.
- **Default ports** must be used (PostgreSQL 5432, MySQL 3306, SQL Server 1433).
- The chosen DBs must be in **one VPC**, and the Lambda subnets and the DB subnets must be within **one CIDR block** of that VPC.
- The DB status must be `available`.
- You cannot choose a Multi-AZ DB cluster that is not Aurora.

### Network and security groups

- The private subnets where the Lambda functions are placed must be in the same VPC as the DBs, and their default route must go to a NAT gateway (or a Transit Gateway or peering connection). A subnet whose default route goes to an internet gateway cannot be used. If there is only one subnet or only one Availability Zone, a warning is shown.
- **The operator adds the DB security group rules.** The security groups of the DBs where accounts are created must allow inbound traffic on the engine's port (TCP) from the CIDR of each Lambda subnet. If rules are missing, the console shows a list of (security group, port, CIDR). The console does not change DB security groups. A rule whose source is only another security group is not treated as allowing the traffic, because the agent's security group is created during deployment.
- The wizard first preselects private subnets with a NAT route that the security groups of the chosen DBs already allow. If there is no such subnet, it preselects subnets with a NAT route, and the review step tells you the missing rules.
- The console does not create NAT gateways or VPC endpoints either.

### Master secrets and KMS

- Each DB where accounts are created needs a Secrets Manager secret of its master account. It must be in JSON format and have the `username` and `password` keys. **The console does not read the secret's value.** The browser sees only the secret name, the job receives only the secret ARN, and only the bootstrap Lambda inside the VPC reads the value. Because the value is not opened, a secret in a different format fails at the foundation stack step.
- The list shows only master secret candidates: the master secret managed by RDS for the selected DB if there is one, secrets owned by RDS, and secrets named `<DB identifier prefix>/<engine>/master`. For any other secret, type its exact name under "Enter another secret name manually". In this case the line "The bootstrap Lambda role will read this secret" is added to the preview. If you choose the wrong one, the bootstrap role can read that secret until removal, so check the name.
- You cannot choose, as a master secret, an agent account secret (`…/readonly`, `…/action`) or a name that starts with `OriginSecret-…` or `<ENV>/…`.
- The secret must be encrypted with the default key or an AWS managed KMS key. A master secret encrypted with a **customer managed KMS key** is not supported. A secret scheduled for deletion cannot be used either.

### Metrics (AMP)

- The only metric source is Amazon Managed Service for Prometheus (AMP). AI stack deployment does not create an AMP workspace or remote write. The agent cannot directly read the Prometheus that the installation wizard deployed inside EKS, so you must turn on "Metric mirror for AI incident response" in the wizard to send the same metrics to AMP.
- Among the workspaces that the installation wizard created as metric mirrors (tag `MetricsMirrorOf`, status ACTIVE), if there is one for the EKS cluster this console deployed, or if there is only one mirror, that workspace is used automatically. If that does not decide it and there are two or more mirrors, you choose one yourself. If there is no mirror and there is a workspace whose alias starts with the prefix, that workspace is used automatically. If there is neither, you choose "Do not use" (the default) or another workspace. The console's live status and charts also read the workspace chosen by the same rules.
- If you deploy without AMP, the PromQL health checks and the AMP tools return no data. The deployment itself succeeds. If you choose a workspace whose alias does not match the prefix, it is connected only to the diagnosis Lambda, and the console's live status and chart screens are empty.
- You choose the label mode (`cluster_endpoint`, `per_instance`, `target_id`) and the Valkey exporter job name yourself. The console does not query the label values in AMP to recommend one. However, when a metric mirror workspace is used or the method investigates the monitored DBs, `target_id` ("Installation wizard collector") is selected by default. With the prefix method, `target_id` assumes that the `db_instance` label is the name the installation wizard made from the identifier (for Aurora, the cluster identifier; cut at a word boundary if longer than 40 characters). It does not match if you changed the DB name yourself in the wizard. With the method that investigates the monitored DBs, the registered name written in the target list is used as is.

### Console host

- **The host must be able to reach PyPI (`pypi.org`) over HTTPS.** The job creates a Python environment for the build, and the build in the deployment scripts downloads the wheels for the Lambda packages on every run. If PyPI cannot be reached, you cannot deploy, and this version has no workaround.
- The host must have `bash`, AWS CLI v2, `zip` and Python `venv`, and the release must contain the deployment scripts and templates. If something is missing, run the host preparation step again with a release update.

### Account and Region

- The AgentCore resource types (Gateway, GatewayTarget, Harness) must be available in the Region.
- The private subnets must be in Availability Zone IDs that AgentCore VPC mode supports (otherwise the harness step fails). The harness step log shows the Availability Zone ID of each subnet.
- After 2 Lambda concurrent executions are reserved, 100 or more unreserved concurrent executions must remain.
- Actions are approved through the console's Cognito approver group. The path that approves with an IAM role opens only when you enter role names (up to 5). A role name that contains a comma and the console host role cannot be used. When the console runs locally, at least one IAM role name for approval is required.

### Check items in the review step

The **Prerequisite check** table in the review step lists the items below in the order Error → Warning → Note → Passed. If there is even one error, you cannot deploy. Right before the deployment starts, the server runs the same checks once more.

| ID | Title | What it checks |
|---|---|---|
| P01 | Execution credentials | Which credentials the console is running with (web: console host role; local: `AWS_PROFILE`) |
| P02 | Host tools and deployment files | `bash`, AWS CLI v2, `zip`, Python `venv`, and the deployment scripts and templates in the release |
| P03 | PyPI connection | Whether PyPI can be reached within 5 seconds |
| P04 | Stack status and ownership | Whether all existing stacks were deployed by this console, and that no stack is in progress or needs manual recovery |
| P05 | Name conflicts | Whether a deployment-only stack and agent account secrets (`<ENV>/…`) with the same names already exist. Whether a Harness with the same name exists is not checked and is reported as a note (if one exists, the harness step fails). |
| P06 | Search prefix and Export method | The format of the prefix, its relation to the chosen DB identifiers, and whether the Exports exist or are absent as the method requires |
| P07 | Foundation Exports | Whether the Export values match the chosen VPC, subnets and endpoints |
| P08 | Target DBs | The type, status, default port and PostgreSQL version of the DBs where accounts are created, and that they are in one VPC |
| P09 | Lambda subnets | Whether they are private subnets of the DB VPC, the default route, one VPC CIDR block, and the number of Availability Zones |
| P10 | DB security group inbound rules | Whether the security groups of the DBs where accounts are created allow the Lambda subnets (list of missing rules) |
| P11 | Master secrets | Whether the secret exists, scheduled deletion, the KMS key, a manually entered name, and a secret that appears to belong to another DB |
| P12 | DB account name | The name format, whether the two names differ, and that they are not names an earlier deployment left in the same DB |
| P13 | Metric source (AMP) | Whether the workspace exists and is ACTIVE, whether it is the same workspace the console uses, and the label mode |
| P14 | AgentCore resource types | Whether CloudFormation in the Region has the Gateway, GatewayTarget and Harness types |
| P15 | Approval settings | The Cognito settings, the IAM approval role names, and that the approver list is not empty |
| P16 | Alarm auto-start | When it is on, whether an alarm rule of another environment is on |
| P17 | Service investigation (Application Signals) | The status and ownership of the service investigation tools stack, and whether the application branch of the workflow can be kept as is |
| P18 | Lambda concurrency limit | Whether unreserved concurrency is 100 or more after 2 is reserved for the action executor |
| P19 | Other resources that match the prefix | DBs and caches that are also included in the investigation targets because they have the same prefix (prefix method) |
| P20 | Inputs that cannot be changed | Whether the inputs that are fixed while the stacks exist match the record |
| P21 | Running investigations | The number of running investigations (redeploying changes the code underneath them) |
| P22 | Screens that read the prefix separately | Whether the prefix differs from the console startup prefix (prefix method) |
| P23 | Investigation targets (monitored DBs) | Appears only with the method that investigates the monitored DBs. The number of targets, the targets that can be queried directly in the DB, the DBs whose security groups do not allow the Lambda subnets, and the items excluded from the targets |

## 3. What is created

A deployment creates **6** stacks. With service investigation on, `<ENV>-appsignals-mcp` is added, which makes 7. The exact list is shown per stack in the preview of the review step before deployment.

| Order | Stack | What it creates |
|---|---|---|
| 1 | `<ENV>-ai-deployer` | One CloudFormation-only IAM role and the two policies attached to that role (log groups, artifact bucket and encryption keys; service investigation). With the "This console publishes Exports" method, it also publishes the foundation Exports (2 network Exports and the endpoints of the engines you use; 5 with three engines). The console creates only this stack directly; the deployment scripts create the rest. |
| 2 | `<ENV>-bootstrap` | The artifact bucket (retained on deletion; its server access logs go to `access-logs/` in the same bucket and expire after 90 days), the security group for the agent, the agent DB account secrets (`<ENV>/…`; 2 each for PostgreSQL and MySQL, 1 for SQL Server; 5 with three engines) and the customer managed KMS key that encrypts them, the DB account bootstrap Lambda and its role, and a log group. It actually creates the accounts in the DBs of the engines you use. A deployment where no DB was chosen for creating accounts does not create the account secrets, the bootstrap Lambda or the account creation step. |
| 3 | `<ENV>-gateway` | The AgentCore Gateway and Gateway target, the diagnosis Lambda, IAM roles, and a log group |
| 4 | `<ENV>-harness` | The AgentCore Harness (VPC mode: sessions run in the private subnets of the foundation infrastructure and pull the managed image from private ECR in this Region), a security group for the Harness (no inbound, HTTPS outbound only), up to 4 VPC endpoints (ECR API, ECR Docker and Bedrock Runtime interface endpoints with their security group, and an S3 gateway endpoint), the hook Lambda, IAM roles, and a log group. If the VPC already has a private DNS endpoint for the same service, it is not created and the existing one is used (its security group must accept HTTPS from the VPC). The S3 gateway endpoint is attached only to private subnet route tables that have no S3 endpoint yet. If the VPC has more than one CIDR block or DNS hostnames are off, no interface endpoint is created (sessions then go out through NAT). Interface endpoints cost about $7 per month per service and Availability Zone, plus data processing. |
| 5 | `<ENV>-executor` | The action execution Lambda, the approval records table and its customer managed KMS key, an IAM role, and a log group |
| 6 | `<ENV>-workflow` | The Step Functions state machine, the Journal table and its customer managed KMS key, Lambda functions, IAM roles, the notification topic, the alarm rule (off by default on this screen), and log groups |
| Optional | `<ENV>-appsignals-mcp` | Created only when service investigation is on. An AgentCore Runtime (read-only query server for Application Signals), a Gateway target, an IAM role and an inline policy on the Gateway role, and a log group. In the job it is created before the workflow step ([section 9](#9-service-investigation-application-signals-mcp-stack)). |

![Preview in the review step: stacks and resources to be created, investigation targets (a deployment with service investigation on)](../unified-console/workshop/assets/en/04-ai-4b-stacks.png)

### CloudFormation-only role

The role in the `<ENV>-ai-deployer` stack is a service role that only `cloudformation.amazonaws.com` can assume. The console process cannot assume this role. The console only asks CloudFormation to create, change and delete stacks, and CloudFormation makes the actual changes with this role. The records are kept in the stack events and CloudTrail.

Be clear about the following points.

- **Through CloudFormation, this role is equivalent to an administrator.** The policy is scoped to the names the AI stack uses, but under those names it can create an IAM role with any policy and change the code of the bootstrap Lambda. The actions left out of the policy (such as reading secret values) are a guard against mistakes, not isolation.
- Therefore, a person who can use this screen can change the agent's Lambda code and create IAM roles. The unified console host role already has administrator permissions, so this feature does not add permissions that the host did not have.
- **Names scoped by prefix also reach other environments.** The role scope of a console whose environment name is `dbops` (`dbops-bootstrap-*`, `dbops/*` and so on) also matches the resources of another environment whose name starts with `dbops-…`. It cannot be narrowed further because the fixed templates decide names by prefix alone. In one account, choose environment names so that none is the leading part of another.
- Whether the required permissions are exactly right can be confirmed only by an actual deployment. A missing permission appears as `AccessDenied` in a failed stack event.

### DB accounts and privileges

The bootstrap connects with the master account to the DBs you chose for creating accounts and creates the accounts below (it does not connect to engines and DBs you did not choose). The read-only account is used for diagnosis queries, and the action account is used to run approved actions. For the DB chosen for each engine, CloudFormation generates the passwords and puts them in the `<ENV>/…` secrets. The default account names are `<environment name>_ro` and `<environment name>_act` (hyphens become underscores), and you can change them in the wizard. The master account and its password are not changed.

| Engine | Account | Privileges granted |
|---|---|---|
| PostgreSQL (Aurora · RDS) | Read-only account | `pg_monitor`, `pg_read_all_data`, default read-only transactions, statement and lock timeouts, connection limit |
| PostgreSQL (Aurora · RDS) | Action account | `pg_monitor`, `pg_maintain`, `pg_signal_backend`, `pg_read_all_data` (usage · read on all schemas), timeouts, connection limit |
| MySQL (Aurora · RDS) | Read-only account | `PROCESS`, `REPLICATION CLIENT`, read on `performance_schema`, `sys` and the InnoDB statistics tables, read on each user schema (`SELECT`, `SHOW VIEW`), connection limit |
| MySQL (Aurora · RDS) | Action account | `PROCESS`, read on `performance_schema`, `SELECT`, `INSERT`, `ALTER` and `INDEX` on each user schema, `CONNECTION_ADMIN` (a warning if it cannot be granted), connection limit |
| RDS SQL Server | Read-only account (login) | `VIEW SERVER STATE`, `VIEW ANY DEFINITION` (a warning if it cannot be granted) |

In PostgreSQL, the `pg_stat_statements` extension is created if it does not exist (in the `postgres` database). No action account is created in SQL Server. If an account with the same name already exists, it is reused only when it can sign in with this stack's secret, and the password of another installation is not overwritten. In that case the bootstrap fails with the "belongs to another installation" error, so choose a different account name.

The actions that can be run with the action account are fixed, and all of them run only after a person approves them.

| Engine | Actions that can be run |
|---|---|
| PostgreSQL | `ANALYZE`, `VACUUM (ANALYZE)`, `REINDEX INDEX CONCURRENTLY`, session termination (`pg_terminate_backend`). Adding an index has no means of execution, so it appears only as a human procedure. |
| MySQL | `ANALYZE TABLE`, `OPTIMIZE TABLE`, online index addition, termination of a connection that is blocking other sessions (`KILL`) |
| SQL Server, caches | None (diagnosis only) |

### Activity policy bundle

When Central management is connected to this console's installation and there is a policy file (`central-console/config/activity-policies.json`) that was approved and saved in **Per-action policies** of Central management, the deployment job puts a copy of it in the action executor's package (the `ActivityPolicyBundled` parameter of the executor stack becomes `yes`). This policy only restricts actions; it does not relax the existing policy. The executor uses the copy from the time of deployment, so after you change the policy you must redeploy the AI stack for it to take effect.

The **Activity policy** line on the status screen is one of four.

| Display | Meaning |
|---|---|
| No bundle | There is no approved per-action policy, and the executor has no copy either. This is not an error. |
| Approved, executor redeployment needed | There is an approved policy, but the executor's copy is missing or different. Redeploying applies it. |
| Applied to the executor | The copy that this console's last deployment put in is the same as the approved policy. |
| Cannot check whether it is applied · treated as not applied to the executor | One of the approval record, the policy file and the executor stack could not be checked. |

If the approved policy cannot be verified, the deployment request is rejected with "The approved activity policy cannot be verified, so the executor update is rejected". A job that tries to deploy without a policy when the executor already contains a copy is also rejected. This keeps the policy from being dropped silently.

## 4. Two methods: use existing Exports or publish Exports

The deployment scripts import the CloudFormation Exports of the foundation infrastructure: two for the network (`<prefix>-VpcId`, `<prefix>-PrivateSubnets`) and the endpoints of the engines you use (whichever apply of `<prefix>-postgresql-cluster-endpoint`, `<prefix>-mysql-cluster-endpoint` and `<prefix>-sqlserver-endpoint`). That is 5 when you use all three engines. The endpoint Export of an engine you do not use does not need to exist.

| | Use existing infrastructure Exports | This console publishes Exports |
|---|---|---|
| When | When all the required Exports exist and their values match the chosen DBs and VPC | When those Exports do not exist (for example, a console installed with a single stack) |
| Exports | Uses the existing ones as they are. The foundation stack is not touched. | The `<ENV>-ai-deployer` stack publishes the two network Exports and the endpoints of the engines you use, with the values you chose. |
| Lambda subnets | The private subnets in the Exports | You choose private subnets of the DB VPC in the wizard. |
| Additional input | None | Subnets |

**A new deployment with the method that investigates the monitored DBs uses only "This console publishes Exports".** The prefix is used only in the names of the foundation Exports (the default is the environment name) and does not need to match the DB identifiers. If you choose no DB for creating action accounts, only the two network Exports are published.

With the prefix method, the wizard proposes "Use existing infrastructure Exports" by default if a matching set of Exports exists, and "This console publishes Exports" if not. While no stack exists, the operator can change the method and the prefix. With the publish method, the prefix must be a common prefix of the chosen DB identifiers, and none of the Export names to be published with that prefix (the two network Exports and the endpoints of the engines you use) may already exist. For this reason, two consoles in the same account and Region cannot publish with the same prefix.

**Once even one stack is created, you cannot change the engines in use, the method, the prefix, the DB chosen for each engine, the master secrets, the DB account names or the subnets.** The same goes for adding or removing an engine. To change them, remove the stack and deploy anew. The additional DBs chosen for the same engine, metrics, approval, alarm auto-start, notifications and service investigation can be changed by redeploying.

The console startup prefix (`InfraPrefix`; the default for a console installed with a single stack is `dbops-monitoring`) does not need to match the DB identifiers. The prefix set in the wizard is used for the deployment, and from then on the AI console process uses that prefix too. With the prefix method, all clusters, instances and replication groups whose names start with the prefix become investigation targets, and the list appears in the preview.

## 4-1. Two ways to choose investigation targets

You choose under "How to choose investigation targets" in step 1 of the wizard. If monitoring was installed with this console's **Install · deploy** and there are monitored DBs, the initial value is "DBs monitored by this console". A console with no monitoring installation can use only "DBs whose names start with the prefix".

### DBs monitored by this console

The AI investigates the DBs that this console monitors. The DB names do not need a common prefix, and there is no limit of one per engine.

- **What becomes a target.** The DBs registered under "DBs to monitor" in the installation wizard **whose deployment succeeded**, and the DBs for which auto-discovery attached a collector in the cluster. Aurora MySQL · Aurora PostgreSQL clusters, non-cluster RDS MySQL · RDS PostgreSQL instances (including read replicas), RDS SQL Server and ElastiCache become targets. The name of a target is its AWS identifier (the cluster identifier for Aurora, the instance identifier for other RDS). There can be up to 200 targets.
- **When the monitored targets change, the targets follow without redeploying the AI stack.** Every 2 minutes the console reads the monitored targets again and updates the target list file (`config/targets.json` in the artifact bucket). The diagnosis Lambda and the investigation flow Lambda read this file at run time and remember it for 60 seconds. If the file cannot be read for a moment, they use the list they read last; if they have never read it since they started, they treat it as having no targets. Clicking **Refresh AI connection** uploads it again right away.
- **You do not choose the account used to connect to a DB.** MySQL targets are queried with the monitoring account (the monitoring account also reads schemas created later). PostgreSQL targets are queried with the read-only account created at the same time if an action account was created in that DB, and with the monitoring account otherwise. SQL Server and ElastiCache are investigated with AWS metrics · logs · Performance Insights without connecting to the DB. Before connecting with the monitoring account, the diagnosis Lambda checks that the address written in the list is the same as the address RDS reports for that DB, and does not connect if they differ.
- **Actions run only in DBs where an action account was created.** When you choose one DB per engine and that DB's master secret under "DBs to create action accounts in (optional)" in step 1, the bootstrap creates a read-only account and an action account in that DB. You can also choose a non-cluster RDS instance. If you choose nothing, the deployment only diagnoses, and no account secrets · bootstrap Lambda · DB accounts are created. The mitigation plan for a target without an action account has no execution steps, only human procedures. You cannot choose a read replica, PostgreSQL earlier than 17 or SQL Server as a DB to create action accounts in.
- **You can create action accounts in several DBs of the same engine.** Choose them under "Add more DBs of the same engine (optional)", below the DB chosen for each engine. The details are in [Create action accounts in several DBs of the same engine](#create-action-accounts-in-several-dbs-of-the-same-engine) below.

| Target | Direct DB queries | Actions |
|---|---|---|
| Aurora MySQL cluster, RDS MySQL instance | Monitoring account | Only DBs where an action account was created |
| Aurora PostgreSQL cluster, RDS PostgreSQL instance (17 or later) | Read-only account for DBs where an action account was created, monitoring account otherwise | Only DBs where an action account was created |
| Aurora PostgreSQL cluster, RDS PostgreSQL instance (earlier than 17) | Monitoring account | Not done (there is no `pg_maintain`) |
| Read replica | Monitoring account | Not done |
| RDS SQL Server | Not done | Not done |
| ElastiCache | Not done | Not done |
| DB with no monitoring account information, or whose secret is in another account · Region | Not done (AWS metrics · logs only) | Only DBs where an action account was created |

Some items are excluded from the targets even though they are monitored, and they appear in the preview with the reason: DBs in another account · Region, Multi-AZ DB clusters that are not Aurora, engines the AI does not support (Oracle, DynamoDB), items whose engine registered in monitoring differs from the actual engine, and items whose registered address (for a collector, the identifier) was not found in RDS · ElastiCache of this account · Region.

**What must be in place in advance**

- **Names of the monitoring account secrets.** The role of the diagnosis Lambda can read secrets whose names start with `db-monitoring/…` or `/db-monitoring/…` (these are the names used by "Create monitoring accounts" in the installation console and by auto-discovery). For secrets with other names, only those of the DBs that were monitored at deployment time are included in the permissions. If you later add to monitoring a DB whose secret has such a different name, you must redeploy the AI stack once before the AI connects to that DB (until you redeploy, it is investigated with AWS metrics · logs only).
- **Privileges of the PostgreSQL monitoring account.** An account that has only `pg_monitor` cannot read the statistics and execution plans of user tables (`permission denied for schema …`). "Create monitoring accounts" in the installation console also grants `pg_read_all_data` and creates the `pg_stat_statements` extension on PostgreSQL 14 or later (when you run the script yourself, you can leave this out with `--no-table-read`). For an account without this privilege, run the following once with the master account: `GRANT pg_read_all_data TO <monitoring account>;` and `CREATE EXTENSION IF NOT EXISTS pg_stat_statements;`. The MySQL monitoring account has `SELECT ON *.*`.
- **Network.** Direct DB queries work only when the DB security group has an inbound rule from the Lambda subnets to the port of the target DB. DBs without the rule and DBs in a different VPC from the Lambda functions are included in the targets with a warning and investigated with AWS metrics · logs only. The console does not change security groups.
- **DBs attached by auto-discovery.** The console host queries the cluster this console installed with `kubectl get deployments` (read-only) and reads the collector labels (DB identifier, engine, account, Region). The monitoring account secret of such a DB is found with the same naming rule as auto-discovery. If the cluster cannot be queried for a moment, the collector list read last is used, and the review step reports this as a warning.

**Changing an existing deployment to this method.** An AI stack deployed with the prefix method changes in place when you change the method to "DBs monitored by this console" in step 1 of the wizard and redeploy. The prefix, the Export method, the chosen engines and DBs, and the DB accounts stay the same; only the investigation targets widen to the monitored DBs. You cannot change in the other direction (remove the stack and deploy anew).

**Limits to know**

- **The action account can run actions in every user schema of the chosen DB.** A warning about this scope appears in step 1 of the wizard and in the preview. The PostgreSQL action account receives usage on all schemas through `pg_read_all_data`, so it can also act in schemas created later and can read tables as well. In MySQL, so that table privileges do not reach the system schemas (`mysql` · `sys` · `performance_schema` · `information_schema`), privileges are granted on each user schema that exists when the bootstrap runs. For this reason, to act on a **schema created later** in MySQL, you must turn on the Advanced item **Rerun DB account bootstrap** in step 3 of the wizard and redeploy. An action approved before that is not run; the executor reports "Schema … does not exist, or the action account has no privileges on this schema".
- If an installation job ends in failure, the DBs newly registered in that job do not become investigation targets even if their collectors are running. They are included after the next successful deployment.
- For "DBs to create action accounts in", you choose one DB per engine, and it cannot be changed after deployment (remove the stack and deploy anew). To use more DBs of the same engine, choose them under "Add more DBs of the same engine". These can be added or removed even after deployment.
- When an Aurora cluster is attached only by auto-discovery (not registered in the installation wizard), it has not been confirmed whether that cluster's AMP metrics are linked correctly. Auto-discovery attaches a collector to each instance, while the investigation target is one cluster.
- **A PostgreSQL server has several databases, and one connection of an AI tool sees only one of them.** The agent chooses the database for each query, and a table action runs in the database that contains the table ("PostgreSQL databases" below). Sessions and locks are visible for the whole server. This does not apply to MySQL.

### PostgreSQL databases

One PostgreSQL server has several databases (`postgres`, which always exists, and the ones created to hold application tables). One connection sees the tables of only one of them. This does not apply to MySQL, where one connection sees all databases of the server.

**Monitoring (collectors)**

- The collector connects to every database of the server (except `rdsadmin`, `template0` and `template1`). Table statistics (`pg_stat_user_tables_*`: dead rows, live rows, scan counts, last VACUUM and so on) come from the tables of every database and are distinguished by the `datname` label. For each database, up to 500 tables are covered in descending order of row count, and there is no upper limit on the number of databases.
- Table-level custom queries (`pg_std_table_scan_stats`, `pg_deep_table_bloat` and so on) also run in each database.

**AI investigation and actions**

- The PostgreSQL direct query tools have an optional argument `database` (`postgres` if omitted). The agent chooses it from the database that the check results point to, the name written in the symptom, and the server's list of databases.
- The arguments of table · index actions (`PG_ANALYZE`, `PG_VACUUM_ANALYZE`, `PG_REINDEX_CONCURRENTLY`) include `database`. It is shown in the arguments on the approval screen and in the report, and it is part of what is approved, so the action cannot be run against a different database after approval. The executor connects to that database, runs the action, and checks the state before and after.
- The privileges of the action account and the read account (`pg_read_all_data`, `pg_maintain`, `pg_signal_backend`) are roles that apply to the whole server, so nothing needs to be granted per database. There is nothing to set separately in the console either.

**Limits to know**

- Query statistics (`pg_stat_statements`) are visible only when the extension also exists in that database. The bootstrap creates the extension only in `postgres`. In other databases, run `CREATE EXTENSION IF NOT EXISTS pg_stat_statements;` once.
- In a database with more than 500 tables, the metrics of the tables with fewer rows are left out. On a server with very many databases, the number of collector connections (one per database) and the volume of metrics grow accordingly. The console has no setting to select or exclude specific databases.
- The autovacuum queue (`pg_std_autovacuum_worker_queue`), index drop safety (`pg_deep_index_drop_*`) and extended statistics (`pg_deep_extended_stats_staleness`) queries run only in the database of the connection address (`postgres`).
- The AI does not connect to SQL Server directly; it investigates with the collector's metrics and AWS metrics · logs. The conditions under which the SQL Server collector gathers metrics for each user database are in the section "SQL Server: metrics of all user databases" of `installer/auto-discovery/README.md` (Korean).

### Create action accounts in several DBs of the same engine

Available only with the "DBs monitored by this console" method. Expand **Add more DBs of the same engine (optional)**, which is collapsed inside "DBs to create action accounts in (optional)" in step 1, click **Add DB**, and choose a DB and that DB's master secret, one per row.

- **DBs you can choose.** MySQL · PostgreSQL DBs among the monitored DBs that actions can be run on (not read replicas, PostgreSQL earlier than 17 or SQL Server), and of an engine for which you already chose the "DBs to create action accounts in" DB. They must be in the same VPC as the DB chosen for each engine, use the default port, and have a DB security group that accepts connections from the Lambda subnets (the review step checks this). You can add up to 4.
- **You choose a master secret for each DB.** Choose from the candidate list or type the name. The RDS-managed secret of the DB chosen for each engine does not belong to any other DB, so it does not appear among the candidates. If RDS manages the master password of the DB you are adding, type the name of that secret. A manually entered name appears in the preview with the warning "The bootstrap Lambda role will read this secret". The candidates also include the secrets of other DBs of the same engine, so if you choose one secret for two DBs, the review step reports a warning.
- **Accounts and secrets.** The bootstrap Lambda creates, in that DB, a read-only account and an action account with the same names · the same privileges as in the DB chosen for each engine. The passwords differ per DB. The account secrets are created not by CloudFormation but by the bootstrap Lambda, with the names `<environment name>/db/<DB identifier>/readonly` and `<environment name>/db/<DB identifier>/action`. The roles of the diagnosis Lambda and the action executor receive permission to read secrets with these names only when there are additional DBs.
- **Adding or removing after deployment.** Add or remove rows in the wizard and redeploy. When you add a DB, the bootstrap Lambda creates the accounts and secrets for that DB. When you remove one, that DB becomes a diagnosis-only target again (it is removed from the target lists of the diagnosis Lambda and the action executor). **The accounts and account secrets of a removed DB are not deleted.** If you add the same DB again, the remaining accounts and secrets are used as they are. This is because the bootstrap does not change the password of an account that already exists in the DB; it confirms that the account belongs to this deployment by checking that it can connect with the password in the secret.
- **Removal.** When you remove the AI stack, the bootstrap Lambda deletes the account secrets of the additional DBs without a recovery window. Those of DBs removed from the list are deleted at this time too. The accounts in the DBs remain, like the accounts of the DB chosen for each engine, and appear per DB under "What remains" on the removal screen. A DB that was an action target at least once while the deployment existed appears here even if you removed it from the list.
- **Limits.** The privilege scope of the action account is the same as for the DB chosen for each engine (every user schema of that DB). A schema created later in an additional MySQL DB is also included in the action account's privileges only after you turn on **Rerun DB account bootstrap** and redeploy. Not available in a deployment with the prefix method.
- **When the deployment fails.** If account creation fails in one of the additional DBs, the deployment fails, and the account secrets already created are kept. When you fix the cause and **Run again**, the remaining secrets are used as they are. If it fails in a deployment that creates the stack for the first time, it can take about 20 more minutes until the job ends as failed (this is the time CloudFormation takes to delete the bootstrap Lambda inside the VPC). You can see the cause without waiting that long. When CloudFormation starts rolling back (the job runner checks every 30 seconds), the sentence "The stack failed and CloudFormation is rolling it back" and the failure events appear first at that step on the job screen. If you remove the AI stack without the deployment ever having succeeded to the end, the foundation stack does not know about the account secrets that deployment created. The removal job deletes those secrets itself after it deletes the foundation stack. It deletes only secrets whose name is `<environment name>/db/<DB identifier>/readonly` or `action` and whose tags (`dbops:env`, `dbops:target`) are those of this environment and that DB, and their names appear under "Permanently deleted" in the removal preview. If any could not be deleted, their names appear under "What remains" in the removal result.
- **When an additional DB was deleted in AWS.** Remove that DB from the list and deploy. When a deployment fails and CloudFormation rolls back, it connects again to the DBs of the previous list, and the rollback finishes even if that list contains a DB that no longer exists. The bootstrap Lambda leaves a marker (`bootstrap_applied`) meaning "applied to this address with this run version" in the account secret of each DB where it created accounts, and if not even a TCP connection can be made to a DB that has that marker, it does not treat this as a failure; it records `unreachable=<DB identifier>` and moves on. A case where the connection works but the operation fails (password, privileges, SQL), and a deployment with **Rerun DB account bootstrap** on, do fail. If the foundation stack is stuck in `UPDATE_ROLLBACK_FAILED` with no marker, finish the rollback with `aws cloudformation continue-update-rollback --stack-name <environment name>-bootstrap --resources-to-skip DbAccounts` and then redeploy (the rollback path was confirmed only with unit tests).

### DBs whose names start with the prefix (legacy method)

This works as described in [section 2](#2-prerequisites) and [section 4](#4-two-methods-use-existing-exports-or-publish-exports). You choose one DB per engine, and the DBs whose names start with the same prefix are investigated. The investigation targets include the Aurora clusters, non-cluster RDS MySQL · RDS PostgreSQL instances, RDS SQL Server and cache replication groups whose names start with the prefix. The target list is put in the Lambda package at build time, so when DBs that match the prefix are added or removed, you must redeploy for the change to take effect. The agent accounts are created only in the chosen DBs, so the investigation of another DB that also matches the prefix fails to connect to the DB (the review step reports a warning).

## 5. Unsupported items and limits

These are outside the scope of this version. Most are conditions of the fixed deployment code, and the console detects such an environment and reports it as a blocking item.

**Environments where you cannot deploy**

- With the prefix method, an environment that has no DB of any of the three engines (at least one of PostgreSQL 17 or later, MySQL and RDS SQL Server is required)
- Changing the engines in use after deployment (you must remove the stack and deploy anew)
- An environment where the DB identifiers have no common prefix (with the prefix method; the method that investigates the DBs this console monitors does not have this condition)
- A DB that does not use the default port (a DB where accounts are created)
- An environment where the DBs for creating accounts span two or more VPCs or VPC CIDRs
- A master secret encrypted with a customer managed KMS key
- Among PostgreSQL and MySQL DBs that are not Aurora clusters, Multi-AZ DB clusters. Non-cluster RDS MySQL · RDS PostgreSQL instances are supported ([section 4-1](#4-1-two-ways-to-choose-investigation-targets)).
- Aurora PostgreSQL earlier than 17 and RDS PostgreSQL earlier than 17 (they cannot be chosen as DBs for creating accounts; with the method that investigates the monitored DBs, they become diagnosis targets)

**What the console does not do**

- It does not modify or replace the fixed templates, scripts or build files.
- **It does not import, update or remove an AI stack that was not deployed with this feature.** A stack deployed from a workstation is shown read-only as "Deployed externally". This applies to an AI stack that was deployed from a workstation and connected to a console installed with the template for existing infrastructure (`console-host.json`). There is also no function to reconnect, from this screen, to a stack deployed elsewhere.
- It does not change or delete an Application Signals MCP stack created another way (`<ENV>-appsignals-mcp` created from a workstation with `ai-agent/appsignals-mcp/deploy.sh`). While that stack exists, you cannot turn on service investigation on this screen (see [section 9](#9-service-investigation-application-signals-mcp-stack)). This screen does not install the Application Signals add-on or register apps either (that is the Install · deploy menu).
- It does not change DB security groups, and it does not create AMP workspaces, remote write, NAT gateways or VPC endpoints.
- On removal, it does not delete the DB accounts and does not delete the artifact bucket (see [section 7](#7-removal)).
- It does not run a smoke test that tries an investigation after deployment (that costs model tokens). `gateway/test_gateway.py` remains a workstation tool. Check for yourself with one manual investigation after deployment.
- It does not change the host role, the host templates or the guard files.

**When the prefix differs from the console startup prefix**

The prefix used for the deployment applies only to the AI console process. The screen below keeps using the console startup prefix, and the screen reports this only as a warning.

- **The incident view in Central management.** Central management is a separate process and builds its own backend with the prefix from the host environment. If the prefixes differ, the incident view has no targets, and even after removal it keeps the old backend until the console is restarted.

**When you changed the account in a local run**

- A console run locally on a workstation has one state directory per checkout. If you restart the console with a different AWS account (or a different environment name or Region), the deployment record of the previous account remains in that directory. The console neither reads nor overwrites that record; it blocks deployment and import and shows the reason. First remove the deployment of the previous account, or start the console with a different state directory.
- Uploading the investigation target list again every 2 minutes is done only on the unified console host. In a local run, the deployment job and **Refresh AI connection** upload the list.

**Model and grade**

- **You cannot choose the model and the default grade** in the wizard. The defaults of the fixed templates are used, and they are kept when you run again. To use another model, deploy from a workstation.

**Language of investigation results**

- An investigation started from the console writes its results in the screen language (Korean or English) of the person who started it. An investigation whose request has no language, such as one started by an alarm or a threshold trigger, follows the `InvestigationLanguage` parameter of the workflow stack (default `ko`). A deployment from this screen does not pass this parameter, and the wizard has no field to choose it. In a workstation deployment, set it with `INVESTIGATION_LANGUAGE` ([Connect AI to an existing monitoring infrastructure](EXISTING_INFRASTRUCTURE_en.md)).

**Build**

- The Python build environment that the job uses is installed from packages with pinned versions and hashes. However, **the fixed `build.py` downloads the transitive dependency wheels that go into the Lambda packages from PyPI without pinning their versions.** For this reason, when you run again, the package hash can differ even with the same input, and the Lambda code can be updated.

**Other items deferred to later**

- A function that queries the AMP label values and recommends a label mode
- A function that pre-fills the wizard from the parameters of existing stacks
- A function that runs again a deployment imported without an input record (see [section 6](#6-interruption-run-again-import))

**Verification in a real environment has not been done by following the procedure in [section 10](#10-verification-procedure-in-a-real-environment).** Section 10 is a plan for verification to be done later.

## 6. Interruption, run again, import

### When a job fails or is interrupted

- The job stops at the failed step, and the later steps are skipped. The screen shows the failed step and the failed stack events.
- **If the console stops or is restarted by a release update, the running job is terminated.** The job does not resume. The screen shows it as "Interrupted". CloudFormation finishes or rolls back the operations it has already received. Do not do a release update during a deployment.
- Clicking **Cancel** stops the running script. In this case too, CloudFormation carries the operations it has already received through to the end.
- If the status is "A CloudFormation operation or the process of an earlier job is still in progress", wait until it finishes and then try again.
- After the console restarts, an earlier job is shown as "Running" only when it is actually running (only when the job's run lock is held). An earlier job that is not is shown as "Interrupted" and cannot be cancelled.

### Run again

**Run again** runs the same steps again from the beginning. Each step is made so that the result is the same even when it runs several times.

- If a stack is in progress, it waits until it finishes.
- A stack that was rolled back during its first creation (`ROLLBACK_COMPLETE` and so on) is deleted and created again only when this console created it. When the bootstrap stack is deleted this way, the name of the retained bucket is recorded and shown under "Remaining resources".
- If nothing changed, the stacks do not change. However, the job marker tag changes every time, and the Lambda code can be updated as described above.
- If you run again while an investigation is running, the Lambda code and the state machine can change underneath that investigation. The screen reports the number of running investigations as a warning.
- If it failed with an error saying that the service role cannot be assumed (`cannot be assumed`), the role that was just created is not ready yet. Run again.
- To grant the DB account privileges again, turn on the Advanced option "Rerun DB account bootstrap" in the wizard and deploy. This flag is used for that one deployment only.

### Import into this console

The **Import into this console** button appears when the status is "An AI stack is deployed under this environment name, but it does not match this console's records". This is the case when the console's state directory was reset (for example, the host was replaced) or another console with the same environment name worked on the stack last.

- When you type the environment name to confirm, the console reads the prefix and the method from the outputs of the `<ENV>-ai-deployer` stack, creates a record, and reconnects the AI backend.
- You cannot import if even one externally deployed stack is mixed in.
- If the input record of the same deployment remains in this console, it continues to be used. If not, **an imported deployment can only be reconnected and removed; it cannot be run again.** To change options, remove it and deploy anew.
- So that two consoles with the same environment name cannot work at the same time, each job leaves its own marker on the `<ENV>-ai-deployer` stack. When another console starts a job, the job that was already running stops with "Another console started a job". Import is the procedure by which a person then decides which console manages the stack.

## 7. Removal

**Remove** is done at `#/ai-deploy/remove`. The screen shows **Pre-removal check**, **Deletion order**, **Permanently deleted** and **What remains**, and the removal starts only after you type the confirmation text `delete <ENV>`. When removal starts, the AI screens of this console are disconnected right away. If the removal fails or is cancelled, the console reconnects to the remaining stacks.

### Conditions before removal

The items of the Pre-removal check table (R01–R06) check the conditions below. If there is even one error, you cannot start the removal.

- Of the six stacks, all that exist must have been deployed by this console (R01). If even one was not, the whole removal is refused. **The console does not delete a stack it did not create.**
- There must be no running investigation (R02).
- No other stack may be importing the Exports of the stacks to be deleted (R03). Example: an `<ENV>-appsignals-mcp` that this console did not create. The screen tells you which stack it is. An `<ENV>-appsignals-mcp` that this console created is deleted first by the removal job.
- There must be no stack that is in progress (R04) or in a state that needs manual recovery (`UPDATE_ROLLBACK_FAILED` and so on, R05).
- Alarm auto-start must be off (R06). If it is on, first redeploy with it off. This keeps an alarm from starting an investigation during the deletion.

### Deletion order

It is the reverse order of deployment. If there is a service investigation tools stack (`<ENV>-appsignals-mcp`) that this console created, it is deleted first (it is the side that imports the Exports of gateway and bootstrap).

1. `<ENV>-workflow`
2. `<ENV>-executor`
3. `<ENV>-harness`
4. `<ENV>-gateway`
5. `<ENV>-bootstrap`
6. `<ENV>-ai-deployer` — deleted only after the five above (and an `<ENV>-appsignals-mcp` that this console created) are all gone, because those stacks are deleted with this stack's role.

If it fails midway, it shows the failed stack events and stops. The same applies when you cancelled the removal or it was interrupted because the console stopped. When you start the removal again with **Resume removal** on the status screen, it continues deleting from the remaining stacks. **Redeploy**, which appears alongside it, creates the stacks you just deleted again. Do not click it if you intend to finish the removal. After the bootstrap stack has been deleted too, you cannot redeploy with the same DB account names (the accounts remain in the DBs), so the screen reports this as an input error.

### Permanently deleted

- The agent DB account secrets (`<ENV>/…`; 5 with three engines; together with the account secrets of the additional DBs chosen for the same engine). They are deleted immediately, without a recovery window.
- The **investigation history** (Journal table) and the **approval records** (approval table)
- The notification topic, the alarm rule, the state machine, the Lambda functions, the IAM roles, the AgentCore Gateway and Harness, and the security group for the agent
- The VPC endpoints that the harness stack created and their security group. Other clients in the VPC that used those endpoints go out through NAT again, as before.
- The customer managed KMS keys of the account secrets, the approval table and the Journal table. They are scheduled for deletion and deleted after 7 days (you can cancel the deletion during that time).
- For a deployment with service investigation on, the service investigation tools (Application Signals query runtime and Gateway target)
- The Exports published with the "This console publishes Exports" method (5 with three engines)

If you need to keep the investigation history, save it separately before removal.

### What remains and manual cleanup

The removal result screen and the status screen afterward show the list of remaining resources (only to users with the installation permission). DB accounts are shown with their DB identifiers.

**Artifact bucket.** The bucket of the `<ENV>-bootstrap` stack is set to be retained in the template, so it remains with all object versions. It contains the investigation reports and the deployment code. A bucket left when the first deployment was rolled back also appears in the same list. Delete it yourself if you do not need it.

1. In the S3 console, open the bucket shown in the list.
2. Run **Empty**. The bucket uses versioning, so all versions and delete markers must be deleted.
3. **Delete** the bucket.

**DB accounts and privileges.** The agent accounts and privileges in the DBs where accounts were created remain as they are. This is because the bootstrap does not delete accounts on a delete request, and the removal job does not connect to the DBs. The secrets that hold the passwords are deleted together with the stacks, but the accounts and their passwords remain valid in the DBs. Delete the accounts you will not use. If you deploy again to the same DB, the console rejects the remaining names and proposes, by default, new names with a generation number, such as `_g2`. The same applies when the removal finished but the console could not record the result (for example, the console stopped during the last deletion). The console treats a deployment whose stacks no longer exist as a past deployment and counts that deployment's account names as remaining. A deployment where no DB was chosen for creating accounts leaves no accounts in the DBs.

Connect with the master account and delete the remaining accounts yourself. The account names are in the list of remaining resources in the removal result. Only a read-only account (login) is created in SQL Server, so only the read-only account appears in the list. The statements below were derived from the list of privileges the bootstrap grants; they were not run against a real DB in this work. On a production DB, check the targets first.

```sql
-- PostgreSQL (run DROP OWNED first in each database where privileges were granted)
DROP OWNED BY <read-only-account>;
DROP ROLE <read-only-account>;
DROP OWNED BY <action-account>;
DROP ROLE <action-account>;

-- MySQL
DROP USER '<read-only-account>'@'%';
DROP USER '<action-account>'@'%';

-- RDS SQL Server
DROP LOGIN [<read-only-account>];
```

**Other things that remain.** The foundation stack of the "Use existing infrastructure Exports" method is not touched. Log groups that the AgentCore service created by itself may remain (this is inferred from the code and not confirmed). The console's job history and the record of the removed deployment remain in the console state directory.

## 8. Manual rollback when removal is stuck

If the removal from the screen keeps failing, delete the remaining stacks that this feature created yourself, from a workstation with an administrator role. Do not delete other stacks whose names start with `<ENV>-`. The console's own stack and an `<ENV>-appsignals-mcp` that this console did not create can also start with the same prefix.

1. First check the cause of the failure. Look at the failure events on the screen or the stack events in the CloudFormation console. If it is blocked because another stack uses the Exports, clean up that stack first.
2. Delete the remaining stacks in the [deletion order](#deletion-order): workflow → executor → harness → gateway → bootstrap. If an `<ENV>-appsignals-mcp` that this console created remains, delete it before gateway.
3. **Delete `<ENV>-ai-deployer` last.** The other stacks remember the service role this stack created and are deleted with that role. If you delete this stack first, the role is gone and the deletion of the other stacks fails. If that has already happened, you must specify another role when deleting (`RoleARN` of CloudFormation `DeleteStack`; this was not run in this work).
4. Do not use the `cleanup` mode of the deployment scripts. It deletes stacks by name only and does not check who created them.
5. After deleting the stacks, delete the DB accounts, then empty and delete the bucket, as described in [What remains and manual cleanup](#what-remains-and-manual-cleanup). If there were additional DBs chosen for the same engine, also check in Secrets Manager whether account secrets whose names start with `<ENV>/db/` remain.
6. When you refresh the screen after all the stacks are gone, it shows "The AI stack is not deployed yet". Even when you deleted the stacks yourself this way, the console treats that deployment as a past deployment, shows the DB account names of the recorded input as remaining, and in the next deployment rejects the same names and proposes names of the next generation. However, the name of the retained bucket may not appear in the list in this case, and if it was a deployment imported without an input record, the account names are not known either. In that case, delete the DB accounts or choose different account names yourself in the next deployment. If you use the same names, the bootstrap fails with the "belongs to another installation" error.

## 9. Service investigation (Application Signals MCP stack)

Service investigation is a feature that investigates **application services** (target ID `svc-<service>`), not DBs. It needs three things: a read-only tool server that queries Application Signals (the `<ENV>-appsignals-mcp` stack: one AgentCore Runtime and the Gateway target `appsignals`), the application branch of the workflow, and the list of services to investigate. When you turn on **Service investigation (optional)** in step 3 of the deployment wizard, the deployment job of this screen creates all three together. There is nothing to run separately on a workstation.

**What is needed in advance.** The Application Signals add-on must be installed on the EKS cluster deployed with this console's installation wizard (Install · deploy › Add-ons), and the services must be registered (App registration) and reporting to Application Signals. Metric and trace collection itself works without the AI stack. What you turn on here is "the AI investigates those services". If the conditions are not met, the switch does not turn on and the reason is shown. When no services are reporting, the **Open Add-ons** and **Open App registration** buttons appear as well.

**Values you choose.**

- Environment: one `eks:<cluster>/<namespace>`. The cluster is fixed to the EKS cluster this console deployed, and you choose one namespace. You cannot include several namespaces as investigation targets at once.
- Services: up to 20 of the services that reported to Application Signals in that environment within the last 24 hours. A service with a dot or an underscore in its name cannot be used as a target ID, so it does not appear in the list. A service already in use as an investigation target can be kept even if it drops out of the list because it had no requests for a while.

**When you deploy with it on**, the job gets one more step, "Service investigation tools (appsignals-mcp)", before the workflow step (`ai-agent/appsignals-mcp/deploy-console.sh`).

1. It builds the runtime package and uploads it to the artifact bucket (a PyPI connection is required).
2. It creates the stack with the Gateway target off. Up to this point there is no effect on the Gateway and the Harness.
3. It calls the runtime directly to check it. It checks that the tool list matches the policy, that the chosen services can be queried, that out-of-scope requests (another environment, wildcards, a service not in this environment, control paths) are rejected, and that no account ID, private IP or DB endpoint remains in the results. If the check does not pass, it does not attach the runtime to the Gateway and ends the job as failed (the runtime stack remains, and when you run again it continues from the same step).
4. If the check passes, it turns on the Gateway target. The workflow step that follows receives the chosen environment as `APP_SIGNALS_ENVIRONMENT`, adds the application branch, and registers the chosen services as investigation targets.
5. When the deployment finishes, the console writes the service list to the state directory (`/var/lib/dbops-unified/modules/ai-deploy/app_services.json`). The **Start investigation of this service** button on the "Applications (Application Signals)" screen and the start of a service investigation read this file. This file remains even when a console update changes the release folder.

When a stack whose target is already on is redeployed, the target is not turned off and on again (application investigations would lose the tools in between). The check runs after the stack is updated, and if the check fails, the job ends as failed. In this case the target stays on, so fix the cause and redeploy.

**When you turn it off and redeploy**, the workflow without the application branch is deployed first, then the `<ENV>-appsignals-mcp` stack is deleted, and the service list in the state directory is deleted. Investigations of service targets can no longer be started. If you only save with the switch off, nothing changes. The change happens when you deploy.

**Ownership.** Ownership of the `<ENV>-appsignals-mcp` stack is determined the same way as for the other five stacks: it belongs to this console only if it was created with the CloudFormation-only role and its stack ID is in this console's records. The permissions for it are in a separate policy (`ServiceInvestigationPolicy`) of the `<ENV>-ai-deployer` stack, and they are narrowed to the one role that the `<ENV>-appsignals-mcp` stack creates and the one runtime log group.

**When a stack with the same name created another way exists** (a stack created from a workstation with `appsignals-mcp/deploy.sh`). This screen only shows that stack as "Not created by this console" and does not change or delete it. In this case you cannot turn on service investigation. Delete the stack first from where it was created, and then turn it on. When you run again with the switch off, the rules below apply.

- This screen does not turn the application branch that the stack turned on either on or off by itself. The reference is **the workflow that is deployed now**. The console queries the definition of the `<ENV>-incident` state machine to check whether the branch exists.
  - If there is no branch, it does not pass `APP_SIGNALS_ENVIRONMENT`. This is the same even if that stack's Gateway target is on.
  - If there is a branch, only when the stack's `EnableGatewayTarget` is `true` and `AllowedEnvironments` is a single `eks:<cluster>/<namespace>` value does it pass that value as `APP_SIGNALS_ENVIRONMENT` and keep the branch as is. In any other case it blocks running again. This prevents the branch from being dropped without a warning.
  - If it cannot check whether the branch exists (the state machine definition cannot be read), it blocks running again.
  - In every case, **running again rebuilds the workflow from the source of this console release and deploys it.** If you deployed the workflow from a workstation with newer source, its content is replaced with that of this release. The preview shows this as a warning. The service list in this case is `ai-agent/workflow/app_services.json` in the release folder, and a console update carries the filled-in file over to the new release.

**On removal.** The removal job deletes an `<ENV>-appsignals-mcp` stack that this console created first (because it is the side that imports the Exports of gateway and bootstrap). If a stack with the same name that this console did not create exists, the removal is blocked. First delete it from where it was created with `bash ai-agent/appsignals-mcp/deploy.sh cleanup`. For the whole order, follow the Cleanup section of the [Application Signals operations guide](APPLICATION_SIGNALS_en.md).

**When a service with the same name also exists in another cluster.** The tool that finds metrics by service name alone (`query_service_metrics`) rejects the request if the same name also exists outside the allowed environment. This is the tool's behavior to keep values of another environment from being mixed in, and during an investigation the agent uses the tools that also take the environment (`get_endpoint_performance`, `find_traces`). For this reason, the check during deployment queries the services only with calls that pass the environment.

**Limits.** The call relationships between services and the stores the services use (`depends_on`, `stores`) are not written in the list. They are read with the dependency query of Application Signals during the investigation. The control paths to exclude from the investigation use the template default (`/chaos`) and cannot be changed on this screen. The check is a call that invokes the runtime directly, so the console host role must have the `bedrock-agentcore:InvokeAgentRuntime` permission (the host role in both host templates has administrator permissions). A service investigation produces only the cause and recommendations; it has no plan, approval or execution steps.

## 10. Verification procedure in a real environment

This section is a plan that has not been run yet. It adds accounts to shared DBs and adds imports of existing Exports, so get approval before you start.

### What is not confirmed yet

1. Whether the AWS CLI and boto3 on the host use the credentials of the instance role when run with a profile that has only the Region (confirmed only with a local fake metadata endpoint).
2. Whether `python -m venv` and the hash-pinned pip install work on the host (AL2023, x86_64), and whether the four builds run.
3. Whether the permissions of the CloudFormation-only role are sufficient and not excessive for creating, updating and deleting the five stacks.
4. Whether `aws cloudformation deploy --role-arn` behaves as assumed, whether the role is shown on the stack, and whether a role that was just created can be assumed right away.
5. Whether the release of the Lambda network interfaces and the deletion of the security group finish within the time limit of the removal step.
6. Reconnecting the backend in place under real traffic, the number of investigation targets, and the AMP connection.
7. Whether a change of the job marker (role tag) is accepted as a stack update every time, and whether the name of the retained bucket can be read from the stack resource list even after a rollback.
8. Whether stopping the console on the host terminates the job and the scripts and the screen shows "Interrupted", whether the run lock behaves the same on Linux, and whether the definition of the `<ENV>-incident` state machine can be queried with the console host role ([section 9](#9-service-investigation-application-signals-mcp-stack)).
9. Whether CloudFormation sends `aws:SourceArn` and `aws:SourceAccount` when it assumes the stack service role (an item for hardening the trust policy).

The time taken and the disk usage on the host have not been measured either.

### Environment

The names of the environment used for verification (console stack, DB identifiers, prefix, AMP alias) are not written in this repository. They are kept separately in the verification plan. Below, `<ENV>` is the environment name of that console and `<prefix>` is the common prefix of the target DB identifiers.

- It must be a console installed with a single stack, with no AI stack and no `<ENV>-*` Exports.
- You must publish a release that contains this feature and update that host. This is a separate, visible step, and consoles that other teams use are not touched.
- The target DBs of all three engines must use the default ports, Aurora PostgreSQL must be 17 or later, and the 5 foundation Exports with the prefix `<prefix>` must exist (run 1). If the target DBs have no master secret managed by RDS, that path is confirmed only by unit tests. If the account has an AMP workspace whose alias starts with `<prefix>`, the "Do not use" path is also confirmed only by unit tests. Before verification, query these conditions again and write them in the plan.

### Run 1 — Use existing infrastructure Exports

Choose the three `<prefix>-*` DBs. The proposed method is "Use existing infrastructure Exports" and the prefix is `<prefix>`. The Lambda functions are placed in the private subnets of the DB VPC that are in the Exports, the workspace whose alias starts with `<prefix>` is connected automatically for AMP, and alarm auto-start is turned off.

Expected result: all nine steps succeed, the AI backend is connected, the `<prefix>-*` DBs are shown as investigation targets, and one manual investigation started by a person completes.

### Run 2 — Run again and interruption

1. **Run again** without changing anything. There must be no stack changes other than the job marker tag and (if any) the Lambda code.
2. Turn on "Rerun DB account bootstrap" and redeploy.
3. Restart the console service while a step is running. The screen must show "Interrupted", and **Run again** must complete to the end.

### Run 3 — Removal

Run the removal. The five stacks and `<ENV>-ai-deployer` must be gone, the bucket and the DB accounts must be shown as remaining resources, the screen must return to "The AI stack is not deployed yet", and the other AI screens must show the reconnection guidance and a sentence that points to this screen.

### Run 4 — This console publishes Exports

In the wizard, change to "This console publishes Exports" and enter a value that is shorter than `<prefix>` and is a common prefix of the three DB identifiers (no Exports with that prefix may exist). Check that second-generation account names (`_g2`) are proposed and that a warning says the prefix differs from the console startup prefix, then deploy, and remove.

### Side effects to announce in advance

- Agent accounts are created in the shared DBs for each generation (2 each in PostgreSQL and MySQL, 1 in SQL Server). They remain after removal until you delete them yourself.
- While the stacks exist, the number of stacks that import the `<prefix>-*` Exports increases.
- One more alarm rule is created (in the off state).
- Bedrock throughput is shared with other environments.

### Cost and time

- There is no always-on compute. The costs are the Secrets Manager secrets (5 with three engines), log storage, a small number of Lambda, Step Functions and DynamoDB requests, and the model tokens of one investigation. No estimate in money was made.
- The time of the first run on the host (creating the build environment and building) has never been measured. Allow one hour per run, including removal. Record measured values together with the number of runs.

### Rollback

Use the removal on the screen. If it gets stuck, follow [section 8](#8-manual-rollback-when-removal-is-stuck): from a workstation with an administrator role, delete only the remaining ones of the six AI stacks in order (`<ENV>-ai-deployer` last; do not delete the console's own stack), delete the DB accounts of that generation, and empty and then delete the remaining bucket.
