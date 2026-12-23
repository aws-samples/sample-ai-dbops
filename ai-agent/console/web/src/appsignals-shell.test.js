// 애플리케이션 화면이 공통 셸·인시던트 화면에 붙는 부분의 검사:
//   1) 경로 해석, appsignals___ 접두사 정규화 (순수 함수)
//   2) 화면 조각을 예시 응답으로 실제로 그려 본다 (Vite 의 SSR 변환 + react-dom/server; 브라우저 없음).
//      §5.4 의 빈 화면·오류 화면, 인시던트 화면의 애플리케이션 분기, CSP(인라인 스타일 없음)
//   3) DB 인시던트는 이 기능 이전(BASE 커밋)과 같은 마크업으로 그려진다. git 이력이 없으면 건너뛴다.
import test, { after } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";
import { resolveRoute } from "./shell-model.js";
import {
  APPSIGNALS_ERROR_MARKER, appToolFailed, isAppSignalsTool, normalizeTool, observationTitle, observationsFor, resolveEvidence,
  stripToolPrefix,
} from "./investigation-model.js";
import { ENGINE_LABEL } from "./format.js";
import { filterInvestigations } from "./history-model.js";
import {
  APPSIGNALS_TABS, activeTab, isApplicationTarget, parseAppSignalsRoute, serviceHref, serviceOfTarget, targetHref, traceHref,
} from "./appsignals-model.js";
import * as fx from "./appsignals-fixtures.js";

const SRC = dirname(fileURLToPath(import.meta.url));
const WEB = dirname(SRC);
const BASE = "7be0d31";          // 이 기능을 넣기 전 커밋 (DB 화면 비교 기준)
const NEW_FILES = ["pages/AppSignals.jsx", ...["ServiceTable", "ServiceDetail", "DependencyMap", "SloTable", "TraceList", "TraceWaterfall"].map((n) => `components/appsignals/${n}.jsx`)];

// ───────────────────────── 1) 경로 ─────────────────────────

test("application routes resolve to the agent module and keep one navigation entry active", () => {
  const expected = {
    "#/appsignals": ["services", null], "#/appsignals/dependencies": ["dependencies", null], "#/appsignals/slo": ["slo", null],
    "#/appsignals/traces": ["traces", null],
    "#/appsignals/service/order-api": ["service", "order-api"], [`#/appsignals/trace/${fx.TRACE_ID}`]: ["trace", fx.TRACE_ID],
  };
  for (const [hash, [sub, id]] of Object.entries(expected)) {
    assert.deepEqual(resolveRoute(hash), { module: "agent", page: "appsignals", sub, id, hash, activeHref: "#/appsignals" }, hash);
  }
  const deep = "#/appsignals/traces?service=order-api&filter=fault";
  assert.deepEqual(resolveRoute(deep), { module: "agent", page: "appsignals", sub: "traces", id: null, hash: deep, activeHref: "#/appsignals" });
  assert.deepEqual(APPSIGNALS_TABS.map((t) => resolveRoute(t.href).sub), ["services", "dependencies", "slo", "traces"]);
  assert.deepEqual(APPSIGNALS_TABS.map((t) => t.label), ["서비스", "의존성", "SLO", "트레이스"]);
  assert.deepEqual(["services", "service", "dependencies", "slo", "traces", "trace", "scenarios", "x"].map(activeTab),
    ["services", "services", "dependencies", "slo", "traces", "traces", "services", "services"]);
  // 장애 시나리오 탭은 없다: 그 주소는 존재하지 않는 화면이다
  assert.equal(resolveRoute("#/appsignals/scenarios").page, "unknown");
});

test("malformed application routes are unknown, never another screen", () => {
  for (const hash of ["#/appsignals/", "#/appsignals/unknown", "#/appsignals/service", "#/appsignals/service/", "#/appsignals/service/a b",
    "#/appsignals/service/a/b", `#/appsignals/service/${"a".repeat(64)}`, "#/appsignals/trace/1-xyz", "#/appsignals/trace/",
    `#/appsignals/trace/${fx.TRACE_ID}/x`, `#/appsignals/trace/${fx.TRACE_ID.toUpperCase()}`, "#/appsignals/slo/x", "#/appsignals?x=1",
    "#/appsignals/slo?x=1", "#/appsignals/service/order-api?x=1", "#/appsignalsx", "#/appsignal"]) {
    assert.equal(resolveRoute(hash).module, "unknown", hash);
  }
  assert.equal(parseAppSignalsRoute("#/fleet"), null);
  assert.equal(parseAppSignalsRoute(""), null);
});

test("the existing AI routes are resolved exactly as before", () => {
  const id = "INC-20261117T023456Z-abcdef12";
  assert.deepEqual(resolveRoute(`#/incident/${id}`), { module: "agent", page: "incident", id, hash: `#/incident/${id}`, activeHref: "#/investigations" });
  assert.deepEqual(resolveRoute("#/fleet/example-postgresql-cluster"),
    { module: "agent", page: "health", id: "example-postgresql-cluster", hash: "#/fleet/example-postgresql-cluster", activeHref: "#/fleet" });
  for (const hash of ["#/investigations", "#/fleet"]) {
    assert.deepEqual(resolveRoute(hash), { module: "agent", page: hash.slice(2), hash, activeHref: hash });
  }
  for (const hash of ["#/prevention", "#/lab"]) {      // 없어진 화면
    assert.equal(resolveRoute(hash).page, "unknown", hash);
  }
  assert.deepEqual(resolveRoute("#/new"), { module: "agent", page: "new", hash: "#/new", activeHref: "#/investigations" });
  // svc-… 은 대상 DB 화면의 경로 형식에는 맞지만, 화면은 그 경로로 보내지 않는다 (아래 targetHref)
  assert.equal(resolveRoute("#/home").module, "home");
});

test("navigation and the AI-stack condition are wired in App.jsx", () => {
  const app = readFileSync(join(SRC, "App.jsx"), "utf8");
  const links = [...app.matchAll(/\{ type: "link", text: t\("([^"]+)"\), href: "(#\/[a-z]+)" \}/g)].map((m) => [m[1], m[2]]);
  const agent = links.filter(([, href]) => ["#/investigations", "#/fleet", "#/appsignals", "#/prevention", "#/lab"].includes(href));      // 뒤의 둘은 없어야 한다
  assert.deepEqual(agent, [["DB 인스턴스 조사", "#/investigations"], ["대상 DB", "#/fleet"],
    ["애플리케이션 (Application Signals)", "#/appsignals"]]);
  assert.match(app, /else if \(!capability\.ready && route\.page !== "appsignals"\) content = <ModuleUnavailable/);
  assert.match(app, /else if \(route\.page === "appsignals"\) content = <AppSignals /);
  // 모듈 연결 전 분기(설치·중앙)보다 뒤, 기본(조사 목록) 분기보다 앞
  assert.ok(app.indexOf('route.page === "appsignals") content') < app.indexOf("else content = <Investigations />"));
});

// ───────────────────────── 1) 접두사 정규화 ─────────────────────────

test("appsignals___ is stripped like diag___ in every form the model cites a tool", () => {
  for (const [raw, name] of [
    ["appsignals___find_traces", "find_traces"], ["find_traces", "find_traces"], ["appsignals___get_xray_trace(1-691bd0a4…)", "get_xray_trace"],
    ["already_observed: appsignals___find_traces", "find_traces"], ["  appsignals___query_service_metrics (payment-service, Fault)", "query_service_metrics"],
    ["diag___get_pg_stat_activity", "get_pg_stat_activity"], ["get_pg_stat_activity(limit)", "get_pg_stat_activity"],
    ["already_observed:diag___get_top_sql", "get_top_sql"], ["HC-APP-FAULT-RATE", "HC-APP-FAULT-RATE"], ["", ""],
  ]) assert.equal(normalizeTool(raw), name, raw);
  assert.equal(stripToolPrefix("appsignals___find_traces"), "find_traces");
  assert.equal(stripToolPrefix("diag___get_top_sql"), "get_top_sql");
  assert.equal(stripToolPrefix(undefined), "");
  // 접두사는 맨 앞에서 한 번만. 이름 안쪽이나 두 번째 접두사는 건드리지 않는다
  assert.equal(stripToolPrefix("x_appsignals___y"), "x_appsignals___y");
  assert.equal(stripToolPrefix("diag___appsignals___x"), "appsignals___x");
  assert.equal(isAppSignalsTool("appsignals___find_traces"), true);
  assert.equal(isAppSignalsTool("already_observed: appsignals___find_traces"), true);
  for (const other of ["find_traces", "diag___get_top_sql", "", null, undefined]) assert.equal(isAppSignalsTool(other), false);
});

test("evidence binds to appsignals calls cited bare or with the prefix, and skips failed calls", () => {
  const progress = fx.appIncident.progress;
  for (const tool of ["appsignals___get_xray_trace", "get_xray_trace", "appsignals___get_xray_trace(2 ids)"]) {
    const found = resolveEvidence({ tool }, "H1", progress);
    assert.equal(found.kind, "related", tool);
    assert.deepEqual(found.calls.map((c) => c.sk), ["PROGRESS#tooluse_a2"]);
  }
  // 가설 생성 단계의 조회는 검증 세션에 같은 도구 호출이 없을 때 쓴다
  assert.deepEqual(resolveEvidence({ tool: "find_traces" }, "H1", progress).calls.map((c) => c.phase), ["hypothesize"]);
  // 실패 표식이 있는 호출은 근거 원본이 아니다: 성공한 호출 한 건만 남는다
  const metrics = resolveEvidence({ tool: "appsignals___query_service_metrics" }, "H1", progress);
  assert.deepEqual(metrics.calls.map((c) => c.sk), ["PROGRESS#tooluse_a3"]);
  const failed = progress.find((p) => p.sk === "PROGRESS#tooluse_a4");
  assert.equal(appToolFailed(failed), true);
  assert.equal(resolveEvidence({ tool: "query_service_metrics", tool_use_id: "tooluse_a4" }, "H1", progress).kind, "missing");
  assert.equal(resolveEvidence({ tool: "query_service_metrics", tool_use_id: "tooluse_a3" }, "H1", progress).kind, "exact");
  assert.equal(resolveEvidence({ tool: "HC-APP-FAULT-RATE" }, "H1", progress).kind, "context");
  const observations = observationsFor({ id: "H1", evidence_for: [{ tool: "appsignals___get_xray_trace", observation: "x" }] }, progress);
  assert.equal(observations[0].source.calls.length, 1);
});

test("the failure marker only concerns appsignals rows; DB rows are judged as before", () => {
  const preview = `{"note":"${APPSIGNALS_ERROR_MARKER} quoted inside a DB tool result"}`;
  const db = { sk: "PROGRESS#d1", tool: "diag___get_pg_settings", phase: "verify-h1", status: "done", result_preview: preview };
  assert.equal(appToolFailed(db), false);
  assert.equal(resolveEvidence({ tool: "get_pg_settings" }, "H1", [db]).kind, "related");
  assert.equal(appToolFailed({ tool: "appsignals___find_traces", result_preview: "ok" }), false);
  assert.equal(appToolFailed({ tool: "appsignals___find_traces" }), false);
  assert.equal(appToolFailed(null), false);
});

test("observation titles for metric, endpoint and trace tools; DB titles unchanged", () => {
  assert.equal(observationTitle({ tool: "appsignals___find_traces" }), "트레이스에서 확인한 호출 경로와 구간");
  assert.equal(observationTitle({ tool: "get_xray_trace(1-…)" }), "트레이스에서 확인한 호출 경로와 구간");
  assert.equal(observationTitle({ tool: "appsignals___query_service_metrics" }), "서비스 지표(지연·오류) 변화");
  assert.equal(observationTitle({ tool: "appsignals___get_endpoint_performance" }), "오퍼레이션별 요청·오류·지연");
  // 관찰 문장에 CPU 가 나와도 도구 종류가 먼저다
  assert.equal(observationTitle({ tool: "appsignals___query_service_metrics", observation: "CPU 사용률과 무관하게 Fault 상승" }), "서비스 지표(지연·오류) 변화");
  assert.equal(observationTitle({ tool: "appsignals___find_traces", title: "모델이 붙인 제목" }), "모델이 붙인 제목");
  for (const [tool, title] of [["diag___get_pg_autovacuum_status", "자동 정리 설정과 실행 상태"], ["explain_query", "쿼리 실행 계획"],
    ["get_pg_stat_activity", "실행 중인 세션과 쿼리"], ["get_mysql_lock_waits", "잠금과 대기 상태"], ["get_cloudwatch_metric", "장애 시간대의 지표 변화"],
    ["get_top_sql", "DB 부하를 많이 차지한 SQL"], ["something_else", "조회에서 확인한 내용"]]) {
    assert.equal(observationTitle({ tool }), title, tool);
  }
});

test("application incidents link to the service page and never to #/fleet/svc-…", () => {
  const app = { incident_id: "INC-20261118T015700Z-1a2b3c4d", target_id: "svc-order-api", engine: "application" };
  assert.equal(targetHref(app), "#/appsignals/service/order-api");
  assert.equal(resolveRoute(targetHref(app)).page, "appsignals");
  assert.equal(targetHref({ target_id: "svc-payment-service", engine: "application" }), "#/appsignals/service/payment-service");
  assert.equal(targetHref({ target_id: "svc-bad name", engine: "application" }), "#/appsignals");
  assert.equal(targetHref({ engine: "application" }), "#/appsignals");
  for (const t of [{ target_id: "svc-order-api", engine: "application" }, { target_id: "svc-x", kind: "app_service" }, fx.appTarget]) {
    assert.doesNotMatch(targetHref(t), /#\/fleet\//);
  }
  // DB 대상은 기존 그대로 (#/fleet/<target_id>)
  for (const db of [{ target_id: "example-postgresql-cluster", engine: "postgresql" }, { target_id: "example-valkey", engine: "valkey" },
    { target_id: "svc-looks-like-app", engine: "mysql" }, { target_id: undefined, engine: undefined }]) {
    assert.equal(targetHref(db), `#/fleet/${db.target_id}`);
  }
  assert.equal(isApplicationTarget(fx.appTarget), true);
  assert.equal(isApplicationTarget(fx.dbIncident.meta.target), false);
  assert.equal(isApplicationTarget(undefined), false);
  assert.equal(serviceOfTarget(fx.appTarget), "order-api");
  assert.equal(serviceOfTarget({ target_id: "svc-order-api" }), "order-api");
  assert.equal(serviceOfTarget({ target_id: "example-postgresql-cluster" }), "");
  assert.equal(serviceHref("order-api"), "#/appsignals/service/order-api");
  assert.equal(traceHref("javascript:alert(1)"), "#/appsignals/traces");
  assert.equal(ENGINE_LABEL.application, "애플리케이션");
  assert.equal(filterInvestigations([app], { query: "애플리케이션" }).length, 1);
});

// ───────────────────────── 2) 실제 렌더링 ─────────────────────────

const temporary = [];
function scratch(prefix) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), prefix)));
  temporary.push(dir);
  return dir;
}

// Vite 로 JSX·Cloudscape(CSS import 포함)를 Node 에서 읽을 수 있게 바꾼다. 빌드 산출물(dist)은 건드리지 않는다.
async function renderer(root) {
  const server = await createServer({
    configFile: false, root, cacheDir: scratch("appsignals-vite-"), logLevel: "silent", appType: "custom",
    esbuild: { jsx: "automatic" },
    server: { middlewareMode: true, hmr: false, watch: null, ws: false },
    optimizeDeps: { noDiscovery: true, include: [] },
    ssr: { noExternal: [/^@cloudscape-design\//] },
  });
  return {
    load: (path) => server.ssrLoadModule(path),
    close: () => server.close(),
  };
}

// react-dom/server 는 useLayoutEffect 경고를 console.error 로 낸다 (Cloudscape 내부). 그 경고만 가린다.
// quiet: 기존 화면을 이전 커밋과 비교할 때는 기존 코드가 내는 개발용 경고(key, Fragment)도 가린다 (양쪽에서 똑같이 난다).
function markup(component, props, { quiet = false } = {}) {
  const saved = [console.error, console.warn];
  console.error = (...args) => { if (!quiet && !String(args[0]).includes("useLayoutEffect")) saved[0](...args); };
  if (quiet) console.warn = () => {};
  try {
    return renderToStaticMarkup(createElement(component, props));
  } finally {
    [console.error, console.warn] = saved;
  }
}

const text = (html) => html.replace(/<[^>]+>/g, " ").replace(/&quot;/g, '"').replace(/&amp;/g, "&").replace(/&gt;/g, ">").replace(/&lt;/g, "<")
  .replace(/&#x27;/g, "'").replace(/\s+/g, " ");
const apiError = (message, status, code) => Object.assign(new Error(message), { status, code });
const noop = () => {};

const web = await renderer(WEB);
after(async () => {
  await web.close();
  for (const dir of temporary) rmSync(dir, { recursive: true, force: true });
});
const component = async (path, name = "default") => (await web.load(`/src/${path}`))[name];

test("services tab: no cluster, no services, partial failure, internal error, populated", async () => {
  const ServiceTable = await component("components/appsignals/ServiceTable.jsx");

  const noCluster = text(markup(ServiceTable, { overview: fx.overviewNoCluster }));
  assert.match(noCluster, /모니터링 클러스터가 선택되지 않았습니다/);
  assert.match(noCluster, /Application Signals 화면에 필요한 것/);
  assert.match(noCluster, /AWS 를 조회하지 않았습니다/);

  const noServices = text(markup(ServiceTable, { overview: fx.overviewNoServices, onRetry: noop }));
  assert.match(noServices, /아직 보고된 서비스가 없습니다 \(3개 중 0개\)/);
  for (const need of [/애드온/, /어노테이션/, /트래픽/]) assert.match(noServices, need);
  assert.match(noServices, /다시 확인/);

  const partial = text(markup(ServiceTable, { overview: fx.overviewPartial, onRetry: noop }));
  assert.match(partial, /일부 정보를 불러오지 못했습니다: 지표/);
  assert.match(partial, /GetMetricData: ThrottlingException/);
  assert.match(partial, /다시 시도/);
  assert.match(partial, /order-api/);                        // 나머지는 그대로 보인다
  assert.ok((partial.match(/수집 없음/g) || []).length >= 5);  // 요청 수, p99, 5xx, 5xx 비율, 4xx, 추이
  assert.doesNotMatch(partial, /17,820/);

  const internal = text(markup(ServiceTable, { overview: null, error: apiError("KeyError: 'secret detail'", 500, "internal"), onRetry: noop }));
  assert.match(internal, /요청을 처리하지 못했습니다/);
  assert.match(internal, /다시 시도/);
  assert.doesNotMatch(internal, /KeyError|secret detail/);

  const oldServer = text(markup(ServiceTable, { overview: null, error: apiError("not found", 404, undefined), onRetry: noop }));
  assert.match(oldServer, /이 콘솔 서버가 애플리케이션 화면 API\(\/api\/appsignals\)를 제공하지 않습니다/);
  assert.doesNotMatch(oldServer, /not found/);

  const html = markup(ServiceTable, { overview: fx.overviewOk, onRetry: noop, onMinutes: noop, onAuto: noop, auto: true, minutes: 60 });
  const ok = text(html);
  for (const cell of ["17,820", "212 ms", "5.01 s", "1,931", "31.09%", "2개 중 위반 1", "2개 정상 범위", "조사 가능", "eks:example-eks/shop",
    "조사 대상 서비스 3개 모두 보고됨", "최근 60분 · 1분 단위", "5xx 비율 = 5xx 합계 ÷ 요청 수", "트레이스는 샘플링되어 저장됩니다"]) assert.ok(ok.includes(cell), cell);
  // 서버 안내문에 5xx 비율의 정의가 있으면 한 번만 보인다
  const noted = text(markup(ServiceTable, { overview: { ...fx.overviewOk, notes: ["5xx 비율 = 5xx 합계 ÷ 요청 수 × 100 (조회 구간 전체)."] } }));
  assert.equal((noted.match(/5xx 비율 =/g) || []).length, 1);
  assert.match(html, /href="#\/appsignals\/service\/order-api"/);
  assert.match(html, /<svg class="spark"[^>]*aria-label="order-api p99 지연 추이"/);
  assert.doesNotMatch(ok, /수집 없음/);
  // 갱신 실패: 마지막 결과를 남기고 그 사실을 알린다
  const stale = text(markup(ServiceTable, { overview: fx.overviewOk, error: apiError("x", 502, "aws_error"), onRetry: noop }));
  assert.match(stale, /마지막으로 불러온 결과를 표시하고 있습니다/);
  assert.match(stale, /17,820/);
});

test("SLO and trace tabs: empty states, and a failed request without detail", async () => {
  const SloTable = await component("components/appsignals/SloTable.jsx");
  const none = text(markup(SloTable, { data: fx.slosNone, onRetry: noop }));
  assert.match(none, /SLO 가 없습니다\. SLO 는 오퍼레이션이 지표를 보고한 뒤에 만들 수 있습니다/);
  assert.doesNotMatch(none, /installer\/|\.yaml/);
  const slos = text(markup(SloTable, { data: fx.slosOk }));
  for (const cell of ["example-order-api-latency", "지연 ≤ 1,000 ms", "99.6%", "위반", "데이터 부족", "수집 없음", "rolling 1d"]) assert.ok(slos.includes(cell), cell);
  assert.doesNotMatch(slos, /arn:/);
  assert.match(text(markup(SloTable, { data: null, error: apiError("boom", 500, "internal") })), /요청을 처리하지 못했습니다/);

  const TraceList = await component("components/appsignals/TraceList.jsx");
  const props = { services: ["order-api", "payment-service"], service: "order-api", filter: "fault", minutes: 30, onChange: noop, onRetry: noop };
  const empty = text(markup(TraceList, { ...props, data: fx.tracesEmpty }));
  assert.match(empty, /저장된\(샘플링된\) 트레이스가 없습니다/);
  const html = markup(TraceList, { ...props, data: fx.tracesFault });
  assert.match(html, new RegExp(`href="#/appsignals/trace/${fx.TRACE_ID}"`));
  const rows = text(html);
  for (const cell of ["살핀 트레이스 212건 · 5xx 37 · 4xx 2", "POST /orders", "502", "5.01 s", "order-api > payment-service",
    "RequestError: Timeout: Request failed to complete in 5000ms", "장애 (5xx)", "오류 (4xx)", "느림 (1초 이상)", "전체"]) assert.ok(rows.includes(cell), cell);
  assert.match(text(markup(TraceList, { ...props, service: "", data: null })), /서비스를 선택하세요/);
  const failed = text(markup(TraceList, { ...props, data: null, error: apiError("GetTraceSummaries: ThrottlingException", 502, "aws_error") }));
  assert.match(failed, /GetTraceSummaries: ThrottlingException/);
});

test("trace waterfall: one bar per span, coloured by class, positioned by SVG attributes", async () => {
  const TraceWaterfall = await component("components/appsignals/TraceWaterfall.jsx");
  const html = markup(TraceWaterfall, { id: fx.TRACE_ID, trace: fx.traceDetail, onRetry: noop });
  const rects = [...html.matchAll(/<rect x="(\d+)" y="3" width="(\d+)" height="12" rx="2" class="([^"]+)"/g)].map((m) => [Number(m[1]), Number(m[2]), m[3]]);
  assert.equal(rects.length, 5);
  assert.deepEqual(rects[0], [0, 1000, "as-wf-rect kind-server fault"]);
  assert.deepEqual(rects[1], [2, 4, "as-wf-rect kind-db"]);
  assert.equal(rects[4][2], "as-wf-rect kind-db fault");
  assert.match(html, /class="as-wf-name as-wf-d3"/);
  const shown = text(html);
  for (const cell of [fx.TRACE_ID, "전체 5.01 s · 구간 5개 · 5xx 구간 4개", "payment-service:8080", "HTTP 502", "UPDATE accounts SET balance = balance + @amount …",
    "RequestError: Timeout …", "DB 호출", "원격 호출"]) assert.ok(shown.includes(cell), cell);
  assert.match(html, /href="#\/appsignals\/service\/payment-service"/);

  const missing = text(markup(TraceWaterfall, { id: fx.TRACE_ID, trace: null, error: apiError("찾을 수 없습니다", 404, "not_found") }));
  assert.match(missing, /이 트레이스를 열 수 없습니다/);
  const truncated = text(markup(TraceWaterfall, { id: fx.TRACE_ID, trace: { ...fx.traceDetail, truncated: true } }));
  assert.match(truncated, /앞의 5개만 표시했습니다/);
});

test("service detail: data without the AI stacks, 조사 시작 disabled with the agent-unavailable text", async () => {
  const ServiceDetail = await component("components/appsignals/ServiceDetail.jsx");
  const props = { name: "order-api", detail: fx.serviceDetail, health: fx.healthSignal, onRetry: noop, onHealthRetry: noop, onInvestigate: noop };
  const absent = markup(ServiceDetail, { ...props, ready: false });
  assert.match(absent, /<button[^>]*disabled=""[^>]*>(?:(?!<\/button>).)*이 서비스 조사 시작/s);
  const shown = text(absent);
  assert.match(shown, /AI 에이전트가 아직 구성되지 않았습니다\./);
  for (const cell of ["POST /orders", "6,210", "240 ms", "payment-service", "example-mysql-cluster.rds", "데이터베이스", "12,420", "9.3 ms",
    "example-order-api-latency", "5xx 장애 비율", "31%", "≥ 5%", "5xx 비율이 5%보다 낮으면 이 점검은 정상으로 표시합니다", "HC-APP-FAULT-RATE", "확인 불가", "수집 없음", "svc-order-api"]) assert.ok(shown.includes(cell), cell);
  assert.match(absent, /<svg class="as-map"/);
  assert.match(absent, /href="#\/appsignals\/traces\?service=order-api"/);

  const ready = markup(ServiceDetail, { ...props, ready: true });
  assert.doesNotMatch(ready, /<button[^>]*disabled=""[^>]*>(?:(?!<\/button>).)*이 서비스 조사 시작/s);
  assert.match(text(ready), /조사 시작 가능/);
  const raw = "AI 인프라 연결에 실패했습니다. ENV_NAME·리전·IAM 권한을 확인하세요.";
  const pending = markup(ServiceDetail, { ...props, ready: false, deploymentPending: true, agentError: raw });
  assert.match(text(pending), /AI 스택 배포\(4장\)가 끝나면 연결됩니다/);
  assert.doesNotMatch(pending.split("<details")[0], /ENV_NAME|연결에 실패/);
  assert.match(pending, /<details[\s\S]*?자세히 보기[\s\S]*?ENV_NAME/);
  const failed = markup(ServiceDetail, { ...props, ready: false, deploymentPending: false, agentError: raw });
  assert.match(text(failed), /AI 조사 서비스 연결을 확인하세요/);
  assert.doesNotMatch(failed.split("<details")[0], /ENV_NAME/);
  assert.match(failed, /<details[\s\S]*?ENV_NAME/);
  assert.doesNotMatch(failed, /AI 스택 배포\(4장\)가 끝나면 연결됩니다/);
  // 조사 대상 목록에 없는 서비스: 조회는 되지만 조사는 시작할 수 없다
  const other = text(markup(ServiceDetail, { ...props, ready: true,
    detail: { ...fx.serviceDetail, service: { service: "other", environment: "eks:example-eks/shop", target_id: null, investigable: false } } }));
  assert.match(other, /서비스 조사 대상을 별도로 등록/);
  assert.doesNotMatch(other, /app_services\.json/);
  const unknown = text(markup(ServiceDetail, { name: "ghost", detail: null, error: apiError("찾을 수 없습니다", 404, "not_found") }));
  assert.match(unknown, /이 서비스를 찾을 수 없습니다/);
  const sectionFailed = text(markup(ServiceDetail, { ...props, ready: true,
    detail: { ...fx.serviceDetail, dependencies: [], errors: [{ scope: "dependencies", error: "ListServiceDependencies: AccessDeniedException" }] } }));
  assert.match(sectionFailed, /일부 정보를 불러오지 못했습니다: 의존성/);
  assert.match(sectionFailed, /POST \/orders/);
});

test("service detail with the backend's failure shape: failed sections are not shown as 'none'", async () => {
  const ServiceDetail = await component("components/appsignals/ServiceDetail.jsx");
  // 목록 API 가 실패하면 서버는 그 구간을 null 로 주고 errors[] 에 이유를 적는다 (appsignals_api._service)
  const failed = { ...fx.serviceDetail, operations: null, dependencies: null, dependents: null, slos: null,
    map: { nodes: [{ id: "order-api", kind: "service" }], edges: [] },
    errors: [{ scope: "operations", error: "ListServiceOperations: ThrottlingException" }, { scope: "dependencies", error: "ListServiceDependencies: ThrottlingException" },
      { scope: "dependents", error: "ListServiceDependents: ThrottlingException" }, { scope: "slo", error: "ListServiceLevelObjectives: AccessDeniedException" }] };
  const shown = text(markup(ServiceDetail, { name: "order-api", detail: failed, health: fx.healthSignal, ready: true, onRetry: noop }));
  for (const wrong of ["보고된 오퍼레이션이 없습니다", "관측된 의존성 호출이 없습니다", "이 서비스를 호출한 서비스가 관측되지 않았습니다", "SLO 가 없습니다"]) {
    assert.ok(!shown.includes(wrong), wrong);
  }
  for (const right of ["오퍼레이션 목록을 불러오지 못했습니다 (수집 없음)", "의존성 목록을 불러오지 못했습니다 (수집 없음)",
    "호출하는 서비스 목록을 불러오지 못했습니다 (수집 없음)", "SLO 를 불러오지 못했습니다 (수집 없음)",
    "일부 정보를 불러오지 못했습니다: 오퍼레이션, 의존성, 호출하는 서비스, SLO"]) assert.ok(shown.includes(right), right);
  assert.doesNotMatch(shown, /\(0\)/);
  // 빈 목록은 이전과 같이 "없음"
  const none = text(markup(ServiceDetail, { name: "order-api", detail: { ...fx.serviceDetail, operations: [], dependencies: [], dependents: [], slos: [] },
    health: fx.healthSignal, ready: true }));
  for (const cell of ["보고된 오퍼레이션이 없습니다", "관측된 의존성 호출이 없습니다", "이 서비스를 호출한 서비스가 관측되지 않았습니다", "SLO 가 없습니다"]) {
    assert.ok(none.includes(cell), cell);
  }

  // 상태 점검의 지표 조회가 실패하면 모든 항목이 확인 불가다. 이유(연산 이름과 코드)를 적는다
  const check = (id, title) => ({ id, title, unit: "count", kind: "cloudwatch", rule: "임계 >= 5", threshold: 5, status: "UNKNOWN", value: null,
    baseline_1h: null, peak: null, points: [], note: "query_error: GetMetricData: ThrottlingException" });
  const health = { service: "order-api", target_id: "svc-order-api", observed_at: "2026-11-18T02:00:05Z", since: "2026-11-18T01:45:05Z",
    checks: [check("HC-APP-FAULT", "5xx 장애 수(분당)"), { ...check("HC-APP-REQUESTS", "요청 수(분당)"), note: "stale: 최신 데이터포인트 742초 전" }],
    counts: { ABNORMAL: 0, OK: 0, UNKNOWN: 2 }, signal: false };
  const unknown = text(markup(ServiceDetail, { name: "order-api", detail: fx.serviceDetail, health, ready: true }));
  assert.match(unknown, /조회 실패: GetMetricData: ThrottlingException/);
  assert.match(unknown, /최신 데이터포인트 742초 전/);
  // 판정이 난 항목에는 이유 줄을 붙이지 않는다 (기준 열과 겹친다)
  assert.doesNotMatch(text(markup(ServiceDetail, { name: "order-api", detail: fx.serviceDetail, health: fx.healthSignal, ready: true })), /조회 실패/);

  // 서버에 이 경로가 없을 때 (코드 없는 404): "서비스를 찾을 수 없음"으로 적지 않는다
  const noRoute = text(markup(ServiceDetail, { name: "order-api", detail: null, error: apiError("not found", 404, undefined), onRetry: noop }));
  assert.doesNotMatch(noRoute, /이 서비스를 찾을 수 없습니다/);
  assert.match(noRoute, /애플리케이션 화면 API\(\/api\/appsignals\)를 제공하지 않습니다/);
});

test("trace list and waterfall with missing values", async () => {
  const TraceList = await component("components/appsignals/TraceList.jsx");
  // X-Ray 요약에 Http 가 없으면 서버는 {method: null, status: null, path: null} 을 준다
  const bare = { trace_id: fx.TRACE_ID_2, start_time: null, duration_ms: null, http: { method: null, status: null, path: null },
    fault: false, error: false, root_cause: null };
  const html = markup(TraceList, { services: ["order-api"], service: "order-api", filter: "all", minutes: 30, onChange: noop,
    data: { ...fx.tracesFault, traces: [bare] } });
  const cells = [...html.matchAll(/<td[^>]*>((?:(?!<\/td>).)*)<\/td>/gs)].map((m) => text(m[1]).trim());
  assert.deepEqual(cells.slice(2), ["-", "수집 없음", "-"]);
  assert.doesNotMatch(text(html), /null|undefined/);
  const statusOnly = text(markup(TraceList, { services: ["order-api"], service: "order-api", onChange: noop,
    data: { ...fx.tracesFault, traces: [{ ...bare, http: { method: null, status: 502, path: null } }] } }));
  assert.match(statusOnly, /→ 502/);

  const TraceWaterfall = await component("components/appsignals/TraceWaterfall.jsx");
  const noRoute = text(markup(TraceWaterfall, { id: fx.TRACE_ID, trace: null, error: apiError("not found", 404, undefined), onRetry: noop }));
  assert.doesNotMatch(noRoute, /이 트레이스를 열 수 없습니다/);
  assert.match(noRoute, /제공하지 않습니다/);

});

test("the page renders every route (loading state) and lists the four tabs", async () => {
  const AppSignals = await component("pages/AppSignals.jsx");
  for (const hash of ["#/appsignals", "#/appsignals/dependencies", "#/appsignals/slo", "#/appsignals/traces",
    "#/appsignals/service/order-api", `#/appsignals/trace/${fx.TRACE_ID}`]) {
    const html = markup(AppSignals, { route: resolveRoute(hash), notify: noop, agentReady: false });
    const shown = text(html);
    assert.match(shown, /애플리케이션 \(Application Signals\)/, hash);
    for (const tab of APPSIGNALS_TABS) {
      assert.ok(shown.includes(tab.label), `${hash} ${tab.label}`);
      assert.ok(html.includes(`href="${tab.href}"`), `${hash} ${tab.href}`);
    }
    assert.doesNotMatch(shown, /장애 시나리오/, hash);
  }
});

test("incident screen pieces for an application incident", async () => {
  const Timeline = await component("components/Timeline.jsx");
  const html = markup(Timeline, { data: fx.appIncident, live: false, notify: noop });
  const shown = text(html);
  assert.match(shown, /대상 svc-order-api 를 확인했습니다\. 서비스 order-api \(eks:example-eks\/shop\), 등급 GOLD 입니다\./);
  assert.doesNotMatch(shown, /writer/);
  assert.match(html, /href="#\/appsignals\/service\/order-api"/);
  assert.doesNotMatch(html, /#\/fleet\/svc-/);

  const ContextView = await component("components/Reasoning.jsx", "ContextView");
  const context = text(markup(ContextView, { ctx: fx.appIncident.context }));
  for (const cell of ["선언된 값이며 측정값이 아닙니다", "inventory-service", "payment-service", "Aurora MySQL (database shop)", "Valkey (keys product:*)",
    "수집 공백: application change events", "list_change_events"]) assert.ok(context.includes(cell), cell);
  assert.doesNotMatch(context, /최근 24시간 변경/);

  const cards = await web.load("/src/components/ToolGroupCard.jsx");
  assert.deepEqual(cards.domainOf("appsignals___find_traces"), cards.DOMAINS.at(-1));
  assert.equal(cards.domainOf("appsignals___get_slo").title, "Application Signals");
  assert.equal(cards.domainOf("get_xray_trace").id, "appsignals");
  // 접두사가 있으면 이름이 DB 영역의 패턴(log, cloudwatch …)과 겹쳐도 Application Signals 영역이다
  assert.equal(cards.domainOf("appsignals___get_change_log").id, "appsignals");
  assert.equal(cards.domainOf("appsignals___a_tool_added_later").id, "appsignals");
  assert.equal(cards.domainOf("get_change_log").id, "logs");
  assert.equal(cards.DOMAINS.at(-1).title, "Application Signals");
  const calls = markup(cards.ToolCallList, { calls: fx.appIncident.progress, base: fx.appIncident.meta.started_at });
  assert.doesNotMatch(calls, /appsignals___|diag___/);
  for (const name of ["find_traces", "get_xray_trace", "query_service_metrics"]) assert.ok(text(calls).includes(name), name);
  assert.equal((text(calls).match(/도구 오류/g) || []).length, 1);          // 실패 표식이 있는 호출 한 건
  const card = text(markup(cards.default, { domain: cards.domainOf("appsignals___find_traces"), calls: fx.appIncident.progress, base: fx.appIncident.meta.started_at }));
  assert.match(card, /Application Signals/);
  assert.match(card, /find_traces, get_xray_trace, query_service_metrics/);
  assert.match(card, /오류 1/);

  const evidence = await web.load("/src/components/Evidence.jsx");
  const line = markup(evidence.default, { kind: "지지", tool: "appsignals___get_xray_trace", hypId: "H1", progress: fx.appIncident.progress,
    text: `트레이스 ${fx.TRACE_ID} 에서 payment-service 구간이 fault`, traceIds: [fx.TRACE_ID, fx.TRACE_ID_2, "not-a-trace"] });
  assert.equal((line.match(new RegExp(`href="#/appsignals/trace/${fx.TRACE_ID}"`, "g")) || []).length, 1);
  assert.equal((line.match(new RegExp(`href="#/appsignals/trace/${fx.TRACE_ID_2}"`, "g")) || []).length, 1);
  assert.doesNotMatch(line, /not-a-trace/);
  assert.match(text(line), /상세 조회 결과 · 이 가설 검증 세션 1회/);

  const toolResult = await web.load("/src/components/ToolResult.jsx");
  assert.equal(toolResult.linkTraceIds("n_dead_tup 1200000"), "n_dead_tup 1200000");
  assert.equal(toolResult.linkTraceIds(undefined), undefined);
  assert.equal(toolResult.linkTraceIds(42), 42);
  const linked = markup(() => toolResult.linkTraceIds(`a ${fx.TRACE_ID} b`));
  assert.equal(text(linked).trim(), `a ${fx.TRACE_ID} b`);
  assert.match(linked, new RegExp(`href="#/appsignals/trace/${fx.TRACE_ID}"`));
});

test("incident page: recommendations of an application incident are listed without approval controls", async () => {
  const page = await web.load("/src/pages/Incident.jsx");
  const html = markup(page.Recommendations, { items: fx.appIncident.inv.recommendations });
  const shown = text(html);
  for (const cell of ["권고만 제시합니다", "1. payment-service 의 SQL Server 잠금 확인", "위험도 LOW", "해당 DB 대상으로 DB 조사를 시작해 차단 세션을 확인합니다."]) {
    assert.ok(shown.includes(cell), cell);
  }
  assert.doesNotMatch(html, /<button|<input/);          // 승인·거절·실행 버튼이 없다
  // 제목·내용이 빠진 권고도 그린다
  assert.match(text(markup(page.Recommendations, { items: [{ action_id: null }] })), /1\. 권고/);
  const source = readFileSync(join(SRC, "pages/Incident.jsx"), "utf8");
  assert.match(source, /label: application \? tr\("권고"\) : tr\("완화계획"\)/);
  assert.match(source, /recommendations\.length \? <Recommendations items=\{recommendations\} \/> : <Mitigation key=\{id\} data=\{data\} notify=\{notify\} onDecided=\{refresh\} \/>/);
});

test("CSP: the new screen has no inline style, no raw HTML injection and no external resource", () => {
  const files = [...NEW_FILES, "appsignals-model.js", ...readdirSync(join(SRC, "components/appsignals")).map((f) => `components/appsignals/${f}`)];
  for (const file of new Set(files)) {
    const source = readFileSync(join(SRC, file), "utf8");
    assert.doesNotMatch(source, /\bstyle=/, `${file}: inline style`);
    assert.doesNotMatch(source, /dangerouslySetInnerHTML|<style|<script|innerHTML|document\.write|\beval\(/, file);
    assert.doesNotMatch(source, /https?:\/\//, `${file}: external URL`);
  }
  assert.deepEqual(readdirSync(join(SRC, "components/appsignals")).sort(), NEW_FILES.slice(1).map((f) => f.split("/").pop()).sort());
  // 화면 코드는 테스트용 예시 응답을 가져오지 않는다
  for (const file of NEW_FILES) assert.doesNotMatch(readFileSync(join(SRC, file), "utf8"), /appsignals-fixtures/);
  const css = readFileSync(join(SRC, "styles.css"), "utf8");
  assert.doesNotMatch(css, /url\(|@import/);
  for (const cls of ["as-wf-rect", "as-wf-d8", "as-map-edge", "tr-text", "rec-card"]) assert.ok(css.includes(`.${cls}`), cls);
});

// ───────────────────────── 3) DB 화면은 이전과 같다 ─────────────────────────

// BASE 커밋의 web/src 를 임시 폴더에 풀어 같은 방법으로 그린 뒤 비교한다. 읽기 전용 git 명령만 쓴다.
function baseTree() {
  try {
    const repo = execFileSync("git", ["-C", WEB, "rev-parse", "--show-toplevel"], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
    execFileSync("git", ["-C", repo, "cat-file", "-e", `${BASE}^{commit}`], { stdio: "ignore" });
    const dir = scratch("appsignals-base-");
    const tar = execFileSync("git", ["-C", repo, "archive", "--format=tar", BASE, "ai-agent/console/web/src"],
      { maxBuffer: 256 * 1024 * 1024, stdio: ["ignore", "pipe", "ignore"] });
    execFileSync("tar", ["-x", "-C", dir], { input: tar });
    const root = join(dir, "ai-agent/console/web");
    mkdirSync(root, { recursive: true });
    symlinkSync(join(WEB, "node_modules"), join(root, "node_modules"), "dir");
    return root;
  } catch {
    return null;
  }
}

const baseRoot = baseTree();

test("DB incidents render the same markup as before this feature", { skip: baseRoot ? false : `git 이력(${BASE})이 없어 비교하지 않음` }, async () => {
  // React·Cloudscape 가 만드는 요소 id 는 그린 순서에 따라 달라진다. 두 쪽 모두 새 변환기에서 같은 순서로 그려 글자 단위로 비교한다.
  const old = await renderer(baseRoot);
  const web = await renderer(WEB);
  try {
    const db = fx.dbIncident;
    const verification = { id: "H1", status: "supported", evidence_for: [] };
    const cases = [
      ["components/Timeline.jsx", "default", { data: db, live: false, notify: noop }],
      ["components/Reasoning.jsx", "ContextView", { ctx: db.context }],
      ["components/Reasoning.jsx", "VerifyCards", { hyp: { hypotheses: [{ id: "H1", perspective: "baseline_anomaly", statement: "세션 적체" }] },
        hypv: { verifications: [{ ...verification, summary: "확인", classification: "cause",
          evidence_for: [{ tool: "diag___get_pg_stat_activity", observation: "활성 세션 40개" }],
          evidence_against_checked: [{ check: "잠금 대기", tool: "get_pg_locks", observed: "대기 없음", if_wrong: "대기 세션이 보였을 것", outcome: "holds" }] }] },
        progress: db.progress.map((p) => ({ ...p, phase: "verify-h1" })), base: db.meta.started_at }],
      ["components/ToolGroupCard.jsx", "ToolCallList", { calls: db.progress, base: db.meta.started_at }],
      ["components/ToolGroupCard.jsx", "default", { domain: { id: "catalog", title: "DB 카탈로그 직접 조회" }, calls: db.progress, base: db.meta.started_at }],
      ["components/Evidence.jsx", "default", { kind: "지지", tool: "diag___get_pg_stat_activity(active)", text: "활성 세션 40개, xid 0123456789abcdef01234567",
        hypId: "H1", progress: db.progress.map((p) => ({ ...p, phase: "verify-h1" })), base: db.meta.started_at }],
      ["components/Evidence.jsx", "CounterLine", { c: { check: "CPU", tool: "get_cloudwatch_metric", result: "40% — 정상 범위", outcome: "holds" }, n: 1, hypId: "H1", progress: db.progress }],
      ["components/AskPanel.jsx", "ChatExchange", { chat: { question: "지금도 계속돼?", answer: "아니요", asked_by: "me", duration_s: 3,
        tools: [{ name: "diag___get_pg_stat_activity", input: "{}" }, { name: "get_top_sql", input: "" }] } }],
      ["pages/Investigations.jsx", "default", {}],
    ];
    for (const [path, name, props] of cases) {
      const before = markup((await old.load(`/src/${path}`))[name], props, { quiet: true });
      const now = markup((await web.load(`/src/${path}`))[name], props, { quiet: true });
      assert.ok(before.length > 100, `${path} ${name} rendered`);
      assert.equal(now, before, `${path} ${name}`);
    }
    // 같은 fixture 로 그린 DB 타임라인의 핵심 문구 (비교가 빈 화면끼리의 비교가 아님을 확인)
    const timeline = text(markup((await web.load("/src/components/Timeline.jsx")).default, { data: db, live: false, notify: noop }, { quiet: true }));
    assert.match(timeline, /현재 writer 는 example-postgresql-instance-1/);
    assert.match(timeline, /서버 등급 GOLD/);
    const oldCards = await old.load("/src/components/ToolGroupCard.jsx");
    const newCards = await web.load("/src/components/ToolGroupCard.jsx");
    for (const tool of ["diag___get_pg_stat_activity", "diag___query_prometheus", "diag___get_cloudwatch_metric", "get_mysql_error_log",
      "diag___get_elasticache_metrics", "diag___explain_query", "diag___unknown_tool", "", undefined]) {
      assert.deepEqual(newCards.domainOf(tool), oldCards.domainOf(tool), String(tool));
    }
    assert.deepEqual(newCards.DOMAINS.slice(0, oldCards.DOMAINS.length).map((d) => [d.id, d.title, String(d.match)]),
      oldCards.DOMAINS.map((d) => [d.id, d.title, String(d.match)]));
  } finally {
    await old.close();
    await web.close();
  }
});
