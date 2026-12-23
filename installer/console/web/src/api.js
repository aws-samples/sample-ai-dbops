import { t } from "./i18n.js";
// BFF 호출. CloudFront는 IP 확인 뒤 토큰을 발급하고, SSM은 #token=에서 읽는다.
// 토큰은 sessionStorage와 요청 헤더에만 사용한다. AWS 키를 브라우저로 보내지 않는다.
const TOKEN_KEY = "dbmon-console-token";
let bootstrap = null;
let transport = null;

// The unified shell owns authentication. Standalone entry keeps its existing token flow.
export function configureTransport(value) {
  transport = value;
}

export class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.status = status;
    this.retryable = [0, 408, 429, 500, 502, 503, 504].includes(status);
  }
}

async function fetchResponse(path, options) {
  try {
    return await fetch(path, options);
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new ApiError(t("설치 콘솔과의 연결이 끊겼습니다."));
  }
}

async function prepare() {
  if (!bootstrap) bootstrap = fetchResponse("/console-session", { cache: "no-store" }).then(async (res) => {
    if (!res.ok) throw new ApiError(t("설치 콘솔에 연결할 수 없습니다. 접속 허용 IP와 호스트 상태를 확인하세요."), res.status);
    const entry = await res.json();
    if (entry.mode === "cloudfront" && entry.token) sessionStorage.setItem(TOKEN_KEY, entry.token);
    else if (entry.mode !== "ssm") throw new Error(t("설치 콘솔이 아직 준비되지 않았습니다."));
  }).catch((error) => { bootstrap = null; throw error; });
  await bootstrap;
}

export function initToken() {
  const m = location.hash.match(/token=([A-Za-z0-9_-]+)/);
  if (m) {
    sessionStorage.setItem(TOKEN_KEY, m[1]);
    history.replaceState(null, "", location.pathname + "#/overview");
  }
}

export async function api(path, { method, body } = {}) {
  if (transport) {
    if (!path.startsWith("/api/")) throw new Error("Invalid installer API path");
    return transport.api(transport.prefix + path.slice(4), {
      method: method || (body ? "POST" : "GET"),
      body: body ? JSON.stringify(body) : undefined,
    });
  }
  await prepare();
  const res = await fetchResponse(path, {
    method: method || (body ? "POST" : "GET"),
    headers: {
      "X-Console-Token": sessionStorage.getItem(TOKEN_KEY) || "",
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    bootstrap = null;
    throw new ApiError(t("접속 정보가 변경됐습니다. 페이지를 새로고침한 뒤 다시 실행하세요."), 401);
  }
  if (!res.ok) throw new ApiError(data.error || `HTTP ${res.status}`, res.status);
  return data;
}

export function go(path) {
  location.hash = (transport ? "/installer" : "") + path;
}

// 통합 콘솔 안에서 열렸는지 (AI 화면으로 가는 안내는 그때만 보인다)
export function inUnifiedConsole() {
  return !!transport;
}
