import test from "node:test";
import assert from "node:assert/strict";
import {
  AGENT_UNAVAILABLE_TEXT, INTERNAL_ERROR_TEXT, MODULE_MISSING_TEXT, NOT_COLLECTED, NOT_REGISTERED_TEXT, SLO_EMPTY_TEXT, TRACE_EMPTY_TEXT,
  countText, errorView, expectedText, goldenCells, healthRows, healthValue,
  investigateBlocker, investigateBody, investigateError, investigateResult, mapLayout, mergeMaps, moduleMissing, msText, overviewPath,
  overviewState, pctText, sectionErrors, servicePath, healthPath, sloGoalText, sloState,
  sloStatus, sloSummaryText, splitTraceIds, hasTraceId, textResult, traceListState, tracePath, traceQuery, traceRowStatus, tracesHref,
  tracesPath, waterfallLayout, waterfallTicks, windowText,
  detailTabHref, healthNote, incidentRecommendations, sectionCollected, sectionCounter, sectionEmptyText, traceRequestText,
} from "./appsignals-model.js";
import {
  TRACE_ID, TRACE_ID_2, healthSignal, overviewNoCluster, overviewNoServices, overviewOk, overviewPartial, serviceDetail,
  slosNone, slosOk, traceDetail, tracesEmpty, tracesFault, appIncident, dbIncident,
} from "./appsignals-fixtures.js";
import { healthRuleText } from "./health-model.js";

const apiError = (message, status, code) => Object.assign(new Error(message), { status, code });

test("a value that was not collected is shown as 수집 없음, never as 0", () => {
  for (const v of [null, undefined, "", NaN, true]) {
    assert.equal(countText(v), NOT_COLLECTED);
    assert.equal(msText(v), NOT_COLLECTED);
    assert.equal(pctText(v), NOT_COLLECTED);
    assert.equal(healthValue(v, "ratio"), NOT_COLLECTED);
  }
  assert.equal(countText(0), "0");
  assert.equal(msText(0), "0 ms");
  assert.equal(pctText(0), "0%");
  assert.equal(countText(17820), "17,820");
  assert.equal(msText(212.4), "212 ms");
  assert.equal(msText(38), "38 ms");
  assert.equal(msText(9.34), "9.3 ms");
  assert.equal(msText(5012), "5.01 s");
});

test("golden signals keep measured zeros and mark failed metric sections as not collected", () => {
  const ok = goldenCells(overviewOk.services[0]);
  assert.deepEqual(ok, { requests: "17,820", p99: "212 ms", fault: "0", faultRate: "0%", error: "3", faulty: false });
  const faulty = goldenCells(overviewOk.services[1]);
  assert.equal(faulty.fault, "1,931");
  assert.equal(faulty.faultRate, "31.09%");
  assert.equal(faulty.faulty, true);
  const missing = goldenCells(overviewPartial.services[0]);
  assert.deepEqual(missing, { requests: NOT_COLLECTED, p99: NOT_COLLECTED, fault: NOT_COLLECTED, faultRate: NOT_COLLECTED,
    error: NOT_COLLECTED, faulty: false });
  // collected=false wins even when the server sent a number
  const flagged = goldenCells({ golden: { requests: 0, latency_p99_ms: 0, fault: 0, error: 0, fault_rate_pct: 0 },
    collected: { latency: false, fault: false, error: false } });
  assert.equal(flagged.requests, NOT_COLLECTED);
  assert.equal(flagged.fault, NOT_COLLECTED);
  assert.equal(goldenCells(undefined).requests, NOT_COLLECTED);
});

test("SLO summary separates none, healthy and breaching", () => {
  assert.equal(sloSummaryText({ total: 2, breaching: 0 }), "2개 정상 범위");
  assert.equal(sloSummaryText({ total: 2, breaching: 1 }), "2개 중 위반 1");
  assert.equal(sloSummaryText({ total: 0, breaching: 0 }), "없음");
  assert.equal(sloSummaryText(null), NOT_COLLECTED);
});

test("overview states: loading, error, no cluster, no services, ok", () => {
  assert.equal(overviewState(null, null).kind, "loading");
  const failed = overviewState(null, apiError("GetMetricData: ThrottlingException", 502, "aws_error"));
  assert.equal(failed.kind, "error");
  assert.equal(failed.text, "GetMetricData: ThrottlingException");
  assert.equal(failed.retry, true);

  const noCluster = overviewState(overviewNoCluster, null);
  assert.equal(noCluster.kind, "no_cluster");
  assert.equal(noCluster.title, "모니터링 클러스터가 선택되지 않았습니다");
  assert.equal(noCluster.body.length, 3);

  const noServices = overviewState(overviewNoServices, null);
  assert.equal(noServices.kind, "no_services");
  assert.equal(noServices.title, "아직 보고된 서비스가 없습니다 (3개 중 0개)");
  assert.equal(noServices.body.length, 3);
  assert.match(noServices.body.join(" "), /애드온/);
  assert.match(noServices.body.join(" "), /어노테이션/);
  assert.match(noServices.body.join(" "), /트래픽/);
  assert.equal(overviewState({ state: "no_services", services: [], expected: [] }, null).title, "아직 보고된 서비스가 없습니다");

  const ok = overviewState(overviewOk, null);
  assert.equal(ok.kind, "ok");
  assert.equal(expectedText(ok), "조사 대상 서비스 3개 모두 보고됨");
  const partial = overviewState({ ...overviewOk, expected: [{ service: "order-api", reported: true }, { service: "payment-service", reported: false }] }, null);
  assert.equal(expectedText(partial), "조사 대상 서비스 2개 중 1개 보고됨 · 아직 없음: payment-service");
  // 조사 대상 서비스를 등록하지 않은 콘솔(기본값): 보고된 서비스는 그대로 보이고 "N개 중" 문구는 붙지 않는다
  const unconfigured = overviewState({ ...overviewOk, expected: [] }, null);
  assert.deepEqual([unconfigured.kind, unconfigured.expected, expectedText(unconfigured)], ["ok", 0, ""]);
  // a stale copy stays visible when a refresh fails
  assert.equal(overviewState(overviewOk, apiError("x", 500, "internal")).kind, "ok");
  assert.equal(windowText(overviewOk.window), "최근 60분 · 1분 단위");
});

test("a console server without the appsignals module is named as such, not as a missing service", () => {
  // 알 수 없는 경로의 404 에는 code 가 없다. 이 모듈의 404 (code=not_found) 와 구분한다
  const unknownPath = apiError("not found", 404, undefined);
  assert.equal(moduleMissing(unknownPath), true);
  assert.deepEqual(overviewState(null, unknownPath), { kind: "error", code: "module_missing", text: MODULE_MISSING_TEXT, retry: true });
  assert.equal(overviewState(null, apiError("AI 에이전트가 아직 구성되지 않았습니다.", 503, "agent_unavailable")).code, "module_missing");
  assert.equal(moduleMissing(apiError("찾을 수 없습니다", 404, "not_found")), false);
  assert.equal(moduleMissing(apiError("x", 500, "internal")), false);
  assert.equal(moduleMissing(null), false);
  assert.equal(overviewState(null, apiError("x", 500, "internal")).text, INTERNAL_ERROR_TEXT);
});

test("internal errors never show a detail text; other codes show the server's fixed text", () => {
  assert.deepEqual(errorView(apiError("Traceback … role/secret-name", 500, "internal")),
    { code: "internal", text: INTERNAL_ERROR_TEXT, retry: true });
  assert.equal(errorView(apiError("", 503, "agent_unavailable")).text, AGENT_UNAVAILABLE_TEXT);
  assert.equal(errorView(apiError("찾을 수 없습니다", 404, "not_found")).retry, false);
  assert.equal(errorView(apiError("minutes 는 15, 30, 60, 180 중 하나입니다", 400, "bad_request")).retry, false);
  assert.equal(errorView(apiError("콘솔과의 연결이 끊겼습니다.", 0)).retry, true);
  assert.equal(errorView(null), null);
  assert.equal(investigateError(apiError("x", 500, "internal")), INTERNAL_ERROR_TEXT);
});

test("failed sections are named, with the AWS operation and code only", () => {
  assert.deepEqual(sectionErrors(overviewPartial.errors),
    [{ scope: "metrics", label: "지표", detail: "GetMetricData: ThrottlingException" }]);
  assert.equal(sectionErrors([{ scope: "slo_budget", error: "x" }])[0].label, "SLO 오류 예산");
  assert.equal(sectionErrors([{ scope: "new_scope", error: "x" }])[0].label, "new_scope");
  assert.deepEqual(sectionErrors(undefined), []);
});

test("SLO states and labels", () => {
  assert.equal(sloState(null, null).kind, "loading");
  assert.equal(sloState(slosNone, null).kind, "none");
  assert.equal(sloState(slosNone, null).title, SLO_EMPTY_TEXT);
  assert.equal(sloState({ state: "no_cluster", slos: [], errors: [] }, null).kind, "no_cluster");
  assert.equal(sloState(slosOk, null).kind, "ok");
  assert.deepEqual(sloStatus("BREACHED"), { type: "error", label: "위반" });
  assert.deepEqual(sloStatus("INSUFFICIENT_DATA"), { type: "pending", label: "데이터 부족" });
  assert.deepEqual(sloStatus("NEW_STATE"), { type: "info", label: "NEW_STATE" });
  // 상태 없음은 정상이 아니다
  for (const missing of [null, undefined, ""]) assert.deepEqual(sloStatus(missing), { type: "pending", label: "확인 불가" });
  assert.equal(sloGoalText(slosOk.slos[0]), "지연 ≤ 1,000 ms");
  assert.equal(sloGoalText(slosOk.slos[1]), "가용성");
  assert.equal(sloGoalText({ kind: "availability", threshold: 99, unit: "%" }), "가용성");      // 임계는 지연 SLO 에만 붙인다
  assert.equal(sloGoalText({ kind: null, threshold: null }), "-");
  assert.equal(pctText(slosOk.slos[2].attainment_pct), NOT_COLLECTED);
});

test("API paths only carry validated values", () => {
  assert.equal(overviewPath(60), "/api/appsignals/overview?minutes=60");
  assert.equal(overviewPath(7), "/api/appsignals/overview?minutes=60");
  assert.equal(servicePath("order-api", 180), "/api/appsignals/services/order-api?minutes=180");
  assert.equal(servicePath("../x"), null);
  assert.equal(healthPath("order-api"), "/api/appsignals/services/order-api/health");
  assert.equal(healthPath("a b"), null);
  assert.equal(tracePath(TRACE_ID), `/api/appsignals/traces/${TRACE_ID}`);
  assert.equal(tracePath("1-xyz"), null);
  assert.equal(tracesPath({ service: "order-api", minutes: 30, filter: "fault" }),
    "/api/appsignals/traces?service=order-api&minutes=30&filter=fault");
  assert.equal(tracesPath({ service: "order-api", minutes: 31, filter: "annotation[x] = 1" }),
    "/api/appsignals/traces?service=order-api&minutes=30&filter=all");
  assert.equal(tracesPath({ service: "" }), null);
});

test("trace tab query: defaults and rejection of anything outside the enums", () => {
  assert.deepEqual(traceQuery("#/appsignals/traces"), { service: "", filter: "all", minutes: 30 });
  assert.deepEqual(traceQuery("#/appsignals/traces?service=order-api&filter=fault&minutes=60"),
    { service: "order-api", filter: "fault", minutes: 60 });
  assert.deepEqual(traceQuery("#/appsignals/traces?service=a%20b&filter=%7Bfault%7D&minutes=1"),
    { service: "", filter: "all", minutes: 30 });
  assert.deepEqual(traceQuery("#/appsignals/traces?service=%E0%A4%A"), { service: "", filter: "all", minutes: 30 });
  assert.equal(tracesHref({ service: "order-api", filter: "fault" }), "#/appsignals/traces?service=order-api&filter=fault");
  assert.equal(tracesHref({ service: "order-api" }), "#/appsignals/traces?service=order-api");
  assert.equal(tracesHref({ service: "a b", filter: "x" }), "#/appsignals/traces");
});

test("trace list: empty text names sampling; rows are classified by fault, then error", () => {
  assert.equal(traceListState(null, null).kind, "loading");
  const empty = traceListState(tracesEmpty, null);
  assert.equal(empty.kind, "empty");
  assert.equal(empty.title, TRACE_EMPTY_TEXT);
  const ok = traceListState(tracesFault, null);
  assert.equal(ok.kind, "ok");
  assert.equal(ok.summary, "살핀 트레이스 212건 · 5xx 37 · 4xx 2");
  assert.equal(ok.notes.length, 1);
  assert.equal(traceListState({ ...tracesFault, scan_complete: false }, null).notes.length, 2);
  assert.equal(traceRowStatus(tracesFault.traces[0]).type, "error");
  assert.equal(traceRowStatus(tracesFault.traces[1]).type, "warning");
  assert.equal(traceRowStatus({ fault: false, error: false }).type, "success");
});

test("waterfall layout: parent before child, offsets and widths on the 0..1000 scale", () => {
  const layout = waterfallLayout(traceDetail);
  assert.deepEqual(layout.rows.map((r) => r.id), ["s1", "s2", "s4", "s5", "s6"]);
  assert.deepEqual(layout.rows.map((r) => r.depth), [0, 1, 1, 2, 3]);
  assert.equal(layout.totalMs, 5012);
  assert.equal(layout.totalText, "5.01 s");
  const [root, mysql, client, , mssql] = layout.rows;
  assert.deepEqual([root.x, root.w], [0, 1000]);
  assert.deepEqual([mysql.x, mysql.w], [2, 4]);          // 9 ms of 5,012 ms: drawn at the minimum width, never invisible
  assert.equal(client.x, Math.round((31 / 5012) * 1000));
  assert.equal(client.w, Math.round((4978 / 5012) * 1000));
  assert.equal(mssql.status, "fault");
  assert.equal(mssql.kindLabel, "DB 호출");
  assert.equal(mssql.sql, "UPDATE accounts SET balance = balance + @amount …");
  assert.equal(mysql.status, "ok");
  for (const r of layout.rows) assert.ok(r.x >= 0 && r.x + r.w <= 1000, `${r.id} stays inside the scale`);
  assert.deepEqual(layout.rows.map((r) => r.serviceChanged), [true, false, false, true, false]);
  assert.deepEqual(layout.services, ["order-api", "payment-service"]);
  assert.equal(layout.faults, 4);
  assert.deepEqual(waterfallTicks(5012).map((t) => t.x), [0, 250, 500, 750, 1000]);
});

test("waterfall layout survives unordered input, orphans, cycles, missing durations and empty traces", () => {
  const shuffled = waterfallLayout({ ...traceDetail, spans: [...traceDetail.spans].reverse() });
  assert.deepEqual(shuffled.rows.map((r) => r.id), ["s1", "s2", "s4", "s5", "s6"]);
  const odd = waterfallLayout({ duration_ms: null, truncated: true, spans: [
    { id: "a", parent: "missing", service: "x", name: "orphan", kind: "server", start_offset_ms: 5, duration_ms: null },
    { id: "b", parent: "c", service: "x", name: "loop-1", kind: "local", start_offset_ms: 0, duration_ms: 10 },
    { id: "c", parent: "b", service: "x", name: "loop-2", kind: "local", start_offset_ms: 1, duration_ms: 20 },
  ] });
  assert.equal(odd.rows.length, 3);
  assert.equal(odd.truncated, true);
  assert.equal(odd.rows.find((r) => r.id === "a").durationText, NOT_COLLECTED);
  assert.equal(odd.totalMs, 21);
  const empty = waterfallLayout({ trace_id: TRACE_ID, spans: [] });
  assert.deepEqual(empty.rows, []);
  assert.equal(empty.totalText, NOT_COLLECTED);
  assert.deepEqual(waterfallLayout(null).rows, []);
});

test("dependency map: callers left of callees, service nodes link to their detail page", () => {
  const layout = mapLayout(serviceDetail.map);
  const by = Object.fromEntries(layout.nodes.map((n) => [n.id, n]));
  assert.ok(by["order-api"].x < by["payment-service"].x);
  assert.equal(by["payment-service"].x, by["example-mysql-cluster.rds"].x);
  assert.notEqual(by["payment-service"].y, by["example-mysql-cluster.rds"].y);
  assert.equal(by["order-api"].href, "#/appsignals/service/order-api");
  assert.equal(by["example-mysql-cluster.rds"].href, null);
  assert.equal(layout.edges.length, 2);
  assert.ok(layout.edges.every((e) => !e.faulty && e.d.startsWith("M")));
  assert.ok(layout.width > 0 && layout.height > 0);
  assert.deepEqual(mapLayout(null).nodes, []);
  assert.deepEqual(mapLayout({ nodes: [], edges: [] }).edges, []);
});

test("dependency map: merge per-service maps, tolerate cycles and edges to unknown nodes", () => {
  const merged = mergeMaps([serviceDetail.map, {
    nodes: [{ id: "payment-service", kind: "service" }, { id: "example-sqlserver.rds", kind: "database" }, { id: "order-api", kind: "other" }],
    edges: [{ from: "payment-service", to: "example-sqlserver.rds", calls: 6210, fault: 1931 },
      { from: "order-api", to: "payment-service", calls: 1, fault: 0 }, { from: "payment-service", to: "ghost", calls: 1, fault: 0 }],
  }, null]);
  assert.equal(merged.nodes.length, 5);
  assert.equal(merged.nodes.find((n) => n.id === "order-api").kind, "service");
  assert.equal(merged.edges.length, 4);
  assert.equal(merged.edges.find((e) => e.to === "payment-service").calls, 6210);    // the first report wins, no double counting
  const layout = mapLayout(merged);
  const x = Object.fromEntries(layout.nodes.map((n) => [n.id, n.x]));
  assert.ok(x["order-api"] < x["payment-service"] && x["payment-service"] < x["example-sqlserver.rds"]);
  assert.equal(layout.edges.find((e) => e.to === "example-sqlserver.rds").faulty, true);
  const cyclic = mapLayout({ nodes: [{ id: "a", kind: "service" }, { id: "b", kind: "service" }],
    edges: [{ from: "a", to: "b" }, { from: "b", to: "a" }, { from: "a", to: "a" }] });
  assert.equal(cyclic.nodes.length, 2);
  assert.equal(cyclic.edges.length, 2);
});

test("health rows: abnormal first, ratio shown as percent, unknown is not a value", () => {
  assert.deepEqual(healthRows(healthSignal).map((r) => r.status), ["ABNORMAL", "ABNORMAL", "UNKNOWN", "OK"]);
  assert.equal(healthValue(0.31, "ratio"), "31%");
  assert.equal(healthValue(5012, "ms"), "5.01 s");
  assert.equal(healthValue(298, "count"), "298");
  // ABNORMAL 기준은 DB 대상 화면과 같은 함수(health-model.js)로 읽는다
  assert.equal(healthRuleText(healthSignal.checks[0]), "≥ 5%");
  assert.equal(healthRuleText(healthSignal.checks[1]), "≥ 1,000");
  assert.equal(healthRuleText({}), "-");
  assert.deepEqual(healthRows(null), []);
});

test("investigate: request body carries only service, symptom and incident_time; blockers and outcomes", () => {
  assert.deepEqual(investigateBody("order-api", "  주문이 느립니다 "), { service: "order-api", symptom: "주문이 느립니다", incident_time: "" });
  assert.deepEqual(Object.keys(investigateBody("order-api", "x")).sort(), ["incident_time", "service", "symptom"]);
  assert.equal(investigateBlocker({ ready: true }), "");
  assert.equal(investigateBlocker({ ready: false }), AGENT_UNAVAILABLE_TEXT);
  assert.equal(investigateBlocker({ ready: false, agentError: "AI service is not deployed" }),
    "AI 조사 서비스 연결을 확인하세요. AI 스택 배포 화면에서 상태를 확인하세요.");
  assert.equal(investigateBlocker({ ready: false, deploymentPending: true, agentError: "ENV_NAME 오류" }),
    "AI 스택 배포(4장)가 끝나면 연결됩니다. 진행 상황은 AI 스택 배포 화면에서 확인하세요.");
  assert.equal(investigateBlocker({ ready: false, agentError: "ENV_NAME 오류" }),
    "AI 조사 서비스 연결을 확인하세요. AI 스택 배포 화면에서 상태를 확인하세요.");
  assert.equal(investigateBlocker({ ready: false, agentError: "권한 없음" }),
    "AI 조사 서비스 연결을 확인하세요. AI 스택 배포 화면에서 상태를 확인하세요.");
  assert.doesNotMatch(NOT_REGISTERED_TEXT, /app_services\.json|ai-agent/);
  assert.match(investigateBlocker({ ready: true, investigable: false }), /서비스 조사 대상을 별도로 등록/);
  // 통합 콘솔에서 등록하는 곳(AI 스택 배포의 서비스 조사)을 먼저 알려 준다
  assert.match(investigateBlocker({ ready: true, investigable: false }), /AI 스택 배포.*서비스 조사/);
  assert.equal(investigateBlocker({ ready: true, busy: true }), "요청을 처리 중입니다.");

  const started = investigateResult({ incident_id: "INC-20261118T015700Z-1a2b3c4d", outcome: "STARTED", target_id: "svc-order-api" });
  assert.equal(started.href, "#/incident/INC-20261118T015700Z-1a2b3c4d");
  assert.equal(started.type, "success");
  assert.equal(started.message, "조사를 시작했습니다");
  assert.equal(investigateResult({ outcome: "MERGED", incident_id: "INC-20261118T015700Z-1a2b3c4d" }).type, "info");
  assert.equal(investigateResult({ outcome: "PENDING" }).href, "#/investigations");
  assert.throws(() => investigateResult({ outcome: "REJECTED", error: "WINDOW_INVALID", message: "시각 형식 오류" }), /시각 형식 오류/);
  const notReady = "워크플로가 애플리케이션 대상을 아직 지원하지 않습니다. APP_SIGNALS_ENVIRONMENT 를 설정해 워크플로를 다시 빌드·배포하세요.";
  assert.equal(investigateError(apiError(notReady, 409, "workflow_not_ready")), notReady);
  assert.equal(investigateError(apiError("", 503, "agent_unavailable")), AGENT_UNAVAILABLE_TEXT);
});

test("trace ids inside text are found; hex inside longer tokens and other ids are left alone", () => {
  assert.deepEqual(splitTraceIds(`fault 트레이스 ${TRACE_ID} 와 ${TRACE_ID_2}.`),
    ["fault 트레이스 ", { traceId: TRACE_ID }, " 와 ", { traceId: TRACE_ID_2 }, "."]);
  assert.deepEqual(splitTraceIds(TRACE_ID), [{ traceId: TRACE_ID }]);
  assert.deepEqual(splitTraceIds(`"trace_id":"${TRACE_ID}"`), ['"trace_id":"', { traceId: TRACE_ID }, '"']);
  const plain = "n_dead_tup 1200000, xid 0123456789abcdef01234567";
  assert.deepEqual(splitTraceIds(plain), [plain]);
  for (const other of [`x${TRACE_ID}`, `${TRACE_ID}0`, `a-${TRACE_ID}`, "1-691bd0a4-0123456789abcdef0123456", "1-691BD0A4-0123456789ABCDEF01234567",
    "INC-20261118T015700Z-1a2b3c4d"]) {
    assert.deepEqual(splitTraceIds(other), [other], other);
    assert.equal(hasTraceId(other), false, other);
  }
  assert.equal(hasTraceId(`id ${TRACE_ID}`), true);
  assert.equal(hasTraceId(`id ${TRACE_ID}`), true);           // repeated calls give the same answer (no regex state leaks)
  for (const value of [null, undefined, "", 5]) assert.deepEqual(splitTraceIds(value), [value]);
});

test("text results: first 4,000 characters, rest behind 더 보기", () => {
  const short = textResult("Recent Values:\n11/18 01:53 61");
  assert.deepEqual(short, { text: "Recent Values:\n11/18 01:53 61", more: false, hidden: 0, total: 29 });
  const long = "a".repeat(4000) + "b".repeat(1500);
  const cut = textResult(long);
  assert.deepEqual([cut.text.length, cut.more, cut.hidden, cut.total], [4000, true, 1500, 5500]);
  assert.ok(!cut.text.includes("b"));
  assert.equal(textResult(long, true).text.length, 5500);
  assert.equal(textResult(null).text, "");
  assert.equal(textResult(undefined).more, false);
});

test("a 404 without a code means the route itself is missing, never 'service/trace not found'", () => {
  // server.py 의 알 수 없는 경로: 404 {"error": "not found"} (code 없음). 이 모듈의 404 는 code=not_found
  const unknownPath = apiError("not found", 404, undefined);
  assert.deepEqual(errorView(unknownPath), { code: "module_missing", text: MODULE_MISSING_TEXT, retry: true });
  assert.equal(investigateError(unknownPath), MODULE_MISSING_TEXT);
  assert.equal(sloState(null, unknownPath).text, MODULE_MISSING_TEXT);
  assert.equal(traceListState(null, unknownPath).code, "module_missing");
  const own = errorView(apiError("찾을 수 없습니다", 404, "not_found"));
  assert.deepEqual(own, { code: "not_found", text: "찾을 수 없습니다", retry: false });
  // 조사 시작(POST)의 agent_unavailable 은 "AI 스택 없음" 그대로다 (모듈 없음으로 바꾸지 않는다)
  assert.equal(errorView(apiError("AI 에이전트가 아직 구성되지 않았습니다.", 503, "agent_unavailable")).code, "agent_unavailable");
});

test("a failed section (null) is 'not collected', an empty list is 'none'", () => {
  assert.equal(sectionCollected([]), true);
  for (const failed of [null, undefined]) {
    assert.equal(sectionCollected(failed), false);
    assert.equal(sectionCounter(failed), `(${NOT_COLLECTED})`);
    const text = sectionEmptyText(failed, "보고된 오퍼레이션이 없습니다", "오퍼레이션 목록을");
    assert.match(text, /오퍼레이션 목록을 불러오지 못했습니다 \(수집 없음\)/);
    assert.doesNotMatch(text, /보고된 오퍼레이션이 없습니다/);
  }
  assert.equal(sectionCounter([]), "(0)");
  assert.equal(sectionCounter([1, 2]), "(2)");
  assert.equal(sectionEmptyText([], "보고된 오퍼레이션이 없습니다", "오퍼레이션 목록을"), "보고된 오퍼레이션이 없습니다");
});

test("an UNKNOWN health row says why: no data, stale, or a failed query (operation and code only)", () => {
  const row = (note, status = "UNKNOWN") => ({ id: "HC-APP-FAULT", status, note });
  assert.equal(healthNote(row("no_data: CloudWatch 데이터포인트 없음")), "데이터포인트 없음");
  assert.equal(healthNote(row("stale: 최신 데이터포인트 742초 전")), "최신 데이터포인트 742초 전");
  assert.equal(healthNote(row("query_error: GetMetricData: ThrottlingException")), "조회 실패: GetMetricData: ThrottlingException");
  assert.equal(healthNote(row("check_error: 이 화면이 지원하지 않는 점검 종류")), "이 화면이 지원하지 않는 점검 종류");
  assert.equal(healthNote(row("something else")), "something else");
  assert.equal(healthNote(row("x".repeat(500))).length, 200);
  // 판정이 난 항목의 note 는 기준 문구와 겹치므로 붙이지 않는다
  assert.equal(healthNote(row("임계 >= 0.05", "ABNORMAL")), "");
  assert.equal(healthNote(row("최신 데이터포인트 40초 전", "OK")), "");
  for (const none of [row(""), row(null), null, undefined]) assert.equal(healthNote(none), "");
});

test("trace request text tolerates missing values", () => {
  assert.equal(traceRequestText({ method: "POST", status: 502, path: "/orders" }), "POST /orders");
  assert.equal(traceRequestText({ method: "GET", path: null }), "GET");
  for (const none of [{ method: null, status: null, path: null }, {}, null, undefined]) assert.equal(traceRequestText(none), "");
});

test("the 권고 list exists only for an application incident without a plan; DB incidents never get it", () => {
  assert.deepEqual(incidentRecommendations(appIncident).map((r) => r.title), ["payment-service 의 SQL Server 잠금 확인"]);
  // 계획이 있으면 기존 완화계획 화면이 맡는다
  assert.deepEqual(incidentRecommendations({ ...appIncident, plan: { executable_steps: [] } }), []);
  // DB 조사는 판정 권고가 있어도 이 목록을 쓰지 않는다 (화면이 달라지지 않는다)
  const db = { ...dbIncident, inv: { recommendations: [{ title: "VACUUM", detail: "x", risk: "LOW" }] } };
  assert.deepEqual(incidentRecommendations(db), []);
  // 모양이 틀린 값으로 화면이 깨지지 않는다
  for (const bad of ["문자열", { title: "x" }, 5, null, undefined]) {
    assert.deepEqual(incidentRecommendations({ ...appIncident, inv: { recommendations: bad } }), []);
  }
  assert.deepEqual(incidentRecommendations({ ...appIncident, inv: { recommendations: [null, "x", ["y"], { title: "ok" }] } }), [{ title: "ok" }]);
  assert.deepEqual(incidentRecommendations({ ...appIncident, inv: undefined }), []);
  for (const none of [null, undefined, {}]) assert.deepEqual(incidentRecommendations(none), []);
});

test("on a detail page the already selected tab leads back to its list; on list pages nothing changes", () => {
  assert.equal(detailTabHref("service", "#/appsignals"), "#/appsignals");
  assert.equal(detailTabHref("trace", "#/appsignals/traces"), "#/appsignals/traces");
  // 다른 탭의 클릭은 탭 컴포넌트(onChange)가 처리한다 → 여기서는 아무것도 하지 않는다
  assert.equal(detailTabHref("service", "#/appsignals/traces"), null);
  assert.equal(detailTabHref("trace", "#/appsignals"), null);
  for (const sub of ["services", "dependencies", "slo", "traces", undefined]) {
    for (const href of ["#/appsignals", "#/appsignals/traces", "#/appsignals/slo", undefined, null]) assert.equal(detailTabHref(sub, href), null);
  }
  for (const href of [undefined, null, "", "javascript:alert(1)", "#/fleet"]) assert.equal(detailTabHref("service", href), null);
});
