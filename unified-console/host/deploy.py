#!/usr/bin/env python3
"""Package and deploy the unified web host into an explicitly selected account.

Run cfn-lint and console-host.guard first. A change-set receipt is written before
execution. Existing resources are never removed or replaced automatically.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import time

import boto3
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("console_package", HERE / "package.py")
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


# Resources the template used to declare. Updating a stack created before their
# removal deletes them; that removal is expected and does not stop the deployment.
RETIRED_RESOURCES = {"LabUserGroup"}      # Cognito group of the removed failure injection lab
# CloudFormation's limit for a template read from S3 (TemplateURL). An inline TemplateBody is limited to
# 51,200 bytes, which console-host.json exceeds, so the template is always uploaded to the artifact bucket.
TEMPLATE_URL_LIMIT = 1_048_576


def template_location(bucket, region, text):
    """S3 key and HTTPS virtual-hosted URL of the content-addressed host template."""
    data = text.encode()
    if len(data) > TEMPLATE_URL_LIMIT:
        raise SystemExit("console-host.json exceeds CloudFormation's 1 MB template limit")
    key = f"cloudformation/console-host/{hashlib.sha256(data).hexdigest()}.json"
    return key, f"https://{bucket}.s3.{region}.amazonaws.com/{key}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--env-name", default="dbops-unified")
    parser.add_argument("--infra-prefix", default="db-ai-ops")
    parser.add_argument("--cluster", default="recording-dbmon-eks")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--central-options", type=Path)
    parser.add_argument("--metrics-source", type=Path)
    parser.add_argument("--domain-name", help="Optional custom console domain (DomainName); an update keeps the stored value")
    parser.add_argument("--certificate-arn", help="us-east-1 ACM certificate ARN for --domain-name (CertificateArn)")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--wait", action="store_true", help="Wait for the stack and activate/verify the host release")
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    identity = session.client("sts").get_caller_identity()
    if identity["Account"] != args.account or ":assumed-role/Admin/" not in identity["Arn"]:
        raise SystemExit("Refusing deployment: account or Admin role does not match")
    args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    artifact = package.build(package.ROOT, args.output / "packages")
    cfn = session.client("cloudformation")
    exports = {item["Name"]: item["Value"] for page in cfn.get_paginator("list_exports").paginate()
               for item in page["Exports"]}
    bucket = exports[f"{args.env_name}-ArtifactsBucket"]
    key = f"unified-console/{artifact['sha256']}.tgz"
    session.client("s3").upload_file(artifact["archive"], bucket, key, ExtraArgs={"ServerSideEncryption": "AES256"})
    stack = f"{args.env_name}-console-web"
    existing = None
    try:
        existing = cfn.describe_stacks(StackName=stack)["Stacks"][0]
    except ClientError as exc:
        if "does not exist" not in exc.response["Error"]["Message"]:
            raise
    template = (HERE / "console-host.json").read_text()
    template_key, template_url = template_location(bucket, args.region, template)
    session.client("s3").upload_file(str(HERE / "console-host.json"), bucket, template_key,
                                     ExtraArgs={"ServerSideEncryption": "AES256", "ContentType": "application/json"})
    cfn.validate_template(TemplateURL=template_url)
    vpc = session.client("ec2").describe_vpcs(VpcIds=[exports[f"{args.infra_prefix}-VpcId"]])["Vpcs"][0]
    ami = (next(p["ParameterValue"] for p in existing["Parameters"] if p["ParameterKey"] == "AmiId")
           if existing and existing["StackStatus"] != "REVIEW_IN_PROGRESS"
           else session.client("ssm").get_parameter(
               Name="/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64")["Parameter"]["Value"])
    params = {
        "EnvName": args.env_name, "InfraPrefix": args.infra_prefix, "AmiId": ami,
        "CodeKey": key, "CodeSha256": artifact["sha256"], "VpcCidr": vpc["CidrBlock"],
        "EksClusterName": args.cluster, "MfaMode": "OFF",
    }
    for option, name in ((args.central_options, "CentralOptionsJson"), (args.metrics_source, "MetricsSourceJson")):
        if option:
            params[name] = json.dumps(json.loads(option.read_text()), separators=(",", ":"))
    for value, name in ((args.domain_name, "DomainName"), (args.certificate_arn, "CertificateArn")):
        if value is not None:
            params[name] = value
    creating = not existing or existing["StackStatus"] == "REVIEW_IN_PROGRESS"
    if existing and not creating:
        # Preserve the original user's access/MFA and sizing choices.
        current = {p["ParameterKey"]: p["ParameterValue"] for p in existing["Parameters"]}
        params["MfaMode"] = current.get("MfaMode", params["MfaMode"])
    parameters = [{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()]
    if existing and not creating:
        # A stored parameter this template no longer declares (the removed
        # EnableLab, LabGroup and EnableAppScenarios) is dropped; CloudFormation
        # rejects unknown keys.
        declared = set(json.loads(template)["Parameters"])
        parameters.extend({"ParameterKey": p["ParameterKey"], "UsePreviousValue": True}
                          for p in existing["Parameters"]
                          if p["ParameterKey"] not in params and p["ParameterKey"] in declared)
    change = cfn.create_change_set(
        StackName=stack, ChangeSetName=f"unified-{int(time.time())}",
        ChangeSetType="CREATE" if creating else "UPDATE",
        TemplateURL=template_url, Parameters=parameters,
        Capabilities=["CAPABILITY_NAMED_IAM"],
        Tags=[{"Key": "Project", "Value": "ai-dbops-workshop"}, {"Key": "Component", "Value": "unified-console"}],
    )
    receipt = {**artifact, "stack": stack, "account": args.account, "region": args.region,
               "bucket": bucket, "key": key, "template_key": template_key, "change_set": change["Id"]}
    (args.output / "deployment.json").write_text(json.dumps(receipt, indent=2))
    while True:
        detail = cfn.describe_change_set(ChangeSetName=change["Id"])
        if detail["Status"] not in ("CREATE_PENDING", "CREATE_IN_PROGRESS"):
            break
        time.sleep(3)
    try:
        validation = cfn.describe_events(ChangeSetName=change["Id"])
        (args.output / "service-validation.json").write_text(json.dumps(validation, default=str, indent=2))
    except (ClientError, AttributeError) as exc:
        print(f"Service validation events unavailable: {type(exc).__name__}")
    changes = [x["ResourceChange"] for x in detail.get("Changes", [])]
    (args.output / "change-set.json").write_text(json.dumps(detail, default=str, indent=2))
    if detail["Status"] != "CREATE_COMPLETE":
        raise SystemExit(detail.get("StatusReason", detail["Status"]))
    if any((x["Action"] == "Remove" or x.get("Replacement") in ("True", "Conditional"))
           and x["ResourceType"] != "AWS::ApiGateway::Deployment"
           and not (x["Action"] == "Remove" and x["LogicalResourceId"] in RETIRED_RESOURCES) for x in changes):
        raise SystemExit("Change set removes or replaces resources; inspect change-set.json before proceeding")
    print(json.dumps({"stack": stack, "change_set": change["Id"], "changes": len(changes),
                      "sha256": artifact["sha256"], "executed": args.execute}))
    if args.execute:
        cfn.execute_change_set(ChangeSetName=change["Id"])
        if args.wait:
            deadline = time.monotonic() + 3600
            while time.monotonic() < deadline:
                current = cfn.describe_stacks(StackName=stack)["Stacks"][0]
                status = current["StackStatus"]
                print(f"Stack: {status}", flush=True)
                if status in ("CREATE_COMPLETE", "UPDATE_COMPLETE"):
                    break
                if status.endswith(("FAILED", "ROLLBACK_COMPLETE")):
                    raise SystemExit(f"Stack did not complete: {status}")
                time.sleep(15)
            else:
                raise SystemExit("Stack wait timed out; inspect CloudFormation before retrying")
            outputs = {x["OutputKey"]: x["OutputValue"] for x in current.get("Outputs", [])}
            (args.output / "outputs.json").write_text(json.dumps(outputs, indent=2))
            ssm = session.client("ssm")
            command = ssm.send_command(
                InstanceIds=[outputs["InstanceId"]], DocumentName="AWS-RunShellScript",
                Parameters={"commands": [
                    "set -eu",
                    "for attempt in $(seq 1 180); do test -s /var/lib/dbops-unified/host.json && break; sleep 5; done",
                    "/opt/dbops-runtime/bin/python /opt/dbops-unified/app/unified-console/host/updater.py",
                ], "executionTimeout": ["1200"]},
                TimeoutSeconds=1200,
            )["Command"]["CommandId"]
            (args.output / "activation-command.txt").write_text(command)
            while True:
                try:
                    result = ssm.get_command_invocation(CommandId=command, InstanceId=outputs["InstanceId"])
                except ssm.exceptions.InvocationDoesNotExist:
                    time.sleep(3)
                    continue
                if result["Status"] not in ("Pending", "InProgress", "Delayed"):
                    break
                print("Host release activation: in progress", flush=True)
                time.sleep(15)
            (args.output / "activation.json").write_text(json.dumps(
                {k: result.get(k) for k in ("Status", "ResponseCode", "StandardOutputContent", "StandardErrorContent")},
                indent=2))
            if result["Status"] != "Success":
                raise SystemExit("Host activation failed; inspect activation.json and host service logs")
            print(json.dumps({"status": "ready", "url": outputs["ConsoleUrl"], "sha256": artifact["sha256"]}))


if __name__ == "__main__":
    main()
