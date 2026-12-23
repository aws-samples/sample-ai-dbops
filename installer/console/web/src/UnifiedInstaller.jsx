import React, { useEffect, useState } from "react";
import "./styles.css";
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
import { t } from "./i18n.js";

// Content only: the AI shell supplies navigation, notifications and Cognito.
export default function UnifiedInstaller({ route = "/overview", notify, clearNotify }) {
  const [session, setSession] = useState(null);
  useEffect(() => startPolling({
    read: () => api("/api/overview"),
    onData: setSession,
    onRecovered: () => clearNotify("installer-session"),
    onTransientError: () => notify("warning", t("설치 콘솔 연결을 복구하고 있습니다."), { key: "installer-session" }),
    onError: (e) => notify("error", e.message, { key: "installer-session" }),
    shouldContinue: () => false,
  }), [notify, clearNotify]);
  const [path, query = ""] = route.replace(/^#/, "").replace(/^\/installer(?=\/|$)/, "").split("?");
  const parts = path.replace(/^\//, "").split("/");
  // unified: 통합 콘솔 안에서 열린 설치 화면. AI 장애 대응은 'AI 스택 배포'가 맡으므로 예전 방식의 'AI 에이전트' 애드온은 설치돼 있을 때만 보인다
  const props = { notify, clearNotify, session, unified: true, initialCluster: new URLSearchParams(query).get("cluster") || "" };
  switch (parts[0]) {
    case "installations": return <Installations key={path} selectedCluster={parts[1] || ""} {...props} />;
    case "install": case "wizard": return <Wizard {...props} />;
    case "accounts": return <Accounts {...props} />;
    case "addons": return <Addons key={`${props.initialCluster}/${parts[1] || ""}`} addonId={parts[1] || ""} {...props} />;
    case "apps": return <Apps key={props.initialCluster} {...props} />;
    case "jobs": return parts[1] ? <JobDetail id={parts[1]} {...props} /> : <Jobs {...props} />;
    case "cleanup": return <Cleanup {...props} />;
    default: return <Overview {...props} />;
  }
}
