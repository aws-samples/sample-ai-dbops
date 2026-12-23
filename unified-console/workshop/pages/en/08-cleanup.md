# 8. Cleanup

Delete what you created in the lab **in the reverse order of creation**. If you delete the console stack first, you can no longer delete EKS and the AI stack from the screen, so keep to the order.

| Order | What to delete | Where |
| --- | --- | --- |
| 1 | AI automatic analysis, sample service, load generator | Central management screen, console host terminal |
| 2 | AI stack | AI incident response → AI stack deployment → Remove |
| 3 | Application Signals | Install · deploy → Add-ons → Application Signals (app instrumentation) |
| 4 | Monitoring (collectors, Prometheus, Grafana) and EKS | Install · deploy → Resource cleanup |
| 5 | Accounts and lab objects created in the DBs | Console host Session Manager (while the host IAM role exists) |
| 6 | Console stack | CloudFormation in the AWS console |
| 7 | Remaining resources | AWS console |

## 8-1. Turn off what you enabled in the lab

If you left AI automatic analysis on in 6-8, turn off **Use automatic analysis** in **Central management → AI analysis thresholds** and go through Create change draft → Approve change draft → Save approved configuration. After saving, the run status changes to **Stopped**.

Delete the sample service (3-8) and the lab tools (5-2) from the Session Manager terminal of the console host. Open a new terminal, run the user-switch line (`sudo -u dbops -H bash`) first, then paste the second block with your values and run the commands below. For the second block, use the one from 5-2 if you did 5-2, or the one from 3-8 if you did only 3-8. Run the first line if you did 3-8, and the second line if you did 5-2.

```bash
kubectl delete namespace shop
python3 scripts/integration/loadgen_setup.py remove $ARGS
```

The first line takes about 1 minute until `namespace "shop" deleted` is printed. The second line asks `Type REMOVE-LOADGEN to delete namespace workshop-load on <cluster>:`. Type `REMOVE-LOADGEN` and press Enter. It is done when `Deleted namespace workshop-load. Left in place: …` is printed (the same notice follows in Korean). Of the items the output lists as left in place, the PostgreSQL `workshop_07` schema and `workshop_loadgen` role are deleted in 8-5 together with the other lab accounts. The security group rule notice applies only if you used `--authorize-network` with `apply`; this lab does not use that option, so this tool added no rules. The rules for the EKS collectors that the base deployment added to the DBs are removed by the cleanup in 8-4, and the subnet CIDR rules you added yourself in 1-4 are deleted separately in 8-7.

## 8-2. Remove the AI stack

Click **Remove** in **AI incident response → AI stack deployment**. The removal screen shows **Pre-removal check**, **Deletion order**, **Permanently deleted** and **What remains** in advance. If a check has an error, you cannot start the removal (for example, when there is a running investigation or alarm auto-start is on). The investigation history and approval records are deleted together with the stack, so first save the reports you want to keep with **Download** in 5-6. Delete the DB accounts in the **What remains** list first in 8-5, and the rest in 8-7. Take a screenshot or write the list down.

![AI stack removal screen (upper part)](../assets/08-cl-1-ai-remove.png)

Click **Remove**, type the text shown in the confirmation dialog (for example, `delete dbops-lab`) exactly as shown, and then click **Remove**.

![AI stack removal confirmation dialog](../assets/08-cl-2-ai-confirm.png)

The job deletes the stacks one by one in the reverse order of deployment. It takes 33–36 minutes, and about 20 minutes of that is the step that deletes the foundation stack (bootstrap). Wait even if it seems to have stopped at that step for a long time.

When **Status** becomes **Succeeded**, the job screen shows "The AI stack removal is complete" and **Resources that were not deleted (clean up yourself)**. These are one S3 bucket and the accounts created in the DBs you chose in 4-2. Delete the DB accounts in 8-5 and the bucket in 8-7. When you click **Deployment status** in the upper right, the screen is back to "The AI stack is not deployed yet", and the same list is still shown under **Remaining resources**.

If the job ends as **Failed**, click **Remove** again on the **AI stack deployment** screen. It skips the stacks that are already deleted and continues with the remaining ones.

![Screen after the AI stack removal](../assets/08-cl-4-ai-removed.png)

## 8-3. Remove Application Signals

If you did not install Application Signals in 3-7, skip this step.

On the **Install · deploy → Add-ons → Application Signals (app instrumentation)** screen, click **Remove** and type the project name in the confirmation dialog. If the installation record of this add-on remains, the cleanup in the next step does not start, so remove it first.

![Remove button on the Application Signals screen](../assets/08-cl-5-as-card.png)

After about 30 seconds, if the job is **Succeeded**, go to the next step.

![Result of the Application Signals removal job](../assets/08-cl-6-as-job.png)

## 8-4. Clean up monitoring and EKS

Open **Install · deploy → Resource cleanup** (the screen title is "Cleanup"). If the EKS cluster was created by the wizard, **Also delete the EKS cluster created by the installation wizard** is shown and selected. If you installed on an existing cluster, this item is not shown and only the namespace `db-monitoring` is cleaned up. First, check what will be deleted with **View cleanup plan**. In the plan, items are shown as `(plan) … to be deleted`; nothing is actually deleted and no input is requested.

![Resource cleanup screen](../assets/08-cl-7-cleanup.png)

The log of the plan job lists what will be deleted. Nothing is deleted.

![Cleanup plan (dry-run) job](../assets/08-cl-8-dryrun.png)

Open **Resource cleanup** in the left menu again and click **Run cleanup**. Type the project name in the confirmation dialog.

![Confirmation dialog for running the cleanup](../assets/08-cl-9-cleanup-confirm.png)

The job deletes the collectors, Prometheus and Grafana, the IAM roles and security group rules created by this installation, the AMP metric mirror for AI, and EKS. It takes 13–20 minutes. The `Daily report kept (delete it yourself)` line at the end of the log applies only if you have ever enabled the daily change report collector (3-6). If you have not, the S3 bucket, KMS key and SNS topic listed on that line were not created, so there is nothing to delete. On success, **Last step: Done** and the end time are shown. **The DBs are not deleted.**

![Result of the cleanup job](../assets/08-cl-11-cleanup-done.png)

## 8-5. Delete the accounts created in the DBs

Do this **after the cleanup in 8-4 succeeds and before you delete the console stack in 8-6**. Deleting the stack also removes the console host's IAM role, so the host can no longer read the DB master secrets. If you terminate the host, there is also no longer a way to connect to the private DBs. If the DBs and the data used in the lab must remain, do not run this step and check with the owner first. **This block actually deletes the DB accounts and the tables in the `workshop_07` schema.**

In **EC2 → Instances**, select the console host that matches the `InstanceId` from 1-7 and write down the volume ID on the **Storage** tab (you need it to find the disk in 8-7). Then click **Connect**. For the connection method, choose **SSM Session Manager** (or the **Session Manager** tab, depending on the screen) and click **Connect** again to open a browser terminal. **EC2 Instance Connect** is selected at first, but the console host has no public IP address, so the **Connect** button is not enabled with that method. First, switch to the console service user with the following line.

```bash
sudo -u dbops -H bash
```

For each DB to clean up, replace the part from `▼` to `▲` in the values below with your own DB identifiers and master secret names. For an engine you are not cleaning up, leave its identifier and secret empty as `''` (select at least one engine). **If you did not create AI accounts in 4-2**, also leave both the read and action account names empty so that only the monitoring account is cleaned up. If you did, check the two names in 4-2 and enter them. If you investigated SQL Server, enter the SQL Server instance and master secret; if there is none, leave both values empty. The values are names only, and **passwords are not entered or printed on the screen.** If there are more DBs where AI accounts were created, run this separately for each of those DBs in the same way and check with the owner.

```bash
# ▼ Replace with your own values
DBOPS_REGION=ap-northeast-2
DBOPS_PG_CLUSTER=labdb-pg
DBOPS_PG_SECRET=labdb/postgresql/master
DBOPS_MYSQL_CLUSTER=labdb-mysql
DBOPS_MYSQL_SECRET=labdb/mysql/master
DBOPS_SQL_INSTANCE=labdb-mssql
DBOPS_SQL_SECRET=labdb/sqlserver/master
DBOPS_RO_USER=dbops_lab_ro
DBOPS_ACT_USER=dbops_lab_act
# ▲
export DBOPS_REGION DBOPS_PG_CLUSTER DBOPS_PG_SECRET DBOPS_MYSQL_CLUSTER DBOPS_MYSQL_SECRET DBOPS_SQL_INSTANCE DBOPS_SQL_SECRET DBOPS_RO_USER DBOPS_ACT_USER
CLEANUP_FILE=$(mktemp)
curl --proto =https --tlsv1.2 -fsSL {{FILES}}/cleanup-db-users.sh -o "$CLEANUP_FILE" && \
  printf "%s  %s\n" "{{CLEANUP_SHA256}}" "$CLEANUP_FILE" | sha256sum --check - && \
  DBOPS_DELETE=0 bash "$CLEANUP_FILE"
```

**Stop here**, check the list and the account owners, and decide with the DB administrator whether to actually delete. Do not run it if an account with the same name as a target is in use for another purpose. Enter the separate block below only if the list is correct and there are no DB objects to keep.

```bash
DBOPS_DELETE=1 bash "$CLEANUP_FILE"
```

This helper reads the master secrets with the host's AWS CLI and connects with `psql`, `dbops-mysql` and `sqlcmd`. **The first run only queries** and shows the candidate roles, schemas and tables for deletion. After you check the list and the DB identifiers, run it again with `DBOPS_DELETE=1` only if you are sure that the targets were created in this lab. Even on the rerun, it deletes only after you type `DELETE-DBOPS-USERS` yourself (the helper prints its messages in Korean; the line that contains `DELETE-DBOPS-USERS` is the one that waits for your input). If you type anything else, nothing is changed. Even after you type it, the helper runs the pre-checks below once more, so if the DB state has changed in the meantime and a check fails, it stops before making changes. For PostgreSQL, it first checks for unexpected schema objects, objects owned outside the schema, and role privileges (for 16 and later, admin privilege; for 15 and earlier, superuser or CREATEROLE privilege and that the target role is not a superuser). If the conditions are met, it cleans up `workshop_07.accounts` and the schema, and then runs `GRANT` → `REASSIGN OWNED` → `DROP OWNED` → `DROP ROLE` in a transaction per role. If the privilege check or `GRANT` fails, review the cause message with the DB owner and then run the same block again (if the privilege check fails, it stops before changing the DB). For MySQL, it deletes only the selected `%` host users with `DROP USER`. For SQL Server, it checks for `monitor` sessions and, if any are connected, **stops without terminating them automatically**. After the administrator clears the sessions and you run it again, it deletes the `monitor` user in the writable user DBs first and the login afterward. If the pre-check finds that a MySQL target account is the DEFINER of a view, routine, trigger or event, or that SQL Server has a connected `monitor` session, or if it fails to check the account in a read-only or offline user DB, **nothing is deleted on any engine**. If an error occurs while deleting the per-DB users in SQL Server, the login deletion is skipped. If an error occurs during deletion, some engines may already have been cleaned up, so review the cause with the DB owner, run the same block again, and check the remaining list. The master secrets and the existing DBs are not deleted. If this step ended with an error, do not go on to 8-6 until you have resolved the cause or decided to keep the DB accounts and objects. Once the stack is deleted, you cannot run this helper on the host again.

## 8-6. Delete the console stack

Once you delete the stack, you can no longer access the unified console. Check the following before you delete it.

- Check that the jobs in 8-2 to 8-4 all ended as **Succeeded**. If you delete the console stack first, you cannot delete EKS and the AI stack from the screen.
- Confirm that you finished the DB cleanup in 8-5 or decided to keep the DB accounts and objects. After the stack is deleted, the host IAM role is gone and the DB secrets cannot be read, so do not put off the DB cleanup.
- In **CloudFormation → Stacks** in the AWS console, click the console stack and write down the `InstanceId`, `UserPoolId` and `ArtifactBucket` values on the **Outputs** tab. You use them, together with the volume ID you wrote down in 8-5, to find the remaining resources in 8-7.

On the same screen, click **Delete stack**.

![Delete stack button of the console stack](../assets/08-cl-13-cfn-delete.png)

Type the stack name in the confirmation dialog (leave the **Express mode** check box as it is), click **Delete stack**, and wait until the stack disappears from the list. It takes about 5 minutes.

![Delete stack confirmation dialog](../assets/08-cl-14-cfn-delete-confirm.png)

## 8-7. Remaining resources

Even after all of the above, the items below are not deleted. Delete them yourself in the AWS console. Delete them in order from the top of the table.

> **The console host (EC2) is not terminated when the stack is deleted and keeps running.** It is a resource left in place on purpose to protect the installation state and the sign-in accounts. If you no longer use it, be sure to delete it yourself. It incurs charges for as long as it remains.

| What remains | Where and how to delete it |
| --- | --- |
| Console host EC2 | In **EC2 → Instances**, click the instance named `<EnvName>-console-web` (the `InstanceId` you wrote down in 8-6). Make sure you already wrote down the volume ID in 8-5, and then click **Instance state → Terminate (delete) instance**. |
| Console host disk | The disk (50 GiB) remains even after you terminate the instance. When the instance becomes **Terminated**, select the volume with the ID you wrote down in **EC2 → Volumes** and click **Actions → Delete volume**. The volume has no name, so you must find it by ID. This is the disk that held the installation settings and job history. |
| Two security groups | Delete them after the instance becomes **Terminated**. In **EC2 → Security Groups**, delete the group named `<stack name>-ConsoleSecurityGroup-…` first and `<stack name>-NlbSecurityGroup-…` next. If you change the order, they are not deleted. |
| DB security group inbound rules from 1-4 | In **EC2 → Security Groups**, open **Inbound rules** of the existing DB security group, and find and delete only the subnet CIDR and DB port rules you added yourself in 1-4. Leave the rules used by the existing DBs and other installations as they are. These are different from the rules with an EKS source that 8-4 removes. |
| Cognito user pool | In **Amazon Cognito → User pools**, delete the pool named `<EnvName>-console` (`UserPoolId`). All console sign-in accounts are removed. |
| Release storage bucket | In **S3**, empty the `<stack name>-consoleartifactbucket-…` bucket (`ArtifactBucket`) with **Empty** and then delete it. |
| AI stack artifact bucket | In **S3**, empty the `<EnvName>-bootstrap-artifactsbucket-…` bucket and then delete it. It does not exist if you did not do chapter 4. |
| CloudFormation template upload bucket | CloudFormation may have created a `cf-templates-…` bucket when you uploaded the file in 1-2. In **S3**, check who owns the bucket and the files in it, and use **Empty → Delete bucket** only on a bucket created in this lab. Do not delete a shared bucket or the templates of other stacks. |
| CloudFront origin secret | In **Secrets Manager**, delete the secret whose name starts with `OriginSecret-…`. If you see several, choose the one whose `aws:cloudformation:stack-name` value under **Tags** is the name of this stack. |
| Monitoring account secrets | Two remain in **Secrets Manager** for each DB: `db-monitoring/<DB identifier>/monitor` and `/db-monitoring/<DB identifier>/credentials` (with a leading `/`). Delete both. If you delete them in the console, you cannot create secrets with the same names again during the recovery window of at least 7 days. Only after you decide that you must repeat the lab right away in the same account and that recovery is not needed, you can check the target secret name and delete it with the AWS CLI command `aws secretsmanager delete-secret --region ap-northeast-2 --secret-id <secret name of this lab> --force-delete-without-recovery` (cannot be recovered). |
| Log groups | In **CloudWatch → Log groups**, check `/aws/containerinsights/<EKS cluster name>/performance`, `/aws/lambda/<EnvName>-bootstrap-admin`, `/aws/bedrock-agentcore/runtimes/harness_…` (the name with the hyphens of EnvName replaced by underscores), `/aws/application-signals/data` and `/aws/service-events/<service name>` (for example, `shop-api`, `shop-web`). If you did not do the AI part of chapter 4, the Lambda and Harness items do not exist. Check whether the logs are shared with other labs, and delete only the ones created in this lab. |
| Accounts created in the DBs and the lab objects from chapter 5 | Confirm that, before deleting the console stack, you cleaned up or decided to keep `monitor`, the AI read and action accounts of the DBs you chose, the `workshop_loadgen` role and the `workshop_07` schema in 8-5. In SQL Server, the user `monitor` can exist only when there are user databases. |
| What Application Signals leaves behind | The Application Signals setting you enabled for the account in 3-7 remains as it is. `Kept` in the removal log of 8-3 means that the SLO stack (delete it yourself if you created one), the start discovery feature (`start-discovery`), the Transaction Search settings and the instrumentation annotations added to the apps were not deleted automatically. Check whether any of them were created in this lab, clean them up yourself in each service, and do not touch shared settings or other workloads. |
| Newly created network (when `NetworkMode` was `New`) | In **VPC**, find the VPC named `<stack name>-vpc` and delete the items in it in this order: NAT gateway → Elastic IP → subnets and route tables → internet gateway → VPC. The NAT gateway and the Elastic IP incur charges for as long as they remain. This guide used `Existing`, so this does not apply. |

Finally, check the following.

- **CloudFormation → Stacks** has no stack whose name starts with `<EnvName>-`.
- **EKS → Clusters** does not have the cluster created in chapter 2.
- In **EC2 → Instances**, `<EnvName>-console-web` is **Terminated**, and the disk with the volume ID you wrote down has been deleted.
- In **S3**, the console and AI artifact buckets of this lab and the `cf-templates-…` bucket no longer remain (if a bucket is shared, record that it was kept).
- In **EC2 → Security Groups**, the DB port and subnet CIDR rules you added yourself in 1-4 no longer remain.
- In **CloudWatch → Log groups**, the logs of this lab in `/aws/application-signals/data` and `/aws/service-events/<service name>` no longer remain (if the logs are shared, record that they were kept).

The table above is based on the resources that remain after you finish 8-1 to 8-6 in an environment where `NetworkMode` is `Existing`. Clean up the DB accounts and objects in 8-5 before you delete the stack. Whether the SQL Server user `monitor` exists depends on whether there are user DBs.

> **Note:** The deletion order in the "Newly created network" row has not been verified in this workshop environment.
