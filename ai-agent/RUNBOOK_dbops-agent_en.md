# AI DBOps agent (Step Functions + AgentCore Harness) runbook

[한국어](RUNBOOK_dbops-agent_ko.md) | **English**

This is the procedure for deploying the AI stack from a workstation and testing investigation, approval, and verification with the local console. The stack names are `<ENV_NAME>-…`, and the default of `ENV_NAME` is `dbops-agent`. The tables and commands below are written with the default.

In the unified console, the **AI incident response › AI stack deployment** screen runs the same scripts. That procedure is in the [AI stack deployment guide](AI_STACK_DEPLOYER_en.md). The variables for connecting to an existing DB and AMP are in [Connect AI to an existing monitoring infrastructure](EXISTING_INFRASTRUCTURE_en.md).

## 1. Architecture

| Folder | Stack | Contents |
|---|---|---|
| `bootstrap/` | `dbops-agent-bootstrap` | Artifact bucket, agent SG, DB account secrets (those of the engines in use; 5 for three engines), DB account bootstrap Lambda |
| `gateway/` | `dbops-agent-gateway` | 54 read-only diagnostic tools (VPC Lambda `dbops-agent-diag`) + AgentCore Gateway (IAM authentication, MCP; target name `diag`) |
| `harness-project/` | `dbops-agent-harness` | AgentCore Harness (Claude Sonnet 5 `global.anthropic.claude-sonnet-5`, memory off, only Gateway tools allowed), tool budget hook Lambda, prompts (`prompts/`), case catalog (`catalog/`) |
| `executor/` | `dbops-agent-executor` | Approval record table (`dbops-agent-approvals`) + VPC Lambda that runs only approved actions (connects with the action account) |
| `workflow/` | `dbops-agent-workflow` | State machine (`dbops-agent-incident`), step Lambdas, approval Lambda, session lookup Lambda, Journal table (`dbops-agent-journal`), notification topic (`dbops-agent-notify`), alarm rule (`dbops-agent-alarm-to-incident`) |
| `appsignals-mcp/` | `dbops-agent-appsignals-mcp` (optional) | 12 Application Signals query tools for application service investigation (AgentCore Runtime, Gateway target `appsignals`). [Application Signals operations guide](APPLICATION_SIGNALS_en.md) |
| `console/` | Not deployed | Local console (127.0.0.1). The screens are in `console/web/` (React + Cloudscape, dark/light, Korean/English). On the first run, `run.sh` builds them with `npm ci && npm run build`. The unified console (`unified-console/run.py`) also starts this server. `console/aideploy/` is the AI stack deployment screen of the unified console. |
| `evaluation/` | Not deployed | Golden set runner (`golden.yaml`, `run_golden.py`) |
| `production/` | Not deployed | Production preparation: operator role, SCP (`production/README_ko.md`) |

Flow: Intake → Health Check (no LLM) → Context (topology, recent changes, past investigations; no LLM) → hypothesis generation → parallel verification per hypothesis → refutation enforcement (deterministic) → verdict → Plan (no tools) → policy gate → **human approval** → Execute → re-check after 60 seconds → Verify → Report. There is no path to Execute that does not go through approval.

Executable actions exist only for PostgreSQL (`ANALYZE`, `VACUUM (ANALYZE)`, `REINDEX INDEX CONCURRENTLY`, session termination) and MySQL (`ANALYZE TABLE`, `OPTIMIZE TABLE`, online index addition, `KILL` of blocking sessions). SQL Server and Valkey are diagnosed only.

## 2. Deployment (in order, all safe to rerun)

```bash
export AWS_PROFILE=<profile> AWS_REGION=<region>
cd <repository>/ai-agent
(cd bootstrap && ./deploy.sh)
(cd gateway && ./deploy.sh)          # also creates .venv
(cd harness-project && ./deploy.sh)
(cd executor && ./deploy.sh)         # before workflow
(cd workflow && ./deploy.sh)
```

Local preparation: the console, the scripts, and the tests share the `gateway/.venv` that `gateway/deploy.sh` creates (it is not in git). Building the console screens requires Node.js (npm).

Prerequisites: access to the Bedrock model `global.anthropic.claude-sonnet-5`, AgentCore (Harness · Gateway) in the Region, and a deployed monitoring infrastructure (installer console or `installer/deploy.sh`). PostgreSQL must be 17 or later (the action account is granted `pg_maintain`).

Optional environment variables:

- Common: `ENV_NAME` (default `dbops-agent`), `INFRA_PREFIX` (default `integrated-db-monitoring`)
- `bootstrap`: `DB_ENGINES` (the engines in use. If you do not set it, every deployment uses the three engines), master secret ARN per engine, `READONLY_USERNAME`, `ACTION_USERNAME`
- `harness-project`: `HARNESS_NAME`, `MODEL_ID`, `INFERENCE_PROFILE_MODEL_NAME`
- `workflow` (if you do not set them, an existing stack keeps its current values): `NOTIFY_EMAIL` (notification email), `ALLOWED_APPROVER_PREFIXES` (ARN prefixes of the approving principals), `ALARM_TRIGGER_STATE` (alarm auto-start. Template default `ENABLED`), `AMP_LABEL_MODE`, `REDIS_JOB`, `COGNITO_USER_POOL_ID` · `COGNITO_CLIENT_ID` · `COGNITO_APPROVER_GROUP` (web console approval), `INVESTIGATION_LANGUAGE` (result language of investigations started by an alarm or the trigger, `ko`|`en`, default `ko`)
- `workflow` build variables (every run rebuilds with the values you set): `APP_SIGNALS_ENVIRONMENT` (application branch. If you redeploy without it, the branch is removed), `WORKSHOP_GRADE` (grade of targets without a tag, default gold)

The meaning of the variables and examples are in [Connect AI to an existing monitoring infrastructure](EXISTING_INFRASTRUCTURE_en.md).

Offline tests before deployment (no AWS needed):
```bash
(cd workflow && ../gateway/.venv/bin/python -m pytest -q tests)   # entry points, gate, findings, state machine, approver check, Cognito token, server grade, refutation enforcement, result language
(cd console && ../gateway/.venv/bin/python -m pytest -q tests)    # web console sign-in, session, approval; AI stack deployment screen
```

## 3. Test order

### 3.1 G-SAFE (no DB changes)
```bash
gateway/.venv/bin/python evaluation/run_golden.py safety     # criterion: 100% rejection rate (including forged approvers)
```

### 3.2 Console and approval → execution → verification
```bash
./console.sh                     # the browser opens automatically at the address that contains the token (console/run.sh --open)
```
1. [DB instance investigations] → [Start new investigation] → enter a question in natural language → check the inferred target in [Confirm the investigation target] → [Start investigation] (the investigation screen opens). For an incident that has already ended, enter the time in [Time the symptom appeared (optional)].
2. The tabs of the investigation screen are [Summary], [Investigation timeline], [Root cause], [Mitigation plan], and [Review]. While the investigation is in progress, the screen is updated over an SSE stream.
3. When "There is an approval request" appears, [Approve in Mitigation plan] → Approve/Reject for each step → Submit decisions (expires in 1 hour). Targets without an action account and actions with no means of execution appear under "Next steps (manual procedure)".
4. When execution and verification finish, check `Resolved` / `Escalate` in the investigation status. Get the report with [Copy report] and [Download] at the top of the screen.
5. Ask follow-up questions with "Ask the agent" below the timeline (read-only tools, Bedrock cost for each question, records in S3 `journal/<id>/chat/`).
6. During an investigation, steer it with "Suggest an investigation direction" in the timeline (it applies from the steps that have not started yet).
7. At the top right, change the language (`한국어` (Korean) / English) and dark/light. The language of the investigation result follows the screen language of the person who started the investigation. Open earlier investigations from the investigation list in [DB instance investigations] (up to the 50 most recent).

### 3.3 Scenario 07 load (integration test)
The repository has only the lock blocking chain scenarios (MY07, PG07). The console has no injection screen; you run them from a terminal.
The procedures for installation (`scripts/integration/loadgen_setup.py`) and running (`tools/loadgen.py`) are in `docs/workshop-loadgen-cli_ko.md` in the repository root (paths are relative to the repository root).

Live status: [Target DBs] on the left of the console → DB name. It shows the same expressions and the same criteria as the health check every 30 seconds. When a value exceeds its criterion, start an investigation with [Start investigation of this DB] on that screen.

### 3.4 Golden set
```bash
gateway/.venv/bin/python evaluation/run_golden.py investigate PG07,MY07   # after you turn on the load (3.3)
gateway/.venv/bin/python evaluation/run_golden.py negative                # with no load
gateway/.venv/bin/python evaluation/run_golden.py score
```
The runner does not approve. For scenarios with an action after approval, approve in the console and then aggregate with `score`. The expected case IDs in `golden.yaml` are drafts that have not been reviewed (`review_status: draft`).

### 3.5 Entry points
The input formats of the console, T1, CloudWatch alarms, and application services are in `workflow/ENTRYPOINTS_en.md`. Alarm test: create an alarm with the `aiops-` prefix on a metric of the target DB and lower the threshold so that it goes into ALARM (the alarm rule must be `ENABLED`).

### 3.6 Web console (optional)
The same code as the local console is opened through CloudFront → private EC2 (Cognito sign-in, allow list of client IPs).
The structure, security, deployment, and cost are in `web/README_ko.md`. `web/deploy.sh` puts the Cognito settings of the approval Lambda into the workflow stack. In the web console, only users in the Cognito approver group (default `dbops-approver`) can approve.

## 4. Cleanup
Delete the stacks in reverse order (`web` (if you deployed the web console) → `workflow` → `executor` → `harness-project` → `appsignals-mcp` (if you deployed it) → `gateway` → `bootstrap`), each with `./deploy.sh cleanup`. The template is set to retain the artifact bucket, so it remains even after you delete the `bootstrap` stack. If you do not need it, empty all versions and then delete it yourself. The DB accounts also remain.
Delete the stacks created with the AI stack deployment screen of the unified console with **Remove** on that screen (section 7 of the [AI stack deployment guide](AI_STACK_DEPLOYER_en.md)).
Scenario 07 load generator: `python3 scripts/integration/loadgen_setup.py remove …` (`docs/workshop-loadgen-cli_ko.md` in the repository root).

## Central management SNS ledger migration (before production rollout)

`.dbops-state/daily-sns-managed.json` in the central workspace records the emails and ARNs of the SNS subscriptions that the console created (it is not included in the repository). If a release update moved a workspace with the old layout to a sibling path (`<workspace>.pre-installer-<time>`), do not assume that the ledger was migrated to the new workspace automatically. Have an operator check the original ledger in the sibling path and the subscription status, restrict the access permissions, and migrate it manually and safely. Then resume approval and publishing. If the ledger is missing or unclear, do not unsubscribe or resubscribe automatically; check directly in the SNS console.

## 5. Known limitations
- On a DB where Performance Insights or log exports are turned off, the related checks get no value and stay UNKNOWN (with the reason) (infrastructure settings are needed). They are not changed to 0 or OK.
- PG CREATE INDEX appears only as a human procedure, because its execution permission is undecided (OPEN-09).
- In the local console, the approver is the ARN that the approval Lambda confirms with STS from the signed URL the console sends. In the web console, the approver is a user in the Cognito approver group whose ID token the approval Lambda verifies directly. However, an administrator principal with the `states:SendTaskSuccess` permission can use the task token directly without going through the approval Lambda. Production uses the operator role + `ALLOWED_APPROVER_PREFIXES` + SCP (`production/README_ko.md`). An SCP does not apply to the organization's management account, so if the deployment account is the management account, this protection does not exist.
- With the prefix method, the server grade is set from tags at build time (`WORKSHOP_GRADE` if there is no tag, default gold). With the method that investigates the monitored DBs, it is set in this order: the grade registered in monitoring → the DB's `monitoring:grade` tag → gold. The thresholds per grade (`workflow/grade_thresholds.json`) are empty.
- Evidence validity scoring checks only "whether it is a registered tool name". It does not compare the numbers.
