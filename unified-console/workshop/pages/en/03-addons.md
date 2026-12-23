# 3. Add-ons and app registration

Add-ons are optional extensions that you enable on top of the base deployment. In the left menu, under **Install · deploy → Add-ons**, the 7 add-ons are listed as submenu items, and each add-on has its own screen.

You do not have to do all of them. You can try 3-2, 3-3 and 3-5 or skip them. Just read 3-4 and 3-6. **3-7 to 3-9 (Application Signals and app registration) are required if you want to investigate application services in chapter 5 (5-9, 5-10).**

## 3-1. How to read the add-on screens

Click **Add-ons** to see the add-on list. Click a name in the list, or choose an add-on from the submenu on the left, to open that add-on's screen. The **Method** column of the list shows the method of each add-on.

- **Configure, then redeploy**: After you change a setting, all of the base deployment settings are applied again to the current installation. Settings that you change in the wizard (Custom metrics grade, Network connectivity) are applied with **Apply changes** in step 5 of the wizard, and settings that you change on an add-on screen (Auto-discovery, Daily change report collector) are applied with **Apply saved settings** on that screen. Both buttons run the same job. Multi-account also uses this method, but click the buttons on its screen in the order described in 3-5.
- **Run from the console**: Clicking a button runs the job right away (Central sync, Application Signals).

The list and each screen show the status (On, Off or Verified; **Preparing** for a few minutes while collectors are still starting right after a deployment, as in the first row of the screen below), and you can view the result of the last run again from the **Last job** column of the list or the **Last job and log** link on the screen. The same information also appears as a table on the **Add-ons** tab after you click an installation name in **Install · deploy → Installations · add-on status**.

![Add-on list and the submenu on the left](../assets/03-addon-0-all.png)

## 3-2. Custom metrics grade

Set a grade for each DB to choose how many custom queries are collected. `gold` collects the most, `silver` and `bronze` collect progressively less, and `none` collects only the basic metrics. You change the grade in the wizard and apply it right away in the last step of the wizard.

1. On the **Custom metrics grade** screen, click **Configure in the installation wizard**. The wizard from chapter 2 opens at step 1 with the saved values. Click **Next** twice to go to step 3 (DBs to monitor). Choose the **Grade** of the DB you want to change. The screen below shows `labdb-mssql` changed to `silver`.

![Changing a DB grade in step 3 of the wizard](../assets/03-grade-1-wizard.png)

2. Click **Next** two more times to go to step 5. Because a base installation already exists, the step is named **Review and apply changes** and the button at the bottom right is **Apply changes** (it was **Deploy** when you first installed in chapter 2).
3. Click **Apply changes**. In the confirmation dialog, enter the project name and click **Apply**.

![Apply changes in step 5 of the wizard](../assets/03-grade-2-apply.png)

4. After 4–6 minutes, when the job shows **Succeeded**, the collectors have been reconfigured with the new grade (measured range 4 min 5 s to 5 min 30 s, 9 runs). This job applies all of the wizard settings to the current installation again and rechecks the DB connections and metrics. Click **Back to add-ons** on the job screen to return to the add-on list.

![Result of the Apply saved settings job](../assets/03-grade-4-job.png)

> **Apply saved settings** on the add-on screen runs the same job as **Apply changes**. Use it to apply the saved settings again without opening the wizard.

> If you run **Apply changes** or **Apply saved settings** after you used **Apply to operations** for collection intervals or collection scripts in chapter 6, the collectors' common settings return to the wizard defaults. You must apply what you applied in chapter 6 again with a new change draft (see the note at the end of 6-5). If you follow this workshop in order, chapter 3 comes before chapter 6, so this does not apply.

## 3-3. Central sync

When you change collection queries in Central management in chapter 6, a CronJob in EKS delivers the change to the collectors every 10 minutes. This feature is included in the base deployment, so you do not install it separately. On the **Central sync** screen, **Check status** only reads whether the change has been delivered to each collector, and **Sync now** delivers it right away without waiting 10 minutes.

![Central sync screen](../assets/03-addon-2-sync.png)

Click **Check status**, and the job screen shows the result for each engine in the log. If `STATUS` is `synced` for every collector, everything is normal.

![Central sync Check status job](../assets/03-sync-1-job.png)

## 3-4. Network connectivity

This feature adds inbound rules from EKS to the DB security groups and, if a DB is in another VPC, creates peering and routes. It was already applied by the base deployment, so the status on the **Network connectivity** screen is **Verified**. To change the security groups or peering, click **Configure in the installation wizard**, edit step 4, and then click **Apply changes** in step 5.

![Network connectivity screen](../assets/03-addon-3-network.png)

## 3-5. Auto-discovery and Multi-account

Both add-ons are optional exercises. Multi-account requires a second AWS account and network connectivity to the DBs in that account.

**Auto-discovery** finds DBs through the AWS API every 5 minutes and attaches collectors to them automatically. It finds every DB of the selected engines in the account and Region, and collects only from those that have a `/db-monitoring/<DB identifier>/credentials` secret in Secrets Manager. DBs without the secret are skipped and shown in the **DBs not collected because they have no credentials secret** list on the screen. Applying the settings does not fail even if the account also contains DBs without the secret.

1. On the **Auto-discovery** screen, click **Prepare image automatically**. Auto-discovery is a job that runs inside EKS every 5 minutes, and the "image" here is the container image that runs that job. This button builds the image on the console host and pushes it to this account's ECR (the `<project name>/discovery-tools` repository). After about 1 minute, when the job shows **Succeeded**, click **Back to add-ons**. You return to the Auto-discovery screen, and the **Image** field is filled in with a value that ends with `…@sha256:…`.
2. In **DB engines to discover**, `mysql` and `postgresql` are selected. Keep only the engines you want to find. Turn on **Enable** and click **Save settings**, then click **Apply saved settings** and enter the project name in the confirmation dialog. Leave **Automatically clean up collectors of deleted DBs** on. This feature deletes a collector when it confirms twice in a row that the DB was deleted in AWS. The apply job takes about 5–7 minutes (measured range 4 min 47 s to 6 min 36 s, 9 runs).
3. To add a new DB to collection, create an account for that DB in **Create monitoring accounts** (2-1). The secret with the name above is stored when the account is created, so a collector is attached at the next discovery run. If you do not want to wait 5 minutes, click **Run discovery now**.
4. If you changed the password of a monitoring account, also change the value of that secret in Secrets Manager to the new password. The collector restarts with the new password at the next discovery run.
5. For a DB you do not want to collect from, simply do not create an account. To exclude a DB that has a secret, add the `monitoring=disabled` tag to that DB before a collector is attached. If you add the tag to a DB that is already being collected, the collector that is already attached stays.

The security group of a new DB must allow connections to the DB port from the subnets where the EKS nodes are. If they are blocked, the collector is created and its Pod looks healthy, but no metrics come in. In that case, **Central management → Management status** shows "Targets with failed collection exist". Even if an automatically discovered DB has such a collector, **Apply saved settings** and the base deployment do not fail. In the job's **Result**, the "Auto-discovery collector" item shows **Warning** and tells you which DB it is. In contrast, if a collector cannot connect to a DB that you registered yourself in the wizard, the job fails.

![Auto-discovery screen](../assets/03-addon-4-discovery.png)

This is the screen after you enable and apply it. The status changes to **On**. If the account has DBs that were skipped because they have no secret, the **DBs not collected because they have no credentials secret** list appears on the screen with their names.

![Auto-discovery screen after it is turned on](../assets/03-addon-4b-discovery-on.png)

Use **Multi-account** to collect from DBs in another AWS account (the target account) as well, from this one console. First enable and apply Auto-discovery, then follow the steps below.

1. On the **Multi-account** screen, click **Download CF template for target accounts** to download the `db-monitoring-target-role.yaml` file. This console's account ID and the name of the auto-discovery execution role are filled in as the parameter defaults.

![Multi-account screen](../assets/03-addon-5-multi.png)

2. In CloudFormation in the target account, create a stack from that file. Leave the parameters at their defaults and, as in 1-6, select the acknowledgement that IAM resources are created. When the stack reaches `CREATE_COMPLETE` (about 30 seconds), copy the `RoleArn` value from the **Outputs** tab.
3. On the Multi-account screen, in **Target account list (JSON)**, enter the target account ID, the role ARN you copied and the Region in the format of the example on the screen, and click **Save account settings**.

![Multi-account screen with the target account list entered](../assets/03-multi-1-accounts.png)

4. Click **Verify access**. After a few seconds, the job's **Result** shows `Target account lookup` as **Succeeded** (with the number of RDS DBs in that account and Region), and when you click **Back to add-ons**, the status on the screen has changed to **Verified**. Up to this point, this confirms only that the DB list of the target account can be read.

![Result of the Verify access job](../assets/03-multi-2-verify-job.png)

![Multi-account screen changed to Verified](../assets/03-multi-3-verified.png)

5. On the **Auto-discovery** screen, run **Apply saved settings** (about 5–7 minutes). Collectors are attached to the DBs in the target account only after this job finishes.

![Result of the Auto-discovery apply job after adding the target account](../assets/03-multi-4-apply-job.png)

To actually collect from the DBs in the target account, two things must be ready on the target account side.

- **Credentials secret**: The target account's Secrets Manager must have a `/db-monitoring/<DB identifier>/credentials` secret (JSON `username`, `password`). **Create monitoring accounts** (2-1) handles only the DBs in the account where this console is, so create the DB accounts and secrets of the target account yourself in that account. DBs without the secret are skipped and appear in the **DBs not collected because they have no credentials secret** list on the Auto-discovery screen. Once you create the secret, a collector is attached at the next discovery run.
- **Network**: The subnets where this EKS cluster's nodes are must be able to connect to the port of the DBs in the target account. Connect the two VPCs with VPC peering or Transit Gateway, add the other VPC's CIDR range to the route tables on both sides, and add an inbound rule for this EKS subnet range to the security group of the target DB. If the address ranges of the two VPCs overlap, they cannot be connected this way.

Below is the Auto-discovery screen when one DB in the target account (`tgtdb-mysql-1`) has no secret. Only that DB is skipped and the rest are collected. A DB in another account is shown with the account number after its name.

![List of DBs in the target account skipped because they have no secret](../assets/03-multi-5-skipped.png)

> **Note:** The steps above were verified in a configuration where two accounts in the same Region are connected with VPC peering. For a configuration where the target account is in another Region or is connected through Transit Gateway, verify it in a test account first before you apply it to a production account.

## 3-6. Daily change report collector

This add-on installs a collector that gathers changes to DB parameters and schemas once a day, compares them and reports them by email. In this workshop, you do not turn it on; just read about it. You see the screen where you set the report targets and recipients in 6-9.

AI incident response in the unified console (chapters 4–5) is installed not as an add-on but with **AI stack deployment** in chapter 4.

## 3-7. Install Application Signals

Application Signals collects the request count, latency, errors and call relationships of applications that run on EKS. In this section, click the buttons on the **Application Signals (app instrumentation)** screen in the order **Prepare cluster access → Install**. Open **Register apps** in 3-9, after you deploy the sample service in 3-8.

![Button order on the Application Signals screen](../assets/03-as-1-card.png)

Click **Prepare cluster access**, enter the project name in the confirmation dialog, and click **Run**. This job does three things for you. It registers the console host's role (the confirmation dialog calls it the "installer host role") with this EKS cluster, prepares the IAM OIDC provider, and adds a security group rule so that the console host can connect to the private API (443) of EKS. You do not need to change anything yourself.

![Prepare cluster access confirmation dialog](../assets/03-as-2-access-confirm.png)

After about 10 seconds, when every check item in the job's **Result** shows **Succeeded**, the preparation is done.

![Result of the Prepare cluster access job](../assets/03-as-3-access-job.png)

Click **Back to add-ons** on the job screen to return to the Application Signals screen, then click **Install**. It starts right away without a confirmation dialog. The job finishes after it confirms that the add-on is `ACTIVE` and the CloudWatch Agent is ready (about 1 minute).

![Result of the Application Signals install job](../assets/03-as-5-install-job.png)

When you return to the Application Signals screen, the status has changed to **On** and the status line shows `ACTIVE` and the version. You click the **Register apps** button in the screen below in 3-9.

![Application Signals screen after installation](../assets/03-addon-7-appsignals.png)

## 3-8. Deploy the sample service

App registration is the step that instruments apps already deployed on EKS. The base deployment creates only the monitoring programs, so deploy a sample service for the exercise. It is a small service in which `shop-web` calls `shop-api` and `shop-load` sends a request every 2 seconds. If you have your own app on this EKS cluster, skip this step.

The unified console has no terminal screen, so run the commands on the console host. In the AWS console, under **EC2 → Instances**, select the console host (`InstanceId` in the stack outputs) and click **Connect**. For the connection method, choose **SSM Session Manager** (the **Session Manager** tab on some screens) and click **Connect** again to open a browser terminal. **EC2 Instance Connect** is selected at first, but the console host has no public IP, so the **Connect** button is not enabled with that method.

In the terminal, first paste the one line that switches the user, and after the prompt changes to the `dbops` user, paste the second block. If you paste both at once, the second block does not run. **Replace the two lines between `▼` and `▲` with your own values.** You use the same Region and cluster name again when you delete the sample service in 8-1. The EKS cluster name is shown as `EKS <name>` under **Deployment status** in **Install · deploy → Installation overview** (`db-monitoring-eks` if you left the wizard's project name at the default `db-monitoring`).

```bash
sudo -u dbops -H bash
```

```bash
# ▼ Replace with your own values
export AWS_REGION=ap-northeast-2     # Region
EKS_CLUSTER=lab-mon-eks              # Name of the EKS cluster you created (or chose) in chapter 2
# ▲
export PATH=/usr/local/bin:$PATH AWS_DEFAULT_REGION=$AWS_REGION
export KUBECONFIG=$HOME/workshop-kubeconfig
aws eks update-kubeconfig --region $AWS_REGION --name $EKS_CLUSTER \
  --kubeconfig $KUBECONFIG --alias $EKS_CLUSTER
curl -fsSL {{FILES}}/shop-sample.yaml -o /tmp/shop-sample.yaml
kubectl apply -f /tmp/shop-sample.yaml
kubectl -n shop get pods
```

The address in the `curl` line is the sample service file on this workshop site. It is not the address of the unified console, so do not change it.

If the output of the last line shows Pods as `ContainerCreating`, run `kubectl -n shop get pods` again after about 30 seconds. When the `shop-api`, `shop-web` and `shop-load` Pods are all `Running`, go to the next step. `dbops` is the account that the console service uses. `aws eks update-kubeconfig` creates the connection settings for this EKS cluster in the workshop file that `KUBECONFIG` points to, and `kubectl` uses that file to connect to the cluster. If the cluster name is wrong, this command stops with `ResourceNotFoundException`, so correct the name and run it again.

## 3-9. App registration

Open **Install · deploy → App registration (Application Signals)**. The **Workloads** table lists the apps outside the system and monitoring namespaces. In **Language** for the app you want to register, choose the language that matches the app image. For the sample service, it is `Python`.

![Choosing the language of a workload](../assets/03-apps-1-language.png)

Click **Register** in that row.

![Register button after choosing the language](../assets/03-apps-2-register.png)

Click **Apply** in the confirmation dialog. The app's Pods are replaced one after another and the instrumentation SDK is injected. The app code is not changed.

![Change workload instrumentation confirmation dialog](../assets/03-apps-3-confirm.png)

After about 30 seconds, check in the job's **Result** that App rollout and SDK injection show **Succeeded**. Register `shop-web` the same way. `shop-load` is a tool that sends requests, so do not register it.

![Result of the app registration job](../assets/03-apps-4-job.png)

After a few minutes, refresh **Registered services**, and the services that received requests appear with the `eks:<cluster>/<namespace>` environment. This completes metric and trace collection. You set up these services as AI investigation targets in **Service investigation** in chapter 4.

To recheck the status of an app you already registered, click **Check again** in that row. To remove instrumentation, choose **Remove instrumentation** in **Language**, and when the button in that row changes to **Remove instrumentation**, click it.

![Workloads and registered services after app registration](../assets/03-apps-5-after.png)
