// 실행 중인 운영 반영을 얼마나 자주, 얼마나 오래 다시 읽을지 정한다.
//
// 운영 반영(POST /api/changes/<id>/deploy)은 엔진마다 ConfigMap 을 게시하고 다시 읽어 확인하므로 1~2분 걸린다. 통합 콘솔은
// CloudFront 와 API Gateway 를 지나는데 둘 다 응답을 약 30초까지만 기다린다. 그래서 호스트의 작업은 끝까지 성공하는데 브라우저에는
// "HTTP 504" 가 빨간 오류로 보였다 (2026-12-01 실측: 엔진 3개, 101초). 응답이 끊긴 것은 실패가 아니므로 변경 기록을 다시 읽어 판단한다.
//
// - 버튼으로 보낸 요청의 응답이 끊긴 경우: changeAction.js 의 performChangeAction 이 변경 기록을 다시 읽어 판단한다.
// - 화면을 열었을 때 이미 실행 중(live_status 가 deploying)인 경우: ChangeReview.jsx 의 follow() 가 아래 간격으로 끝날 때까지 다시 읽는다.
export const FOLLOW_INTERVAL_MS = 5000;
export const FOLLOW_LIMIT = 120;   // 10분
