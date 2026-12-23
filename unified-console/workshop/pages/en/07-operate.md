# 7. Users and operations

This chapter covers how to add console users and divide permissions, how to upgrade the console to a new release, and where to look when a problem occurs.

## 7-1. Permission groups

The sign-in accounts of the unified console are in an Amazon Cognito user pool, and permissions are set by the **groups** of that user pool. The `admin` user that is created first is in `dbops-installers`, `dbops-approver`, and `dbops-central-admin`.

| Group | What the user can do |
| --- | --- |
| (no group) | View every screen, start AI investigations, and ask questions. Cannot install, approve, or save settings. |
| `dbops-installers` | Configure, run, stop, and clean up in **Install · deploy**, and **AI stack deployment** and removal. The console host uses administrator permissions to create resources, so add only the people in charge of deployment. |
| `dbops-approver` | Approve actions proposed by the AI (5-6). |
| `dbops-central-editor` | Write change drafts in Central management. |
| `dbops-central-approver` | Approve change drafts in Central management. |
| `dbops-central-admin` | Write and approve change drafts, save the configuration, and apply to operations in Central management. |

If the author and the approver are different people, one person cannot change a setting and apply it alone.

## 7-2. Add a user

In the AWS console, open **Amazon Cognito → User pools** and choose the user pool of this console. Its name is `<EnvName>-console` (for example `dbops-lab-console`), and its ID is `UserPoolId` in the stack outputs. In **User management → Users** on the left, click **Create user**.

![Create user in the Cognito user list](../assets/07-cog-1-users.png)

Enter a **User name**, then under **Temporary password** choose **Set a password** and enter a temporary password (12 or more characters, including uppercase letters, lowercase letters, digits, and symbols). Leave the invitation message at **Don't send an invitation**, and give the temporary password to that person directly. You do not have to enter an **Email address**. If you enter one, also select **Mark email address as verified**. Click **Create user**. At the first sign-in, the new user sets a new password as in 1-8.

![The Cognito Create user page](../assets/07-cog-2-create.png)

## 7-3. Add the user to a group

**User management → Groups** on the left lists the five groups of this console. Click the name of the group for the permission you want to grant.

![The Cognito group list](../assets/07-cog-3-groups.png)

Click **Add user to group**, select the user, and click **Add**. To take a permission away, use **Remove user from group** on the same page. A changed group takes effect after that user signs in again.

![Add user to group](../assets/07-cog-5-add.png)

## 7-4. Screens that differ by permission

To see the new user's screens yourself, open the console address in an incognito window of your browser (or in another browser) and sign in as that user. If you cannot use an incognito window, click the signed-in user name at the top right of the unified console to sign out (1-9), sign in as the new user and check, then sign out again and sign in as the administrator `admin`.

The first screen below is what a user who is not in the installation permission group (`dbops-installers`) sees after signing in. **AI stack deployment** shows only the status: the notice "You do not have permission to deploy (dbops-installers group)" appears and the buttons are not shown.

![The AI stack deployment screen of a user without installation permission](../assets/07-role-3-aideploy.png)

Next is the screen of a user who is only in `dbops-central-editor`. "Current central permission: editor" is shown at the top of **Central management**. This user can create change drafts but cannot approve or save them. A user who is in none of the Central management groups is shown as "viewer", and the fields that change values are disabled.

![The Collection intervals screen of a user with author permission](../assets/07-role-4-schedules.png)

## 7-5. Upgrade to a new release

This is how to upgrade the console when a new release comes out. If the release you just installed is the latest, only read this section. When a new release comes out, open the workshop page of that release and follow the steps below.

The console program is upgraded with a CloudFormation stack update. EKS, the collectors, the AI stack, and the saved Central management settings are kept as they are. Before you start, check that **Install · deploy → Deployment job history** has no running job.

1. Download the new `quick-create.json` from Getting started of this workshop.
2. Upload the new file with **CloudFormation → Stacks → select the console stack → Update stack → Make a direct update → Replace existing template → Upload a template file**.
3. On the parameters page, change the two values `ArtifactUrl` and `ArtifactSha256` to the values of the new release. These two keep their previous values, so you must change them yourself. Leave the rest as they are.

| Parameter | Value for this release |
| --- | --- |
| ArtifactUrl | `{{ARTIFACT_URL}}` |
| ArtifactSha256 | `{{ARTIFACT_SHA256}}` |

4. As in 1-6, select the IAM check box and submit. When the stack becomes `UPDATE_COMPLETE`, refresh the browser. The console service restarts during the update, so if the sign-in page appears after you refresh, sign in again.

The update takes 1–2 minutes (measured: 1 min 7 s, 1 min 18 s, 1 min 43 s; from `UPDATE_IN_PROGRESS` to `UPDATE_COMPLETE` in the stack events).

## 7-6. Troubleshooting

| Symptom | Where to check |
| --- | --- |
| 403 at the console address | Check that the current public IP of your PC is in the stack's `AllowedCidrs`. If it has changed, update the stack and change only `AllowedCidrs`. |
| The stack is `CREATE_FAILED` or `ROLLBACK_COMPLETE` | On the **Events** tab, read the reason for the resource that failed first. For an `Existing` network, check that the subnets are private and have a route to the outside. Delete the stack and create it again. |
| Buttons do not appear after sign-in | Check that the user is in the groups described in 7-1. After you change a group, sign out and sign in again. |
| Create monitoring accounts fails | The job log tells you the address it could not connect to and what to check (the DB security group, the outbound rules of the host security group, the routes between the VPCs). If a secret with the same name already exists, use a different secret name or choose the existing secret in the wizard (for SQL Server, it does not stop and only does the database registration again). |
| Base deployment fails | Open the job in **Deployment job history** and read **Last step** and the error at the end of the log. Fix the cause, then deploy again from the wizard. If it failed after EKS was created, the next deployment uses the EKS that was created as it is and continues the installation. |
| The deployment succeeded but there are no metrics | In `Collection path verification` at the end of the deployment log, find the engines that are not ✅. Check the monitoring account, the password secret, and the DB security group. |
| The **Deploy** button of AI stack deployment is disabled | Read the error items in **Prerequisite check** of the review step. The console does not create what is missing for you (security group rules, master secrets, and so on), so fix them yourself and click **Re-check**. If `P10` requires a DB port rule for a subnet, add the rule or remove that subnet in **Step 2 · Network · metrics** of 4-3. |
| AI stack deployment fails partway | In **Results by step** of the job, check the step and the stack that failed. Fix the cause, then click **Run again**. It proceeds in the same order again, and each step is safe to run again. |
| The investigation screen does not connect | If the AI stack does not exist yet or is being deployed, "It connects when AI stack deployment (chapter 4) finishes" is shown. If there is still an error after the deployment is complete, check the status on the **AI stack deployment** screen and click **Refresh AI connection**. |
| An investigation ends with "Insufficient data" | On the incident screen, see what was missing in the **Root cause** tab and the recommendations. If you investigate again while the problem is still in place, the result can differ (5-8). |
| A connection notice on the Central management screen | If the base deployment does not exist yet or is in progress, "It connects when the base deployment (chapter 2) finishes" is shown. If there is still an error after the deployment succeeded, check **Installation overview** and **Deployment job history**. |
| Central management has no **Apply to operations** button | The stack's `CentralOptionsJson` does not contain `["--enable-live-writes"]`. Run the command that the screen shows on the console host, or set the value with a stack update. |

When you need to check on the console host directly, connect with Session Manager as in 3-8. Check the status of the console service with `systemctl status dbops-unified`.
