// AI 콘솔의 인증·테마·탐색을 공유하고 각 모듈의 기존 화면을 직접 렌더링한다.
import { Component, useCallback, useEffect, useRef, useState } from "react";
import AppLayout from "@cloudscape-design/components/app-layout";
import SideNavigation from "@cloudscape-design/components/side-navigation";
import TopNavigation from "@cloudscape-design/components/top-navigation";
import Flashbar from "@cloudscape-design/components/flashbar";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Spinner from "@cloudscape-design/components/spinner";
import { api, stream } from "./api.js";
import { currentTheme, setTheme } from "./theme.js";
import awsLogoDark from "./assets/aws-logo-dark.png";
import awsLogoLight from "./assets/aws-logo-light.png";
import { canNavigate, moduleCapability, navigate, resolveRoute, watchHash } from "./shell-model.js";
import { addNotification, discardTransientNotices, notificationId, visibleNotifications } from "./notification-model.js";
import UnifiedInstaller from "@installer-ui/UnifiedInstaller.jsx";
import { configureTransport as configureInstaller } from "@installer-ui/api.js";
import { addonMenu } from "@installer-ui/install-state.js";
import UnifiedCentral, { CENTRAL_NAV_ITEMS } from "@central-ui/UnifiedCentral.jsx";
import { configureTransport as configureCentral } from "@central-ui/api.js";
import NewInvestigation from "./pages/NewInvestigation.jsx";
import Fleet from "./pages/Fleet.jsx";
import Incident from "./pages/Incident.jsx";
import TargetHealth from "./pages/TargetHealth.jsx";
import Investigations from "./pages/Investigations.jsx";
import AppSignals from "./pages/AppSignals.jsx";
import Workspace, { ModuleUnavailable } from "./pages/Workspace.jsx";
import AiDeploy from "./pages/AiDeploy.jsx";
import { t, languageMenu } from "./i18n.js";

configureInstaller({ api, prefix: "/api/installer" });
configureCentral({ api, stream, prefix: "/api/central" });

const INSTALLER_NAV_ITEMS = [
  { type: "link", text: t("설치 개요"), href: "#/installer/overview" },
  { type: "link", text: t("설치 현황 · 애드온 상태"), href: "#/installer/installations" },
  { type: "link", text: t("기본 배포 마법사"), href: "#/installer/wizard" },
  { type: "link", text: t("모니터링 계정 만들기"), href: "#/installer/accounts" },
  // 애드온마다 한 페이지: 하위 메뉴로 바로 간다. 통합 콘솔에는 예전 방식의 'AI 에이전트' 애드온을 넣지 않는다.
  // link-group 은 하위 항목이 늘 보인다. 펼침 그룹(expandable)은 다른 화면으로 가면 스스로 접혀 하위 메뉴가 사라졌다 (2026-12-12 실제 콘솔)
  { type: "link-group", text: t("애드온 설치"), href: "#/installer/addons",
    items: addonMenu(true).map((a) => ({ type: "link", text: a.name, href: `#/installer/addons/${a.id}` })) },
  { type: "link", text: t("앱 등록 (Application Signals)"), href: "#/installer/apps" },
  { type: "link", text: t("배포 작업 기록"), href: "#/installer/jobs" },
  { type: "link", text: t("리소스 정리"), href: "#/installer/cleanup" },
];

class ModuleBoundary extends Component {
  state = { error: null };
  static getDerivedStateFromError(error) { return { error }; }
  render() {
    if (this.state.error) return <Alert type="error" header={t("화면을 표시하지 못했습니다")}
      action={<Button onClick={() => this.setState({ error: null })}>{t("다시 시도")}</Button>}>
      {this.state.error.message || t("다시 시도하거나 다른 작업으로 이동하세요.")}
    </Alert>;
    return this.props.children;
  }
}

function useHash() {
  const [hash, setHash] = useState(location.hash || "#/home");
  useEffect(() => watchHash(setHash), []);
  return hash;
}

export default function App() {
  const hash = useHash();
  const route = resolveRoute(hash);
  const [config, setConfig] = useState(null);
  const [theme, setThemeState] = useState(currentTheme());
  const [flash, setFlash] = useState([]);
  const [navOpen, setNavOpen] = useState(true);
  const [configBusy, setConfigBusy] = useState(false);
  const noticeTimers = useRef(new Map());
  const noticeSequence = useRef(0);

  const clearNotify = useCallback((id) => {
    clearTimeout(noticeTimers.current.get(id));
    noticeTimers.current.delete(id);
    setFlash((items) => items.filter((item) => item.id !== id));
  }, []);

  const publishNotice = useCallback((type, content, { key, module = null, route: sourceRoute = null } = {}) => {
    const id = notificationId(module, key || `notice-${++noticeSequence.current}`);
    clearTimeout(noticeTimers.current.get(id));
    setFlash((items) => addNotification(items, {
      id, type, content, module, route: key ? null : sourceRoute, keyed: !!key,
      dismissible: true, onDismiss: () => clearNotify(id),
    }));
    if (!key && type !== "error") noticeTimers.current.set(id, setTimeout(() => clearNotify(id), 6000));
    return id;
  }, [clearNotify]);

  // Capture the origin in the callback passed to the mounted page. Reading the
  // current route when a promise rejects would assign an old AI error to a
  // newly opened installer page.
  const notify = useCallback((type, content, options = {}) =>
    publishNotice(type, content, { ...options, module: route.module, route: route.hash }),
  [publishNotice, route.module, route.hash]);
  const clearModuleNotify = useCallback((id) =>
    clearNotify(notificationId(route.module, id)), [clearNotify, route.module]);

  const reload = useCallback(async () => {
    setConfigBusy(true);
    try { setConfig(await api("/api/config")); clearNotify(notificationId(null, "workspace-connection")); }
    catch (error) { publishNotice("error", t("콘솔 연결 확인 실패: {0}", [error.message]), { key: "workspace-connection" }); }
    finally { setConfigBusy(false); }
  }, [clearNotify, publishNotice]);

  useEffect(() => { reload(); }, [reload]);
  useEffect(() => {
    setFlash((items) => discardTransientNotices(items, route.module, route.hash));
  }, [route.module, route.hash]);
  useEffect(() => () => { for (const timer of noticeTimers.current.values()) clearTimeout(timer); }, []);

  const capability = moduleCapability(config, route.module);
  const navItems = [
    { type: "link", text: t("운영 작업 공간"), href: "#/home" },
    { type: "section", text: t("설치 · 배포"), defaultExpanded: true, items: INSTALLER_NAV_ITEMS },
    { type: "section", text: t("AI 장애 대응"), defaultExpanded: true, items: [
      // AI 스택을 먼저 배포해야 아래 화면을 쓸 수 있으므로 맨 위에 둔다
      { type: "link", text: t("AI 스택 배포"), href: "#/ai-deploy" },
      { type: "link", text: t("DB 인스턴스 조사"), href: "#/investigations" },
      { type: "link", text: t("대상 DB"), href: "#/fleet" },
      { type: "link", text: t("애플리케이션 (Application Signals)"), href: "#/appsignals" },
    ] },
    { type: "section", text: t("중앙 관리"), defaultExpanded: true, items: CENTRAL_NAV_ITEMS },
  ];

  let content;
  if (route.module === "home") content = <Workspace config={config} reload={reload} loading={configBusy} />;
  else if (route.module === "unknown") content = <Alert type="warning" header={t("존재하지 않는 화면입니다")}
    action={<Button onClick={() => navigate("#/home")}>{t("운영 작업 공간")}</Button>}>{t("왼쪽 메뉴에서 사용할 기능을 선택하세요.")}</Alert>;
  // AI 스택 배포는 AI 스택이 없을 때 쓰는 화면이라 연결 상태 분기보다 앞에 둔다
  else if (config && route.page === "ai-deploy") content = <AiDeploy route={route} config={config} notify={notify} reloadConfig={reload} />;
  else if (!config) content = <Box padding="l"><Spinner /> {t("콘솔 연결을 확인하고 있습니다.")}
    {!configBusy && <Button onClick={reload}>{t("다시 확인")}</Button>}</Box>;
  // 애플리케이션 화면의 조회 탭은 AI 스택이 없어도 동작한다 (조사 시작만 막힌다)
  else if (!capability.ready && route.page !== "appsignals") content = <ModuleUnavailable moduleId={route.module} capability={capability} reload={reload} loading={configBusy} />;
  else if (route.module === "installer") content = <UnifiedInstaller route={route.hash} notify={notify} clearNotify={clearModuleNotify} session={config} />;
  else if (route.module === "central") content = <UnifiedCentral route={route.hash} notify={notify} clearNotify={clearModuleNotify} session={config} config={config} />;
  else if (route.page === "incident") content = <Incident key={route.id} id={route.id} notify={notify} />;
  else if (route.page === "health") content = <TargetHealth key={route.id} targetId={route.id} openStartForm={route.hash.endsWith("?start=1")} notify={notify} />;
  else if (route.page === "fleet") content = <Fleet notify={notify} />;
  else if (route.page === "new") content = <NewInvestigation notify={notify} />;
  else if (route.page === "appsignals") content = <AppSignals route={route} notify={notify}
    agentReady={capability.ready} agentError={capability.error || ""} deploymentPending={capability.deploymentPending === true} />;
  else content = <Investigations />;

  return (
    <>
      <div id="dbops-top">
        <TopNavigation
          identity={{ href: "#/home", title: t("AI DBOps 통합 콘솔"), logo: { src: theme === "dark" ? awsLogoDark : awsLogoLight, alt: "AWS" }, onFollow: (e) => { e.preventDefault(); navigate("#/home"); } }}
          utilities={[
            { type: "button", text: "KST · UTC+9", title: t("콘솔 표시 시간: 한국 표준시 (Asia/Seoul)"), onClick: () => {} },
            // 웹 콘솔: 로그인 사용자와 로그아웃 (계정 ID 는 화면에 보내지 않음). 로컬: 계정 · 리전
            ...(config?.mode === "web" ? [{
              type: "menu-dropdown", iconName: "user-profile", text: config.user,
              description: config.can_approve ? t("승인 가능") : t("조회·조사만 (승인 권한 없음)"),
              items: [{ id: "logout", text: t("로그아웃"), href: "/auth/logout" }],
              onItemFollow: (e) => { e.preventDefault(); if (canNavigate()) location.assign("/auth/logout"); },
            }] : config ? [{ type: "button", text: `${config.account || t("로컬 세션")} · ${config.region || t("리전 미설정")}`, iconName: "user-profile",
              title: config.caller || t("AWS 실행 주체는 각 서비스의 연결 상태에서 확인합니다"), disableUtilityCollapse: false, onClick: () => {} }] : []),
            languageMenu(),
            {
              type: "button", iconName: theme === "dark" ? "view-full" : "view-horizontal",
              text: theme === "dark" ? t("다크") : t("라이트"), title: t("테마 전환"),
              onClick: () => { const next = theme === "dark" ? "light" : "dark"; setTheme(next); setThemeState(next); },
            },
          ]}
          i18nStrings={{ overflowMenuTriggerText: t("더보기"), overflowMenuTitleText: t("전체") }}
        />
      </div>
      <AppLayout
        headerSelector="#dbops-top"
        navigationOpen={navOpen}
        onNavigationChange={(e) => setNavOpen(e.detail.open)}
        navigation={
          <SideNavigation
            header={{ text: t("운영 콘솔"), href: "#/home" }}
            activeHref={route.activeHref}
            items={navItems}
            onFollow={(e) => { if (!e.detail.external) { e.preventDefault(); navigate(e.detail.href); } }}
          />
        }
        toolsHide
        notifications={<Flashbar items={visibleNotifications(flash, route.module, route.hash)} stackItems />}
        contentType={route.module === "agent" && route.page === "fleet" ? "cards" : route.page === "investigations" ? "table" : "default"}
        maxContentWidth={1600}
        content={<ModuleBoundary key={route.hash}><div data-console-module={route.module}>{content}</div></ModuleBoundary>}
        ariaLabels={{ navigation: t("내비게이션"), navigationClose: t("내비게이션 닫기"), navigationToggle: t("내비게이션 열기"), notifications: t("알림") }}
      />
    </>
  );
}
