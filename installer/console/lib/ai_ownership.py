"""Ownership boundary for the installer's legacy AI connector resources.

An existing name or a local marker is never permission to adopt cloud resources.
New resources are tagged on creation; untagged and other-owner resources stop both
deployment and cleanup before any AWS mutation. The external Runtime and IAM role
are prerequisites and are never claimed or deleted.
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import sys

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

OWNER_TAG = "dbops-installer-owner"
FUNCTION = "aiops-invoke-harness"
ROLE = "aiops-lambda-role"
LAYER = "aiops-dependencies"
MARKER = ".generated/console-ai-owner"


def owner_value(account, region, project):
    if not re.fullmatch(r"\d{12}", account or ""):
        raise ValueError("AI 소유권 계정이 올바르지 않습니다.")
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d", region or ""):
        raise ValueError("AI 소유권 리전이 올바르지 않습니다.")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", project or ""):
        raise ValueError("AI 설치 프로젝트 이름이 필요합니다.")
    return f"{account}|{region}|{project}"


def marker_owner(repo):
    marker = Path(repo) / MARKER
    if not marker.is_file() or marker.is_symlink():
        raise ValueError("AI 소유권 기록이 없습니다. 기존 AI 리소스는 변경하거나 삭제하지 않습니다.")
    parts = marker.read_text(encoding="utf-8").strip().split("|")
    if len(parts) != 3:
        raise ValueError("AI 소유권 기록이 올바르지 않습니다.")
    return owner_value(*parts)


def token_for(owner):
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()


class OwnerGuard:
    def __init__(self, session, region, account, project):
        self.owner = owner_value(account, region, project)
        self.token = token_for(self.owner)
        self.region, self.account = region, account
        config = Config(connect_timeout=5, read_timeout=15,
                        retries={"total_max_attempts": 2, "mode": "standard"})
        self.clients = {name: session.client(name, region_name=region, config=config)
                        for name in ("sts", "lambda", "iam", "events", "sns", "sqs", "dynamodb", "s3")}
        identity = self.clients["sts"].get_caller_identity()
        if identity["Account"] != account:
            raise ValueError("AI 소유권 계정과 현재 AWS 세션이 다릅니다.")
        self.partition = identity["Arn"].split(":")[1]

    @classmethod
    def from_marker(cls, session, region, repo):
        account, saved_region, project = marker_owner(repo).split("|")
        if saved_region != region:
            raise ValueError("AI 소유권 리전과 정리 요청의 리전이 다릅니다.")
        return cls(session, region, account, project)

    @property
    def layer_description(self):
        return f"{OWNER_TAG}={self.token}"

    def require_tags(self, name, tags):
        if isinstance(tags, list):
            tags = {item["Key"]: item["Value"] for item in tags}
        if not isinstance(tags, dict) or tags.get(OWNER_TAG) != self.token:
            raise ValueError(
                f"AI 리소스 소유권 충돌: {name}. 이 설치의 AWS 소유권 태그가 없어 "
                "기존 리소스를 보존합니다. 다른 에이전트가 없는 계정·리전에서 설치하세요.")

    def function(self):
        client = self.clients["lambda"]
        try:
            item = client.get_function(FunctionName=FUNCTION)
        except client.exceptions.ResourceNotFoundException:
            return None
        if item.get("TagsError"):
            raise ValueError("AI Lambda 소유권 태그를 조회하지 못했습니다. lambda:ListTags 권한을 확인하세요.")
        self.require_tags(FUNCTION, item.get("Tags", {}))
        expected = f"arn:{self.partition}:iam::{self.account}:role/{ROLE}"
        if item["Configuration"].get("Role") != expected:
            raise ValueError("AI Lambda의 실행 역할이 다른 설치의 역할입니다. 변경과 삭제를 중단합니다.")
        return item["Configuration"]

    def policy(self, *, for_cleanup=False):
        client = self.clients["iam"]
        arn = f"arn:{self.partition}:iam::{self.account}:policy/aiops-agent-policy"
        try:
            client.get_policy(PolicyArn=arn)
        except client.exceptions.NoSuchEntityException:
            return None
        tags = [tag for page in client.get_paginator("list_policy_tags").paginate(PolicyArn=arn)
                for tag in page["Tags"]]
        self.require_tags(arn, tags)
        if not for_cleanup:
            for page in client.get_paginator("list_entities_for_policy").paginate(PolicyArn=arn):
                if (any(item["RoleName"] != ROLE for item in page.get("PolicyRoles", []))
                        or page.get("PolicyUsers") or page.get("PolicyGroups")):
                    raise ValueError("AI IAM 정책을 다른 역할·사용자·그룹도 사용합니다. 공유 정책을 변경하지 않습니다.")
        return arn

    def layers(self):
        versions = []
        client = self.clients["lambda"]
        for page in client.get_paginator("list_layer_versions").paginate(LayerName=LAYER):
            for item in page["LayerVersions"]:
                if item.get("Description") != self.layer_description:
                    raise ValueError(f"AI 리소스 소유권 충돌: {LAYER} 버전 {item['Version']}. 기존 Layer를 보존합니다.")
                versions.append(item["Version"])
        return versions

    def rule(self, name):
        client = self.clients["events"]
        try:
            item = client.describe_rule(Name=name)
        except client.exceptions.ResourceNotFoundException:
            return None
        self.require_tags(name, client.list_tags_for_resource(ResourceARN=item["Arn"])["Tags"])
        return item["Arn"]

    def table(self, name):
        client = self.clients["dynamodb"]
        try:
            arn = client.describe_table(TableName=name)["Table"]["TableArn"]
        except client.exceptions.ResourceNotFoundException:
            return None
        tags = [tag for page in client.get_paginator("list_tags_of_resource").paginate(ResourceArn=arn)
                for tag in page["Tags"]]
        self.require_tags(name, tags)
        return arn

    def topic(self):
        client = self.clients["sns"]
        arn = f"arn:{self.partition}:sns:{self.region}:{self.account}:aiops-reports"
        try:
            client.get_topic_attributes(TopicArn=arn)
        except client.exceptions.NotFoundException:
            return None
        self.require_tags(arn, client.list_tags_for_resource(ResourceArn=arn)["Tags"])
        return arn

    def queue(self):
        client = self.clients["sqs"]
        try:
            url = client.get_queue_url(QueueName="aiops-dlq")["QueueUrl"]
        except client.exceptions.QueueDoesNotExist:
            return None
        self.require_tags("aiops-dlq", client.list_queue_tags(QueueUrl=url).get("Tags", {}))
        return url

    def bucket(self):
        client = self.clients["s3"]
        name = f"aiops-config-{self.account}-{self.region}"
        try:
            tags = client.get_bucket_tagging(Bucket=name, ExpectedBucketOwner=self.account)["TagSet"]
        except client.exceptions.NoSuchBucket:
            return None
        # NoSuchTagSet and access failures intentionally stop deployment. They
        # cannot establish ownership and must never lead to claiming a bucket.
        self.require_tags(name, tags)
        return name

    def check(self, *, for_cleanup=False):
        """Read the complete resource family before the caller mutates anything."""
        resources = {"function": self.function(), "policy": self.policy(for_cleanup=for_cleanup),
                     "layers": self.layers()}
        resources["rules"] = {name: self.rule(name) for name in
                              ("aiops-alarm-to-agent", "aiops-scheduled-health-check")}
        resources["tables"] = {name: self.table(name) for name in ("aiops-approvals", "aiops-reports")}
        resources["topic"] = self.topic()
        resources["queue"] = self.queue()
        if not for_cleanup:
            resources["bucket"] = self.bucket()
        return resources


def main():
    parser = argparse.ArgumentParser(description="Check installer AI ownership before deployment.")
    parser.add_argument("--region", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--project", default=os.environ.get("INSTALLER_PROJECT_NAME", ""))
    parser.add_argument("--repo", type=Path, required=True)
    args = parser.parse_args()
    try:
        project = args.project
        marker = args.repo / MARKER
        saved = marker_owner(args.repo) if marker.exists() else None
        if not project and saved:
            project = saved.split("|")[2]
        guard = OwnerGuard(boto3.Session(region_name=args.region), args.region, args.account, project)
        if saved and saved != guard.owner:
            raise ValueError("이 작업 폴더는 다른 프로젝트의 AI 소유권 기록을 가지고 있습니다.")
        guard.check()
        marker.parent.mkdir(parents=True, exist_ok=True)
        temporary = marker.with_name(marker.name + ".tmp")
        temporary.write_text(guard.owner + "\n", encoding="utf-8")
        temporary.replace(marker)
        print(guard.token)
        return 0
    except (BotoCoreError, ClientError, ValueError, OSError) as error:
        print(f"AI ownership preflight failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
