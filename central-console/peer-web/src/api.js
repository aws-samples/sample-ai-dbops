import { t } from "./i18n.js";
// 중앙 콘솔의 HttpOnly 세션 쿠키 + CSRF 경계. AWS 토큰·비밀번호는 저장하지 않는다.
let csrfToken = "";
let transport = { prefix: "/api", api: null, stream: null };
export function initToken() {}
export function setSession(session) { csrfToken = session?.csrf_token || ""; }
// The shared shell supplies its authenticated transport once, before mounting.
// Standalone /peer/ retains its existing same-origin cookie transport.
export function configureTransport({ prefix = "/api", api: request = null, stream: events = null } = {}) {
  if (!/^\/api(?:\/[A-Za-z0-9_-]+)*$/.test(prefix)) throw new Error(t("중앙 API 경로가 올바르지 않습니다."));
  if (request !== null && typeof request !== "function") throw new TypeError("api transport must be a function");
  if (events !== null && typeof events !== "function") throw new TypeError("stream transport must be a function");
  transport = { prefix, api: request, stream: events };
  csrfToken = "";
}
function apiPath(path) {
  if (typeof path !== "string" || !/^\/api(?:\/|$)/.test(path) || path.includes("\\") || /[\r\n#]/.test(path)) {
    throw new Error(t("중앙 API의 상대 경로만 사용할 수 있습니다."));
  }
  try {
    const parts = path.split("?")[0].split("/").slice(2);
    if (parts.some(part => {
      const decoded = decodeURIComponent(part);
      return !decoded || decoded === "." || decoded === ".." || /[/\\]/.test(decoded);
    })) throw new Error();
  } catch {
    throw new Error(t("중앙 API 경로에 허용되지 않는 구간이 있습니다."));
  }
  return transport.prefix + path.slice(4);
}
function headers(extra = {}) { return { "X-CSRF-Token": csrfToken, ...extra }; }
export async function api(path, opts = {}) {
  const target = apiPath(path);
  const options = { ...opts, credentials: "same-origin", headers: { ...opts.headers, ...(opts.body ? { "Content-Type": "application/json" } : {}), "X-CSRF-Token": csrfToken } };
  if (transport.api) return transport.api(target, options);
  const res = await fetch(target, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 401 && path !== "/api/login") window.dispatchEvent(new Event("console-session-expired"));
    const error = new Error(data.error?.message || data.error || `HTTP ${res.status}`);
    error.status = res.status; error.code = data.error?.code; throw error;
  }
  return data;
}

// Server-Sent Events 를 fetch 로 읽는다 (EventSource 는 헤더를 못 실어 토큰을 URL 에 넣어야 하므로 쓰지 않음).
// onEvent(이름, 데이터) 를 이벤트마다 호출. 서버가 연결을 닫으면 반환한다.
export async function stream(path, onEvent, { signal, body, headers: extra = {} } = {}) {
  const target = apiPath(path);
  if (transport.stream) return transport.stream(target, onEvent, { signal, body, headers: { ...extra, "X-CSRF-Token": csrfToken } });
  const res = await fetch(target, {
    method: body ? "POST" : "GET",
    signal,
    credentials: "same-origin",
    headers: headers({ ...extra, Accept: "text/event-stream", ...(body ? { "Content-Type": "application/json" } : {}) }),
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok || !res.body) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data.error?.message || data.error || `HTTP ${res.status}`);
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
