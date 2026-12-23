// BFF 호출. 토큰은 처음 접속 URL 의 #token= 에서 읽어 sessionStorage 에 두고 헤더로만 보낸다 (URL·로그에 남기지 않음)
// 웹 콘솔(--web)은 토큰 대신 HttpOnly 세션 쿠키를 쓴다. 세션이 없으면 서버가 401 login_required 를 주고 로그인으로 이동한다
const TOKEN_KEY = "dbops-console-token";
import { consoleEntry } from "./console-entry.js";
import { t } from "./i18n.js";

export class ApiError extends Error {
  constructor(message, status = 0, code) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryable = [0, 408, 429, 500, 502, 503, 504].includes(status);
  }
}

export function initToken() {
  const entry = consoleEntry(location.hash);
  if (entry) {
    sessionStorage.setItem(TOKEN_KEY, entry.token);
    history.replaceState(null, "", location.pathname + entry.route);
  }
}

function headers(extra = {}) {
  const result = new Headers(extra);
  // 중앙 관리의 CSRF 헤더 등은 보존하고 공통 인증 헤더는 여기서만 설정한다.
  result.set("X-Console-Token", sessionStorage.getItem(TOKEN_KEY) || "");
  return result;
}

// AWS/Cognito 토큰을 브라우저에 추가하지 않는다. 세 모듈 모두 같은 BFF 세션을 사용한다.
function loginIfNeeded(res, data) {
  if (res.status === 401 && (data.error === "login_required" || data.error?.code === "login_required")) {
    location.assign("/auth/login");
    return true;
  }
  return false;
}

function failure(res, data) {
  if (loginIfNeeded(res, data)) return new ApiError(t("로그인이 필요합니다"), 401, "login_required");
  return new ApiError(data.error?.message || data.error || `HTTP ${res.status}`, res.status, data.error?.code || data.code);
}

async function fetchResponse(path, opts) {
  // 인증 헤더가 외부 주소로 전달되지 않도록 모듈 adapter도 같은 출처의 API만 호출한다.
  if (typeof path !== "string" || !path.startsWith("/api/") || path.includes("\\") || /[\r\n]/.test(path)) {
    throw new ApiError(t("잘못된 콘솔 API 경로입니다"), 400, "invalid_api_path");
  }
  try {
    return await fetch(path, { ...opts, credentials: "same-origin" });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new ApiError(t("콘솔과의 연결이 끊겼습니다. 연결 상태를 확인하고 다시 시도하세요."));
  }
}

// 기존 AI/중앙 화면의 JSON 문자열 body와 설치 화면의 object body를 모두 지원한다.
// 모듈별 API adapter는 /api/installer/*, /api/central/* 경로를 전달한다.
export async function api(path, opts = {}) {
  const requestHeaders = headers(opts.headers);
  const hasBody = opts.body !== undefined && opts.body !== null;
  if (hasBody && !requestHeaders.has("Content-Type")) requestHeaders.set("Content-Type", "application/json");
  const res = await fetchResponse(path, {
    ...opts,
    method: opts.method || (hasBody ? "POST" : "GET"),
    body: hasBody && typeof opts.body !== "string" ? JSON.stringify(opts.body) : opts.body,
    headers: requestHeaders,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw failure(res, data);
  return data;
}

// Server-Sent Events 를 fetch 로 읽는다 (EventSource 는 헤더를 못 실어 토큰을 URL 에 넣어야 하므로 쓰지 않음).
// onEvent(이름, 데이터) 를 이벤트마다 호출. 서버가 연결을 닫으면 반환한다.
export async function stream(path, onEvent, { signal, body, headers: extraHeaders } = {}) {
  const requestHeaders = headers(extraHeaders);
  requestHeaders.set("Accept", "text/event-stream");
  if (body) requestHeaders.set("Content-Type", "application/json");
  const res = await fetchResponse(path, {
    method: body ? "POST" : "GET",
    signal,
    headers: requestHeaders,
    body: body ? (typeof body === "string" ? body : JSON.stringify(body)) : undefined,
  });
  if (!res.ok || !res.body) {
    const data = await res.json().catch(() => ({}));
    throw failure(res, data);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += decoder.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, i);
      buf = buf.slice(i + 2);
      let event = "message";
      const data = [];
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
      }
      if (data.length) onEvent(event, JSON.parse(data.join("\n")));
    }
  }
}
