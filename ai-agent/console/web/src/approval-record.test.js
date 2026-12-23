import test, { after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, realpathSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const webRoot = dirname(dirname(fileURLToPath(import.meta.url)));
const cache = realpathSync(mkdtempSync(join(tmpdir(), "ht2-approval-vite-")));
const vite = await createServer({ configFile: false, root: webRoot, cacheDir: cache, logLevel: "silent", appType: "custom",
  esbuild: { jsx: "automatic" }, server: { middlewareMode: true, hmr: false, watch: null, ws: false },
  optimizeDeps: { noDiscovery: true, include: [] }, ssr: { noExternal: [/^@cloudscape-design\//] } });
after(async () => { await vite.close(); rmSync(cache, { recursive: true, force: true }); });

test("approval display uses Korean state and a display name or short ID, never full identity", async () => {
  const { approvalRecordText } = await vite.ssrLoadModule("/src/components/Mitigation.jsx");
  assert.equal(approvalRecordText({ status: "CONSUMED", approver: "role/demo-operator" }), "실행됨 · 승인자 demo-operator");
  assert.equal(approvalRecordText({ status: "APPROVED", approver: "cognito:sample@example.com#deadbeef001122334455" }), "승인됨 · 승인자 deadbeef");
  assert.equal(approvalRecordText({ status: "APPROVED", approver: "cognito:sample@example.com" }), "승인됨 · 승인자 sample");
  assert.equal(approvalRecordText({ status: "CONSUMED", approver: "abcdef0123456789abcdef" }), "실행됨 · 승인자 abcdef01");
  assert.equal(approvalRecordText({ status: "REJECTED" }), "거절됨");
});
