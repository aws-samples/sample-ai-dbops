# Install the unified console with a single CloudFormation stack

[한국어](QUICK_CREATE_ko.md) | **English**

Deploy one CloudFormation stack in your AWS account, and open the unified console at the HTTPS address shown in the outputs. In the console, you use the **Install · deploy**, **AI incident response**, and **Central management** screens with the same sign-in.

This step creates the web console and the environment that runs the console. After you sign in, you deploy the EKS cluster and the collectors for monitoring in the **Base deployment wizard**, and the AI stack in **AI stack deployment**. You can start with the console installation even in an account that has no existing monitoring stack or EKS cluster.

## 1. Prepare the installation file and the account

1. Download the release's `quick-create.json` to your PC. The address of a published release has the form `https://<release distribution domain>/unified-console-releases/<release ID>/quick-create.json`. The **Download the installation template** button in "Getting started" of the [workshop guide](https://d31cbprld1nms3.cloudfront.net/en/index.html) links to this file of the published release, and the release ID is shown below the button. The ID and the template address of the currently published release are also in `https://d31cbprld1nms3.cloudfront.net/release.json`. The release file contains the download address (`ArtifactUrl`) and the SHA256 (`ArtifactSha256`) of the console runtime code as default values. The `unified-console/host/quick-create.json` file in the repository is the source file that has no defaults for these two values, so use the release file for deployment. For how to build and publish a release yourself, see [Unified console code bundle](PACKAGING_en.md).
2. Sign in to the AWS console with the AWS account where you install. You need deployment administrator permissions that can create the resources in the template, such as CloudFormation, IAM, EC2, Cognito, CloudFront, and API Gateway.
3. At the top right of the AWS console, select the Region where you install. Example: **Asia Pacific (Seoul), `ap-northeast-2`**.
4. Prepare an email address that you own and that can receive recovery email. You enter it in `AdminEmail` in a following step.
5. Check **the current public IPv4 address of the PC that will access the console**. Run the command below in a terminal on that PC, or ask your company's network administrator for the public egress IP to use.

```bash
curl -4 -fsS https://checkip.amazonaws.com
```

If the result is `203.0.113.10`, enter `203.0.113.10/32` in `AllowedCidrs`. `/32` means that only that one IP is allowed. Do not use the example IP as it is; enter your actual result. If you change the VPN or the network, the public IP can also change, so check it on the network from which you will access the console.

This guide does not require local development tools or the AWS CLI. If you already have a monitoring infrastructure and an AI stack and want to connect them, see [Deploy the unified console on existing infrastructure](DEPLOYMENT_en.md). You do not replace a console stack for existing infrastructure with this new-installation template.

## 2. Upload the template to CloudFormation

1. In the AWS console, search for **CloudFormation** and open it.
2. Select **Create stack → With new resources (standard)**.
3. For Prepare template, select **Choose an existing template**. For Template source, select **Upload a template file**.
4. Click **Choose file** and upload the `quick-create.json` that you downloaded in section 1.
5. Click **Next**.

This is the procedure for uploading the downloaded file. You do not use the method of pasting the release's download address into the Amazon S3 URL field of CloudFormation.

## 3. Enter the stack name and administrator information

On the stack details page, enter the values below. The parameter descriptions on this page are shown in English.

| Item | How to enter it and what it means |
|---|---|
| Stack name | Example: `dbops-console`. Choose a name that does not duplicate an existing stack name in the same account and Region. |
| `EnvName` | Example: `dbops-unified` (default). It is the first part of the names of the resources this installation creates, and can be up to 24 characters of lowercase letters, digits, and hyphens. The IAM roles and the AI stack names (`<EnvName>-gateway` and so on) also start with this value. Choose it so that it does not duplicate another installation in the same account, and so that neither name is the first part of the other. If the same account already has a unified console for existing infrastructure, that installation may be using the default `dbops-unified`, so specify a different value. |
| `AdminEmail` | A recovery email address where you can receive email. It is required. Do not enter a generic example address. |
| `AdminPassword` | The **temporary password** of the initial administrator `admin`. There is no default, so you must choose it yourself. It must be 12 to 99 characters, include uppercase letters, lowercase letters, digits, and symbols, and contain no spaces. The value is masked in the input field. |
| `MfaMode` | You can select only `OFF`. You sign in with a user name and password. |
| `AllowedCidrs` | **Required.** Enter the actual public IPv4 address of your PC that you checked earlier, with `/32` appended (for example, `203.0.113.10/32`). Do not enter a shared range such as a company NAT or VPN. If several administrators each need access, separate each PC's `/32` with commas. An empty value and `/0` ranges such as `0.0.0.0/0` are not allowed. |

The first sign-in user name is **`admin`**, and the password is the value you set yourself in `AdminPassword`. `AdminEmail` is the recovery email, not the sign-in user name. The initial administrator is added to `dbops-installers` (Install · deploy and AI stack deployment), `dbops-central-admin` (Central management administrator), and the AI action approval group (the `ApproverGroup` parameter, default `dbops-approver`). AI action approval is available after you deploy the AI stack.

The sign-in page of the console can be reached only from the allowed IPs, and after that you go through Cognito sign-in. The installation features use AWS administrator permissions, so register in `AllowedCidrs` only the IPs and networks that the actual deployment administrators use. The initial password is a temporary password. You must set a new password at your first sign-in, and the same policy (12 or more characters, with uppercase letters, lowercase letters, digits, and symbols) applies to the new password. To limit who can access the console, do not allow shared NAT or VPN ranges. If you do not sign in for the first time within 30 days after the stack is created, the temporary password expires. In that case, follow [If the temporary password has expired](#if-the-temporary-password-has-expired).

Record the stack name and `EnvName`. An update that changes `EnvName` after installation is rejected.

## 4. Choose the network of the console host

Here you decide **where the web console server runs**. The network you choose later in the installation wizard is **where the EKS cluster and the collectors for monitoring run**. With either option, the console host's VPC and its two private subnets are filled in as the initial values of the installation wizard.

The console host connects directly to the DBs when you run **Create monitoring accounts**. The outbound rules of the host security group are open only for port 443 and the host VPC range. For this reason, the `Existing` option, which places the host in a private subnet of the VPC where the DBs to monitor are, makes the connection simple. If you place the host in a different VPC, you must prepare the routes between the VPCs, the outbound rules of the host security group, and the inbound rules of the DB security group yourself.

### Create a new network

Keep the default **`New`** for `NetworkMode`.

1. Leave `ExistingVpcId`, `ExistingPrivateSubnet1`, and `ExistingPrivateSubnet2` empty.
2. For `VpcCidr`, check the default `10.76.0.0/16`. Only the form `10.x.0.0/16` is accepted. Choose a range that does not overlap with the DB VPC you will connect.
3. The template creates a VPC, a public subnet for NAT, two private subnets in different Availability Zones, and the NAT routes. The console host is placed in a private subnet.

### Use an existing network

To place the console in an existing VPC, change `NetworkMode` to **`Existing`** and enter the following values.

| Item | Value to enter |
|---|---|
| `ExistingVpcId` | ID of the VPC where the console host is placed |
| `ExistingPrivateSubnet1` | ID of the first private subnet of that VPC |
| `ExistingPrivateSubnet2` | ID of a private subnet that is in the same VPC and in a different Availability Zone from the first |

Both subnets must have available IP addresses. Also prepare a path for outbound communication, through NAT or a central network, so that the console host can reach the AWS APIs and the HTTPS deployment files and installation tools. If the subnets are in different VPCs or in the same Availability Zone, the installation step rejects them. Routes are not added to the existing network automatically.

After the first installation, do not change `NetworkMode` or the host VPC and subnets. An update that changes these values is rejected. To move the location, you need a separate task of creating a new stack and migrating the state.

## 5. Check the options for a first installation

If you are not connecting existing monitoring yet, keep the values below.

| Item | Value for a first installation | Meaning |
|---|---|---|
| `InfraPrefix` | `dbops-monitoring` | The name prefix used to find existing monitoring infrastructure. This value alone does not deploy monitoring, and you set the prefix again on the AI stack deployment screen. |
| `EksClusterName` | Empty | Enter it only when you connect an EKS cluster where monitoring is already installed. If you leave it empty, you start with the console. |
| `EksAccessEntry` | `Create` | Used only when you enter `EksClusterName`. `Create` creates the console's read permission (access entry) on that cluster, and `Existing` uses a permission that already exists (a cluster created with this console's installation wizard). |
| `CentralOptionsJson` | `[]` | With the default, Central management connects automatically to the cluster deployed by the installation wizard, and only saves settings. To apply saved settings to the cluster from the screen, enter `["--enable-live-writes"]`. You can also enter it later with a stack update. For details, see [Connection between Central management and the installation wizard deployment](CENTRAL_BINDING_en.md). |
| `MetricsSourceJson` | `{}` | With the default, the Prometheus deployed by the wizard is used. Enter a value only when you specify a different Prometheus Service directly. |
| `ArtifactUrl`, `ArtifactSha256` | The defaults entered in the release | The address of the code file to deploy and the SHA256 of that file. For a first installation, keep the values provided together. If the downloaded file differs from the SHA256, the installation stops. |
| `InstanceType` | `t3.large` | The size of the console server. Choose `t3.large` or `m5.large`. You set the node size of the monitoring EKS cluster later in the installation wizard. |
| `InstallerImageId` | Empty | If you leave it empty, the latest Amazon Linux 2023 image is selected at the first installation, and later updates keep that image. |
| `ApproverGroup` | `dbops-approver` | The name of the user group that can approve actions proposed by the AI. |
| `DomainName`, `CertificateArn` | Empty | Optional own console address. Leave both empty to use the CloudFront address (`https://<id>.cloudfront.net`). To use your own name, such as `console.example.com`, enter it in lower case in `DomainName`, and in `CertificateArn` the ARN of an issued ACM certificate **in us-east-1** that covers that name. Enter both or neither. With them, the console accepts only TLS 1.2 or later (`TLSv1.2_2021`). After `CREATE_COMPLETE`, create a DNS record (CNAME, or a Route 53 alias) from that name to the `DistributionDomainName` output; `ConsoleUrl` then shows your name. Without a domain, CloudFront applies its default security policy to the CloudFront address. You can also add or remove the domain later with a stack update. |
| `CreateApiGatewayAccountRole` | `true` | `true` creates the API Gateway CloudWatch Logs role and sets it as this Region's API Gateway account setting. This replaces a role set before, and the role remains after the stack is deleted. Choose `false` to keep a setting that already exists in the account. API access logging is always on, so with `false` the Region must already have that role set, or the stack fails at the API stage. |

## 6. Create the stack and confirm completion

1. Click **Next** to go to the stack options page. Keep the defaults unless you have other requirements. At the bottom of the page, select the check box that acknowledges that the template can create named IAM resources, and click **Next**.
2. On the review page, check the account and Region, `EnvName`, `AdminEmail`, `AllowedCidrs`, and the network choice, and click **Submit**.
3. Watch the progress on the **Events** tab of the stack, and wait until the stack status becomes **`CREATE_COMPLETE`**.
4. On the **Outputs** tab, copy **`ConsoleUrl`** and open it in a new browser tab. `UserPoolId`, `InstanceId`, and `ArtifactBucket` are also used later for user management, checking the host, and cleanup after deletion.

This process includes the network, the web access path, installing the host tools and starting the services, and preparing the initial administrator. An installation that creates a new network takes about 15 minutes. The stack becomes `CREATE_COMPLETE` only after it confirms that the three modules of the console respond. Do not conclude that web access is ready from an event that says one particular resource is complete.

If `CREATE_FAILED` or `ROLLBACK_*` is shown, check the status reason of the resource that failed first in the events. For example, for a network validation failure check the VPC and subnet inputs, and for an administrator preparation failure check the reason of that Cognito preparation step. The log of the host preparation process is kept in `/var/log/dbops-unified-bootstrap.log` on the console host. Do not conclude that the installation is complete just by opening the output address of a failed stack. When you delete a failed stack too, the resources in the table in [section 11](#11-delete-the-installation) that were already created (console host, security groups, user pool, bucket, secret) remain, so clean them up as well.

## 7. Sign in to the unified console

1. Open `ConsoleUrl` from the stack outputs.
2. On the sign-in page, enter the user name **`admin`** and the `AdminPassword` value that you entered yourself when you created the stack.
3. When the page for setting a new password appears, enter a password of 12 or more characters that includes uppercase letters, lowercase letters, digits, and symbols. From then on, sign in with this new password.
4. After you sign in, the **Operations workspace** opens. In the left menu, check the **Install · deploy**, **AI incident response**, and **Central management** groups.
5. Open **Installation overview** and check that the AWS account and Region are the account and Region you just deployed to.
6. Check **Tools on this host**. This table shows whether the deployment commands are ready on the console server created in AWS, not on your PC.

The installation history of a new console is empty. Before you deploy the AI stack, the **AI incident response** card in the Operations workspace shows "Awaiting AI stack deployment". Before the base deployment, Central management shows "Managed target: none yet (before the base deployment)", and actual metric queries are not connected.

Choose the screen language, Korean or English, in the language menu (the globe icon) at the top right. It is Korean at first, and the language you choose is saved in the browser.

When you have confirmed sign-in and screen navigation yourself, the console access step is finished. Completion of the monitoring deployment and success of an AI investigation are each confirmed in the following steps. An administrator password and group permissions that you change later are kept when you update to a new release.

### If the temporary password has expired

If 30 days pass before the first sign-in, the sign-in page shows a notice that the temporary password has expired. You do not need to create the stack again. In CloudShell in the AWS console, set the temporary password again with `UserPoolId` from the stack outputs.

```bash
aws cognito-idp admin-set-user-password --user-pool-id <UserPoolId> --username admin --password '<new temporary password>' --no-permanent
```

When you sign in with the value you set, the page for setting a new password appears again. Changing the `AdminPassword` parameter of the stack later does not change the password of the account that was already created.

### If a 403 is shown before sign-in

If `403 Forbidden: this IP is not in the allow list` is followed by your current IP, CloudFront did not find that IP in the allow list. Compare the IP shown on the page with the stack's `AllowedCidrs`. Check the access IP setting instead of changing the password.

1. On the PC that will access the console, check the public IPv4 address again.
2. In the AWS console, select the existing CloudFormation stack and, in **Update stack**, choose to use the current template as it is.
3. Change **`AllowedCidrs`** to the `/32` of the current IP or to a trusted egress IP range. If there are existing ranges you will keep using, keep them together, separated by commas.
4. Keep the other parameters, complete the review and the IAM acknowledgement, and run the update. Do not change `NetworkMode` or the VPC and subnets to change the access IP.
5. When it becomes **`UPDATE_COMPLETE`**, refresh the existing `ConsoleUrl`.

If `AccessDenied` in the AWS console or in the CloudFormation events shows a denied AWS action such as `iam:*`, it is a permission problem of that AWS role. Distinguish it from the IP block message before sign-in above, and check the role and action shown in the error.

## 8. Deploy monitoring with the installation wizard

1. Open **Install · deploy → Base deployment wizard** in the left menu.
2. In **Basic information**, check the project name, the AWS account, and the Region.
3. In **EKS cluster**, select **Create new** or **Use an existing cluster**. For a new cluster, select the Kubernetes version, the node instance type, the node count (minimum / desired / maximum), the VPC, and two or more private subnets in different Availability Zones.
4. In **DBs to monitor**, choose the target DBs and specify the monitoring account and the password secret (Secrets Manager) for each DB. If there is no account for connecting to a DB, create it first on the **Create monitoring accounts** screen.
5. In **Network · options**, check the DB security groups, the communication path between EKS and the DBs, and the collection method. For the metrics backend, select **Inside EKS (default)** or **AWS managed (AMP + AMG)**. The managed configuration requires IAM Identity Center and the selection of an administrator group. In the inside-EKS configuration, if you leave **Metric mirror for AI incident response** on (the default for a new installation), the DB metrics are also sent to an Amazon Managed Service for Prometheus workspace. AI investigation and automatic threshold analysis read metrics from this workspace, and AMP charges are added. Turn it off if you do not use AI incident response.
6. In **Review and deploy**, read the settings and the pre-deployment check results, and run **Validate deployment settings**. After you resolve the errors shown, click **Deploy** and enter the project name in the confirmation dialog.
7. On the job screen, check the log and the completion status. Distinguish the state where only validation succeeded from the state where the actual deployment is complete.
8. In **Installations · add-on status**, select that installation and check EKS, the installed add-ons, and the results of recent jobs.

Right after the deployment, while the collector Pods are getting ready, **Installations** shows "In progress" and `Pods starting N/M`. A Pod that was created less than 10 minutes ago is not shown as a problem unless it keeps failing. Refresh after a while and check that it becomes "Healthy".

The console host's VPC is the initial value of the wizard. To deploy monitoring to a different VPC, select that VPC and its subnets in the wizard and prepare the connection between EKS and the DBs. You do not need to change the CloudFormation network inputs of the console host.

The features you turn on after the base deployment are in the submenu under **Add-ons**, one screen per add-on.

| Add-on | What it does |
|---|---|
| Custom metrics grade | For each DB, you choose the custom query scope and interval by grade: gold, silver, bronze, or none. |
| Central sync | A CronJob propagates changes to the query files to the collectors. Included in the base deployment. |
| Network connectivity | Adds EKS inbound rules to the DB security groups and, if a DB is in a different VPC, creates peering and routes. |
| Auto-discovery | Finds DBs periodically with the AWS APIs and attaches collectors automatically. Off by default. |
| Daily change report collector | Collects and compares DB parameter and schema changes once a day and reports them by email (SNS). Off by default. |
| Multi-account | Views the DBs of multiple accounts from a single Hub account through read-only roles. You create the roles in the target accounts with the template downloaded from the screen, then save the account settings, verify access, and apply them to auto-discovery. |
| Application Signals (app instrumentation) | Installs the CloudWatch Observability add-on on the app cluster. After that, you register apps in **App registration (Application Signals)**. |

## 9. Connect Central management and the AI

These are the next things to do after you install monitoring.

| Area | What to do next |
|---|---|
| Central management | When the base deployment finishes, it connects automatically to that deployment's cluster and metric store. There is nothing to configure separately. You change settings in the order Create change draft → Approve change draft → Save approved configuration, and the **Apply approved change to operations** button, which publishes the saved configuration to the cluster, appears when you put `["--enable-live-writes"]` in the stack's `CentralOptionsJson`. Follow [Connection between Central management and the installation wizard deployment](CENTRAL_BINDING_en.md). |
| AI incident response | Deploy it with the deployment wizard (Target DBs → Network · metrics → Approval · notifications → Review and deploy) in **AI incident response → AI stack deployment**. One job creates six stacks in order (`<EnvName>-ai-deployer`, `-bootstrap`, `-gateway`, `-harness`, `-executor`, `-workflow`), and if you turn on **Service investigation (optional)**, the `<EnvName>-appsignals-mcp` stack is added. When the deployment finishes, the console connects to the AI on the spot. Deployment and removal require the `dbops-installers` group. Follow [Deploy the AI stack from the unified console](../../ai-agent/AI_STACK_DEPLOYER_en.md). |

In step 1 of the AI stack deployment wizard, you choose how the investigation targets are set. If you choose **DBs monitored by this console**, the AI investigates the DBs registered for monitoring in Install · deploy and the DBs that auto-discovery attached collectors to, and when you add or remove monitored targets, the investigation targets follow without redeploying the AI stack. DBs in other accounts or other Regions are left out of the investigation targets even if they are monitored. **DBs whose names start with the prefix (legacy method)** has you choose one DB per engine and investigates the DBs whose names start with the same prefix.

The "AI agent" add-on of the installer is the earlier method of specifying an AgentCore Runtime ARN directly, and it does not appear in the unified console menu. After the AI is connected, check actual DB queries and the result of a manual investigation separately.

## 10. Update to a new release

Before you update, check on the **Deployment job history** and **AI stack deployment** screens that all running installation, add-on, cleanup, and AI stack jobs have finished. Jobs in progress are interrupted when the console service restarts. The following procedure is how to apply a new release to an existing stack created with this guide.

1. Download the `quick-create.json` of the new release.
2. Open the file in a text editor and check **the `Default` values of the two items `ArtifactUrl` and `ArtifactSha256`** under `Parameters`. Take both values from the same new release. Do not modify the file contents.
3. In CloudFormation, select **the existing console stack**, and upload the new file with **Update stack → Make a direct update → Replace existing template → Upload a template file**.
4. On the parameters page, keep the existing settings. In particular, do not change `EnvName`, `NetworkMode`, or the host VPC and subnets. Keep **Use existing value** for `AdminPassword` too. Even though the new template has no default password, the administrator password of the existing stack is not affected.
5. **Change the values of the two items above to the values of the new release that you checked in step 2.** Even if you upload the new template, the previous values remain in the parameters of the existing stack, so the stack does not change to the new release unless you change them yourself. Do not mix them with values from another release.
6. Review the changes. `ConsoleInstance` is shown as modified every time because the boot script contains the release address, and its replacement is shown as `Conditional`. This is not a host replacement but **a single stop and restart**. If any resource shows replacement as `True` or a user pool replacement is shown, do not run the update, and check that the existing inputs were kept. An `ApiDeployment<12 hex characters>` resource (type `AWS::ApiGateway::Deployment`) shown as **Remove**, together with a new one shown as **Add**, is expected when the release changes the API methods: it is the previous API snapshot. The release that first requires the CloudFront API key also adds `OriginApiKey`, `OriginUsagePlan` and `OriginUsagePlanKey`, and removes `ApiDeployment74b0a93d04e9`.
7. Complete the IAM acknowledgement and run the update. After it becomes **`UPDATE_COMPLETE`**, refresh the existing `ConsoleUrl` and sign in.
8. Check that the installation history and add-on status, the Central management settings, and the existing user permissions were kept.

During the update, you cannot access the console for the 1–2 minutes while the host and the console service restart. In the update that first requires the CloudFront API key, requests can also get a `403` for a few seconds between the API stage switch and the API key registration; CloudFront starts sending the key before the stage switches. The wizard settings and the job history are kept after the restart. Sign-in sessions are dropped when the service restarts, so sign in again. The first-boot script of the host does not run again, so changes that are only in the boot script are not applied to an existing host.

A stack update sends a command to the host to apply the release, and waits until that application succeeds (up to 20 minutes). The host downloads the file from `ArtifactUrl`, checks its SHA256, stores it in the release cache bucket, and then runs the updater. The updater checks the file list, stops the services, and replaces the code. The installation settings, job history, ownership records, and the Central management workspace are in a different location from the code, so they remain as they are. If the application fails, the previous code and settings are restored and a failure result is recorded. Restoring the code does not roll back create or change operations that already ran in AWS.

A stack update that changes only settings parameters that are not code, such as `CentralOptionsJson`, is also applied through the same path. In this case, the code is left as it is, the host settings are generated again, and the services are restarted.

An update does not create the `admin` account again or reset changed passwords and group permissions to their initial values. The same is true if you change the `AdminPassword` parameter; you sign in with the current password that you set at your first sign-in. Changes to the network or to the console identifier are rejected, so when you move to a different location, plan a new installation and a state migration separately.

## 11. Delete the installation

Clean up **what you created from the console first**, before the console stack. If you delete the stack first, the path to the installation records and the cleanup feature is gone.

1. If you deployed the AI stack, delete it first with **Remove** in **AI incident response → AI stack deployment**.
2. If you installed the Application Signals add-on, delete it with **Remove** on that add-on's screen. You must delete it separately from the base pipeline cleanup.
3. In **Install · deploy → Resource cleanup**, check what will be deleted with **View cleanup plan**, and with **Run cleanup** clean up the collection pipeline and the security group rules, peering, and IAM roles that the base deployment created. The inside-EKS configuration deletes the collectors, Prometheus, Grafana, and the AMP metric mirror for AI; the managed configuration also deletes AMP and AMG (you can choose to keep the AMP workspace). An EKS cluster created with the installation wizard is deleted together when you select **Also delete the EKS cluster created by the installation wizard**. In **Deployment job history**, check that the job ended successfully. This job does not delete business DBs, the monitoring accounts created in the DBs, or their password secrets.
4. In CloudFormation, select the console stack, click **Delete stack**, and confirm `DELETE_COMPLETE`.
5. Even after the stack is deleted, the resources below remain, to protect the installation state and the sign-in accounts. If you no longer use them, delete them yourself. **The console host (EC2), the NAT gateway, and the Elastic IP keep incurring charges for as long as they remain.**

| What remains | Deletion order and notes |
|---|---|
| Console host EC2 and disk | Terminate the instance named `<EnvName>-console-web` (stack output `InstanceId`), then delete the remaining EBS volume (50 GiB). Terminating the instance does not delete the volume. The volume contains the installation settings and the job history. |
| Two security groups | Delete the group for the host first, then the group for the internal load balancer. If the order is reversed, the deletion fails because of the reference. |
| Newly created network (when `NetworkMode=New`) | In the VPC named `<stack name>-vpc`, delete in this order: NAT gateway → Elastic IP → subnets and route tables → internet gateway → VPC. |
| Release cache bucket | The bucket in the stack output `ArtifactBucket`. Versioning is enabled, so empty all versions and then delete it. |
| Cognito user pool | The pool named `<EnvName>-console` (stack output `UserPoolId`). If you delete it, all console sign-in accounts are removed. |
| CloudFront origin secret | Delete it in Secrets Manager. |

Do not use this procedure to stop only the console for a while without deleting the stack. A cleanup procedure that you follow along with the screens is in chapter 8 of the workshop guide (`unified-console/workshop`).
