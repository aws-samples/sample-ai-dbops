# IAM 정책 주의사항 (OPS-4)

`iam_policy.json` 에는 `"Resource": "*"` 가 2곳 있습니다 (CloudWatch GetMetricData, RDS Describe 계열).

- **이유**: CloudWatch/RDS Describe 계열 API 는 리소스 레벨 제약을 완전히 지원하지 않아
  워크샵 편의상 `*` 로 두었습니다.
- **프로덕션 권장**: 최소 권한 원칙에 따라 다음을 적용하세요.
  - CloudWatch: `cloudwatch:namespace` 조건 키로 `AWS/RDS`, `AWS/ElastiCache` 등으로 제한
  - RDS Describe: 태그 기반 조건(`aws:ResourceTag/monitoring`) 또는 특정 리전/계정으로 제한
- 이 문서는 워크샵 참가자에게 `*` 사용이 의도적임과 프로덕션 강화 방법을 안내합니다.
