#!/usr/bin/env python3
"""Render the standalone unified-console stack without external stack exports.

Keep console-host.json unchanged for existing-infrastructure deployments. This
variant adds the installer's optional network and pins its initial host AMI.
Only the console is bootstrapped; monitoring and AI are configured afterwards.
"""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CONTEXT = "com.aws.cloudformation.Context"
NETWORK_PARAMETERS = (
    "NetworkMode", "ExistingVpcId", "ExistingPrivateSubnet1",
    "ExistingPrivateSubnet2", "VpcCidr", "InstallerImageId",
    "ArtifactUrl", "ArtifactSha256",
)
NETWORK_RESOURCES = (
    "Vpc", "InternetGateway", "GatewayAttachment", "PublicSubnet", "PublicRoutes",
    "PublicRouteAssociation", "PublicDefaultRoute", "NatAddress", "NatGateway",
    "PrivateSubnet1", "PrivateSubnet2", "PrivateRoutes",
    "PrivateRouteAssociation1", "PrivateRouteAssociation2", "PrivateDefaultRoute",
    "LookupRole", "LookupLogs", "NetworkLookup", "PinnedHostImage", "OriginNetwork",
)


def ref(name):
    return {"Ref": name}


def get(name, attribute):
    return {"Fn::GetAtt": [name, attribute]}


def sub(value, variables=None):
    return {"Fn::Sub": [value, variables] if variables else value}


def selected(new, existing):
    return {"Fn::If": ["CreateNetwork", ref(new), ref(existing)]}


def context(resource, why, *must):
    metadata = resource.setdefault("Metadata", {})
    # Changed resources use the structured context below; do not duplicate the
    # source template's equivalent legacy Must/Rationale paragraphs.
    metadata.pop("Must", None)
    metadata.pop("Rationale", None)
    metadata[CONTEXT] = {"why": why, "must": list(must)}


def replace_imports(value):
    """Replace only known source contracts and fail closed on any new import."""
    if isinstance(value, dict):
        if "Fn::ImportValue" in value:
            imported = value["Fn::ImportValue"]
            name = imported.get("Fn::Sub") if isinstance(imported, dict) else imported
            contracts = {
                "${InfraPrefix}-VpcId": selected("Vpc", "ExistingVpcId"),
                "${InfraPrefix}-PrivateSubnets": {
                    "Fn::Join": [",", [selected("PrivateSubnet1", "ExistingPrivateSubnet1"),
                                      selected("PrivateSubnet2", "ExistingPrivateSubnet2")]],
                },
                "${EnvName}-ArtifactsBucket": ref("ConsoleArtifactBucket"),
            }
            if name not in contracts:
                raise ValueError(f"Unexpected external stack dependency: {name}")
            return copy.deepcopy(contracts[name])
        return {key: replace_imports(item) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_imports(item) for item in value]
    return value


def cache_release_script():
    """Same bounded, verified public-code download on creation and updates."""
    return """RELEASE_FILE=$(mktemp /tmp/dbops-release.XXXXXX)
trap 'rm -f "$RELEASE_FILE"' EXIT
curl --proto '=https' --proto-redir '=https' --tlsv1.2 --fail --silent --show-error --location --retry 3 --max-time 600 --max-filesize 104857600 '${ArtifactUrl}' -o "$RELEASE_FILE"
printf '%s  %s\\n' '${ArtifactSha256}' "$RELEASE_FILE" | sha256sum --check -
export RELEASE_FILE
/opt/dbops-runtime/bin/python - <<'PY'
import hashlib, os
from pathlib import Path
import boto3
from botocore.config import Config
p = Path(os.environ["RELEASE_FILE"])
data = p.read_bytes()
assert 0 < len(data) <= 104857600, "Invalid release archive size"
assert hashlib.sha256(data).hexdigest() == '${ArtifactSha256}', "Invalid release checksum"
s = boto3.Session(region_name='${AWS::Region}')
assert s.client('sts').get_caller_identity()['Account'] == '${AWS::AccountId}', "Wrong host account"
s.client('s3', config=Config(connect_timeout=5, read_timeout=60,
    retries={'total_max_attempts': 3, 'mode': 'standard'})).put_object(
    Bucket='${ConsoleArtifactBucket}', Key='unified-console/${ArtifactSha256}.tgz',
    Body=data, ExpectedBucketOwner='${AWS::AccountId}', ServerSideEncryption='AES256',
    ContentType='application/gzip', Metadata={'sha256': '${ArtifactSha256}'})
PY
"""


def readiness_script():
    """Check the real module processes without requiring AI or EKS resources."""
    return """import json, re
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

client = build_opener(ProxyHandler({}))
def check(url, headers=None, expected=200):
    request = Request(url, headers=headers or {})
    try:
        with client.open(request, timeout=5) as response:
            assert response.status == expected
            return response.read(1048576)
    except HTTPError as error:
        if error.code != expected:
            raise
        return error.read(16384)

state = Path('/var/lib/dbops-unified')
cfg = json.loads((state / 'host.json').read_text())
host = cfg['public_host']
check('http://127.0.0.1:8800/_host_health')
check('http://127.0.0.1:8790/auth/signed-out', {'Host': host})
check('http://127.0.0.1:8790/api/config', {'Host': host}, expected=401)
files = list((state / 'modules').glob('gateway-*/modules.json'))
assert len(files) == 1, 'Expected one active module gateway'
modules = json.loads(files[0].read_text())
for name in ('installer', 'central'):
    module = modules[name]
    assert re.fullmatch(r'http://127\\.0\\.0\\.1:[0-9]{1,5}', module['origin'])
    token = Path(module['secret_file']).read_text().strip()
    headers = ({'X-Console-Token': token} if name == 'installer' else {
        'X-DBOps-Federation-Secret': token, 'X-DBOps-User': 'host-readiness',
        'X-DBOps-Role': 'viewer', 'X-DBOps-Session': 'host-readiness-session-00000000000000',
    })
    result = json.loads(check(module['origin'] + ('/api/jobs' if name == 'installer' else '/api/config'), headers))
    assert isinstance(result, (dict, list))
"""


def bootstrap_script(base_script):
    """Signal EC2 before waiting for the distribution-dependent SSM settings."""
    start = base_script.index("/opt/dbops-runtime/bin/python - <<'PY'")
    end = base_script.index("# kubectl verifies")
    script = base_script[:start] + cache_release_script() + (
        'tar -xzf "$RELEASE_FILE" -C /opt/dbops-unified/app --no-same-owner\n'
        'rm -f "$RELEASE_FILE"\n'
    ) + base_script[end:]
    prepare = "/opt/dbops-runtime/bin/python /opt/dbops-unified/app/unified-console/host/prepare.py"
    position = script.index(prepare)
    script = script[:position] + (
        "/opt/aws/bin/cfn-signal -e 0 --stack '${AWS::StackName}' --resource ConsoleInstance --region '${AWS::Region}'\n"
        "INITIAL_SIGNAL_SENT=1\n"
    ) + script[position:]
    script = script.replace(
        "set -euo pipefail\n",
        """set -euo pipefail
umask 077
exec > /var/log/dbops-unified-bootstrap.log 2>&1
# Only the log is private. The runtime, tools and application installed below
# must stay executable by the unprivileged service user.
umask 022
INITIAL_SIGNAL_SENT=0
signal_failure() {
  if [ "$INITIAL_SIGNAL_SENT" = 0 ]; then
    /opt/aws/bin/cfn-signal -e 1 --stack '${AWS::StackName}' --resource ConsoleInstance --region '${AWS::Region}' || true
  fi
  /opt/aws/bin/cfn-signal -e 1 '${ConsoleReadyHandle}' || true
}
trap signal_failure ERR
""", 1,
    ).replace("dnf install -y python3.11", "dnf install -y aws-cfn-bootstrap python3.11", 1)
    script += "\nready=1\nfor attempt in $(seq 1 120); do\n"
    script += "  if /opt/dbops-runtime/bin/python - <<'PY'\n" + readiness_script()
    script += """PY
  then ready=0; break; fi
  sleep 5
done
/opt/aws/bin/cfn-signal -e "$ready" '${ConsoleReadyHandle}'
test "$ready" -eq 0
trap - ERR
"""
    return script


def build():
    template = json.loads((HERE / "console-host.json").read_text())
    installer = yaml.safe_load((ROOT / "installer/console/host/quick-create.yaml").read_text())
    template = replace_imports(template)
    template["Description"] = (
        "Standalone unified AI DBOps, central management and installer console. "
        "Creates its own private host, optional network, Cognito sign-in and HTTPS URL; "
        "no monitoring, EKS or AI stack is required before installation."
    )
    template["Metadata"] = {
        "AWSToolsMetrics": {"AWSAgentToolkit": "aws-cloudformation@3"},
        CONTEXT: {
            "arch": "CloudFront -> REST STREAM -> private NLB -> EC2 -> authenticated loopback modules",
            "must": [
                "No external stack exports or existing EKS required for the console.",
                "Preserve Cognito, approval isolation, private origin and VPC public access blocking.",
                "Fixed HTTPS code bytes must match SHA256 before execution.",
                "Console network and state survive deletion once used by monitoring installations.",
                "Use a separate stack; do not replace an existing-infrastructure console with this template.",
            ],
        },
        "AWS::CloudFormation::Interface": {
            "ParameterGroups": [
                {"Label": {"default": "1. Console identity and access"},
                 "Parameters": ["EnvName", "MfaMode", "AllowedCidrs", "DomainName", "CertificateArn"]},
                {"Label": {"default": "2. Console host network (monitoring target is selected in the web wizard)"},
                 "Parameters": ["NetworkMode", "ExistingVpcId", "ExistingPrivateSubnet1", "ExistingPrivateSubnet2", "VpcCidr"]},
                {"Label": {"default": "3. Optional existing monitoring and AI connection"},
                 "Parameters": ["InfraPrefix", "EksClusterName", "EksAccessEntry", "CentralOptionsJson", "MetricsSourceJson"]},
                {"Label": {"default": "4. Release and advanced settings"},
                 "Parameters": ["ArtifactUrl", "ArtifactSha256", "InstanceType", "InstallerImageId", "ApproverGroup",
                                "CreateApiGatewayAccountRole"]},
            ],
        },
    }
    params = template["Parameters"]
    for name in ("AmiId", "CodeKey", "CodeSha256"):
        params.pop(name)
    params.update({name: copy.deepcopy(installer["Parameters"][name]) for name in NETWORK_PARAMETERS})
    params["EnvName"]["Default"] = "dbops-unified"
    params["InfraPrefix"] = {
        "Type": "String", "Default": "dbops-monitoring", "AllowedPattern": "^[a-zA-Z][a-zA-Z0-9-]{0,63}$",
        "Description": "Future AI discovery prefix only. No existing networking exports are required.",
    }
    params["EksClusterName"] = {
        "Type": "String", "Default": "", "AllowedPattern": "^$|^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$",
        "Description": "Optional existing EKS cluster for live reads. Leave empty before installing monitoring.",
    }
    # A cluster created by this console's installation wizard already has an access entry for the console role
    # (cluster creator), and CloudFormation refuses to create a second one for the same principal.
    params["EksAccessEntry"] = {
        "Type": "String", "Default": "Create", "AllowedValues": ["Create", "Existing"],
        "Description": "Create: add a read-only access entry for this console on EksClusterName. Existing: the console "
                       "role already has one, as on a cluster created by this console's installation wizard.",
    }
    params["CentralOptionsJson"]["AllowedPattern"] = r"^\[.*\]$"
    params["MetricsSourceJson"]["AllowedPattern"] = r"^\{.*\}$"
    ipv4_octet = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
    params["AllowedCidrs"] = {
        "Type": "CommaDelimitedList",
        "AllowedPattern": rf"^{ipv4_octet}(?:\.{ipv4_octet}){{3}}/(?:[1-9]|[12][0-9]|3[0-2])$",
        "ConstraintDescription": "Enter trusted IPv4 CIDRs, such as 203.0.113.10/32. Empty and /0 access are not allowed.",
        "Description": "Public IPv4 CIDRs allowed to reach the initial admin login; comma-separated. Required.",
    }
    # The host template's own rules (custom domain inputs) stay; the network rule comes from the installer.
    template["Rules"] = {**template.get("Rules", {}),
                         "ExistingNetworkInputs": copy.deepcopy(installer["Rules"]["ExistingNetworkInputs"])}
    template["Conditions"]["CreateNetwork"] = copy.deepcopy(installer["Conditions"]["CreateNetwork"])
    template["Conditions"]["MetricsSelected"] = {"Fn::And": [
        {"Fn::Not": [{"Fn::Equals": [ref("EksClusterName"), ""]}]},
        {"Fn::Equals": [ref("EksAccessEntry"), "Create"]}]}
    resources = template["Resources"]
    resources.update({name: copy.deepcopy(installer["Resources"][name]) for name in NETWORK_RESOURCES})
    for name in ("Vpc", "PublicSubnet", "PrivateSubnet1", "PrivateSubnet2"):
        resource = resources[name]
        if CONTEXT not in resource.get("Metadata", {}):
            context(resource, "Optional host network.",
                    "Keep retained network resources together.")
    resources["NetworkLookup"]["Properties"]["Code"]["ZipFile"] = (
        resources["NetworkLookup"]["Properties"]["Code"]["ZipFile"]
        .replace("import boto3\n", "import boto3\nimport hashlib, json\n", 1)
        .replace(
            '        subnets = ec2.describe_subnets',
            '''        keys = ("VpcId", "Subnet1", "Subnet2", "NetworkMode", "ConsoleEnvName")
        identity = "unified-network-" + hashlib.sha256(json.dumps(
            [p.get(k) for k in keys], separators=(",", ":")).encode()).hexdigest()
        if event["RequestType"] == "Update":
            old = event.get("OldResourceProperties") or {}
            changed = any(old.get(k) != p.get(k) for k in keys)
            # Physical ID pins the initial identity and permits a CF rollback
            # to that identity after a rejected update.
            if physical != identity:
                reason = "Network or console identity cannot change" if changed else "Initial network identity does not match"
                raise ValueError(reason + "; create a separate console stack and migrate state explicitly.")
        subnets = ec2.describe_subnets''', 1)
        .replace(
            '{"Ready": True}, physical)',
            '{"Ready": True, "VpcCidr": ec2.describe_vpcs(VpcIds=[p["VpcId"]])["Vpcs"][0]["CidrBlock"]}, identity)',
            1,
        )
    )
    resources["OriginNetwork"]["Properties"].update({
        "NetworkMode": ref("NetworkMode"), "ConsoleEnvName": ref("EnvName"),
        # The host waits for this custom resource. Ref PrivateDefaultRoute also
        # waits for its NAT, but route-table associations need their own refs.
        # Keep the Existing branch independent of all conditional resources.
        "NetworkReady": {"Fn::If": ["CreateNetwork", {"Fn::Join": ["-", [
            ref("GatewayAttachment"), ref("PrivateDefaultRoute"), ref("PublicDefaultRoute"),
            ref("PublicRouteAssociation"), ref("PrivateRouteAssociation1"), ref("PrivateRouteAssociation2"),
        ]]}, ref("ExistingVpcId")]},
    })
    resources["LookupRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"][0]["Action"].append(
        "ec2:DescribeVpcs")
    context(resources["NetworkLookup"], "Read-only subnet validation and pinned AMI lookup.",
            "Two subnets must belong to the selected VPC and different availability zones.",
            "Pin initial VPC, subnets, network mode and environment; reject changes before host replacement.",
            "Permit rollback to the initial identity; never alter existing networking or VPC public access blocking.")
    context(resources["OriginNetwork"], "Validate the frozen host network before dependent resources update.",
            "New mode waits for NAT/default routes and all subnet route associations; Existing adds no network resources.",
            "Host must depend on this check; network relocation requires a separate stack and explicit state migration.")
    resources["ConsoleArtifactBucket"] = {
        "Type": "AWS::S3::Bucket", "DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain",
        "Properties": {
            "PublicAccessBlockConfiguration": {key: True for key in
                ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")},
            "BucketEncryption": {"ServerSideEncryptionConfiguration": [
                {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]},
            "VersioningConfiguration": {"Status": "Enabled"},
            "OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]},
            # S3 server access logs go to the stack's access log bucket (from console-web.yaml).
            "LoggingConfiguration": {"DestinationBucketName": ref("AccessLogBucket"),
                                     "LogFilePrefix": "s3-access/console-artifacts/"},
        },
    }
    context(resources["ConsoleArtifactBucket"], "Customer-owned cache of checksum-verified release code.",
            "No public access; do not mix existing AI journals with console release lifecycle.",
            "Retain versions for release rollback and existing updater compatibility.")
    resources["ConsoleArtifactBucketPolicy"] = {
        "Type": "AWS::S3::BucketPolicy",
        "Properties": {
            "Bucket": ref("ConsoleArtifactBucket"),
            "PolicyDocument": {"Version": "2012-10-17", "Statement": [{
                "Sid": "DenyInsecureTransport", "Effect": "Deny", "Principal": "*", "Action": "s3:*",
                "Resource": [get("ConsoleArtifactBucket", "Arn"), sub("${ConsoleArtifactBucket.Arn}/*")],
                "Condition": {"Bool": {"aws:SecureTransport": False}},
            }]},
        },
    }
    context(resources["ConsoleArtifactBucketPolicy"], "Require TLS for the private release cache.",
            "Apply to bucket and objects; do not grant anonymous read.")
    resources["MetricsAccessEntry"]["Condition"] = "MetricsSelected"
    context(resources["MetricsAccessEntry"], "Optional access to an explicitly selected existing monitoring cluster.",
            "Leave absent for a new account; creation of this console must not create an EKS cluster.",
            "Prometheus port-forward still requires a namespace-scoped RoleBinding.")
    for name in ("NlbSecurityGroup", "ConsoleSecurityGroup"):
        for rule in resources[name]["Properties"].get("SecurityGroupEgress", []):
            if rule.get("CidrIp") == ref("VpcCidr"):
                rule["CidrIp"] = get("OriginNetwork", "VpcCidr")
    resources["LoadBalancer"]["Properties"]["Subnets"] = [
        selected("PrivateSubnet1", "ExistingPrivateSubnet1"),
        selected("PrivateSubnet2", "ExistingPrivateSubnet2"),
    ]
    # Empty optional input is reachable only in New mode. CF Rules require
    # nonempty values in Existing mode and OriginNetwork checks them with EC2.
    for name in ("ConsoleSecurityGroup", "NlbSecurityGroup", "TargetGroup",
                 "ConsoleInstance", "LoadBalancer"):
        resources[name].setdefault("Metadata", {})["cfn-lint"] = {
            "config": {"ignore_checks": ["W1030"]},
        }
    host = resources["ConsoleInstance"]
    host["DependsOn"] = ["OriginNetwork", "ConsoleArtifactBucketPolicy"]
    host["CreationPolicy"] = {"ResourceSignal": {"Timeout": "PT30M", "Count": 1}}
    props = host["Properties"]
    props["ImageId"] = get("PinnedHostImage", "ImageId")
    props.pop("SubnetId", None)
    groups = props.pop("SecurityGroupIds")
    props["NetworkInterfaces"] = [{
        "DeviceIndex": "0", "AssociatePublicIpAddress": False, "DeleteOnTermination": True,
        "SubnetId": selected("PrivateSubnet1", "ExistingPrivateSubnet1"), "GroupSet": groups,
    }]
    props["UserData"]["Fn::Base64"] = sub(bootstrap_script(props["UserData"]["Fn::Base64"]["Fn::Sub"]))
    context(host, "Private persistent console host, independent of monitoring and AI bootstrap.",
            "Signal initial packages before waiting for the distribution-dependent runtime configuration.",
            "Final readiness validates all three web processes; AI resources are optional.",
            "Retain encrypted host state on deletion/replacement; migrate state before replacing the host.")
    resources["ConsoleReadyHandle"] = {"Type": "AWS::CloudFormation::WaitConditionHandle"}
    context(resources["ConsoleReadyHandle"], "One-time creation readiness signal destination.",
            "Used only during initial bootstrap; release updates use SSM association status.")
    resources["ConsoleReady"] = {
        "Type": "AWS::CloudFormation::WaitCondition", "DependsOn": ["WebConfigParam"],
        "Properties": {"Handle": ref("ConsoleReadyHandle"), "Timeout": "3600", "Count": 1},
    }
    context(resources["ConsoleReady"], "Prevent CREATE_COMPLETE before the configured console responds.",
            "Do not gate on EKS, AI workflow exports or a configured monitoring source.",
            "Readiness handle has a single creation lifecycle; updates do not reuse its old signal.")
    cfg, variables = resources["WebConfigParam"]["Properties"]["Value"]["Fn::Sub"]
    cfg = cfg.replace('"code_key":"${CodeKey}","code_sha256":"${CodeSha256}"',
                      '"code_key":"unified-console/${ArtifactSha256}.tgz","code_sha256":"${ArtifactSha256}"')
    cfg = cfg[:-1] + ',"vpc_id":"${HostVpc}","private_subnet_ids":["${HostSubnet1}","${HostSubnet2}"]}'
    variables.update({
        "HostVpc": selected("Vpc", "ExistingVpcId"),
        "HostSubnet1": selected("PrivateSubnet1", "ExistingPrivateSubnet1"),
        "HostSubnet2": selected("PrivateSubnet2", "ExistingPrivateSubnet2"),
    })
    resources["WebConfigParam"]["Properties"]["Value"] = sub(cfg, variables)
    context(resources["WebConfigParam"], "Deliver public origin, release and host-network defaults after Cognito/CloudFront.",
            "No credentials in this String parameter; origin secret stays in Secrets Manager.",
            "Initial wizard seeding must never overwrite existing installation configuration.")
    activation = (
        # Encode the desired (non-secret) SSM configuration so a configuration
        # update with identical artifact bytes also changes this association.
        # Base64 cannot terminate a shell quote or inject another command.
        "set -eu\numask 077\nCONFIG_REVISION='${ConfigRevision}'\n" + cache_release_script()
        + "/opt/dbops-runtime/bin/python /opt/dbops-unified/app/unified-console/host/updater.py\n"
    )
    resources["ActivateRelease"] = {
        "Type": "AWS::SSM::Association", "DependsOn": ["ConsoleReady"],
        "Properties": {
            "Name": "AWS-RunShellScript", "AssociationName": sub("${EnvName}-console-release"),
            "Targets": [{"Key": "InstanceIds", "Values": [ref("ConsoleInstance")]}],
            "Parameters": {"commands": [sub(activation, {
                "ConfigRevision": {"Fn::Base64": get("WebConfigParam", "Value")},
            })], "executionTimeout": ["1200"]},
            "WaitForSuccessTimeoutSeconds": 1200,
        },
    }
    context(resources["ActivateRelease"], "Verify and activate the release on initial creation and release changes.",
            "Target only this stack's host; SHA256 must match before code is cached or executed.",
            "Existing updater preserves installed configuration, generated state and rollback behavior.",
            "CF completion waits for success; code rollback cannot undo earlier AWS provisioning actions.")
    template["Outputs"].update({
        "VpcId": {"Value": selected("Vpc", "ExistingVpcId"),
                  "Description": "Console host VPC; selectable as the monitoring target in the web wizard."},
        "PrivateSubnetIds": {"Value": {"Fn::Join": [",", [
            selected("PrivateSubnet1", "ExistingPrivateSubnet1"),
            selected("PrivateSubnet2", "ExistingPrivateSubnet2")]]},
            "Description": "Console host private subnets in two availability zones."},
        "ArtifactBucket": {"Value": ref("ConsoleArtifactBucket"),
                           "Description": "Private customer-owned release cache, retained on deletion."},
    })
    # Existing outputs are preserved, but there is no cross-stack dependency.
    for name, output in template["Outputs"].items():
        output.setdefault("Description", name + " for this standalone unified console.")
    admin_spec = importlib.util.spec_from_file_location("quick_create_admin", HERE / "admin-resources.py")
    admin = importlib.util.module_from_spec(admin_spec)
    admin_spec.loader.exec_module(admin)
    admin.resources(template)
    template["Metadata"]["AWS::CloudFormation::Interface"]["ParameterGroups"][0]["Parameters"][1:1] = [
        "AdminEmail", "AdminPassword"]
    describe(template)
    if "Fn::ImportValue" in json.dumps(template):
        raise ValueError("Standalone template must not import an external stack")
    return template


# What the operator reads on the CloudFormation "Specify stack details" page and on the Outputs tab.
# These texts are English on purpose: CloudFormation replaces every non-ASCII character of a template's Description,
# parameter descriptions, group labels and output descriptions with "?" (measured 2026-12-01 in ap-northeast-2 with
# GetTemplateSummary and in the console, for JSON, escaped JSON and YAML alike). The Korean explanation of each field
# is in the workshop (unified-console/workshop).
GROUP_LABELS = (
    "1. Console name and sign-in",
    "2. Console host network (what to monitor is chosen later, in the console's install wizard)",
    "3. Existing monitoring and AI (optional - leave as is for a first installation)",
    "4. Release and advanced settings (leave as is)",
)
PARAMETER_TEXT = {
    "EnvName": "Prefix of the names of everything this installation creates (example: dbops-unified). Must differ from other "
               "installations in the account. The AI stack names start with it too. Cannot be changed later.",
    "AdminEmail": "Required. An address the administrator can receive mail at. Used for account recovery.",
    "AdminPassword": "Required. Choose a temporary password for the first user, admin. You set a new one at the first sign-in. "
                     "12 characters or more with upper case, lower case, a digit and a symbol, no spaces. Used only when the "
                     "stack is created.",
    "MfaMode": "New installations sign in with user name and password (fixed to OFF).",
    "AllowedCidrs": "Required. Public IPv4 ranges allowed to open the console, for example 203.0.113.10/32. Separate several "
                    "with commas. /0 is not accepted.",
    "DomainName": "Optional. Your own domain name for the console, in lower case (example: console.example.com). With it, "
                  "the console accepts only TLS 1.2 or later; point its DNS record to the DistributionDomainName output. "
                  "Leave empty to use the CloudFront address.",
    "CertificateArn": "Only with DomainName. ARN of an issued ACM certificate in us-east-1 that covers DomainName. "
                      "Leave empty without DomainName.",
    "NetworkMode": "New: create a VPC for the console host. Existing: put the host in private subnets of a VPC you already have "
                   "(using the VPC of the databases you will monitor keeps connectivity simple).",
    "ExistingVpcId": "Only for Existing. ID of the VPC for the console host (vpc-...). Leave empty for New.",
    "ExistingPrivateSubnet1": "Only for Existing. A private subnet of that VPC with a route out (NAT or similar).",
    "ExistingPrivateSubnet2": "Only for Existing. A private subnet of the same VPC in a different Availability Zone.",
    "VpcCidr": "Only for New. IP range of the new VPC. Must not overlap networks you will connect to.",
    "InfraPrefix": "Name prefix used to find existing monitoring infrastructure. Leave as is for a first installation "
                   "(the AI stack deploy screen asks for it again).",
    "EksClusterName": "Only to connect an EKS cluster that already runs the monitoring. Leave empty for a first installation.",
    "EksAccessEntry": "Used only with EksClusterName. Create: add this console's read access to that cluster. "
                      "Existing: access already exists (a cluster made by this console's install wizard).",
    "CentralOptionsJson": "Options of the central management module (JSON array). The default [] saves settings without applying "
                          "them to the cluster from the console. To also apply them from the console, enter "
                          "[\"--enable-live-writes\"]. Do not put credentials here.",
    "MetricsSourceJson": "The default {} uses the Prometheus that the install wizard deploys. Fill in only to point at another "
                         "Prometheus.",
    "ArtifactUrl": "Filled in by the release. Do not change. Where the console program is downloaded from.",
    "ArtifactSha256": "Filled in by the release. Do not change. The installation stops if the downloaded file does not match.",
    "InstanceType": "Size of the console host (EC2). The size of the monitoring EKS nodes is chosen in the install wizard.",
    "InstallerImageId": "Leave empty to use the current Amazon Linux 2023 image. The image chosen first stays fixed for the life "
                        "of this stack.",
    "ApproverGroup": "Name of the user group allowed to approve actions proposed by the AI. Leave as is.",
    "CreateApiGatewayAccountRole": "true: create the API Gateway CloudWatch Logs role and set it as this Region's API "
                                   "Gateway account setting (replaces a role set before; kept after stack deletion). "
                                   "false: keep the existing setting. API access logging is always on, so choose false "
                                   "only if the Region already has that role set, or the API stage fails to deploy.",
}
OUTPUT_TEXT = {
    "ConsoleUrl": "Address of the unified console. Open it in a browser and sign in as admin.",
    "InitialAdminUsername": "User name of the first administrator (created only at the initial installation).",
    "AdminRecoveryEmail": "E-mail address used to recover the administrator account.",
    "ApproverGroup": "User group allowed to approve actions proposed by the AI.",
    "UserPoolId": "Cognito user pool with the console's sign-in accounts. Users and groups are managed here.",
    "UserPoolClientId": "Cognito app client used by the console.",
    "CognitoDomain": "Address of the sign-in page.",
    "InstanceId": "The console host (EC2).",
    "HostRoleArn": "IAM role the console host uses for AWS operations.",
    "VpcId": "VPC of the console host. It can be chosen as the monitoring location in the install wizard.",
    "PrivateSubnetIds": "Private subnets of the console host (two Availability Zones).",
    "ArtifactBucket": "Bucket that keeps the release files. It remains after the stack is deleted.",
    "DistributionId": "CloudFront distribution that serves the console address.",
    "DistributionDomainName": "CloudFront domain of the console. With DomainName, point that name's DNS record "
                              "(CNAME or Route 53 alias) here.",
    "WebConfigParamName": "Systems Manager parameter with the console settings.",
    "OriginApiId": "API Gateway between CloudFront and the console host.",
    "TargetGroupArn": "Target group of the internal load balancer in front of the console host.",
}
CONSTRAINT_TEXT = {
    "AdminEmail": "Enter a valid e-mail address of the administrator.",
    "AdminPassword": "12 to 99 characters with upper case, lower case, a digit and a symbol, and no spaces.",
    "AllowedCidrs": "Enter trusted IPv4 ranges (example: 203.0.113.10/32). An empty value and /0 are not accepted.",
}
STACK_DESCRIPTION = ("AI DBOps unified console (monitoring installer, AI incident response, central management). Creates the "
                     "console host, the sign-in (Cognito) and the HTTPS address. No monitoring, EKS cluster or AI stack is "
                     "needed beforehand.")


def describe(template):
    """Group titles and a description for every parameter and output. A new one without text fails the build."""
    groups = template["Metadata"]["AWS::CloudFormation::Interface"]["ParameterGroups"]
    if len(groups) != len(GROUP_LABELS):
        raise ValueError("Parameter groups changed; update GROUP_LABELS")
    for group, label in zip(groups, GROUP_LABELS):
        group["Label"] = {"default": label}
    parameters = template["Parameters"]
    listed = {name for group in groups for name in group["Parameters"]}
    if set(parameters) != set(PARAMETER_TEXT) or listed != set(parameters):
        raise ValueError("Parameters changed; every parameter needs a group and a description: "
                         + ", ".join(sorted(set(parameters) ^ set(PARAMETER_TEXT) | (listed ^ set(parameters)))))
    for name, text in PARAMETER_TEXT.items():
        parameters[name]["Description"] = text
    for name, text in CONSTRAINT_TEXT.items():
        parameters[name]["ConstraintDescription"] = text
    outputs = template["Outputs"]
    if set(outputs) != set(OUTPUT_TEXT):
        raise ValueError("Outputs changed; every output needs a description: " + ", ".join(sorted(set(outputs) ^ set(OUTPUT_TEXT))))
    for name, text in OUTPUT_TEXT.items():
        outputs[name]["Description"] = text
    template["Description"] = STACK_DESCRIPTION
    shown = [STACK_DESCRIPTION, *GROUP_LABELS, *PARAMETER_TEXT.values(), *OUTPUT_TEXT.values(), *CONSTRAINT_TEXT.values()]
    garbled = [text for text in shown if not text.isascii()]
    if garbled:
        raise ValueError("CloudFormation shows non-ASCII characters of these texts as '?': " + " / ".join(garbled))


def main():
    template = build()
    # The workshop downloads a file for the CloudFormation console to upload.
    # Templates over 51,200 bytes require that upload/S3 flow, not TemplateBody.
    rendered = json.dumps(template, ensure_ascii=False, separators=(",", ":")) + "\n"
    if len(rendered.encode()) > 1_048_576:
        raise ValueError("Standalone template exceeds CloudFormation's uploaded template limit")
    destination = HERE / "quick-create.json"
    destination.write_text(rendered)
    print(json.dumps({"path": str(destination), "bytes": len(rendered.encode()),
                      "resources": len(template["Resources"])}))


if __name__ == "__main__":
    main()
