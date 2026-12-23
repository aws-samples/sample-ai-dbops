#!/usr/bin/env python3
"""Publisher-only upload to an existing, approved code-release bucket.

The installer customer does not run this. No bucket/IAM/public-access settings
are changed. An installation link is released only after anonymous HTTPS
downloads match both locally reviewed artifacts.
"""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPRedirectHandler, HTTPSHandler, OpenerDirector,
                            ProxyHandler, UnknownHandler)


def open_https(url, timeout):
    """https URL 만 연다(file:// 등 다른 스킴은 거부). 처리기는 urlopen 기본 opener 에서 https 에 필요한 것만 남겼다."""
    if urlparse(url).scheme != "https":
        raise ValueError(f"https URL 이 아닙니다: {url}")
    opener = OpenerDirector()
    for handler in (ProxyHandler(), UnknownHandler(), HTTPSHandler(), HTTPDefaultErrorHandler(), HTTPRedirectHandler(),
                    HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener.open(url, timeout=timeout)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("release_dir", type=Path)
    p.add_argument("--profile", required=True)
    p.add_argument("--expected-account", required=True)
    args = p.parse_args()
    directory = args.release_dir.resolve()
    manifest = json.loads((directory / "manifest.json").read_text())
    bucket_region = manifest["bucket_region"]

    def aws(*argv, check=True):
        result = subprocess.run(
            ["aws", *argv, "--profile", args.profile, "--region", bucket_region,
             "--no-cli-pager", "--no-cli-auto-prompt", "--output", "json"],
            capture_output=True, text=True)
        if check and result.returncode:
            raise RuntimeError(result.stderr.strip())
        return result

    identity = json.loads(aws("sts", "get-caller-identity").stdout)
    if identity["Account"] != args.expected_account or ":assumed-role/Admin/" not in identity["Arn"]:
        raise SystemExit("Target must match --expected-account and assumed-role/Admin/. No upload performed.")
    bucket, prefix = manifest["bucket"], manifest["prefix"]
    aws("s3api", "head-bucket", "--bucket", bucket, "--expected-bucket-owner", args.expected_account)
    uploads = [("dbmon.tgz", manifest["archive_sha256"], "application/gzip"),
               ("quick-create.json", manifest["template_sha256"], "application/json")]
    for name, expected, ctype in uploads:
        path = directory / name
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != expected:
            raise SystemExit(f"Artifact changed after review: {name}")
        key = prefix + "/" + name
        previous = aws("s3api", "head-object", "--bucket", bucket, "--key", key, check=False)
        if previous.returncode == 0:
            if json.loads(previous.stdout).get("Metadata", {}).get("sha256") != expected:
                raise SystemExit(f"Refusing to overwrite immutable release object: {name}")
        else:
            if "404" not in previous.stderr and "Not Found" not in previous.stderr:
                raise RuntimeError(previous.stderr.strip())
            aws("s3api", "put-object", "--bucket", bucket, "--key", key, "--body", str(path),
                "--expected-bucket-owner", args.expected_account, "--content-type", ctype,
                "--content-disposition", f'attachment; filename="{name}"',
                "--server-side-encryption", "AES256", "--cache-control", "public,max-age=31536000,immutable",
                "--metadata", json.dumps({"sha256": expected}), "--if-none-match", "*")
        url = (manifest.get("download_origin") or f"https://{bucket}.s3.{bucket_region}.amazonaws.com") + "/" + key
        try:
            with open_https(url, timeout=30) as response:
                remote = response.read(path.stat().st_size + 1)
        except Exception:
            raise SystemExit(
                "Uploaded, but anonymous HTTPS download is unavailable. The release is NOT ready. "
                "Check the code-release CloudFront OAC policy; public-access blocks were not changed.")
        if hashlib.sha256(remote).hexdigest() != expected:
            raise SystemExit(f"Public artifact verification failed: {name}")
    manifest["published"] = True
    (directory / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    (directory / "INSTALL.txt").write_text(
        "설치 파일 익명 HTTPS 다운로드 및 SHA256 검증 완료.\n"
        "새 계정에서 CloudFormation 스택 생성을 열고 다운로드한 quick-create.json을 업로드하세요.\n"
        "AllowedClientIPv4를 입력합니다. CREATE_COMPLETE 후 출력 ConsoleUrl을 엽니다.\n\n"
        + manifest["template_download_url"] + "\n")
    print("Release verified. Template download:\n" + manifest["template_download_url"])


if __name__ == "__main__":
    main()
