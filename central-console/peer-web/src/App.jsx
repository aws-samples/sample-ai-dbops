// 레이아웃: 상단 내비게이션 + 왼쪽(새 조사, 대상 DB, 조사 히스토리) + 본문. 해시 라우팅
import { useCallback, useEffect, useState } from "react";
import AppLayout from "@cloudscape-design/components/app-layout";
import SideNavigation from "@cloudscape-design/components/side-navigation";
import TopNavigation from "@cloudscape-design/components/top-navigation";
import Flashbar from "@cloudscape-design/components/flashbar";
import { api, setSession } from "./api.js";
import { fmtShortTime, shortTarget, statusOf } from "./format.js";
import { currentTheme, setTheme } from "./theme.js";
import NewInvestigation from "./pages/NewInvestigation.jsx";
import Fleet from "./pages/Fleet.jsx";
import Incident from "./pages/Incident.jsx";
import TargetHealth from "./pages/TargetHealth.jsx";
import Login from "./pages/Login.jsx";
import Settings from "./pages/Settings.jsx";
import Alert from "@cloudscape-design/components/alert";
import Spinner from "@cloudscape-design/components/spinner";
import Box from "@cloudscape-design/components/box";
import { t as tr, languageMenu } from "./i18n.js";
import { tx as trx } from "./i18n-jsx.js";

function useHash() {
  const [hash, setHash] = useState(location.hash || "#/settings/monitoring");
  useEffect(() => {
    const on = () => setHash(location.hash || "#/settings/monitoring");
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return hash;
}

function navigate(href) { const event = new Event("console-before-navigation", {cancelable:true}); if (window.dispatchEvent(event)) location.hash = href; }

const STATUS_MARK = { success: "●", error: "●", warning: "●", pending: "◐", "in-progress": "◐", info: "○", stopped: "○" };

export default function App() {
  const [session, updateSession] = useState(undefined);
  const [error, setError] = useState("");
  useEffect(() => {
    const expired = () => { setSession(null); updateSession(null); };
    window.addEventListener("console-session-expired", expired);
    api("/api/session").then(s => { setSession(s); updateSession(s); }).catch(e => { if(e.status !== 401) setError(e.message); updateSession(null); });
    return () => window.removeEventListener("console-session-expired", expired);
  }, []);
  if (session === undefined) return <Box padding="xxl"><Spinner size="large" /></Box>;
  if (!session) return <>{error && <Alert type="error">{error}</Alert>}<Login onLogin={s => { setError(""); updateSession(s); }} /></>;
  return <ConsoleApp session={session} onLogout={() => { setSession(null); updateSession(null); }} />;
}

function ConsoleApp({ session, onLogout }) {
  const hash = useHash();
  const [config, setConfig] = useState(null);
  const [history, setHistory] = useState([]);
  const [theme, setThemeState] = useState(currentTheme());
  const [flash, setFlash] = useState([]);
  const [navOpen, setNavOpen] = useState(true);

  const notify = useCallback((type, content) => {
    const id = `${Date.now()}`;
    setFlash((f) => [...f.slice(-2), { id, type, content, dismissible: true, onDismiss: () => setFlash((x) => x.filter((m) => m.id !== id)) }]);
    if (type !== "error") setTimeout(() => setFlash((x) => x.filter((m) => m.id !== id)), 6000);
  }, []);

  const loadHistory = useCallback(() => api("/api/incidents").then(setHistory).catch(() => {}), []);
  useEffect(() => {
    api("/api/config").then(setConfig).catch((e) => notify("error", tr("설정 읽기 실패: {0}", [e.message])));
    if (!config?.incidents_enabled || ["source_missing","disabled"].includes(config?.peer_status?.state)) return;
    loadHistory();
    const t = setInterval(loadHistory, 10000);
    return () => clearInterval(t);
  }, [loadHistory, notify, config?.incidents_enabled, config?.peer_status?.state]);

  const route = hash.match(/^#\/incident\/(INC-[0-9TZ]+-[0-9a-f]{8})$/);
  const health = hash.match(/^#\/fleet\/([A-Za-z0-9-]{1,63})$/);
  const settingsRoute = hash.match(/^#\/settings\/(monitoring|scope|schedules|assignments|policies|targets|ai-thresholds|daily-reporting|sns)$/);
  const page = settingsRoute ? "settings" : route ? "incident" : health ? "health" : hash === "#/fleet" ? "fleet" : "new";

  const historyItems = history.map((i) => {
    const st = statusOf(i.status);
    const label = (i.symptom || "").replace(/^\[[^\]]*\]\s*/, "").slice(0, 24) || tr("증상 입력 없음");
    const engine = shortTarget(i.target_id).replace(/-cluster$/, "").replace("postgresql", "PG").replace("mysql", "MySQL")
      .replace("sqlserver", "SQL Server").replace("valkey", "Valkey");
    // 링크 텍스트는 한 줄 문자열만 받는다: "● PG 10.31 08:17 · 배치 이후 쿼리…"
    return {
      type: "link",
      text: `${STATUS_MARK[st.type] || "○"} ${engine} ${fmtShortTime(i.started_at)} · ${label}${label.length >= 24 ? "…" : ""}`,
      href: `#/incident/${i.incident_id}`,
    };
  });

  const navItems = [
    { type: "link", text: tr("새 조사"), href: "#/new" },
    { type: "link", text: tr("대상 DB"), href: "#/fleet" },
    { type: "divider" },
    { type: "section", text: tr("조사 히스토리 ({0})", [history.length]), defaultExpanded: true, items: historyItems },
  ];

  return (
    <>
      <div id="dbops-top">
        <TopNavigation
          identity={{ href: "#/new", title: "AI DBOps Agent", onFollow: (e) => { e.preventDefault(); navigate("#/new"); } }}
          utilities={[
            { type: "button", text: `${session.user.name} · ${session.user.role}`, iconName: "user-profile", onClick: () => {} },
            { type: "button", text: tr("로그아웃"), onClick: async () => { try { await api("/api/logout", { method: "POST", body: "{}" }); onLogout(); } catch(e) { notify("error",e.message); } } },
            languageMenu(),
            {
              type: "button", iconName: theme === "dark" ? "view-full" : "view-horizontal",
              text: theme === "dark" ? tr("다크") : tr("라이트"), title: tr("테마 전환"),
              onClick: () => { const next = theme === "dark" ? "light" : "dark"; setTheme(next); setThemeState(next); },
            },
          ]}
          i18nStrings={{ overflowMenuTriggerText: tr("더보기"), overflowMenuTitleText: tr("전체") }}
        />
      </div>
      <AppLayout
        headerSelector="#dbops-top"
        navigationOpen={navOpen}
        onNavigationChange={(e) => setNavOpen(e.detail.open)}
        navigation={
          <div className="settings-navigation">
            <SideNavigation header={{ text: tr("DB 환경 설정"), href: "#/settings/monitoring" }} activeHref={hash}
              items={[
                {type:"link",text:tr("DB 엔진별 모니터링"),href:"#/settings/monitoring"},
                {type:"link",text:tr("계정 · 리전"),href:"#/settings/scope"},
                {type:"link",text:tr("수집 주기"),href:"#/settings/schedules"},
                {type:"link",text:tr("일일 설정 · 스키마 수집"),href:"#/settings/daily-reporting"},
                {type:"link",text:tr("SNS 알림"),href:"#/settings/sns"},
                {type:"link",text:tr("수집 스크립트"),href:"#/settings/assignments"},
                {type:"link",text:tr("액션별 정책"),href:"#/settings/policies"},
                {type:"link",text:tr("감시 대상 등록"),href:"#/settings/targets"},
                {type:"link",text:tr("AI 분석 임계치"),href:"#/settings/ai-thresholds"},
              ]}
              onFollow={(e) => { e.preventDefault(); navigate(e.detail.href); }} />
            <SideNavigation header={{ text: tr("DB 인시던트 조사"), href: "#/new" }}
              activeHref={page === "incident" ? hash : page === "new" ? "#/new" : page === "health" ? "#/fleet" : hash}
              items={navItems} onFollow={(e) => { if (!e.detail.external) { e.preventDefault(); navigate(e.detail.href); } }} />
          </div>
        }
        toolsHide
        notifications={<Flashbar items={flash} />}
        contentType={page === "fleet" ? "cards" : "default"}
        maxContentWidth={1600}
        content={
          page === "settings" ? <Settings key={settingsRoute[1]} section={settingsRoute[1]} session={session} notify={notify} config={config} />
          : !config ? <Spinner />
          : !config.incidents_enabled || ["source_missing","disabled"].includes(config?.peer_status?.state) ? <Alert type="info" header={tr("인시던트 백엔드 연결이 필요합니다")}>{trx("환경 설정은 실제 중앙 콘솔 서비스에 연결되어 있습니다. 조사 기능은 기존 인시던트 서비스 연결을 별도로 활성화해야 하며, 연결 전에는 샘플 데이터나 정상 상태를 표시하지 않습니다. 기존 중앙 콘솔은 {0}에서 계속 사용할 수 있습니다.", [<a href="/">{tr("여기")}</a>])}</Alert>
          : page === "incident" ? <Incident key={route[1]} id={route[1]} notify={notify} onChanged={loadHistory} />
            : page === "health" ? <TargetHealth key={health[1]} targetId={health[1]} notify={notify} config={config} onStarted={loadHistory} />
            : page === "fleet" ? <Fleet notify={notify} />
              : <NewInvestigation notify={notify} onStarted={loadHistory} />
        }
        ariaLabels={{ navigation: tr("내비게이션"), navigationClose: tr("내비게이션 닫기"), navigationToggle: tr("내비게이션 열기"), notifications: tr("알림") }}
      />
    </>
  );
}
