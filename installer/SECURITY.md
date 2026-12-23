# Security Notes / 보안 정책 및 크리덴셜 처리 안내 (Security Notes)

This repository is **AWS Sample Code**, intended for demo/workshop purposes.
Sensitive information is handled according to the principles below.

이 저장소는 **AWS 샘플 코드(Sample Code)** 로, 데모/워크샵 목적입니다.
아래 원칙에 따라 민감 정보를 처리합니다.

## 1. No Hardcoded Credentials / 하드코딩된 크리덴셜 없음

- **This repository does NOT contain any real AWS credentials, passwords, or API keys.**
- This repository does not include a script that provisions sample databases or sets a DB
  master password. The installer (`deploy.sh`) monitors existing databases and takes their
  credentials by reference (`password_secret_arn` in `config.example.yaml`).

- **이 저장소에는 실제 AWS 크리덴셜, 비밀번호, API 키가 포함되어 있지 않습니다.**
- 이 저장소에는 샘플 DB를 만들거나 DB 마스터 비밀번호를 정하는 스크립트가 없습니다.
  설치기(`deploy.sh`)는 기존 DB를 모니터링하며 자격증명을 참조(`config.example.yaml`의
  `password_secret_arn`)로 받습니다.

## 2. Placeholder Value Conventions / 예시(Placeholder) 값 규칙

The following values are all **examples/placeholders** and do not point to real resources:

다음 값들은 모두 **예시/플레이스홀더**이며 실제 리소스를 가리키지 않습니다:

| Type / 유형 | Example Value / 예시 값 | Description / 설명 |
|------|---------|------|
| AWS Account ID / AWS 계정 ID | `123456789012`, `111111111111`~`555555555555` | For documentation/config examples / 문서·설정 예시용 |
| DB Endpoint / DB 엔드포인트 | `*.xxxxx.<region>.rds.amazonaws.com`, `cluster-xxx.*` | Replace with your real values / 사용자가 실제 값으로 교체 |
| Private IP / Private IP | `10.0.x.x`, `192.168.x.x`, `10.1.x.x` | RFC1918 example CIDRs / RFC1918 예시 CIDR |
| Password Example / 비밀번호 예시 | `secret123`, `<password>` | Usage examples in docs / 문서 내 사용법 예시 |

> ⚠️ The values above **must be replaced** with the values from your own environment during real deployment.
> ⚠️ 위 값들은 실제 배포 시 사용자 환경의 값으로 **반드시 교체**해야 합니다.

## 3. AWS Public Managed Resources / AWS 공개 관리형 리소스

- This repository (PRODUCTION) references AWS public managed resources only through
  standard managed policies and public ECR images; it contains no personal/organizational
  account IDs. (The S3 long-term archive feature and its public AWS SDK for pandas Layer
  are provided in the WORKSHOP repository.)

- 이 저장소(PRODUCTION)는 표준 관리형 정책과 public ECR 이미지 등 AWS 공개 관리형 리소스만
  참조하며 개인/조직 계정 ID를 포함하지 않습니다. (S3 장기 아카이브 기능과 그 AWS SDK for pandas
  공개 Layer는 WORKSHOP 저장소에서 제공됩니다.)
  참고: https://aws-sdk-pandas.readthedocs.io/en/stable/layers.html

## 4. Credential Management Recommendations / 크리덴셜 관리 권장 사항

- Store DB credentials with **AWS Secrets Manager** (reflected in the templates)
- Grant Pod permissions via **IRSA (IAM Roles for Service Accounts)**
- Reference Kubernetes Secrets via `secretKeyRef` (do not inject plaintext into env)
- In production, using `GenerateSecretString` of `AWS::SecretsManager::Secret` is recommended

- **AWS Secrets Manager** 로 DB 크리덴셜 저장 (템플릿에 반영됨)
- **IRSA (IAM Roles for Service Accounts)** 로 Pod 권한 부여
- Kubernetes Secret은 `secretKeyRef` 로 참조 (env 평문 주입 금지)
- 프로덕션에서는 `AWS::SecretsManager::Secret`의 `GenerateSecretString` 사용 권장

## 5. Vulnerability Reporting / 취약점 신고

If you find a security issue, please report it privately instead of opening a GitHub Issue.
(This follows the AWS Sample Code standard procedure.)

보안 이슈를 발견하면 GitHub Issue 대신 비공개로 신고해 주세요.
(AWS 샘플 코드 표준 절차를 따릅니다.)
