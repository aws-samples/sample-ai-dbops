#!/usr/bin/env python3
"""Build a code-only immutable installer release. This command calls no AWS APIs."""
import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import tarfile
from pathlib import Path
from urllib.parse import urlencode

import yaml

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIRS = {
    "console", "ai-agent", "alerting", "app-signals", "auto-discovery", "custom-metrics",
    "dashboards", "exporters", "grafana", "infrastructure", "multi-account", "network",
    "prometheus", "scripts",
}
ROOT_FILES = {"deploy.sh", "cleanup.sh", "config.example.yaml", "LICENSE", "THIRD-PARTY-LICENSES.md"}
EXCLUDE_DIRS = {"docs", "tests", "node_modules", "dist", "artifacts", "__pycache__", "venv", "build"}
EXCLUDE_SUFFIXES = {".log", ".pem", ".key", ".tgz", ".zip", ".png", ".jpg", ".pdf", ".docx", ".pyc", ".md"}


class CfnLoader(yaml.SafeLoader):
    pass


def intrinsic(loader, tag, node):
    value = (loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
             else loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
             else loader.construct_mapping(node))
    if tag == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {tag if tag in ("Ref", "Condition") else "Fn::" + tag: value}


CfnLoader.add_multi_constructor("!", intrinsic)


def load_cfn_yaml(stream):
    """yaml.load(stream, Loader=CfnLoader) 와 같다. CfnLoader 는 SafeLoader 를 바탕으로 CloudFormation 태그(!Ref 등)만 더한다."""
    loader = CfnLoader(stream)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def eligible(name):
    path = Path(name)
    return (not path.is_absolute() and ".." not in path.parts
            and (path.parts[0] in RUNTIME_DIRS or name in ROOT_FILES)
            and not any(p.startswith(".") or p in EXCLUDE_DIRS for p in path.parts)
            and (path.suffix.lower() not in EXCLUDE_SUFFIXES or name in ROOT_FILES)
            and path.name not in {"config.local.yaml", "credentials", "state.json"}
            and not path.name.endswith("-resolved.yaml"))


def package(root):
    names = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-cz", "--others", "--exclude-standard"]).decode().split("\0")
    names = sorted({name for name in names if name and eligible(name)})
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", filename="", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            for name in names:
                path = root / name
                if path.is_symlink():
                    raise ValueError(f"Release symlinks require review: {name}")
                if not path.is_file():
                    raise ValueError(f"Missing release source: {name}")
                content = path.read_bytes()
                if re.search(rb"(?:AKIA|ASIA)[A-Z0-9]{16}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", content):
                    raise ValueError(f"Credential-shaped content must be removed from the release: {name}")
                info = tarfile.TarInfo(name)
                info.size = len(content)
                info.mode = 0o755 if path.suffix == ".sh" else 0o644
                info.mtime = 0
                archive.addfile(info, io.BytesIO(content))
    required = {"console/host/quick-start.sh", "console/lib/edge_access.py", "console/requirements.txt",
                "console/web/package-lock.json", "console/server.py", "deploy.sh", "config.example.yaml",
                "scripts/cloudwatch-scope.py", "scripts/lib/dbops_cloudwatch_scope.py",
                "scripts/dbops-mysql.py", "scripts/requirements-mysql.txt"}
    if not required.issubset(names):
        raise ValueError(f"Missing runtime files: {sorted(required - set(names))}")
    return buf.getvalue(), names


def build(root, output, bucket, region, bucket_region=None, download_origin=None):
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) or "." in bucket:
        raise ValueError("Use a DNS-safe S3 bucket name without dots")
    bucket_region = bucket_region or region
    if not all(re.fullmatch(r"[a-z]{2}-[a-z]+-\d", value) for value in (region, bucket_region)):
        raise ValueError("Unsupported region")
    archive, files = package(root)
    sha = hashlib.sha256(archive).hexdigest()
    prefix = "installer-releases/" + sha[:20]
    if download_origin and not re.fullmatch(r"https://[a-z0-9-]+\.cloudfront\.net", download_origin):
        raise ValueError("Expected an HTTPS CloudFront download origin")
    base = (download_origin or f"https://{bucket}.s3.{bucket_region}.amazonaws.com") + "/" + prefix
    template = load_cfn_yaml((root / "console/host/quick-create.yaml").read_text())
    template["Parameters"]["ArtifactUrl"]["Default"] = base + "/dbmon.tgz"
    template["Parameters"]["ArtifactSha256"]["Default"] = sha
    out = output / sha[:20]
    out.mkdir(parents=True, exist_ok=True)
    template_bytes = json.dumps(template, ensure_ascii=False, indent=2).encode() + b"\n"
    template_name = "quick-create.json"
    query = urlencode({"templateURL": base + "/" + template_name, "stackName": "dbmon-console"})
    launch_url = f"https://{region}.console.aws.amazon.com/cloudformation/home?region={region}#/stacks/create/review?{query}"
    manifest = {
        "release_id": sha[:20], "archive_sha256": sha, "archive_bytes": len(archive),
        "template_sha256": hashlib.sha256(template_bytes).hexdigest(),
        "source_commit": subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip(),
        "includes_working_tree": True, "bucket": bucket, "region": region, "bucket_region": bucket_region,
        "prefix": prefix, "launch_url": launch_url, "files": files,
        "published": False, "download_origin": download_origin,
        "template_download_url": base + "/" + template_name,
        "installation_method": "upload-template" if download_origin else "quick-create",
    }
    (out / "dbmon.tgz").write_bytes(archive)
    (out / template_name).write_bytes(template_bytes)
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    (out / "INSTALL.txt").write_text(
        "아직 게시되지 않은 설치 릴리스입니다.\n"
        "publish-release.py로 업로드하고 HTTPS 다운로드 검증 후 공유하세요.\n"
        "설치: AWS 콘솔 -> CloudFormation -> 스택 생성 -> quick-create.json 업로드.\n"
        "AllowedClientIPv4에 현재 공인 IPv4를 입력하고 스택을 생성합니다.\n"
        "CREATE_COMPLETE 후 출력 ConsoleUrl을 엽니다. 웹에서 VPC·서브넷을 선택해 EKS에 설치합니다.\n\n"
        f"템플릿 다운로드: {base}/{template_name}\n")
    if download_origin:
        manifest["launch_url"] = None  # CloudFormation TemplateURL requires S3; CDN is download-only.
        (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True, help="Approved public code-release bucket; no bucket is created")
    parser.add_argument("--region", default="ap-northeast-2")
    parser.add_argument("--bucket-region", help="Release bucket region; defaults to the installation region")
    parser.add_argument("--download-origin", help="CloudFront OAC download origin for a private release bucket")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(build(ROOT, args.output.resolve(), args.bucket, args.region, args.bucket_region, args.download_origin))


if __name__ == "__main__":
    main()
