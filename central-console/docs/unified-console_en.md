# Using central management in the unified console

[한국어](unified-console.md) | **English**

The unified console (`unified-console/run.py`) starts the installation (`installer/`), AI incident response (`ai-agent/`) and central management (`central-console/`) servers together and opens them in one screen. When you choose **Central management** in the left menu, the central screen opens in the same login session, and you do not enter a separate user name or password.

## Central management menu

| Menu | Path |
|---|---|
| Management status | `#/central/health` |
| Monitoring by DB engine | `#/central/settings/monitoring` |
| Accounts · Regions | `#/central/settings/scope` |
| Collection intervals | `#/central/settings/schedules` |
| Daily settings · schema collection | `#/central/settings/daily-reporting` |
| SNS notifications | `#/central/settings/sns` |
| Collection scripts | `#/central/settings/assignments` |
| Per-action policies | `#/central/settings/policies` |
| Register monitored targets | `#/central/settings/targets` |
| AI analysis thresholds | `#/central/settings/ai-thresholds` |
| Diagnosis · action catalog | `#/central/catalog` |
| Executions · post-action reports | `#/central/reports` |
| Configuration changes · audit log | `#/central/history` |

What each screen does and which files it saves are in the [central management console README](../README_en.md#screens).

The top of the screen shows the managed target and the current central permission. For a workspace bound to a deployment of the installation wizard it is `Managed target: <cluster> · namespace <namespace>`, before the base deployment it is `Managed target: none yet (before the base deployment)`, and for a workspace without a binding record it is `Managed workspace: <name> · <configuration type>`. If operations reads are not connected, a notice that states the reason is added below it.

Settings are handled in the order `write change draft → review content → approve → save configuration`, and apply to operations is a step separate from saving. The notice at the top of each settings screen shows whether operations read and operations write are currently enabled. The change flow, the warning when the author and the approver are the same, and the apply to operations result statuses follow [Change flow in the README](../README_en.md#change-flow).

You choose Korean or English from the language item in the top menu. The English text of the central screens is in `i18n-en.js`, `i18n-server-en.js` and `i18n-catalog-en.js` under `central-console/peer-web/src/`.

## Managed workspace

The central server reads and writes the configuration files of the one workspace it receives with `--repo`. The unified launcher receives this value as `--central-repo`.

### Console host: bound to the deployment of the installation wizard

The start script of the console host (`unified-console/host/runtime-start.py`) runs with `--central-repo /var/lib/dbops-unified/central-source --central-bind-installer`. With this option, `unified-console/central_workspace.py` assembles the workspace every time the service starts, and central management manages **the one configuration deployed by the installation wizard of this console**.

| Workspace content | Source |
|---|---|
| `scripts/`, `central-console/`, `ai-agent/` and others | Release root. `unified-console/`, `ai-agent/console/web/` and `installer/` are not included (the two files `installer/scripts/cloudwatch-scope.py` and `installer/scripts/lib/dbops_cloudwatch_scope.py` are included) |
| `deploy.sh`, `alerting/`, `auto-discovery/`, `custom-metrics/`, `dashboards/`, `exporters/`, `grafana/`, `multi-account/`, `network/`, `prometheus/` | `installer/` of the release (the source that the wizard actually deploys). These go in instead of the directories of the same name in the root |
| `custom-metrics/monitoring-config.yaml` | The `installer/` file with the `engine_tiers` and `daily` blocks of the root file appended |
| `config.yaml` | Copy of the settings that the wizard deployed. If there are deployment settings that finished verification, those are used; if not, the last generated settings are used. Before the base deployment, it is the initial settings of the wizard |
| `central-console/config/installation-binding.json` | Binding record (project, Region, account, cluster, metrics backend, AMP workspace ID). Before the base deployment it has `bound: false` |
| `management.yaml` | `config/management.example.yaml` is copied only when the file does not exist |

- Files that the console saved are not overwritten when the release is upgraded. If the release also changed the same file, it is recorded as `conflicts` in `.dbops-workspace.json` of the workspace.
- If an existing directory that was not assembled this way is in that location, it is not deleted but moved to `<name>.pre-installer-<UTC time>`.
- `--central-repo` must be outside the release directory.
- `config.yaml` is a copy, so central management does not save it. You change those values in the `[Install · deploy]` menu and deploy again. The auto-discovery engines, excluded identifiers and collection accounts are saved as an overlay in `central-console/config/discovery-overrides.json`.
- Before the base deployment, the `Monitoring by DB engine`, `Accounts · Regions`, `Collection intervals`, `Collection scripts` and `Register monitored targets` screens only show the release defaults and do not accept saves.

### Other runs: specify the workspace yourself

When run without `--central-bind-installer`, the default of `--central-repo` is the repository root, and because the root has no `config.yaml` it is read as the Workshop configuration. In this case central management is not bound to a deployment made by the installation wizard. To specify a different workspace, the conditions below must be met.

- `custom-metrics/monitoring-config.yaml` and `scripts/lib/` (in particular `scripts/lib/dbops_manual`) must exist. If not, the launcher refuses to start. If you specify only `installer/`, it is refused because `scripts/lib/dbops_manual` is missing.
- The state folder of the central server is `central/` under the `--state-dir` of the unified launcher. If you reuse a state folder that is linked to a different repository, the central server refuses to start.
- You state the EKS cluster, Region, and AMP or Prometheus to read explicitly with the options in [Specifying the read source yourself](#specifying-the-read-source-yourself) below.

## Connecting operations reads

Central server options are given with `--central-options <file>` (a JSON array) of the unified launcher. On the console host, the stack parameter `CentralOptionsJson` becomes this file. The accepted options are `--enable-live`, `--enable-live-writes`, `--metrics-origin`, `--health-region`, `--health-workspace-id`, `--health-cluster-name`, `--health-prometheus-namespace`, `--health-prometheus-service`, `--health-prometheus-port`, `--health-prometheus-local-port`, `--health-prometheus-single-cluster`, `--diagnosis-config`, `--execution-region`, `--approval-table`, `--journal-log-group`, `--action-report-dir`, `--action-report-s3` and `--require-independent-approval`, and any other option is refused.

### Automatic connection that follows the deployment of the installation wizard

When run with `--central-bind-installer` and the options do not contain a read source (`--enable-live`, `--metrics-origin`, `--health-*`, `--diagnosis-config`), the launcher looks at the binding record and determines the read source.

| Metrics backend of the wizard | Connection |
|---|---|
| `eks` | A dedicated kubeconfig (`<state folder>/central-kube/<Region>--<cluster>`) is created with `aws eks update-kubeconfig`, and the launcher itself keeps a port forward (`127.0.0.1:19191`) to `prometheus-server:80` in the `db-monitoring` namespace. It reads in single-cluster mode (`--health-prometheus-single-cluster`). If the forward that the stack manages (`MetricsSourceJson`) points to the same cluster, namespace and Service, that port is used as it is |
| `managed` | Connects with the AMP workspace ID in the deployment record (`--health-workspace-id`). The host role must have permission to query that workspace |

- The launcher checks every 5 seconds whether the installation record changed. If the connection is different, it restarts only the central server on the same port.
- Before the base deployment, operations reads are not connected. With the `eks` backend, if the cluster connection settings cannot be created, it runs without operations reads and retries every 60 seconds. With the `managed` backend, reads are connected, but apply to operations is possible only after the connection settings are created. The reason is shown at the top of the central screen.
- If the central server cannot start with the automatic connection options, it is started without operations reads and a notice tells you to check `central.log`.
- If you write a read source in the options yourself, that value is used as it is and no automatic connection is made.

### What is connected along with it

`unified-console/runtime_wiring.py` determines the items below. For an item that cannot be connected, no option is added and the reason is left on the screen.

- **Post-action reports**: `action-reports/` in the state folder is passed as `--action-report-dir`. If you write `"--action-report-s3", "s3://bucket/prefix/"` in the options, reports are read from that S3 prefix. The reports appear only when `AIOPS_ACTION_REPORT_S3` of the action executor has the same value.
- **Execution approval table**: the name is not guessed. It is looked up in this order: `--execution-region` and `--approval-table` in the options, `automatic_analysis` in `management.yaml` of the workspace (only in a `--central-bind-installer` run), and the CloudFormation export `<EnvName>-ApprovalTable` of the AI stack. If none is found, it is shown as not configured. If you write only `--approval-table` or `--journal-log-group` and leave out `--execution-region`, the launcher does not start.
- **Manual diagnosis**: if `diagnosis.json` exists in the state folder, it is passed as `--diagnosis-config` only when it passes the diagnosis contract validation and points to the same source as operations reads. In a `--central-bind-installer` run without this file, `diagnosis.generated.json` is created from `management.yaml` of the workspace (model and targets) and the binding record. If the model or the targets are missing, or the account, Region, cluster or metrics backend differs from the binding record, it is not created and manual diagnosis is left not configured.
- **AI analysis thresholds trigger**: `ai-agent/trigger/hostd.py` is run with `ai-agent/config` of the workspace, and its status file is passed to the central server as `--ai-trigger-status-file`. You turn it off with `--skip-trigger`.

## Apply to operations

Publishing saved changes to the cluster must be turned on by the operator.

- **Turn on**: put `"--enable-live-writes"` in the options (on the console host, set `CentralOptionsJson` to `["--enable-live-writes"]`). The read connection is still determined automatically. The `Apply approved change to operations` button appears on the change review screen.
- **When it is off (default)**: the change review screen shows `Commands that run the same job directly on the host`. For a change to collection intervals or collection scripts, they are as follows.

```bash
cd <central management workspace>
export KUBECONFIG=<state folder>/central-kube/<Region>--<cluster>
NAMESPACE=db-monitoring bash scripts/central-sync.sh publish <engine>
NAMESPACE=db-monitoring bash scripts/central-sync.sh status <engine>
```

- Publishing works per engine. `scripts/central-sync.sh publish` rebuilds the central ConfigMaps of that engine from the currently saved configuration, and the console compares the published version and the ConfigMap content with the saved copy. The `custom-metrics-propagate` CronJob in the cluster applies them to the Exporters later, so the result is `Published · collection not confirmed`.
- If the central ConfigMaps in the cluster cannot be read, it ends without writing anything (`Not run`) and can be run again. If it fails during publishing, it is not run again until the actual state is checked.
- Even if the response to the apply to operations request is cut off, the screen reads the change record again every 5 seconds for up to 10 minutes and shows the result. The job on the host continues even if you leave the screen, and the result is recorded in `Configuration changes · audit log`.
- If you run the base deployment or Apply saved settings again in the installation wizard, the central ConfigMaps are republished with the default content of the wizard. After that, run apply to operations again.
- The auto-discovery publish runs only when the kubeconfig at approval time (context name, API server address, CA hash) is the same as the values just before execution. The launcher pins the kubeconfig of the installation binding in `.dbops-state/kube-pin.env` of the workspace, and the daily collector publish runs only when it passes validation against this pinned value. A console run without `--central-bind-installer` refuses the daily collector publish (`kube_pin_rejected`).

The commands that run for each screen and the publish targets are in [What apply to operations does in the README](../README_en.md#what-apply-to-operations-does).

## Specifying the read source yourself

This is needed only when you read the Prometheus of a cluster that the wizard did not deploy, or when you run without `--central-bind-installer`.

An EKS `*.svc.cluster.local` address cannot be used directly from the console host. Confirm the cluster and the Service to read, then keep a local port forward to that Service. `--health-prometheus-local-port` of the central server uses **only `127.0.0.1` on the same host** and does not accept arbitrary URLs, external proxies or redirects.

1. Register only the EKS cluster to read in a dedicated kubeconfig. Do not change the default Kubernetes context of other work.
2. Check the name and port with `kubectl --kubeconfig <dedicated file> --context <target context> -n <monitoring namespace> get service <Prometheus service>`. This query and the port forward need access permission on that EKS cluster.
3. In the same context, run `kubectl --kubeconfig <dedicated file> --context <target context> -n <monitoring namespace> port-forward --address 127.0.0.1 service/<Prometheus service> 19090:<service port>` and keep it running. On the console host, if you write the cluster, namespace, Service and port in the stack parameter `MetricsSourceJson`, the `dbops-metrics-forward` service keeps this forward.
4. Put the values below in the options file (a JSON array). Replace the cluster, namespace and service with the values you confirmed in step 2.

```json
[
  "--enable-live",
  "--health-region", "ap-northeast-2",
  "--health-cluster-name", "my-monitoring-eks",
  "--health-prometheus-namespace", "db-monitoring",
  "--health-prometheus-service", "prometheus-server",
  "--health-prometheus-port", "80",
  "--health-prometheus-local-port", "19090"
]
```

5. In **Central management → Management status**, check `Cluster · Region`, `Monitoring source` (`namespace / service:port`) and the `Source collection time` of each item. If the port forward is cut off or the query fails, the item is shown as not verified. Being connected is not, by itself, treated as proof that every collection item exists or is healthy.

The local port accepts only `1024~65535`. If you give only the service, port and local port without the namespace, or give them together with an AMP workspace, the server refuses to start. This setting connects only the Prometheus read and does not turn on `--enable-live-writes`.

The default fixed queries read only series whose `cluster="<configured cluster name>"` label matches exactly. Metrics without that label stay not verified. Check the labels and the collection settings of the actual Prometheus first, and do not widen the scope to other clusters to fill in the display. With AMP, you specify `--health-workspace-id` in the same Region instead of the local port option, and queries are signed with SigV4.

If the raw metrics of a **Prometheus dedicated to a single cluster** have no `cluster` label, you can add `"--health-prometheus-single-cluster"` to the array. First check the EKS context and the service of the port forward, and the federation, remote-read and remote-write receiver configuration in `/api/v1/status/config` of Prometheus, to confirm that it is not a store that combines several clusters. Do not use it with a multi-cluster store.

This mode requires the namespace and the local port together and reads only series with `cluster=""`. It does not mix in series of other clusters that have a name, and it does not add a cluster label to the raw metrics. The `Register monitored targets` list shows **Cluster evidence: dedicated Prometheus connection**, and no monitoring exclusion change is created from an observation without a cluster label.

If the status query and the manual diagnosis settings point to different stores, the central server does not start and reports `health_backend_mismatch`.

## Roles

The Cognito groups that the unified console server verified are mapped to the central roles below. If a user is in several groups, the first match in the order admin, approver, editor is used, and a user in none of the groups is `viewer`. In a local run (access with a one-time token, without Cognito) the role is `admin`.

| Cognito group | Central role | Allowed actions |
|---|---|---|
| None | `viewer` | View the configuration, catalog, status and records |
| `dbops-central-editor` | `editor` | View, write change drafts, load the operations collection status, run diagnosis |
| `dbops-central-approver` | `approver` | View, approve change drafts and execution requests, load the operations collection status, run diagnosis |
| `dbops-central-admin` | `admin` | All of the above, plus save configuration and apply to operations |

The AI action approval group (`dbops-approver`) and the installation group (`dbops-installers`) are separate from the central roles. Sending a changed role from the browser has no effect. Every API checks the role again on the server, and the audit log records the verified user identifier.

## Server connection

The unified console server (`ai-agent/console/server.py`) validates the login session and the Host and Origin, then forwards `/api/central/*` requests to `/api/*` of the loopback central server (`ai-agent/console/module_gateway.py`). The central server is not opened on an external interface.

The unified mode of the central server is turned on with the options below. The unified launcher runs this command for you with an arbitrary loopback port and a secret file created at run time.

```sh
python central-console/console.py serve \
  --repo "$PWD" \
  --state-dir /private/path/central-state \
  --host 127.0.0.1 \
  --port 8765 \
  --federation-secret-file /private/path/central-federation-secret
```

The secret file must be owned by the user that runs the server, have mode `0600`, and hold an ASCII value of 32–512 characters without whitespace. Symbolic links and group or world read permission are not accepted. The unified console server and the central server read the value of the same file. Do not put this value in a browser, a log or Git. Unified mode does not require `init-user` or a local administrator password, and `--host` must be a loopback IP.

Headers that the unified console server sets anew on every request:

| Header | Value |
|---|---|
| `X-DBOps-Federation-Secret` | Value of the secret file |
| `X-DBOps-User` | Verified user identifier. 1–200 printable ASCII characters; the Cognito `sub` is used (`local-operator` in a local run) |
| `X-DBOps-Role` | One of the four central roles above |
| `X-DBOps-Session` | URL-safe identifier of 32–128 characters that differs for each login session (SHA-256 of the session value) |
| `X-DBOps-Verified-Email` | Optional. It is set only when the email is verified by Cognito (`email_verified`). It is used to confirm the user's own email in an SNS subscription request |

These headers are not taken from the browser; the server creates them again. The central server rejects missing or duplicate required headers, a different secret value, and clients that are not loopback. The `Host`, `Origin` and cookies of the browser are not passed on as they are either, and the Host and Origin of the central request are replaced with the loopback address.

`GET /api/central/session` returns `{user: {name, role}, csrf_token, authentication: "unified", live_enabled}`. The central screen sends this CSRF value as `X-CSRF-Token` in later change requests, and the unified console server forwards the value that the browser sent as it is. The server does not fill in the CSRF value itself to skip the check. When the login session, user or role changes, the previous CSRF value can no longer be used.

In unified mode, the central `/api/login` and `/api/logout` are refused. Login and logout happen only on the unified screen. A standalone console started without `--federation-secret-file` works with a local password, session and CSRF.

## Screen connection

The unified screen (`ai-agent/console/web`) puts `central-console/peer-web/src` in its bundle and renders `UnifiedCentral` directly. It calls `configureTransport({api, stream, prefix: "/api/central"})` once at startup. It does not use an iframe or a second login screen. The former standalone screen (`central-console/web`) is not served in the unified console or in a standalone run.

- `UnifiedCentral` props: `route`, `session`.
- Menu: `CENTRAL_NAV_ITEMS` export.
- Paths: `#/central/settings/<section>`, `#/central/health`, `#/central/catalog`, `#/central/reports`, `#/central/history`.
- The central screen shows buttons only according to the central role received from `/api/central/session`. AI approval permission is not treated as central administrator permission.
- Before menu navigation and logout, it sends a cancelable `console-before-navigation` event to check for unsaved input.
- Central CSS is limited to inside `.unified-central`.

## Local verification

These tests do not call AWS. Run them from the repository root.

```sh
python -m pytest central-console/tests/test_federation_http.py \
  central-console/tests/test_peer_settings_http.py -q
(cd central-console/peer-web && npm test)
python -m pytest central-console/tests/test_prometheus_local_connection.py \
  central-console/tests/test_console_startup.py -q
python -m pytest unified-console/tests/test_central_workspace.py -q
```

Over loopback HTTP, they check authentication headers, CSRF and Origin rejection, permissions per role, write change draft → approve → save, re-reading of the source files and the per-user audit log. Workspace assembly and the automatic connection decision are checked by `unified-console/tests/`.
