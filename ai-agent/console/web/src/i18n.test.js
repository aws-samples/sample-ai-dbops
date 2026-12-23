// The screens of the three consoles (installer, unified, central management) in two languages.
// Korean is the text written in the code; English comes from each tree's src/i18n-en.js (see i18n.js).
// These tests keep the English complete: a new Korean text on a screen must be wrapped and translated.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { createElement, Fragment } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { ROOT, TREES, survey } from "../i18n/wrap.mjs";
import { t, setLang, sentence } from "./i18n.js";
import { tx } from "./i18n-jsx.js";

const read = (tree, name) => fs.readFileSync(path.join(ROOT, TREES[tree], name), "utf8");
const dictionary = async (tree) => (await import(pathToFileURL(path.join(ROOT, TREES[tree], "i18n-en.js")).href)).default;
const places = (text) => (text.match(/\{\d+\}/g) || []).sort().join("");

test("the three consoles share one text runtime: the copies are the same file", () => {
  for (const name of ["i18n.js", "i18n-jsx.js", "i18n-display.js"]) {
    assert.equal(read("agent", name), read("installer", name), `ai-agent/console/web/src/${name} differs from the installer's`);
    assert.equal(read("central", name), read("installer", name), `central-console/peer-web/src/${name} differs from the installer's`);
  }
});

for (const tree of Object.keys(TREES)) {
  test(`${tree}: every Korean text on the screens is wrapped, and has an English text with the same value places`, async () => {
    const found = survey(tree);
    // run `node ai-agent/console/web/i18n/wrap.mjs <tree> --write` to wrap new text, then add its English to src/i18n-en.js
    assert.deepEqual(found.unwrapped, [], "Korean text that is not wrapped in t(\"…\")");
    assert.deepEqual(found.notes.filter((n) => !/^(lookup:|key$)/.test(n.kind)), []);
    const en = await dictionary(tree);
    assert.deepEqual(found.keys.filter((k) => !en[k]), [], `missing in ${TREES[tree]}/i18n-en.js`);
    assert.deepEqual(found.keys.filter((k) => en[k] && places(k) !== places(en[k])), [], "the {n} places differ");
    assert.deepEqual(Object.keys(en).filter((k) => !found.keys.includes(k)), [], `no longer used: remove from ${TREES[tree]}/i18n-en.js`);
    assert.deepEqual(Object.entries(en).filter(([, v]) => /[ㄱ-ㆎ가-힣]/.test(v)).map(([k]) => k), [], "Korean left in the English text");
    // spaces at the ends are part of what is shown
    assert.deepEqual(Object.entries(en).filter(([k, v]) => /^\s/.test(k) !== /^\s/.test(v) || /\s$/.test(k) !== /\s$/.test(v)).map(([k]) => k), []);
  });
}

test("a sentence in JSX keeps its pieces of screen in place, in either word order", () => {
  const bold = createElement("b", null, "lab-mon");
  assert.equal(tx("대상 {0} 확인", ["lab-mon"]), "대상 lab-mon 확인");                       // texts and numbers: a plain string
  assert.equal(renderToStaticMarkup(createElement("p", null, tx("대상 {0} 확인", [bold]))), "<p>대상 <b>lab-mon</b> 확인</p>");
  assert.equal(renderToStaticMarkup(createElement("p", null, tx("{0}{1}입니다.", [null, false]))), "<p>입니다.</p>");   // nothing is shown for a missing value
  // a sentence inside a sentence
  const inner = tx(", 등급 {0}", [createElement("b", null, "GOLD")]);
  assert.equal(renderToStaticMarkup(createElement("p", null, tx("대상 {0}{1}입니다.", ["a", inner]))), "<p>대상 a, 등급 <b>GOLD</b>입니다.</p>");
  assert.deepEqual(sentence("{0}개 중 {1}개", [5, 2]), ["5개 중 2개"]);
  assert.equal(tx("값 없음").type, undefined);
  assert.equal(tx("{0}", [bold]).type, Fragment);
});

test("the unified console's own text is English when English is chosen", () => {
  setLang("en");
  try {
    assert.equal(t("운영 작업 공간"), "Operations workspace");
    assert.equal(t("AI 장애 대응"), "AI incident response");
    assert.equal(t("중앙 관리"), "Central management");
  } finally { setLang("ko"); }
});
