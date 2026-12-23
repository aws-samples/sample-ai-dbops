# Central management console + manual AI diagnosis — deployment guide

[한국어](README_ko.md) | **English**

This document is the procedure for deploying the central management console (`central-console/`) separately as a container in an existing EKS cluster. `scripts/deploy-management.sh` uses `image/` (image), `manifests/console.yaml` (manifest) and `config/management.example.yaml` (example settings). The unified console host does not use this path and starts the central server directly on the host ([Using central management in the unified console](../central-console/docs/unified-console_en.md)).

It does not create a Namespace, EKS, AMP or RDS, and it does not create a public endpoint (Ingress/LoadBalancer/NodePort). It creates an ECR repository, an IRSA role and a StorageClass only when the explicit flag is given.

> This tool does not guess or generate values that it does not know. If settings are missing or wrong, it stops **before it calls AWS**
> with exit 20 (not ready) or exit 30 (invalid configuration). That state is not 'complete'.

---

## 1. Components

| Path | Role |
|---|---|
| `scripts/deploy-management.sh` | Wrapper. It converts the `MANAGEMENT_*` environment variables to arguments and runs the deployment tool. The commands are `plan` (default), `apply`, `status`, `render`, `build-image` and `diagnose-now` |
| `scripts/lib/dbops_management/` | Deployment tool. Settings validation (`config.py`), the source bundle to put in the image (`bundle.py`), preflight checks (`preflight.py`), manifest rendering (`render.py`), IRSA role and StorageClass creation (`provision.py`), status evaluation (`status.py`) |
| `config/management.example.yaml`, `config/management.bootstrap-example.yaml` | Example settings (general, new installation) |
| `image/` | `Dockerfile`, `entrypoint.sh`, `bootstrap.py`, `requirements.txt` |
| `manifests/console.yaml` | ServiceAccount, PVC `dbops-console-state`, Service `dbops-console` (ClusterIP), Deployment `dbops-console` (replicas 1, Recreate), ConfigMap `dbops-console-config` |
| `scripts/lib/management-default.sh` | Hook functions that an upstream deployment script loads and calls |

### Source tree and edition

`edition` is the kind of source tree to put in the image. The console decides between the Production and Workshop configurations by whether `config.yaml` exists, so the bundle is checked by the same criterion.

- `workshop`: the source tree must not have `config.yaml`. If it does, the result is `bundle_variant_conflict` (exit 30).
- `production`: the source tree must have `config.yaml` and `deploy.sh`. If not, the result is `bundle_incomplete` (exit 30).

The root of this repository has no `config.yaml` and no `deploy.sh`, so with the root as the source only `edition: workshop` passes. To use a different tree, specify it with `MANAGEMENT_SOURCE=<source root>`. If it is not specified, the repository root is used, and if a sibling directory of the repository, `<edition name>/` (for example `../workshop`), has `central-console/`, that one is used first.

It also stops with `bundle_incomplete` if required files that the console reads (`central-console/dbops_console/platform_health.py`, the diagnosis and action catalog data and so on) are not in the source tree. This is an intended block and is not 'complete'.

### Upstream deployment hooks

`scripts/lib/management-default.sh` provides two functions that an upstream deployment script uses after it loads the file with `source`. This repository has no deployment script that calls these hooks, so you run the wrapper directly.

- `dbops_management_preflight`: runs an offline plan (`MANAGEMENT_OFFLINE=true MANAGEMENT_EXPECT_PENDING=true … plan`).
- `dbops_management_apply`: runs `status` after `apply`.

The hooks use `${SCRIPT_DIR}/management.yaml` as the default settings path. The repository has only example files, so before you copy and fill one in, the hooks stop as shown below.

```
ERROR: 관리 UI/AI 배포 설정 없음: <repo>/management.yaml   → 20 (not ready; the message means "management UI/AI deployment settings not found")
```

The hooks return 60 if `ENABLE_MANAGEMENT_CONSOLE` is not `true`. When you run the wrapper directly, `ENABLE_MANAGEMENT_CONSOLE=false` gives exit 10 (skipped), and a missing `MANAGEMENT_CONFIG` or a missing file gives exit 30.

---

## 2. Values you must fill in yourself (no guessing, no automatic generation)

Run `cp config/management.example.yaml management.yaml` in the repository root, then fill in the values below. `management.yaml` holds account and target identifiers, so do not commit it to Git. Do not put secrets in this file.

`model_id: ""` and `db_instance: ""` in the example file are **intentional placeholders**. If you use them as they are, settings validation stops with exit 30.

| Key | Format/example | Where to check | Notes |
|---|---|---|---|
| `edition` | `workshop` \| `production` | Source tree to put in the image | [Source tree and edition](#source-tree-and-edition) above |
| `account_id` | 12-digit number `"111122223333"` | `aws sts get-caller-identity` | The preflight check fails if it differs from the account of the current credentials |
| `region` | `ap-northeast-2` | Target Region | |
| `namespace` | workshop=`observability`, production=`db-monitoring` | `kubectl get ns` | Other values need `allow_foreign_namespace: true`. The namespace is not created |
| `metrics_backend` | `managed` (default) \| `eks` | Metrics store | [Section 6](#6-metrics-backend-selection-and-comparison-with-the-upstream-deployment) |
| `eks_cluster_name` | `dbops-workshop` | `aws eks list-clusters` | |
| `amp_workspace_id` | `ws-<uuid>` | `aws amp list-workspaces` | Required with `managed`. With `eks`, writing the key causes a failure |
| `prometheus_namespace` | `db-monitoring` | `kubectl get svc -A` | Required with `eks`. `prometheus_service` (default `prometheus-server`) and `prometheus_port` (default 80) are optional. With `managed`, writing them causes a failure |
| `service_account` | `dbops-console` | Created if missing; if it exists, the ownership labels are checked | |
| `role_arn` | `arn:aws:iam::111122223333:role/dbops-console-irsa` | Created in advance, or `--create-iam` | Must be in the same account as `account_id` |
| `storage_class` | `gp3` | `kubectl get sc` | If missing, `--create-storageclass` |
| `state_storage` | `5Gi` | — | |
| `ecr_repository` or `image` | `dbops-console` / `<repo>@sha256:<64hex>` | One of the two is required | `image` accepts only a digest reference (tags are not allowed) |
| `ownership_tags` | `dbops.aws/component`, `dbops.aws/environment` | Used to decide the ownership of existing resources | |
| `manual_ai.enabled`, `manual_ai.model_id` | Bedrock model ID or inference profile ARN | `aws bedrock list-foundation-models` | To turn it off: `enabled: false` + `disabled_reason` + `--allow-no-model`. The result is exit 60 |
| `diagnosis.targets[]` | `id` / `engine` / `labels.db_instance` | The **actual label values** of the metrics | At least 1 is required when `manual_ai.enabled: true` |

A required value that is empty or has the wrong format always gives exit 30.

### diagnosis.targets rules (enforced by the diagnosis backend `DiagnosisConfig`)

- The allowed keys of a `target` are only four: the required `id`, `engine` and `labels`, and the optional `cloudwatch_db_instance_identifier`. Any other key is rejected. `id` is a required value without duplicates (the screen and the CLI point to a target by id).
- Engines: `mysql | postgresql | redis | sqlserver | oracle | dynamodb`
- The DB axis label is **`db_instance`**. `db_identifier` is not a metric label, so it is rejected.
- Only DynamoDB targets use `table_name`, and it is rejected for other engines.
- Allowed labels: `account_id, region, namespace, job, instance, db_instance, db_engine, table_name`
  (replica axes such as `pod/node/container` are rejected because they bring back duplicate aggregation)
- `label_allowlist`: **leave it empty**. It is generated automatically from targets.
- The installer records the defaults **explicitly**: `schema_version: 1`, `freshness_seconds: 120`, `verify_account: true`.
- `account_id`, `region`, `amp_workspace_id` and `model_id` are injected from the settings above. Writing a different value in the `diagnosis` block is rejected.
- Whether a label value actually *exists* is a matter for the metric query. This tool checks only the format, so if a value differs from the actual one, the installation succeeds but the screen cannot find the metrics.
- The installer validates the rendered diagnosis settings with the actual `DiagnosisConfig`. If the backend rejects them, plan stops with `diagnosis_backend_rejected` (exit 30). This block prevents a state where only the pod is up and the console cannot start.

### Fleet comparison (optional) — CloudWatch RDS mapping and population

For `fleet` scope diagnosis (comparing the same metric across several DBs), **the operator must state** two things explicitly. The installer does not create or infer the values.

```yaml
diagnosis:
  targets:
    - id: mysql-prod-1
      engine: mysql
      labels:
        db_instance: <AMP label value>              # AMP metric axis
      cloudwatch_db_instance_identifier: <RDS identifier>   # CloudWatch AWS/RDS dimension (optional)
  fleet:
    inventory:                                    # declares the comparison population (optional)
      - {id: mysql-prod-1, engine: mysql}
      - {id: pg-prod-2, engine: postgresql}
```

- **The AMP label `db_instance` and the RDS `DBInstanceIdentifier` are not assumed to be the same.** A target without a written mapping is not passed on, and the backend excludes it with `identifier_unmapped`.
- Identifier format: starts with a letter; letters, digits and hyphens; no consecutive or trailing hyphens; 1–63 characters (`diagnosis_target_cloudwatch_identifier`). It cannot be used on an `engine: dynamodb` target (`diagnosis_target_cloudwatch_engine`).
- `fleet.inventory` is validated and then **passed on as it is** (each item has only the two keys `id` and `engine`). If it is not declared, the installer does not build a population from targets instead.
- For the optional knobs `fleet_max_targets` / `fleet_max_queries` / `fleet_rate_weight` / `fleet_max_evidence_chars` / `fleet_deadline_seconds`, only the values you write are passed on (integers greater than 0; the diagnosis backend holds the defaults).
- Permissions: `cloudwatch:GetMetricData` is added **only when at least 1 target states** `cloudwatch_db_instance_identifier` (section 4). Declaring `fleet.inventory` alone does not widen the permissions.

### Execution history and approval (optional, `automatic_analysis`)

Only when `console_execution_region` (or `aws_region` if it is absent) and `aiops_approval_table` are **both** present does the console start with `--execution-region`/`--approval-table` and load the requests in the approval table.

- The approval table name has no default, because an empty response from the wrong table is misread as 'no approval requests'.
- Default journal log group: `/aiops/action-executions` (`DEFAULT_LOG_GROUP` in `ai-agent/tools/execution_journal.py`)
- If the block is empty, the approval records are shown as not connected yet (`unavailable`). This does not mean 0 records.
- If only one of them is set, settings validation stops (exit 30).

The allowed keys are the 13 below, and any other key is rejected (`automatic_analysis_unknown_keys`).

| Key | Use by the installer | Format |
|---|---|---|
| `console_execution_region` / `aws_region` | Used: execution history Region | Region format |
| `aiops_approval_table` | Used: approval table | DynamoDB naming rule (3–255 characters) |
| `aiops_execution_journal_log_group` | Used: journal log group | Starts with `/` (default `/aiops/action-executions`) |
| `harness_id` | Not used: kept only | The **full AgentCore Runtime ARN** |
| `trigger_remote_readonly_ack` | Not used: kept only | The **full AgentCore Runtime ARN** (rejected if empty) |
| `trigger_image` / `trigger_role_arn` / `amp_endpoint` / `report_topic_arn` / `trigger_cluster_name` / `trigger_namespace` / `trigger_config_dir` | Not used: kept only | String |

- For `trigger_remote_readonly_ack`, write the full ARN of the target Runtime, not `true/false`. `ai-agent/setup/deploy-trigger.sh` compares the environment variable of the same name (`TRIGGER_REMOTE_READONLY_ACK`) with `HARNESS_ID` character for character. If you also write `harness_id`, the two values must be the same (`readonly_ack_mismatch`), and the installer does not create and insert the value for you.

### Connecting the Management status screen (EKS/Prometheus)

For the Management status screen, the already validated `region`, `eks_cluster_name` and metrics source are passed as manifest env, without separate settings keys.

| env | Source (management.yaml) |
|---|---|
| `DBOPS_HEALTH_REGION` | `region` |
| `DBOPS_HEALTH_CLUSTER_NAME` | `eks_cluster_name` |
| `DBOPS_HEALTH_WORKSPACE_ID` | `amp_workspace_id` (only with `managed`) |
| `DBOPS_HEALTH_PROMETHEUS_NAMESPACE` / `_SERVICE` / `_PORT` | `prometheus_namespace` / `prometheus_service` / `prometheus_port` (only with `eks`) |

- The console starts with `--health-*` and `--enable-live` **only when all of** the Region, the cluster name and one source are present.
- **Partial settings are rejected.** If any one is empty, startup stops and reports which value is empty.
- If **all three are empty**, the console starts normally and the screen shows the status as `unavailable`. A placeholder such as `eks_cluster_name: DEFERRED` is passed down as an empty string in this env.
- The status query uses fixed read queries, and with `managed` it uses the AMP query permission (`AmpQueryOnly`) in section 4 below.

---

## 3. Run order

```bash
# 0) Copy the settings and fill them in
cp config/management.example.yaml management.yaml

# 1) Offline validation (0 calls to AWS/kubectl/docker) — checks only the settings, bundle, rendering and backend contract
MANAGEMENT_CONFIG=<repo>/management.yaml MANAGEMENT_OFFLINE=true \
  bash scripts/deploy-management.sh plan

# 2) Cloud preflight check (read-only) — checks the account/cluster/namespace/StorageClass/AMP/IRSA/ownership/model
MANAGEMENT_CONFIG=<repo>/management.yaml bash scripts/deploy-management.sh plan

# 3) Apply (changes happen only here. You enter the initial administrator password at the prompt, 14–256 characters)
MANAGEMENT_CONFIG=<repo>/management.yaml bash scripts/deploy-management.sh apply

# 4) Status check — reports rollout success and 'manual AI configured' separately
MANAGEMENT_CONFIG=<repo>/management.yaml bash scripts/deploy-management.sh status

# 5) Access (no public endpoint)
kubectl -n <namespace> port-forward svc/dbops-console 8765:8765
#   → https://127.0.0.1:8765  (self-signed certificate; the fingerprint is printed in the apply log)
```

When you connect, you are taken to the `/peer/` screen, and you log in with the user name `admin` and the password you entered during apply. For the screens and roles, see the [central management console README](../central-console/README_en.md).

`apply` prints the full plan and then waits for you to enter `yes` (skipped with `MANAGEMENT_ASSUME_YES=true`). The TLS Secret (`dbops-console-tls`) and the administrator Secret (`dbops-console-admin`) are created only when they do not exist. If the administrator account is already in the PVC, deleting the Secret does not change the password, and this tool does not provide password change or reset.

Other commands:

- `render`: writes the rendered manifest and the image build context to `MANAGEMENT_OUT_DIR`.
- `build-image`: builds and pushes the image and prints the digest reference.
- `diagnose-now --target <id> --question "<question>"`: runs one diagnosis with the same diagnosis backend, without the console.

Exit codes: `0` complete / `10` gate off / `20` preflight failed or not ready / `30` invalid configuration / `40` stopped by the operator /
`50` external command failed / `60` deployed but manual AI diagnosis not configured.
**Do not count 20/30/60 as complete.** `0` from `status` means that the resources, image and diagnosis settings are deployed as intended. Check through the port forward yourself that screen login and AI diagnosis actually work.

### New installation (when the cluster, AMP, role or image does not exist yet)

If you set `bootstrap: true` and write `DEFERRED` for the keys concerned, you can proceed **up to plan (offline)** (`config/management.bootstrap-example.yaml`).
`apply` runs only when it receives the actual values through the `MANAGEMENT_EKS_CLUSTER_NAME` / `MANAGEMENT_AMP_WORKSPACE_ID` / `MANAGEMENT_ROLE_ARN` / `MANAGEMENT_IMAGE` environment variables (as deployment tool arguments, `--eks-cluster-name` / `--amp-workspace-id` / `--role-arn` / `--image`), and it validates them at that point.
In a plan where `DEFERRED` remains, the diagnosis backend contract check stays `SKIP`.

Image build paths:

- If you will **build the image yourself**, write `image: ""` + `ecr_repository: <repository name>`. If needed, `MANAGEMENT_CREATE_ECR=true` creates the repository only when it does not exist.
- A plan given `MANAGEMENT_BUILD_IMAGE=true` does not count the image as `pending` and reports that the image will be built and pushed during apply. Without it, the result is `pending: ["image"]` and exit 20.
- The `build-image` command does not stop in settings validation because of `DEFERRED` for the cluster, AMP or role. Before it builds the image, it runs the same preflight checks as plan.
- `role_arn: DEFERRED` + `MANAGEMENT_CREATE_IAM=true` is blocked. The operator must specify the ARN of the role to create (`MANAGEMENT_ROLE_ARN=arn:aws:iam::111122223333:role/<name>`). The tool does not guess a name and create the role.
- When `MANAGEMENT_CREATE_IAM=true` / `MANAGEMENT_CREATE_STORAGECLASS=true` is given, only a response that the role or StorageClass **does not exist** is lowered to `생성 예정` (to be created), and the run continues to the creation step of apply. Without the flag, `없음` (absent) is `FAIL` (exit 20), and **permission denied, timeout and format errors are FAIL even with the flag**. To create a StorageClass, the EBS CSI driver must be installed.

### Distinguishing an expected not-ready state from success

On the first run of a new installation, plan ends with 20 because of `DEFERRED` or an image that is not built yet. To receive `0` for this state only, use the **plan-only** flag.

```bash
MANAGEMENT_CONFIG=<repo>/management.yaml MANAGEMENT_OFFLINE=true \
  MANAGEMENT_EXPECT_PENDING=true MANAGEMENT_JSON=true \
  bash scripts/deploy-management.sh plan
```

- The output contains both `pending: [...]` and `ready_for_apply: false` (the same keys in JSON), and the wrapper prints `RESULT: 미준비 항목만 남음 … '완료' 가 아닙니다` (only not-ready items remain … this is not 'complete').
- Preflight failure (20), invalid configuration (30) and manual AI not configured (60) **do not become 0** even with this flag.
- If it is given to a command other than `plan`, it is rejected (exit 30).

---

## 4. Runtime permissions (least privilege)

This is the inline policy (`dbops-console-minimal`) of the IRSA role created with `MANAGEMENT_CREATE_IAM=true`.

| Condition | Permissions | Scope |
|---|---|---|
| `metrics_backend: managed` | `aps:QueryMetrics/GetLabels/GetSeries/GetMetricMetadata` | ARN of that AMP workspace |
| Always | `sts:GetCallerIdentity` | — |
| `manual_ai.enabled: true` | `bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream` | ARN of the specified model or inference profile |
| A DynamoDB target exists | `cloudwatch:GetMetricData/ListMetrics` | (CloudWatch metrics cannot be limited by resource) |
| A target that states `cloudwatch_db_instance_identifier` exists | `cloudwatch:GetMetricData` only | (same) |
| Execution history configured | `logs:FilterLogEvents` | ARN of that journal log group |
| Execution history configured | `dynamodb:GetItem/Scan` + `UpdateItem` | ARN of that approval table (to record approval or rejection) |

DB write, Secrets read and Kubernetes administration permissions are not included. The policy of an existing role is updated only when `MANAGEMENT_CREATE_IAM=true` is given, and without it the content of the policies attached to that role is not checked.

---

## 5. Container startup order

1. Check that `/tls/tls.crt` and `/tls/tls.key` can be read (fails if they are missing)
2. `bootstrap.py sync-repo` — hash-based sync of the source copy in the image to the state volume `/state/repo` (a file edited directly on the state volume is not overwritten, and the step fails)
3. `bootstrap.py sync-config` — `diagnosis.json` of the ConfigMap → **`/state/diagnosis.json`** (if it conflicts with content edited directly, it is not overwritten, and the step fails)
4. `bootstrap.py init-admin` — `console.py init-user`, only when there is no administrator account
5. `bootstrap.py serve` — assembles the serve arguments value by value and runs `exec`
   - Manual AI on: `--diagnosis-config /state/diagnosis.json` + `--enable-live`
   - Execution history configured: `--execution-region`, `--approval-table`, `--journal-log-group` + `--enable-live`
   - Management status values configured: `--health-*` + `--enable-live`
   - `DBOPS_REQUIRE_INDEPENDENT_APPROVAL=true`: `--require-independent-approval` (the manifest does not have this variable, so the default is `false`)
   - When `DBOPS_PEER_INCIDENTS=true` and `--enable-live` is added: `--peer-incidents`
   - When `DBOPS_LIVE_WRITES=true` and `--peer-incidents` is added: `--enable-live-writes`

`manifests/console.yaml` sets `DBOPS_PEER_INCIDENTS` and `DBOPS_LIVE_WRITES` to `"true"`. A configuration applied with the deployment tool has all the Management status values filled in, so a console started from this manifest starts with `--enable-live --peer-incidents --enable-live-writes`. When `--enable-live-writes` is on, the server accepts apply to operations requests for configuration changes, approval and rejection of execution requests (recorded in the approval table), and the start, questions and approvals of incident investigations. If the two values are not `"true"`, the corresponding arguments are not added (`image/bootstrap.py`).

- The policy in section 4 does not have the CloudFormation, Step Functions, Lambda, S3, RDS and ElastiCache permissions that the incident investigation backend (`ai-agent/console/server.py`) uses. If the investigation backend cannot be initialized, investigation requests are answered with 503.
- The image does not contain `kubectl` (`image/Dockerfile`).
- The container runs as non-root (10001), and the only writable paths are `/state` and `/tmp`. The service is ClusterIP and the probes are TCP.

---

## 6. Metrics backend selection and comparison with the upstream deployment

`metrics_backend` in `management.yaml` is the choice that the Management status screen and manual diagnosis **both** follow.

| Value | Query target | Required keys |
|---|---|---|
| `managed` (default) | Amazon Managed Service for Prometheus | `amp_workspace_id` |
| `eks` | In-cluster Prometheus | `prometheus_namespace` (+ optional `prometheus_service`/`prometheus_port`) |

If the upstream deployment has already chosen a backend, pass that choice and the identifiers as **comparison-only** values. The wrapper environment variables are `MANAGEMENT_METRICS_BACKEND`, `MANAGEMENT_EXPECT_EKS_CLUSTER_NAME`, `MANAGEMENT_EXPECT_PROMETHEUS_NAMESPACE`, `MANAGEMENT_EXPECT_AMP_WORKSPACE_ID`, `MANAGEMENT_EXPECT_ACCOUNT_ID`, `MANAGEMENT_EXPECT_REGION` and `MANAGEMENT_EXPECT_NAMESPACE`, and the deployment tool arguments are `--metrics-backend` and `--expect-*`.

- The passed values do not overwrite `management.yaml`. If they differ, it stops with `upstream_selection_mismatch` (exit 30), so make the two settings the same.
- `DEFERRED` placeholders are not compared. The actual values are bound with `MANAGEMENT_EKS_CLUSTER_NAME` / `MANAGEMENT_AMP_WORKSPACE_ID` / `MANAGEMENT_ROLE_ARN`, and if the settings already have a different actual value, it stops with `override_conflicts_config` (exit 30).
- If no comparison values are given, the comparison is skipped.

When you start the console directly, it also checks that the status query (`--health-*`) and manual diagnosis (`--diagnosis-config`) look at the same source. If they differ, it does not start and reports `health_backend_mismatch`, and if only `--health-prometheus-service` / `--health-prometheus-port` are given, it is rejected with `invalid_health_config` (they are valid only together with the namespace).
