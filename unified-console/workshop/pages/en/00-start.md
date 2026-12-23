# Getting started

In this workshop, you **create the AI DBOps unified console with CloudFormation**, and then use that one console to go from **installing DB monitoring → AI incident investigation and action → central management of monitoring settings**. In the last chapter, you delete everything you created in the workshop.

The unified console brings three workspaces together on one web screen.

| Workspace | What you do | Chapters in this workshop |
| --- | --- | --- |
| **Install · deploy** | Create the EKS collection environment (Prometheus, Grafana, and a collector for each DB) in the VPC you choose, connect the DBs to monitor, and install add-ons. | Chapters 2 and 3 |
| **AI incident response** | After you deploy the AI stack, enter a symptom of a DB or an application service, and the AI investigates metrics, sessions, and queries and proposes a cause and actions. Only actions that a person approves are run. | Chapters 4 and 5 |
| **Central management** | Change settings such as collection intervals, collection scripts, notifications, monitored targets, and AI analysis thresholds on the screen, and manage them in the order change draft → approval → save → apply to operations. | Chapter 6 |

## What runs where?

| Location | What happens there |
| --- | --- |
| Browser on your PC | You read this workshop and operate the AWS console and the unified console. Only the Grafana port connection in 2-9, which is an optional step, requires AWS CLI v2 and the Session Manager plugin on your PC. You do not install Kubernetes tools. |
| Console host (one EC2 instance in your account) | Runs the unified console. It receives the deploy and cleanup commands you click on the screen and creates and deletes AWS resources. The command line tools it needs are already on this server. |
| EKS cluster for monitoring | You create it in chapter 2. The collector (exporter) for each DB, Prometheus, and Grafana keep running here. |
| AI stack | You create it in chapter 4. It consists of an Amazon Bedrock AgentCore agent, diagnosis and action Lambda functions, and a Step Functions workflow, and it connects to the DBs from the same VPC as the DBs. |

Even if you close the browser, a deployment job that you started on the console host keeps running. When you connect again, you can pick it up in **Deployment job history**.

Metrics flow in the order **DB → collector (exporter) → Prometheus → Grafana**. The AI reads the same metrics from Amazon Managed Service for Prometheus (AMP), so you turn on **Metric mirror for AI incident response** in chapter 2.

## Order of the workshop

| Chapter | What you do | When to move on | Time it takes |
| --- | --- | --- | --- |
| 1. Create the unified console | Create the CloudFormation stack and sign in for the first time. | The stack is `CREATE_COMPLETE` and you are signed in to the console. | Stack creation 12–16 minutes |
| 2. Install monitoring | Create the monitoring accounts and deploy EKS and the collectors with the wizard. | The deployment job is **Succeeded** and the collectors appear in Installations. | Deployment about 21–25 minutes (of which creating the EKS cluster takes 15–20 minutes) |
| 3. Add-ons and app registration | Enable the add-ons you need and register apps with Application Signals. | The add-on status is **On** and the services are reporting. | Application Signals installation 1 minute, one app registration 30 seconds |
| 4. AI stack deployment | Deploy the stack that AI incident response needs from the console. | The AI stack deployment screen shows **Connected**. | Deployment 23 minutes |
| 5. AI incident investigation | Create a lock situation, start an investigation, and approve the action. | The investigation result and the action record are kept. | One DB investigation 5–7 minutes (up to the approval request), one service investigation 4–7 minutes |
| 6. Central management | Change a setting to create a change draft, then approve, save, and apply it. | The change is recorded in **Configuration changes · audit log**. | Applying to operations once 2 minutes |
| 7. Users and operations | Add users and give them permission groups. See how to troubleshoot problems. | - | - |
| 8. Cleanup | Delete what you created, in reverse order. | Check the DB accounts and lab objects in 8-5 and the leftover AWS resources in 8-7, and leave the DBs and network that existed before the workshop as they are. | AI stack removal 33–36 minutes, monitoring cleanup 13–20 minutes, console stack deletion 5 minutes |

If you follow the workshop from start to finish, the waiting time alone is about 2.5 hours. The times were measured 2–9 times on a setup with 3 DBs registered and can vary with your environment.

Even after you work through every table in chapter 8, the DBs, VPC, and NAT gateways that existed before the workshop, the default service resources, and the account-level enablement of Application Signals remain. Check with the original owner whether to delete them. DB monitoring works once you finish chapter 2 alone. In chapters 3–6 you can do only the parts you need, but **chapter 5 requires chapter 4 to be finished**.

## Prerequisites

- **An AWS account and administrator permissions.** You must be able to create EKS, EC2, IAM, CloudFormation, CloudFront, and Cognito resources.
- **Region.** The screens in this guide are for Asia Pacific (Seoul), `ap-northeast-2`.
- **The public IP address of your PC.** Open [Check your public IP](https://checkip.amazonaws.com/) and it shows a number. Add `/32` to the end and write it down (for example, `203.0.113.7/32`). In 1-3, you enter it as the address that is allowed to access the console.
- **An email address that can receive mail.** In 1-3, you enter it as the administrator address.
- **The DBs to monitor and their administrator (master) passwords.** This workshop does not create DBs for you. The screen examples use three lab DBs in one VPC: `labdb-mysql` (Aurora MySQL), `labdb-pg` (Aurora PostgreSQL 17), and `labdb-mssql` (RDS SQL Server). You enter the administrator passwords in 2-1 when you create the monitoring accounts.
- **The VPC that contains the DBs, and two or more private subnets.** The subnets must be in different Availability Zones and must be able to reach the internet through a NAT gateway. You place the console host (1-4), EKS (2-3), and the AI (4-3) in these subnets. 1-4 explains how to find the IDs.
- **Inbound rules on the DB security groups.** They must allow connections from the IP ranges of the private subnets above to the DB ports (MySQL 3306, PostgreSQL 5432, SQL Server 1433). This is because the console host and the AI connect to the DBs directly from those subnets. 1-4 also explains how to add the rules.

> **Do not do chapter 5 on a production DB.** Chapter 5 creates lock waits on purpose and runs the actions the AI proposes (such as ending sessions). Use a DB dedicated to the workshop.

In this guide, "secret" always means an AWS Secrets Manager secret. Chapters 2–3 and chapters 4–5 both use this one word, as the unified console screens do.

### To do the AI part too (chapters 4–5)

The AI in chapters 4–5 investigates all the DBs you registered for monitoring in chapter 2. You do not register DBs separately for the AI. However, to approve an action the AI proposes and actually **run** it, you choose the DBs to run actions on in chapter 4, and those DBs must meet the conditions below. The review screen in chapter 4 checks the same conditions and tells you what is missing.

| Condition | Details |
| --- | --- |
| Investigation targets | All the DBs you registered for monitoring in chapter 2 (Aurora MySQL and Aurora PostgreSQL clusters, RDS MySQL and RDS PostgreSQL instances, RDS SQL Server, ElastiCache). If you add or remove monitored targets later, the AI's investigation targets change with them. You do not need to deploy the AI stack again. |
| DBs to run actions on | Actions run only on MySQL and on PostgreSQL **17 or later** (both Aurora and RDS). In chapter 4, you choose one DB per engine and can choose up to 4 more DBs of the same engine. DBs you do not choose, read replicas, PostgreSQL 16 or earlier, and SQL Server are diagnosed only. The screens in this guide are an example with `labdb-pg` and `labdb-mysql` chosen. |
| Location | The DBs to run actions on must be in one VPC and use the default ports (PostgreSQL 5432, MySQL 3306). |
| Master secret | For each DB to run actions on, the name and password of the administrator (master) account must be stored in Secrets Manager (JSON, with the `username` and `password` keys). If there is a master secret managed by RDS, use it. If not, create one with the steps below. |
| Security group | The same as the inbound rules in the prerequisites. If a DB to run actions on does not have these rules, the review screen in chapter 4 shows an error and you cannot deploy. For DBs that no action is run on, you can deploy without the rules, but the AI cannot connect to those DBs and investigates them with AWS metrics and logs only. |
| Model | The account must be able to use the Claude Sonnet 5 model in Amazon Bedrock. How to check this is described below. |
| Lambda limit | The account's Lambda concurrency limit (`Concurrent executions`) must be 102 or higher. Most accounts have 1,000, but a newly created account can start lower than this. In **Service Quotas** in the AWS console, check the `Concurrent executions` value for AWS Lambda and request an increase if it is not enough. Approval can take time, so do this in advance. The review screen in chapter 4 checks the same thing (`P18`). |

**Create a master secret (only if there is none).** In **Secrets Manager** in the AWS console, click **Create → Store a new secret** at the upper right.

1. For the secret type, choose **Credentials for Amazon RDS database**.
2. In **User name** and **Password**, enter the administrator account and password of that DB.
3. Leave **Encryption key** as `aws/secretsmanager`. A secret encrypted with a KMS key you created yourself shows as an error on the review screen in chapter 4.
4. In the **Database** list below, choose that DB and click **Next**.
5. Set **Secret name** to `<DB identifier>/<engine>/master`. In place of `<engine>`, enter `postgresql` or `mysql` (for example, if the DB is `labdb-pg`, `labdb-pg/postgresql/master`). With this name, the secret appears in the list in chapter 4 right away. If you gave it a different name, enter the name directly in chapter 4.
6. Leave the rest as it is and click **Next**, **Next**, and **Store** in turn.

**Check the Bedrock model.** In **Amazon Bedrock → Model catalog** in the AWS console, find and open **Claude Sonnet 5** and click **Open in playground**. If a form that asks about your use case appears, fill it in and submit it. You need to do this only once per account. If the chat screen opens without a form, the account can already use the model. The review screen in chapter 4 does not check this item, so check it here.

## Access and cost

The unified console opens only when you **pass both of two checks**. You must connect from the public IPv4 range registered in CloudFormation, and you must sign in with a user name and password. Anyone who uses the public IP of the same company NAT or VPN can get as far as the sign-in screen, so register only addresses of networks that the operator controls. The console host's role has administrator permissions in order to create resources, so give the installation permission only to the people in charge of deployment (chapter 7).

Charges apply to the EC2 instance, EBS, CloudFront, API Gateway, and internal load balancer for the console, and to the NAT Gateway when you create a new network. The EKS cluster, nodes, disks, and AMP in chapter 2, the add-ons in chapter 3, and Lambda, Bedrock model invocations, and AgentCore in chapters 4–5 are also billed for what you use. When you finish the workshop, clean up in the order of chapter 8.

## Download the installation file

{{DOWNLOAD}}

`quick-create.json` is the file you upload to CloudFormation. You do not need to extract it or edit its contents. The console host downloads the console program itself and verifies its SHA256.
