import test, { after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const web = dirname(dirname(fileURLToPath(import.meta.url)));
const scratch = mkdtempSync(join(tmpdir(), "central-review-vite-"));
const server = await createServer({
  configFile: false, root: web, cacheDir: scratch, logLevel: "silent", appType: "custom",
  esbuild: { jsx: "automatic" },
  resolve: {
    alias: { "@central-ui": join(web, "../../../central-console/peer-web/src") },
    dedupe: ["react", "react-dom", "@cloudscape-design/components", "@cloudscape-design/chat-components",
      "@cloudscape-design/global-styles", "@cloudscape-design/design-tokens"],
  },
  server: { middlewareMode: true, hmr: false, watch: null, ws: false },
  optimizeDeps: { noDiscovery: true, include: [] },
  ssr: { noExternal: [/^@cloudscape-design\//] },
});
after(async () => { await server.close(); rmSync(scratch, { recursive: true, force: true }); });
const reviewModule = await server.ssrLoadModule("@central-ui/pages/ChangeReview.jsx");
const ChangeReview = reviewModule.default;
const session = { user: { name: "owner", role: "admin" } };
const change = (publish) => ({
  id: 1, status: "saved_local", created_by: "owner", base_revision: 1,
  reason: "daily config", live_status: "not_applied", diff: [], plan: { publish },
});
const render = (publish) => {
  const saved = console.error;
  console.error = (...args) => {
    const warning = String(args[0]);
    if (!warning.includes("useLayoutEffect") && !warning.includes('Each child in a list should have a unique "key" prop')) saved(...args);
  };
  try {
    return renderToStaticMarkup(createElement(ChangeReview, {
      change: change(publish), session, config: { live_writes_enabled: true }, onUpdated: () => {},
    }));
  } finally {
    console.error = saved;
  }
};

test("daily ConfigMap publication renders without an engine array", () => {
  const html = render({ namespace: "db-monitoring", configmap: "ai-daily-reporting-config",
    commands: ["bash ai-agent/setup/daily-reporting-sync.sh publish"], verify: ["bash ai-agent/setup/daily-reporting-sync.sh verify"] });
  assert.match(html, /일일 수집기 ConfigMap/);
  assert.match(html, /ai-daily-reporting-config/);
  assert.doesNotMatch(html, /엔진마다 중앙 ConfigMap/);
});

test("an empty generic engine list is explicit, existing engines still render", () => {
  const publish = { namespace: "db-monitoring", commands: [], verify: [], engines: [] };
  assert.match(render(publish), /게시할 엔진: -/);
  assert.match(render({ ...publish, engines: ["mysql", "postgresql"] }), /게시할 엔진: mysql, postgresql/);
});

// E2E4-m1: 변경 이력 표(UnifiedCentral History, Settings 구성 변경 이력)가 원문 코드 대신 상세 화면과 같은 라벨을 쓴다
test("change history labels reuse the review screen wording", () => {
  const { statusLabel, liveLabel, LABELS, LIVE } = reviewModule;
  assert.equal(statusLabel("saved_local"), LABELS.saved_local);
  assert.equal(statusLabel("saved_local"), "구성 파일 저장 완료");
  assert.equal(liveLabel("published_pending"), "게시됨 · 수집 확인 안 됨");
  assert.equal(liveLabel("not_applied"), LIVE.not_applied);
  assert.equal(statusLabel("unknown_code"), "unknown_code");
  assert.equal(liveLabel(undefined), "-");
  assert.equal(statusLabel(""), "-");
});

// E2E4-m1 보강: store.py 가 기록할 수 있는 모든 status/live_status 코드에 라벨이 있고, 두 이력 표가 헬퍼를 쓴다
test("every backend status code has a label and both history tables use the helpers", async () => {
  const { readFile } = await import("node:fs/promises");
  const { LABELS, LIVE } = reviewModule;
  const central = join(web, "../../../central-console");
  const store = await readFile(join(central, "dbops_console/store.py"), "utf8");
  const statuses = new Set([...store.matchAll(/[(,]status="([a-z_]+)"/g)].map(m => m[1]));
  statuses.add("draft");
  const lives = new Set([...store.matchAll(/live_status="([a-z_]+)"/g)].map(m => m[1]));
  const allowed = store.match(/if status not in \{([^}]*)\}/);
  assert.ok(allowed, "store.py live_status 허용 목록을 찾지 못함");
  for (const m of allowed[1].matchAll(/"([a-z_]+)"/g)) lives.add(m[1]);
  for (const s of ["approved", "applying", "saved_local", "recovery_required", "recovered"]) assert.ok(statuses.has(s), `store.py 에서 ${s} 추출 실패`);
  for (const s of statuses) assert.ok(LABELS[s], `status 라벨 누락: ${s}`);
  for (const s of lives) assert.ok(LIVE[s], `live_status 라벨 누락: ${s}`);
  for (const rel of ["peer-web/src/UnifiedCentral.jsx", "peer-web/src/pages/Settings.jsx"]) {
    const src = await readFile(join(central, rel), "utf8");
    assert.match(src, /cell:\s*r\s*=>\s*statusLabel\(r\.status\)/, `${rel} status 열`);
    assert.match(src, /cell:\s*r\s*=>\s*liveLabel\(r\.live_status\)/, `${rel} live 열`);
  }
});
