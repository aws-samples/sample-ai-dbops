#!/usr/bin/env python3
"""Remove this installation's discovery IAM resources after its namespace is gone."""
import argparse
from pathlib import Path

import boto3


def owned(tags, project):
    values = {tag["Key"]: tag["Value"] for tag in tags}
    return values.get("Project") == project and values.get("ManagedBy") == "db-monitoring-platform"


def cleanup(iam, account, project, cluster, generated, dry_run=False):
    if not (generated / "db-discovery-trust-policy.json").exists():
        print("자동 발견 IAM 설치 기록 없음: 기존 역할과 정책 보존")
        return
    role_name = f"{project}-{cluster}-db-discovery-role"
    policy_arn = f"arn:aws:iam::{account}:policy/{project}-db-discovery-policy"
    try:
        role = iam.get_role(RoleName=role_name)["Role"]
    except iam.exceptions.NoSuchEntityException:
        role = None
    if role:
        if not owned(role.get("Tags", []), project):
            raise ValueError(f"자동 발견 역할의 소유권 태그가 다릅니다. 보존했습니다: {role_name}")
        attached = list(iam.get_paginator("list_attached_role_policies").paginate(
            RoleName=role_name).search("AttachedPolicies[]"))
        inline = list(iam.get_paginator("list_role_policies").paginate(
            RoleName=role_name).search("PolicyNames[]"))
        if inline or any(p["PolicyArn"] != policy_arn for p in attached):
            raise ValueError(f"자동 발견 역할에 다른 정책이 추가되어 보존했습니다: {role_name}")
        if dry_run:
            print(f"정리 계획: 자동 발견 역할 {role_name}")
        else:
            for policy in attached:
                iam.detach_role_policy(RoleName=role_name, PolicyArn=policy["PolicyArn"])
            iam.delete_role(RoleName=role_name)
            print(f"자동 발견 역할 삭제: {role_name}")
    try:
        policy = iam.get_policy(PolicyArn=policy_arn)["Policy"]
    except iam.exceptions.NoSuchEntityException:
        return
    if not owned(policy.get("Tags", []), project):
        print(f"소유권 태그가 없는 기존 자동 발견 정책 보존: {policy_arn}")
        return
    # 드라이런에는 소유 역할의 분리 계획이 아직 적용되지 않았다.
    attachments = policy.get("AttachmentCount", 0)
    owned_attachments = sum(item["PolicyArn"] == policy_arn for item in attached) if role and dry_run else 0
    boundary_use = policy.get("PermissionsBoundaryUsageCount", 0)
    if boundary_use or attachments > owned_attachments:
        print(f"연결된 다른 역할 또는 권한 경계가 있어 자동 발견 정책 보존: {policy_arn}")
        return
    versions = list(iam.get_paginator("list_policy_versions").paginate(
        PolicyArn=policy_arn).search("Versions[]"))
    if dry_run:
        print(f"정리 계획: 자동 발견 정책 {policy_arn} (소유 역할의 연결 해제 뒤 삭제 예정)")
        return
    for version in versions:
        if not version["IsDefaultVersion"]:
            iam.delete_policy_version(PolicyArn=policy_arn, VersionId=version["VersionId"])
    iam.delete_policy(PolicyArn=policy_arn)
    print(f"자동 발견 정책 삭제: {policy_arn}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--generated", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    session = boto3.Session(region_name=args.region)
    identity = session.client("sts").get_caller_identity()
    if identity["Account"] != args.account:
        raise ValueError("정리 대상 계정과 실행 계정이 다릅니다")
    cleanup(session.client("iam"), args.account, args.project, args.cluster, args.generated, args.dry_run)


if __name__ == "__main__":
    main()
