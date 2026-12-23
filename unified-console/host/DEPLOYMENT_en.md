# Deploy the unified console on existing infrastructure

[한국어](DEPLOYMENT_ko.md) | **English**

To install starting from the console in a new account, follow [Install the unified console with a single CloudFormation stack](QUICK_CREATE_en.md). That path starts without the Exports of existing stacks and without EKS, and you upload the release's `quick-create.json` to CloudFormation. After you open the console, you deploy monitoring in the installation wizard and the AI stack on the AI stack deployment screen.

The guide below is the path that connects a unified web console based on `console-host.json` to an existing monitoring VPC, DBs, EKS, and AMP, and to an AI stack deployed from a workstation. The two templates differ in the inputs they need and in what the user must prepare.

| Item | `quick-create.json` | `console-host.json` |
|---|---|---|
| Host network | Created new, or an existing VPC and subnets given as parameters | `<InfraPrefix>-VpcId`, `<InfraPrefix>-PrivateSubnets` Exports |
| Code delivery | `ArtifactUrl`, `ArtifactSha256` parameters. Kept in a bucket that the stack creates | The bundle (`CodeKey`, `CodeSha256`) uploaded to the bucket of the `<EnvName>-ArtifactsBucket` Export |
| Applying a release | The stack update applies it to the host and waits for completion | The deployer (`deploy.py --execute --wait`) applies it to the host after the stack completes |
| First user | The stack creates the `admin` user | The operator creates it directly in Cognito (the sign-in ID is an email address) |
| Temporary password validity | 30 days | 3 days |
| MFA | Fixed to `OFF` | Choose `OFF`, `OPTIONAL`, or `ON` with `MfaMode` |
| `AllowedCidrs` | Required | Optional. If empty, only Cognito sign-in applies, without an IP check |
| EKS read permission | Created only when you enter `EksClusterName` and `EksAccessEntry` is `Create` | Always created (the cluster of `--cluster` must exist) |

## 1. Prepare the existing infrastructure and AI

Follow the [AI connection guide](../../ai-agent/EXISTING_INFRASTRUCTURE_en.md) to deploy the five AI stacks (bootstrap, gateway, harness, executor, workflow) from a workstation with `ENV_NAME`. What must exist when you create the console stack is the `VpcId` and `PrivateSubnets` Exports of `INFRA_PREFIX` and the `<ENV_NAME>-ArtifactsBucket` Export of the bootstrap stack. The console finds the other AI stacks while it runs.

The console's `--env-name` uses the same value as the `ENV_NAME` of the AI stack. An AI stack deployed this way appears as "Deployed externally" on the **AI stack deployment** screen of the console, and that screen does not change or delete this stack. You change and delete it with `deploy.sh` on the workstation.

The host is created in an existing private subnet. It needs an outbound path for AWS APIs and for downloading the installation tools. It does not replace the passwords or the cluster network of existing DBs.

Local deployment requires Python 3.11 or later, boto3, PyYAML, Node.js and npm, and a profile that can create CloudFormation, IAM, Cognito, EC2, SSM, and other resources. The deployer accepts only credentials that assumed a role whose role name is `Admin`.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r unified-console/requirements.txt
cd ai-agent/console/web
npm ci
npm run build
cd ../../..
```

## 2. Choose the monitoring lookup target

When you run the base deployment with the installation wizard, central management connects automatically to the cluster and Prometheus of that deployment ([Connection between central management and the installation wizard deployment](CENTRAL_BINDING_en.md)). You need this section only when you directly specify another cluster that the wizard did not deploy.

Decide the EKS cluster and the Prometheus Service that central management actually queries. For example, create `central-options.json` as follows.

```json
[
  "--enable-live",
  "--health-region", "ap-northeast-2",
  "--health-cluster-name", "recording-dbmon-eks",
  "--health-prometheus-namespace", "db-monitoring",
  "--health-prometheus-service", "prometheus-server",
  "--health-prometheus-port", "80",
  "--health-prometheus-local-port", "19090",
  "--health-prometheus-single-cluster"
]
```

Use `--health-prometheus-single-cluster` only when you have confirmed that the Prometheus collects from one cluster only and that its time series have no `cluster` label. This mode does not mix in the time series of other named clusters. For other configurations such as AMP, follow the [central management guide](../../central-console/docs/unified-console_en.md).

In `metrics-source.json`, record the actual Service that the host connects to. When this value exists, the host creates a dedicated kubeconfig (`/var/lib/dbops-unified/kubeconfig`) and keeps a port forward to `127.0.0.1:<local_port>` with the `dbops-metrics-forward` service.

```json
{
  "cluster": "recording-dbmon-eks",
  "namespace": "db-monitoring",
  "service": "prometheus-server",
  "service_port": 80,
  "local_port": 19090
}
```

The authentication mode of the target EKS must support access entries. The template creates an EKS read policy on the host IAM role and an access entry for the `dbops-unified-metrics` group. This access entry is created unconditionally, so specify the name of a cluster that actually exists for `--cluster` (default `recording-dbmon-eks`). The target namespace also needs a Role and RoleBinding that allow this group only to read `pods` and `services` and to create `pods/portforward`. This is a Kubernetes connection request, not a permission to change DBs, Deployments, or Secrets.

Run the commands below with a profile that can manage the RBAC of the target cluster. Match the two `namespace` values in the [RBAC file](prometheus-read-rbac.yaml) to the actual Prometheus namespace. The commands use a dedicated kubeconfig, so they do not change your existing default context.

```bash
aws eks update-kubeconfig \
  --profile my-admin-profile --region ap-northeast-2 \
  --name recording-dbmon-eks --kubeconfig /tmp/dbops-unified-kubeconfig
kubectl --kubeconfig /tmp/dbops-unified-kubeconfig apply \
  -f unified-console/host/prometheus-read-rbac.yaml
```

If you omit the two JSON arguments, the stack parameters take their default values (`[]`, `{}`). In this case, central management connects automatically to the base deployment of the installation wizard if one exists, and otherwise runs without operations lookup. The screen does not judge an item that it could not query as healthy.

## 3. Validate the template and deploy

`render-template.py` generates `console-host.json` from `ai-agent/web/console-web.yaml`. If you modified the template, regenerate it and then validate it.

```bash
.venv/bin/python unified-console/host/render-template.py
cfn-lint unified-console/host/console-host.json
cfn-guard validate \
  --data unified-console/host/console-host.json \
  --rules unified-console/host/console-host.guard
```

Check the profile, account, Region, existing prefix, and cluster, and then run the command. If you omit `--execute`, the deployer only uploads the code and creates a change set for review.

```bash
.venv/bin/python unified-console/host/deploy.py \
  --profile my-admin-profile \
  --account 111122223333 \
  --region ap-northeast-2 \
  --env-name dbops-unified \
  --infra-prefix db-ai-ops \
  --cluster recording-dbmon-eks \
  --central-options central-options.json \
  --metrics-source metrics-source.json \
  --output /tmp/dbops-unified-deployment \
  --execute --wait
```

The deployer first checks the STS account and `assumed-role/Admin/`. It builds the code bundle, uploads it to the artifact bucket of the bootstrap stack, and creates a change set for the stack `<env-name>-console-web`. It leaves the bundle and its SHA256 (`deployment.json`), the change set (`change-set.json`), the stack outputs (`outputs.json`), and the result of applying to the host (`activation.json`) in the `--output` folder. If the change set contains a resource deletion or replacement, the deployer stops. The update of the immutable API Gateway Deployment is an exception: when the API methods change, a new `ApiDeployment<hash>` is added and the previous one is removed (for example `ApiDeployment74b0a93d04e9` in the update that first requires the CloudFront API key).

`console-host.json` is larger than the 51,200 bytes CloudFormation accepts inline, so the deployer also uploads it to the same artifact bucket (`cloudformation/console-host/<SHA256>.json`) and passes its S3 address (`TemplateURL`) to the template validation and the change set. The deploying identity needs `s3:PutObject` and `s3:GetObject` on that bucket, as it already does for the code bundle.

API Gateway accepts only requests that carry the API key that CloudFront sends (`x-api-key`; its value is the origin secret, resolved from Secrets Manager by CloudFormation). The host's nginx still checks `X-DBOps-Origin`, and Cognito sign-in still applies. To use your own console address, add `--domain-name console.example.com --certificate-arn <ACM certificate ARN in us-east-1>`; the viewer TLS is then `TLSv1.2_2021` or later, and you create a DNS record from that name to the `DistributionDomainName` output. An update without these options keeps the stored values; `--domain-name "" --certificate-arn ""` returns to the CloudFront address.

On first creation, the host image is set to the latest Amazon Linux 2023, and after that the image of the existing stack is kept. `MfaMode` also keeps the value of the existing stack. The deployer does not specify `AllowedCidrs`, so a newly created stack has no IP allow list. To restrict IPs, set `AllowedCidrs` with a stack update, and the deployer keeps that value afterward.

The stack name `<env-name>-console-web` is the same as the stack name of the AI-only web console (`ai-agent/web/deploy.sh`). If an AI-only web console stack already exists with the same `ENV_NAME`, the deployer tries to update that stack, and stops if a deletion or replacement is included.

With `--wait`, the deployer runs the updater on the host after the stack completes, and on success prints `"status": "ready"` and the console address (`url`). When this output appears, the check of the host services is also finished. Without `--wait`, the deployer only starts the stack change. A newly created host fetches the code and starts on first boot, but the code of an existing host does not change, so you run the updater command in [Unified console code bundle](PACKAGING_en.md) yourself. The host is a private EC2 instance, and the browser connects through the CloudFront HTTPS address.

### Applications (Application Signals) screen

The lookup feature of the "Applications (Application Signals)" screen has no separate switch. It is always on in a console for which you specified an EKS cluster name with `--cluster`, and it opens even without the AI stack. If no service in that cluster reports to Application Signals, the screen shows an empty state and does not show uncollected values as 0. The read permissions that this lookup uses (Application Signals, X-Ray, CloudWatch metrics) come from the `AdministratorAccess` managed policy that the host role of the unified console already has. So the host role is not changed because of this screen. The reason is that if the role is modified, CloudFormation marks the EKS access entry that uses the ARN of that role (`MetricsAccessEntry`) as a conditional replacement. The `appsignals_role_unchanged` rule of the two guard files fails if the `ReadApplicationSignals` or `ReadTraces` statement, or an action of the two services, enters the inline policy, and it also fails if `AdministratorAccess` is removed. The two statements that list only read actions are in the AI-only template with a narrowed scope (`ai-agent/web/console-web.yaml`) and in the operator role (`ai-agent/production/operator-role.yaml`).

You can start an AI investigation only for a service registered as an investigation target. If you deployed the AI stack from the unified console, turn on **Service investigation (optional)** in the "AI incident response › AI stack deployment" wizard, choose the services, and deploy; this registers them. That deployment job creates the Application Signals lookup tool (the `<ENV>-appsignals-mcp` stack) and attaches it to the Gateway, adds the application branch to the workflow, and writes the service list to the state directory (`/var/lib/dbops-unified/modules/ai-deploy/app_services.json`). The order and conditions are in [section 9 of the AI stack deployment guide](../../ai-agent/AI_STACK_DEPLOYER_en.md#9-service-investigation-application-signals-mcp-stack).

Of `ai-agent/appsignals-mcp/`, the host code bundle contains only the files needed for that deployment (`deploy-console.sh`, the template, the build and check scripts, and the runtime source). The stack is created with the CloudFormation-only role, like the other AI stacks. The bundle does not include the workstation `deploy.sh` (which creates the change set directly with the caller's credentials), the tests, or the list of example calls. For an environment where the AI stack was deployed from a workstation, follow the procedure in the [Application Signals operations guide](../../ai-agent/APPLICATION_SIGNALS_en.md); the service list in that case is `ai-agent/workflow/app_services.json`.

## 4. Cognito sign-in and role assignment

Create a Cognito user in the `UserPoolId` of the stack outputs and deliver the temporary password securely. The sign-in ID is an email address. The temporary password expires after 3 days, and a password must be at least 12 characters and include uppercase letters, lowercase letters, numbers, and symbols. When you set a new password at first sign-in, you enter the console. The MFA default is `OFF`, and you do not need to register an authenticator app or enter an additional verification code. You can change the stack's `MfaMode` to `OPTIONAL` or `ON`, and a redeployment keeps the choice of the existing stack. Do not put passwords or session tokens in the repository or in screenshots.

| Group | Features |
|---|---|
| `dbops-installers` | Settings, run, stop, and cleanup in Install · deploy; AI stack deployment and removal |
| `dbops-central-admin` | Central management administrator (write and approve change drafts, save configuration, apply to operations) |
| `dbops-central-editor`, `dbops-central-approver` | Write central management change drafts, approve change drafts |
| `dbops-approver` | AI action approval (the group name is the value of the `ApproverGroup` parameter) |

Groups decide the access to each feature after the common sign-in. A user with no group can only view and can start AI investigations and ask questions. Applying to operations in central management requires setting `--enable-live-writes` separately. Turn it on after you match the managed source to the actual targets and check the separation of author and approver and the execution policy.

Complete the procedure that connects the same User Pool and Client ID to the AI workflow as well, following the [AI connection guide](../../ai-agent/EXISTING_INFRASTRUCTURE_en.md).

## 5. Checks on first access

1. From **Operations workspace**, go to the three groups.
2. In **Installation overview**, check the account, Region, and host tools. In **Base deployment wizard**, look up the VPC, subnet, DB, and EKS options.
3. The installation list of a new host is empty. An EKS cluster of the existing account is not registered automatically as an installation that this console deployed.
4. In **Target DBs**, check the actual DBs, and in **DB instance investigations**, start an investigation. "Data not verified" (status `UNKNOWN`) on a check item means that the value could not be read; it does not mean healthy.
5. In **Central management**, check the managed target at the top of the screen and the actual lookup source. A target declared in the configuration and an observed target are not automatically treated as having the same ownership.
6. After you sign out, check that API access requires authentication again.

## 6. Updates and operational state

Rebuild the UI and run the deployment command of section 3 for the new code with `--execute --wait`. The host updater checks the code hash and the file manifest, and checks the state after applying. If it fails, it restores the previous code and leaves the failure result. When an installation job is in progress, update after it completes.

| Path | What is preserved |
|---|---|
| `/var/lib/dbops-unified/modules` | Module state: installation drafts, settings, and job records (`installer/`), central management data (`central/`), AI stack deployment records (`ai-deploy/`), threshold trigger state (`trigger/`), module logs |
| `/var/lib/dbops-unified/installer-generated` | Files generated by the installation and ownership records (including the daily change report binding `daily-reporting-binding.json`). The release's `installer/.generated` links to this folder |
| `/var/lib/dbops-unified/central-source` | The managed workspace of central management. Files that the console saved are kept, and files that were not modified are refreshed with the content of the new release |
| `/var/lib/dbops-unified/host.json`, `central-options.json` | The host settings and central management options created from the stack settings. They are created again when a release is applied |
| `/opt/dbops-unified/app` | The code of the current release. The previous code remains in `/opt/dbops-unified/previous*`, and failed versions in `failed-*` |

The installation settings that the console created are in `/var/lib/dbops-unified/modules/installer/config.yaml`. If you placed `installer/config.yaml` directly in the release folder, the updater moves that file to the new release.

Files saved in central management are not overwritten by an update. If the release changed the same file, the saved copy is kept and the file name is recorded in the workspace's `.dbops-workspace.json` (`conflicts`) and in the service log. A workspace in the previous format is moved to `central-source.pre-installer-<timestamp>` and preserved. A code rollback does not undo AWS operations that were already performed.

The host uses administrator IAM permissions to perform installation jobs, so put only trusted deployment operators in the installation group. The explicit denies for direct invocation of the AI Executor, direct invocation of the diagnostic Lambda, and changes to approval records are kept on the host role. The CloudFront origin checks a separate secret header and does not use a cache, and the submodules accept requests only on loopback.
