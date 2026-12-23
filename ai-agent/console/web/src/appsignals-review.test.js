// 리뷰에서 확인된 결함의 재발 방지 검사 (애플리케이션 화면).
//   1) 번들을 읽는 순간 실패하는 정규식(후방 탐색)이 src 에 없다 — Safari 16.4 미만에서 콘솔 전체가 뜨지 않는다
//   2) 조회를 멈춘 경로의 응답은 남겨 두지 않는다
//   3) 서비스 화면의 조사 증상은 서버의 판정 사유를 그대로 옮긴다
//   4) 애플리케이션 인시던트의 문구(권고), 근본원인 탭의 트레이스 링크. DB 인시던트는 이전 커밋과 같은 마크업이다
import test, { after } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, statSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";
import {
  DEFAULT_SERVICE_SYMPTOM, appWording, hasTraceId, healthRows, splitTraceIds, targetColumnLabels, traceListState,
} from "./appsignals-model.js";
import { healthInvestigationSymptom, healthRuleText } from "./health-model.js";
import * as fx from "./appsignals-fixtures.js";

const SRC = dirname(fileURLToPath(import.meta.url));
const WEB = dirname(SRC);
const BASE = "7be0d31";

function sourceFiles(dir = SRC) {
  return readdirSync(dir).flatMap((name) => {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) return sourceFiles(full);
    return /\.(js|jsx)$/.test(name) && !/\.test\.js$/.test(name) ? [full] : [];
  });
}

// ───────────────────────── 1) 후방 탐색 ─────────────────────────

test("no source file uses a regex lookbehind (the bundle must load on Safari before 16.4)", () => {
  const files = sourceFiles();
  assert.ok(files.length > 30, "src 를 실제로 훑었다");
  for (const file of files) {
    const source = readFileSync(file, "utf8");
    assert.doesNotMatch(source, /\(\?<[=!]/, `${relative(SRC, file)}: 후방 탐색 (?<= 또는 (?<!`);
  }
});

test("trace ids are still found without the lookbehind, including ids one character apart", () => {
  const [a, b] = [fx.TRACE_ID, fx.TRACE_ID_2];
  assert.deepEqual(splitTraceIds(`${a},${b}`), [{ traceId: a }, ",", { traceId: b }]);
  assert.deepEqual(splitTraceIds(`${a} ${b}`), [{ traceId: a }, " ", { traceId: b }]);
  assert.deepEqual(splitTraceIds(`[${a}]`), ["[", { traceId: a }, "]"]);
  assert.deepEqual(splitTraceIds(`${a}\n${a}`), [{ traceId: a }, "\n", { traceId: a }]);
  assert.deepEqual(splitTraceIds(`트레이스:${a}.`), ["트레이스:", { traceId: a }, "."]);
  // 다른 토큰의 일부인 것은 그대로 (앞 글자가 영숫자·하이픈)
  for (const other of [`x${a}`, `-${a}`, `0${a}`, `${a}a`]) {
    assert.deepEqual(splitTraceIds(other), [other], other);
    assert.equal(hasTraceId(other), false, other);
  }
  // 나눈 조각을 이으면 원래 문장이다
  const sentence = `fault ${a}, slow ${b}; x${a} (${b})`;
  assert.equal(splitTraceIds(sentence).map((p) => (typeof p === "string" ? p : p.traceId)).join(""), sentence);
  assert.equal(hasTraceId(`(${a})`), true);
});

// ───────────────────────── 2) 조회 훅 ─────────────────────────

test("the resource hook drops what it received when its path goes away", () => {
  const source = readFileSync(join(SRC, "pages/AppSignals.jsx"), "utf8");
  const hook = source.slice(source.indexOf("function useResource("), source.indexOf("// 조사 시작 (경로 10)"));
  assert.match(hook, /if \(!path\) \{\s*(\/\/[^\n]*\n\s*)*setState\(\(s\) => \(s\.path === null \? s : NO_RESOURCE\)\);\s*return undefined;/);
});

// ───────────────────────── 3) 증상 문장 ─────────────────────────

test("the symptom a service page pre-fills quotes the server's judgement note", () => {
  // 서버가 주는 판정 사유 (console/tests/test_appsignals_review.py 가 서버 쪽 문장을 고정한다)
  const note = "최근 15m 최악 5012.4 (임계 >= 1000), 현재 212.44";
  const health = { ...fx.healthSignal, checks: fx.healthSignal.checks.map((c) => (c.status === "ABNORMAL" ? { ...c, note } : c)) };
  const symptom = healthInvestigationSymptom(healthRows(health), health.observed_at);
  assert.match(symptom, /판정 근거 최근 15m 최악 5012\.4/);
  assert.equal(healthInvestigationSymptom(healthRows(fx.healthQuiet), fx.healthQuiet.observed_at), DEFAULT_SERVICE_SYMPTOM);
  const detail = readFileSync(join(SRC, "components/appsignals/ServiceDetail.jsx"), "utf8");
  assert.match(detail, /: DEFAULT_SERVICE_SYMPTOM\)/);
  assert.doesNotMatch(detail, /"상태를 점검해줘"/);
});

test("ABNORMAL rules are read by the same function as the DB target page", () => {
  assert.deepEqual(fx.healthSignal.checks.map((c) => healthRuleText(c)), ["≥ 5%", "≥ 1,000", "< 1", "≥ 50"]);
  const detail = readFileSync(join(SRC, "components/appsignals/ServiceDetail.jsx"), "utf8");
  assert.match(detail, /cell: \(r\) => healthRuleText\(r\)/);
  assert.doesNotMatch(readFileSync(join(SRC, "appsignals-model.js"), "utf8"), /export function healthRule\b/);
});

test("a partial trace scan says from when it looked", () => {
  const partial = traceListState({ ...fx.tracesFault, scan_complete: false, scanned_from: "2026-11-18T01:45:00Z" });
  assert.ok(partial.notes.some((n) => n === "조회 한도에 걸려 2026-11-18 10:45:00 KST 이후만 살폈습니다. 기간을 줄이면 더 정확합니다."), partial.notes.join(" | "));
  for (const scannedFrom of [undefined, null, "", "soon", 5]) {
    const notes = traceListState({ ...fx.tracesFault, scan_complete: false, scanned_from: scannedFrom }).notes;
    assert.ok(notes.includes("조회 한도에 걸려 일부만 살폈습니다. 기간을 줄이면 더 정확합니다."), String(scannedFrom));
  }
  assert.ok(!traceListState({ ...fx.tracesFault, scan_complete: true, scanned_from: "2026-11-18T01:45:00Z" }).notes.some((n) => n.includes("살폈습니다")));
});

// ───────────────────────── 4) 인시던트 화면의 문구 ─────────────────────────

test("wording switches only for application targets", () => {
  const app = fx.appTarget;
  const db = fx.dbIncident.meta.target;
  assert.equal(appWording(app, "status:Recommendation only", "완화 계획 제시"), "권고 제시");
  assert.equal(appWording(db, "status:Recommendation only", "완화 계획 제시"), "완화 계획 제시");
  assert.equal(appWording(undefined, "summary:heading", "완화 계획"), "완화 계획");
  // 정해 두지 않은 문구(다른 상태 등)는 애플리케이션 대상이어도 기존 문구
  assert.equal(appWording(app, "status:Healthy", "정상"), "정상");
  assert.equal(appWording(app, "status:undefined", "-"), "-");
  assert.deepEqual(targetColumnLabels([{ engine: "postgresql" }, { engine: "valkey" }]),
    { column: "대상 DB", all: "모든 대상 DB", description: "대상 DB별 조사 이력과 진행 상태를 한곳에서 확인합니다." });
  assert.deepEqual(targetColumnLabels([]).column, "대상 DB");
  assert.deepEqual(targetColumnLabels(undefined).all, "모든 대상 DB");
  assert.equal(targetColumnLabels([{ engine: "postgresql" }, { engine: "application", target_id: "svc-order-api" }]).column, "대상");
});

const temporary = [];
function scratch(prefix) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), prefix)));
  temporary.push(dir);
  return dir;
}

async function renderer(root) {
  const server = await createServer({
    configFile: false, root, cacheDir: scratch("appsignals-review-vite-"), logLevel: "silent", appType: "custom",
    esbuild: { jsx: "automatic" },
    server: { middlewareMode: true, hmr: false, watch: null, ws: false },
    optimizeDeps: { noDiscovery: true, include: [] },
    ssr: { noExternal: [/^@cloudscape-design\//] },
  });
  return { load: (path) => server.ssrLoadModule(path), close: () => server.close() };
}

function markup(component, props) {
  const saved = [console.error, console.warn];
  console.error = () => {};
  console.warn = () => {};
  try {
    return renderToStaticMarkup(createElement(component, props));
  } finally {
    [console.error, console.warn] = saved;
  }
}

const text = (html) => html.replace(/<[^>]+>/g, " ").replace(/&quot;/g, '"').replace(/&amp;/g, "&").replace(/&gt;/g, ">").replace(/&lt;/g, "<")
  .replace(/&#x27;/g, "'").replace(/\s+/g, " ");
const noop = () => {};

const web = await renderer(WEB);
after(async () => {
  await web.close();
  for (const dir of temporary) rmSync(dir, { recursive: true, force: true });
});
const component = async (path, name = "default") => (await web.load(`/src/${path}`))[name];

// 판정까지 끝난 인시던트 (근본 원인 가설 하나, 증거에 트레이스 ID)
const finding = (tool, observation, extra = {}) => ({
  id: "H1", role: "root_cause", status: "supported", statement: "원인 문장",
  evidence_for: [{ tool, observation, ...extra }], evidence_against_checked: [],
});
const appDone = {
  ...fx.appIncident,
  inv: { ...fx.appIncident.inv, hypotheses: [finding("appsignals___get_xray_trace", `트레이스 ${fx.TRACE_ID} 에서 payment-service 구간이 fault`,
    { trace_ids: [fx.TRACE_ID, fx.TRACE_ID_2, "not-a-trace", fx.TRACE_ID] })] },
};
const dbDone = {
  ...fx.dbIncident,
  inv: { verdict: "root_cause_found", root_cause: { hypothesis_id: "H1" }, symptom_summary: "세션 적체",
    hypotheses: [finding("diag___get_pg_stat_activity", "활성 세션 40개, xid 0123456789abcdef01234567")] },
};

test("application incident: summary, review, empty recommendation tab and ask panel say 권고, not 완화 계획", async () => {
  const Summary = await component("components/InvestigationSummary.jsx");
  const summary = text(markup(Summary, { data: appDone, onNavigate: noop }));
  assert.match(summary, /권고 제시/);
  assert.match(summary, /권고 제시 · 실행 없음/);
  assert.match(summary, /payment-service 의 SQL Server 잠금 확인/);
  assert.doesNotMatch(summary, /완화 계획/);
  const none = text(markup(Summary, { data: { ...appDone, inv: { ...appDone.inv, recommendations: [] } }, onNavigate: noop }));
  assert.match(none, /기록된 권고가 없습니다\./);

  const Review = await component("components/InvestigationReview.jsx");
  const review = text(markup(Review, { data: appDone }));
  assert.match(review, /원인과 권고의 연결/);
  assert.match(review, /1\. payment-service 의 SQL Server 잠금 확인/);
  assert.doesNotMatch(review, /완화 계획/);
  assert.match(text(markup(Review, { data: { ...appDone, inv: { ...appDone.inv, recommendations: [] } } })), /기록된 권고가 없습니다\./);

  const Mitigation = await component("components/Mitigation.jsx");
  const empty = { ...appDone, inv: { ...appDone.inv, recommendations: [] } };
  assert.equal(text(markup(Mitigation, { data: empty, notify: noop })).trim(), "이 조사에는 권고가 기록되지 않았습니다.");
  assert.equal(text(markup(Mitigation, { data: { ...fx.appIncident, inv: undefined }, notify: noop })).trim(), "조사가 끝나면 권고가 여기에 나옵니다.");

  const AskPanel = await component("components/AskPanel.jsx");
  const ask = markup(AskPanel, { incidentId: appDone.incident_id, notify: noop, target: fx.appTarget });
  assert.match(text(ask), /서비스·DB 변경 없음/);
  assert.match(ask, /placeholder="예: 같은 시간대에 다른 서비스도 느려졌어\?"/);
  assert.doesNotMatch(ask, /세션을 종료/);

  const Timeline = await component("components/Timeline.jsx");
  const timeline = text(markup(Timeline, { data: appDone, live: false, notify: noop }));
  assert.match(timeline, /권고 제시/);
  assert.doesNotMatch(timeline, /완화 계획 제시|세션을 종료/);
});

test("root-cause tab: trace ids in an observation are links, and the evidence's trace_ids are listed", async () => {
  const FindingChain = await component("components/FindingChain.jsx");
  const html = markup(FindingChain, { finding: appDone.inv.hypotheses[0], progress: appDone.progress, base: appDone.meta.started_at, isRoot: true });
  const links = (id) => (html.match(new RegExp(`href="#/appsignals/trace/${id}"`, "g")) || []).length;
  assert.equal(links(fx.TRACE_ID), 2, "문장 안의 ID 한 번 + trace_ids 줄에서 한 번 (중복은 한 번만)");
  assert.equal(links(fx.TRACE_ID_2), 1);
  assert.doesNotMatch(html, /not-a-trace/);
  assert.match(text(html), new RegExp(`트레이스 ${fx.TRACE_ID} 에서 payment-service 구간이 fault`));
  // trace_ids 가 없거나 형식이 틀리면 그 줄을 그리지 않는다
  const plain = markup(FindingChain, { finding: finding("appsignals___find_traces", "fault 트레이스 37건", { trace_ids: ["x", 5, null] }),
    progress: appDone.progress, base: appDone.meta.started_at });
  assert.doesNotMatch(plain, /#\/appsignals\/trace\//);
});

test("PI-disabled DB shows a fact-based next check while an unknown reader state is not mislabeled", async () => {
  const Summary = await component("components/InvestigationSummary.jsx");
  const gap = { area: "Performance Insights", reason: "조회 불가", next_check: "IAM 권한 부여 후 다시 조회" };
  const base = { ...dbDone, inv: { ...dbDone.inv, verdict: "data_insufficient", investigation_gaps: [gap] } };
  const render = (topology) => text(markup(Summary, { data: { ...base, context: { topology } }, onNavigate: noop }));
  assert.match(render({ kind: "rds_instance", performance_insights: false }), /Performance Insights 꺼짐\(조회 안 함\)/);
  assert.doesNotMatch(render({ kind: "rds_instance", performance_insights: false }), /IAM 권한 부여/);
  assert.match(render({ kind: "rds_instance", performance_insights: null }), /IAM 권한 부여/);
  assert.match(render({ kind: "aurora_cluster", instances: {
    writer: { role: "writer", performance_insights: true }, reader: { role: "reader", performance_insights: false },
  } }), /IAM 권한 부여/);
  const ambiguous = { ...base, context: { topology: { kind: "rds_instance", performance_insights: true } },
    hc: { results: [{ note: "pi_disabled: Performance Insights 비활성" }] } };
  assert.match(text(markup(Summary, { data: ambiguous, onNavigate: noop })), /IAM 권한 부여/);
  for (const path of ["InvestigationReview", "RootCause", "Timeline"]) {
    const View = await component(`components/${path}.jsx`);
    const props = path === "Timeline" ? { live: false, notify: noop } : {};
    const disabled = text(markup(View, { data: { ...base, context: { topology: { performance_insights: false } } }, ...props }));
    const authorized = text(markup(View, { data: ambiguous, ...props }));
    assert.match(disabled, /Performance Insights 꺼짐\(조회 안 함\)/, path);
    assert.match(authorized, /IAM 권한 부여/, path);
    assert.doesNotMatch(authorized, /Performance Insights 꺼짐\(조회 안 함\)/, path);
  }
});

function baseTree() {
  try {
    const repo = execFileSync("git", ["-C", WEB, "rev-parse", "--show-toplevel"], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
    execFileSync("git", ["-C", repo, "cat-file", "-e", `${BASE}^{commit}`], { stdio: "ignore" });
    const dir = scratch("appsignals-review-base-");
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

test("DB incidents render these components exactly as before this feature", { skip: baseRoot ? false : `git 이력(${BASE})이 없어 비교하지 않음` }, async () => {
  const old = await renderer(baseRoot);
  const now = await renderer(WEB);
  try {
    const withPlan = { ...dbDone, plan: { executable_steps: [], human_steps: [{ step_id: "S1", title: "세션 확인", rationale: "적체 해소", post_validate: ["세션 수 감소"] }] } };
    const cases = [
      ["components/InvestigationSummary.jsx", "default", { data: dbDone, onNavigate: noop }],
      ["components/InvestigationSummary.jsx", "default", { data: fx.dbIncident, onNavigate: noop }],
      ["components/InvestigationReview.jsx", "default", { data: dbDone }],
      ["components/InvestigationReview.jsx", "default", { data: withPlan }],
      ["components/Mitigation.jsx", "default", { data: dbDone, notify: noop }],
      ["components/Mitigation.jsx", "default", { data: fx.dbIncident, notify: noop }],
      ["components/FindingChain.jsx", "default", { finding: dbDone.inv.hypotheses[0], progress: dbDone.progress, base: dbDone.meta.started_at, isRoot: true }],
      ["components/AskPanel.jsx", "default", { incidentId: dbDone.incident_id, notify: noop }],
      ["components/Timeline.jsx", "default", { data: dbDone, live: false, notify: noop }],
    ];
    for (const [path, name, props] of cases) {
      const before = markup((await old.load(`/src/${path}`))[name], props);
      // AskPanel 은 대상이 DB 일 때도 같아야 한다 (새 속성 target 을 줘도)
      const extra = path.endsWith("AskPanel.jsx") ? { target: dbDone.meta.target } : {};
      const current = markup((await now.load(`/src/${path}`))[name], { ...props, ...extra });
      assert.ok(before.length > 40, `${path} rendered`);
      assert.equal(current, before, path);
    }
    const summary = text(markup((await now.load("/src/components/InvestigationSummary.jsx")).default, { data: dbDone, onNavigate: noop }));
    assert.match(summary, /완화 계획 제시/);
    assert.match(summary, /완화 계획 제시 · 실행 없음/);
  } finally {
    await old.close();
    await now.close();
  }
});
