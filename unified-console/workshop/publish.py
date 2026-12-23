#!/usr/bin/env python3
"""Publish the built workshop to its private S3 bucket and CloudFront distribution."""
import argparse
import hashlib
import json
import mimetypes
from pathlib import Path
import re
import sys
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent


def publish(args):
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    config = Config(connect_timeout=5, read_timeout=30, retries={"mode": "standard", "max_attempts": 4})
    who = session.client("sts", config=config).get_caller_identity()
    if who["Account"] != args.expected_account or ":assumed-role/Admin/" not in who["Arn"]:
        raise ValueError("Select the expected publisher account's Admin role")
    s3 = session.client("s3", config=config)
    cf = session.client("cloudfront", config=config)
    distribution = cf.get_distribution(Id=args.distribution)["Distribution"]
    if not any(origin["DomainName"].startswith(args.bucket + ".s3.")
               for origin in distribution["DistributionConfig"]["Origins"]["Items"]):
        raise ValueError("Distribution does not serve the specified release bucket")
    s3.head_bucket(Bucket=args.bucket, ExpectedBucketOwner=args.expected_account)
    site = HERE / "site"
    metadata = json.loads((site / "release.json").read_text())
    origin = "https://" + distribution["DomainName"]
    if not metadata["template_download_url"].startswith(origin + "/unified-console-releases/"):
        raise ValueError("Workshop and release download origins differ")
    files = sorted(p for p in site.rglob("*") if p.is_file())
    if not files or not (site / "index.html").is_file():
        raise ValueError("Build the workshop first")
    for path in files:
        key = path.relative_to(site).as_posix()
        # the Korean page at the top, the English page under en/ (build.py), the downloads under files/
        if not (key in ("index.html", "release.json", "en/index.html") or re.fullmatch(r"(?:en/)?assets/[\w-]+\.png", key)
                or re.fullmatch(r"files/[\w-]+\.(?:yaml|sh)", key)):
            raise ValueError(f"Unexpected public file: {key}")
        data = path.read_bytes()
        if path.suffix != ".png" and re.search(rb"(?:AKIA|ASIA)[A-Z0-9]{16}|PRIVATE KEY", data):
            raise ValueError(f"Credential-shaped text in {key}")
        digest = hashlib.sha256(data).hexdigest()
        s3.put_object(
            Bucket=args.bucket, Key=key, Body=data, ExpectedBucketOwner=args.expected_account,
            ContentType=mimetypes.guess_type(key)[0] or "application/octet-stream",
            CacheControl="public,max-age=60" if path.suffix != ".png" else "public,max-age=86400",
            ServerSideEncryption="AES256", Metadata={"sha256": digest},
        )
        result = s3.head_object(Bucket=args.bucket, Key=key, ExpectedBucketOwner=args.expected_account)
        if result["ContentLength"] != len(data) or result["Metadata"].get("sha256") != digest:
            raise ValueError(f"Upload verification failed: {key}")
    invalidation = cf.create_invalidation(
        DistributionId=args.distribution,
        InvalidationBatch={"CallerReference": f"workshop-{time.time_ns()}",
                           "Paths": {"Quantity": 2, "Items": ["/", "/*"]}},
    )["Invalidation"]["Id"]
    print(f"Uploaded {len(files)} files: {origin}/")
    print(f"Invalidation: {invalidation}. Verify the HTTPS page after it completes.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--expected-account", required=True)
    parser.add_argument("--region", default="ap-northeast-2")
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--distribution", required=True)
    args = parser.parse_args()
    try:
        publish(args)
        return 0
    except (ClientError, ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
