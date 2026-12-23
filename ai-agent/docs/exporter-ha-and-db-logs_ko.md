# Exporter HA 및 DB 로그 수집: 로컬 구현 안내

## 구현된 경로

- DB exporter 두 Pod가 같은 DB를 독립 수집한다. Pod endpoint를 개별 scrape하고 replica 라벨은 원시 시계열에 보존한다.
- `dbha:` recording rules가 살아 있고 신선한 표본만 골라 `max`로 중복 제거한다. 카운터는 replica별 `rate()`를 먼저 계산한다.
- 양쪽 모두 장애이면 메트릭 값은 빈 벡터/NO_DATA이다. 0을 정상값처럼 만들지 않는다. 별도 가용성 지표는 장애 알림을 위해 0을 사용할 수 있다.
- 차트와 경보는 정규화 계열을 사용한다. AI Trigger에는 `ha_canonical: true`인 대상에 같은 계열을 사용하도록 검사하는 경로가 있다.
- DB 로그는 CloudWatch Logs에 이미 전달된 로그를 읽고 구조화된 증거만 AI 입력에 넣는다. DB 로그 생성 옵션, 파라미터 그룹, 로그 내보내기를 자동으로 활성화하지 않는다.

## 설정과 호환성

Production은 `config.yaml`의 `monitoring.exporter_ha: true`, `default_replicas: 2`를 사용한다. Workshop은 exporter Helm values/배포 스크립트의 2-replica 구성과 PDB를 사용한다. 서로 다른 노드에서 배치 가능한 클러스터 용량이 필요하다. DynamoDB CloudWatch receiver는 DB exporter HA 대상에서 제외한다.

`ai-agent/config/ai-trigger-rules.yaml`의 대상 예시를 참고한다. 기존 사용자의 자유 PromQL 설정은 자동 변환하지 않는다. 대상별 `ha_canonical: true`를 설정하고 query, timestamp_query, context_selector를 모두 `dbha:` 계열로 지정해야 한다. 계정/리전/DB 정체성을 지우는 집계와 명백히 비정규화된 선택자는 거부한다. 검증은 보수적 문법 검사이며 완전한 PromQL 파서는 아니다. Trigger 자체의 활성화 및 대상 설정은 기존 배포 절차를 따른다.

`ai-agent/config/ai-db-logs.yaml`은 기본 `enabled: true`, 구조화 출력만 허용한다. `enabled: false`면 로그 수집 AWS 호출이 없다. 서버별 허용/제외 로그 유형과 명시적 log group/stream을 설정할 수 있다. 현재 파일의 limits/sdk 값이 수집량과 시간을 제한한다. 제외·권한 거부·일부 조회·미지원 상태를 빈 정상 로그와 구별한다. DynamoDB는 엔진 로그가 없으므로 명시적으로 매핑한 CloudTrail만 사용한다.

## AI 모듈과 배포 범위

공통 Trigger 경로의 `trigger/amp.py`와 `trigger/config.py`는 기존 Trigger 이미지에 포함된다. 이 경로는 `tools/prometheus_tools.py`나 query-map 파일을 import하지 않는다.

Production의 `tools/evidence_chain.py`/`baseline_verify.py`는 canonical Prometheus helper를 호출하도록 변경됐다. Workshop의 동명 파일은 기존부터 다른 구현이고 Prometheus 수집 경로가 없으므로 그대로 보존했다. Workshop에는 공통 helper와 엔진별 PromQL 파일을 추가했지만, 기존 Evidence Chain을 Production 방식으로 교체한 것은 아니다.

`tools/prometheus_tools.py`는 저장소 내 `promql/ha_canonical.yaml`과 `prometheus/ha/ha-query-map.json` 상대 위치를 지원한다. map이 없으면 동일 건강·신선도 조건의 query-time 경로를 사용한다. 기존 이미지/Lambda/MCP 배포가 이 tools/PromQL 묶음을 자동으로 패키징·도구 등록한다는 보장은 없다. 별도 Runtime 도구로 사용할 경우 실제 이미지/도구 등록 경로를 확인해야 한다. Trigger HA 수집 경로와 이 보조 도구 경로를 혼동하지 않는다.

## 검증 범위

실제 promtool로 HA 규칙의 정상/단일 장애/양쪽 장애, 소스시각과 평가시각 차이, 카운터 및 교차 job 조건을 검증한다. Python 테스트는 AMP·CloudWatch·Runtime을 대역으로 사용한다. 모의 배포 테스트는 AWS/kubectl을 대역 실행한다.

이 문서는 실제 EKS Pod 종료·재배치, AMP remote_write 지연, 실제 DB 부하, 실제 IAM/로그 그룹 접근 또는 LLM 응답 품질을 검증했다는 뜻이 아니다. 실환경 확인과 배포는 별도 단계다. 2개 exporter는 DB 수집 요청도 증가시키므로 실환경에서 비용/부하를 측정해야 한다.
