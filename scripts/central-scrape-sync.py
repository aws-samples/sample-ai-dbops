#!/usr/bin/env python3
"""Publish saved scrape sources, with exact digest and one fixed ConfigMap."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from dbops_scrape_publication import KubectlClient, PublicationError, publish


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("publish")
    command.add_argument("--version", required=True)
    command.add_argument("--expected-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        result = publish(Path(__file__).resolve().parents[1], KubectlClient(), args.version, args.expected_sha256)
    except Exception as exc:
        # Source YAML and kubectl error output can include credentials. Never echo either.
        code = str(exc) if isinstance(exc, PublicationError) else "publication_failed"
        print(json.dumps({"status": "failed", "error": code}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
