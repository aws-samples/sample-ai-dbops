"""선택적(opt-in) 리소스 생성. 플래그 없이는 아무것도 만들지 않는다.

여기서 만들 수 있는 것은 '이 콘솔만 쓰는' 리소스로 한정한다:
  - ECR 저장소(image.ensure_repository)
  - IRSA 역할 + 인라인 최소권한 정책(--create-iam)
  - StorageClass(--create-storageclass): CSI 드라이버가 실제로 설치돼 있을 때만
만들지 않는 것: Namespace, EKS 클러스터, AMP 워크스페이스, RDS, 기존 공용 역할/정책 수정.
와일드카드 관리자 권한(Action:*, Resource:*)은 어떤 경로로도 만들지 않는다.
"""
import json

from . import bedrock_access
from .errors import DeployError

ROLE_DESCRIPTION = "DBOps management console (read-only AMP query + Bedrock InvokeModel)"
POLICY_NAME = "dbops-console-minimal"


def trust_policy(account_id, oidc_provider_host, namespace, service_account):
    if not oidc_provider_host:
        raise DeployError(
            "oidc_unknown",
            "클러스터 OIDC 공급자를 확인하지 못해 신뢰정책을 만들 수 없습니다.",
            "aws eks describe-cluster 가 성공하는 자격증명으로 다시 실행하세요(오프라인 모드에서는 생성할 수 없습니다).",
        )
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Federated": "arn:aws:iam::" + account_id + ":oidc-provider/" + oidc_provider_host},
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Condition": {
                    "StringEquals": {
                        oidc_provider_host + ":aud": "sts.amazonaws.com",
                        oidc_provider_host + ":sub": "system:serviceaccount:" + namespace + ":" + service_account,
                    }
                },
            }
        ],
    }


def permission_policy(config, model_access=None):
    """AMP 질의(읽기) + 지정 모델 InvokeModel + GetCallerIdentity 가 기본이다.

    실행 이력이 구성된 경우에만 저널 로그그룹 읽기(logs:FilterLogEvents)와 승인 테이블
    접근(GetItem/Scan + UpdateItem)을 해당 리소스 ARN 으로만 한정해 추가한다
    (근거: dbops_console/ai_bridge.py 가 실제로 호출하는 API).
    DB 쓰기·Secrets 읽기·kubernetes 관리 권한은 어떤 경우에도 넣지 않는다.
    """
    statements = []
    if config.metrics_backend == "managed":
        # eks 선택(클러스터 안 Prometheus)에서는 AMP 질의 권한을 만들지 않는다 —
        # 쓰지 않는 워크스페이스 ARN 에 권한을 부여하지 않는다(생성 0개).
        statements.append(
            {
                "Sid": "AmpQueryOnly",
                "Effect": "Allow",
                "Action": ["aps:QueryMetrics", "aps:GetLabels", "aps:GetSeries", "aps:GetMetricMetadata"],
                "Resource": config.amp_workspace_arn,
            }
        )
    if config.manual_ai_enabled:
        # 추론 프로파일은 프로파일 ARN 만으로 호출되지 않는다 — 사전점검이 확인한 목적지 모델까지
        # 함께 허용해야 한다. 확인하지 못했으면 bedrock_access 가 fail closed 로 막는다.
        if model_access is None:
            model_access = bedrock_access.resolve(config)
        if model_access.model_id != config["manual_ai"]["model_id"]:
            raise DeployError(
                "bedrock_model_access_stale",
                "사전점검에서 확인한 모델과 설정의 model_id 가 다릅니다.",
                "설정을 바꿨다면 사전점검부터 다시 실행하세요.",
            )
        statements.extend(model_access.statements)
    engines = {target.get("engine") for target in (config["diagnosis"].get("targets") or [])}
    if "dynamodb" in engines:
        # DynamoDB 대상은 CloudWatch 경유 지표를 함께 읽는다(읽기 전용)
        statements.append(
            {
                "Sid": "CloudWatchReadForDynamoDbTargets",
                "Effect": "Allow",
                "Action": ["cloudwatch:GetMetricData", "cloudwatch:ListMetrics"],
                "Resource": "*",
            }
        )
    if config.cloudwatch_mapped_targets:
        # CloudWatch AWS/RDS 지표(예: CPUUtilization)는 RDS 차원이 '명시된' 대상이 있을 때만 읽는다.
        # GetMetricData 는 리소스 수준 권한을 지원하지 않으므로 Resource 는 * 이고, 조건을
        # fleet.inventory 선언만으로 넓히지 않는다(권한을 설정 선언으로 자동 확장하지 않음).
        statements.append(
            {
                "Sid": "CloudWatchReadForMappedRdsTargets",
                "Effect": "Allow",
                "Action": ["cloudwatch:GetMetricData"],
                "Resource": "*",
            }
        )
    if config.execution_history_enabled:
        # 실행 이력 읽기(저널 로그그룹) — 해당 로그그룹으로만 한정한다
        statements.append(
            {
                "Sid": "ExecutionJournalRead",
                "Effect": "Allow",
                "Action": ["logs:FilterLogEvents"],
                "Resource": "arn:aws:logs:" + config.execution_region + ":" + config["account_id"]
                            + ":log-group:" + config.journal_log_group + ":*",
            }
        )
        table_arn = ("arn:aws:dynamodb:" + config.execution_region + ":" + config["account_id"]
                     + ":table/" + config.approval_table)
        statements.append(
            {
                "Sid": "ApprovalQueueRead",
                "Effect": "Allow",
                "Action": ["dynamodb:GetItem", "dynamodb:Scan"],
                "Resource": table_arn,
            }
        )
        # 승인/반려 기록은 이 테이블에만 쓴다(사람 승인 전용 경로). DB 변경 권한이 아니다.
        statements.append(
            {
                "Sid": "ApprovalDecisionWriteOnApprovalTableOnly",
                "Effect": "Allow",
                "Action": ["dynamodb:UpdateItem"],
                "Resource": table_arn,
            }
        )
        # AI 스택의 승인 테이블(<EnvName>-approvals)은 고객 관리형 KMS 키로 암호화된다(ai-agent/executor/template.yaml).
        # 키 ID 는 그 스택이 정하므로, DynamoDB 를 거친 이 테이블의 사용(암호화 컨텍스트의 테이블 이름)으로만 좁힌다.
        # 기본 키(AWS 소유/관리형)로 암호화된 테이블에는 쓰이지 않는다.
        statements.append(
            {
                "Sid": "ApprovalTableKeyThroughDynamoDbOnly",
                "Effect": "Allow",
                "Action": ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey"],
                "Resource": "arn:aws:kms:" + config.execution_region + ":" + config["account_id"] + ":key/*",
                "Condition": {
                    "StringEquals": {
                        "kms:ViaService": "dynamodb." + config.execution_region + ".amazonaws.com",
                        "kms:EncryptionContext:aws:dynamodb:tableName": config.approval_table,
                    }
                },
            }
        )
    statements.append({"Sid": "WhoAmI", "Effect": "Allow", "Action": "sts:GetCallerIdentity", "Resource": "*"})
    return {"Version": "2012-10-17", "Statement": statements}


def ensure_role(runner, config, oidc_provider_host, create=False, model_access=None):
    # 권한은 첫 AWS 호출 전에 모두 계산한다 — 실패 시 '정책 없는 역할' 을 남기지 않는다
    policy_document = json.dumps(permission_policy(config, model_access)) if create else None
    """역할 존재 확인(기본) 또는 생성·정책 갱신(create=True)."""
    role_name = config["role_arn"].split("/")[-1]
    described = runner.run(["aws", "iam", "get-role", "--role-name", role_name, "--output", "json"], check=False)
    exists = described.code == 0
    if exists:
        role = json.loads(described.out)["Role"]
        tags = {item["Key"]: item["Value"] for item in role.get("Tags") or []}
        expected = config.ownership_tags
        conflict = {key: tags[key] for key in expected if key in tags and tags[key] != expected[key]}
        if conflict:
            raise DeployError(
                "role_not_ours",
                "역할 " + role_name + " 은 다른 환경 소유로 태깅돼 있습니다: " + json.dumps(conflict, ensure_ascii=False),
                "남의 역할을 수정하지 않습니다. 전용 역할 이름을 role_arn 에 지정하세요.",
            )
        if create:
            runner.run(
                ["aws", "iam", "put-role-policy", "--role-name", role_name, "--policy-name", POLICY_NAME,
                 "--policy-document", policy_document]
            )
        return role["Arn"], False
    if "NoSuchEntity" not in described.err:
        raise DeployError("iam_get_role_failed", "IAM 역할 조회에 실패했습니다: " + role_name, (described.err.strip() or "")[:600])
    if not create:
        raise DeployError(
            "role_missing",
            "IRSA 역할이 없습니다: " + role_name,
            "이 도구가 만들려면 --create-iam(MANAGEMENT_CREATE_IAM=true)을 지정하세요(신뢰정책은 해당 네임스페이스/서비스어카운트 sub 로 한정됩니다).\n"
            "직접 만들려면 같은 조건(해당 네임스페이스/서비스어카운트 sub 로 한정한 신뢰정책 + 최소권한 정책)을 "
            "관리자가 검증해 준비하세요. 이 설치기는 정책 파일 예시를 제공하지 않으며, 이미 존재하는 역할의 "
            "정책 내용도 확인하지 않습니다.",
        )
    tags = []
    for key, value in config.ownership_tags.items():
        tags.append("Key=" + key + ",Value=" + value)
    created = runner.run(
        ["aws", "iam", "create-role", "--role-name", role_name,
         "--assume-role-policy-document", json.dumps(trust_policy(config["account_id"], oidc_provider_host, config["namespace"], config["service_account"])),
         "--description", ROLE_DESCRIPTION, "--max-session-duration", "3600",
         "--tags"] + tags + ["--output", "json"]
    )
    runner.run(
        ["aws", "iam", "put-role-policy", "--role-name", role_name, "--policy-name", POLICY_NAME,
         "--policy-document", policy_document]
    )
    arn = json.loads(created.out)["Role"]["Arn"]
    if arn != config["role_arn"]:
        raise DeployError(
            "role_arn_mismatch",
            "생성된 역할 ARN(" + arn + ")이 설정 role_arn 과 다릅니다.",
            "설정의 role_arn 을 생성된 ARN 과 일치시키세요(경로 접두사 등).",
        )
    return arn, True


def storage_class_manifest(config, provisioner="ebs.csi.aws.com"):
    return {
        "apiVersion": "storage.k8s.io/v1",
        "kind": "StorageClass",
        "metadata": {
            "name": config["storage_class"],
            "labels": {
                "app.kubernetes.io/part-of": "db-monitoring",
                **config.ownership_tags,
            },
        },
        "provisioner": provisioner,
        "parameters": {"type": "gp3", "encrypted": "true"},
        "reclaimPolicy": "Retain",
        "allowVolumeExpansion": True,
        "volumeBindingMode": "WaitForFirstConsumer",
    }
