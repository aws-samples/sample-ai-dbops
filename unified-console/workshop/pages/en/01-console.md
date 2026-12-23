# 1. Create the unified console

In this chapter, you create the unified console with CloudFormation and sign in for the first time. CloudFormation creates the AWS resources described in a template and manages them as a group called a **stack**. The stack you create here contains the console host (EC2), sign-in (Cognito), and the HTTPS address (CloudFront). You create the EKS cluster for monitoring and the AI stack from the console screens in chapters 2 and 4.

## 1-1. Start creating the stack

Sign in to the AWS console and check the account and the **Asia Pacific (Seoul)** Region at the top right. They must be the account and Region where the DBs to monitor are. Enter `CloudFormation` in the search box to open the service, then click **Create stack → With new resources (standard)**. If a box announcing a new feature covers the **Create stack** button, click the **X** on the box to close it.

![The Create stack menu on the CloudFormation stack list](../assets/01-cfn-1-create.png)

## 1-2. Upload the template

Click **Choose an existing template → Upload a template file → Choose file** and select the `quick-create.json` file you downloaded in Getting started. When an S3 URL appears below the file name, click **Next**. This S3 URL is only the location of the uploaded template, not the console address.

![The page after uploading the template file](../assets/01-cfn-2-upload.png)

## 1-3. Name, sign-in, and allowed addresses

Fill in the stack name and the **1. Console name and sign-in** group. The descriptions on this page are shown in English (CloudFormation cannot display Korean in template descriptions). The table below explains each item.

| Item | Value to enter |
| --- | --- |
| Stack name | The name of this stack. The example in the screenshots is `dbops-lab-console`. |
| EnvName | The prefix of the names of the resources this installation creates. It can be up to 24 characters of lowercase letters, digits, and hyphens. If this is your first time, you can enter `dbops-lab` as in the example. The name of the AI stack you create in chapter 4 also starts with this value (`dbops-lab-gateway` and so on). If the unified console has already been installed in this account, use a different name, and make sure neither name starts with the other (if `dbops-lab` exists, avoid `dbops-lab2`). You cannot change it after creation. |
| AdminEmail | An address where you, the administrator, can receive email. It is used for account recovery. Required. |
| AdminPassword | The **temporary** password of `admin`, the first user that is created. There is no default, so choose one and enter it yourself (12 or more characters, including uppercase letters, lowercase letters, digits, and symbols, with no spaces). The value in the field is masked. You change it to a new password at your first sign-in. |
| MfaMode | Leave it as it is (`OFF`). |
| AllowedCidrs | The public IPv4 ranges allowed to access the console. Enter the public IP of your PC that you checked in Getting started, with `/32` appended (for example, `203.0.113.7/32`). Do not enter the shared range of a company NAT or VPN. If several people need access, separate each PC's `/32` with commas. `/0` is not accepted. Required. |

![Stack name and the console name, sign-in, and allowed addresses](../assets/01-cfn-3-params-1.png)

## 1-4. Console host network

The **2. Console host network** group sets which network the console host (EC2) is placed in. You choose where to install EKS in the wizard in chapter 2, not here.

**This guide uses `Existing`.** This places the console host in the same VPC as the DBs. In chapter 2, the console host connects directly to the DBs to create the monitoring accounts, so if it is in the same VPC, there is nothing else to connect.

| Item | Value to enter |
| --- | --- |
| NetworkMode | Choose `Existing`. |
| ExistingVpcId | The ID of the VPC where the DBs are (starts with `vpc-`). To find it, see **Find the VPC and subnet IDs** below this table. |
| ExistingPrivateSubnet1, ExistingPrivateSubnet2 | Enter one private subnet ID of that VPC in each (starts with `subnet-`). The two subnets must be in different Availability Zones and must be able to reach the internet through a NAT gateway. If there are three or more private subnets, choose any two that meet these conditions. |
| VpcCidr | Leave it as it is. It is used only with `New`. |

![Choosing the console host network](../assets/01-cfn-3-params-2.png)

**Find the VPC and subnet IDs.** Open the AWS console in a new tab to find them.

1. In **Aurora and RDS → Databases**, click the DB to monitor and open the **Connectivity & security** tab. For Aurora, click the instance under the cluster (for example, `labdb-pg-1`), not the cluster (for example, `labdb-pg`). If you click the cluster, **Security group rules** does not appear on this tab. Under **Security group rules** at the bottom of the tab, click the security group name.
2. The security group page opens. **VPC ID** is the VPC where the DB is. Do not close this page, because you use it again below.
3. Open **VPC → Subnets**. Choose that VPC in **Filter by VPC** at the top left to show only the subnets of that VPC. Click the subnets one at a time and look at the **Route table** tab at the bottom. If the value to the right in the `0.0.0.0/0` row starts with `nat-`, it is a private subnet. If it starts with `igw-`, it is a public subnet and cannot be used.
4. Choose two private subnets with different **Availability Zone** values. If there are three or more, any two will do. Note the **Subnet ID** and **IPv4 CIDR** of the two subnets as in the table below.

| Value to note | Where it is used | Example |
| --- | --- | --- |
| VPC ID | `ExistingVpcId` | `vpc-0a1b2c3d4e5f67890` |
| ID of subnet 1 | `ExistingPrivateSubnet1` | `subnet-0a1b2c3d4e5f60001` |
| ID of subnet 2 | `ExistingPrivateSubnet2` | `subnet-0a1b2c3d4e5f60002` |
| IPv4 CIDR of subnet 1 | **Source** of the DB security group rule below | `10.0.1.0/24` |
| IPv4 CIDR of subnet 2 | **Source** of the DB security group rule below | `10.0.2.0/24` |

**Open the DB security group.** The subnets you just chose must be able to connect to the DBs. If the DB security group already allows the whole VPC range, no new rule is needed. However, opening it with the single VPC range also lets subnets you did not choose connect to the DBs, so in this lab you limit access to each chosen subnet.

1. On the security group page from step 2 above, click **Edit inbound rules**.
2. Click **Add rule**. For **Type**, choose the one that matches the DB (`MYSQL/Aurora` is 3306, `PostgreSQL` is 5432, `MSSQL` is 1433). For **Source**, enter the IPv4 CIDR of the subnet that you noted in the table above (for example, `10.0.1.0/24`).
3. Add one rule for each subnet and each DB type, then click **Save rules**. For example, if you use 3 DB engines from 2 private subnets, there are 2 × 3 = 6 rules.

If you also use the subnets you chose here as the subnets for the AI in 4-3, you do not need to add more rules.

> If you choose `New`, a new VPC is created for the console host. You must then set up the connection to the VPC where the DBs are (peering, routes, security groups) yourself. This guide does not cover it.

## 1-5. Optional settings

In the **3. Existing monitoring and AI** group, change only the `CentralOptionsJson` field. Delete the `[]` in the field and enter the value below exactly as it is. Leave the other fields as they are.

```text
["--enable-live-writes"]
```

This value is required to apply the settings you save in chapter 6 to the cluster with a button on the screen (**Apply to operations**). If you do not enter it now, you can add it later with a stack update (7-6).

| Item | Value to enter |
| --- | --- |
| InfraPrefix, EksClusterName, EksAccessEntry, MetricsSourceJson | For a first installation, leave them as they are. They are used only to connect an EKS cluster where monitoring is already installed. |
| CentralOptionsJson | If you enter `["--enable-live-writes"]`, you can apply settings to the cluster in chapter 6 with the **Apply approved change to operations** button on the screen. If you leave the default `[]`, Central management only saves the settings, and to apply them to the cluster you must run a command on the console host yourself. |

Leave the **4. Release and advanced settings** group as it is. `ArtifactUrl` and `ArtifactSha256` are values filled in by the release, and changing them stops the installation.

![The existing monitoring and AI group and CentralOptionsJson](../assets/01-cfn-3-params-3.png)

## 1-6. Review and submit

Click **Next** to go to the stack options page. Leave the options as they are, select the check box at the bottom of the page (acknowledging the creation of IAM resources), and click **Next**. This check box confirms that the template creates an IAM role for the console host.

![The check box for creating IAM resources](../assets/01-cfn-4-iam.png)

On the review page, check the values you entered and click **Submit** at the bottom.

![The Submit button on the review page](../assets/01-cfn-5-submit.png)

## 1-7. Creation complete and the console address

The stack changes to `CREATE_IN_PROGRESS`. You can watch the progress on the **Events** tab. Wait until the **row with the stack name**, not an individual resource, becomes `CREATE_COMPLETE`. It takes 12–16 minutes (measured range 12 min 30 s to 15 min 57 s, 9 runs). If you see `CREATE_FAILED` or `ROLLBACK_COMPLETE`, see Troubleshooting in chapter 7.

![CREATE_COMPLETE on the Events tab](../assets/01-cfn-6-events.png)

Open the **Outputs** tab and open the `https://…cloudfront.net/` address of `ConsoleUrl`. You use the other outputs in chapter 7 when you add users or look into problems.

![ConsoleUrl on the Outputs tab](../assets/01-cfn-7-outputs.png)

Record the names you will type in confirmation windows later and the outputs you need for cleanup. You can fill in the DB identifiers in the next chapter. **Do not write passwords or secret values in this table.**

| Name | My value | Where to find it |
| --- | --- | --- |
| Console stack name |  | The name you entered in CloudFormation in 1-3 |
| EnvName |  | The console name prefix you set in 1-3 |
| Project name |  | The name you will set in the base deployment wizard in 2-2 |
| EKS cluster name |  | The name you will set in 2-3 |
| DB identifiers |  | The identifier of each DB you will choose in 2-4 |
| InstanceId |  | The **Outputs** tab of this stack (console host) |
| UserPoolId |  | The **Outputs** tab of this stack (Cognito) |
| ArtifactBucket |  | The **Outputs** tab of this stack (bucket that stores the release) |

| Confirmation window | Name to type |
| --- | --- |
| 2-7 base deployment, 8-3 Application Signals removal, 8-4 resource cleanup | Project name |
| Chapter 3 add-on installation and applying settings | Project name |
| 4-6 AI stack deployment | EnvName |
| 8-2 AI stack removal | `delete ` + EnvName (for example, `delete dbops-lab`) |
| 8-5 DB account cleanup | `DELETE-DBOPS-USERS`, after checking the list (confirm with the owner of that DB) |
| 8-6 console stack deletion | Console stack name |

## 1-8. First sign-in

On the sign-in page, enter `admin` for Username and the `AdminPassword` value you set in 1-3 for Password, then click **Sign in**. The sign-in page is provided by Amazon Cognito, so it is shown in English. If you get a 403, check that your current public IP is included in `AllowedCidrs`.

![The unified console sign-in page](../assets/01-login-1.png)

At your first sign-in, a page for setting a new password appears. The password must be 12 or more characters and include uppercase letters, lowercase letters, digits, and symbols. When the conditions are met, the list below turns green. Enter the same value in both fields and click **Send**.

![The page for setting a new password](../assets/01-login-2-change.png)

## 1-9. Look around the console

After you sign in, the **Operations workspace** opens. The left menu has three groups: **Install · deploy** (chapters 2–3), **AI incident response** (chapters 4–5), and **Central management** (chapter 6). The three cards in the middle are shortcuts to the same groups. At your first sign-in, the **Install · deploy** and **Central management** cards show "Connection configured" and the **AI incident response** card shows "Awaiting AI stack deployment" (see the screenshot below). "Connection configured" means that the feature is ready in the console, not that anything is installed. The AI incident response card changes when you deploy the AI stack in chapter 4.

At the top right are the display time zone, the signed-in user (click to sign out), the console language, and the theme switch (light/dark).

![The Operations workspace after sign-in](../assets/01-home-1.png)

Choose the console language in the language menu (the globe icon) at the top right. The console opens in Korean the first time; choose **English** and the page reloads in English. The choice is kept in this browser. The screenshots in this workshop show the English console.

![The language menu at the top right](../assets/01-home-3-language.png)
