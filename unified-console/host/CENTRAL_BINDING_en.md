# Connection between Central management and the installation wizard deployment

[한국어](CENTRAL_BINDING_ko.md) | **English**

Central management on the unified console host manages **the configuration deployed by this console's installation wizard**. No separate setup is needed. The host runs `unified-console/run.py` with `--central-bind-installer`, and the content below describes the behavior of this option.

## Workspace

`/var/lib/dbops-unified/central-source` is assembled by `unified-console/central_workspace.py` each time the service starts.

| Content | Source | On a release update |
|---|---|---|
| `deploy.sh`, `custom-metrics/`, `auto-discovery/`, `alerting/`, `exporters/`, `grafana/`, `prometheus/`, `multi-account/`, `network/`, `dashboards/` | The release's `installer/` (the source that the wizard actually deploys) | Only the files that the console has not modified are replaced with the content of the new release |
| `scripts/`, `central-console/`, `ai-agent/` and so on | Release root (Central management tools) | Same |
| `custom-metrics/monitoring-config.yaml` | The installation wizard's file + the `engine_tiers` and `daily` blocks that Central management uses | Same |
| `management.yaml` | Created from the release's `config/management.example.yaml` only when it does not exist | Not changed if it already exists |
| `config.yaml` | A copy of the installation wizard's deployment settings (`applied-config.json` in `modules/installer`, or `config.yaml` if that does not exist). Before the base deployment, it is the defaults of the wizard's first screen | Written again each time the deployment record changes |
| `central-console/config/installation-binding.json` | The connected deployment (project, cluster, Region, account, backend) | Same |
| `.dbops-state/kube-pin.env`, `.dbops-state/daily-reporting-binding.json` | The pinned information (pin) of the connected cluster and a copy of the daily change report record left by the installation wizard | Managed by the host |

- Files that the console saved are not overwritten by an update. If the release also changed the same file, it is recorded in `conflicts` in `.dbops-workspace.json` and in the service log (`Central workspace refreshed`).
- A workspace created by a previous release (a full copy of the release) is not deleted; it is moved to `central-source.pre-installer-<UTC time>`. Changes saved in it are not migrated automatically to the new workspace.
- Before the base deployment, there is no connected deployment. Central management opens, but it does not save the settings that the deployment consumes (collection intervals, collection scripts, monitored targets, and so on) and shows the reason on the screen.

## Operations lookup connection

If you leave the stack parameters `CentralOptionsJson` and `MetricsSourceJson` at their defaults (`[]`, `{}`), the connection is determined automatically.

| Wizard backend | Connection |
|---|---|
| `eks` | The service creates a dedicated kubeconfig (`modules/central-kube/<region>--<cluster>`) with `aws eks update-kubeconfig` and runs the port forward (127.0.0.1:19191) to `db-monitoring/prometheus-server:80` itself. Log: `modules/central-forward.log` |
| `managed` | Connects with the AMP workspace ID in the deployment record. The host role must have permission to query that workspace |

- The deployment record is created after the service starts, so the service checks every 5 seconds. If the connection changes, only the Central management process is restarted (same port). The log of the Central management process is `modules/central.log`.
- If the cluster does not exist yet or cannot be accessed, it runs without operations lookup and retries every 60 seconds. The reason is shown in "View details" in the notice at the top of the Central management screen.
- At the first connection, the context name, API server address, and CA fingerprint of that cluster are pinned in `.dbops-state/kube-pin.env`. After that, if the kubeconfig differs from these values, the pin is not changed and that kubeconfig is not used (reason `kube_pin_conflict`). In this case, operations lookup is disconnected in the inside-EKS Prometheus configuration, and apply to operations does not run in either configuration. This is the case when a cluster is created again with the same name.
- If you write the lookup source (`--enable-live`, `--health-*`, and so on) directly in `CentralOptionsJson`, those values are used as they are. In this case, `MetricsSourceJson` determines the kubeconfig and the port forward (`/var/lib/dbops-unified/kubeconfig`, the `dbops-metrics-forward` service), and because the installation pin is not used, publishing of the daily collector settings does not run.

## What is connected together

When the host determines the lookup connection, it also passes the three items below to Central management. An item that could not be passed is not shown as connected.

| Item | How it is connected |
|---|---|
| Executions · post-action reports | Reads the `modules/action-reports` folder on the host. If you put `--action-report-s3 s3://<bucket>/<prefix>/` in `CentralOptionsJson`, it reads that S3 prefix. The executor must write reports to the same prefix |
| Approval table | Uses `--execution-region` and `--approval-table` in `CentralOptionsJson`, and next the values written in the workspace `management.yaml`. If neither exists, it looks for the AI stack's CloudFormation export `<EnvName>-ApprovalTable`. If the export does not exist, it is not configured. The table name is not guessed |
| Diagnosis settings | Uses `modules/diagnosis.json` placed by the operator. If it does not exist, `modules/diagnosis.generated.json` is created from the workspace's `management.yaml` and the information of the connected deployment. If no diagnosis model is selected, or the account, Region, cluster, or metric source differs from the deployment, it is not created, and the reason is recorded in `modules/diagnosis-status.json` |

The approval table and the diagnosis settings are passed only when operations lookup is connected.

## Apply to operations (collection intervals · collection script placement)

Publishing saved changes to the cluster must be turned on by the operator.

- To turn it on: set `CentralOptionsJson` to `["--enable-live-writes"]`. The lookup connection is still determined automatically. The **Apply approved change to operations** button appears on the change review screen, and a user with admin permission enters a reason and runs it.
- When it is off (default): the change review screen shows the commands that run the same task directly on the host.
  ```bash
  cd /var/lib/dbops-unified/central-source
  export KUBECONFIG=/var/lib/dbops-unified/modules/central-kube/<region>--<cluster>
  NAMESPACE=db-monitoring bash scripts/central-sync.sh publish <engine>
  NAMESPACE=db-monitoring bash scripts/central-sync.sh status <engine>
  ```
- Publishing is per engine. It publishes the whole central ConfigMap of that engine again with the currently saved configuration, then reads the published version and the ConfigMap content and compares them with the saved copy. Applying to the exporters is done by the `custom-metrics-propagate` CronJob in the cluster, so the result is "Published · collection not confirmed".
- If the cluster cannot be reached, it ends without writing anything ("Not run (no cluster changes)") and you can run it again. If it fails during publishing, do not run it again before you check the actual state.
- Changing the seconds-level interval does not change the scrape interval of Prometheus (a deployment setting of the wizard).
- If you run the base deployment or **Apply changes** in the wizard, or **Apply saved settings** on an add-on screen, again, the central ConfigMap is published again with the wizard's default content. After that, run apply to operations again.

## The wizard's deployment settings and the values Central management saves

`config.yaml` is a copy of the wizard's deployment settings, so Central management does not save it. Values in this file, such as the list of DBs registered in "DBs to monitor" in the wizard, are changed in the [Install · deploy] menu and deployed again.

Values changed on the **Monitoring by DB engine**, **Accounts · Regions**, and **Register monitored targets** screens of Central management are saved in separate files in the workspace, not in `config.yaml`.

| Screen | Where it is saved | Tool that publishes to the cluster |
|---|---|---|
| Monitoring by DB engine, Accounts · Regions (auto-discovery engines, excluded identifiers, collection accounts) | `central-console/config/discovery-overrides.json` | `scripts/central-target-sync.py` (updates the existing `db-discovery-config` ConfigMap) |
| Monitoring exclusions in Register monitored targets | `central-console/target-exclusions.yaml` | `scripts/central-scrape-sync.py` |
| Manually registered targets in Register monitored targets | `central-console/manual-targets/` | `scripts/dbops-manual-target.py` |

This publishing is also run from the change review screen when apply to operations is turned on.

When the wizard runs the base deployment or **Apply changes**, the deployment script checks this workspace after the EKS step. It checks the connection record and the kube pin, whether the publishing tools in the workspace are the same as the release, and whether the Central management changes that modified the files above have been completed through saving. If they do not match, it stops before changing the cluster with "Central redeployment pre-verification failed". If the files above exist, the monitoring exclusions and the manually registered targets are applied again when the Prometheus scrape configuration is generated.
