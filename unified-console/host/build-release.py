#!/usr/bin/env python3
"""Build the downloadable, immutable single-stack console release. No AWS calls."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
spec = importlib.util.spec_from_file_location("unified_release_package", HERE / "package.py")
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


def release(root, output, bucket, region, download_origin):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
        raise ValueError("Use an existing DNS-safe code release bucket without dots")
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d", region):
        raise ValueError("Invalid release bucket region")
    if not re.fullmatch(r"https://[a-z0-9-]+\.cloudfront\.net", download_origin):
        raise ValueError("Use an HTTPS CloudFront code-download origin without a trailing slash")
    root, output = Path(root).resolve(), Path(output).resolve()
    artifact = package.build(root, output / "packages")
    template = json.loads((root / "unified-console/host/quick-create.json").read_text())
    # A template-only change must have a different immutable release prefix.
    seed = json.dumps(template, sort_keys=True, separators=(",", ":")).encode()
    release_id = hashlib.sha256(artifact["sha256"].encode() + b"\n" + seed).hexdigest()[:20]
    prefix = f"unified-console-releases/{release_id}"
    base = f"{download_origin}/{prefix}"
    template["Parameters"]["ArtifactUrl"]["Default"] = f"{base}/unified-console.tgz"
    template["Parameters"]["ArtifactSha256"]["Default"] = artifact["sha256"]
    template_bytes = (json.dumps(template, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(template_bytes) > 1_048_576:
        raise ValueError("CloudFormation template exceeds its uploaded-template limit")
    directory = output / release_id
    directory.mkdir(parents=True, exist_ok=True)
    package._immutable_write(directory / "unified-console.tgz", Path(artifact["archive"]).read_bytes())
    package._immutable_write(directory / "quick-create.json", template_bytes)
    commit = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    manifest = {
        "format": "dbops-unified-quick-create/v1",
        "release_id": release_id, "prefix": prefix,
        "archive_sha256": artifact["sha256"], "archive_bytes": artifact["size"],
        "template_sha256": hashlib.sha256(template_bytes).hexdigest(),
        "template_bytes": len(template_bytes),
        "source_commit": commit, "includes_working_tree": True,
        "bucket": bucket, "bucket_region": region, "download_origin": download_origin,
        "template_download_url": f"{base}/quick-create.json",
        "published": False,
    }
    manifest_path = directory / "manifest.json"
    if manifest_path.exists():
        existing = json.loads(manifest_path.read_text())
        if any(existing.get(k) != manifest[k] for k in (
                "release_id", "archive_sha256", "template_sha256", "bucket", "download_origin")):
            raise ValueError("Existing release manifest does not match immutable artifacts")
    else:
        package._immutable_write(manifest_path, (json.dumps(manifest, indent=2) + "\n").encode())
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--bucket-region", default="ap-northeast-2")
    parser.add_argument("--download-origin", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(release(ROOT, args.output, args.bucket, args.bucket_region, args.download_origin))


if __name__ == "__main__":
    main()
