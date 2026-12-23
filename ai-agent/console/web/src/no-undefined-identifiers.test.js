// A bundler does not fail on a name that is used but never declared; the page fails when it renders.
// (Found live: a leftover `labError` broke "이 DB 조사 시작".) This walks every source file that ends
// up in the unified bundle and reports names that resolve to nothing.
import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const parser = require("@babel/parser");
const traverse = require("@babel/traverse").default;

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, "../../../..");
const ROOTS = ["ai-agent/console/web/src", "installer/console/web/src", "central-console/peer-web/src"];
// Names the browser (or Node, for *.test.js) provides.
const PROVIDED = new Set(`window document console fetch setTimeout clearTimeout setInterval clearInterval Promise JSON Math Date
  Object Array String Number Boolean Error TypeError RangeError Map Set WeakMap WeakSet Symbol RegExp URL URLSearchParams
  AbortController EventSource Event CustomEvent EventTarget navigator location history localStorage sessionStorage performance
  Intl parseInt parseFloat isNaN isFinite encodeURIComponent decodeURIComponent encodeURI decodeURI undefined NaN Infinity
  globalThis requestAnimationFrame cancelAnimationFrame Blob File FileReader FormData Headers Request Response TextEncoder
  TextDecoder crypto atob btoa alert confirm prompt structuredClone queueMicrotask ResizeObserver IntersectionObserver
  MutationObserver getComputedStyle matchMedia Element HTMLElement Node process Uint8Array ArrayBuffer BigInt Reflect Proxy
  Function DOMParser Image WebSocket ReadableStream DOMException addEventListener removeEventListener Buffer`.split(/\s+/));

function sources(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return entry.name === "node_modules" || entry.name === "dist" ? [] : sources(full);
    return /\.(jsx?|mjs)$/.test(entry.name) ? [full] : [];
  });
}

test("every identifier used in the web sources is declared or provided by the browser", () => {
  const problems = [];
  let files = 0;
  for (const root of ROOTS) {
    for (const file of sources(path.join(repo, root))) {
      files += 1;
      const ast = parser.parse(fs.readFileSync(file, "utf8"), { sourceType: "module", plugins: ["jsx"] });
      traverse(ast, {
        Program(program) {
          for (const [name, node] of Object.entries(program.scope.globals)) {
            if (!PROVIDED.has(name)) problems.push(`${path.relative(repo, file)}:${node.loc?.start.line}: ${name}`);
          }
        },
      });
    }
  }
  assert.ok(files > 50, `expected to scan the web sources, found ${files} files`);
  assert.deepEqual(problems, []);
});
