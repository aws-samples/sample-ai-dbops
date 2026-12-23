#!/usr/bin/env python3
"""Render the unified private host stack, retaining the AI console auth contract.

The original AI web template owns Cognito and approval isolation. This variant
uses a streaming REST API private integration so account VPC Block Public Access
can remain enabled. Run after changing this file to refresh console-host.json.
"""
import copy
import hashlib
import json
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[2]
# Statements that exist only in the scoped AI-only role (ai-agent/web/console-web.yaml).
APPSIGNALS_READ_SIDS = ("ReadApplicationSignals", "ReadTraces")
# kms:Decrypt for the customer managed keys of the journal/approval tables (ai-agent workflow/executor stacks).
# Needed by the AI-only console role; here AdministratorAccess already grants it (the key policies delegate to IAM).
RECORD_KEY_SIDS = ("ReadRecordKeys",)


class Loader(yaml.SafeLoader):
    pass


def intrinsic(loader, suffix, node):
    value = (loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
             else loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
             else loader.construct_mapping(node))
    if suffix == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {suffix if suffix in {"Ref", "Condition"} else "Fn::" + suffix: value}


Loader.add_multi_constructor("!", intrinsic)


def _safe_load(text):
    """yaml.load(text, Loader=Loader) with the SafeLoader-based Loader above."""
    loader = Loader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def ref(name):
    return {"Ref": name}


def sub(value, variables=None):
    return {"Fn::Sub": [value, variables] if variables else value}


def get(name, attribute):
    return {"Fn::GetAtt": [name, attribute]}


def export(suffix):
    return {"Fn::ImportValue": sub("${EnvName}-" + suffix)}


def build():
    """Return the unified host template; no file is written."""
    original = _safe_load((ROOT / "ai-agent/web/console-web.yaml").read_text())
    template = copy.deepcopy(original)
    template["Description"] = (
        "Unified AI DBOps, central management and installation console: "
        "Cognito + CloudFront + streaming REST API + private NLB/EC2. Reuses existing monitoring."
    )
    template["Metadata"] = {
        "AWSToolsMetrics": {"AWSAgentToolkit": "aws-cloudformation@3"},
        "Context": {
            "Must": ["Preserve account VPC Block Public Access", "No public EC2 address or SSH",
                     "Preserve Cognito PKCE, approval isolation and all three application contracts"],
            "Rationale": "HTTP API buffers AI SSE; REST private integration uses STREAM response transfer.",
        },
    }
    params = template["Parameters"]
    params.pop("CloudFrontPrefixListId")
    params["EnvName"]["Default"] = "dbops-unified"
    params["InfraPrefix"]["Default"] = "db-ai-ops"
    params["MfaMode"] = {
        "Type": "String", "Default": "OFF", "AllowedValues": ["OFF", "OPTIONAL", "ON"],
        "Description": "통합 콘솔 MFA 설정. 기본 OFF(아이디·비밀번호 로그인).",
    }
    template["Conditions"]["MfaEnabled"] = {"Fn::Not": [{"Fn::Equals": [ref("MfaMode"), "OFF"]}]}
    params["CreateApiGatewayAccountRole"] = {
        "Type": "String", "Default": "true", "AllowedValues": ["true", "false"],
        "Description": "true: set a new API Gateway CloudWatch Logs role as this Region's account setting (replaces "
                       "the current one). false: only if that role is already set; else the API stage fails.",
    }
    template["Conditions"]["CreateApiGatewayAccountRole"] = {"Fn::Equals": [ref("CreateApiGatewayAccountRole"), "true"]}
    params["InstanceType"] = {"Type": "String", "Default": "t3.large", "AllowedValues": ["t3.large", "m5.large"]}
    params["CodeKey"] = {"Type": "String", "AllowedPattern": r"^unified-console/[a-f0-9]{64}\.tgz$"}
    params["CodeSha256"] = {"Type": "String", "AllowedPattern": "^[a-f0-9]{64}$"}
    params["VpcCidr"] = {"Type": "String", "Default": "10.0.0.0/16",
                         "Description": "Existing VPC CIDR for private EKS/Prometheus connections"}
    params["EksClusterName"]["Default"] = "recording-dbmon-eks"
    params["CentralOptionsJson"] = {"Type": "String", "Default": "[]",
                                   "Description": "Validated central serve argument array; no credentials"}
    params["MetricsSourceJson"] = {"Type": "String", "Default": "{}",
                                  "Description": "Verified cluster/namespace/service/service_port/local_port connection"}
    resources = template["Resources"]
    resources.pop("ConsoleVpcOrigin")
    for logical, name, description in (
        # Shown in the Cognito console next to dbops-approver (ai-agent/web/console-web.yaml). The Cognito console shows a
        # description as written, in either console language: so each is written in both languages.
        ("InstallerUserGroup", "dbops-installers",
         "Install · deploy screens: configure, run, stop and clean up, and AI stack deployment (deployment administrators only)"
         " / 설치 · 배포 화면의 설정·실행·중지·정리와 AI 스택 배포 (배포 관리자만)"),
        ("CentralAdminGroup", "dbops-central-admin",
         "Central management administrator (write, approve and save change drafts) / 중앙 관리 관리자 (변경안 작성·승인·저장)"),
        ("CentralEditorGroup", "dbops-central-editor", "Central management: write change drafts / 중앙 관리 변경안 작성"),
        ("CentralApproverGroup", "dbops-central-approver", "Central management: approve change drafts / 중앙 관리 변경안 승인"),
    ):
        resources[logical] = {
            "Type": "AWS::Cognito::UserPoolGroup",
            "Properties": {"UserPoolId": ref("UserPool"), "GroupName": name, "Description": description},
        }
    resources["MetricsAccessEntry"] = {
        "Type": "AWS::EKS::AccessEntry",
        "Properties": {
            "ClusterName": ref("EksClusterName"), "PrincipalArn": get("ConsoleRole", "Arn"),
            "Type": "STANDARD", "KubernetesGroups": ["dbops-unified-metrics"],
            "AccessPolicies": [{
                "PolicyArn": sub("arn:${AWS::Partition}:eks::aws:cluster-access-policy/AmazonEKSViewPolicy"),
                "AccessScope": {"Type": "cluster"},
            }],
        },
        "Metadata": {"Must": "Prometheus port-forward additionally requires the scoped db-monitoring RoleBinding"},
    }
    # Customer managed key of the origin secret. Retained like the secret it encrypts; the key policy
    # delegates to IAM, and the host role reads through its existing AdministratorAccess (unchanged role).
    resources["OriginSecretKey"] = {
        "Type": "AWS::KMS::Key", "DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain",
        "Properties": {
            "EnableKeyRotation": True,
            "KeyPolicy": {"Version": "2012-10-17", "Statement": [{
                "Sid": "AllowAccountAdministration", "Effect": "Allow",
                "Principal": {"AWS": sub("arn:${AWS::Partition}:iam::${AWS::AccountId}:root")},
                "Action": "kms:*", "Resource": "*"}]},
        },
    }
    resources["OriginSecret"] = {
        "Type": "AWS::SecretsManager::Secret", "DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain",
        "Properties": {
            "Description": "CloudFront-only origin authentication for the unified console",
            "KmsKeyId": ref("OriginSecretKey"),
            "GenerateSecretString": {"PasswordLength": 48, "ExcludePunctuation": True},
        },
        "Metadata": {"Must": "Never expose this secret in browser code, output, or request logs"},
    }
    role = resources["ConsoleRole"]["Properties"]
    role["Description"] = "Unified console host: infrastructure installer plus isolated AI approval interface"
    # The installer is an administrator-operated provisioning console. Preserve
    # its existing deployment authority and explicitly retain the AI flow denies.
    role["ManagedPolicyArns"].append(sub("arn:${AWS::Partition}:iam::aws:policy/AdministratorAccess"))
    statements = role["Policies"][0]["PolicyDocument"]["Statement"]
    statements.extend([
        {"Sid": "ReadOriginSecret", "Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
         "Resource": ref("OriginSecret")},
        {"Sid": "ReadApprovalSession", "Effect": "Allow", "Action": "lambda:InvokeFunction",
         "Resource": sub("arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:${EnvName}-session-read")},
    ])
    for stmt in statements:
        if stmt["Sid"] == "ReadCodeBundle":
            stmt["Resource"] = sub("arn:${AWS::Partition}:s3:::${Bucket}/unified-console/*",
                                   {"Bucket": export("ArtifactsBucket")})
    # Only the artifact bucket must exist when creating the web stack. The AI
    # API discovers its five stacks at runtime; do not couple network/Cognito
    # provisioning to their export creation order.
    statements[:] = [stmt for stmt in statements if stmt["Sid"] != "AskHarness"]
    # The Application Signals reads of the AI-only source template are not
    # copied: AdministratorAccess above already grants them here, and any edit
    # of this role makes CloudFormation report MetricsAccessEntry (its
    # PrincipalArn is this role's Arn) as a conditional replacement on every
    # stack update. The unified host role therefore stays exactly as it was.
    statements[:] = [stmt for stmt in statements if stmt["Sid"] not in APPSIGNALS_READ_SIDS]
    # Same for the table-key read of the AI-only source template (it also imports the AI stacks' exports).
    statements[:] = [stmt for stmt in statements if stmt["Sid"] not in RECORD_KEY_SIDS]
    replacements = {
        "StateMachineArn": sub("arn:${AWS::Partition}:states:${AWS::Region}:${AWS::AccountId}:stateMachine:${EnvName}-incident"),
        "JournalTable": sub("${EnvName}-journal"),
        "ApprovalTableArn": sub("arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${EnvName}-approvals"),
        "ApprovalFunctionName": sub("${EnvName}-approval"),
        "ExecutorFunctionArn": sub("arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:${EnvName}-executor"),
    }

    def replace_exports(value):
        if isinstance(value, dict):
            for suffix, replacement in replacements.items():
                if value == export(suffix):
                    return replacement
            return {key: replace_exports(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace_exports(item) for item in value]
        return value

    role["Policies"][0]["PolicyDocument"]["Statement"] = replace_exports(statements)
    resources["ConsoleRole"]["Metadata"] = {
        "Must": "Only trusted deployment administrators receive console accounts",
        "Rationale": "Installer provisions IAM, EKS, networking and optional integrations; its existing admin scope is retained. "
                     "Task-token use, direct AI executors, approval record writes and AI DB secrets remain explicitly denied. "
                     "This is an administrative console, not a tenant or untrusted-user boundary.",
    }
    resources["NlbSecurityGroup"] = {
        "Type": "AWS::EC2::SecurityGroup",
        "Properties": {
            "GroupDescription": "PrivateLink ingress only, no public ingress rules",
            "VpcId": {"Fn::ImportValue": sub("${InfraPrefix}-VpcId")},
            "SecurityGroupEgress": [{"IpProtocol": "tcp", "FromPort": 8800, "ToPort": 8800,
                                    "CidrIp": ref("VpcCidr"), "Description": "Private unified-console target"}],
        },
    }
    resources["ConsoleSecurityGroup"]["Properties"] = {
        "GroupDescription": "Private unified host accepts only its internal NLB",
        "VpcId": {"Fn::ImportValue": sub("${InfraPrefix}-VpcId")},
        "SecurityGroupIngress": [
            {"IpProtocol": "tcp", "FromPort": 8800, "ToPort": 8800,
             "SourceSecurityGroupId": ref("NlbSecurityGroup"), "Description": "Internal NLB"}],
        "SecurityGroupEgress": [
            {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "CidrIp": "0.0.0.0/0",
             "Description": "AWS APIs, Cognito and verified package downloads via existing NAT"},
            {"IpProtocol": "tcp", "FromPort": 1, "ToPort": 65535, "CidrIp": ref("VpcCidr"),
             "Description": "Selected private monitoring and EKS endpoints"}],
    }
    instance = resources["ConsoleInstance"]
    instance["DeletionPolicy"] = "Retain"
    instance["UpdateReplacePolicy"] = "Retain"
    # The retained host keeps using its security group, and that group's rule
    # references the NLB group. Deleting either one fails the stack deletion.
    for name in ("ConsoleSecurityGroup", "NlbSecurityGroup"):
        resources[name]["DeletionPolicy"] = "Retain"
        resources[name]["UpdateReplacePolicy"] = "Retain"
    instance["Metadata"] = {
        "Must": "Retain host and its encrypted state during deletion/replacement; migrate state before replacing the host",
        "Rationale": "Deployment jobs and generated monitoring state persist in /var/lib/dbops-unified.",
    }
    iprops = instance["Properties"]
    iprops["BlockDeviceMappings"][0]["Ebs"].update(VolumeSize=50, DeleteOnTermination=False)
    iprops["UserData"] = {"Fn::Base64": sub("""#!/bin/bash
set -euo pipefail
dnf install -y python3.11 python3.11-pip nginx docker git jq gettext postgresql15 tar gzip bzip2 unzip redis6
python3.11 -m venv /opt/dbops-runtime
/opt/dbops-runtime/bin/pip install --disable-pip-version-check boto3==1.44.4 PyYAML==6.0.3
id dbops >/dev/null 2>&1 || useradd --system --home-dir /var/lib/dbops-unified --shell /sbin/nologin dbops
usermod -a -G docker dbops
install -d -m 750 /opt/dbops-unified/app
/opt/dbops-runtime/bin/python - <<'PY'
import boto3, hashlib, json, time
from pathlib import Path
s = boto3.Session(region_name='${AWS::Region}')
ssm = s.client('ssm')
for attempt in range(120):
    try:
        cfg = json.loads(ssm.get_parameter(Name='/${EnvName}/console-web/config')['Parameter']['Value'])
        break
    except ssm.exceptions.ParameterNotFound:
        time.sleep(10)
else:
    raise RuntimeError('Console configuration was not created within 20 minutes')
s.client('s3').download_file(cfg['code_bucket'], cfg['code_key'], '/tmp/unified-console.tgz')
assert hashlib.sha256(Path('/tmp/unified-console.tgz').read_bytes()).hexdigest() == cfg['code_sha256']
PY
tar -xzf /tmp/unified-console.tgz -C /opt/dbops-unified/app --no-same-owner
rm /tmp/unified-console.tgz
# kubectl verifies the upstream SHA256 before installation.
KVER=$(curl --fail --silent --show-error https://dl.k8s.io/release/stable.txt)
curl -fsSL "https://dl.k8s.io/release/$KVER/bin/linux/amd64/kubectl" -o /tmp/kubectl
curl -fsSL "https://dl.k8s.io/release/$KVER/bin/linux/amd64/kubectl.sha256" -o /tmp/kubectl.sha256
printf '%s  /tmp/kubectl\\n' "$(cat /tmp/kubectl.sha256)" | sha256sum -c -
install -m 755 /tmp/kubectl /usr/local/bin/kubectl
mkdir -p /tmp/eksctl-install
curl -fsSL https://github.com/eksctl-io/eksctl/releases/latest/download/eksctl_Linux_amd64.tar.gz -o /tmp/eksctl-install/eksctl_Linux_amd64.tar.gz
curl -fsSL https://github.com/eksctl-io/eksctl/releases/latest/download/eksctl_checksums.txt -o /tmp/eksctl-install/checksums.txt
(cd /tmp/eksctl-install && grep 'eksctl_Linux_amd64.tar.gz$' checksums.txt | sha256sum -c - && tar -xzf eksctl_Linux_amd64.tar.gz)
install -m 755 /tmp/eksctl-install/eksctl /usr/local/bin/eksctl
curl -fsSL https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 -o /tmp/get-helm.sh
bash /tmp/get-helm.sh
curl -fsSL https://github.com/mikefarah/yq/releases/latest/download/yq_linux_amd64 -o /usr/local/bin/yq
chmod 755 /usr/local/bin/yq
mkdir -p /tmp/sqlcmd-install
curl -fsSL https://github.com/microsoft/go-sqlcmd/releases/download/v1.10.0/sqlcmd-linux-amd64.tar.bz2 -o /tmp/sqlcmd-install/sqlcmd.tar.bz2
tar -xjf /tmp/sqlcmd-install/sqlcmd.tar.bz2 -C /tmp/sqlcmd-install
install -m 755 /tmp/sqlcmd-install/sqlcmd /usr/local/bin/sqlcmd
ln -sf /usr/bin/redis6-cli /usr/local/bin/redis-cli
/opt/dbops-runtime/bin/python /opt/dbops-unified/app/unified-console/host/prepare.py --region '${AWS::Region}' --env-name '${EnvName}' --infra-prefix '${InfraPrefix}'
""")}
    resources["LoadBalancer"] = {
        "Type": "AWS::ElasticLoadBalancingV2::LoadBalancer",
        "Properties": {
            "Type": "network", "Scheme": "internal", "SecurityGroups": [ref("NlbSecurityGroup")],
            "Subnets": {"Fn::Split": [",", {"Fn::ImportValue": sub("${InfraPrefix}-PrivateSubnets")}]},
            "EnforceSecurityGroupInboundRulesOnPrivateLinkTraffic": "off",
            "LoadBalancerAttributes": [{"Key": "load_balancing.cross_zone.enabled", "Value": "true"}],
        },
        "Metadata": {"Rationale": "REST VPC Link uses PrivateLink; SG has no public ingress. Keep account BPA enabled."},
    }
    resources["TargetGroup"] = {
        "Type": "AWS::ElasticLoadBalancingV2::TargetGroup",
        "Properties": {
            "Port": 8800, "Protocol": "TCP", "TargetType": "instance",
            "VpcId": {"Fn::ImportValue": sub("${InfraPrefix}-VpcId")},
            "HealthCheckProtocol": "HTTP", "HealthCheckPath": "/_host_health",
            "HealthCheckIntervalSeconds": 10, "HealthyThresholdCount": 2, "UnhealthyThresholdCount": 2,
            "Targets": [{"Id": ref("ConsoleInstance"), "Port": 8800}],
            "TargetGroupAttributes": [{"Key": "deregistration_delay.timeout_seconds", "Value": "30"}],
        },
    }
    resources["Listener"] = {
        "Type": "AWS::ElasticLoadBalancingV2::Listener",
        "Properties": {"LoadBalancerArn": ref("LoadBalancer"), "Port": 8800, "Protocol": "TCP",
                       "DefaultActions": [{"Type": "forward", "TargetGroupArn": ref("TargetGroup")}]},
    }
    resources["VpcLink"] = {
        "Type": "AWS::ApiGateway::VpcLink",
        "Properties": {"Name": sub("${EnvName}-console"), "TargetArns": [ref("LoadBalancer")]},
    }
    resources["RestApi"] = {
        "Type": "AWS::ApiGateway::RestApi",
        "Properties": {"Name": sub("${EnvName}-console"), "EndpointConfiguration": {"Types": ["REGIONAL"]},
                       "BinaryMediaTypes": ["*/*"]},
    }
    resources["ProxyResource"] = {
        "Type": "AWS::ApiGateway::Resource",
        "Properties": {"RestApiId": ref("RestApi"), "ParentId": get("RestApi", "RootResourceId"), "PathPart": "{proxy+}"},
    }
    for name, root in (("ProxyMethod", False), ("RootMethod", True)):
        resources[name] = {
            "Type": "AWS::ApiGateway::Method",
            "Properties": {
                "RestApiId": ref("RestApi"), "ResourceId": get("RestApi", "RootResourceId") if root else ref("ProxyResource"),
                # CloudFront sends the stage's API key (x-api-key); a request without it stops at API Gateway.
                "HttpMethod": "ANY", "AuthorizationType": "NONE", "ApiKeyRequired": True,
                "Integration": {
                    "Type": "HTTP_PROXY", "IntegrationHttpMethod": "ANY", "ConnectionType": "VPC_LINK",
                    "ConnectionId": ref("VpcLink"), "ResponseTransferMode": "STREAM", "TimeoutInMillis": 900000,
                    "Uri": sub("http://${LoadBalancer.DNSName}:8800/" + ("" if root else "{proxy}")),
                },
            },
            "Metadata": {"Must": "API key from CloudFront required here; origin secret and Cognito still enforced by the private host."},
        }
        if not root:
            resources[name]["Properties"]["RequestParameters"] = {"method.request.path.proxy": True}
            resources[name]["Properties"]["Integration"]["RequestParameters"] = {
                "integration.request.path.proxy": "method.request.path.proxy"}
    resources["ApiDeployment"] = {
        "Type": "AWS::ApiGateway::Deployment", "DependsOn": ["RootMethod", "ProxyMethod", "Listener"],
        "Properties": {"RestApiId": ref("RestApi")},
    }
    # REST API access logs need the account-wide API Gateway CloudWatch Logs role. AWS::ApiGateway::Account
    # sets that one regional account setting (it replaces a role set before; the new role has the same managed
    # policy). The role is retained so the account setting never points at a deleted role.
    # Optional (CreateApiGatewayAccountRole=false keeps an account setting made elsewhere).
    resources["ApiGatewayLogsRole"] = {
        "Type": "AWS::IAM::Role", "Condition": "CreateApiGatewayAccountRole",
        "DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain",
        "Properties": {
            "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"Service": "apigateway.amazonaws.com"}, "Action": "sts:AssumeRole"}]},
            "ManagedPolicyArns": [sub(
                "arn:${AWS::Partition}:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs")],
        },
    }
    resources["ApiGatewayAccount"] = {
        "Type": "AWS::ApiGateway::Account", "Condition": "CreateApiGatewayAccountRole",
        "Properties": {"CloudWatchRoleArn": get("ApiGatewayLogsRole", "Arn")},
    }
    # DependsOn cannot name a resource whose condition is false; this always-present handle
    # references the account setting only when it is created, so the stage waits for it then.
    resources["ApiGatewayAccountReady"] = {
        "Type": "AWS::CloudFormation::WaitConditionHandle",
        "Metadata": {"AccountSetting": {"Fn::If": ["CreateApiGatewayAccountRole", ref("ApiGatewayAccount"), ""]}},
    }
    # Access log format: request metadata only, never headers (origin secret) or bodies.
    # deploy.py uploads console-host.json to the artifact bucket (TemplateURL), so the 51,200-byte TemplateBody
    # limit does not apply; CloudFormation's limit for an S3 template is 1 MB.
    resources["ApiAccessLogs"] = {
        "Type": "AWS::Logs::LogGroup",
        "Properties": {"LogGroupName": sub("/aws/apigateway/${EnvName}-console-access"), "RetentionInDays": 90},
    }
    # The stage follows the distribution: an update that starts requiring the API key first makes CloudFront
    # send it (an API that does not require it ignores the header), then switches the stage.
    resources["ApiStage"] = {
        "Type": "AWS::ApiGateway::Stage", "DependsOn": ["ApiGatewayAccountReady", "Distribution"],
        "Properties": {"RestApiId": ref("RestApi"), "DeploymentId": ref("ApiDeployment"), "StageName": "console",
                       "TracingEnabled": True,
                       "AccessLogSetting": {
                           "DestinationArn": get("ApiAccessLogs", "Arn"),
                           "Format": json.dumps({
                               "requestId": "$context.requestId", "ip": "$context.identity.sourceIp",
                               "requestTime": "$context.requestTime", "httpMethod": "$context.httpMethod",
                               "path": "$context.path", "status": "$context.status",
                               "responseLength": "$context.responseLength"}, separators=(",", ":"))},
                       "MethodSettings": [{"HttpMethod": "*", "ResourcePath": "/*", "DataTraceEnabled": False,
                                           "ThrottlingBurstLimit": 100, "ThrottlingRateLimit": 50}]},
    }
    # API key of the CloudFront origin requests. Its value is the origin secret, resolved by CloudFormation
    # (never in the template); usage plan = stage association only, no quota (the stage throttles).
    resources["OriginApiKey"] = {
        "Type": "AWS::ApiGateway::ApiKey",
        "Properties": {"Name": sub("${EnvName}-console-cloudfront"), "Enabled": True,
                       "Description": "Sent by CloudFront only (x-api-key origin header)",
                       "Value": sub("{{resolve:secretsmanager:${OriginSecret}:SecretString}}")},
    }
    resources["OriginUsagePlan"] = {
        "Type": "AWS::ApiGateway::UsagePlan",
        "Properties": {"UsagePlanName": sub("${EnvName}-console-cloudfront"),
                       "ApiStages": [{"ApiId": ref("RestApi"), "Stage": ref("ApiStage")}]},
    }
    resources["OriginUsagePlanKey"] = {
        "Type": "AWS::ApiGateway::UsagePlanKey",
        "Properties": {"KeyId": ref("OriginApiKey"), "KeyType": "API_KEY", "UsagePlanId": ref("OriginUsagePlan")},
    }
    api_version = hashlib.sha256(json.dumps(
        [resources["RootMethod"], resources["ProxyMethod"], resources["ProxyResource"]],
        sort_keys=True).encode()).hexdigest()[:12]
    deployment_id = "ApiDeployment" + api_version
    resources[deployment_id] = resources.pop("ApiDeployment")
    resources["ApiStage"]["Properties"]["DeploymentId"] = ref(deployment_id)
    dist = resources["Distribution"]
    distcfg = dist["Properties"]["DistributionConfig"]
    distcfg["Comment"] = sub("${EnvName}: unified AI, central and installer console")
    distcfg["Origins"] = [{
        "Id": "console", "DomainName": sub("${RestApi}.execute-api.${AWS::Region}.amazonaws.com"),
        "OriginPath": "/console",
        "CustomOriginConfig": {"OriginProtocolPolicy": "https-only", "OriginSSLProtocols": ["TLSv1.2"],
                               "OriginReadTimeout": 60, "OriginKeepaliveTimeout": 5},
        "OriginCustomHeaders": [{"HeaderName": "X-DBOps-Origin",
                                 "HeaderValue": sub("{{resolve:secretsmanager:${OriginSecret}:SecretString}}")},
                                {"HeaderName": "x-api-key",
                                 "HeaderValue": sub("{{resolve:secretsmanager:${OriginSecret}:SecretString}}")}],
    }]
    # API Gateway needs its own Host. Nginx supplies the public host to the BFF.
    distcfg["DefaultCacheBehavior"]["OriginRequestPolicyId"] = "b689b0a8-53d0-40ab-baf2-68738e2966ac"
    distcfg["CustomErrorResponses"] = [
        {"ErrorCode": code, "ErrorCachingMinTTL": 0} for code in (400, 403, 404, 500, 502, 503, 504)]
    resources["UserPool"]["DeletionPolicy"] = "Retain"
    resources["UserPool"]["UpdateReplacePolicy"] = "Retain"
    resources["UserPool"]["Properties"]["EnabledMfas"] = {
        "Fn::If": ["MfaEnabled", ["SOFTWARE_TOKEN_MFA"], ref("AWS::NoValue")],
    }
    resources["UserPool"]["Metadata"] = {
        "com.aws.cloudformation.Context": {
            "why": "Shared password sign-in; MFA defaults OFF at the operator's request and remains configurable.",
            "must": ["Preserve the user pool identity and existing users/groups", "Keep self-signup disabled",
                     "Omit enabled MFA methods when MfaMode is OFF; Cognito rejects OFF with an enabled method"],
        },
    }
    resources["WebConfigParam"]["Properties"]["Value"] = sub(
        '{"user_pool_id":"${UserPool}","client_id":"${UserPoolClient}",'
        '"domain":"${UserPoolDomain}.auth.${AWS::Region}.amazoncognito.com",'
        '"public_host":"${PublicHost}","approver_group":"${ApproverGroup}",'
        '"code_bucket":"${Bucket}","code_key":"${CodeKey}","code_sha256":"${CodeSha256}",'
        '"origin_secret_arn":"${OriginSecret}","account_id":"${AWS::AccountId}",'
        '"eks_cluster_name":"${EksClusterName}",'
        '"central_options":${CentralOptionsJson},"metrics_source":${MetricsSourceJson}}',
        {"Bucket": export("ArtifactsBucket"),
         "PublicHost": {"Fn::If": ["CustomDomain", ref("DomainName"), get("Distribution", "DomainName")]}})
    template["Outputs"]["OriginApiId"] = {"Value": ref("RestApi")}
    template["Outputs"]["HostRoleArn"] = {"Value": get("ConsoleRole", "Arn")}
    template["Outputs"]["TargetGroupArn"] = {"Value": ref("TargetGroup")}
    return template


def rendered(template):
    """Exact text of console-host.json for a built template."""
    return json.dumps(template, ensure_ascii=False, indent=2) + "\n"


def main():
    destination = Path(__file__).with_name("console-host.json")
    destination.write_text(rendered(build()))
    print(destination)


if __name__ == "__main__":
    main()
