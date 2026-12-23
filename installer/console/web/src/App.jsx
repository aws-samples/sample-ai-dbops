import React, { useEffect, useState, useCallback } from "react";
import AppLayout from "@cloudscape-design/components/app-layout";
import TopNavigation from "@cloudscape-design/components/top-navigation";
import SideNavigation from "@cloudscape-design/components/side-navigation";
import Flashbar from "@cloudscape-design/components/flashbar";
import { api } from "./api.js";
import { startPolling } from "./polling.js";
import Overview from "./pages/Overview.jsx";
import Installations from "./pages/Installations.jsx";
import Wizard from "./pages/Wizard.jsx";
import Accounts from "./pages/Accounts.jsx";
import Addons from "./pages/Addons.jsx";
import Apps from "./pages/Apps.jsx";
import Jobs from "./pages/Jobs.jsx";
import JobDetail from "./pages/JobDetail.jsx";
import Cleanup from "./pages/Cleanup.jsx";
import { addonMenu } from "./install-state.js";
import { t, languageMenu } from "./i18n.js";

function useHash() {
  const [hash, setHash] = useState(location.hash || "#/overview");
  useEffect(() => {
    const on = () => setHash(location.hash || "#/overview");
    addEventListener("hashchange", on);
    return () => removeEventListener("hashchange", on);
  }, []);
  return hash;
}

export default function App() {
  const hash = useHash();
  const [flash, setFlash] = useState([]);
  const [session, setSession] = useState(null);
  const clearNotify = useCallback((id) => setFlash((items) => items.filter((item) => item.id !== id)), []);
  const notify = useCallback((type, content, { key } = {}) => {
    const id = key || Math.random().toString(36).slice(2);
    setFlash((f) => [...f.filter((item) => item.id !== id), { id, type, content, dismissible: true, onDismiss: () => clearNotify(id) }]);
    if (!key && type !== "error") setTimeout(() => clearNotify(id), 6000);
  }, [clearNotify]);
  useEffect(() => {
    const key = "session-connection";
    return startPolling({
      read: () => api("/api/overview"),
      onData: setSession,
      onRecovered: () => clearNotify(key),
      onTransientError: () => notify("warning", t("계정·리전 정보를 다시 불러오는 중입니다. 연결이 복구되면 자동으로 갱신됩니다."), { key }),
      onError: (error) => notify("error", error.message, { key }),
      shouldContinue: () => false,
    });
  }, [notify, clearNotify]);

  const [path, query = ""] = hash.replace(/^#/, "").split("?");
  const addonId = path.split("/")[1] === "addons" ? path.split("/")[2] || "" : "";   // #/addons/<id>: 애드온마다 한 페이지
  const page = path.split("/")[1] || "overview";
  const props = { notify, clearNotify, session, initialCluster: new URLSearchParams(query).get("cluster") || "" };
  let content;
  if (page === "installations") content = <Installations key={path} selectedCluster={path.split("/")[2] || ""} {...props} />;
  else if (page === "wizard") content = <Wizard {...props} />;
  else if (page === "accounts") content = <Accounts {...props} />;
  else if (page === "addons") content = <Addons key={`${props.initialCluster}/${addonId}`} addonId={addonId} {...props} />;
  else if (page === "apps") content = <Apps key={props.initialCluster} {...props} />;
  else if (page === "jobs" && path.split("/")[2]) content = <JobDetail id={path.split("/")[2]} {...props} />;
  else if (page === "jobs") content = <Jobs {...props} />;
  else if (page === "cleanup") content = <Cleanup {...props} />;
  else content = <Overview {...props} />;

  const ident = session?.identity;
  return (
    <>
      <div id="top-nav">
        <TopNavigation
          identity={{ href: "#/overview", title: t("DB 모니터링 설치 콘솔") }}
          utilities={[
            { type: "button", text: ident ? t("계정 {0}", [ident.account]) : t("계정 확인 중"), disableUtilityCollapse: true },
            { type: "button", text: session?.region || "-" },
            languageMenu(),
          ]}
        />
      </div>
      <AppLayout
        headerSelector="#top-nav"
        toolsHide
        notifications={<Flashbar items={flash} stackItems />}
        navigation={
          <SideNavigation
            activeHref={"#/" + page + (addonId ? `/${addonId}` : "")}
            header={{ href: "#/overview", text: session?.project || t("설치 콘솔") }}
            items={[
              { type: "link", text: t("개요"), href: "#/overview" },
              { type: "link", text: t("설치 현황"), href: "#/installations" },
              { type: "section", text: t("설치"), items: [
                { type: "link", text: t("기본 배포 (설치 마법사)"), href: "#/wizard" },
                { type: "link", text: t("모니터링 계정 만들기"), href: "#/accounts" },
                { type: "link-group", text: t("애드온"), href: "#/addons",   // 하위 항목이 늘 보인다
                  items: addonMenu(false).map((a) => ({ type: "link", text: a.name, href: `#/addons/${a.id}` })) },
                { type: "link", text: t("앱 등록 (Application Signals)"), href: "#/apps" },
              ]},
              { type: "section", text: t("운영"), items: [
                { type: "link", text: t("작업 기록"), href: "#/jobs" },
                { type: "link", text: t("정리"), href: "#/cleanup" },
              ]},
            ]}
          />
        }
        content={content}
      />
    </>
  );
}
