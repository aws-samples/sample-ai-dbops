# 커스텀 메트릭 · Grafana · AI DBOps 액션 확장 워크플로 (A6 / A9)

**소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 아래 내용은 코드 정적 대조이며 DB·Exporter 실행, 배포, 부하·비용 측정 완료를 뜻하지 않는다.

신규 세션 원문·SQL/XML·XEL은 상시수집 라벨로 추가하지 않는다. [최종 적용 경계](COLLECTOR_SYNC_NOTES_ko.md)의 수동 진단 파일을 사용한다. MySQL nonaws 생성, PG optional 파일 추가, Oracle ASH 파일 제공만으로 기본 배포에 연결되지는 않는다. PG는 단일 병합본의 버전/확장 조건, Oracle은 community/official 형식을 먼저 확인한다.

사용자가 커스텀 수집 항목을 **추가하거나 삭제**할 때, 그에 따라 (1) 수집,
(2) Grafana 차트, (3) AI DBOps 진단·조치 액션이 함께 확장/축소되도록 하는 표준 절차.

## 전체 그림
```
[1] 커스텀 쿼리 추가/삭제        custom-metrics/{engine}/{tier}.yaml  (엔진별 원본, Oracle 공식 경로는 oracle/official)
        │  엔진별 변환/병합 검증 → central-sync.sh publish <engine>
        ▼
[2] 실제 입력 중앙본 갱신       mysql-collectors / PG grade 병합본 / mssql-collectors / oracle-custom-metrics / redis-custom-lua
        │  custom-metrics-propagate CronJob (A5), 등록된 대상에 배치 전파
        ▼
[3] Exporter가 신규 메트릭 노출   /metrics 에 새 시계열 등장
        │
        ├─▶ [4] Grafana 패널 추가/삭제 (A6)  grafana/dashboards/*.json 편집 → deploy_grafana_dashboards() 자동 재임포트
        └─▶ [5] AI DBOps 액션 확장 (A9)      metric-action-catalog.yaml 에 signal 추가 + action_policy.yaml 에 신규 액션 등록
```

## [1] 쿼리 추가/삭제 (관측)
```bash
# 예: MySQL standard tier에 신규 커스텀 쿼리 추가
vi custom-metrics/mysql/standard.yaml     # 쿼리 블록 추가 또는 삭제
python scripts/convert-mysql-collectors.py
./scripts/central-sync.sh publish mysql
# → 실제 collector ConfigMap 갱신, 이후 등록된 대상에 A5 CronJob 배치 전파
```
- 삭제도 동일한 변환·게시 경로를 거친다. Prometheus stale 처리와 과거 저장 데이터는 별개이며, 패널/액션 삭제는 아래 단계에서 명시적으로 수행한다.

## [4] Grafana 차트 추가/삭제 (A6)
신규 메트릭용 패널을 대시보드 JSON에 추가하고 재임포트:
```bash
# 1) 대시보드 JSON에 패널 추가 (targets[].expr 에 신규 PromQL)
vi grafana/dashboards/mysql.json
# 2) 자동 재임포트 (deploy.sh의 A2 함수 재사용 — overwrite=true라 갱신됨)
#    전체 재배포 없이 대시보드만:
./scripts/deploy-grafana-dashboards.sh    # (deploy.sh deploy_grafana_dashboards 로직과 동일)
```
- 패널 삭제: JSON에서 panel 제거 후 재임포트(overwrite=true)로 반영.
- **원칙**: 대시보드는 JSON을 SSOT로 관리(코드화). Grafana UI에서 직접 수정하지 말 것(다음 배포 시 덮어써짐).

## [5] AI DBOps 신규 액션 확장 (A9)
신규 지표로 새로운 진단·조치가 필요하면:
```yaml
# (a) metric-action-catalog.yaml 에 signal 추가
mysql:
  signals:
    - id: my_new_signal
      metric: "mysql_custom_my_new_metric"
      source: custom
      tier: standard
      condition: "my_new_metric > 임계"
      diagnosis: "무엇이 문제인지"
      candidate_actions: [MY_NEW_ACTION, EXPLAIN]
      grafana_panel: "MySQL / My New Signal"

# (b) action_policy.yaml(SSOT) 에 신규 액션의 실행 정책 등록
mysql:
  auto:      [ ... ]
  approval:  [ ..., MY_NEW_ACTION ]   # 위험도에 맞는 분류에 추가
  blocked:   [ ... ]
```
- (c) 필요 시 harness의 엔진별 tool(진단/조치)에 실제 실행 로직 추가.
- policy_engine은 action_policy.yaml만 읽으므로 (b)가 실제 판정을 좌우.
- grade_policy(A4)와 결합: 신규 액션도 서버 등급별 auto/approval 차등 자동 적용.

## 원칙 요약
- **편집점 최소화**: 관측=tier yaml, 시각화=dashboard json, 정책=action_policy.yaml — 각 SSOT 한 곳만.
- **자동 전파**: 관측은 A5 CronJob, 시각화는 overwrite 재임포트로 100대에도 일괄 반영.
- **삭제 대칭성**: 추가와 동일 경로로 제거하면 수집·차트·액션에서 함께 사라짐.
