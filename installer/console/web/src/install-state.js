import { t } from "./i18n.js";
// 설치 화면이 함께 쓰는 판단. 화면 없이 시험할 수 있게 여기에 둔다 (tests/install-state.test.js).

// 이 설정의 기본 설치가 이미 끝나 있는가. 참이면 마법사 5단계의 버튼은 '배포'가 아니라 '변경 적용'이고,
// 애드온 화면의 '저장된 설정 적용'과 같은 작업을 실행한다. session 은 /api/overview 응답(서버가 적용 기록과 EKS 상태로 판단),
// draft 는 지금 마법사에 열려 있는 설정. 프로젝트나 클러스터 이름을 바꿨다면 새 설치이므로 '배포'로 돌아간다.
export const baseInstalled = (session, draft) => !!session?.base_installed
  && !!draft?.project_name && session.project === draft.project_name
  && !!draft?.eks?.cluster_name && session.eks?.name === draft.eks.cluster_name;

// 통합 콘솔에서는 예전 방식의 'AI 에이전트' 애드온을 숨긴다: AI 장애 대응은 'AI 스택 배포'가 맡고, 그 Runtime 은 이 애드온에 연결할 수 없다.
// 이 콘솔로 이미 설치해 둔 경우에만(제거할 수 있게) 보인다. 애드온 목록·메뉴와 설치 현황의 애드온 표가 같은 기준을 쓴다.
export const hiddenInUnified = (unified, id, installed) => !!unified && id === "ai-agent" && installed !== true;

// 애드온은 한 화면에 카드로 늘어놓지 않고 애드온마다 한 페이지(#/addons/<id>)를 쓴다. 왼쪽 메뉴의 '애드온 설치' 아래 하위 항목도
// 이 목록으로 만든다. id·이름·순서는 서버의 lib/addons.py CATALOG 와 같아야 한다 (tests/test_addon_pages.py 가 비교한다).
export const ADDON_PAGES = [
  { id: "custom-metrics", name: t("커스텀 메트릭 등급") },
  { id: "central-sync", name: t("중앙 동기화") },
  { id: "network", name: t("네트워크 연결") },
  { id: "auto-discovery", name: t("자동 디스커버리") },
  { id: "daily-reporting", name: t("일일 변경 보고 수집기") },
  { id: "multi-account", name: t("멀티 어카운트") },
  { id: "ai-agent", name: t("AI 에이전트") },
  { id: "app-signals", name: t("Application Signals (앱 계측)") },
];
// 메뉴에 넣을 애드온. 통합 콘솔의 메뉴에는 'AI 에이전트'를 넣지 않는다 (설치돼 있으면 애드온 목록에서 그 페이지로 갈 수 있다).
export const addonMenu = (unified) => ADDON_PAGES.filter((a) => !(unified && a.id === "ai-agent"));
// 애드온 페이지 주소. 다른 EKS 를 보고 있으면 그 선택을 유지한다. id 가 없으면 애드온 목록.
export const addonPath = (id, cluster) => `/addons${id ? `/${id}` : ""}${cluster ? `?cluster=${encodeURIComponent(cluster)}` : ""}`;
// 작업 화면의 '애드온으로 돌아가기'가 갈 곳: 그 작업을 시작한 애드온의 페이지. 애드온 페이지가 없는 작업(마법사의 변경 적용, 앱 등록)은 목록.
export const addonOfJob = (meta) => ADDON_PAGES.some((a) => a.id === meta?.addon) ? meta.addon : "";

// 자동 디스커버리가 자격증명 비밀이 없어 건너뛴 DB 목록을 화면에 어떻게 보여 줄지. ownAccount 는 이 콘솔이 있는 계정 ID.
// 다른 계정(멀티 어카운트의 대상 계정)의 DB는 이름 뒤에 계정 번호를 붙이고, 안내도 달라진다: '모니터링 계정 만들기'는 이 계정의 DB만 다루므로
// 다른 계정의 DB는 그 계정의 Secrets Manager 에 비밀을 직접 만들어야 한다. 계정을 모르는 항목(빈 값)은 이 계정의 DB로 본다.
export const waitingDatabases = (databases, ownAccount) => {
  const list = (databases || []).map((d) => ({ ...d, other: !!d.account && !!ownAccount && d.account !== ownAccount }));
  const own = list.some((d) => !d.other), other = list.some((d) => d.other);
  const how = (own ? (other ? t("이 계정의 DB는 '모니터링 계정 만들기'에서 계정을 만드세요. ") : t("수집하려면 '모니터링 계정 만들기'에서 그 DB의 계정을 만드세요. ")) : "")
    + (other ? t("다른 계정의 DB는 그 계정의 Secrets Manager에 /db-monitoring/<DB 식별자>/credentials 비밀(JSON: username, password)을 직접 만드세요('모니터링 계정 만들기'는 이 계정의 DB만 다룹니다). ") : "");
  return { labels: list.map((d) => (d.other ? t("{0} (계정 {1})", [d.identifier, d.account]) : d.identifier)), own, other, how };
};
