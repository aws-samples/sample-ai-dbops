# Scenario: DynamoDB Throttling (Hot Partition)

## 증상
- CloudWatch ReadThrottleEvents / WriteThrottleEvents > 0
- SuccessfulRequestLatency 급증
- 애플리케이션에서 ProvisionedThroughputExceededException 발생

## Tier 1 분석 (CloudWatch Only)
```
CloudWatch:
  ReadThrottleEvents: 500/5min
  WriteThrottleEvents: 200/5min
  ConsumedReadCapacityUnits: Provisioned의 45% (전체는 여유 있음)
  ConsumedWriteCapacityUnits: Provisioned의 30%
  SuccessfulRequestLatency: 25ms (평소 5ms)

종합 판단:
  ⚠️ 전체 Consumed는 Provisioned의 50% 미만인데 Throttle 발생
  → Hot Partition 의심 (특정 파티션 키에 트래픽 집중)
  → Contributor Insights 활성화하여 hot key 확인 필요
```

## 조치 방향
### 즉시 진단 (읽기 전용) — Contributor Insights 활성화는 승인 필요
```
DynamoDB API: UpdateContributorInsights(ContributorInsightsAction=ENABLE)
→ 가장 많이 접근되는 파티션 키 식별
(주의: action_policy.yaml에 dynamodb 엔진 섹션이 없어 설정변경은 fail-closed로 차단됨.
 Contributor Insights 활성화는 추가 비용을 유발하므로 승인 필요. 읽기 전용 조회는 describe_contributor_insights.)
```

### 단기 (승인 필요)
- On-Demand 모드 전환 (burst 흡수)
- Provisioned + Auto Scaling target utilization 낮춤 (70%→50%)

### 장기 (리포트로 권고)
- 파티션 키 설계 변경 (write sharding: pk#suffix)
- GSI 추가하여 트래픽 분산
- DAX 캐시 레이어 추가 (읽기 hot key)

## DynamoDB 진단 패턴 참고
| 증상 | 원인 | 확인 방법 |
|------|------|-----------|
| Throttle + Consumed < Provisioned | Hot Partition | Contributor Insights |
| Throttle + Consumed ≈ Provisioned | Capacity 부족 | Auto Scaling 확인 |
| Latency 급증 + ReturnedItemCount 높음 | 대량 Scan | Query로 전환, GSI 검토 |
| GSI만 Throttle | GSI WCU 부족 | GSI별 메트릭 확인 |
| SystemErrors > 0 | AWS 측 이슈 | Service Health Dashboard |

## DynamoDB 특이사항
- DB 직접 접속 개념 없음 → CloudWatch가 유일한 진단 소스
- Contributor Insights 활성화 시 추가 비용 발생
- On-Demand vs Provisioned: 과금 모델에 따라 throttle 특성 다름
