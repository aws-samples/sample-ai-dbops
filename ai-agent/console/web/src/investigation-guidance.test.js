import test from "node:test";
import assert from "node:assert/strict";
import { investigationStartHref, isPerformanceInsightsDisabled, nextCheckText, readableNextCheck } from "./investigation-guidance.js";
import { resolveRoute } from "./shell-model.js";

const db = { target_id: "example-postgresql-cluster", engine: "postgresql" };
const service = { target_id: "svc-order-api", service: "order-api", engine: "application" };

test("data-insufficient guidance translates internal tool names without silently changing evidence", () => {
  for (const input of ["appsignals___query_service_metrics, appsignals___list_change_events, verifications 배열", "diag___find_traces"]) {
    const human = readableNextCheck(input);
    assert.doesNotMatch(human, /appsignals___|query_service_metrics|list_change_events|verifications|find_traces/);
    assert.match(human, /확인하세요/);
  }
  assert.equal(readableNextCheck("최근 변경과 요청 흐름을 확인하세요"), "최근 변경과 요청 흐름을 확인하세요");
  for (const term of ["pg_stat_activity", "max_connections", "performance_schema", "slow_query_log", "innodb_lock_waits", "HC_PG_CONN"]) {
    assert.equal(readableNextCheck(`다음 ${term} 확인`), `다음 ${term} 확인`);
  }
  assert.equal(readableNextCheck("internal_unlisted"), "internal_unlisted");
  assert.equal(readableNextCheck("query_service_metrics, max_connections 확인"),
    "서비스 오류·응답 시간 지표, max_connections 확인. 필요한 자료가 없으면 새 조사를 시작해 확인하세요.");
  assert.equal(readableNextCheck("diag___unknown_tool 결과 확인"), "diag___unknown_tool 결과 확인");
});

test("translated next checks read as Korean sentences with matching particles", () => {
  const cases = [
    ["verifications 배열이 비어 있어 가설 검증 결과가 없습니다. query_service_metrics, find_traces, appsignals___list_change_events 로 다시 확인하세요",
      "가설 점검 근거가 비어 있어 가설 검증 결과가 없습니다. 서비스 오류·응답 시간 지표, 장애 시간대 요청 흐름, 최근 배포·설정 변경 기록으로 다시 확인하세요. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["appsignals___query_service_metrics 와 find_traces 결과 확인",
      "서비스 오류·응답 시간 지표와 장애 시간대 요청 흐름 확인. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["appsignals___query_service_metrics, appsignals___list_change_events, verifications 배열",
      "서비스 오류·응답 시간 지표, 최근 배포·설정 변경 기록, 가설 점검 근거를 확인하세요. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["diag___find_traces", "장애 시간대 요청 흐름을 확인하세요. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["find_traces 를 다시 조회하고 list_change_events 와 비교", "장애 시간대 요청 흐름을 다시 조회하고 최근 배포·설정 변경 기록과 비교. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["query_service_metrics 로 확인했고 find_traces 로 재확인.", "서비스 오류·응답 시간 지표로 확인했고 장애 시간대 요청 흐름으로 재확인. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["list_change_events 는 비어 있고 query_service_metrics 가 없음", "최근 배포·설정 변경 기록은 비어 있고 서비스 오류·응답 시간 지표가 없음. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["find_traces,", "장애 시간대 요청 흐름을 확인하세요. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["query_service_metrics!", "서비스 오류·응답 시간 지표를 확인하세요. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["list_change_events 로 다시 확인하세요!", "최근 배포·설정 변경 기록으로 다시 확인하세요! 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["diag___unknown_tool, find_traces", "diag___unknown_tool, 장애 시간대 요청 흐름을 확인하세요. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    ["find_traces 와 query_service_metrics", "장애 시간대 요청 흐름과 서비스 오류·응답 시간 지표를 확인하세요. 필요한 자료가 없으면 새 조사를 시작해 확인하세요."],
    // a sentence written in English is completed in English (until 2026-12-14 the Korean phrase was put into it)
    ["check find_traces for the incident window", "check request flows during the incident window for the incident window. If the data you need is not there, start a new investigation to check."],
  ];
  for (const [input, expected] of cases) {
    const human = readableNextCheck(input);
    assert.equal(human, expected);
    assert.doesNotMatch(human, /확인하세요\s*(?:[,와과로을를이가]|으로|결과)/);
    assert.doesNotMatch(human, /\.\./);
    assert.doesNotMatch(human, / (?:와|과|로|으로|을|를|이|가|은|는)(?=[\s,.]|$)/);
  }
});

test("PI-disabled caution replaces IAM-only next check only with verified disabled context", () => {
  const gap = { area: "Performance Insights", reason: "비활성", next_check: "IAM 권한 부여 후 다시 조회" };
  assert.match(nextCheckText(gap, true), /Performance Insights 꺼짐\(조회 안 함\)/);
  assert.doesNotMatch(nextCheckText(gap, true), /IAM|권한/);
  assert.equal(nextCheckText(gap, false), gap.next_check);
  assert.equal(nextCheckText({ ...gap, area: "CloudWatch", reason: "권한 오류" }, true), gap.next_check);
});

test("PI is disabled only when the topology explicitly says so, not from an ambiguous health-check note", () => {
  assert.equal(isPerformanceInsightsDisabled({ topology: { performance_insights: false } }), true);
  assert.equal(isPerformanceInsightsDisabled({ topology: { instances: { writer: { role: "writer", performance_insights: false } } } }), true);
  assert.equal(isPerformanceInsightsDisabled({ topology: { instances: { writer: { role: "writer", performance_insights: true },
    reader: { role: "reader", performance_insights: false } } } }), false);
  assert.equal(isPerformanceInsightsDisabled({ hc: { results: [{ note: "pi_disabled: Performance Insights 비활성" }] } }), false);
  assert.equal(isPerformanceInsightsDisabled({ topology: { performance_insights: true } }), false);
  assert.equal(isPerformanceInsightsDisabled(null), false);
});

test("restart links stay on the exact DB/service and only open the existing start form", () => {
  const dbLink = investigationStartHref(db);
  const appLink = investigationStartHref(service);
  assert.equal(dbLink, "#/fleet/example-postgresql-cluster?start=1");
  assert.equal(appLink, "#/appsignals/service/order-api?start=1");
  assert.deepEqual(resolveRoute(dbLink), { module: "agent", page: "health", id: db.target_id, hash: dbLink, activeHref: "#/fleet" });
  assert.deepEqual(resolveRoute(appLink), { module: "agent", page: "appsignals", sub: "service", id: service.service,
    hash: appLink, activeHref: "#/appsignals" });
  assert.equal(investigationStartHref({ ...service, service: "other-service" }), null);
  assert.equal(investigationStartHref({ ...db, target_id: "../../../other" }), null);
  for (const href of ["#/fleet/example-postgresql-cluster?start=1&x=1", "#/appsignals/service/order-api?x=1"])
    assert.equal(resolveRoute(href).module, "unknown");
});

test("next checks follow the language of the text, and the screen language when only tool names are given", async () => {
  const { setLang } = await import("./i18n.js");
  // an investigation written in English reads as English on the Korean screen too
  assert.equal(readableNextCheck("Check query_service_metrics and find_traces again"),
    "Check service error and response time metrics and request flows during the incident window again. If the data you need is not there, start a new investigation to check.");
  assert.equal(readableNextCheck("Check the lock waits"), "Check the lock waits");
  setLang("en");
  try {
    assert.equal(readableNextCheck("diag___find_traces"),
      "Check the request flows during the incident window. If the data you need is not there, start a new investigation to check.");
    // a Korean investigation stays Korean on the English screen
    assert.equal(readableNextCheck("appsignals___query_service_metrics 와 find_traces 결과 확인"),
      "서비스 오류·응답 시간 지표와 장애 시간대 요청 흐름 확인. 필요한 자료가 없으면 새 조사를 시작해 확인하세요.");
  } finally { setLang("ko"); }
});
