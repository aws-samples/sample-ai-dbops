# Scenario: ElastiCache Eviction Spike (Memory Pressure)

## 증상
- CloudWatch Evictions 급증
- DatabaseMemoryUsagePercentage > 90%
- Cache Hit Ratio 저하

## Tier 1 종합 분석
```
CloudWatch:
  Evictions: 5,000/5min (평소 0)
  DatabaseMemoryUsagePercentage: 94%
  CacheHitRatio: 72% (평소 98%)
  EngineCPUUtilization: 45% (정상)

Prometheus (redis_exporter):
  redis_memory_used_bytes / (redis_memory_max_bytes > 0): 0.94  # maxmemory=0(무제한) 노드는 분모 0 → 평가 제외. Valkey도 동일 이름 노출.
  redis_evicted_keys_total: 급증
  redis_expired_keys_total: 정상 (TTL 만료는 아님)
  redis_connected_clients: 정상

종합 판단:
  ✅ Root Cause: 메모리 부족으로 eviction 발생
  → maxmemory-policy 확인 + 키 사이즈/패턴 분석 필요
  → 스케일업 또는 키 TTL 전략 재검토
```

## 조치 방향 (모두 승인 필요)
1. 즉시: 불필요한 키 TTL 단축 또는 삭제
2. 단기: 노드 타입 스케일업 (ModifyCacheCluster API)
3. 장기: 키 설계 개선 (hot key 분산, 압축)

## ElastiCache 진단 패턴 참고
| 증상 | 원인 | 확인 메트릭 |
|------|------|-------------|
| Evictions > 0 | 메모리 부족 | DatabaseMemoryUsagePercentage |
| Hit Ratio 저하 | TTL 짧음 / cold start | CacheHits vs CacheMisses |
| CPU 높음 | Big Key / O(N) 명령 | EngineCPUUtilization + slowlog |
| 지연 급증 | 네트워크 / 대량 키 | CommandLatency + NetworkBytes |
