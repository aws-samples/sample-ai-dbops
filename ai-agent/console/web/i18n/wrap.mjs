#!/usr/bin/env node
// Wrap the Korean text of a web console's source in t("…") so that the screen can be shown in English as well.
//
//   node ai-agent/console/web/i18n/wrap.mjs <installer|agent|central> [--write] [--report <file>]
//
// The Korean source string stays in the code and is the key: t("저장") returns "저장" in Korean and the entry of
// src/i18n-en.js in English. Values put into a sentence become {0}, {1}: `작업 ${n}개` → t("작업 {0}개", [n]).
// In JSX, a run of text, plain values and inline pieces (<b>, <Link>, <code> …) becomes one sentence, because the
// word order differs between the languages: 대상 <b>{name}</b> 를 확인했습니다 → {tx("대상 {0} 를 확인했습니다", [<b>{name}</b>])}.
// Left alone (and listed, to look at by hand): text that the code compares with or looks up by
// (=== "성공", .includes("실패"), object keys), because wrapping it changes what the code does. Text inside ko("…") is
// Korean on purpose (it is data, not screen text) and is left alone too.
// A file that already has its own `t` (const t = meta.target) gets the functions as tr and trx.
// Without --write nothing is changed: the report says what would be.
// Needs @babel/parser and @babel/traverse, which come with this web package (npm ci).
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../..");
export const TREES = {
  installer: "installer/console/web/src",
  agent: "ai-agent/console/web/src",
  central: "central-console/peer-web/src",
};
const require = createRequire(path.join(ROOT, "ai-agent/console/web/package.json"));
const HANGUL = /[ㄱ-ㆎ가-힣]/;
const RUNTIME = new Set(["i18n.js", "i18n-jsx.js", "i18n-display.js", "i18n-en.js", "i18n-server-en.js", "i18n-catalog-en.js", "i18n-log-en.js"]);
// methods whose text argument is compared with or looked up by, not shown
const LOOKUP = new Set(["includes", "startsWith", "endsWith", "indexOf", "lastIndexOf", "match", "matchAll", "test", "search",
  "replace", "replaceAll", "split", "has", "get", "set", "delete", "localeCompare", "getItem", "setItem", "removeItem"]);
// pieces of screen that stand inside a sentence
const INLINE_TAGS = new Set(["b", "strong", "em", "i", "code", "span", "a", "kbd", "small", "mark", "u", "sub", "sup", "abbr"]);
const INLINE_BOX = new Set(["strong", "code", "span", "small", "samp"]);

export function sources(tree) {
  const dir = path.join(ROOT, TREES[tree]);
  const out = [];
  const walk = (d) => {
    for (const e of fs.readdirSync(d, { withFileTypes: true })) {
      const p = path.join(d, e.name);
      if (e.isDirectory()) walk(p);
      // fixtures: what a server answers, used by tests only
      else if (/\.(js|jsx)$/.test(e.name) && !/(\.test|-fixtures)\.js$/.test(e.name) && !RUNTIME.has(e.name)) out.push(p);
    }
  };
  walk(dir);
  return out.sort();
}

export function parse(code) {
  return require("@babel/parser").parse(code, { sourceType: "module", plugins: ["jsx"], errorRecovery: false });
}
export const traverse = (ast, visitor) => (require("@babel/traverse").default || require("@babel/traverse"))(ast, visitor);

// The text React shows for a JSX text child (lines trimmed and joined with one space), as Babel computes it.
export function jsxText(raw) {
  const lines = raw.split(/\r\n|\n|\r/);
  let lastNonEmpty = 0;
  lines.forEach((line, i) => { if (/[^ \t]/.test(line)) lastNonEmpty = i; });
  let out = "";
  lines.forEach((line, i) => {
    let s = line.replace(/\t/g, " ");
    if (i !== 0) s = s.replace(/^ +/, "");
    if (i !== lines.length - 1) s = s.replace(/ +$/, "");
    if (s) out += s + (i !== lastNonEmpty ? " " : "");
  });
  return out;
}

const hasJsx = (node) => {
  let found = false;
  const seen = (n) => {
    if (!n || typeof n !== "object" || found) return;
    if (Array.isArray(n)) { n.forEach(seen); return; }
    if (n.type === "JSXElement" || n.type === "JSXFragment") { found = true; return; }
    for (const k of Object.keys(n)) if (k !== "loc" && k !== "extra" && typeof n[k] === "object") seen(n[k]);
  };
  seen(node);
  return found;
};
function inline(el) {
  if (el.type !== "JSXElement" || el.openingElement.name.type !== "JSXIdentifier") return false;
  const name = el.openingElement.name.name;
  const attr = {};
  for (const a of el.openingElement.attributes) if (a.type === "JSXAttribute" && a.value?.type === "StringLiteral") attr[a.name.name] = a.value.value;
  if (INLINE_TAGS.has(name) || name === "Link") return true;
  if (name === "Box") return attr.display === "inline" || INLINE_BOX.has(attr.variant);
  if (name === "Button") return attr.variant === "inline-link";
  return false;
}
// Can this value stand inside a sentence (a text, a number or an inline piece, not a block of screen)?
function plain(n) {
  switch (n.type) {
    case "JSXElement": return inline(n);
    case "StringLiteral": case "NumericLiteral": case "TemplateLiteral": case "NullLiteral": return !hasJsx(n);
    case "Identifier": return n.name !== "children" && n.name !== "undefined";
    case "MemberExpression": case "OptionalMemberExpression":
      return !hasJsx(n) && !(n.property.type === "Identifier" && n.property.name === "children");
    case "CallExpression": case "OptionalCallExpression": {
      const name = n.callee.property?.name || n.callee.name || "";
      return !hasJsx(n) && !["map", "flatMap", "filter", "reduce", "forEach"].includes(name);
    }
    case "BinaryExpression": return !hasJsx(n) && n.operator !== "in" && n.operator !== "instanceof";
    case "ConditionalExpression": return !hasJsx(n.test) && plain(n.consequent) && plain(n.alternate);
    case "LogicalExpression": return n.operator === "&&" ? !hasJsx(n.left) && plain(n.right) : plain(n.left) && plain(n.right);
    case "UnaryExpression": return !hasJsx(n) && (n.operator === "-" || n.operator === "+");
    default: return false;
  }
}

// names: what the two functions are called in this file (t and tx, or tr and trx where the file has its own `t`)
export function wrapFile(file, code, names = ["t", "tx"]) {
  const [T, TX] = names;
  const ast = parse(code);
  const edits = [], notes = [], keys = [], sites = [];
  let usedT = false, usedTx = false;
  const rel = path.relative(ROOT, file);
  const line = (n) => n.loc.start.line;
  const note = (kind, n, text) => notes.push({ kind, file: rel, line: line(n), text: text.slice(0, 120) });
  const src = (n) => code.slice(n.start, n.end);
  const seen = (key, n) => { keys.push(key); sites.push({ key, file: rel, line: line(n) }); };
  const paren = (e) => e.type === "SequenceExpression";

  // Is this text compared with or looked up by? Then it is not wrapped.
  const lookedUp = (p) => {
    const parent = p.parent, node = p.node;
    if (parent.type === "BinaryExpression" && ["===", "!==", "==", "!="].includes(parent.operator)) return "compare";
    if (parent.type === "SwitchCase" && parent.test === node) return "case";
    if ((parent.type === "ObjectProperty" || parent.type === "ObjectMethod") && parent.key === node) return "key";
    if ((parent.type === "MemberExpression" || parent.type === "OptionalMemberExpression") && parent.property === node) return "key";
    if ((parent.type === "CallExpression" || parent.type === "OptionalCallExpression" || parent.type === "NewExpression") && parent.arguments.includes(node)) {
      const callee = parent.callee;
      if (parent.type === "NewExpression" && callee.name === "RegExp") return "regexp";
      if ((callee.type === "MemberExpression" || callee.type === "OptionalMemberExpression") && LOOKUP.has(callee.property.name)) return callee.property.name;
    }
    if (parent.type === "ArrayExpression") {
      const call = p.parentPath.parent;
      if (call && (call.type === "MemberExpression" || call.type === "OptionalMemberExpression") && call.object === parent && LOOKUP.has(call.property.name)) return "list-" + call.property.name;
    }
    return "";
  };
  const ours = (b) => b && b.path.isImportSpecifier() && /(^|\/)i18n(-jsx)?\.js$/.test(b.path.parent.source.value);
  // already inside t(…), tx(…) or ko(…)
  const wrapped = (p) => p.parent.type === "CallExpression" && p.parent.arguments[0] === p.node
    && p.parent.callee.type === "Identifier" && ours(p.scope.getBinding(p.parent.callee.name));
  const shadowed = (p, name) => {
    const b = p.scope.getBinding(name);
    return b && !ours(b);
  };
  const isKo = (p) => p.parent.callee.name === "ko" || p.scope.getBinding(p.parent.callee.name)?.path.node.imported?.name === "ko";

  traverse(ast, {
    StringLiteral(p) {
      const n = p.node;
      if (!HANGUL.test(n.value)) return;
      if (wrapped(p)) { if (!isKo(p)) seen(n.value, n); return; }
      if (["ImportDeclaration", "ExportNamedDeclaration", "ExportAllDeclaration"].includes(p.parent.type)) return;
      if (p.parent.type === "JSXExpressionContainer" && p.parentPath.parent.type !== "JSXAttribute" && p.parentPath.parent.children) return;   // a JSX child: the run below
      if (p.parent.type === "JSXAttribute") {
        if (shadowed(p, T)) { note("shadowed-t", n, n.value); return; }
        edits.push({ start: n.start, end: n.end, text: `{${T}(${JSON.stringify(n.value)})}` }); usedT = true; seen(n.value, n); return;
      }
      const why = lookedUp(p);
      if (why) { note(why === "key" ? "key" : "lookup:" + why, n, n.value); return; }
      if (shadowed(p, T)) { note("shadowed-t", n, n.value); return; }
      edits.push({ start: n.start, end: n.start, text: `${T}(` }, { start: n.end, end: n.end, text: ")" }); usedT = true; seen(n.value, n);
    },
    TemplateLiteral(p) {
      const n = p.node;
      if (!n.quasis.some((q) => HANGUL.test(q.value.cooked ?? q.value.raw))) return;
      if (p.parent.type === "TaggedTemplateExpression") { note("tagged-template", n, src(n)); return; }
      if (wrapped(p)) { if (!isKo(p)) note("template-in-t", n, src(n)); return; }
      const why = lookedUp(p);
      if (why) { note("lookup:" + why, n, src(n)); return; }
      if (n.quasis.some((q) => /\{\d+\}/.test(q.value.cooked))) { note("braces-in-template", n, src(n)); return; }
      if (shadowed(p, T)) { note("shadowed-t", n, src(n)); return; }
      const key = n.quasis.map((q, i) => q.value.cooked + (i < n.expressions.length ? `{${i}}` : "")).join("");
      usedT = true; seen(key, n);
      if (!n.expressions.length) { edits.push({ start: n.start, end: n.end, text: `${T}(${JSON.stringify(key)})` }); return; }
      const ex = n.expressions;
      edits.push({ start: n.start, end: ex[0].start, text: `${T}(${JSON.stringify(key)}, [` });
      for (let i = 0; i < ex.length; i += 1) {
        if (paren(ex[i])) edits.push({ start: ex[i].start, end: ex[i].start, text: "(" }, { start: ex[i].end, end: ex[i].end, text: ")" });
        if (i + 1 < ex.length) edits.push({ start: ex[i].end, end: ex[i + 1].start, text: ", " });
      }
      edits.push({ start: ex[ex.length - 1].end, end: n.end, text: "])" });
    },
    "JSXElement|JSXFragment"(p) {
      // runs of text, plain values and inline pieces between the blocks of screen
      const runs = []; let run = [];
      const close = () => { if (run.length) runs.push(run); run = []; };
      for (const c of p.node.children) {
        if (c.type === "JSXText") run.push({ c, text: jsxText(c.value) });
        else if (c.type === "JSXExpressionContainer" && c.expression.type === "StringLiteral") run.push({ c, text: c.expression.value, literal: true });
        else if (c.type === "JSXExpressionContainer" && c.expression.type !== "JSXEmptyExpression" && plain(c.expression)) run.push({ c, value: c.expression });
        else if (c.type === "JSXElement" && inline(c)) run.push({ c, value: c });
        else close();
      }
      close();
      for (const r of runs) {
        if (!r.some((x) => x.text !== undefined && HANGUL.test(x.text))) continue;
        // at the ends, leave out what is not part of the sentence: line breaks, and pieces that stand apart from the text
        // (<b>이름</b> on its own line before the sentence)
        let a = 0, b = r.length - 1;
        const apart = (x, next) => x.value && next && !next.literal && next.text !== undefined && /\n/.test(src(next.c)) && jsxText(next.c.value).trim() === "";
        while (a < b && ((r[a].text === "" && !r[a].literal) || apart(r[a], r[a + 1]))) a += 1;
        while (b > a && ((r[b].text === "" && !r[b].literal) || apart(r[b], r[b - 1]))) b -= 1;
        const part = r.slice(a, b + 1);
        if (!part.some((x) => x.text !== undefined && HANGUL.test(x.text))) continue;
        if (shadowed(p, T) || shadowed(p, TX)) { note("shadowed-t", part[0].c, part.map((x) => x.text ?? "{}").join("")); continue; }
        const first = part[0], last = part[part.length - 1];
        const lead = first.text === undefined || first.literal ? 0 : src(first.c).match(/^\s*/)[0].length;
        const trail = last.text === undefined || last.literal ? 0 : src(last.c).match(/\s*$/)[0].length;
        let key = "", count = 0; const values = [];
        for (const x of part) {
          if (x.value) { key += `{${count}}`; count += 1; values.push(x.value); } else key += x.text;
        }
        if (/\{\d+\}/.test(part.filter((x) => x.text !== undefined).map((x) => x.text).join(""))) { note("braces-in-jsx", first.c, key); continue; }
        // spaces at the two ends are kept on the screen but are not part of the sentence
        const before = first.literal ? key.match(/^ */)[0] : "", after = last.literal ? key.match(/ *$/)[0] : "";
        key = key.replace(/^ +| +$/g, "");
        seen(key, first.c);
        const start = first.c.start + lead, end = last.c.end - trail;
        const open = before ? `{${JSON.stringify(before)}}` : "", shut = after ? `{${JSON.stringify(after)}}` : "";
        if (!values.length) { edits.push({ start, end, text: `${open}{${T}(${JSON.stringify(key)})}${shut}` }); usedT = true; continue; }
        usedTx = true;
        edits.push({ start, end: values[0].start, text: `${open}{${TX}(${JSON.stringify(key)}, [` });
        for (let i = 0; i < values.length; i += 1) {
          if (paren(values[i])) edits.push({ start: values[i].start, end: values[i].start, text: "(" }, { start: values[i].end, end: values[i].end, text: ")" });
          if (i + 1 < values.length) edits.push({ start: values[i].end, end: values[i + 1].start, text: ", " });
        }
        edits.push({ start: values[values.length - 1].end, end, text: `])}${shut}` });
      }
    },
  });

  if (T === "t" && notes.some((n) => n.kind === "shadowed-t")) return wrapFile(file, code, ["tr", "trx"]);
  if (!edits.length) return { code, notes, keys, sites, changed: false };
  // the imports, after the last import of the file: t from i18n.js, tx (which makes pieces of screen) from i18n-jsx.js
  const imports = ast.program.body.filter((n) => n.type === "ImportDeclaration");
  const tree = Object.values(TREES).find((d) => rel.startsWith(d));
  const from = (name) => {
    let to = path.relative(path.dirname(file), path.join(ROOT, tree, name)).split(path.sep).join("/");
    return to.startsWith(".") ? to : "./" + to;
  };
  const lines = [];
  for (const [used, name, local, module] of [[usedT, "t", T, "i18n.js"], [usedTx, "tx", TX, "i18n-jsx.js"]]) {
    if (!used) continue;
    const existing = imports.find((n) => new RegExp(`(^|/)${module.replace(".", "\\.")}$`).test(n.source.value));
    if (existing?.specifiers.some((s) => s.local.name === local)) continue;
    const spec = name === local ? name : `${name} as ${local}`;
    if (existing) { const lastSpec = existing.specifiers[existing.specifiers.length - 1]; edits.push({ start: lastSpec.end, end: lastSpec.end, text: ", " + spec }); }
    else lines.push(`import { ${spec} } from "${from(module)}";`);
  }
  if (lines.length) {
    const at = imports.length ? imports[imports.length - 1].end : 0;
    edits.push({ start: at, end: at, text: imports.length ? "\n" + lines.join("\n") : lines.join("\n") + "\n" });
  }
  edits.sort((x, y) => x.start - y.start || x.end - y.end);
  let out = "", pos = 0;
  for (const e of edits) {
    if (e.start < pos) throw new Error(`${rel}: overlapping edits at ${e.start}`);
    out += code.slice(pos, e.start) + e.text; pos = e.end;
  }
  out += code.slice(pos);
  parse(out);   // the result must still be valid
  return { code: out, notes, keys, sites, changed: true };
}

// What is left to wrap in a tree, and every text the tree shows (for the test that keeps the English complete).
export function survey(tree) {
  const notes = [], keys = new Set(), unwrapped = [];
  for (const file of sources(tree)) {
    const r = wrapFile(file, fs.readFileSync(file, "utf8"));
    notes.push(...r.notes); r.keys.forEach((k) => keys.add(k));
    if (r.changed) unwrapped.push(path.relative(ROOT, file));
  }
  return { notes, keys: [...keys].sort(), unwrapped };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const tree = process.argv[2], write = process.argv.includes("--write");
  const reportAt = process.argv.includes("--report") ? process.argv[process.argv.indexOf("--report") + 1] : "";
  if (!TREES[tree]) { console.error("usage: wrap.mjs <installer|agent|central> [--write] [--report <file>]"); process.exit(2); }
  const notes = [], keys = new Set(), sites = []; let changed = 0;
  for (const file of sources(tree)) {
    const code = fs.readFileSync(file, "utf8");
    const r = wrapFile(file, code);
    notes.push(...r.notes); r.keys.forEach((k) => keys.add(k)); sites.push(...r.sites);
    if (r.changed) { changed += 1; if (write) fs.writeFileSync(file, r.code); }
  }
  const kinds = {};
  for (const n of notes) kinds[n.kind] = (kinds[n.kind] || 0) + 1;
  console.log(`${tree}: ${changed} files ${write ? "changed" : "would change"}, ${keys.size} texts, left alone: ${JSON.stringify(kinds)}`);
  if (reportAt) fs.writeFileSync(reportAt, JSON.stringify({ notes, keys: [...keys].sort(), sites }, null, 1));
  else for (const n of notes.filter((x) => x.kind !== "key")) console.log(`  ${n.kind}  ${n.file}:${n.line}  ${n.text}`);
}
