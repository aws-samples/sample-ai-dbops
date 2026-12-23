#!/usr/bin/env python3
"""Render the autoscaler JSON contract offline; no AWS or Kubernetes calls."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile


def build_config(args):
    if args.enabled not in ("true", "false"):
        raise ValueError("enabled must be true or false")
    def integer(value, key):
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise ValueError(f"{key} must be a positive integer")
        return int(value)
    lo = integer(args.min_nodes, "min_nodes")
    desired = integer(args.desired_nodes, "desired_nodes")
    hi = integer(args.max_nodes, "max_nodes")
    if not 3 <= lo <= desired <= hi <= 100:
        raise ValueError("require 3 <= min_nodes <= desired_nodes <= max_nodes <= 100")
    for key in ("cluster_name", "nodegroup_name"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", getattr(args, key)):
            raise ValueError(f"invalid {key}")
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[1-9][0-9]*", args.region):
        raise ValueError("invalid region")
    if args.account_id and not re.fullmatch(r"[0-9]{12}", args.account_id):
        raise ValueError("account_id must be empty or 12 digits")
    if not re.fullmatch(r"v1\.[0-9]+\.[0-9]+", args.image_tag):
        raise ValueError("image_tag must be an explicit v1.MINOR.PATCH release, never latest")
    return dict(enabled=args.enabled == "true", cluster_name=args.cluster_name,
                nodegroup_name=args.nodegroup_name, region=args.region,
                account_id=args.account_id, min_nodes=lo, desired_nodes=desired,
                max_nodes=hi, image_tag=args.image_tag, namespace="kube-system")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--enabled", required=True)
    p.add_argument("--cluster-name", required=True)
    p.add_argument("--nodegroup-name", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--account-id", default="")
    p.add_argument("--min-nodes", default="3")
    p.add_argument("--desired-nodes", default="3")
    p.add_argument("--max-nodes", default="5")
    p.add_argument("--image-tag", default="v1.35.0")
    p.add_argument("--output", type=Path)
    args = p.parse_args(argv)
    try:
        config = build_config(args)
        data = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            name = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent,
                                                 prefix=".autoscaler-", suffix=".json", delete=False) as f:
                    name = f.name
                    f.write(data)
                os.replace(name, args.output)
                name = None
            finally:
                if name:
                    Path(name).unlink(missing_ok=True)
        else:
            print(data, end="")
    except (ValueError, OSError) as exc:
        print(f"autoscaler config refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
