# DBOPS central management console

[한국어](README_ko.md) | **English**

The central management console lets you edit the monitoring configuration files on screen and handles each change in the order `write change draft → approve → save configuration → apply to operations`. The server is `dbops_console/` and the screens are `peer-web/`. There are two ways to run it.

- **Inside the unified console**: `unified-console/run.py` starts the central server on a loopback address, and the **Central management** menu of the unified screen uses this server. Login is the unified console's own, and no separate central password is created. For the connection method and the managed workspace, see [Using central management in the unified console](docs/unified-console_en.md).
- **Standalone**: you start it directly with `console.py` and log in with a local account. The screen address is `/peer/`. Follow [Standalone run](#standalone-run) below.

The procedure for deploying it separately as a container in EKS is in the [deployment guide](../docs/README_en.md).

## Directory layout

| Path | Contents |
|---|---|
| `console.py` | Entry point. It accepts the `serve`, `init-user`, `recover` and `acknowledge-deploy` commands |
| `dbops_console/` | Server. `server.py` (HTTP boundary and start options), `service.py` (change lifecycle), `store.py` (SQLite state and file storage), `auth.py` and `federation.py` (login), and the per-screen modules |
| `peer-web/` | Current screens (React, Cloudscape). A standalone run serves the build output `peer-web/dist` at `/peer/`, and the unified console puts `peer-web/src` in its own screen bundle |
| `web/` | Former standalone screen (`index.html`, `app.js`, `styles.css`). The server does not serve this screen and sends requests for `/`, `/index.html`, `/app.js` and `/styles.css` to `/peer/`. The files are referenced by the required list of the deployment bundle (`scripts/lib/dbops_management/bundle.py`) and by the static test (`tests/ui_static_test.py`) |
| `data/diagnostic_action_catalog.json` | Diagnosis and action catalog data |
| `examples/diagnosis-config.example.json` | Example of manual diagnosis settings |
| `scripts/diagnose-now.py` | CLI that uses the same diagnosis backend without the console server |
| `docs/` | [Unified console connection guide](docs/unified-console_en.md) and working notes (notifications and thresholds, catalog, Grafana). The `View Grafana charts` screen that `GRAFANA_VIEW_ko.md` and `grafana/` describe exists only in the former standalone screen (`web/`) |
| `tests/` | Server and screen tests |

## Screens

The **Central management** menu of the unified console has the thirteen items below (`peer-web/src/UnifiedCentral.jsx`).

| Menu | What it does |
|---|---|
| Management status | Reads the status of collectors, nodes and storage from the connected monitoring store (Prometheus in EKS, or AMP) with fixed queries. Items that are not verified are shown first |
| Monitoring by DB engine | Sets the DB engines to collect from and the DB identifiers to exclude, and shows the number of registered targets per engine together with the actual collection observations |
| Accounts · Regions | Sets the collection Regions and the cross-account role ARN for each account |
| Collection intervals | Sets the common and per-engine seconds/minutes/hours intervals and the daily collection time |
| Daily settings · schema collection | Sets the servers and replication groups whose actually applied parameters and schema are collected once a day, and the collection and report times |
| SNS notifications | Sets the emails and SNS topic of each recipient group and the daily change report targets |
| Collection scripts | Sets whether each custom collection script is collected and its seconds/minutes/hours placement, adds new scripts, and shows or edits the source |
| Per-action policies | Sets the action mode for each diagnosis and action item (action ID) |
| Register monitored targets | Shows the full list of monitored targets, and registers or changes self-managed DBs or excludes them from monitoring |
| AI analysis thresholds | Sets the DBs for automatic analysis and the call conditions per metric, and shows the automatic analysis run status |
| Diagnosis · action catalog | Shows the whole catalog read-only |
| Executions · post-action reports | Covers post-action reports, central execution approval records, and diagnosis from centrally collected metrics |
| Configuration changes · audit log | Shows recent configuration changes and the audit log, and reviews, approves, saves and applies changes to operations |

The standalone screen (`/peer/`, `peer-web/src/App.jsx`) has a login screen, the **DB environment settings** menu (the nine screens from `Monitoring by DB engine` to `AI analysis thresholds` in the table above) and the **DB incident investigations** menu (New investigation, Target DBs, Investigation history). The investigation menu works only when the server is started with `--peer-incidents`. The `Management status`, `Diagnosis · action catalog`, `Executions · post-action reports` and `Configuration changes · audit log` screens exist only in the unified console. In the standalone screen, you reopen and review a change from `Configuration change history` at the bottom of each settings screen.

The functions below are provided only through the server API and are not in the current screens (`peer-web`).

- Usage, and execution history based on the execution journal: `usage` and `executions` of `GET /api/state`, and `POST /api/refresh` (usage needs `--metrics-origin`, execution history needs `--execution-region`)
- Change drafts for the platform settings (`settings`), common action policy (`policies`), Grafana and AWS links (`connections`, `GET /api/dashboard-link`), common collection intervals (`intervals`) and manual targets (`targets`) areas
- Rollback draft of a change: `POST /api/changes/<change ID>/rollback`

### Screen language

You choose Korean or English from the language item in the top menu. The default is Korean. The chosen language is stored in the browser (`dbops.lang` in `localStorage`), and changing it reloads the screen. The Korean text written in the code is the source text, and the English text is looked up in a dictionary by the Korean source text.

| File (`peer-web/src/`) | Contents |
|---|---|
| `i18n-en.js` | Text in the screen code (`t("…")`) |
| `i18n-server-en.js` | Text that the server sends (notices, errors, plan descriptions) |
| `i18n-catalog-en.js` | Catalog content. It is downloaded when you open the Per-action policies or catalog screen in English mode |

Text that is not in a dictionary stays in Korean. Values stored on the server and values sent to the server are the same regardless of the language.

## What it manages

If the repository has `config.yaml`, the console treats it as the Production configuration (namespace `db-monitoring`); if not, as the Workshop configuration (namespace `observability`) (`variant` in `dbops_console/settings.py`). The root of this repository has no `config.yaml`. The managed workspace that the unified console host assembles has a copy of the `config.yaml` deployed by the installation wizard, so it works as the Production configuration.

Among the paths below, the overlay and registry files (`custom-metrics/script-assignments.yaml`, `central-console/config/`, `central-console/manual-targets/`, `central-console/target-exclusions.yaml`, `central-console/connections.json`, `ai-agent/config/console_action_overrides.yaml`) are created the first time you save.

- **Collection intervals**: changes `tiers` (common) and `engine_tiers` (per engine) in `custom-metrics/monitoring-config.yaml`. The ranges are realtime 1–60 seconds, standard 1–60 minutes and deep 1–24 hours, and `min`/`max` in the settings file can narrow them further. A per-engine value (MySQL, PostgreSQL, SQL Server, Oracle, Valkey/Redis) follows the common value when it is left empty. The seconds value of a SQL engine cannot be shorter than the common seconds value. Valkey/Redis accepts only the seconds value, and this value is the actual scrape interval. For Oracle, the interval is written only to the per-metric `scrapeinterval` of the official exporter format (`custom-metrics/oracle/official/`), and the community format files have no interval field. The `Basis for collection intervals by engine` table on the screen shows nominal values based on the source, not deployed or measured values.
- **Daily collection time**: `daily` (enabled or not, time, time zone) in the same file and the per-engine time overrides. It cannot be changed to enabled without a verified image digest (`daily.image`) and explicit targets (`daily.targets`). There is no apply-to-operations path that publishes this value to the cluster. It reaches the daily collection CronJob in the cluster only when a person runs `python3 scripts/daily-collection.py apply --config custom-metrics/monitoring-config.yaml --approve`.
- **Daily settings · schema collection, SNS notifications**: the two screens each edit their own part of one file, `ai-agent/config/daily-reporting.yaml`. Saving the collection settings does not change the recipient groups, and the reverse is also true. The collection criteria and the report policy are in [Daily settings and schema collection and the SNS summary report](../docs/daily-reporting_ko.md) (Korean).
- **Collection scripts**: there are three kinds of change.
  - Placement: records whether each script is collected and its seconds/minutes/hours placement in `custom-metrics/script-assignments.yaml`. The source tier files are not changed. Valkey/Redis does not support placement.
  - New script: for MySQL, PostgreSQL, SQL Server and Oracle, one read-only SQL block is appended to the source tier file (for Oracle, to both the official and the community formats). For Valkey/Redis, only numeric fields of the existing INFO response are registered in `custom-metrics/redis/console-scripts.yaml`, and the source Lua is not edited.
  - Source edit: only the per-engine source tier files (`custom-metrics/<engine>/{realtime,standard,deep}.yaml`, `custom-metrics/oracle/official/`) are edited. For the generated files `custom-metrics/mysql/sql-exporter/*.yaml` you must edit the source, and `redis-custom-metrics.lua` cannot be edited because there is no safe way to validate its syntax. SQL is accepted only as read-only statements that start with `SELECT`/`WITH`/`SHOW`/`EXPLAIN`. Static validation cannot prove that user-defined functions have no side effects, so the exporter DB account also needs read-only least privilege and a statement timeout.
- **Monitoring by DB engine, Accounts · Regions**: the engines for auto-discovery, the excluded identifiers, and the collection accounts and Regions. The Workshop configuration saves them in `auto-discovery/discovery-scope.json`, and the Production configuration saves them in `monitoring.auto_discovery` of `config.yaml`. In the workspace of the unified console host, `config.yaml` is not changed and the values are saved as an overlay in `central-console/config/discovery-overrides.json`. Turning an engine off or excluding an identifier does not delete Exporters, Secrets or service DBs that are already running.
- **Register monitored targets**: shows the registered and declared targets and the actual observations of the connected Prometheus in one list. Registration alone does not show a target as being collected, and a target with no observation or an old observation is not verified.
  - Register or change a self-managed DB: saves the target ID, engine, host and port, the name of an existing Kubernetes Secret, and the TLS mode in `central-console/manual-targets/registry.yaml` and the generated manifests. The password itself is not accepted. Valkey/Redis registered from the console needs a Secret reference and TLS. An engine whose TLS setting cannot be proven from the manifest alone is registered only when you write a reason for accepting the risk (`tls.insecure_ack`). Mounting a private CA bundle is not supported. Only the basic Exporter is registered, and the custom SQL grade and daily collection of a manual target are not connected automatically.
  - Monitoring exclusion: records the per-target exclusion from live monitoring in `central-console/target-exclusions.yaml`. The target is removed only from the confirmed Prometheus scrape path. DB queries by the Exporter and daily collection can continue.
  - Connection check: `console.py` does not connect the checker that verifies the same network source location as the collector, so the check is disabled on the screen.
- **Per-action policies**: for each action ID in the catalog, saves one of `report_only` (detailed report only, the default), `approval` (run after approval) or `auto` (automatic action) in `central-console/config/activity-policies.json`. A mode more active than the detailed report can be chosen only for the 13 items whose execution path is reviewed, and only within the range that the common action policy (`ai-agent/policy/action_policy.yaml`) allows. Items that share the same engine and action get the most restrictive value. This file is read, in the restricting direction only, only when it is connected to the action executor with `AIOPS_ACTIVITY_POLICY_FILE`. The console cannot check whether the executor is connected, and saving alone does not turn on automatic or approval-based execution.
- **AI analysis thresholds**: the targets and the per-metric rules in `ai-agent/config/ai-trigger-rules.yaml`. It adds targets (created with the engine default metrics of MySQL, PostgreSQL and SQL Server) and deletes them, changes whether automatic analysis is used, and changes the values of rules that are already declared (`min`, `absolute`, `increase_percent`, `decrease_percent`, `cooldown_seconds`, `max`). A rise is detected when `current value ≥ min` and the value exceeds `absolute` or `increase_percent`, and `decrease_percent` is independent of `min`. The comparison baseline is the average of the previous 1 minute, and the check is skipped when there is no baseline value or it is 0. `max` is a candidate for a separate SNS alarm, and this value alone does not call Bedrock. This change has no apply-to-operations step. In the unified console, the trigger manager (`ai-agent/trigger/hostd.py`) that the launcher starts alongside detects the saved file and restarts the trigger, and `Automatic analysis run status` on the screen reads its status file (`--ai-trigger-status-file`). In a standalone run, no trigger manager is connected.
- **Diagnosis · action catalog**: see [Diagnosis and action catalog](#diagnosis-and-action-catalog) below.
- **Post-action reports**: shows, read-only, the reports that the action executor writes (`aiops.action_report/v1`) from the `--action-report-dir` folder or an S3 prefix (`DBOPS_ACTION_REPORT_S3`, `s3://bucket/prefix/`). If the executor does not write to that location, the list is empty, and this does not mean that there were no executions.
- **Execution approval**: when `--execution-region` and `--approval-table` are set, the requests in the approval table are loaded. Approving or rejecting needs `--enable-live-writes`, the approver role or higher, a match with the target, action and parameter hash of the current request, and a reason of 4 or more characters. Approval changes only the status of the approval record and does not run a DB action. The execution journal (`ai-agent/tools/execution_journal.py`) records only when `AIOPS_EXECUTION_JOURNAL_ENABLED` is `true` in the execution environment, and the default log group is `/aiops/action-executions`. Recording of the `executing` stage at the actual DB connection boundary is not connected.
- **Platform settings, common action policy, links** (API only): platform settings change only values that are on the allowlist and whose format and range can be checked. There is no function for arbitrary environment variables, files or command execution. The common action policy overlay (`ai-agent/config/console_action_overrides.yaml`) is saved only in the direction that restricts the existing policy, and it takes effect only when the path of that file is set in `AIOPS_CONSOLE_POLICY_FILE` of the action execution environment. If the specified file does not exist or is invalid, the executor refuses the action. Links (`central-console/connections.json`) store only HTTPS addresses, and availability and permissions are not checked.

In the workspace of the unified console host, changes that write `config.yaml` and platform settings changes are not accepted (`managed_by_installer`). You change those values in the `[Install · deploy]` menu and deploy again. If there is no base deployment from the installation wizard yet, change drafts for the areas that the deployment consumes are not accepted either (`installation_required`).

## Change flow

1. **Write change draft**: you change values on the screen, write the reason for change (3–1000 characters) and press `Create change draft`. The server validates the input and creates the file diff and the apply plan. The status is `Awaiting review`. One change can hold up to 30 files, each up to 1 MiB.
2. **Approve**: on the change review screen, you check the file changes and the warnings, write the approval reason and press `Approve change draft`. The status becomes `Approved`. If another change was saved in the meantime and the configuration version is different, you cannot approve and a new change draft is needed.
3. **Save configuration**: an administrator presses `Save approved configuration`. The server validates the plan again and writes the files. It refuses if the source files or the plan changed after approval. When saved, the configuration version goes up by 1 and the status is `Configuration file saved`. Saving alone does not apply the change to the deployed collectors or action executors.
4. **Apply to operations**: for a change that has an apply-to-operations path, an administrator presses `Apply approved change to operations`. This button appears only when the server is started with `--enable-live --enable-live-writes`. When it is off, the screen shows commands that run the same job directly on the host.

![Change review screen: review the file changes and approve](../unified-console/workshop/assets/en/06-ce-2-review.png)

Applying custom scripts and collection intervals to operations works **per engine**, not on the one file you edited. Also review the scope warning and the number of publish sources shown in the change draft.

### When the author and the approver are the same

By default, approval by the same person is allowed but marked. Before approval, the review screen shows `The author and the approver are the same. If you approve, the audit log records that it was approved without an independent review.`; an approved change gets the warning `The author and the approver are the same. This change was approved without an independent review.`; and the audit log (`change_approved`) records `self_approved: true`.

When started with `serve --require-independent-approval`, the server refuses approval by the author (it records `change_approval_refused`) and the approve button is disabled. After a restart in this mode, changes that the same person approved before are also refused at save configuration and apply to operations, so you must write a new change draft for a different approver to review. In the unified console, put `"--require-independent-approval"` in `CentralOptionsJson` of the console stack, and in a container deployment set the environment variable `DBOPS_REQUIRE_INDEPENDENT_APPROVAL=true` (with a value other than `true`/`false` the server does not start). This option is the approval policy for configuration changes and is separate from the approval of DB action execution.

### What apply to operations does

| Change | What runs | Publish target |
|---|---|---|
| Collection intervals (seconds, minutes, hours), collection script placement, new SQL registered as enabled, Valkey/Redis INFO field registration, source script edit | For each engine, `scripts/central-sync.sh publish <engine> --version console-<hash>`, then `status` and a comparison of the ConfigMap content | The central ConfigMaps of that engine: `<engine>-custom-queries-{realtime,standard,deep}`, `<engine>-exporter-params`, and per engine `mysql-collectors`, `mssql-collectors`, `oracle-custom-metrics`, `redis-custom-lua`, `postgresql-custom-queries-{gold,silver,bronze,none}`. The state before and after publishing is kept in the history ConfigMap `<engine>-exporter-history-<version>` |
| Monitoring by DB engine, Accounts · Regions (workspace of the unified console host) | `scripts/central-target-sync.py discovery`. A change that turns engine collection off or back on then runs `scripts/central-scrape-sync.py publish` | ConfigMap `db-discovery-config` of the `db-discovery` CronJob, and the scrape settings of the `prometheus-server` ConfigMap |
| Register or change a self-managed DB | `scripts/dbops-manual-target.py publish-saved`, then the scrape publish | The Exporter objects of that one target, and the `prometheus-server` ConfigMap |
| Monitoring exclusion and re-inclusion | `scripts/central-scrape-sync.py publish` | `prometheus-server` ConfigMap |
| Daily settings · schema collection, SNS notifications | SNS subscribe and unsubscribe requests, `ai-agent/setup/daily-reporting-sync.sh publish` and `verify` | Daily collector ConfigMap `ai-daily-reporting-config` |
| Daily collection time, Per-action policies, AI analysis thresholds | None (save only) | — |

- The `custom-metrics-propagate` CronJob in the cluster (every 10 minutes) applies the central ConfigMaps to the Exporters. So even when both the publish and the content comparison match, the result is `Published · collection not confirmed`, not `Applied and verified`.
- The published version is determined by the hash of the approved publish sources. If any publish source of that engine changes after approval, it stops before applying to operations.
- Changing the seconds interval of a SQL engine does not change the Prometheus scrape interval. The seconds value of Valkey/Redis is published to `redis-exporter-params`, but confirming the central ConfigMap is not treated as proof that the actual scrape interval changed.
- For SNS, only the verified email of the person who runs the apply to operations is subscribed, and only subscriptions that this console created are unsubscribed. Other recipients must subscribe themselves.
- The daily collector is published only when the installation record left by the installation wizard (`.dbops-state/daily-reporting-binding.json`) is on, and it is not published in the Workshop configuration.
- The runner executes only the commands on a fixed allowlist (`dbops_console/worker.py`). It does not run arbitrary commands.

### Apply to operations result statuses

| Shown on screen | Value | Meaning |
|---|---|---|
| Not applied yet | `not_applied` | Saved only |
| Apply in progress | `deploying` | Running. The job on the host continues even if you leave the screen |
| Published · collection not confirmed | `published_pending` | Publishing and the read check are finished. Application by the collectors and actual collection are not checked |
| Applied and verified | `verified` | Every read verification passed with an exact comparison |
| Partially confirmed | `partial` | Only some steps were confirmed |
| Redeployment required | `requires_redeploy` | The console has no apply path to run, so a separate redeployment is needed |
| Failed — actual status needs attention | `failed` | The publish or the check after publishing failed. It may be applied only partially |
| Not run (no cluster changes) | `not_executed` | It stopped at the preliminary read or the plan comparison and wrote nothing |

Apply to operations can run only in the `Not applied yet` and `Not run` statuses. For `Failed`, check the actual status and then continue with a new change draft. The server does not retry automatically. For a change in the `Published · collection not confirmed` status, `Check individual metric observations` reads the time of the last sample of the registered `aki_*` metrics (declared Aurora PostgreSQL targets only).

If the server stops during apply to operations, that change stays in `Apply in progress` and blocks other changes. Release it with the procedure in [Recovery after an interruption](#recovery-after-an-interruption).

## Roles

| Role | Allowed actions |
|---|---|
| `viewer` | View the configuration, catalog, status and records |
| `editor` | View, write change drafts, load the operations collection status, run diagnosis |
| `approver` | View, approve change drafts and execution requests, load the operations collection status, run diagnosis |
| `admin` | All of the above, plus save configuration and apply to operations |

The screen hides or disables buttons according to the role, but the server makes the decision again for every request (`dbops_console/auth.py`). To separate the author and the approver, use separate editor and approver accounts, and limit admin to saving, applying to operations and recovery. How Cognito groups become roles in the unified console is in [Using central management in the unified console](docs/unified-console_en.md#roles).

## Audit log

The `Configuration changes · audit log` screen and `GET /api/audit` return the latest 200 records, and `GET /api/settings-changes` returns the latest 100 changes. The event names are as follows.

| Event | When it is recorded |
|---|---|
| `user_created`, `login`, `login_failed` | Local account creation and login (standalone run) |
| `change_drafted`, `change_approved`, `change_approval_refused` | Change draft written, approved, approval by the author refused |
| `file_apply_started`, `file_apply_completed`, `file_apply_interrupted`, `file_apply_recovered` | Save configuration started, completed, interrupted; recovery with `recover` |
| `live_deploy_started`, `live_deploy_finished`, `live_deploy_manually_acknowledged` | Apply to operations started, finished; acknowledgment with `acknowledge-deploy` |
| `target_inventory_refreshed`, `observations_refreshed` | Operations collection status loaded, `POST /api/refresh` |
| `network_check_unavailable`, `network_check_requested`, `network_check_completed` | Connection check request |
| `execution_decision_requested`, `execution_decision_unconfirmed`, `execution_decision_confirmed` | Execution request approved or rejected |
| `diagnosis_recorded` | Diagnosis result saved |
| `peer_request_received`, `peer_request_unconfirmed`, `peer_request_returned` | Incident investigation request (`--peer-incidents`) |

In the unified console, `User` is the Cognito `sub` (`local-operator` in a local run).

## Standalone run

### Prerequisites

- Python 3 and PyYAML are required. Operations reads (AMP, Bedrock, the approval table, S3 reports) need boto3 (`unified-console/requirements.txt`). The screens are built with Node.js and npm.
- The console host and write permission on the repository are the trust boundary. An OS user who can write to the repository can also change the server and the deployment code, so limit this to least privilege.
- `console.sqlite3` is created in the state folder (`--state-dir`) and stores password hashes, sessions, and the full text before and after each change. Use a private directory that is separate from the repository, and exclude it from anything that is exposed through Git, sharing or backups. The server sets the folder to `0700` and the files to `0600`.
- Use a separate state folder for each repository. Starting with a state folder that is linked to a different repository is refused (`state_repo_mismatch`).
- There is no default account and no default password. You create the administrator account yourself.

### Start

Run from the repository root. First build the screens, then put a 14–256 character password in the `DBOPS_CONSOLE_INIT_PASSWORD` environment variable and create the administrator account.

```text
(cd central-console/peer-web && npm ci && npm run build)
python central-console/console.py init-user --state-dir central-console/private-state --username admin --role admin
python central-console/console.py serve --state-dir central-console/private-state
```

The default address is `http://127.0.0.1:8765` and the screen is at `/peer/`. After you create the account, unset the password environment variable. If the screens are not built, `/peer/` returns 404. The build output is read from `central-console/peer-web/dist` of the repository that `--repo` points to. To run two repositories at the same time, give each a different `--state-dir` and `--port`.

If you use the repository root itself as the managed workspace, it is read as the Workshop configuration. This repository has no workshop deployment script (`deploy-all.sh`), so the environment variable rows of the platform settings that the script used to read are shown as read-only, and the auto-discovery scope (`auto-discovery/discovery-scope.json`) is only saved.

A login session lasts 1 hour, and after 5 wrong attempts with the same address and name within 15 minutes, login is refused for a while. To listen on a non-loopback address, you need `--tls-cert`, `--tls-key` and the exact `--origin`. This server is a standard-library HTTP server, so keep it behind an internal network or VPN and a firewall allowlist.

### Start options

| Option | Meaning |
|---|---|
| `--repo` | Configuration workspace to read and write. The default is the root of this repository, and `custom-metrics/monitoring-config.yaml` must exist |
| `--state-dir` | State folder (required) |
| `--host`, `--port`, `--origin`, `--tls-cert`, `--tls-key` | Listen address. Default `127.0.0.1:8765` |
| `--enable-live` | Turns on operations reads. `--health-*`, `--diagnosis-config`, `--execution-region`, `--metrics-origin` and `--peer-incidents` work only with this option. Without it, no external reads are made |
| `--enable-live-writes` | Turns on apply to operations and approval of execution requests. Accepted only together with `--enable-live` |
| `--health-region`, `--health-cluster-name`, and `--health-workspace-id` or `--health-prometheus-namespace` | Source for Management status and for the observations of monitored targets. All three of Region, cluster and source are required, and AMP and in-cluster Prometheus cannot be given together |
| `--health-prometheus-service`, `--health-prometheus-port`, `--health-prometheus-local-port`, `--health-prometheus-single-cluster` | Service of the in-cluster Prometheus (default `prometheus-server:80`), local port forward, single-cluster mode. Accepted only together with the namespace |
| `--diagnosis-config` | Manual diagnosis settings JSON |
| `--execution-region`, `--approval-table`, `--journal-log-group` | Execution approval table and execution journal. The approval table name has no default |
| `--action-report-dir` | Post-action report folder (read-only) |
| `--metrics-origin` | HTTPS Prometheus address for usage queries (API only). Only unsigned HTTPS is supported |
| `--peer-incidents` | Connects the incident investigation backend (`ai-agent/console`). Starting an investigation, asking questions and approving also need `--enable-live-writes` |
| `--ai-trigger-status-file` | Status file that the trigger manager writes (read-only) |
| `--federation-secret-file` | Shared secret file for the unified console connection. When it is set, local login is not used |
| `--require-independent-approval` | Enforces separation of the author and the approver |
| `--username`, `--role`, `--password-env` | For `init-user`. The default role is `admin`, and the default password environment variable is `DBOPS_CONSOLE_INIT_PASSWORD` |
| `--change-id`, `--reason` | For `recover` and `acknowledge-deploy` |

If the status query (`--health-*`) and manual diagnosis (`--diagnosis-config`) point to different stores, the server does not start and reports `health_backend_mismatch`. There is no path by which the server calls, on its own, an address saved on the screen.

## Recovery after an interruption

A change whose save configuration stopped partway (`Recovery needs attention`) is returned to its state before the save with `recover`. If the records cannot prove that the files hold what this change wrote, it stops without writing or deleting anything, and in that case you recover manually.

```text
python central-console/console.py recover --state-dir central-console/private-state --change-id <change ID>
```

For a change whose apply to operations stopped partway, release the lock with the command below only after you check the actual state of the Kubernetes resources yourself.

```text
python central-console/console.py acknowledge-deploy --state-dir central-console/private-state --change-id <change ID> --reason "result of checking the actual resources and follow-up actions"
```

This command does not redeploy or roll back. It leaves that apply to operations as `Failed` and only releases the lock.

## Manual diagnosis

When you give the diagnosis settings with `--diagnosis-config`, the console reads the collected metrics of the registered targets with fixed queries and asks a Bedrock model for an analysis. In the unified console, go to `Diagnosis from centrally collected metrics` on the `Executions · post-action reports` screen, enter the `Diagnosis scope` (Individual target or All connected targets) and a question (1–2000 characters), and press `Run read-only diagnosis`. The editor, approver and admin roles can run it. The result is shown as JSON, and the latest 100 results are stored on the server. To run it without the server, use `central-console/scripts/diagnose-now.py --config <settings JSON>`. For the settings format, see `examples/diagnosis-config.example.json`.

Diagnosis is read-only. It does not call model tools, end sessions, change settings or run SQL, and it does not build and run arbitrary PromQL or SQL from the user's question. Model calls can incur cost. Do not put passwords or personal information in the question.

### Conditions for diagnosing all connected targets

Example questions:

- Among the servers whose CPU usage is more than 30% right now, tell me which ones are worth reviewing for action, and the evidence.
- Are there any MySQL servers where slow queries occur at 1 or more per second? Tell me the average rate over the last 5 minutes and what else to check.

The result is divided into the interpreted condition (`criteria`), condition met (`candidates`), condition not met (`not_candidates`), cannot be determined (`undetermined`), excluded from the condition (`excluded`) and population coverage (`coverage`). Servers are classified by calculation from fixed metrics and comparison conditions, and for an unsupported or ambiguous question the console asks you to enter the condition again.

- CPU: CloudWatch `AWS/RDS CPUUtilization`, `Average`, 300-second period, of the RDS instance mapped to the target. Process CPU seconds per second and the CPU utilization of the whole instance are not used interchangeably. A target without `cloudwatch_db_instance_identifier` in the diagnosis settings is shown with the reason for exclusion. The AMP `db_instance` label and the RDS identifier are not assumed to be the same.
- MySQL slow queries: `dbha:mysql_global_status_slow_queries:rate5m`, the average per-second rate over the last 5 minutes. `1 or more per second` is compared with this average rate, not with the count in a single 1-second interval.
- `exceeds 30%` and `more than 30%` are interpreted as `>30`, and `1 or more` as `>=1`.
- Only targets registered in the diagnosis settings are evaluated. Targets that are managed but are not in the diagnosis settings are shown separately in `coverage`.
- A server that meets the condition is a candidate for review. CPU above 30% is not, by itself, sufficient evidence of a failure or of a need for tuning.

## Diagnosis and action catalog

The catalog has 283 base activities and 3 extension activities, 286 in total: MySQL 63, PostgreSQL 65, SQL Server 63, Oracle 56, Valkey/Redis 20 and DynamoDB 19. The 28 supplements to existing activities are shown attached to their base activity and are not counted as separate activities. On the `Per-action policies` screen (in the unified console, also on `Diagnosis · action catalog`), choose an engine and search by action ID, issue or recommended action, then open an item to check the investigated issue, recommended action, evidence for the decision, constraints, collected metrics and scripts, and the source slide evidence.

The documented support classification is the classification at the time of writing. It is not the result of whether the current tools can run the action, of an actual deployment, of action approval or of operational verification. The catalog screen does not run DB actions.

- Data: `central-console/data/diagnostic_action_catalog.json`
- List: `GET /api/activities`; together with the per-item policies, `GET /api/activity-policies`
- Details: `GET /api/activities/<action ID>`
- If the catalog file is missing or its format is wrong, the screen shows that the list could not be read. It does not turn this into a statement that there are 0 runnable actions.

## Tests

These tests do not call AWS. Run them from the repository root.

```text
python -m pytest -q central-console/tests
(cd central-console/peer-web && npm test)
```
