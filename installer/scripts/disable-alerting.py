#!/usr/bin/env python3
"""Disable this installation's alert rules while preserving recording rules and SNS."""
import argparse
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
import yaml

ALERT_NAMES = ("db-monitoring-rules", "db-monitoring-engine-alerts")


def disable(config, state, session=None):
    if config["backend"]["type"] == "eks":
        for name in ALERT_NAMES:
            (state / "eks-rules" / (name + ".yaml")).unlink(missing_ok=True)
        (state / "eks-alertmanager.yaml").unlink(missing_ok=True)
        print("EKS: 알림 규칙 제거, Alertmanager는 다음 Helm 적용에서 비활성화", flush=True)
        return
    marker = state / "amp-alerting-workspace-id"
    if not marker.exists():
        if (state / "amp-alert-rules.yaml").exists():
            raise ValueError("기존 AMP 알림의 설치 기록이 없습니다. 연결한 워크스페이스와 알림 규칙을 확인하세요.")
        print("AMP: 이 설치에서 활성화한 알림 없음", flush=True)
        return
    workspace = marker.read_text().strip()
    if workspace != (state / "amp-workspace-id").read_text().strip():
        raise ValueError("AMP 알림 설치 기록과 현재 워크스페이스가 다릅니다. 기존 알림을 보존합니다.")
    session = session or boto3.Session(region_name=config["aws_region"])
    if session.client("sts").get_caller_identity()["Account"] != str(config["aws_account_id"]):
        raise ValueError("알림 해제 계정이 설치 계정과 다릅니다.")
    amp = session.client("amp")
    # A receiver with no integrations stops notifications before deleting rules.
    body = yaml.safe_dump({"alertmanager_config": yaml.safe_dump({
        "route": {"receiver": "disabled"}, "receivers": [{"name": "disabled"}]
    })}).encode()
    try:
        amp.put_alert_manager_definition(workspaceId=workspace, data=body)
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    for name in ALERT_NAMES:
        try:
            amp.delete_rule_groups_namespace(workspaceId=workspace, name=name)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
    print("AMP: 이 설치의 알림 전송 비활성화 및 알림 규칙 삭제 요청 완료. Recording 규칙과 SNS 구독은 보존.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        disable(yaml.safe_load(args.config.read_text()), args.state_dir)
    except Exception as error:
        raise SystemExit("[ERROR] 알림 비활성화 실패: " + str(error)) from None
