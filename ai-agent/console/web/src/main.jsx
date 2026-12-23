import React from "react";
import { createRoot } from "react-dom/client";
import "@cloudscape-design/global-styles/index.css";
import "./topnav-theme.css";
import "./styles.css";
import { initToken } from "./api.js";
import { currentTheme, setTheme } from "./theme.js";
import { applyTokens } from "./tokens.js";
import App from "./App.jsx";
import { getLang, t } from "./i18n.js";
import { startDisplay } from "./i18n-display.js";

// index.html 은 한국어로 적혀 있다. 고른 언어에 맞춰 문서 언어와 제목을 바꾼다
document.documentElement.lang = getLang();
document.title = t("AI DBOps 통합 콘솔");
// 서버가 만든 문구(작업 결과, 점검 내용, 오류, 조사 기록의 안내 줄)는 영어 화면에서 사전으로 바꿔 보여 준다.
// 통합 콘솔은 세 서버의 문구를 모두 보여 주므로 세 사전을 다 쓴다
startDisplay(getLang(), () => [import("./i18n-server-en.js"), import("@installer-ui/i18n-server-en.js"), import("@central-ui/i18n-server-en.js"),
  import("@installer-ui/i18n-log-en.js"), import("./i18n-en.js"), import("@installer-ui/i18n-en.js"), import("@central-ui/i18n-en.js")]);
setTheme(currentTheme());
applyTokens();
initToken();
createRoot(document.getElementById("root")).render(<App />);
