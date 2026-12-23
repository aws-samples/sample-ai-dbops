# 통합 웹 화면

이 패키지는 기존 AI 콘솔의 Cloudscape 레이아웃·테마·인증을 공유하여 세 기능을 직접 렌더링합니다.

| 화면 | 소스 | 브라우저 경로 | API |
| --- | --- | --- | --- |
| AI 장애 대응 | `src/pages/` | 기존 `#/investigations`, `#/incident/{id}`, `#/fleet`, `#/lab` | 기존 `/api/*` |
| 설치 · 배포 | `installer/console/web/src/UnifiedInstaller.jsx` | `#/installer/*` | `/api/installer/*` |
| 중앙 관리 | `central-console/peer-web/src/UnifiedCentral.jsx` | `#/central/*` | `/api/central/*` |

`#/home`에서 세 기능과 연결 상태를 확인합니다. 통합 로컬 접속 링크의 `#token=…&page=home`은 이 화면을 엽니다. 기존 AI 링크의 `#token=…`와 랩 바로가기도 지원합니다. 웹 모드에서는 기존 Cognito BFF의 HttpOnly 세션을 사용하며, 추가 로그인이나 AWS 자격증명을 브라우저에 전달하지 않습니다.

## 빌드와 검사

저장소 전체를 받은 뒤 이 디렉터리에서 실행합니다. 다른 두 모듈의 UI 소스도 빌드에 필요합니다.

```bash
npm ci
npm test
npm run build
```

`dist/`는 `ai-agent/console/server.py`에서 제공합니다. Vite는 두 모듈의 소스를 별칭으로 참조하고 React와 Cloudscape 의존성을 하나로 합칩니다. 각 모듈의 기존 독립 실행 화면도 유지합니다.

## 연결 규약

`App.jsx`가 각 모듈의 `configureTransport({api, stream, prefix})`를 한 번 설정합니다. 설치 모듈은 `stream`을 사용하지 않습니다.

- 공통 `api(path, options)`는 JSON 문자열 또는 객체 `body`를 받습니다. 추가 헤더를 보존하므로 중앙 관리의 CSRF 토큰도 전달됩니다.
- 오류에는 `message`, `status`, `code`, `retryable`이 있습니다. 설치 화면의 재연결 폴링이 HTTP 503과 네트워크 오류를 구분할 수 있습니다.
- `notify(type, text, {key})`는 같은 키의 알림을 교체하고 `clearNotify(key)`로 지웁니다. 연결 복구 후 오래된 실패 알림이 남지 않도록 합니다.
- 공통 탐색은 이동 전에 취소 가능한 `console-before-navigation` 이벤트를 보냅니다. 중앙 관리의 저장하지 않은 변경 경고를 메뉴 클릭, 브라우저 뒤로/앞으로, 주소의 hash 변경에 적용합니다. 취소하면 URL과 편집 화면을 유지하며, 메뉴에서 이미 확인한 이동은 다시 묻지 않습니다.
- 모듈 화면은 자체 `AppLayout`, 로그인 화면, 테마 설정을 추가하지 않습니다. 중앙 화면의 CSS는 `.unified-central` 안으로 제한합니다.

`/api/config`의 `modules`가 각 서비스의 `enabled`와 선택적 `ready`, `error`, `can_write`, `role`을 제공합니다. `ready: false`인 AI 서비스의 API는 화면 진입 시 호출하지 않으므로 AI 인프라가 없는 계정에서도 연결된 설치 기능을 먼저 사용할 수 있습니다. 예전 `modules` 없는 config는 기존 AI 서비스만 활성화합니다.
