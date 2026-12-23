"""Delete installer AI resources; preserve external Runtime, role and config data."""
import argparse
from pathlib import Path
import sys

import boto3
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console" / "lib"))
from ai_ownership import OwnerGuard  # noqa: E402


def remove_rule(events, name):
    try:
        events.disable_rule(Name=name)
    except events.exceptions.ResourceNotFoundException:
        print(f"Rule already absent: {name}")
        return
    ids = [target["Id"] for page in events.get_paginator("list_targets_by_rule").paginate(Rule=name)
           for target in page["Targets"]]
    for offset in range(0, len(ids), 10):
        result = events.remove_targets(Rule=name, Ids=ids[offset:offset + 10])
        if result.get("FailedEntryCount"):
            raise RuntimeError(f"Rule target removal failed: {name}: {result['FailedEntries']}")
    events.delete_rule(Name=name)
    print(f"Removed rule: {name}")


def remove_alert_subscription(sns, topic, function_arn):
    try:
        for page in sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=topic):
            for sub in page["Subscriptions"]:
                if sub["Protocol"] == "lambda" and sub["Endpoint"] == function_arn:
                    sns.unsubscribe(SubscriptionArn=sub["SubscriptionArn"])
                    print(f"Removed AI Lambda subscription: {sub['SubscriptionArn']}")
    except sns.exceptions.NotFoundException:
        print(f"Alert topic already absent: {topic}")


def remove_policy(iam, arn, role):
    try:
        iam.get_policy(PolicyArn=arn)
    except iam.exceptions.NoSuchEntityException:
        print(f"Policy already absent: {arn}")
        return
    attached = {key: [] for key in ("PolicyRoles", "PolicyUsers", "PolicyGroups")}
    for page in iam.get_paginator("list_entities_for_policy").paginate(PolicyArn=arn):
        for key in attached:
            attached[key].extend(page.get(key, []))
    if any(r["RoleName"] == role for r in attached["PolicyRoles"]):
        iam.detach_role_policy(RoleName=role, PolicyArn=arn)
    shared = [r["RoleName"] for r in attached["PolicyRoles"] if r["RoleName"] != role]
    if shared or attached["PolicyUsers"] or attached["PolicyGroups"]:
        print(f"Preserved policy attached to other identities: {arn}")
        return
    for page in iam.get_paginator("list_policy_versions").paginate(PolicyArn=arn):
        for version in page["Versions"]:
            if not version["IsDefaultVersion"]:
                iam.delete_policy_version(PolicyArn=arn, VersionId=version["VersionId"])
    iam.delete_policy(PolicyArn=arn)
    print(f"Removed policy: {arn}")


def cleanup(session, region, repo):
    guard = OwnerGuard.from_marker(session, region, repo)
    # A stale local marker cannot authorize removing a replacement team agent.
    # Validate the entire resource family before disabling even the first rule.
    owned = guard.check(for_cleanup=True)
    clients = guard.clients
    account, partition = guard.account, guard.partition
    print(f"AI cleanup account={account} region={region}")
    function = "aiops-invoke-harness"
    function_arn = f"arn:{partition}:lambda:{region}:{account}:function:{function}"
    lam = clients["lambda"]
    role = "aiops-lambda-role"
    for rule in ("aiops-alarm-to-agent", "aiops-scheduled-health-check"):
        if owned["rules"][rule]:
            remove_rule(clients["events"], rule)

    topic_file = repo / ".generated/sns-topic-arn"
    if owned["function"] and topic_file.exists():
        topic = topic_file.read_text().strip()
        if not topic.startswith(f"arn:{partition}:sns:{region}:{account}:"):
            raise ValueError("The saved alert topic does not belong to this account and region")
        remove_alert_subscription(clients["sns"], topic, function_arn)

    if owned["function"]:
        try:
            lam.delete_function(FunctionName=function)
        except lam.exceptions.ResourceNotFoundException:
            pass
    print(f"Removed function: {function}")
    for version in owned["layers"]:
        lam.delete_layer_version(LayerName="aiops-dependencies", VersionNumber=version)
    print("Removed Lambda dependency layer versions")

    ddb = clients["dynamodb"]
    for table in ("aiops-approvals", "aiops-reports"):
        if not owned["tables"][table]:
            continue
        try:
            ddb.delete_table(TableName=table)
        except ddb.exceptions.ResourceNotFoundException:
            continue
        ddb.get_waiter("table_not_exists").wait(
            TableName=table, WaiterConfig={"Delay": 2, "MaxAttempts": 90})
        print(f"Removed table: {table}")
    if owned["topic"]:
        clients["sns"].delete_topic(TopicArn=owned["topic"])
    sqs = clients["sqs"]
    if owned["queue"]:
        sqs.delete_queue(QueueUrl=owned["queue"])
    if owned["policy"]:
        remove_policy(clients["iam"], owned["policy"], role)
    print("AI cleanup completed. External Runtime, Lambda role and S3 configuration are preserved.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", required=True)
    args = parser.parse_args()
    try:
        cleanup(boto3.Session(region_name=args.region), args.region, Path(__file__).resolve().parents[2])
    except (ClientError, RuntimeError, ValueError) as error:
        print(f"AI cleanup failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
