import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { t, sentence, ko, getLang, setLang, locale } from "../src/i18n.js";
import en from "../src/i18n-en.js";
import { ADDON_PAGES, waitingDatabases } from "../src/install-state.js";
import { formatLocalTime } from "../src/time.js";

const SRC = new URL("../src/", import.meta.url);

test("Korean is the default and the text in the code is shown as written", () => {
  assert.equal(getLang(), "ko");
  assert.equal(locale(), "ko-KR");
  assert.equal(t("설정 저장"), "설정 저장");
  assert.equal(t("계정 {0}", ["111122223333"]), "계정 111122223333");
  assert.deepEqual(sentence("상태: {0}", [undefined]), ["상태: "]);   // a sentence in JSX shows nothing for a missing value
  assert.equal(t("값 {0}", [undefined]), "값 undefined");            // a template literal writes it out, as before
  assert.equal(ko("지지"), "지지");
});

test("English comes from the dictionary, values go into their places, and unknown text stays Korean", () => {
  setLang("en");
  try {
    assert.equal(locale(), "en-US");
    assert.equal(t("설정 저장"), "Save settings");
    assert.equal(t("{0}단계 중 {1}단계", [5, 2]), "Step 2 of 5");   // the order of values may differ between the languages
    assert.equal(t("사전에 없는 문구"), "사전에 없는 문구");
    assert.deepEqual(sentence("상태: {0}", ["ok"]), ["Status: ok"]);
    const piece = { type: "b" };                                    // a piece of screen is kept as it is, between the texts
    assert.deepEqual(sentence("상태: {0}", [piece]), ["Status: ", piece]);
    assert.equal(ko("지지"), "지지");                                // text that is Korean on purpose stays Korean
    assert.doesNotMatch(formatLocalTime("2026-12-10T15:00:00Z"), /[가-힣]/);
    // text made when a module is first read keeps the language of that moment: the console reloads the page on a switch
    assert.equal(ADDON_PAGES[0].name, "커스텀 메트릭 등급");
    const w = waitingDatabases([{ identifier: "tgtdb-mysql-1", account: "444455556666" }], "111122223333");
    assert.deepEqual(w.labels, ["tgtdb-mysql-1 (account 444455556666)"]);
    assert.match(w.how, /^For DBs in another account, create the \/db-monitoring\/<DB identifier>\/credentials secret/);
  } finally { setLang("ko"); }
});

test("a language other than English falls back to Korean", () => {
  assert.equal(setLang("fr"), "ko");
});

// every t("…") / tx("…") text in the sources: the first argument, a plain string in double or single quotes
function texts() {
  const found = new Set();
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const at = new URL(e.name + (e.isDirectory() ? "/" : ""), dir);
      if (e.isDirectory()) walk(at);
      else if (/\.jsx?$/.test(e.name) && !/^i18n(-en|-jsx|-display|-server-en|-log-en)?\.js$/.test(e.name)) {
        const code = fs.readFileSync(at, "utf8");
        for (const m of code.matchAll(/\b(?:t|tx|tr|trx)\(\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')/g)) found.add(m[1][0] === '"' ? JSON.parse(m[1]) : m[1].slice(1, -1).replace(/\\'/g, "'"));
      }
    }
  };
  walk(SRC);
  return found;
}

test("every text on the installer screens has an English text with the same value places", () => {
  const used = texts();
  assert.ok(used.size > 400, `found only ${used.size} texts`);
  const places = (s) => (s.match(/\{\d+\}/g) || []).sort().join("");
  const missing = [...used].filter((k) => !en[k]);
  assert.deepEqual(missing, [], "add these to src/i18n-en.js");
  assert.deepEqual([...used].filter((k) => places(k) !== places(en[k])), [], "the {n} places differ");
  assert.deepEqual(Object.keys(en).filter((k) => !used.has(k)), [], "no longer used: remove from src/i18n-en.js");
  assert.deepEqual(Object.values(en).filter((v) => /[가-힣]/.test(v)), []);
});
