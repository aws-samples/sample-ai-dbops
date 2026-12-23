# 4. AI stack deployment

In this chapter, you use **AI incident response → AI stack deployment** to deploy, from the console, the CloudFormation stacks needed for AI investigation and action. You choose the target DBs and options in the four steps of the wizard, one job creates the stacks in order, and when it finishes, the console connects to the AI right away.

Only users in the Cognito group `dbops-installers` can deploy. The `admin` user you created first is in this group.

## 4-1. Screen before deployment

When there is no AI stack, the screen summarizes what will be created and the prerequisites. They are the same as the conditions listed under "To do the AI labs as well" in Getting started (monitored DBs, the master secrets of the DBs to run actions on, and security groups).

The yellow line at the bottom of the screen, **Activity policy: No bundle**, is not an error. It means that **Per-action policies** in chapter 6 has never been saved, and because you do not save it in this workshop, it stays like this to the end. Click **Start deployment** at the top right.

![AI stack deployment screen before deployment](../assets/04-ai-0-status.png)

## 4-2. Step 1 — Target DBs

For **How to choose investigation targets**, **DBs monitored by this console** is selected. Leave it as is. The **Investigation targets** table right below lists the DBs you registered for monitoring in chapter 2 (3 in the example). This table is every DB the AI can investigate, and if you later add or remove monitored targets in **Install · deploy**, this list follows without redeploying the AI stack. **Investigation method** in the table tells you whether the AI connects to the DB directly and queries it, or looks only at AWS metrics · logs.

Diagnosis uses the monitoring account, so if you only want diagnosis there is nothing more to choose. **To approve and run actions in chapter 5**, choose DBs under **DBs to create action accounts in (optional)** below. The yellow warning in that section tells you the scope of the action account. The action account can run approved actions in **every schema** of the selected DB, so choose only the DBs where you will let the AI take action.

| Item | Value to enter |
| --- | --- |
| PostgreSQL DB · MySQL DB | Choose one DB per engine to run actions on (`labdb-pg` and `labdb-mysql` in the example). The list shows only the monitored DBs that actions can be run on. Read replicas and PostgreSQL 16 or earlier do not appear. For an engine you will not take action on, leave it at 'Do not use'. DBs you do not choose are diagnosed only. When you investigate such a DB, the AI's plan shows a procedure for a person to carry out instead of an action to run. |
| Master secret | Choose the master account secret of the selected DB. The list shows secrets managed by RDS and secrets named `<DB identifier prefix>/<engine>/master` (for example, for the DB `labdb-pg`: `labdb/postgresql/master`, `labdb-pg/postgresql/master`). If it is not in the list, expand **Enter another secret name manually** right below and type the name. In this case one warning appears in the review step, but you can still deploy. **The console does not read the secret's value.** It passes only the name, and only the bootstrap Lambda reads the value. The bootstrap Lambda is a Lambda function that runs once during deployment, connects to the DB with the master account and creates the accounts the AI uses. |
| DB account name | Appears when you choose a DB. These are the names of the read-only account and the action account that the bootstrap Lambda creates in the selected DB. Use the filled-in values as they are. The phrase "only a read-only account on SQL Server" in the section's description does not apply to this workshop, so skip it. |

SQL Server (`labdb-mssql`) is investigated with AWS metrics · logs · Performance Insights, so there is nothing to choose here.

If you monitor two or more DBs of the same engine and want to run actions on those DBs too, expand **Add more DBs of the same engine (optional)**, which is collapsed below the DBs chosen per engine, and add up to 4 DBs with their master secrets. You can add or remove these even after deployment. The lab DBs in this workshop are one per engine, so you do not use it.

**DBs whose names start with the prefix (legacy method)** is the method for environments where monitoring was not installed with this console. You do not use it in this workshop.

![AI stack deployment wizard step 1, target DBs](../assets/04-ai-1-db.png)

## 4-3. Step 2 — Network · metrics

**Lambda subnets** are the private subnets that the AI's Lambda functions (bootstrap, diagnosis, action) use to connect to the DBs. The wizard first picks private subnets with a NAT route that the DB security groups already allow on the required DB ports (up to 6). Even after it picks them, check that they are the subnets you added rules for in 1-4, and if other subnets are mixed in, remove them from the list. If no NAT subnet was allowed and a default selection was made instead, also change to the subnets from 1-4 or add rules as described below.

When you choose subnets yourself, choose two or more of those marked "NAT route" in the list, in different Availability Zones (up to 6). The DB security groups must also have inbound rules for the DB ports (5432, 3306) from the IP ranges of those subnets. If they do not, add them as described in "Open the DB security group" in 1-4. If you miss one, the `P10 DB security group inbound rules` item in the following review step tells you which rules are needed. If you do not want to open more rules, you can go back to step 2 **Network · metrics** and remove that subnet. The console does not change subnets, routes or security groups for you.

For **Metrics**, the AMP workspace created by **Metric mirror for AI incident response** in chapter 2 is selected automatically. **Metric label mode** also has "Installation wizard collector" selected. Leave everything, down to **Valkey job name**, as it is.

![AI stack deployment wizard step 2, network and metrics](../assets/04-ai-2-network.png)

## 4-4. Step 3 — Approval · notifications (including service investigation)

| Group | Description |
| --- | --- |
| Action approval | Actions that the AI proposes run only after they are approved. The approvers are the Cognito group `dbops-approver`. `admin` is in this group. Leave the IAM approval roles empty. |
| Alarm auto-start · notifications | When on, an investigation starts automatically when a CloudWatch alarm goes off. The default is off, and you do not turn it on in this workshop. The AI stack cannot be removed while it is on, so before removing you must turn it off and redeploy. |
| Service investigation (optional) | If you did 3-7 to 3-9, turn on **Use service investigation**. It is needed for the service investigation in 5-9 and 5-10. When you turn it on, **Environment (namespace)** is filled with `shop` and **Services to investigate** with `shop-api` and `shop-web`. If they are not filled in, choose them from the list yourself. If you did not register the apps in chapter 3, leave it off. |

You can do the DB investigations (5-1 to 5-7) without turning on service investigation. You can turn it on or off later with **Change settings, then redeploy**.

![AI stack deployment wizard step 3, approval, notifications and service investigation](../assets/04-ai-3-options.png)

## 4-5. Step 4 — Review and deploy

**Prerequisite check** queries the actual environment and shows the results. If there is even one **Error**, the **Deploy** button at the bottom of the screen is disabled, and that row says what is missing. The console does not create or fix what is missing for you. Fix it yourself, then click **Re-check**. You can read the **Warning** and **Note** rows and continue as is. The result for the example environment (3 DBs) is errors 0, warnings 0, info 3, passed 20.

The **Note** `P23` (Investigation targets) tells you which targets have limits on how they are investigated (for example, SQL Server, which is investigated only with AWS metrics · logs). The reasons are in the **Investigation targets** table of the preview below it (the lower part of the next figure).

![Prerequisite check in the review step](../assets/04-ai-4-review.png)

Below it, **Stacks and resources to be created** is everything this deployment creates. There are 7 stacks with service investigation on and 6 with it off. The **Investigation targets** table in the lower part of the same figure shows, for each target, the investigation method and the reason for any limit.

![Stacks and resources to be created](../assets/04-ai-4b-stacks.png)

**DB accounts and privileges** shows the accounts and privileges that the bootstrap Lambda creates in the DBs you chose in step 1 (if you chose no DB, this table is not shown). The read-only account (`…_ro`) is used for diagnosis queries on that DB, and the action account (`…_act`) is used to run approved actions. The action account can run actions in **every user schema** of the selected DB. The warning above the table tells you this scope. Approved actions run directly on production tables, so in step 1 do not choose DBs where you will not let the AI take action. In MySQL, privileges are granted only on the schemas that existed when the account was created, so to act on a schema created later, turn on **Rerun DB account bootstrap**, the Advanced item in step 3 of **Change settings, then redeploy**, and redeploy. The master account and its password are not changed.

![DB accounts and privileges, and master secrets](../assets/04-ai-4c-grants.png)

## 4-6. Deploy

Click **Deploy** at the bottom of the review screen, type the environment name (`dbops-lab` in the example) in the confirmation dialog exactly, including uppercase and lowercase letters, and then click **Deploy**.

![AI stack deployment confirmation dialog](../assets/04-ai-5-confirm.png)

The job screen shows the results by step and the log. The job continues even if you close the browser. Creating the 7 stacks takes about 23 minutes.

![AI stack deployment job in progress](../assets/04-ai-6-running.png)

## 4-7. Deployment result

When **Status** on the job screen becomes **Succeeded**, click **Deployment status** at the top right (it is the same screen as **AI incident response → AI stack deployment** in the left menu). "The AI stack is deployed and the console is connected" appears at the top of the screen. You do not need to restart the console or sign in again. If **Status** is **Failed**, see "AI stack deployment fails midway" in 7-6.

- **Stack**: For each stack, the CloudFormation status and the ownership ("Deployed by this console") are shown. A status of `CREATE_COMPLETE` or `UPDATE_COMPLETE` is normal. Stacks that are updated once more during deployment (Foundation stack, Service investigation tools) show `UPDATE_COMPLETE`.
- **Console connection**: If it shows AI backend **Connected**, the number of investigation targets, Metrics (AMP) **Connected** and Harness **Confirmed**, you can go on to chapter 5. If it is not connected, click **Refresh AI connection**.
- **Change settings, then redeploy**: Use it to change options such as the alert email, alarm auto-start and service investigation. Four things cannot be changed after deployment. They are the DB chosen for each engine (the DBs where action accounts were created), their master secrets, the DB account names and the Lambda subnets. To change them, remove the AI stack and then deploy again. The DBs added for the same engine can be added or removed here. Investigation targets follow the monitored targets, so there is no need to redeploy.
- **Remove**: You use it in chapter 8.

**DB prefix** on the screen is this workshop's name used when creating the AI action accounts (for example, `dbops-lab`), and the **console startup prefix** in the notice at the top of the screen (for example, `dbops-monitoring`) is the name used to find the incident list of the existing Central management. It is not an error if the two values differ. Go on to chapter 5.

![Screen after the AI stack deployment completes](../assets/04-ai-7-done.png)
