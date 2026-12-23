// 애플리케이션 (Application Signals) 화면의 표시 규칙. React·DOM 을 쓰지 않는 순수 함수만 둔다 (node:test 로 검증).
// 서버 응답 모양은 /api/appsignals/* (console/appsignals_routes.py) 와 같다. 수집하지 않은 값(null)은 0 으로 바꾸지 않는다.
import { fmtTime } from "./format.js";
import { investigationStartResult } from "./start-result.js";
import { t as tr } from "./i18n.js";

// ── 경로 ──
export const APPSIGNALS_HOME = "#/appsignals";
export const SERVICE_NAME_RE = /^[A-Za-z0-9._-]{1,63}$/;
export const TRACE_ID_RE = /^1-[0-9a-f]{8}-[0-9a-f]{24}$/;
export const TARGET_PREFIX = "svc-";

export const APPSIGNALS_TABS = [
  { id: "services", label: tr("서비스"), href: "#/appsignals" },
  { id: "dependencies", label: tr("의존성"), href: "#/appsignals/dependencies" },
  { id: "slo", label: "SLO", href: "#/appsignals/slo" },
  { id: "traces", label: tr("트레이스"), href: "#/appsignals/traces" },
];
const TAB_SUBS = new Set(["dependencies", "slo", "traces"]);

export const OVERVIEW_MINUTES = [15, 30, 60, 180];
export const TRACE_FILTERS = [
  { id: "all", label: tr("전체") },
  { id: "fault", label: tr("장애 (5xx)") },
  { id: "error", label: tr("오류 (4xx)") },
  { id: "slow", label: tr("느림 (1초 이상)") },
];
const FILTER_IDS = new Set(TRACE_FILTERS.map((f) => f.id));

// '#/appsignals…' 만 해석한다. 형식이 맞지 않으면 null (공통 셸이 '존재하지 않는 화면'으로 처리).
export function parseAppSignalsRoute(hash) {
  const value = String(hash || "");
  const [path, query = ""] = value.split("?");
  const parts = path.split("/");
  if (parts[0] !== "#" || parts[1] !== "appsignals") return null;
  if (parts.length === 2) return query ? null : { sub: "services", id: null };
  if (parts.length === 3 && TAB_SUBS.has(parts[2])) {
    // 조회 조건은 트레이스 탭에만 붙는다 (서비스 상세에서 넘어올 때)
    if (query && parts[2] !== "traces") return null;
    return { sub: parts[2], id: null };
  }
  if (parts.length !== 4) return null;
  if (parts[2] === "service" && SERVICE_NAME_RE.test(parts[3]) && (!query || query === "start=1")) return { sub: "service", id: parts[3] };
  if (query) return null;
  if (parts[2] === "trace" && TRACE_ID_RE.test(parts[3])) return { sub: "trace", id: parts[3] };
  return null;
}

export function activeTab(sub) {
  return sub === "service" ? "services" : sub === "trace" ? "traces" : TAB_SUBS.has(sub) ? sub : "services";
}

// 상세 화면(서비스 상세·트레이스 상세)에서 이미 선택된 탭을 누르면 그 탭의 목록으로 돌아간다.
// 탭 컴포넌트는 선택된 탭을 다시 눌러도 알려 주지 않으므로, 돌아갈 주소를 여기서 정한다 (목록 화면에서는 null).
export function detailTabHref(sub, clickedHref) {
  if (sub !== "service" && sub !== "trace") return null;
  const own = APPSIGNALS_TABS.find((t) => t.id === activeTab(sub));
  return own && clickedHref === own.href ? own.href : null;
}

export function serviceHref(name) {
  return SERVICE_NAME_RE.test(String(name || "")) ? `#/appsignals/service/${name}` : APPSIGNALS_HOME;
}

export function traceHref(id) {
  return TRACE_ID_RE.test(String(id || "")) ? `#/appsignals/trace/${id}` : "#/appsignals/traces";
}

export function tracesHref({ service, filter, minutes } = {}) {
  const q = [];
  if (SERVICE_NAME_RE.test(String(service || ""))) q.push(`service=${service}`);
  if (FILTER_IDS.has(filter) && filter !== "all") q.push(`filter=${filter}`);
  if (OVERVIEW_MINUTES.includes(Number(minutes)) && Number(minutes) !== 30) q.push(`minutes=${Number(minutes)}`);
  return `#/appsignals/traces${q.length ? `?${q.join("&")}` : ""}`;
}

// 트레이스 탭의 조회 조건. 주소의 값은 서버와 같은 규칙으로 걸러서만 쓴다 (서버도 다시 검사한다).
export function traceQuery(hash) {
  const query = String(hash || "").split("?")[1] || "";
  const raw = Object.fromEntries(query.split("&").filter(Boolean).map((kv) => {
    const [k, v = ""] = kv.split("=");
    let value = v;
    try { value = decodeURIComponent(v); } catch { value = ""; }
    return [k, value];
  }));
  return {
    service: SERVICE_NAME_RE.test(raw.service || "") ? raw.service : "",
    filter: FILTER_IDS.has(raw.filter) ? raw.filter : "all",
    minutes: OVERVIEW_MINUTES.includes(Number(raw.minutes)) ? Number(raw.minutes) : 30,
  };
}

export function tracesPath({ service, minutes = 30, filter = "all" } = {}) {
  if (!SERVICE_NAME_RE.test(String(service || ""))) return null;
  const m = OVERVIEW_MINUTES.includes(Number(minutes)) ? Number(minutes) : 30;
  return `/api/appsignals/traces?service=${encodeURIComponent(service)}&minutes=${m}&filter=${FILTER_IDS.has(filter) ? filter : "all"}`;
}

export function overviewPath(minutes = 60) {
  return `/api/appsignals/overview?minutes=${OVERVIEW_MINUTES.includes(Number(minutes)) ? Number(minutes) : 60}`;
}

export function servicePath(name, minutes = 60) {
  if (!SERVICE_NAME_RE.test(String(name || ""))) return null;
  return `/api/appsignals/services/${encodeURIComponent(name)}?minutes=${OVERVIEW_MINUTES.includes(Number(minutes)) ? Number(minutes) : 60}`;
}

export function healthPath(name) {
  return SERVICE_NAME_RE.test(String(name || "")) ? `/api/appsignals/services/${encodeURIComponent(name)}/health` : null;
}

export function tracePath(id) {
  return TRACE_ID_RE.test(String(id || "")) ? `/api/appsignals/traces/${id}` : null;
}

// ── 값 표시: 수집하지 않은 값은 "수집 없음" (0 과 구분) ──
export const NOT_COLLECTED = tr("수집 없음");

function finite(v) {
  return v !== null && v !== undefined && v !== "" && typeof v !== "boolean" && Number.isFinite(Number(v));
}

export function countText(v) {
  return finite(v) ? Number(v).toLocaleString("ko-KR", { maximumFractionDigits: 0 }) : NOT_COLLECTED;
}

export function msText(v) {
  if (!finite(v)) return NOT_COLLECTED;
  const n = Number(v);
  return n >= 1000 ? `${(n / 1000).toLocaleString("ko-KR", { maximumFractionDigits: 2 })} s`
    : `${n.toLocaleString("ko-KR", { maximumFractionDigits: n >= 100 ? 0 : 1 })} ms`;
}

export function pctText(v, digits = 2) {
  return finite(v) ? `${Number(v).toLocaleString("ko-KR", { maximumFractionDigits: digits })}%` : NOT_COLLECTED;
}

// 서비스 한 행의 골든 시그널. collected.<지표> 가 false 면 값이 있어도 수집 없음으로 본다.
export function goldenCells(row) {
  const g = row?.golden || {};
  const c = row?.collected || {};
  const has = (flag, v) => (c[flag] === false ? null : v);
  return {
    requests: countText(has("latency", g.requests)),
    p99: msText(has("latency", g.latency_p99_ms)),
    fault: countText(has("fault", g.fault)),
    faultRate: pctText(has("fault", has("latency", g.fault_rate_pct))),
    error: countText(has("error", g.error)),
    faulty: c.fault !== false && finite(g.fault) && Number(g.fault) > 0,
  };
}

export function sloSummaryText(slo) {
  if (!slo || !finite(slo.total)) return NOT_COLLECTED;
  if (Number(slo.total) === 0) return tr("없음");
  return Number(slo.breaching) > 0 ? tr("{0}개 중 위반 {1}", [slo.total, slo.breaching]) : tr("{0}개 정상 범위", [slo.total]);
}

// ── 화면 상태 (§5.4): 빈 화면과 오류를 정상 화면과 구분 ──
export const AGENT_UNAVAILABLE_TEXT = tr("AI 에이전트가 아직 구성되지 않았습니다.");
export const INTERNAL_ERROR_TEXT = tr("요청을 처리하지 못했습니다");
const SCOPE_LABEL = {
  services: tr("서비스 목록"), metrics: tr("지표"), slo: "SLO", slos: "SLO", slo_budget: tr("SLO 오류 예산"), operations: tr("오퍼레이션"), dependencies: tr("의존성"),
  dependents: tr("호출하는 서비스"), traces: tr("트레이스"), health: tr("상태 점검"),
};

// 콘솔 서버에 /api/appsignals 경로가 없을 때: 코드 없는 404 (알 수 없는 경로) 또는 AI 스택 검사에 가로막힌 503.
// 이 화면의 경로는 AI 스택 검사보다 앞에서 처리되므로, 둘 다 서버가 이 모듈을 올리지 못했다는 뜻이다.
export const MODULE_MISSING_TEXT = tr("이 콘솔 서버가 애플리케이션 화면 API(/api/appsignals)를 제공하지 않습니다. 콘솔을 최신 릴리스로 올렸는지, 서버 시작 로그에 appsignals 모듈 로드 오류가 없는지 확인하세요.");

// 서버 오류 → 화면 문구. internal 은 상세를 붙이지 않는다 (서버도 보내지 않는다).
export function errorView(error) {
  if (!error) return null;
  const code = error.code || "";
  const status = Number(error.status) || 0;
  if (code === "internal") return { code, text: INTERNAL_ERROR_TEXT, retry: true };
  // 이 모듈이 내는 404 에는 항상 code(not_found)가 있다. 코드 없는 404 는 경로 자체가 없다는 뜻이므로
  // "서비스/트레이스를 찾을 수 없음"으로 읽히지 않게 한다 (서비스 상세·트레이스·SLO 탭 공통)
  if (status === 404 && !code) return { code: "module_missing", text: MODULE_MISSING_TEXT, retry: true };
  if (code === "agent_unavailable") return { code, text: error.message || AGENT_UNAVAILABLE_TEXT, retry: true };
  if (code === "not_found" || status === 404) return { code: code || "not_found", text: error.message || tr("찾을 수 없습니다"), retry: false };
  return { code, text: error.message || INTERNAL_ERROR_TEXT, retry: status === 0 || status >= 500 || status === 429 };
}

// 구간 조회가 실패하면 서버는 목록 대신 null 을 준다 (errors[] 에 이유). 빈 목록("없음")과 구분한다.
export function sectionCollected(rows) {
  return Array.isArray(rows);
}

export function sectionCounter(rows) {
  return Array.isArray(rows) ? `(${rows.length})` : `(${NOT_COLLECTED})`;
}

export function sectionEmptyText(rows, noneText, label) {
  return Array.isArray(rows) ? noneText : tr("{0} 불러오지 못했습니다 ({1}). 없다는 뜻이 아닙니다.", [label, NOT_COLLECTED]);
}

export function sectionErrors(errors) {
  return (Array.isArray(errors) ? errors : []).map((e) => ({
    scope: e.scope || "", label: SCOPE_LABEL[e.scope] || e.scope || tr("일부 구간"), detail: String(e.error || ""),
  }));
}

// 조회 경로(GET)에서만 쓴다: agent_unavailable 은 조사 시작(POST)에서는 정상적인 "AI 스택 없음" 응답이다.
export function moduleMissing(error) {
  return !!error && ((Number(error.status) === 404 && !error.code) || error.code === "agent_unavailable");
}

export function overviewState(data, error) {
  if (!data) {
    if (!error) return { kind: "loading" };
    return moduleMissing(error) ? { kind: "error", code: "module_missing", text: MODULE_MISSING_TEXT, retry: true }
      : { kind: "error", ...errorView(error) };
  }
  const expected = Array.isArray(data.expected) ? data.expected : [];
  const reported = expected.filter((e) => e.reported).length;
  const missing = expected.filter((e) => !e.reported).map((e) => e.service);
  if (data.state === "no_cluster") {
    return {
      kind: "no_cluster", title: tr("모니터링 클러스터가 선택되지 않았습니다"),
      body: [
        tr("이 콘솔에 EKS 클러스터 이름이 설정되어 있어야 합니다 (웹 콘솔: 배포할 때 선택한 클러스터, 로컬 실행: DBOPS_EKS_CLUSTER)."),
        tr("그 클러스터에 Amazon CloudWatch Observability 애드온과 Application Signals 가 켜져 있어야 합니다."),
        tr("계측된 워크로드가 요청을 받아야 서비스·지표·트레이스가 보입니다."),
      ],
      expected: expected.length, reported, missing,
    };
  }
  if (data.state === "no_services" || !(data.services || []).length) {
    return {
      kind: "no_services",
      title: expected.length ? tr("아직 보고된 서비스가 없습니다 ({0}개 중 {1}개)", [expected.length, reported]) : tr("아직 보고된 서비스가 없습니다"),
      body: [
        tr("클러스터에 Amazon CloudWatch Observability 애드온이 설치되어 있고 Application Signals 가 켜져 있어야 합니다."),
        tr("워크로드에 자동 계측 어노테이션이 있어야 합니다 (어노테이션을 붙인 뒤 Pod 를 다시 시작)."),
        tr("서비스가 요청을 받아야 합니다. 트래픽이 없으면 지표와 트레이스가 만들어지지 않습니다."),
      ],
      expected: expected.length, reported, missing, cluster: data.cluster || "",
    };
  }
  return { kind: "ok", expected: expected.length, reported, missing, cluster: data.cluster || "" };
}

export function expectedText(state) {
  if (!state || !state.expected) return "";
  return state.missing.length
    ? tr("조사 대상 서비스 {0}개 중 {1}개 보고됨 · 아직 없음: {2}", [state.expected, state.reported, state.missing.join(", ")])
    : tr("조사 대상 서비스 {0}개 모두 보고됨", [state.expected]);
}

export function windowText(w) {
  if (!w) return "";
  const period = finite(w.period_s) ? tr(" · {0} 단위", [Number(w.period_s) >= 60 ? tr("{0}분", [Number(w.period_s) / 60]) : tr("{0}초", [w.period_s])]) : "";
  return finite(w.minutes) ? tr("최근 {0}분{1}", [w.minutes, period]) : "";
}

// ── SLO ──
const SLO_STATUS = {
  OK: ["success", tr("정상")], WARNING: ["warning", tr("주의")], BREACHED: ["error", tr("위반")],
  INSUFFICIENT_DATA: ["pending", tr("데이터 부족")],
};

export function sloStatus(status) {
  // 상태가 비어 있으면 (예산 보고서를 받지 못한 SLO) 정상으로 보이지 않게 한다
  const [type, label] = SLO_STATUS[status] || (status ? ["info", status] : ["pending", tr("확인 불가")]);
  return { type, label };
}

export const SLO_EMPTY_TEXT = tr("SLO 가 없습니다. SLO 는 오퍼레이션이 지표를 보고한 뒤에 만들 수 있습니다");

export function sloState(data, error) {
  if (!data) return error ? { kind: "error", ...errorView(error) } : { kind: "loading" };
  if (data.state === "no_cluster") return { kind: "no_cluster", title: tr("모니터링 클러스터가 선택되지 않았습니다") };
  if (data.state === "none" || !(data.slos || []).length) return { kind: "none", title: SLO_EMPTY_TEXT };
  return { kind: "ok" };
}

// 지연 SLO 만 임계(예: 1,000 ms 이하)를 적는다. 가용성 SLO 의 기준은 목표 비율 그 자체다.
export function sloGoalText(slo) {
  const kind = slo.kind === "latency" ? tr("지연") : slo.kind === "availability" ? tr("가용성") : slo.kind || "-";
  const threshold = slo.kind === "latency" && finite(slo.threshold)
    ? ` ≤ ${Number(slo.threshold).toLocaleString("ko-KR")}${slo.unit ? ` ${slo.unit}` : ""}` : "";
  return `${kind}${threshold}`;
}

// ── 의존성 ──
const REMOTE_TYPE = { service: tr("서비스"), database: tr("데이터베이스"), cache: tr("캐시"), aws: tr("AWS 서비스"), other: tr("기타") };

export function remoteTypeLabel(type) {
  return REMOTE_TYPE[type] || type || tr("기타");
}

// 서비스별 상세 응답의 map 을 하나로 합친다 (노드는 id, 간선은 from→to 로 중복 제거).
export function mergeMaps(maps) {
  const nodes = new Map();
  const edges = new Map();
  for (const m of maps || []) {
    for (const n of m?.nodes || []) {
      if (!n || typeof n.id !== "string" || !n.id) continue;
      const prev = nodes.get(n.id);
      // 같은 이름이 서비스로도 보고되면 서비스로 표시 (다른 서비스의 의존성 쪽에서는 remote 로만 보이므로)
      if (!prev || (prev.kind !== "service" && n.kind === "service")) nodes.set(n.id, { id: n.id, kind: n.kind || "other" });
    }
    for (const e of m?.edges || []) {
      if (!e || !e.from || !e.to) continue;
      const key = `${e.from}\u0000${e.to}`;
      if (!edges.has(key)) edges.set(key, { from: e.from, to: e.to, calls: e.calls ?? null, fault: e.fault ?? null });
    }
  }
  for (const e of edges.values()) {
    for (const id of [e.from, e.to]) if (!nodes.has(id)) nodes.set(id, { id, kind: "other" });
  }
  return { nodes: [...nodes.values()], edges: [...edges.values()] };
}

const KIND_ORDER = { service: 0, database: 1, cache: 2, aws: 3, other: 4 };

// SVG 좌표 계산 (왼쪽에서 오른쪽으로 호출 방향). 순환이 있어도 끝난다.
export function mapLayout(map, { colWidth = 250, rowHeight = 58, nodeWidth = 190, nodeHeight = 36, pad = 12 } = {}) {
  const nodes = (map?.nodes || []).filter((n) => n && typeof n.id === "string" && n.id);
  const ids = new Set(nodes.map((n) => n.id));
  const edges = (map?.edges || []).filter((e) => e && ids.has(e.from) && ids.has(e.to) && e.from !== e.to);
  const layer = new Map(nodes.map((n) => [n.id, 0]));
  for (let pass = 0; pass < nodes.length; pass += 1) {
    let changed = false;
    for (const e of edges) {
      const next = layer.get(e.from) + 1;
      if (next > layer.get(e.to) && next < nodes.length) { layer.set(e.to, next); changed = true; }
    }
    if (!changed) break;
  }
  const connected = new Set(edges.flatMap((e) => [e.from, e.to]));
  const last = Math.max(0, ...layer.values());
  // 간선이 없는 저장소 노드는 서비스 열 옆에 둔다
  for (const n of nodes) if (!connected.has(n.id) && n.kind !== "service") layer.set(n.id, Math.max(1, last));
  const columns = new Map();
  for (const n of nodes) {
    const l = layer.get(n.id);
    if (!columns.has(l)) columns.set(l, []);
    columns.get(l).push(n);
  }
  const placed = new Map();
  for (const [l, list] of columns) {
    list.sort((a, b) => (KIND_ORDER[a.kind] ?? 9) - (KIND_ORDER[b.kind] ?? 9) || a.id.localeCompare(b.id));
    list.forEach((n, i) => placed.set(n.id, {
      id: n.id, kind: KIND_ORDER[n.kind] === undefined ? "other" : n.kind,
      label: n.id.length > 26 ? `${n.id.slice(0, 25)}…` : n.id,
      x: pad + l * colWidth, y: pad + i * rowHeight, width: nodeWidth, height: nodeHeight,
      href: n.kind === "service" && SERVICE_NAME_RE.test(n.id) ? serviceHref(n.id) : null,
    }));
  }
  const rows = Math.max(1, ...[...columns.values()].map((list) => list.length));
  const cols = Math.max(1, columns.size ? Math.max(...columns.keys()) + 1 : 1);
  return {
    width: pad * 2 + (cols - 1) * colWidth + nodeWidth,
    height: pad * 2 + (rows - 1) * rowHeight + nodeHeight,
    nodes: [...placed.values()],
    edges: edges.map((e) => {
      const a = placed.get(e.from);
      const b = placed.get(e.to);
      const forward = b.x >= a.x;
      const x1 = forward ? a.x + a.width : a.x;
      const x2 = forward ? b.x : b.x + b.width;
      const y1 = a.y + a.height / 2;
      const y2 = b.y + b.height / 2;
      const mid = (x1 + x2) / 2;
      return {
        from: e.from, to: e.to, calls: e.calls ?? null, fault: e.fault ?? null,
        faulty: finite(e.fault) && Number(e.fault) > 0,
        d: `M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2},${y2}`,
        labelX: mid, labelY: (y1 + y2) / 2 - 4,
      };
    }),
  };
}

// ── 트레이스 ──
export const TRACE_EMPTY_TEXT = tr("저장된(샘플링된) 트레이스가 없습니다");

export function traceListState(data, error) {
  if (!data) return error ? { kind: "error", ...errorView(error) } : { kind: "loading" };
  const counts = data.counts || {};
  const notes = [];
  if (data.sampled !== false) notes.push(tr("트레이스는 샘플링되어 저장됩니다. 트레이스 수는 요청 수가 아닙니다."));
  if (data.scan_complete === false) {
    // 덜 살폈을 때 빠지는 쪽은 언제나 오래된 쪽이다. 서버가 어디까지 살폈는지(scanned_from) 알려 주면 그 시각을 적는다
    const known = typeof data.scanned_from === "string" && Number.isFinite(Date.parse(data.scanned_from));
    notes.push(tr("조회 한도에 걸려 {0} 살폈습니다. 기간을 줄이면 더 정확합니다.", [known ? tr("{0} 이후만", [fmtTime(data.scanned_from)]) : tr("일부만")]));
  }
  return {
    kind: (data.traces || []).length ? "ok" : "empty", title: TRACE_EMPTY_TEXT, notes,
    summary: tr("살핀 트레이스 {0}건 · 5xx {1} · 4xx {2}", [countText(counts.scanned), countText(counts.fault), countText(counts.error)]),
  };
}

// "POST /orders". 메서드·경로를 모두 모르면 빈 문자열 (서버는 http 객체를 항상 주고 값만 null 로 둔다)
export function traceRequestText(http) {
  return [http?.method, http?.path].filter((v) => typeof v === "string" && v).join(" ");
}

export function traceRowStatus(t) {
  if (t?.fault) return { type: "error", label: tr("장애 (5xx)") };
  if (t?.error) return { type: "warning", label: tr("오류 (4xx)") };
  return { type: "success", label: tr("정상") };
}

const SPAN_KIND = { server: tr("서비스 구간"), client: tr("원격 호출"), db: tr("DB 호출"), aws: tr("AWS 호출"), local: tr("내부 처리") };

export function spanKindLabel(kind) {
  return SPAN_KIND[kind] || kind || tr("구간");
}

// 워터폴 배치: 부모-자식 순서(같은 부모 안에서는 시작 순), 막대 위치는 0..scale 눈금 (SVG viewBox 좌표).
export function waterfallLayout(trace, { scale = 1000, minWidth = 4 } = {}) {
  const spans = (trace?.spans || []).filter((s) => s && s.id !== undefined && s.id !== null);
  const byId = new Map(spans.map((s) => [String(s.id), s]));
  const children = new Map();
  const roots = [];
  for (const s of spans) {
    const parent = s.parent === null || s.parent === undefined ? null : String(s.parent);
    if (parent !== null && byId.has(parent) && parent !== String(s.id)) {
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(s);
    } else roots.push(s);
  }
  const start = (s) => (finite(s.start_offset_ms) ? Number(s.start_offset_ms) : 0);
  const byStart = (a, b) => start(a) - start(b);
  const ordered = [];
  const seen = new Set();
  const walk = (s, depth) => {
    const id = String(s.id);
    if (seen.has(id)) return;
    seen.add(id);
    ordered.push({ span: s, depth });
    for (const c of (children.get(id) || []).sort(byStart)) walk(c, depth + 1);
  };
  for (const r of roots.sort(byStart)) walk(r, 0);
  for (const s of spans) walk(s, 0);          // 순환 참조로 남은 구간
  const end = Math.max(0, ...spans.map((s) => start(s) + (finite(s.duration_ms) ? Number(s.duration_ms) : 0)));
  const total = Math.max(finite(trace?.duration_ms) ? Number(trace.duration_ms) : 0, end) || 1;
  let previousService = null;
  const rows = ordered.map(({ span: s, depth }) => {
    const measured = finite(s.duration_ms);
    const w = Math.max(minWidth, Math.round(((measured ? Number(s.duration_ms) : 0) / total) * scale));
    const x = Math.min(Math.max(0, Math.round((start(s) / total) * scale)), scale - Math.min(w, scale));
    const row = {
      id: String(s.id), depth, service: s.service || "", name: s.name || "", kind: s.kind || "local",
      kindLabel: spanKindLabel(s.kind), x, w: Math.min(w, scale),
      startMs: start(s), durationMs: measured ? Number(s.duration_ms) : null, durationText: msText(measured ? s.duration_ms : null),
      status: s.fault ? "fault" : s.error ? "error" : "ok",
      httpStatus: finite(s.http_status) ? Number(s.http_status) : null,
      sql: s.sql || null, exception: s.exception || null,
      serviceChanged: (s.service || "") !== previousService,
    };
    previousService = s.service || "";
    return row;
  });
  return {
    totalMs: total, totalText: msText(finite(trace?.duration_ms) ? trace.duration_ms : end || null), scale, rows,
    truncated: !!trace?.truncated, services: [...new Set(rows.map((r) => r.service).filter(Boolean))],
    faults: rows.filter((r) => r.status === "fault").length,
  };
}

// 눈금: 0, 1/4, 1/2, 3/4, 끝
export function waterfallTicks(totalMs, scale = 1000) {
  return [0, 0.25, 0.5, 0.75, 1].map((f) => ({ x: Math.round(f * scale), label: msText(totalMs * f) }));
}

// ── 상태 점검 (경로 3) ──
const HEALTH_STATUS = { ABNORMAL: ["error", "ABNORMAL"], OK: ["success", "OK"], UNKNOWN: ["warning", tr("확인 불가")] };
const HEALTH_ORDER = { ABNORMAL: 0, UNKNOWN: 1, OK: 2 };

export function healthStatus(status) {
  const [type, label] = HEALTH_STATUS[status] || ["info", status || "-"];
  return { type, label };
}

export function healthRows(health) {
  return [...(health?.checks || [])].sort((a, b) => (HEALTH_ORDER[a.status] ?? 3) - (HEALTH_ORDER[b.status] ?? 3));
}

// 판정할 수 없는 항목(UNKNOWN)의 이유. 서버가 정해진 형식으로 준다: "no_data: …", "stale: …", "query_error: <연산>: <코드>".
export function healthNote(row) {
  if (!row || row.status !== "UNKNOWN") return "";
  const note = String(row.note || "").trim();
  if (!note) return "";
  const [kind, ...rest] = note.split(": ");
  const detail = rest.join(": ");
  if (kind === "no_data") return tr("데이터포인트 없음");
  if (kind === "stale") return detail || tr("최근 데이터포인트 없음");
  if (kind === "query_error") return tr("조회 실패{0}", [detail ? `: ${detail}` : ""]);
  if (kind === "check_error") return detail || tr("지원하지 않는 점검");
  return note.slice(0, 200);
}

export function healthValue(v, unit) {
  if (!finite(v)) return NOT_COLLECTED;
  const n = Number(v);
  if (unit === "ratio") return `${(n * 100).toLocaleString("ko-KR", { maximumFractionDigits: 2 })}%`;
  if (unit === "ms") return msText(n);
  return `${n.toLocaleString("ko-KR", { maximumFractionDigits: 2 })}${unit && unit !== "count" ? ` ${unit}` : ""}`;
}

// ── 조사 시작 (경로 10) ──
export const DEFAULT_SERVICE_SYMPTOM = tr("상태를 점검해줘");

export function investigateBody(service, symptom) {
  return { service: String(service || ""), symptom: String(symptom || "").trim(), incident_time: "" };
}

export const NOT_REGISTERED_TEXT = tr("이 서비스는 조사 대상으로 등록되어 있지 않습니다. 'AI 스택 배포' 마법사의 '서비스 조사'를 켜고 이 서비스를 골라 배포하면 등록됩니다. 콘솔 없이 배포한 환경은 서비스 조사 대상을 별도로 등록하세요.");

// 조사 시작 버튼을 막는 이유 ("" 이면 가능)
export function investigateBlocker({ ready, investigable = true, busy = false, agentError = "", deploymentPending = false } = {}) {
  if (!ready) {
    if (deploymentPending) return tr("AI 스택 배포(4장)가 끝나면 연결됩니다. 진행 상황은 AI 스택 배포 화면에서 확인하세요.");
    if (agentError) return tr("AI 조사 서비스 연결을 확인하세요. AI 스택 배포 화면에서 상태를 확인하세요.");
    return AGENT_UNAVAILABLE_TEXT;
  }
  // 통합 콘솔에서는 AI 스택 배포 마법사의 "서비스 조사"가 등록한다. 손으로 배포한 환경은 workflow 의 목록 파일이다
  if (!investigable) return NOT_REGISTERED_TEXT;
  if (busy) return tr("요청을 처리 중입니다.");
  return "";
}

export function investigateResult(result) {
  return investigationStartResult(result);     // REJECTED 는 여기서 예외
}

export function investigateError(error) {
  const view = errorView(error) || { text: tr("조사를 시작하지 못했습니다") };
  return view.text;
}

// ── 인시던트 화면 ──
export function isApplicationTarget(target) {
  return !!target && (target.engine === "application" || target.kind === "app_service");
}

export function serviceOfTarget(target) {
  if (!target) return "";
  if (target.service) return String(target.service);
  const id = String(target.target_id || "");
  return id.startsWith(TARGET_PREFIX) ? id.slice(TARGET_PREFIX.length) : "";
}

// 애플리케이션 조사는 권고까지만 낸다 (계획·승인·실행 단계가 없다). 같은 인시던트 화면 안에서 탭은 "권고"인데
// 카드와 상태는 "완화 계획"이라고 적히지 않게, 대상이 애플리케이션일 때만 아래 문구로 바꾼다. DB 대상은 fallback 그대로다.
const APP_WORDING = {
  "status:Recommendation only": tr("권고 제시"),
  "summary:heading": tr("권고"),
  "summary:tag": tr("제시 · 실행 없음"),
  "summary:empty": tr("기록된 권고가 없습니다."),
  "review:heading": tr("원인과 권고의 연결"),
  "review:lead": tr("각 권고가 확인된 원인에 대응하는지, 무엇을 확인하면 되는지 구체적인지 검토해야 합니다."),
  "review:empty": tr("기록된 권고가 없습니다."),
  "mitigation:empty": tr("이 조사에는 권고가 기록되지 않았습니다."),
  "mitigation:pending": tr("조사가 끝나면 권고가 여기에 나옵니다."),
  "ask:description": tr("조사 결과를 바탕으로 답합니다. 필요하면 읽기 전용 도구로 추가 조회합니다 (질문마다 Bedrock 비용 발생, 서비스·DB 변경 없음)."),
  "ask:placeholder": tr("예: 같은 시간대에 다른 서비스도 느려졌어?"),
};

export function appWording(target, key, fallback) {
  return isApplicationTarget(target) && APP_WORDING[key] ? APP_WORDING[key] : fallback;
}

// 조사 목록: 애플리케이션 조사가 섞여 있으면 "대상 DB" 대신 "대상"이라고 적는다. DB 조사만 있으면 기존 문구 그대로다.
export function targetColumnLabels(items) {
  const mixed = (Array.isArray(items) ? items : []).some((i) => isApplicationTarget(i));
  return mixed ? { column: tr("대상"), all: tr("모든 대상"), description: tr("대상(DB·서비스)별 조사 이력과 진행 상태를 한곳에서 확인합니다.") }
    : { column: tr("대상 DB"), all: tr("모든 대상 DB"), description: tr("대상 DB별 조사 이력과 진행 상태를 한곳에서 확인합니다.") };
}

// 인시던트 화면의 "권고" 탭에 보일 항목: 계획(PLAN)이 없는 애플리케이션 조사의 판정 권고만.
// DB 조사와 계획이 있는 조사는 항상 빈 목록 → 기존 완화계획 화면 그대로.
export function incidentRecommendations(data) {
  if (!isApplicationTarget(data?.meta?.target) || data?.plan) return [];
  const items = data?.inv?.recommendations;
  return Array.isArray(items) ? items.filter((r) => r && typeof r === "object" && !Array.isArray(r)) : [];
}

// 조사 목록의 대상 링크. 애플리케이션 대상은 서비스 화면으로 (#/fleet/svc-… 는 DB 대상 화면이라 열 수 없다).
export function targetHref(item) {
  if (!isApplicationTarget(item)) return `#/fleet/${item?.target_id}`;
  return serviceHref(serviceOfTarget(item));
}

// ── 트레이스 ID 링크 ──
// 앞 글자 조건을 후방 탐색 대신 캡처 그룹(m[1])으로 둔다: 후방 탐색 식은 Safari 16.4 미만에서 번들을 읽는 순간
// 예외가 나서 콘솔 전체(세 모듈)가 뜨지 않는다. src 의 다른 파일에도 후방 탐색을 쓰지 않는다 (시험이 확인한다).
const TRACE_IN_TEXT = /(^|[^0-9A-Za-z-])(1-[0-9a-f]{8}-[0-9a-f]{24})(?![0-9A-Za-z])/g;

export function hasTraceId(text) {
  TRACE_IN_TEXT.lastIndex = 0;
  return typeof text === "string" && TRACE_IN_TEXT.test(text);
}

// 문자열을 [문자열 | {traceId}] 로 나눈다. 트레이스 ID 가 없으면 원래 문자열 하나만 돌려준다.
export function splitTraceIds(text) {
  if (typeof text !== "string" || !text) return [text];
  const parts = [];
  let last = 0;
  for (const m of text.matchAll(TRACE_IN_TEXT)) {
    const start = m.index + m[1].length;
    if (start > last) parts.push(text.slice(last, start));
    parts.push({ traceId: m[2] });
    last = start + m[2].length;
  }
  if (!parts.length) return [text];
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}

// ── 도구 결과 (텍스트) ──
export const TEXT_RESULT_LIMIT = 4000;

export function textResult(raw, expanded = false, limit = TEXT_RESULT_LIMIT) {
  const text = typeof raw === "string" ? raw : raw == null ? "" : String(raw);
  const more = text.length > limit;
  return { text: more && !expanded ? text.slice(0, limit) : text, more, hidden: more ? text.length - limit : 0, total: text.length };
}
