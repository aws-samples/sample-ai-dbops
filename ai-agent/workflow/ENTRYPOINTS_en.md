# Incident workflow entry points (input contract)

[한국어](ENTRYPOINTS.md) | **English**

This is the `StartExecution` input of the state machine `<ENV_NAME>-incident` (Export `<ENV_NAME>-StateMachineArn`. The default of `ENV_NAME` is `dbops-agent`). All entry points use the same state machine, and Intake determines the target. The target must be an ID in the target list (letters, digits, and hyphens, up to 63 characters). If it is not in the list, the investigation does not start (`UNKNOWN_TARGET`). If an incident is already in progress for the same target, the new execution ends with `MERGED` and the signal is added to the Journal of the existing incident (FR-IN-05).

Contract tests: `workflow/tests/test_offline.py` (`test_entry_*`).

## 1. Console / CLI

```json
{"target_id": "integrated-db-monitoring-postgresql-cluster", "symptom": "Slow responses after the batch",
 "source": "console", "requested_by": "<caller arn>", "server_id": "<optional: account/region/id>"}
```
`target_id` is an ID in the target list: the cluster identifier for Aurora MySQL · PostgreSQL, the instance identifier for RDS MySQL · PostgreSQL that is not in a cluster and for SQL Server, and the replication group identifier for Valkey. For `source`, the console sends `console` and the CLI sends `cli`. If it is missing, `manual` is recorded. The console does not send `server_id`.

Optional `incident_time` (ISO 8601 UTC or epoch seconds): the time the symptom appeared. Set it when you investigate an incident that has already ended or a past batch.
In the CLI it is `start_incident.py start <target> "<symptom>" --at 2026-11-09T12:00:00Z`, and in the console it is the [Time the symptom appeared (optional)] field.

Optional `language` (`ko` | `en`): the language of the investigation result (the text the model writes). The console sends the screen language of the person who started the investigation.
If it is missing or has another value, the deployment default is used (stack parameter `InvestigationLanguage`, default `ko`. `DBOPS_LANGUAGE` of the step Lambdas). Intake writes it to `META.language`,
and each step passes it as `language` in the message it sends to the model (`language_fields` in `workflow/src/common.py`). For English, the message also carries an instruction to write in English (`output_language`).
The text the workflow writes itself (report headings, check names, workflow notes) is in Korean, and the console shows it translated with a dictionary on the English screen.

## Investigation time window (`META.window`, workflow/src/window.py)

Intake sets it once, and Health Check and the hypothesis, verification, and verdict steps use the same value.

| Item | Value |
|---|---|
| `anchor` | `incident_time` → alarm `state.timestamp` → time of receipt, in this order (`anchor_source` = user / alarm / received) |
| `start` ~ `end` | `anchor - 30 minutes` ~ time of receipt |
| `baseline_start` ~ `baseline_end` | The 1 hour right before the window start (a baseline that the incident period is not mixed into) |

- If the anchor is in the future, it is cut to the time of receipt, and if it is more than 7 days old, it is cut to 7 days ago. This is recorded in `note`. If `incident_time` cannot be read, the time of receipt is used and this is recorded in `note`.
- Health Check judges by the worst value in the window (`peak`, `peak_label`). The baseline is the 1 hour right before the window start, and the previous-week reference is 1 week before the anchor.
  The re-check after an action (`phase=verify`) looks only at the current value.
- For the time-dependent tools of the investigation steps (hypothesize · verify), the hook enforces `start_time` (`harness-project/hook/hook.py` `window_violation`).

## 2. T1 (FR-IN-03)

```json
{"server_id": "<ACCOUNT_ID>/us-east-1/integrated-db-monitoring-postgresql-writer",
 "db_identifier": "integrated-db-monitoring-postgresql-writer",
 "collection_interval": "60", "mode": "report_only", "symptom": "<optional: summary of the T1 rule result>",
 "source": "t1", "requested_by": "ai-threshold-trigger", "incident_time": "<optional: time the threshold condition was last observed>"}
```
- The threshold trigger (`ai-agent/trigger/workflow_runtime.py`) sends `StartExecution` once in this format. It does not wait for the investigation to finish. The execution name is fixed to a value made from the job ID, so sending the same job again results in `ExecutionAlreadyExists`, and the trigger treats that as started.
- If `db_identifier` is an instance, it is changed to the cluster it belongs to (the target of investigation and action is the cluster = the current writer).
- `server_id` is checked against the actual account/region. If they differ, the investigation does not start (`TARGET_MISMATCH`).
- `mode` and `collection_interval` do not change the flow. They only go into the default symptom sentence when `symptom` is missing. Whether an action runs is always decided by human approval (even with `report_only`, the flow goes as far as the plan and approval steps).
- The request has no `language`, so the language of the result is the deployment default (`InvestigationLanguage`).

## 3. CloudWatch alarm (FR-IN-02)

EventBridge rule `<ENV_NAME>-alarm-to-incident`: when an alarm with the `aiops-` prefix goes into `ALARM`, the rule starts an execution with the following input.
```json
{"alarm": <detail of the CloudWatch Alarm State Change>, "source": "cloudwatch_alarm"}
```
The target is found from the metric dimensions (`DBClusterIdentifier`, `DBInstanceIdentifier`, `ReplicationGroupId`, `CacheClusterId`). The symptom is made from the alarm name and reason. The language of the result is the deployment default (`InvestigationLanguage`). To turn off the rule: `ALARM_TRIGGER_STATE=DISABLED` when you deploy workflow (stack parameter `AlarmTriggerState`). The template default is `ENABLED`, and the AI stack deployment wizard of the unified console passes `DISABLED` by default.

## 4. Test run marker (`lab`)

The format of section 1 + `"lab": {"scenario": "PG07"}` (optional). `lab` is stored only in the Journal META and does not go into the agent input (FR-CON-16). The stored keys are `scenario`, `case`, `started_at`, and `expires_at`.
The console does not send this value. The evaluation runner (`evaluation/run_golden.py investigate`) uses it to mark the executions to score.

## 5. Application service (`svc-<service>`)

This is [Start investigation of this service] on the [Applications (Application Signals)] screen of the console. The format is the same as in section 1, and only the target is a service.
```json
{"target_id": "svc-order-api", "symptom": "Errors and slow responses have increased in the order API (order-api)",
 "source": "console", "requested_by": "<caller>", "incident_time": "<optional: time the symptom appeared>"}
```
- `target_id` is `svc-` + the service name. The service list is `workflow/app_services.json` (the console reads the same file).
  The default in the repository is an empty list. List the services to investigate (`order-api` in the example above is a name used for illustration):
  ```json
  {"version": 1, "namespace": "<namespace>", "target_prefix": "svc-",
   "services": [{"name": "<service>", "depends_on": ["<another registered service>"], "stores": ["<description of the data store>"]}]}
  ```
  `depends_on` · `stores` are passed to the prompt only as "declared configuration" (they are not measured values). You can leave them empty.
  In an environment where service investigation is turned on in the AI stack deployment of the unified console, you do not fill in this file by hand. The deployment job fills the list in its working copy with the services chosen in the wizard and builds (`depends_on` · `stores` are left empty), and the console reads the list written in the state directory.
- Build variable `APP_SIGNALS_ENVIRONMENT` (the Application Signals environment name, for example `eks:<cluster>/<namespace>`. The namespace must be
  the same as `namespace` in `app_services.json`. If the list is empty, the build stops):
  `APP_SIGNALS_ENVIRONMENT=eks:<cluster>/<namespace> bash deploy.sh`
  - If you set it, the `svc-*` targets go into `config/targets.json` and the application branch (`App*` states) is attached to the state machine.
  - If you do not set it, the target list and the state machine definition are the same as without this feature. An investigation of `svc-*` does not start (`UNKNOWN_TARGET`).
    **If you build and deploy again without the variable, the branch is removed.**
  - A build that turns on the branch reads `harness-project/prompts/application/{hypothesize,verify,judge}.md`.
    If any one of them is missing, the build stops before it creates the package (zip).
- Intake determines the target without querying AWS (`engine=application`, and the service, environment, and declared dependencies set by the build).
  `target.tool_args` holds the arguments that are passed as they are to the Application Signals tools.
- The investigation time window is `anchor - 10 minutes` ~ time of receipt, and the baseline is the 1 hour right before it (`application window: anchor-10m` in `note`).
  The order for determining the anchor is the same as in the table above. Why it is not 30 minutes: so that incidents caused one after another do not fall into the same window.
  This window applies only to Health Check and to the tools that take time arguments. The two metric tools (`query_service_metrics`,
  `get_endpoint_performance`) always look at the 1 hour up to now.
- The `lab` key is not included. Which scenario was running is not recorded in the Journal.
- Path: `RouteIntake → AppHealthCheck` (6 `HC-APP-*` checks, CloudWatch `ApplicationSignals`) `→ … → AppParse → Report`.
  The investigation sessions get only the `appsignals___` tools of the Gateway. There are no action plan, approval, or execution steps, so when the cause is found,
  the final status is `Recommendation only`.

Contract tests: `workflow/tests/test_app_engine.py`, `test_app_statemachine.py`, `test_app_reasoning.py`. `test_app_db_pinned.py` checks that
the path for DB targets is unchanged.
