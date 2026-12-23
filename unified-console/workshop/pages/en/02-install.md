# 2. Install monitoring

In this chapter, you use the **Install · deploy** menu to create a read-only monitoring account for each DB and deploy the EKS collection environment with the wizard. When the deployment finishes, a collector (exporter) reads metrics from each selected DB, and Prometheus and Grafana run in the same EKS.

## 2-1. Create monitoring accounts

The collectors connect to the DBs with a read-only account. This screen creates that account and puts its password in Secrets Manager. The AI in chapters 4–5 also uses this account when it diagnoses a DB (for a DB that gets an action account in chapter 4, it uses the AI-only account created along with it).

On PostgreSQL 14 and later, it also grants the account the `pg_read_all_data` role and creates the `pg_stat_statements` extension. The AI needs these to read table statistics, execution plans and query statistics.

If you already have a monitoring account and a secret that you created yourself, you can skip this step and collection still works. However, to use AI diagnosis on PostgreSQL as well, you must grant `pg_read_all_data` to that account and create the `pg_stat_statements` extension yourself.

Open **Install · deploy → Create monitoring accounts**. Choose the target DB in **DB**, and **Administrator account** is filled in. Enter that DB's administrator (master) password in **Administrator password** and click **Create accounts**. Leave the other fields as they are. Repeat once for each DB you want to monitor.

If you stored the administrator password in Secrets Manager, open that secret in **Secrets Manager** in the AWS console and click **Retrieve secret value** to see the `password` value.

- The administrator password is used only for this run and is not saved or logged.
- The account that is created is named `monitor`. The console generates a random password and puts it in Secrets Manager under `db-monitoring/<DB identifier>/monitor`.
- If a secret with the same name already exists, it stops without overwriting. In that case, change the **Secrets Manager name** field to a different name and run it again, or choose the existing secret as it is in the wizard in 2-4.
- SQL Server is an exception. Even if the secret already exists, it does not stop, and it registers the account again in every user database that exists now. If you add a database to SQL Server later, run this screen once more with the same values. Metrics for that database then appear too.
- The same account information is also saved to `/db-monitoring/<DB identifier>/credentials`. This is the secret that auto-discovery in 3-5 reads.
- The list shows only MySQL, PostgreSQL and SQL Server. Prepare the accounts for Oracle and ElastiCache yourself.
- The console host must be able to connect to the DB port (the security group rule you added in 1-4). If it cannot connect, no account is created, and the job log tells you what to check.

![Create monitoring accounts screen](../assets/02-acct-1-form.png)

The job screen opens and shows the log. It is done when, after a few seconds, **Status** becomes **Succeeded** and the log has a `Saved to Secrets Manager: db-monitoring/…` line. You use this account name and secret name in the wizard in 2-4. For SQL Server, `(normal on RDS)` and `0 user databases registered` in the job log are normal if there are no user databases yet. Click **Create more monitoring accounts** if there are more DBs, or **Back to the base deployment wizard** when you have created them all.

![Result of the monitoring account job](../assets/02-acct-2-job.png)

## 2-2. Wizard step 1 — Basic information

Open **Install · deploy → Base deployment wizard**. **Project name** is the name of this monitoring installation (2–32 characters of lowercase letters, numbers and hyphens). You can keep the default `db-monitoring`; the screens in this guide show an example changed to `lab-mon`. It is a different value from EnvName (`dbops-lab`) in chapter 1. You type this name again later to confirm deployment and add-on jobs, and it appears as "Installation name" on the installations screen. The account and Region are filled in with the console host's values. Click **Next**.

![Wizard step 1, basic information](../assets/02-wiz-1-basic.png)

## 2-3. Wizard step 2 — EKS cluster

Decide which EKS runs the collectors. Choose **Create new**. **Cluster name** is filled in with `db-monitoring-eks`. You can keep it; the screens in this guide show an example changed to `lab-mon-eks`. Leave Kubernetes version, Node instance type and Node count (minimum / desired / maximum) as they are.

**Network** is the VPC and private subnets where EKS is installed. The VPC of the console host and two private subnets are preselected. Leave them as they are, because you chose the same VPC as the DBs in 1-4. If you choose a different VPC, it must have at least 2 private subnets that reach the internet through NAT and are in different Availability Zones, and you must also turn on **create VPC peering** in 2-5.

To install on an EKS that already exists, choose **Use an existing cluster**. In this case only the namespace `db-monitoring` is created, and the cleanup in chapter 8 does not delete the cluster either.

![Wizard step 2, EKS cluster and network](../assets/02-wiz-2-eks.png)

## 2-4. Wizard step 3 — DBs to monitor

In the **Discovered DBs** table, select the DBs to monitor. Input fields appear below for each selected DB.

| Field | Value to enter |
| --- | --- |
| Name | The name shown in dashboards and metrics. It is filled in with the DB identifier. Do not change it, because the AI in chapter 4 uses this name as the DB identifier. |
| Monitoring account | Filled in with `monitor`. This is the account you created in 2-1. |
| Password secret | Choose the secret you created in 2-1 (`db-monitoring/<DB identifier>/monitor`). If the name that matches the selected DB is already chosen, leave it. The list also shows the other secrets in the account, so check the name, and do not choose `/db-monitoring/<DB identifier>/credentials`, which starts with `/` (it is the secret for auto-discovery). |
| Target DBs (optional) | This field exists only for SQL Server. Leave it empty. Fill it in only when you want to specify the database that the collector connects to first. |
| Grade | Leave **Default grade** as it is. It follows the default grade that you set in 2-5. |

Fill in each DB the same way, then click **Next**.

If you select ElastiCache, there is no Monitoring account field and you choose only **AUTH token secret (optional)**. DynamoDB is included with the switch below the table, and CloudWatch metric collection must be turned on in step 4.

![Wizard step 3, DB selection and monitoring accounts](../assets/02-wiz-3-db.png)

## 2-5. Wizard step 4 — Network · options

| Group | Details |
| --- | --- |
| DB access | Filled in with the security groups of the selected DBs. Leave it as it is. The deployment job automatically adds inbound rules for the DB ports from EKS to these security groups. Turn on **create VPC peering** only when the DBs are in another VPC. |
| Metrics backend | Leave **Inside EKS (default)** as it is. This option installs Prometheus, Alertmanager and Grafana in the same EKS. **AWS managed (AMP + AMG)** can be used only if you have IAM Identity Center. Leave the retention period and the Prometheus disk size as they are too. |
| **Metric mirror for AI incident response** inside Metrics backend | It is on from the start. Do not turn it off. The AI reads metrics from Amazon Managed Service for Prometheus (AMP), and this switch also sends the Prometheus metrics in EKS to AMP. AMP charges are added. |
| Collection | Leave it as it is. These are Exporter HA (2 collectors per DB), the default custom metrics grade and the CloudWatch metric collection mode. |
| Alerts · dashboard permissions | You can leave it empty. If you enter an alert email, an SNS subscription confirmation email arrives, and you receive alerts only after you click the link in that email. |

Just check the three red boxes in the screen below, then click **Next**.

![Wizard step 4, network and options](../assets/02-wiz-4-options.png)

## 2-6. Wizard step 5 — Review and deploy

The settings file to be created (`config.yaml`) is shown in the **Deployment settings** box. First click **Validate deployment settings** in the **Configured** box. Validation only checks the settings and prerequisites and does not create AWS resources. It finishes in a few seconds.

![Wizard step 5, review](../assets/02-wiz-5-review.png)

When the validation job is **Succeeded** and you see `Dry run complete. Configuration is valid.` at the end of the log, click **Back to the base deployment wizard**. You return directly to the review step of the wizard. If it fails, fix the errors in the log and validate again.

![Result of the validation job and the back button](../assets/02-wiz-6-dryrun.png)

## 2-7. Deploy

In the review step, click **Deploy**. The confirmation dialog shows the resources to be created and a note about charges. The **Deploy** button is enabled only after you type the project name (`lab-mon`) yourself.

![Deployment confirmation dialog](../assets/02-wiz-7-confirm.png)

On the job screen, the log proceeds in the order EKS creation → node creation → installation of the collectors, Prometheus and Grafana. The job continues even if you close the browser, and you can open it again from **Deployment job history**. Do not start another deployment or add-on job until this job finishes. `WARNING: Pod Security Policy …`, `This chart is deprecated` and early `target scrape failures` lines in the middle of the log do not mean that the deployment failed. After it finishes, check the ✅ marks of the collection path verification.

![Deployment job in progress](../assets/02-wiz-8-running.png)

A deployment that creates a new EKS takes about 21–25 minutes (15–20 minutes of that to create the EKS cluster; 21 min 23 s to 25 min 3 s in total with 3 DBs and 3 nodes, measured over 9 runs). When **Status** changes to **Succeeded**, look at the `Collection path verification` section at the very end of the log. Collection may not work even when the deployment succeeds, so check that each engine has a `✅ … (N series, all up to date)` line. On success, the **Last step** field shows **Done**.

If **Status** is **Failed** or an engine has no ✅, see "Base deployment fails" and "The deployment succeeded but there are no metrics" in 7-6.

![Deployment job in the succeeded state](../assets/02-wiz-9-done.png)

Below is the very end of the log.

![Collection path verification at the end of the log](../assets/02-wiz-9b-verify.png)

Click **Check installations** to open the **Installations · add-on status** screen.

## 2-8. Check the installation result

**Installations · add-on status** lists the installations you deployed. For a few minutes right after the deployment finishes, the collector Pods are restarting, so **Current status** may show "In progress" (for example, Pods starting 13/14). Click **Refresh** a few minutes later and it changes to "Healthy". If a Pod is still not ready 10 minutes after it was created, or keeps failing, the status shows "Has problems". In that case, check which Pod it is on the **View details → Base configuration** tab and see 7-6.

![Installations list](../assets/02-inst-2-list.png)

Click the installation name or **View details** to open the details screen. On the four tabs, check this installation's add-ons, base configuration (DBs and Pods), apps and services, and job history. With the buttons at the top, you can go directly to add-on management for this installation (chapter 3) and to the app registration screen.

![Add-ons tab of the installation details](../assets/02-inst-3-detail.png)

In the left menu, open **Install · deploy → Installation overview**. This screen brings the deployment status together. Check that EKS is `ACTIVE` and that, in the **Collector Pods** table, each DB has 2 exporter Pods that are `Running`. If **AMP metric mirror for AI** shows a workspace ID, the metrics that the AI stack in chapter 4 uses are ready.

![Deployment status and collector Pods in the installation overview](../assets/02-inst-1-overview.png)

## 2-9. Open Grafana (optional)

Grafana is installed as a service inside EKS and is not exposed externally. The address of the unified console is not the Grafana address. To view the dashboards, forward a port from your PC through the console host. Only this step requires **AWS CLI v2**, the **Session Manager plugin** and credentials for this account on your PC. If you do not have them ready, you can skip this step without affecting the later labs.

1. Download [open-grafana.sh]({{FILES}}/open-grafana.sh).
2. In **Installation overview**, the `Open Grafana` line under the deployment status has a command with this host's instance ID filled in. Run it in a terminal on your PC with `bash` in front. Use the terminal on macOS and Linux, and Git Bash or WSL on Windows. Python does not need to be installed on the PC, but AWS CLI v2 and the Session Manager plugin must be runnable in that terminal.

```bash
bash open-grafana.sh <console host instance ID> ap-northeast-2 3000 --password
```

3. The terminal prints a line that starts with `admin password` and `Grafana: http://127.0.0.1:3000`, and the browser opens. If the browser does not open automatically, open the printed `http://127.0.0.1:3000` yourself. The connection works only while the terminal stays open.
4. Log in with `admin` in **Email or username** and the printed password in **Password**. The password remains in the command history, so we recommend changing it in Grafana after you log in.

![Grafana login screen](../assets/02-graf-1-login.png)

**Dashboards** has 9 per-engine dashboards installed. Open the dashboard of an engine that you monitor.

![List of installed dashboards](../assets/02-graf-2-dashboards.png)

If the graphs show recent values, everything from collection to the dashboards is connected. **No data** means that there is no data in the selected time range; it does not mean that the DB is healthy or that the value is 0.

![PostgreSQL dashboard](../assets/02-graf-3-dashboard.png)
