import { t, ko, getLang } from "./i18n.js";

// 조사 결과의 "다음 확인" 문장(AI 가 쓴 글)에서 내부 도구 이름을 읽을 수 있는 말로 바꾼다.
// 화면 언어가 아니라 그 문장의 언어를 따른다: 한국어로 진행한 조사는 영어 화면에서도 한국어 문장이고, 영어로 진행한 조사는 그 반대다.
// 도구 이름만 적힌 문장은 어느 언어인지 알 수 없으므로 화면 언어로 쓴다.
const TOOL_TEXT = {
  query_service_metrics: ko("서비스 오류·응답 시간 지표"),
  list_change_events: ko("최근 배포·설정 변경 기록"),
  find_traces: ko("장애 시간대 요청 흐름"),
  verifications: ko("가설 점검 근거"),
};
const TOOL_TEXT_EN = {
  query_service_metrics: "service error and response time metrics",
  list_change_events: "recent deployment and configuration change records",
  find_traces: "request flows during the incident window",
  verifications: "hypothesis check evidence",
};
const TOOL_NAME = "((?:appsignals___|diag___)[A-Za-z][A-Za-z0-9_]*|query_service_metrics|list_change_events|find_traces|verifications)\\b";
const INTERNAL_NAME = new RegExp(`\\b${TOOL_NAME}( *${ko("배열")})?( *${ko("결과")}(?= *${ko("확인")}))?( *(?:${ko("으로|와|과|로|을|를|은|는|이|가")})(?=[\\s,.;:!?)]|$))?`, "g");
const INTERNAL_NAME_EN = new RegExp(`\\b${TOOL_NAME}`, "g");
const KOREAN = /[가-힣]/;

function finalConsonant(word) {
  const code = word.charCodeAt(word.length - 1) - 0xac00;
  return code >= 0 && code < 11172 ? code % 28 : -1;
}

function particleFor(word, particle) {
  const final = finalConsonant(word);
  if (final < 0) return particle;
  const closed = final > 0;
  if (particle === "와" || particle === "과") return closed ? ko("과") : ko("와");
  if (particle === "을" || particle === "를") return closed ? ko("을") : ko("를");
  if (particle === "은" || particle === "는") return closed ? ko("은") : ko("는");
  if (particle === "이" || particle === "가") return closed ? ko("이") : ko("가");
  return closed && final !== 8 ? ko("으로") : ko("로");
}

function readableNextCheckEnglish(original) {
  let translated = false;
  const guidance = original.replace(INTERNAL_NAME_EN, (match, name) => {
    const known = TOOL_TEXT_EN[name.replace(/^(?:appsignals|diag)___/, "")];
    if (!known) return match;
    translated = true;
    return known;
  });
  if (!translated) return original;
  let body = guidance.replace(/[\s.,;:]+$/, "");
  if (/^[\s.,;:!?]*$/.test(original.replace(INTERNAL_NAME_EN, ""))) body = `Check the ${body.replace(/[\s.,;:!?]+$/, "")}`;
  return `${body}${/[!?]$/.test(body) ? " " : ". "}If the data you need is not there, start a new investigation to check.`;
}

export function readableNextCheck(text) {
  const original = String(text || "");
  const namesOnly = /^[\s.,;:!?]*$/.test(original.replace(INTERNAL_NAME_EN, ""));
  if (namesOnly ? getLang() === "en" : !KOREAN.test(original)) return readableNextCheckEnglish(original);
  let translated = false;
  let withParticle = false;
  const guidance = original.replace(INTERNAL_NAME, (match, name, array, result, particle, offset, whole) => {
    const base = name.replace(/^(?:appsignals|diag)___/, "");
    const known = TOOL_TEXT[base];
    if (!known) return match;
    translated = true;
    const phrase = array && base !== "verifications" ? `${known}${array}` : known;
    if (!particle) return phrase;
    if (/^[\s.,;:!?]*$/.test(whole.slice(offset + match.length))) withParticle = true;
    return `${phrase}${particleFor(phrase, particle.trim())}`;
  });
  if (!translated) return original;
  let body = guidance.replace(/[\s.,;:]+$/, "");
  if (!withParticle && /^[\s.,;:!?]*$/.test(original.replace(INTERNAL_NAME, ""))) {
    body = body.replace(/[\s.,;:!?]+$/, "");
    body = `${body}${particleFor(body, ko("을"))} ${ko("확인하세요")}`;
  }
  return `${body}${/[!?]$/.test(body) ? " " : ". "}${ko("필요한 자료가 없으면 새 조사를 시작해 확인하세요.")}`;
}

export function isPerformanceInsightsDisabled(context) {
  const topology = context?.topology;
  return topology?.performance_insights === false
    || Object.values(topology?.instances || {}).some((instance) => instance?.role === "writer" && instance.performance_insights === false);
}

export function nextCheckText(gap, piDisabled = false) {
  if (piDisabled && /Performance Insights|\bPI\b/i.test(`${gap?.area || ""} ${gap?.reason || ""}`) && /IAM|권한/.test(String(gap?.next_check || ""))) {
    return t("Performance Insights 꺼짐(조회 안 함). DB 담당자와 기능 설정 상태를 확인하세요.");
  }
  return readableNextCheck(gap?.next_check);
}

export function investigationStartHref(target) {
  const id = String(target?.target_id || "");
  if (target?.engine === "application" || target?.kind === "app_service") {
    const name = String(target?.service || (id.startsWith("svc-") ? id.slice(4) : ""));
    return /^[A-Za-z0-9._-]{1,63}$/.test(name) && id === `svc-${name}` ? `#/appsignals/service/${name}?start=1` : null;
  }
  return /^[A-Za-z0-9-]{1,63}$/.test(id) ? `#/fleet/${id}?start=1` : null;
}
