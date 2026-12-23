// 공통 셸은 원래 AI 링크를 그대로 유지하고 다른 모듈만 고유한 prefix로 분리한다.
import { APPSIGNALS_HOME, parseAppSignalsRoute } from "./appsignals-model.js";
import { t } from "./i18n.js";

export const MODULES = [
  { id: "installer", title: t("설치 · 배포"), href: "#/installer/overview", description: t("VPC와 서브넷을 선택해 모니터링을 배포하고, 클러스터별 애드온과 설치 작업을 확인합니다.") },
  { id: "agent", title: t("AI 장애 대응"), href: "#/investigations", description: t("DB 상태와 근거를 확인하고 AI 조사를 시작합니다. 승인된 대응 작업을 실행합니다.") },
  { id: "central", title: t("중앙 관리"), href: "#/central/settings/monitoring", description: t("DB 감시 대상, 수집 주기, 스크립트와 알람 설정을 관리하고 변경 내역을 확인합니다.") },
];

const INSTALLER_PAGES = new Set(["overview", "installations", "wizard", "install", "accounts", "addons", "apps", "jobs", "cleanup"]);
const CENTRAL_SETTINGS = new Set(["monitoring", "scope", "schedules", "daily-reporting", "sns", "assignments", "policies", "targets", "ai-thresholds"]);
const CENTRAL_PAGES = new Set(["catalog", "reports", "history", "health"]);

export function resolveRoute(hash) {
  const value = hash || "#/home";
  if (["#", "#/", "#/home"].includes(value)) return { module: "home", page: "home", hash: "#/home", activeHref: "#/home" };
  const [path] = value.split("?");
  const parts = path.split("/");
  if (parts[1] === "installer") {
    const page = parts[2] || "overview";
    const detailAllowed = ["installations", "jobs", "addons"].includes(page);   // addons/<id>: 애드온마다 한 페이지
    if (INSTALLER_PAGES.has(page) && (parts.length <= 3 || (detailAllowed && parts.length === 4 && parts[3]))) {
      return { module: "installer", page, hash: parts[2] ? value : "#/installer/overview", activeHref: `#/installer/${page === "install" ? "wizard" : page}${page === "addons" && parts[3] ? `/${parts[3]}` : ""}` };
    }
  } else if (parts[1] === "central") {
    if (!parts[2]) return { module: "central", page: "monitoring", hash: "#/central/settings/monitoring", activeHref: "#/central/settings/monitoring" };
    if (parts[2] === "settings" && parts.length === 4 && CENTRAL_SETTINGS.has(parts[3])) {
      return { module: "central", page: parts[3], hash: value, activeHref: path };
    }
    if (parts.length === 3 && CENTRAL_PAGES.has(parts[2])) return { module: "central", page: parts[2], hash: value, activeHref: path };
  } else {
    const incident = value.match(/^#\/incident\/(INC-[0-9TZ]+-[0-9a-f]{8})$/);
    if (incident) return { module: "agent", page: "incident", id: incident[1], hash: value, activeHref: "#/investigations" };
    const health = value.match(/^#\/fleet\/([A-Za-z0-9-]{1,63})(?:\?start=1)?$/);
    if (health) return { module: "agent", page: "health", id: health[1], hash: value, activeHref: "#/fleet" };
    // AI 스택 배포: 상태·마법사·작업·제거 화면이 모두 같은 메뉴 항목에 속한다 (화면 로직은 ai-deploy-model.js)
    const deploy = value.match(/^#\/ai-deploy(?:\/(wizard|remove|jobs)(?:\/([0-9TZ]{16}-[0-9a-f]{6}))?)?$/);
    if (deploy && (!deploy[2] || deploy[1] === "jobs")) {
      return { module: "agent", page: "ai-deploy", sub: deploy[2] ? "job" : deploy[1] || "status", id: deploy[2] || null, hash: value, activeHref: "#/ai-deploy" };
    }
    if (["#/investigations", "#/new", "#/fleet"].includes(value)) {
      const page = parts[1];
      return { module: "agent", page, hash: value, activeHref: page === "new" ? "#/investigations" : value };
    }
    // 애플리케이션 (Application Signals): 탭·서비스 상세·트레이스 상세 모두 같은 메뉴 항목에 속한다
    const app = parts[1] === "appsignals" ? parseAppSignalsRoute(value) : null;
    if (app) return { module: "agent", page: "appsignals", sub: app.sub, id: app.id, hash: value, activeHref: APPSIGNALS_HOME };
  }
  return { module: "unknown", page: "unknown", hash: value, activeHref: "" };
}

export function moduleCapability(config, moduleId) {
  if (!config) return { enabled: false, ready: false, loading: true };
  // 기존 로컬 AI 실행 방식과 config 응답은 그대로 지원한다.
  const declared = config.modules?.[moduleId];
  if (declared) return { ...declared, enabled: declared.enabled === true, ready: declared.enabled === true && declared.ready !== false };
  return { enabled: moduleId === "agent", ready: moduleId === "agent" };
}

export function canNavigate(target = window) {
  return target.dispatchEvent(new Event("console-before-navigation", { cancelable: true }));
}

const approvedHashes = new WeakMap();

export function navigate(href, target = window) {
  const hash = href.startsWith("#") ? href : `#${href}`;
  if (hash === target.location.hash) return true;
  if (!canNavigate(target)) return false;
  // 클릭 시 이미 확인한 이동은 뒤따르는 hashchange에서 한 번만 소비한다.
  approvedHashes.set(target, hash);
  target.location.hash = hash;
  return true;
}

export function watchHash(onChange, target = window) {
  let acceptedHash = target.location.hash || "#/home";
  let acceptedUrl = target.location.href;
  const onHashChange = () => {
    const hash = target.location.hash || "#/home";
    const approvedHash = approvedHashes.get(target);
    approvedHashes.delete(target);
    if (hash === acceptedHash) return;
    if (approvedHash === hash || canNavigate(target)) {
      acceptedHash = hash;
      acceptedUrl = target.location.href;
      onChange(hash);
    } else {
      // 뒤로/앞으로·주소 표시줄 이동은 URL이 먼저 바뀐다. 취소하면
      // 화면을 언마운트하지 않고 기존 URL로 복원하여 편집 중인 값을 보존한다.
      target.history.replaceState(target.history.state, "", acceptedUrl);
    }
  };
  target.addEventListener("hashchange", onHashChange);
  return () => {
    target.removeEventListener("hashchange", onHashChange);
    approvedHashes.delete(target);
  };
}
