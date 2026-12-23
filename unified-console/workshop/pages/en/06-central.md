# 6. Central management

**Central management** is where you change, on screen, the settings of the monitoring that you deployed in chapter 2, and where a record is kept of who changed what and why. When the base deployment finishes, that deployment automatically becomes the managed target. The top of every screen shows the **Managed target** (cluster and namespace) and the **Current central permission**.

Settings changes always follow the same order.

| Step | What you do | Permissions that can do it |
| --- | --- | --- |
| 1. Create change draft | Change a value on the screen and enter a reason to create a change draft. Nothing changes yet. | Administrator, author |
| 2. Approve change draft | Review the file content that will change and approve it. | Administrator, approver |
| 3. Save approved configuration | Save to the managed workspace files on the console host. The cluster is still unchanged. | Administrator |
| 4. Apply approved change to operations | Publish the saved configuration to the cluster. Screens that only save, such as **Per-action policies** and **AI analysis thresholds**, do not have this step. | Administrator |

`admin` is an administrator, so it can do all four steps. Chapter 7 describes how to split the permissions.

If you did not put `["--enable-live-writes"]` in `CentralOptionsJson` in 1-5, the **Apply approved change to operations** button of step 4 does not appear, and the screen shows the commands to run on the console host instead. In that case, do only up to 6-4 and move on to 6-6, or set the value as described in "Central management has no Apply to operations button" in 7-6 and then come back.

## 6-1. Management status

**Central management → Management status** reads the status values of nodes, collectors, and storage from Prometheus on EKS and shows them. **Query result** shows the number of confirmed items and not verified items. Not verified means that the value could not be read; it is not treated as normal or as 0. The **Collection items** table shows not verified items first, and you can find an item or a target with the search field above it. If the resources reserved on a node (requests) exceed 90% of the allocatable amount, a "Node requests/allocatable 90% or higher" warning card also appears on this screen (no node was over that level when the screen below was taken). This notice is based on the reserved amount, not on actual usage, and you can continue this lab as it is.

![Management status screen](../assets/06-ce-health.png)

## 6-2. Change a collection interval — create a change draft

Open **Central management → Collection intervals**. Collection queries run in three tiers (seconds, minutes, and hours), and here you set the interval of each tier. Change **Minutes** from `1` to `2`. Enter a reason in **Reason for change** below (3 characters or more) and click **Create change draft**.

![Entering the collection interval value and the reason for change](../assets/06-ce-1-edit.png)

## 6-3. Review and approve

**Review and apply the change** opens. In **File changes**, check the file and the lines that will change (`interval: 1` → `interval: 2`). Enter an approval reason and click **Approve change draft**. If the person who created the change draft also approves it, the warning "The author and the approver are the same. This change was approved without an independent review." stays on the following screens (it always appears when you do the lab alone).

![Reviewing and approving the change draft](../assets/06-ce-2-review.png)

## 6-4. Save the configuration

The status changes to **Approved**. Enter a reason for saving and click **Save approved configuration**.

![Save approved configuration](../assets/06-ce-3-save.png)

## 6-5. Apply to operations

When the status becomes **Configuration file saved**, **Scope of applying to operations** shows the engines to publish. Applying to operations works per engine and republishes all the common settings of that engine with the currently saved configuration. Enter a reason for applying to operations and click **Apply approved change to operations**.

![Scope of applying to operations and the apply button](../assets/06-ce-4-live.png)

While it runs, "Applying to operations" is shown. It takes about 2 minutes for 3 engines (measured values: 97 s, 107 s, 119 s. Watched until the notice disappeared from the screen: 133 s, 137 s). The job on the console host continues even if you leave the screen.

![Applying to operations in progress](../assets/06-ce-5a-running.png)

When it finishes, **Result of applying to operations** shows **Published · collection not confirmed**, and an **Execution log** is kept. When you see this, the step is done. It is not an error. A CronJob on EKS delivers the published settings to the collectors at its next run (every 10 minutes), so this means that the change has not yet been confirmed by collection. If the run takes so long that the screen does not get a response, the screen reads the result again with the notice "The response was slow, so the latest state was reloaded from the server" (screen below).

![Result of applying to operations](../assets/06-ce-5-published.png)

> If you later run **Apply saved settings** from chapter 3 or the base deployment from chapter 2 again, the common settings of the collectors go back to the wizard's defaults, and the interval that you applied here disappears from the cluster. A change draft that was published once cannot be published again (the button is disabled even if you reopen the review screen). In that case, create a new change draft, for example by changing the value to something else and then changing it back, and do 6-2 to 6-5 again.

## 6-6. Configuration changes · audit log

**Central management → Configuration changes · audit log** keeps the reason, save status, apply-to-operations status, and author of each change draft. Click a reason for change to reopen the review screen of that change. **Recent audit log** below shows the writing and approval of change drafts and the start and completion of saving and of applying to operations, most recent first, with the time and the user (the screen below was captured after finishing through 6-8, so there are three change drafts). The author and the user appear as long alphanumeric IDs, not as names such as `admin`. Event names are also shown as English identifiers: `change_drafted` (written), `change_approved` (approved), `file_apply_started`·`file_apply_completed` (saved), `live_deploy_started`·`live_deploy_finished` (applied to operations).

![Configuration changes and audit log](../assets/06-ce-6-history.png)

## 6-7. Collection scripts

**Central management → Collection scripts** is the list of custom collection queries for each engine. For each script, turn **Collected** on or off, choose the seconds, minutes, or hours tier in **Interval tier**, and edit the query with **View / edit**. You can register a new query with **Add new custom script**. If you change a value, go through change draft → approval → save → apply to operations in the same order as 6-2 to 6-5. In this lab, only look at the screen.

![Collection script list and interval tier selection](../assets/06-ce-assign-dropdown.png)

## 6-8. AI analysis thresholds

**Central management → AI analysis thresholds** is the setting that starts the investigation of chapter 5 automatically, without a person starting it, when a metric exceeds a threshold. The AI stack of chapter 4 must be deployed. Bedrock charges are incurred each time an automatic analysis starts.

Click **Add target**. In **DB engine**, choose `PostgreSQL / Aurora PostgreSQL`, and in **DB identifier**, enter the cluster identifier that you investigated in chapter 5 (`labdb-pg` in the screen example). For Aurora, enter the cluster identifier, not the instance identifier. The account and Region are already filled in. With **Enable automatic analysis when adding** selected, enter a **Reason for change** and go through **Create change draft → Approve change draft → Save approved configuration**. This screen has no apply to operations step. The trigger manager on the console host detects the saved file and applies it.

![Adding an AI analysis target](../assets/06-thr-2-add.png)

When you click **Refresh** 10–20 seconds after saving, **Automatic analysis run status** at the top of the screen has changed to **Running**. Check that the metric source (AMP), the incident workflow, and the notification topic are connected.

You can change the thresholds in **Invocation conditions by target** below by choosing a target and a metric (absolute threshold, rate of increase, re-invocation wait time). Do not change them in this lab. Lowering a threshold or shortening the wait time makes automatic analysis start more often and increases the cost.

After you have checked, turn off the **Use automatic analysis** switch and save in the same order (Create change draft → Approve change draft → Save approved configuration). If you leave it on, an investigation starts every time a threshold is exceeded, and Bedrock charges are incurred.

![Automatic analysis in the Running status](../assets/06-thr-4-running.png)

## 6-9. Other menus

| Menu | What it does |
| --- | --- |
| Monitoring by DB engine, Accounts · Regions (two menus) | Set the DB engines to collect, the DBs to exclude, and the collection accounts and Regions. If you change a value, go through change draft → approval → save → apply to operations in the same order as 6-2 to 6-5. If you remove an engine from collection or include it again, a single apply to operations publishes the auto-discovery settings and the collection settings together. Excluding a DB does not change the DB itself. In this workshop, do not change values; only look at the screens. |
| Daily settings · schema collection | Set the time, storage, and target servers of the feature that collects DB parameters and schemas once a day and compares the changes. Saving changes only the settings file and does not start the collector. The collector and the storage are created by the daily report add-on of the installation wizard, and this workshop does not turn that add-on on. So a notice that there is no installation record appears at the top of the screen, and applying to operations is rejected. In this workshop, do not change values; only look at the screen. |
| SNS notifications | Set the recipient groups (SNS topic, emails, report targets) that receive the daily change report. Saving alone does not request a subscription or send email. For the same reason as above, this workshop does not request subscriptions either. |
| Per-action policies | Save how each diagnosis and action item is handled (the items in the screen below are "Detailed report only · manual action by the user (default)"). This screen does not run DB actions. In this workshop, do not change values; only look at the screen. |
| Register monitored targets | Shows the full list of monitored targets together with the actual collection status (the collection status is filled in only after you click **Load operations collection status**; before that it shows "Operations observation has not been read yet", as in the screen below), and lets you register or change DBs that you operate yourself (self-managed) or exclude them from monitoring. In this workshop, do not change values; only look at the screen. Add RDS and Aurora targets in the wizard of chapter 2. |
| Diagnosis · action catalog | A list for browsing all the diagnosis and action items of each engine. |
| Executions · post-action reports | A screen for viewing the central execution approval records and the central diagnosis records. In this workshop's configuration they are not connected, so the screen is empty. The investigation and action records of chapter 5 are in **AI incident response → DB instance investigations**. |

![Monitoring by DB engine screen](../assets/06-ce-monitoring.png)

![Daily settings and schema collection screen](../assets/06-ce-daily.png)

![SNS notifications screen](../assets/06-ce-sns.png)

![Per-action policies screen](../assets/06-ce-policies.png)

![Register monitored targets screen](../assets/06-ce-targets.png)

![Diagnosis and action catalog](../assets/06-ce-catalog.png)

![Executions and post-action reports screen (upper part)](../assets/06-ce-reports.png)
