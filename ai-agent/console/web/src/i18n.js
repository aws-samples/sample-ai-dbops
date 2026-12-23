// 화면 언어. 코드에 적힌 한국어가 원문이고, 영어는 i18n-en.js 에서 한국어 원문을 키로 찾는다.
//   t("저장")                         → "저장" | "Save"
//   t("작업 {0}개", [n])               → 값은 {0}, {1} 자리에 들어간다
//   tx("대상 {0} 확인", [<b>…</b>])    → JSX 안의 문장 (i18n-jsx.js). 값이 화면 조각이어도 된다
//   ko("지지")                        → 화면 문구가 아니라 일부러 한국어인 글(서버가 주는 값과 맞춰 보는 글 등). 그대로 돌려준다
// 고른 언어는 브라우저에 저장하고(dbops.lang), 바꾸면 화면을 다시 불러온다: 모듈이 처음 읽힐 때 만든 문구(메뉴 이름 등)까지 바뀌어야 하기 때문이다.
// 영어 문구가 없는 원문은 한국어 그대로 보인다. 이 파일과 i18n-jsx.js 는 세 콘솔(설치, 통합, 중앙 관리)의 src 에 같은 내용으로 있다.
import en from "./i18n-en.js";

const STORE = "dbops.lang";
export const LANGS = [{ id: "ko", name: "한국어" }, { id: "en", name: "English" }];

function saved() {
  try { return globalThis.localStorage?.getItem(STORE); } catch { return null; }
}
let lang = saved() === "en" ? "en" : "ko";

export const getLang = () => lang;
export function setLang(next) {
  lang = next === "en" ? "en" : "ko";
  try { globalThis.localStorage?.setItem(STORE, lang); } catch { /* 저장소를 못 쓰는 브라우저: 이번 화면에서만 적용 */ }
  return lang;
}
// 상단 메뉴의 언어 전환 항목 (Cloudscape TopNavigation 의 utilities 에 넣는다). 고르면 저장하고 화면을 다시 불러온다
export function languageMenu() {
  return {
    type: "menu-dropdown", iconName: "globe", text: LANGS.find((item) => item.id === lang).name, ariaLabel: "언어 · Language",
    items: LANGS.map((item) => ({ id: item.id, text: item.name, disabled: item.id === lang })),
    onItemClick: ({ detail }) => { if (detail.id !== lang) { setLang(detail.id); globalThis.location?.reload(); } },
  };
}
// 날짜·시간을 적는 방식 (toLocaleString 의 첫 인자)
export const locale = () => (lang === "en" ? "en-US" : "ko-KR");
export const ko = (text) => text;

const find = (text) => (lang === "en" && Object.hasOwn(en, text) && en[text] ? en[text] : text);

export function t(text, values) {
  const found = find(text);
  return values ? found.replace(/\{(\d+)\}/g, (_, i) => String(values[i])) : found;
}

// 문장을 순서대로 나눈 것: 글은 문자열로, 화면 조각인 값은 그대로. 없는 값과 참·거짓은 JSX 처럼 보이지 않는다
export function sentence(text, values = []) {
  const parts = [];
  for (const part of find(text).split(/(\{\d+\})/)) {
    const at = /^\{(\d+)\}$/.exec(part);
    const v = at ? values[at[1]] : part;
    if (v == null || typeof v === "boolean" || v === "") continue;
    if (typeof v === "object") parts.push(v);
    else if (typeof parts[parts.length - 1] === "string") parts[parts.length - 1] += String(v);
    else parts.push(String(v));
  }
  return parts;
}
