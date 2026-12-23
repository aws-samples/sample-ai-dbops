#!/usr/bin/env python3
"""Publish a verified release into an existing code-only bucket and CDN."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import urllib.parse
import urllib.request

import boto3
from botocore.exceptions import ClientError


def _https_opener():
    """An opener that only speaks HTTPS (plus the error/redirect/proxy processing urlopen applies)."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPRedirectHandler(),
                    urllib.request.HTTPErrorProcessor(), urllib.request.HTTPSHandler()):
        opener.add_handler(handler)
    return opener


def _open_https(request, timeout):
    """urlopen(request, timeout=...) restricted to https:// URLs."""
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Only https URLs are allowed")
    return _https_opener().open(request, timeout=timeout)


def publish(directory, profile, account):
    directory = Path(directory).resolve()
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest.get("format") != "dbops-unified-quick-create/v1":
        raise ValueError("Unexpected release manifest format")
    prefix, origin = manifest["prefix"], manifest["download_origin"]
    if not re.fullmatch(r"unified-console-releases/[a-f0-9]{20}", prefix):
        raise ValueError("Invalid immutable release prefix")
    if not re.fullmatch(r"https://[a-z0-9-]+\.cloudfront\.net", origin):
        raise ValueError("Invalid code download origin")
    session = boto3.Session(profile_name=profile, region_name=manifest["bucket_region"])
    identity = session.client("sts").get_caller_identity()
    if identity["Account"] != account or ":assumed-role/Admin/" not in identity["Arn"]:
        raise ValueError("AWS account and Admin role must match before publishing")
    s3, bucket = session.client("s3"), manifest["bucket"]
    s3.head_bucket(Bucket=bucket, ExpectedBucketOwner=account)
    uploads = [
        ("unified-console.tgz", manifest["archive_sha256"], "application/gzip"),
        ("quick-create.json", manifest["template_sha256"], "application/json"),
    ]
    # Verify every local artifact before making any publication writes.
    data = {}
    for name, expected, _ in uploads:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular release file: {name}")
        data[name] = path.read_bytes()
        if hashlib.sha256(data[name]).hexdigest() != expected:
            raise ValueError(f"Release changed after review: {name}")
    for name, expected, content_type in uploads:
        key = f"{prefix}/{name}"
        try:
            previous = s3.head_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account)
        except ClientError as error:
            if error.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
                raise
            s3.put_object(
                Bucket=bucket, Key=key, Body=data[name], ExpectedBucketOwner=account,
                ContentType=content_type, ContentDisposition=f'attachment; filename="{name}"',
                ServerSideEncryption="AES256", CacheControl="public,max-age=31536000,immutable",
                Metadata={"sha256": expected}, IfNoneMatch="*",
            )
        else:
            if previous.get("Metadata", {}).get("sha256") != expected:
                raise ValueError(f"Refusing to replace a published immutable object: {name}")
        # No AWS credentials are sent to the public download endpoint.
        with _open_https(f"{origin}/{key}", timeout=45) as response:
            downloaded = response.read(len(data[name]) + 1)
        if hashlib.sha256(downloaded).hexdigest() != expected:
            raise ValueError(f"Anonymous HTTPS download verification failed: {name}")
    manifest["published"] = True
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return {"published": True, "template_download_url": manifest["template_download_url"],
            "release_id": manifest["release_id"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_dir", type=Path)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--expected-account", required=True)
    args = parser.parse_args()
    print(json.dumps(publish(args.release_dir, args.profile, args.expected_account)))


if __name__ == "__main__":
    main()
