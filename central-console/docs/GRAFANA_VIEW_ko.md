# 중앙 콘솔 Grafana 차트 진입 화면 (격리 패치)

기존 `central-console/web/index.html`, `web/app.js`의 Production 복사본에 별도 `Grafana 차트 보기` 화면을 추가했습니다. 양 edition의 app.js는 복사 시점에 동일했습니다. 중앙 콘솔 설정의 `grafana_url`과 `grafana_dashboards`를 사용하여 등록된 대시보드·DB 대상·조회 기간을 선택하고, 기존 인증된 `/api/dashboard-link`를 통해 서버 검증을 거친 HTTPS 주소를 **사용자가 새 탭으로 열게** 합니다. 자동 외부 요청, 임베드, SNS/AWS 쓰기, Grafana API 호출은 없습니다.

**실제 범위:** Grafana의 차트를 *중앙 콘솔 안에서 직접 렌더링하지 않습니다*. 기존 서버의 `Content-Security-Policy`는 `default-src 'none'`(frame-src 별도 허용 없음)으로 외부 프레임 로딩이 차단되며, `frame-ancestors 'none'`은 콘솔 자체의 피임베드를 막습니다. Grafana의 `allow_embedding`/브라우저 쿠키/인증 정책을 안전하게 검증하지 않은 채 프레임 규칙을 완화할 수 없습니다. 별도 Grafana 로그인·대시보드 권한과 실제 데이터 연결도 미검증입니다. 중앙 화면에서 차트 자체가 필요하면 승인된 AMP 시계열 API+차트 구성 또는 Grafana 임베드 보안 설계가 별도 필요합니다. 출처: https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/#allow_embedding

## 통합 전제

- stage/원본 repo 파일을 이 패치가 변경하지 않았습니다. `grafana-view-patch`는 `package-tools/integration-map.json`에서 아직 전체 unresolved이며 빌드 차단 상태입니다.
- 파일별 매핑은 `central-console/web/{index.html,app.js}`를 양 edition의 동일 경로로 예정합니다. Workshop `index.html`에 독립적으로 추가된 `platform-health` 화면은 이 Production 복사본에 **없으므로 덮어쓰기 금지**, 두 HTML을 의미 기반으로 병합해야 합니다. `app.js`도 다른 동시 변경을 기준 해시와 비교 후 병합합니다.
- 기존 서버의 `connections.validate`는 대시보드 HTTPS 링크와 Grafana 도메인을 검증하고 `/api/dashboard-link`가 인덱스·대상·기간을 검증합니다. 새 UI의 호스트·경로 재검증은 서버 권한 판정을 대체하지 않습니다.
- 오프라인 테스트: `python3 -m unittest dbops-ui-ai-20261105/grafana-view-patch/test_grafana_view.py -v`. 실제 Grafana, 브라우저, AMP/API 네트워크 및 양 edition 통합 테스트는 아직 수행하지 않았습니다.
