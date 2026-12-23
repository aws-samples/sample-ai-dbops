// 서버가 만든 한국어 문구를 영어 화면에서 영어로 보여 준다.
//
// 화면 코드의 문구는 t("…") 가 옮긴다 (i18n.js). 서버가 보내는 문구(작업 제목과 결과, 점검 내용, 오류, 애드온 설명, 로그의 안내 줄)는
// 서버가 한국어로 만들어 저장하므로, 영어 화면에서는 화면에 그려진 글을 사전에서 찾아 바꾼다. 데이터는 건드리지 않는다:
// 입력 칸의 값과 서버로 다시 보내는 값은 한국어 그대로이고, 저장된 작업 기록도 어느 언어로든 볼 수 있다.
//
// 사전은 한국어 문장 → 영어 문장이다 (i18n-server-en.js, 그리고 화면 문구의 i18n-en.js). 값이 들어가는 문장은 {0}, {1} 로 적는다:
//   "보안 그룹 {0}개 · {1}": "{0} security groups · {1}"
// 찾는 순서: 문장 그대로 → 값이 들어가는 문장 → " · " 나 문장 단위로 나눠서 조각마다. 사전에 없는 글은 한국어 그대로 남는다.
// 값 자리에 들어간 글도 문장이면 옮긴다("{0} 실패"의 {0}).
// 이 파일은 세 콘솔(설치, 통합, 중앙 관리)의 src 에 같은 내용으로 있다.
const HANGUL = /[ㄱ-ㆎ가-힣]/;
// 값 자리: {0}, 이름 붙은 {label}, 그리고 서버가 나중에 채우는 %s·%d
const PLACE = /\{(\w+)\}|%[sd]/g;
const PLACE_SPLIT = /(\{\w+\}|%[sd])/;
const isPlace = (part) => /^(\{\w+\}|%[sd])$/.test(part);
// 조각으로 이어 붙이는 문장의 앞머리 ("· 적용 기록 있음", ", VPC 피어링"): 나눠서 찾을 때는 앞머리 없이 찾는다
const LEAD = /^(?:·|,|—)\s+/;
const escape = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
// 조각으로 나눠 볼 구분자. 앞에 있는 것부터 시도한다
const SEPARATORS = [" · ", " — ", " | ", ": ", ", ", " / ", "="];      // "=": 로그의 이름=값 ("pg_version=미지정")

export function makeTranslator(...dictionaries) {
  const exact = new Map();
  const patterns = [];
  const cache = new Map();
  // 사전을 더한다 (먼저 더한 사전의 문장이 우선). 나중에 내려받은 사전도 이것으로 더한다
  function load(dictionary) {
    for (const [source, english] of Object.entries(dictionary || {})) add(source.trim(), String(english || "").trim());
    patterns.sort((a, b) => b.weight - a.weight);      // 글자가 많이 정해진 문장부터: "{0} 실패" 보다 "DB 등록 {0} 실패" 가 먼저
    cache.clear();
  }
  function add(ko, en) {
      if (!ko || !en) return;
      if (LEAD.test(ko) && LEAD.test(en)) add(ko.replace(LEAD, ""), en.replace(LEAD, ""));
      if (exact.has(ko)) return;
      if (!PLACE_SPLIT.test(ko)) { exact.set(ko, en); return; }
      const parts = ko.split(PLACE_SPLIT).filter((part) => part !== "");
      const fixed = parts.filter((part) => !isPlace(part));
      if (!fixed.some((part) => HANGUL.test(part))) return;       // "{0}: {1}" 같은 틀은 무엇에나 맞는다
      // 자리 이름 → 값의 순번. %s 는 나온 순서대로 센다
      const order = []; let unnamed = 0;
      // 맨 앞 자리 뒤의 빈칸과 맨 뒤 자리 앞의 빈칸은 없어도 된다: 로그의 "${BLUE}  모니터링 사용자 생성 - ${ENGINE}${NC}" 는
      // 색 값이 빈 채로 "  모니터링 사용자 생성 - MYSQL" 로 찍히고, 화면의 글은 앞뒤 빈칸을 뗀 뒤에 견준다
      const last = parts.length - 1;
      const body = parts.map((part, i) => {
        if (!isPlace(part)) {
          let lead = "", tail = "", text = part;
          // (빈칸뿐인 조각은 두 값을 가르는 자리이므로 그대로 둔다: "{0} {1}개")
          if (i === 1 && isPlace(parts[0]) && /^\s+\S/.test(text)) { lead = "\\s*"; text = text.replace(/^\s+/, ""); }
          if (i === last - 1 && isPlace(parts[last]) && /\S\s+$/.test(text)) { tail = "\\s*"; text = text.replace(/\s+$/, ""); }
          return lead + escape(text) + tail;
        }
        order.push(part[0] === "%" ? `%${unnamed++}` : part.slice(1, -1));
        return "([\\s\\S]*?)";      // 값이 비어 있어도 같은 문장이다: "보안 그룹 {0}개{1}"
      }).join("");
      patterns.push({
        // 값이 둘 이상이면 첫 값을 가장 길게 잡는 식도 둔다: "{0} {1}개{2}" 에 "S3 버킷 정책 1개" (첫 값이 "S3" 가 아니라 "S3 버킷 정책")
        test: new RegExp(`^${body}$`), en, order, long: order.length > 1 ? new RegExp(`^${body.replace("([\\s\\S]*?)", "([\\s\\S]*)")}$`) : null,
        anchor: fixed.reduce((a, b) => (b.length > a.length ? b : a), "").trim(),
        weight: fixed.join("").length,
        hangul: (fixed.join("").match(/[ㄱ-ㆎ가-힣]/g) || []).length,
      });
  }
  dictionaries.forEach(load);

  function sentence(core, depth) {
    const known = exact.get(core);
    if (known) return known;
    // 화면이 영어로 붙인 이름("Status: ") 뒤의 서버 문구는 이름을 떼고 찾는다. 이름째로 찾으면 값으로 시작하는 문장
    // ("{0}개 계정의 … 검증 완료")의 첫 값이 이름까지 삼켜 "… for Status: 1 accounts" 가 된다
    const label = depth < 4 && /^([A-Za-z][A-Za-z0-9 .\/-]{0,30}: )(.*[ㄱ-ㆎ가-힣].*)$/.exec(core);
    if (label) {
      const rest = translate(label[2], depth + 1);
      if (!HANGUL.test(rest)) return label[1] + rest;
    }
    if (depth < 4 && core.length <= 2000) {
      for (const pattern of patterns) {
        if (!core.includes(pattern.anchor)) continue;
        for (const test of [pattern.test, pattern.long]) {
          const found = test && test.exec(core);
          if (!found) break;
          const values = {};
          pattern.order.forEach((place, i) => { if (values[place] === undefined) values[place] = translate(found[i + 1], depth + 1); });
          // 짧은 틀("기본 {0}")이 다른 문장을 통째로 값으로 삼키지 않게: 값에 한국어가 남으면 그 틀이 아니다
          if (pattern.hangul < 8 && Object.values(values).some((value) => HANGUL.test(value))) continue;
          let unnamed = 0;
          return pattern.en.replace(PLACE, (whole, name) => values[whole[0] === "%" ? `%${unnamed++}` : name] ?? "").trim();
        }
      }
    }
    return null;
  }

  function pieces(core, depth) {
    if (depth >= 4) return null;
    // 영어로 시작하고 한국어 문구가 뒤따르는 글: 화면이 영어로 붙인 이름 뒤의 서버 문구("Status: 최근 실행 완료: …"),
    // 값과 문구를 이어 붙인 글("GRANT SELECT ON 사용자 스키마마다 (시스템 스키마 제외)"). 한국어가 시작하는 낱말부터 따로 찾는다
    const cut = core.lastIndexOf(" ", core.search(HANGUL)) + 1;
    if (cut > 0) {
      const rest = translate(core.slice(cut), depth + 1);
      if (!HANGUL.test(rest)) return core.slice(0, cut) + rest;
    }
    // 서버가 " 또는 " 으로 이어 붙인 조건들: "≥ 80 또는 직전 1시간 평균의 2.5배 이상 (현재값 ≥ 40)"
    if (core.includes(" 또는 ")) {
      const parts = core.split(" 또는 ").map((part) => translate(part, depth + 1));
      if (!parts.some((part) => HANGUL.test(part))) return parts.join(" or ");
    }
    // 문장 여러 개: 마침표 뒤의 빈칸에서 나눈다. 사전의 한 항목이 두세 문장일 수 있으므로 앞에서부터 가장 길게 맞는 묶음을 찾는다
    const split = core.split(/([.!?]\s+)/);
    if (split.length > 1) {
      const units = [];
      for (let i = 0; i < split.length; i += 2) units.push([split[i] + (split[i + 1] || "").trimEnd(), (split[i + 1] || "").replace(/^[.!?]/, "")]);
      const join = (from, to) => units.slice(from, to).map(([text, gap], i) => text + (i < to - from - 1 ? gap : "")).join("");
      let done = "";
      for (let from = 0; from < units.length;) {
        let to = Math.min(units.length, from + 5), found = null;
        for (; to > from + 1; to -= 1) {
          if (to - from === units.length) continue;       // 전체는 이미 찾아봤다
          found = sentence(join(from, to), depth + 1);
          if (found) break;
        }
        if (!found) { to = from + 1; found = HANGUL.test(units[from][0]) ? translate(units[from][0], depth + 1) : units[from][0]; }
        done += found + units[to - 1][1];
        from = to;
      }
      if (done !== core) return done;
    }
    for (const separator of SEPARATORS) {
      if (!core.includes(separator)) continue;
      const parts = core.split(separator);
      // 이어 붙인 조각 몇 개가 한 문장일 수 있다("{0} · 다시 배포하면 적용됩니다"): 앞에서부터 가장 길게 맞는 묶음을 찾는다
      const done = [];
      for (let from = 0; from < parts.length;) {
        let to = Math.min(parts.length, from + 6), found = null;
        for (; to > from + 1; to -= 1) {
          if (to - from === parts.length) continue;       // 전체는 이미 찾아봤다
          found = sentence(parts.slice(from, to).join(separator), depth + 1);
          if (found) break;
        }
        if (!found) { to = from + 1; found = HANGUL.test(parts[from]) ? translate(parts[from], depth + 1) : parts[from]; }
        done.push(found);
        from = to;
      }
      if (done.join(separator) !== core) return done.join(separator);
    }
    // 두 언어로 적힌 줄 (스크립트의 로그: "Deploying Grafana on EKS / EKS 에 Grafana 배포 중..."): 영어 쪽만 보인다.
    // 영어 쪽이 낱말 셋 이상인 문장일 때만: "MySQL / 한국어 설명" 같은 글에서 뒤를 떼어 내지 않는다
    const both = /^(.*\S) \/ (\S.*)$/.exec(core);
    if (both && !HANGUL.test(both[1]) && HANGUL.test(both[2]) && both[1].trim().split(/\s+/).length >= 3) return both[1];
    // 끝의 괄호: "이름 (설명)"
    const tail = /^(.*\S)\s*\(([^()]*)\)$/.exec(core);
    if (tail) {
      // 괄호째 적힌 문장일 수도 있다: "(Prometheus 보관 {0}, PV {1})"
      const whole = sentence(`(${tail[2]})`, depth + 1);
      const [head, inside] = [translate(tail[1], depth + 1), whole ? whole.slice(1, -1) : translate(tail[2], depth + 1)];
      if (head !== tail[1] || inside !== tail[2]) return `${head} (${inside})`;
    }
    return null;
  }

  function translate(text, depth = 0) {
    if (typeof text !== "string" || !HANGUL.test(text)) return text;
    const cached = cache.get(text);
    if (cached !== undefined) return cached;
    const lead = /^\s*/.exec(text)[0], trail = /\s*$/.exec(text)[0];
    const core = text.slice(lead.length, text.length - trail.length);
    let out;
    if (core.includes("\n")) out = core.split("\n").map((line) => translate(line, depth)).join("\n");
    else {
      // 로그 줄의 머리표([INFO], [STEP], [2/10], [app-signals], "→" …): 문장은 머리표 없이 찾는다
      // 머리표 뒤에 시각이 붙기도 한다(자동 디스커버리의 로그: "[INFO] 2026-12-14 19:00:02 …")
      const tag = /^((?:(?:\[[A-Za-z0-9][A-Za-z0-9 _\/-]{0,20}\]|[→▶▸•✓✔])\s+)?(?:\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\S*\s+)?)(\S.*)$/.exec(core);
      // 마침표가 붙은 채로 온 낱말 문구("설치된 애드온 없음."): 마침표 없이 사전에 있으면 그것을 쓴다
      const stop = /^(.*[^.!?\s])([.!?])$/.exec(core);
      const bare = () => { const found = stop && sentence(stop[1], depth); return found ? found.replace(/[.!?]$/, "") + stop[2] : null; };
      out = sentence(core, depth) ?? (tag && tag[1] ? tag[1] + translate(tag[2], depth) : null) ?? bare() ?? pieces(core, depth) ?? core;
    }
    out = lead + out + trail;
    if (cache.size > 20000) cache.clear();
    cache.set(text, out);
    return out;
  }
  translate.add = load;
  return translate;
}

// 화면에 그려지는 글을 지켜보며 바꾼다. 사용자가 쓰는 칸과 편집기 안의 글은 건드리지 않는다
const SKIP = "textarea, input, [contenteditable=''], [contenteditable='true'], .ace_editor, [data-i18n-skip]";
const ATTRIBUTES = ["placeholder", "title", "aria-label"];

export function watch(root, translate) {
  // 일부만 옮겨진 글(사전에 없는 조각이 남은 글)은 원문을 기억해 둔다: 사전이 더 들어오면 원문에서 다시 옮긴다
  const partial = new WeakMap();
  const text = (node) => {
    const value = node.nodeValue;
    if (!value || !HANGUL.test(value) || node.parentElement?.closest(SKIP)) return;
    const kept = partial.get(node);
    const source = kept && kept.shown === value ? kept.source : value;
    const out = translate(source);
    if (HANGUL.test(out) && out !== source) partial.set(node, { source, shown: out }); else partial.delete(node);
    if (out !== value) node.nodeValue = out;
  };
  const attributes = (element) => {
    for (const name of ATTRIBUTES) {
      const value = element.getAttribute(name);
      if (!value || !HANGUL.test(value)) continue;
      const out = translate(value);
      if (out !== value) element.setAttribute(name, out);
    }
  };
  const walk = (node) => {
    if (node.nodeType === 3) { text(node); return; }
    if (node.nodeType !== 1 || node.closest(SKIP)) return;
    attributes(node);
    const walker = node.ownerDocument.createTreeWalker(node, 5);      // 글과 요소
    while (walker.nextNode()) {
      if (walker.currentNode.nodeType === 3) text(walker.currentNode); else attributes(walker.currentNode);
    }
  };
  const observer = new MutationObserver((records) => {
    for (const record of records) {
      if (record.type === "characterData") text(record.target);
      else if (record.type === "attributes") attributes(record.target);
      else record.addedNodes.forEach(walk);
    }
  });
  observer.observe(root, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTRIBUTES });
  walk(root);
  const stop = () => observer.disconnect();
  stop.rescan = () => walk(root);
  return stop;
}

// 영어 화면일 때만 사전을 내려받아 화면의 글을 지켜본다. load 는 사전 모듈을 가져오는 import() 들을 돌려준다
// (앞에 있는 사전이 먼저다: 서버 문구 사전, 그다음 화면 문구 사전).
// 이 파일은 콘솔마다 따로 있으므로(같은 내용의 사본) 지켜보는 번역기는 화면에 하나만 두고 함께 쓴다.
const shared = () => (globalThis.__dbopsDisplay ||= { translate: null, rescan: null, waiting: [] });

export function startDisplay(lang, load) {
  if (lang !== "en" || typeof document === "undefined") return;
  Promise.all(load()).then((modules) => {
    const state = shared();
    state.translate = makeTranslator(...modules.map((module) => module.default));
    state.waiting.splice(0).forEach((dictionary) => state.translate.add(dictionary));
    state.rescan = watch(document.body, state.translate).rescan;
  });
}

// 한 화면에서만 쓰는 큰 사전(진단·조치 카탈로그)은 그 화면이 열릴 때 내려받아 더한다
export function addDictionary(lang, load) {
  if (lang !== "en" || typeof document === "undefined") return;
  load().then((module) => {
    const state = shared();
    if (!state.translate) { state.waiting.push(module.default); return; }
    state.translate.add(module.default);
    state.rescan();
  });
}

// 화면 밖으로 나가는 글(복사, 내려받기)을 화면과 같은 사전으로 옮긴다. 영어 화면이 아니면 그대로
export function translateText(text) {
  const state = shared();
  return state.translate ? state.translate(text) : text;
}
