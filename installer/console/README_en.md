# Installer console

[한국어](README.md) | **English**

This is a web console that runs `deploy.sh`, the add-on modules and `cleanup.sh` from a browser. The screens are React + Cloudscape (`web/`), and the server is Python (`server.py`, `lib/`). It looks up the DBs, VPCs and EKS clusters in the account so that you can choose them, builds `config.yaml` from those choices, and passes it to the scripts. AWS calls are made with the credentials of the host where the console runs (the instance role or `AWS_PROFILE`), and AWS keys are not sent to the browser.

The paths and commands in this document are relative to `installer/`. How to deploy directly with the CLI and the description of `config.yaml` are in the [installer README](../README_en.md).

## How to open it

| Method | Access | Authentication | Guide |
|---|---|---|---|
| Unified console | The **Install · deploy** menu of the unified console | The sign-in of the unified console | [Installing the unified console](../../unified-console/host/QUICK_CREATE_en.md), [Running the unified console](../../unified-console/README_en.md) |
| CloudFront installer console | `ConsoleUrl` in the CloudFormation outputs (HTTPS) | Access only from the registered public IPv4 addresses | [QUICK_START_en.md](QUICK_START_en.md), [step-by-step workshop source](../workshop/installer/README.md) (Korean) |
| SSM port forwarding | `http://127.0.0.1:8800` | A token that is newly created each time you open it | [Create the installer host](#create-the-installer-host-ssm-method) below |
| Local run | `http://127.0.0.1:8800` | The token created at startup | [Run locally](#run-locally) below |

Inside the unified console, the same screens sit under the menu, notifications and sign-in of the unified console (`web/src/UnifiedInstaller.jsx`). The differences from the standalone console are these.

- The menu names differ slightly (see the table in [Screens](#screens) below).
- The **AI agent** add-on does not appear in the menu. AI incident response is handled by **AI stack deployment** in the unified console. The add-on appears in the add-on list, where you can remove it, only if it was already installed with this console.
- The state folder is not `installer/.console/` but `installer/` under the unified console state folder (default for a local run: `.unified-console/installer/`).

```
Browser ──▶ console/server.py (127.0.0.1:8800 on the host)
             ├ Account lookup: RDS, Aurora, ElastiCache, DynamoDB, VPCs, subnets, security groups, EKS, Secrets Manager (list only)
             ├ Wizard input → config.yaml → deploy.sh --config (validate / deploy / apply changes)
             ├ Monitoring account creation (scripts/create-monitoring-user.sh → Secrets Manager)
             ├ 8 add-ons: apply settings, prepare image, sync, verify access, install Application Signals
             ├ App registration: Application Signals instrumentation annotations on workloads
             └ cleanup.sh (plan / run)
```

## Screens

| Standalone console menu | Unified console menu | What it does |
|---|---|---|
| Overview | Installation overview | Account, Region and Caller, IAM Identity Center, Deployment status (Project, Settings, EKS, Metrics backend, Grafana or AMP and AMG, AMP metric mirror for AI, Alert SNS), Tools on this host, Collector Pods |
| Installations | Installations · add-on status | The one installation that this console deployed and its details (Add-ons, Base configuration, Apps and services, Job history) |
| Base deployment (installation wizard) | Base deployment wizard | Builds the settings in five steps, then validates and deploys them |
| Create monitoring accounts | Create monitoring accounts | Creates a read-only account on a DB and saves its password in Secrets Manager |
| Add-ons | Add-ons | The add-on list. The submenu opens one screen for each add-on |
| App registration (Application Signals) | App registration (Application Signals) | Sets the instrumentation language on the workloads of the selected EKS cluster |
| Job history | Deployment job history | Status, step and log of the jobs that were run |
| Cleanup | Resource cleanup | Shows the cleanup plan and runs it |

"Tools on this host" in **Overview** checks the console host, not the PC where the browser is open. You cannot deploy without `aws`, `kubectl`, `eksctl`, `helm`, `python3` and `jq`; `yq`, `dbops-mysql`, `psql`, `sqlcmd` and `redis-cli` are shown as optional (the DB clients are used when you create monitoring accounts).

## Base deployment wizard

| Step | What you enter |
|---|---|
| 1. Basic information | Project name (lowercase letters, digits and hyphens; the prefix of resource names), AWS account, Region. In the CloudFront console, the account and Region are fixed to the values that the stack was created with |
| 2. EKS cluster | **Create new** (cluster name, Kubernetes version, node instance type, node count minimum/desired/maximum, VPC, private subnets) or **Use an existing cluster** (choose from the list) |
| 3. DBs to monitor | Choose from the RDS, Aurora and ElastiCache DBs found in the account, and set the name, monitoring account, password secret and grade for each DB. For SQL Server, you can also specify the target DB. DynamoDB includes all tables in the Region with a switch |
| 4. Network · options | DB security group, VPC peering, metrics backend (Inside EKS / AWS managed), retention period and Prometheus disk, metric mirror for AI incident response, Exporter HA, default custom metrics grade, CloudWatch metric collection, alerts and alert email, and (when managed) the Grafana groups |
| 5. Review and deploy | Review the pre-deployment check results and the `config.yaml` that will be created, then **Validate deployment settings** → **Deploy** |

- **The version and node type of a new EKS cluster** can be chosen only from the results of AWS lookups. Versions are shown with their standard or extended support status and node types with their vCPU and memory, and the list is narrowed to the types that are offered in every Availability Zone of the selected subnets. The list contains the x86_64 Nitro-based m, c, r and t families with at least 2 vCPU and 8GiB. If the list could not be loaded or the value is not in the list, you cannot go to the next step. The lookups need `eks:DescribeClusterVersions`, `ec2:DescribeInstanceTypes`, `ec2:DescribeInstanceTypeOfferings` and `ec2:DescribeSubnets`.
- For **Subnets**, choose 2 or more private subnets in different Availability Zones. You can choose only subnets whose default route goes out through NAT, Transit Gateway and so on; public and isolated subnets are shown as disabled.
- When you turn on **Exporter HA** and create a new EKS cluster, the desired node count must be at least one more than the number of Exporter replicas (3 nodes for 2 replicas).
- The **Password secret** is either the plain password string or JSON with a `password` field. When you choose a DB, it is filled in automatically if the secret `db-monitoring/<DB identifier>/monitor` exists.
- The **metric mirror** is on for a new installation. If you turn it off, AI incident response in the unified console has no metrics to read.
- **Validate deployment settings** runs `deploy.sh --dry-run`. It checks only the tools, credentials and settings and does not create resources. Click **Back to the base deployment wizard** on the screen of the finished job to return to step 5.
- **Deploy** starts only after you enter the project name again. For a cluster that already exists, it runs with `--skip-eks`. When the deployment passes collection verification, an apply record is saved, and from then on the button in step 5 changes to **Apply changes**.
- **Apply changes** proceeds in this order: check the base installation status → check whether the Prometheus disk would shrink → `deploy.sh --skip-eks` → collection verification. It is the same job as **Apply saved settings** on the add-on screens.
- After a deployment, you cannot change and save the project, account, Region, EKS or backend. To change them, finish the cleanup with the existing settings and then deploy again.

## Create monitoring accounts

Choose the DBs, enter the administrator account and password, the monitoring account to create and the Secrets Manager name, and then click **Create accounts**. MySQL, PostgreSQL and SQL Server are supported; create Oracle and ElastiCache accounts yourself.

- The console host must be able to connect to the DB port. The DB security group must allow the host, and if the DB is in another VPC, you also need outbound rules in the host security group and a route between the VPCs. If it cannot connect, it does not create the account and tells you what to check.
- The console generates the monitoring account password at random and saves it in Secrets Manager only after it confirms that login with the new password works. The administrator password is used only for that run and is not saved or logged.
- The default secret name is `db-monitoring/<DB identifier>/<account>`, and the value is the password string. It also creates `/db-monitoring/<DB identifier>/credentials` (JSON `username` and `password`), which auto-discovery reads.
- If a secret with the same name already exists, it stops without overwriting it. SQL Server is the only exception: it leaves the account and the secret as they are and registers the account again in every user database that exists now (for databases that were created after the account was created).

## Add-ons

The add-on list shows the name, method, status and last job; click a name or choose it in the submenu on the left to open the screen of that add-on. For an add-on whose method is "Configure, then redeploy", save the settings and then apply them with **Apply saved settings** (you must confirm the project name). For an add-on whose method is "Run from the console", the buttons start the job right away.

![Add-on list and the submenu on the left in the unified console](../../unified-console/workshop/assets/en/03-addon-0-all.png)

| Add-on | Method | What you do on the screen |
|---|---|---|
| Custom metrics grade | Configure, then redeploy | Change the default grade and the per-DB grades with **Configure in the installation wizard**, then **Apply saved settings** |
| Central sync | Run from the console | **Check status**, **Sync now**. The CronJob `custom-metrics-propagate` is included in the base deployment |
| Network connectivity | Configure, then redeploy | Change the DB security group and VPC peering in step 4 of the wizard, then **Apply saved settings** |
| Auto-discovery | Configure, then redeploy | **Prepare image automatically** → **Enable**, DB engines to discover, Automatically clean up collectors of deleted DBs, Image → **Save settings** → **Apply saved settings**. **Run discovery now** runs the CronJob once and checks the log and that the collectors are ready |
| Daily change report collector | Configure, then redeploy | **Prepare image** → **Enable**, Image → **Save settings** → **Apply saved settings**. See [Daily change report collector](#daily-change-report-collector) below |
| Multi-account | Configure, then redeploy | **Download CF template for target accounts**, Target account list (JSON) → **Save account settings** → **Verify access** |
| AI agent | Run from the console | Enter the AgentCore Runtime ARN and the operation mode, then **Deploy**, **Remove**. In the unified console, it appears only when it is already installed |
| Application Signals (app instrumentation) | Run from the console | Choose the EKS cluster to install on, then **Prepare cluster access** → **Plan (dry-run)** → **Install** → **Register apps**, **Remove** |

### Auto-discovery

- **Prepare image automatically** builds the image from `auto-discovery/Dockerfile` and the `kubectl` of the host, pushes it to the ECR repository `<project>/discovery-tools` of this account, and fills the digest into the Image field. If the host has no Docker, it tries to install it; if that is not possible, enter a prebuilt digest image yourself.
- It finds all DBs of the selected engines in the account and Region, but collects only from the DBs that have a `/db-monitoring/<DB identifier>/credentials` secret. For Aurora, if there is no instance secret, it uses the secret of the cluster identifier. The DBs that were skipped because they have no secret are listed on the screen.
- **Automatically clean up collectors of deleted DBs** is on by default in the console. When it confirms twice in a row that a DB no longer exists in AWS, it deletes only the collectors that auto-discovery created.
- If you turn it off or remove an engine, discovery of those targets stops. Collectors that are already attached remain.

### Multi-account

1. First install auto-discovery in the current account.
2. Download `db-monitoring-target-role.yaml` with **Download CF template for target accounts**. The account ID of this installation and the name of the discovery execution role (`<project>-<cluster>-db-discovery-role`) are filled in as defaults. Upload it to CloudFormation in the target account to create the role `DBMonitoringTargetRole`.
3. Save the target account list as JSON. The maximum is 20 accounts.

   ```json
   [{"account_id": "111122223333",
     "role_arn": "arn:aws:iam::111122223333:role/DBMonitoringTargetRole",
     "regions": ["ap-northeast-2"]}]
   ```

   If you omit `external_id`, `db-monitoring-<target account ID>` is used. For the DBs in that account that you do not want to collect from, write their identifiers in `excluded_identifiers`.
4. **Verify access** assumes the target role with the discovery execution role and checks that the RDS and ElastiCache lookups work in each Region. It does not check the network to the DBs or the credential secrets. The DBs of another account are collected only after you create the `/db-monitoring/<DB identifier>/credentials` secret yourself in the Secrets Manager of that account.
5. Run **Apply saved settings** on the Auto-discovery screen.

### Application Signals

- **Prepare cluster access** creates an access entry for the console host role on the selected EKS cluster (and associates `AmazonEKSEditPolicy` if there is no cluster-scoped Admin or Edit policy), allows 443 from the host security group in the cluster security group if the cluster has a private API in the same VPC, and prepares the IAM OIDC provider. The console must be running on an EC2 host, and the EKS API must be turned on in the authentication mode of the cluster.
- **Install** runs `app-signals/deploy-app-signals.sh` and then checks that the add-on is ACTIVE and that the CloudWatch Agent is ready.
- **Remove** applies only to clusters that have the marker file that this installation created.

## App registration

When you choose an EKS cluster, its Deployments, StatefulSets and DaemonSets are listed, except those in the system and monitoring namespaces (`kube-system`, `amazon-cloudwatch`, `db-monitoring`, `cert-manager` and so on). Choose a language (Java, Python, Node.js, .NET) for each workload and click **Register** to add the instrumentation annotation to the Pod template. Because the template changes, the Pods are replaced.

- A registration job finishes after the rollout ends and it confirms that the SDK was injected into the Pods. **Check again** runs the check again with the same language, and **Remove instrumentation** removes the annotation.
- If Application Signals is not ready on that EKS cluster, the Register button is disabled and a notice that leads to the add-on screen is shown.
- The "Registered services" table lists the services that reported to Application Signals from that EKS cluster in the last 3 hours. A service appears only after the registered app receives requests.

## Installations

1. Open **Installations** in the left menu. Check that the account and Region at the top are the environment that you want to check.
2. In **Recently deployed installations**, check the installation name, EKS cluster, current status and installed add-ons, and click the installation name or **View details**. The one base installation of this console is one row.
3. The **Add-ons** tab shows, for each feature, whether it is installed, its current status, version and last job; below it is the list of the add-ons registered in EKS. Items that could not be loaded are shown as **Cannot check** to distinguish them from items that are not installed.
4. The **Base configuration** tab shows the base resources, target DBs and monitoring Pods; the **Apps and services** tab shows the instrumented apps of the same EKS cluster and the services that reported in the last 3 hours; the **Job history** tab shows the run results of this installation.
5. When you move with **Manage this installation's add-ons** or **Register apps in this EKS**, the target EKS cluster is kept. **Refresh** loads the current status again.

The Healthy indicator means the control plane status for EKS, the add-on status for Application Signals, and the ready status of the always-running Pods and controllers for monitoring. A Pod that was just created is treated as "In progress" for up to 10 minutes. Check the DB connections and successful metric collection separately, with the result of the deployment job and the latest metrics in Grafana. For AMP and AMG, only the workspaces in the deployment records of this console are shown.

## Job history

Every job that the console runs (validation, deployment, applying changes, account creation, add-ons, app registration, cleanup) is recorded as one row.

- The list shows the job name, status (Running, Succeeded, Failed, Cancelled, Interrupted), last step, and start and end times.
- The job screen shows the status, last step, exit code and the **Log**. While the job runs, the log is fetched every 2 seconds, and **Follow the log** turns automatic scrolling on and off. You can **Cancel** a running job.
- Add-on, apply-changes and app registration jobs record the result and the details of each check in the **Result** table. Items that are not failures but need attention, such as an auto-discovery collector that cannot reach its DB, are shown as warnings.
- Below a finished job, the buttons to the next screen are shown (Check installations, Back to add-ons, Back to the base deployment wizard and so on).
- Only one job runs at a time. While a job is running, change requests, including saving settings, are rejected.
- Passwords, passwords in connection strings and strings in the form of access keys are removed from the log before it is saved.

## Cleanup

**View cleanup plan** runs `cleanup.sh --dry-run` and shows what would be deleted in the log. **Run cleanup** starts only after you enter the project name again.

- Application Signals is removed separately from the base pipeline. If its installation record remains, Run cleanup is blocked, so remove it first on the add-on screen. If you deployed the AI stack in the unified console, remove it first under AI incident response, **AI stack deployment → Remove**.
- The EKS cluster can be deleted only if this console created it with "Create new", and it is kept if you turn off **Also delete the EKS cluster created by the installation wizard**. If you installed on an existing cluster, only the namespace `db-monitoring` is cleaned up.
- With the managed backend, you can choose **Keep the AMP workspace (collected metrics)**.
- The console runs `cleanup.sh` without `--force` and answers the confirmation prompts of the script, because `--force` deletes an EKS cluster with the same name without asking.
- What is deleted and what is kept is described in the "Cleanup" section of the [installer README](../README_en.md).

## Screen language

Choose `한국어` (Korean) or English in the language menu at the top. The default is Korean; the chosen language is saved in the browser, and the screen reloads when you choose one. Inside the unified console, the screens follow the language menu at the top of the unified console.

- On the English screen, screen text is replaced with the `web/src/i18n-en.js` dictionary, text produced by the server (job titles and results, check details, errors, add-on descriptions) with `i18n-server-en.js`, and the Korean lines that the scripts write to the log with `i18n-log-en.js`. Saved values and job records stay as they are, and text that is not in a dictionary remains in Korean.
- The Grafana dashboards are installed in the language of the screen that started the deployment or Apply changes. For English, the panel titles and descriptions are replaced with `i18n/en.json` in the dashboard folders.

## Create the installer host (SSM method)

This creates one EC2 instance in a private subnet of the customer VPC and runs the console only on `127.0.0.1:8800`. There are no inbound rules and no public address, and the browser connects through SSM port forwarding.

```bash
cd installer

# 1) Archive the installer tree and upload it to S3 in the same account (run it inside installer/ so that the top level of the archive is this tree)
git archive --format=tar.gz -o dbmon.tgz HEAD
aws s3 cp dbmon.tgz s3://<bucket>/dbmon.tgz

# 2) Host stack (a private subnet with NAT in the VPC where the DBs are)
aws cloudformation deploy --stack-name dbmon-console --template-file console/host/console-host-cfn.yaml \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides VpcId=vpc-… SubnetId=subnet-… RepoArchiveS3Uri=s3://<bucket>/dbmon.tgz

# 3) Open it (AWS CLI v2 and the Session Manager plugin are required on your PC). The address with the token opens in the browser
./console/host/open-console.sh $(aws cloudformation describe-stacks --stack-name dbmon-console \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
```

- The permissions of the host role are `DeployPolicyArn` (default `AdministratorAccess`), because `deploy.sh` creates EKS, IAM roles, security group rules, SNS and so on. If you have a narrower policy, specify it.
- `open-console.sh` replaces the token of the host each time you open the console. An address that you received earlier can no longer be used.
- The host setup log is `/var/log/dbmon-console-setup.log`, and the service name is `dbmon-console`.
- The host holds the settings draft and the deployment records (`.console/`, `.generated/`). Cleanup needs these records, so do not delete the host stack before you clean up monitoring.
- **To install on an existing EKS cluster**, the host role needs an access entry for that cluster. Without it, the pre-deployment check blocks the deployment with "Cannot access cluster <name>: …".

  ```bash
  aws eks create-access-entry --cluster-name <cluster> --principal-arn <host role ARN>
  aws eks associate-access-policy --cluster-name <cluster> --principal-arn <host role ARN> \
    --policy-arn arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy --access-scope type=cluster
  ```

  For a cluster that the console creates, the creator (the host role) is the administrator, so there is nothing more to do. When you install Application Signals on another EKS cluster, **Prepare cluster access** on the add-on screen creates the access entry.
- To create monitoring accounts, the host must be able to connect to the DB ports.

### Run locally

```bash
cd installer
AWS_PROFILE=… AWS_REGION=… ./console/run.sh --open      # [--port 8800]
```

You need Node.js 18 or later (if the screens are not built, they are built first) and `boto3` and `PyYAML` for `python3`. The address with the token that is printed in the terminal is valid only for that run.

## Security

- A standalone run binds only to `127.0.0.1`. Every API checks the token (`X-Console-Token`), Host and Origin. The token is passed once in the URL fragment (`#token=`) and is kept only in the session storage of the browser.
- In the CloudFront console, a CloudFront function checks the client IP, and the server checks again that the request came through that distribution (origin secret header and host) before it issues the token.
- Commands are run only as predefined argument arrays and do not go through a shell. Deployment, Apply changes, cleanup and add-on removal run only after you enter the project name again (the server checks the same value too).
- For Secrets Manager, the console reads only the list, not the values. The administrator password is passed only as an environment variable of the job and is removed from the log. The console token is not passed to the scripts that the console runs.
- State is kept in `.console/` (mode 0700): the settings draft `draft.json`, the generated `config.yaml` (0600), the job status and logs in `jobs/`, the console-only kubeconfig in `kube/`, and the deployment and apply records. You can change the location with `CONSOLE_DATA_DIR`. The default kubeconfig of the user is not touched.
- Do not restart the console while a job is running. On a normal shutdown and on SIGTERM, it stops the running job and saves the completion record for up to 8 seconds. A job whose completion could not be confirmed remains as **Interrupted** (`interrupted`). Creations and deletions that AWS has already accepted are not rolled back, so check the resource status after you restart.
- Only one console can use the same installation folder (`.console/server.lock`). This lock stays in effect even if you run with a different state folder. When you update the code, preserve `.console/` and `.generated/`.

## Pre-deployment check (preflight)

Step 5 of the wizard and the deployment request check the following, and the deployment does not start if there is an error.

| Check | Reason |
|---|---|
| The backend is managed, but there is no IAM Identity Center or the selected Grafana group is not found | AMG cannot be created |
| Create new, but the version or node type is not in the current AWS list, or the subnets cover fewer than 2 Availability Zones | EKS creation fails partway |
| Create new, but an EKS cluster with the same name already exists and this console did not create it | Cleanup would delete that cluster. Use another name or choose "Use an existing cluster" |
| The EKS cluster was created by this console, but its version, VPC, subnets or node settings differ from the selected values | Redeploying does not change the EKS creation settings |
| The cluster has another Helm release `prometheus` | `deploy.sh` uses the same release name, so the cluster-scoped resources (ClusterRole `prometheus-server`) conflict |
| Monitoring already exists in `db-monitoring` of the cluster, but this console has no deployment record | The console does not take over the installation of another console |
| The Prometheus disk is set smaller than it is now | A PV cannot be shrunk |
| The cluster cannot be accessed | Without an EKS access entry for the host role, `kubectl` and `helm` fail |

## Ownership check of the AI agent add-on

The AI agent add-on of the standalone console (`installer/ai-agent/`) uses resources whose names start with `aiops-`. Before deployment and cleanup, it checks the `dbops-installer-owner` tag of every existing resource, and if a resource belongs to another installation or has no tag, it stops and keeps the resources.

- It writes the ownership tag on new Lambda, IAM policy, DynamoDB, EventBridge, SNS, SQS and S3 resources, and for the Lambda Layer it writes the same value in the version description.
- If the IAM policy is shared with another role or user, it is not updated.
- The local `.generated/console-ai-owner` file alone is not enough to take over or delete existing resources.
- It distinguishes a missing resource from insufficient permissions or a failed lookup. If a lookup fails, check the permissions first.
- The prerequisites are an AgentCore Runtime in the READY state in the same account and Region and the IAM role `aiops-lambda-role`. Cleanup does not delete this Runtime or the execution role. A Runtime that AI stack deployment in the unified console created cannot be connected to this add-on.
- When you run the scripts directly, set `INSTALLER_PROJECT_NAME` to the project name of the monitoring installation. The console passes this value automatically.

The default host role (`AdministratorAccess`) includes the permissions that this check needs. If you use a narrower policy, you need the permissions below in addition to the deployment and cleanup permissions. This table is not the full deployment policy.

| Target resource | Permissions used to check and record ownership |
|---|---|
| Lambda `aiops-invoke-harness` | `lambda:GetFunction`, `lambda:ListTags`, `lambda:TagResource` |
| Lambda Layer `aiops-dependencies` | `lambda:ListLayerVersions` (ownership is recorded in the version description) |
| IAM policy `aiops-agent-policy` | `iam:GetPolicy`, `iam:ListPolicyTags`, `iam:ListEntitiesForPolicy`, `iam:TagPolicy` |
| EventBridge `aiops-alarm-to-agent`, `aiops-scheduled-health-check` | `events:DescribeRule`, `events:ListTagsForResource`, `events:TagResource` |
| DynamoDB `aiops-approvals`, `aiops-reports` | `dynamodb:DescribeTable`, `dynamodb:ListTagsOfResource`, `dynamodb:TagResource` |
| SNS `aiops-reports` | `sns:GetTopicAttributes`, `sns:ListTagsForResource`, `sns:TagResource` |
| SQS `aiops-dlq` | `sqs:GetQueueUrl`, `sqs:ListQueueTags`, `sqs:TagQueue` |
| S3 `aiops-config-<account>-<region>` | `s3:GetBucketTagging`, `s3:PutBucketTagging` |

## Daily change report collector

This collector (`daily.reporting_service`, Deployment `ai-daily-reporting`) gathers and compares DB parameter and schema changes once a day and reports them by SNS email. Deploy it only from the add-on screen of the installer console or with `deploy.sh`. The DBs to report on, the recipients and the time are set on the daily report screen of the central console. It only reads from the DBs.

1. **Prepare image**: builds `ai-agent/daily/Dockerfile` with the repository-root `ai-agent/` as the build context, checks the RDS CA bundle SHA-256 and the run user (10001) inside the image, and pushes it to the ECR repository `<project>/daily-reporting`. If the repository does not exist, it is created with immutable tags (IMMUTABLE), scan on push and the Project tag; the image is not pushed to a repository whose tags are not immutable or that does not have the Project tag of this installation. The result (`<account>.dkr.ecr.<region>.amazonaws.com/<project>/daily-reporting@sha256:<digest>`, build time, bundle SHA-256) is saved in `daily-reporting-image.json` in the console data folder. When you enter an image yourself on a host without Docker, use only the digest of an image that was pushed to the ECR repository `<project>/daily-reporting` of this account and Region. The central console rejects other images, so Save settings in the installer console and `deploy.sh` also do not accept an image in another account, Region or repository, or a value that specifies only a tag.
2. Set **Enable** and the image, click **Save settings**, and then click **Apply saved settings**; the console runs `deploy.sh --config … --skip-eks`. The settings keys are `monitoring.daily_reporting.{enabled,image,storage_class,state_size}`; `storage_class` (default gp3) and `state_size` (default 1Gi) can be changed only in `config.yaml`.
3. `deploy_daily_reporting` in `deploy.sh` runs after the alerting setup and proceeds in this order: image digest check, KMS key (rotation enabled), S3 bucket (public access block, bucket owner enforced, SSE-KMS, TLS enforced, versioning), default report topic (encrypted with `alias/aws/sns`), IRSA role and policy, manifest, rollout and validation of the settings inside the Pod, and the binding record. A redeployment goes through the same steps.

- If the namespace is not `db-monitoring`, `enabled: true` is rejected, because the central console publishes the collector settings only to `db-monitoring`.
- It is only for the unified release, which has the repository-root `ai-agent/` next to `installer/`. In the installer-only release (`console/host/build-release.py`), Enable and Prepare image on the add-on screen are blocked, and Save settings and the settings load of `deploy.sh` reject `enabled: true` before the deployment starts.
- If you turn it off and redeploy, the binding file is first changed to `enabled: false`, regardless of the Deployment state. Even if that change fails, the Deployment that this platform created is stopped at 0 replicas, and the deployment ends as failed (exit code 1) and does not report the turn-off as complete. A binding that does not match the contract (for example, a file written with a `<project>/collector` image) is not fixed and is left as it is. The central console also rejects this file, so it is not used for publishing; delete the file as the log instructs and redeploy. The bindings of other installations are not touched. If the Deployment lookup fails, it stops, but if there is no record that this installation deployed the collector (the binding or `.generated/daily-reporting-manifest.yaml`), it only leaves a warning and continues.
- The settings ConfigMap `ai-daily-reporting-config` is created only when it does not exist. Settings that the central console published are not overwritten by a redeployment.
- The state PVC `ai-daily-reporting-state` is also created only when it does not exist. `storage_class` and `state_size` are used only when it is first created; if they differ from the existing PVC, only a warning is left and the PVC is kept as it is (to preserve the collection history). The size is not increased automatically. Check `allowVolumeExpansion` of the StorageClass and increase the size yourself with the `kubectl patch pvc` command shown in the warning. Changing the StorageClass or shrinking the size means moving to a new PVC, so a person decides. If the existing PVC does not have the `app=ai-daily-reporting` label, it is left out of the state PVC protection of `cleanup.sh`, so a warning and the `kubectl label pvc` command to add the label yourself are left (the label is not added automatically).
- If any step fails, the Deployment is left at 0 replicas and the reason is written to the log. When you turn it off (`enabled: false`), only the Deployment that this platform created is stopped at 0 replicas, and the ConfigMap, state PVC, S3, KMS and topic are kept, so collection continues when you turn it on again.
- KMS, S3, the topic and the role are reused only when their Project and ManagedBy tags are the same as this installation.
- The bucket policy of the owned bucket is rewritten as a whole at every deployment with the three statements that enforce TLS and SSE-KMS (`DenyInsecureTransport`, `DenyNonKmsPut`, `DenyOtherKmsKey`). Statements that you put directly in the bucket policy disappear at the next deployment, so grant additional permissions within the same account with IAM policies. Public access block, object ownership, default encryption and versioning are also reset to the same values every time.
- If attaching the alias fails after a new KMS key is created, the key remains without an alias and is not deleted automatically. The log shows the key ID and ARN, the `aws kms create-alias` command to attach the alias yourself, and the `aws kms schedule-key-deletion --pending-window-in-days 30` command to schedule deletion when you do not need the key. A person decides which one to do. If you redeploy while there is no alias, another new key is created.
- The binding file that the central console reads to check the storage, topic and Secret scope is written to `installer/.generated/daily-reporting-binding.json` (mode 0600). The storage prefix is `daily-reporting`, and the allowed Secrets are those in the same account and Region among the names under `db-monitoring/` and the DB `password_secret_arn` and `auth_token_secret_arn` (ElastiCache AUTH token) values in `config.yaml`. The IAM policy of the collector also reads only the same scope.
- The Secret that the collector accepts is a JSON object (`password` is required; for `username`, the Secret value takes precedence, and the server username is used if it is absent) or plain text (the whole value is the password). For MySQL, PostgreSQL, SQL Server and Oracle, with either format, the collector stops with `secret_invalid` if it cannot get a username. For Valkey, the username is optional, so with a plain-text AUTH token (ElastiCache AUTH or `requirepass`) it runs AUTH with the password only, without a username (the default user), and if there is a server username, it runs AUTH as that ACL user.
- The first collection is the baseline, so there is no email.
- Cleanup (`cleanup.sh`) deletes only the Deployment, ServiceAccount and ConfigMap that have the `app=ai-daily-reporting` label, the IAM role and policy that have the tag of this installation, and the ECR repository that this installation created. It does not delete the S3 bucket, KMS key or report topic, and it shows their names and how to delete them yourself. If the state PVC (`app=ai-daily-reporting`) remains, the whole cleanup stops. Stop the collector at 0 replicas, keep a copy of `/state/daily-reporting.db` and the S3 `daily-reporting/` prefix, delete the PVC yourself, and then run the cleanup again.

### Update the RDS CA bundle SHA-256

The image downloads the Amazon RDS global CA bundle (`https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem`) at build time and compares it with `ARG RDS_CA_BUNDLE_SHA256` in `ai-agent/daily/Dockerfile`. The bundle file is not kept in the repository, so the build host must be able to reach this address. If AWS changes the bundle and the build fails, printing the expected and actual values, update it in the following order.

1. Download the bundle from the official URL and calculate the SHA-256 yourself (for example, `sha256sum global-bundle.pem`).
2. Confirm that the change is genuine, for example from the certificate rotation notice in the AWS documentation.
3. Make a commit that changes the default of `ARG RDS_CA_BUNDLE_SHA256` to the new value, and then run **Prepare image** again.

You can check which bundle the image was built with from `rds_ca_bundle_sha256` in the image record. RDS addresses (`*.rds.amazonaws.com`) automatically use this bundle, and ElastiCache addresses (`*.cache.amazonaws.com`) automatically use the system CA store of the image. If another address needs TLS, specify the CA bundle path in the node settings.

## Tests

```bash
cd installer
python3 -m unittest discover -s console/tests      # checks of the server, settings, jobs, ownership, cleanup and deployment scripts
cd console/web && npm ci && npm run build          # build the screens
npm test                                           # screen logic tests (node --test)
```

- The CloudFront function test in `console/tests` runs `node`.
- `console/tests/test_console.py` has tests that call the `aws` command as it is, so run it in an environment that has no AWS credentials.
- The records of the verification performed on real AWS are in the [acceptance test results](TEST_RESULTS.md) (Korean), the [full option verification results](FULL_OPTION_TEST_RESULTS.md) (Korean) and the [scenarios](TEST_SCENARIOS.md) (Korean).
