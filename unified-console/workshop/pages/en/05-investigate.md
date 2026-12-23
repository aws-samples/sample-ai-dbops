# 5. AI incident investigation and action

In this chapter, you deliberately create lock waits on a lab DB, start an investigation in **AI incident response** to get the cause and a proposed action, and then approve the action and run it. After that, you investigate an application service.

> **Do this only on a DB dedicated to the workshop.** This chapter creates lock waits and actually runs the action you approve (ending a session). Each investigation incurs Amazon Bedrock model invocation charges.

## 5-1. Check the target DBs

**AI incident response → Target DBs** lists the DBs this console monitors (the DBs you registered in chapter 2). These are all the DBs the AI can investigate, and the list follows changes to the monitored targets. **Investigation method** on a card tells you whether the DB is queried over a direct connection or only AWS metrics · logs are used. A mark such as "Performance Insights off" under **Collection status** means that feature is turned off on that DB. You can continue the workshop even if it is off. Actions run only on the DBs where you created an action account in 4-2.

![List of target DBs](../assets/05-fleet-1-list.png)

Click **View live status** to see that DB's health check items with the current value, the criteria, and a graph of the last 30 minutes. If an item is `ABNORMAL`, that item becomes the starting point of the investigation. **Cannot check** means there is no value; it is not treated as 0 or healthy. Items marked **Investigation only** are checked only when an investigation starts. **Not applicable** marks an item that does not exist in that DB's configuration (for example, replication lag on a cluster with no reader). You can also start an investigation with **Start investigation of this DB** on this screen.

![Live status of a DB](../assets/05-fleet-2-live.png)

## 5-2. Install the lab tool

You have to connect to the DB to create a lock situation, and the unified console has no screen for that. So you start a small Pod on EKS and connect to the DB with `psql` from inside it. This Pod is called the "load generator", but in this workshop it applies no load and serves only as a way to connect to the DB.

This tool can be installed only for **Aurora clusters that use the default port**. The lock in 5-3 is created on Aurora PostgreSQL. You do not need Aurora MySQL.

Run the commands on the console host. In the AWS console, open **EC2 → Instances**, select the console host (`InstanceId` in the stack outputs), and click **Connect**. For the connection method, choose **SSM Session Manager** (on some screens, the **Session Manager** tab) and click **Connect** again to open a browser terminal. **EC2 Instance Connect** is selected at first, but the console host has no public IP, so the **Connect** button is not enabled with that method.

First paste only the block that switches the user. After the prompt changes to the `dbops` user, paste the second block **with the values between `▼` and `▲` changed to match your environment**.

| Value to change | Where to find it |
| --- | --- |
| `EKS_CLUSTER` | Shown as `EKS <name>` in **Deployment status** on **Install · deploy → Installation overview**. |
| `PG_CLUSTER`, `MYSQL_CLUSTER` | The Aurora **cluster** identifier in **Aurora and RDS → Databases** in the AWS console (not the instance identifier). If you have no Aurora MySQL, leave it empty with only the quotes, as in `MYSQL_CLUSTER=''`. |
| `PG_SECRET`, `MYSQL_SECRET` | The name of each DB's master secret. It is the same one you chose in 4-2. Enter a secret managed by RDS (`rds!cluster-…`) as it is, inside the single quotes. If you have no Aurora MySQL, leave it empty as `MYSQL_SECRET=''`. |

> **Copy the block with your values into a text editor.** A Session Manager terminal disconnects after 20 minutes without input. Each time you open a new terminal (5-3, 5-11, 8-1, 8-5), you must run the switch-user line first and then paste this second block again. Pasting it more than once causes no problems.

```bash
sudo -u dbops -H bash
```

```bash
# ▼ Replace with your own values
export AWS_REGION=ap-northeast-2        # Region
EKS_CLUSTER='lab-mon-eks'               # Name of the EKS cluster you created (or chose) in chapter 2
PG_CLUSTER='labdb-pg'                   # Aurora PostgreSQL cluster identifier
PG_SECRET='labdb/postgresql/master'     # PostgreSQL master secret name
MYSQL_CLUSTER='labdb-mysql'             # Aurora MySQL cluster identifier (leave empty as '' if you have none)
MYSQL_SECRET='labdb/mysql/master'       # MySQL master secret name (leave empty as '' if you have none)
# ▲
export PATH=/usr/local/bin:$PATH AWS_DEFAULT_REGION=$AWS_REGION
export KUBECONFIG=$HOME/workshop-kubeconfig
aws eks update-kubeconfig --region $AWS_REGION --name $EKS_CLUSTER \
  --kubeconfig $KUBECONFIG --alias $EKS_CLUSTER
cd /opt/dbops-unified/app
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
CTX=$(kubectl config current-context)
ARGS="--account $ACCOUNT --region $AWS_REGION --cluster $EKS_CLUSTER --context $CTX"
[ -n "$PG_CLUSTER" ] && ARGS="$ARGS --postgresql-cluster $PG_CLUSTER --postgresql-secret $PG_SECRET"
[ -n "$MYSQL_CLUSTER" ] && ARGS="$ARGS --mysql-cluster $MYSQL_CLUSTER --mysql-secret $MYSQL_SECRET"
P="kubectl -n workshop-load exec deploy/postgresql-load-generator -c loadgen --"
echo "Cluster: $EKS_CLUSTER · Region: $AWS_REGION · PostgreSQL: $PG_CLUSTER · MySQL: $MYSQL_CLUSTER"
```

If the last line shows the cluster, Region, and DB names with your values, you are ready. If the command that prepares EKS access fails, check the cluster name and paste the second block again. The account number and secret values are not printed on the screen.

Now install the tool. First check what will be created with `plan`. It creates nothing.

```bash
python3 scripts/integration/loadgen_setup.py plan $ARGS
```

If the output ends with `Plan only. Nothing was created and no secret value was read.`, it worked. If a line starting with `ERROR:` appears, check the cluster identifiers and the secret names again.

```bash
python3 scripts/integration/loadgen_setup.py apply $ARGS
kubectl -n workshop-load get deployments
```

`apply` waits until the Pod is up and then finishes (about 1 minute). Skip `Start scenario 07 with tools/loadgen.py …` in the output; it is not something you do in this workshop. If the last command shows the Deployment as `1/1`, you are ready.

`apply` creates Deployments in the namespace `workshop-load` (one for PostgreSQL, and one for MySQL if you specified MySQL). On PostgreSQL, it also creates the lab role `workshop_loadgen` and the empty schema `workshop_07` at this point. There are no tables yet. The program reads the master password from Secrets Manager and puts it straight into a Kubernetes Secret; it is not left on the screen or in a file.

## 5-3. Create a lock situation

Continue in the same terminal as in 5-2. If the terminal was disconnected or you opened a new one, run the switch-user block of 5-2 first and then paste the second block with your values again.

First create the table to lock, `workshop_07.accounts`, and 10 rows.

```bash
$P psql -c "CREATE TABLE IF NOT EXISTS workshop_07.accounts (id bigint PRIMARY KEY, balance numeric(14,2) NOT NULL); INSERT INTO workshop_07.accounts SELECT g, 1000.00 FROM generate_series(1, 10) AS g ON CONFLICT (id) DO NOTHING;"
$P psql -tAc "SELECT count(*) FROM workshop_07.accounts"
```

If the first command prints `CREATE TABLE` and `INSERT 0 10` and the second command prints `10`, you are ready.

Now create three sessions. A locks one row and holds it for 25 minutes, B waits for A, and C waits for B.

```bash
(nohup $P psql -c "BEGIN; UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 1; SELECT pg_sleep(1500); ROLLBACK;" >/tmp/lock-a.log 2>&1 &)
sleep 6
(nohup $P psql -c "BEGIN; UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 2; UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 1; ROLLBACK;" >/tmp/lock-b.log 2>&1 &)
sleep 6
(nohup $P psql -c "UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 2;" >/tmp/lock-c.log 2>&1 &)
sleep 8
$P psql -tAc "SELECT pid, wait_event_type, wait_event, pg_blocking_pids(pid) FROM pg_stat_activity WHERE usename = current_user AND pid <> pg_backend_pid() ORDER BY pid"
```

If the last query prints three lines like the ones below, you are ready. The first column is the session number (pid), so your numbers will be different.

```text
6092|Timeout|PgSleep|{}
6098|Lock|Transactionid|{6092}
6102|Lock|Transactionid|{6098}
```

The first line is session A, which holds the lock, and the other two lines are B and C, each waiting for the session before it. If there are not three lines, check the error with `cat /tmp/lock-a.log`.

> **Session A ends by itself after 25 minutes.** An investigation takes 5–7 minutes, so go to 5-4 right after you run this block and finish the approval in 5-6 within 25 minutes. If the time has already passed, run the block that creates the three sessions again and start a new investigation from 5-4.

## 5-4. Start an investigation

Open **AI incident response → DB instance investigations → Start new investigation**. Describe the symptom the way you would normally say it. If you include the DB name, the target is found right away (replace `labdb-pg` in the example below with your PostgreSQL cluster identifier). Click the paper plane button at the bottom right of the input box (**Identify target** when you hover over it).

```text
Account transfers on labdb-pg have been slow for the last few minutes, as if they were stuck. UPDATE statements do not finish and waiting sessions are piling up. Find the cause
```

![Screen for entering the symptom](../assets/05-inv-1-ask.png)

The console shows the target it inferred in **Target DBs**. The agent queries only this target, so change it here if it is wrong. **Time the symptom appeared** is a field you fill in when you investigate an incident that has already ended. Leave it empty in this workshop. Click **Start investigation**.

![Screen for confirming the investigation target](../assets/05-inv-1b-proposal.png)

The incident screen opens and shows **Investigating**. The metrics that were abnormal in the health check right after the start (for example, the number of sessions waiting for locks) appear as graphs in **Key metrics**. The screen refreshes by itself until the investigation finishes.

![Incident screen during an investigation](../assets/05-inv-2-running.png)

## 5-5. Read the investigation result

After 5–7 minutes, the status changes to **Awaiting approval** (measured: 4 min 44 s, 4 min 50 s, 5 min 31 s, 5 min 59 s, 6 min 40 s, 6 min 56 s). The screens below show this state. If the investigation ended with **Mitigation plan proposed** or **Insufficient data** instead of **Awaiting approval**, see 5-8.

The **Summary** tab puts the symptoms and impact, the root cause, and the mitigation plan on one screen. "There is an approval request" at the top means that an action is waiting for a person's decision. **Expires** next to it is the latest time you can approve, which is 1 hour after the request.

![Summary tab in the Awaiting approval status](../assets/05-inc-1-summary.png)

The **Root cause** tab shows the conclusion and the observations that support it. Each observation is linked to the result that was actually queried (a session list, for example), so you can check what the conclusion is based on. In the screen below, the query results identified the pid of the session holding the lock and the sessions queued behind it. The **Investigation timeline** tab shows the same process in time order.

![Root cause tab](../assets/05-inc-3-rootcause.png)

## 5-6. Approve and run the action

Open the **Mitigation plan** tab (or **Approve in Mitigation plan** in the summary). **Steps that need approval** describes the action to run, the evidence, the impact scope, the pre-verification, the post-verification criteria, and the rollback method. Recommendations with no means of execution (application changes, parameter changes, and so on) appear separately as a **manual procedure**. **GOLD** on the incident screen is that DB's grade, and the plan for a GOLD target also shows the warning "This server has a high operational impact".

![Steps that need approval on the Mitigation plan tab](../assets/05-inc-4-plan.png)

After you review the content, choose **Approve** or **Reject** for each step (**Reject** is selected at first), enter a comment (optional), and click **Submit decisions**. The button also shows the numbers you chose, as in `Submit decisions (approve 1 · reject 0)`. Only users in the Cognito group `dbops-approver` can approve. `admin` is in this group.

![Choosing approval for each step and submitting the decisions](../assets/05-inc-5-approve.png)

The confirmation window shows the action to be run once more. Click **Submit** and the approved steps run right away. Wait 1–2 minutes and the screen changes by itself. You do not need to refresh it.

![Confirmation window for submitting the decisions](../assets/05-inc-6-confirm.png)

**Post-action check** appears at the top of the **Mitigation plan** tab. Line by line, it shows whether the action was run, whether the success criteria written in the plan are met, and whether the health checks that were abnormal at first were healthy again 60 seconds later. In the screen below, the target session was ended, the number of sessions waiting for locks went back from 2 to 0, and the longest running query age went back from 61.8025 seconds to 0.

![Post-action check](../assets/05-inc-8-executed.png)

When the status changes to **Resolved**, you are done. It takes 7–9 minutes from starting the investigation to **Resolved** (measured: 7 min 8 s, 7 min 27 s, 8 min 41 s, 8 min 57 s, 8 min 59 s, 9 min 3 s; this includes the 1–2 minutes it takes to read the plan and click approve). You can get the full report with **Copy report** and **Download** at the top.

![Incident in the Resolved status](../assets/05-inc-7-final.png)

## 5-7. Review tab and investigation list

The **Review** tab brings together the links between observations and sources, the record of counter-evidence checks, and the link between causes and the mitigation plan, so that a person can judge whether the evidence is enough to support the conclusion. **Workflow check records** keeps the items that the automatic check of evidence links flagged.

![Review tab](../assets/05-inc-9-review.png)

The **DB instance investigations** list keeps every investigation with its status. You can search by symptom, ID, or DB name and filter by status and target.

![Investigation list](../assets/05-inc-10-list.png)

## 5-8. When the result is different

Even when you investigate the same problem, the result is a little different each time. If the investigation in 5-5 ended in a status other than **Awaiting approval**, see the table below.

| Final status | What to do |
| --- | --- |
| **Mitigation plan proposed** (no step to approve) | First check whether you chose this DB in **DBs to create action accounts in** in 4-2. Click **Change settings, then redeploy** on **AI incident response → AI stack deployment** and step 1 shows the DBs you chose (just check, then click **Exit**). If you did not choose it, or if it is PostgreSQL 16 or earlier, no approval step appears no matter how many times you investigate. If you chose it, leave the lock of 5-3 in place and investigate again from 5-4. |
| **Insufficient data** | Run the last query command of 5-3 again to check that the three sessions are still alive. If three lines appear, investigate again from 5-4. If session A has already ended, create the three sessions again and then investigate. |

These are the results of investigations in the example environment (times are based on the timestamps in the incident records).

| Target and situation | Result | Time taken |
| --- | --- | --- |
| PostgreSQL, the lock of 5-3 (six times) | Awaiting approval → approved → Resolved. The investigation found the session holding the lock and proposed ending the session (`PG_TERMINATE_BACKEND`). When it was approved, the action ran and the sessions waiting for locks went from 2 to 0. | Approval request after 4 min 44 s to 6 min 56 s, Resolved after 7 min 8 s to 9 min 3 s |
| MySQL, a lock created the same way (once) | Awaiting approval → approved → Resolved. The investigation found the session holding the lock and proposed ending the session (`MY_KILL_BLOCKING`). When it was approved, the action ran and the transactions waiting for locks went from 2 to 0. | Approval request after 4 min 57 s, Resolved after 8 min 11 s |

The MySQL lock is not among the steps of this workshop. The result above comes from an investigation with a lock created the same way as in 5-3 and with `innodb_lock_wait_timeout` raised to 1800 seconds so that the waiting sessions did not give up partway.

On MySQL with `performance_schema` turned off (the default for Aurora MySQL), which session is blocking which cannot be checked again just before the action is run. Before you approve, check the evidence on the **Root cause** tab yourself.

## 5-9. Applications screen

You can do 5-9 and 5-10 only if you registered the app in 3-7 to 3-9 and turned on **Use service investigation** in 4-4. If you did not, go to 5-11.

**AI incident response → Applications (Application Signals)** shows the number of requests, p99 latency, 5xx and 4xx, and SLOs of the services you registered in chapter 3. The services you chose for **Service investigation** in chapter 4 are marked **Can be investigated**.

![Service list](../assets/05-app-1-services.png)

The **Dependencies** tab shows the call relationships between services and the number of calls, and the **Traces** tab shows the stored requests in the order 5xx → 4xx → slow. The **SLO** tab is filled in when you have created SLOs in Application Signals.

![Traces tab](../assets/05-app-4-traces.png)

Click a service name to open its detail screen. It shows the live health check, the metrics by operation, and the targets this service calls and the services that call it. The sample service `shop-web` is built so that `GET /product` keeps returning 5xx. If the 5xx rate is below the criterion (5%), the health check shows **Healthy** even when there are some 5xx responses.

![Service detail screen](../assets/05-app-5-detail.png)

## 5-10. Service investigation

On the detail screen of `shop-web`, click **Start investigation of this service**, describe the symptom, and click **Start investigation**. A service investigation goes only as far as recommendations; no action is run.

```text
The shop-web service keeps returning 5xx errors. Check whether the cause is shop-web itself or shop-api, which it depends on.
```

![Window for starting a service investigation](../assets/05-app-6-start.png)

The same incident screen as for a DB investigation opens. When the status changes to **Recommendation provided** after 4–7 minutes, it is done (measured: 225 s, 245 s, 250 s, 305 s, 386 s, 423 s). In a service investigation, "Mitigation plan proposed" is shown under this name.

Investigations that end with **Recommendation provided** attribute the cause to `shop-web` (all 6 runs above). The finding is that `shop-web` turns a 404 response from `shop-api` into a 502 response. This matches the behavior deliberately built into the sample service.

Even with the same symptom, it is not rare for an investigation to end with **Insufficient data**. In the four most recent workshop runs, three of seven investigations ended that way (after 3 min 40 s to 6 min 32 s). In that case, start the investigation again. If **Insufficient data** comes up once more, just start it again. In all four workshop runs, **Recommendation provided** came up by the third investigation at the latest. The results are also kept in the **DB instance investigations** list, with the target `svc-shop-web`.

## 5-11. Scale down the lab tool

When you finish the lab, scale down the Pod you started in 5-2. If the terminal was disconnected or you opened a new one, run the switch-user block of 5-2 first and then paste the second block with your values again.

```bash
kubectl -n workshop-load scale deploy --all --replicas=0
```

If `deployment.apps/… scaled` is printed, it is done. If session A of 5-3 was ended by the action, B and C have already ended by themselves. Even if you did not run the action, scaling down the Pod disconnects all the sessions.

The `workshop_07` schema and the `workshop_loadgen` role created in the DB remain. The load generator itself is deleted in chapter 8.
