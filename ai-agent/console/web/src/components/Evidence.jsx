// 근거 한 줄과 그 근거를 만든 실제 도구 호출 기록(hook PROGRESS)을 잇는다.
// 에이전트가 쓴 문장(observation)만 보지 않고, 같은 가설 검증 세션에서 그 도구가 돌려준 원본을 바로 펼쳐 대조하게 한다.
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Link from "@cloudscape-design/components/link";
import { ToolCallList } from "./ToolGroupCard.jsx";
import { linkTraceIds } from "./ToolResult.jsx";
import { normalizeTool, resolveEvidence } from "../investigation-model.js";
import { TRACE_ID_RE, traceHref } from "../appsignals-model.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

// 도구 대신 워크플로가 이미 모은 데이터를 근거로 든 경우 (workflow/src/reasoning.py NON_TOOL_SOURCES 와 같게)
const NON_TOOL = new Set(["health_check", "context", t("조사 결과"), t("컨텍스트"), "health check"]);

// 'diag___get_x(throughput)' · 'appsignals___find_traces(order-api)' → 'get_x' · 'find_traces' (모델이 도구 이름 뒤에 인자 설명을 붙이는 경우)
export function toolName(raw) {
  return normalizeTool(raw);
}

function isNonTool(raw) {
  const t = toolName(raw);
  return NON_TOOL.has(String(raw || "").trim().toLowerCase()) || NON_TOOL.has(t.toLowerCase()) || t.startsWith("HC-");
}

// 근거 도구의 호출 기록 찾기: 그 가설의 검증 세션 → 가설 생성 단계(검증 세션에 공유된 조회) → 다른 단계 순
export function findCalls(progress, hypId, tool) {
  const { calls } = resolveEvidence({ tool }, hypId, progress);
  return { calls, source: calls[0]?.phase === "hypothesize" ? "hypothesize" : calls[0]?.phase?.startsWith("verify-") ? "verify" : "other" };
}

const SOURCE_LABEL = { verify: t("이 가설 검증 세션"), hypothesize: t("가설 생성 단계 조회"), other: t("다른 단계 조회") };

// 근거 문장 + 따로 적힌 트레이스 ID (애플리케이션 조사의 선택 필드 trace_ids). 문장에 이미 있는 ID 는 문장 쪽 링크로 충분하다.
// 트레이스 ID 가 하나도 없으면 받은 문장을 그대로 돌려준다 (DB 조사의 화면 구조가 달라지지 않게 한 자리에서 처리).
function evidenceText(text, ids) {
  const linked = linkTraceIds(text);
  const extra = (Array.isArray(ids) ? ids : []).filter((id) => TRACE_ID_RE.test(String(id)) && !String(text || "").includes(id));
  if (!extra.length) return linked;
  return <>{linked} <Box variant="span" fontSize="body-s" color="text-body-secondary">{t("트레이스")}</Box>{extra.map((id) => <span key={id}> <Link href={traceHref(id)} fontSize="body-s">{id}</Link></span>)}</>;
}

export default function EvidenceLine({ kind, tool, text, hypId, progress, base, unverified, traceIds }) {
  const nonTool = tool && isNonTool(tool);
  const { calls, source } = nonTool ? { calls: [], source: null } : findCalls(progress || [], hypId, tool);
  const missing = tool && !nonTool && !calls.length;
  return (
    <div className="ev-line">
      <Badge color={kind === t("지지") ? "green" : "grey"}>{kind}</Badge>{" "}
      {tool && <Box variant="code">{toolName(tool) || tool}</Box>} {evidenceText(text, traceIds)}
      {nonTool && <> <Badge>{t("워크플로 수집 데이터")}</Badge></>}
      {(missing || unverified) && <> <StatusIndicator type="warning">{t("도구 기록 없음 · 원본으로 확인할 수 없는 근거")}</StatusIndicator></>}
      {calls.length > 0 && (
        <ExpandableSection variant="footer"
          headerText={t("상세 조회 결과 · {0} {1}회", [SOURCE_LABEL[source], calls.length])}>
          <ToolCallList calls={calls} base={base} openPreview />
        </ExpandableSection>
      )}
    </div>
  );
}

// ── 반증 확인 한 건: 질문 / 틀렸다면 보였을 것 / 실제 / 결과 ──
const OUTCOME = {
  holds: ["success", t("가설 유지")],
  contradicts: ["error", t("가설과 모순")],
  unclear: ["warning", t("판단 불가")],
};

// 이전 형식 {check, result}: "값 — 해석" 을 실제 / 결론으로 나눠 보여 준다
function splitLegacy(result) {
  const m = String(result || "").split(/\s+[—–]\s+/);
  return m.length > 1 ? { observed: m[0], conclusion: m.slice(1).join(" — ") } : { observed: result, conclusion: null };
}

export function CounterLine({ c, n, hypId, progress, base }) {
  const structured = c.observed != null || c.if_wrong != null;
  const legacy = structured ? null : splitLegacy(c.result);
  const [type, label] = OUTCOME[c.outcome] || [null, null];
  const { calls, source } = c.tool && !isNonTool(c.tool) ? findCalls(progress || [], hypId, c.tool) : { calls: [], source: null };
  return (
    <div className="ctr">
      <div className="ctr-q">
        {n != null && <span className="ctr-n">{n}</span>}
        <b>{c.check || t("반증 확인")}</b>
        {type && <StatusIndicator type={type}>{label}</StatusIndicator>}
      </div>
      <div className="ctr-grid">
        {structured && c.if_wrong && <><span className="ctr-k">{t("틀렸다면")}</span><span>{c.if_wrong}</span></>}
        <span className="ctr-k">{t("실제")}</span>
        <span>{c.tool && <Box variant="code">{toolName(c.tool)}</Box>} {linkTraceIds(structured ? c.observed : legacy.observed)}</span>
        {legacy?.conclusion && <><span className="ctr-k">{t("해석")}</span><span>{legacy.conclusion}</span></>}
      </div>
      {calls.length > 0 && (
        <ExpandableSection variant="footer" headerText={t("상세 조회 결과 · {0} {1}회", [SOURCE_LABEL[source], calls.length])}>
          <ToolCallList calls={calls} base={base} openPreview />
        </ExpandableSection>
      )}
    </div>
  );
}

// 반증 확인 목록 + 한 줄 요약 (모두 유지 / 모순 있음)
export function CounterList({ items, hypId, progress, base }) {
  if (!items?.length) return null;
  const contra = items.filter((c) => c.outcome === "contradicts").length;
  const holds = items.filter((c) => c.outcome === "holds").length;
  const summary = contra ? t("모순 {0}건", [contra]) : holds ? t("{0}건 모두 가설 유지", [holds]) : null;
  return (
    <div className="ctr-list">
      <Box fontSize="body-s" color="text-body-secondary">{tx("반증 확인 {0}건{1} · 이 가설이 틀렸다면 보였을 신호를 직접 조회", [items.length, summary ? ` · ${summary}` : ""])}</Box>
      {items.map((c, i) => <CounterLine key={i} c={c} n={i + 1} hypId={hypId} progress={progress} base={base} />)}
    </div>
  );
}
