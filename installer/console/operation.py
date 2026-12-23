#!/usr/bin/env python3
"""Run a reviewed console request; failures remain in the job log and result."""
import argparse
import json
from pathlib import Path
import sys

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from jobs import redact
from operations import Operations, stamp, write_json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(args.request.read_text())
    result = {"status": "failed", "checks": [], "resources": [], "summary": ""}
    runner = None
    try:
        session = boto3.Session(region_name=request["config"]["aws_region"])
        runner = Operations(session, Path(__file__).resolve().parent.parent, request["data_dir"], request)
        result = runner.execute()
        print(f"[COMPLETE] {result['summary']}", flush=True)
        return 0
    except Exception as error:
        result = runner.result if runner else result
        result.update(status="failed", ended=stamp(), summary=redact(str(error))[:1200])
        result["checks"].append({"name": result.get("stage", "작업 시작"), "status": "failed",
                                 "detail": result["summary"]})
        print(f"[ERROR] {result['summary']}", flush=True)
        return 1
    finally:
        write_json(request["result_file"], result)


if __name__ == "__main__":
    sys.exit(main())
