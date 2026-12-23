# CloudFront installer console

[한국어](QUICK_START.md) | **English**

One CloudFormation stack creates a CloudFront HTTPS address and a private EC2 installer host. CloudFront connects to the host through API Gateway and a VPC link. Open `ConsoleUrl` from the outputs and select the VPC, subnets and DBs to install to in the web wizard. The monitoring components are deployed to EKS.

This document covers the **standalone installer console**, which has only the installation screens. For the unified console, which also includes AI incident response and Central management, follow [Install the unified console with one CloudFormation stack](../../unified-console/host/QUICK_CREATE_en.md). Each screen is described in the [installer console README](README_en.md).

No separate login server, Cognito or user account registration is needed. You can connect only from the public IPv4 addresses registered in `AllowedClientIPv4` and the optional `AdditionalClientIPv4s` (you cannot connect over IPv6). Anyone who shares the same public IP has the same installation permissions. The default host role is `AdministratorAccess`, so use the console on a network that the operator controls.

## Step-by-step guide

A step-by-step guide with screenshots is in the [workshop source](../workshop/installer/README.md) (Korean).

1. Sign in to the AWS account to install in and select the Region.
2. Download `quick-create.json` of the published release. `host/quick-create.yaml` in the repository is the source with an empty download address and SHA256, so it cannot be used as it is.
3. Choose CloudFormation → Create stack → With new resources (standard) → Upload a template file.
4. Enter the stack name and `AllowedClientIPv4`. In a new account, keep `NetworkMode=New`.
5. Select the check box that acknowledges the creation of IAM resources and create the stack.
6. When the stack reaches `CREATE_COMPLETE`, open `ConsoleUrl` from the outputs. The stack completes after the console on the host responds.
7. In **Base deployment (installation wizard)**, select the VPC and 2 or more private subnets in different Availability Zones. Set the DBs and collection options, and then run **Validate deployment settings** → **Deploy** in step 5.

The network in CloudFormation is **where the installer host runs**. The network in the web console is **where the EKS collectors run**. The VPC and private subnets that the stack created (or that you specified) are filled into the wizard as defaults, and you can also change to another VPC. There must be a network path between EKS and the DBs.

### Stack parameters

| Parameter | Default | Meaning |
|---|---|---|
| `AllowedClientIPv4` | None (required) | Public IPv4 address that is allowed to connect. Do not append `/32` |
| `AdditionalClientIPv4s` | Empty | Additional public IPv4 addresses to allow. Separate them with commas and do not include spaces or `/32`. Up to 16 |
| `NetworkMode` | `New` | `New` creates a network for the host, and `Existing` uses an existing VPC |
| `ExistingVpcId`, `ExistingPrivateSubnet1`, `ExistingPrivateSubnet2` | Empty | Required for `Existing` |
| `VpcCidr` | `10.76.0.0/16` | CIDR range of the VPC to create for `New`. Choose one that does not overlap the networks that you will connect |
| `InstanceType` | `t3.large` | Host instance type (`t3.large`, `t3.xlarge`, `m6i.large`, `m6i.xlarge`) |
| `InstallerImageId` | Empty | Host AMI. If it is empty, the latest Amazon Linux 2023 at the time the stack is created is used |
| `DeployPolicyArn` | `AdministratorAccess` | Deployment permission policy to attach to the host role |
| `ArtifactUrl`, `ArtifactSha256` | Filled in by the release | Download address and SHA256 of the installer code. If the value does not match, the installation stops |

### What the stack creates

- Installer host: one EC2 instance without a public address (encrypted gp3, 40GiB). It downloads the release and verifies the SHA256, installs the deployment tools (`kubectl`, `eksctl`, `helm`, `yq`, `jq`) and the DB clients (`psql`, `sqlcmd`, `redis-cli`, the MySQL client), builds the screens, and runs the console as a service (`dbmon-console`). The setup log is written to `/var/log/dbmon-console-setup.log` on the host.
- Host role: `AmazonSSMManagedInstanceCore`, the policy in `DeployPolicyArn`, and permission to read the configuration parameter and origin secret of this stack. `deploy.sh` and the add-ons run with this role.
- Access path: CloudFront distribution (including the function that checks the client IP) → API Gateway HTTP API → VPC link → port 8800 on the host. The host security group accepts only 8800 from the VPC link.
- With `NetworkMode=New`: a VPC, an internet gateway, 1 public subnet and a NAT gateway, and 2 private subnets in different Availability Zones.

The outputs are `ConsoleUrl`, `InstanceId` (for SSM diagnostics), `VpcId`, `PrivateSubnetIds` and `DistributionId`.

## Place the installer host in an existing VPC

Select `NetworkMode=Existing` and enter the VPC ID and the IDs of 2 private subnets in different Availability Zones. The stack checks that the two subnets are in that VPC and that their Availability Zones differ. The host must download the release and packages, so it needs outbound access through NAT or a central network, and the subnets must have free private IPv4 addresses. The stack does not change the VPC Block Public Access setting of the account. It does not delete the existing network or change routes.

## Updates and cleanup

- Changing the client IP: start a stack update in CloudFormation, keep the template as it is and change only `AllowedClientIPv4`. Connect again after `UPDATE_COMPLETE`. If you open the console from an IP that is not allowed, the block page shows your current client IP.
- If your corporate network or VPN alternates between several public IPv4 addresses: enter the additional addresses that you trust in `AdditionalClientIPv4s`.
- The host AMI is fixed to the one chosen when the stack was created, so an update that changes the client IP does not replace the host. When you apply other changes together, first check in the change set whether `ConsoleHost` is replaced. If the host is replaced, the settings draft and the deployment records on it are lost.
- Updating the installer code: changing UserData in CloudFormation alone does not update the code on the running host. You can clean up monitoring in the existing console and then install again with the new release. If you move the host while keeping the existing monitoring, you must preserve `.console/` and `.generated/` on the host. A new console does not automatically take over the installation of another console.
- Remove monitoring on the **Cleanup** screen of the web console. Do not delete the stack first.
- The network created with `NetworkMode=New` remains even after you delete the stack. Charges stop only after you clean up the resources that use that network, such as EKS, and then delete the NAT gateway, Elastic IP, subnets and VPC yourself. An existing VPC is not cleaned up by this stack.

## Publish the release files (maintainers)

You do not repeat this procedure for each customer account. Once you create the `host/release-hosting.yaml` stack in the publishing account, it serves only the installer code and the workshop through CloudFront OAC while S3 Block Public Access stays on. Use `BucketName` and `DownloadOrigin` from the stack outputs in the commands below.

```bash
cd installer
python3 -m venv .venv-release
. .venv-release/bin/activate
pip install -r console/requirements.txt
python console/host/build-release.py \
  --bucket RELEASE_BUCKET --region ap-northeast-2 \
  --download-origin https://RELEASE_DISTRIBUTION.cloudfront.net \
  --output /tmp/dbmon-releases
python console/host/publish-release.py /tmp/dbmon-releases/RELEASE_ID \
  --profile PUBLISHER_PROFILE --expected-account PUBLISHER_ACCOUNT_ID
```

- `build-release.py` does not call AWS. It creates `dbmon.tgz`, which bundles only the code needed to run, `quick-create.json` with the download address and SHA256 filled in, and `manifest.json` in `<output folder>/<release ID>/`. The release ID is the first 20 characters of the SHA256 of the archive.
- The release contains only `deploy.sh`, `cleanup.sh`, `config.example.yaml` and the runtime directories (`console/`, `scripts/`, `custom-metrics/` and so on). `.console/`, `config.yaml`, documents, tests, images, logs and key files are not included, and the build stops if it finds a file whose content looks like credentials.
- `publish-release.py` checks the account and that the session uses the `Admin` role, checks that the SHA256 of the reviewed files is unchanged, and then uploads them. After the upload, it compares the SHA256 of an anonymous HTTPS download again. Objects in the same release path are not overwritten, so the release address is fixed for each release.
- The CloudFormation `TemplateURL` requires an S3 address, so **download and then upload** a template that is served through CloudFront.

This installer-only release does not contain the repository-root `ai-agent/`, so the daily change report collector cannot be turned on (the installer console and `deploy.sh` reject it before the deployment starts). Use the daily report in the unified release, which ships `installer/` and `ai-agent/` together.

How to open the console through SSM port forwarding and how to run it locally are in the [installer console README](README_en.md).
