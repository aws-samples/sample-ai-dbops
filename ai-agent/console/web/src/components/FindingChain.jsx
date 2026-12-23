import { useId, useRef, useState } from "react";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { fmtTime } from "../format.js";
import { evidenceCautions } from "../evidence-cautions.js";
import { nextCheckText } from "../investigation-guidance.js";
import { observationsFor, observationTitle, readableObservation } from "../investigation-model.js";
import { CounterList } from "./Evidence.jsx";
import { ToolCallList } from "./ToolGroupCard.jsx";
import ToolResult, { linkTraceIds } from "./ToolResult.jsx";
import { TRACE_ID_RE, traceHref } from "../appsignals-model.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const STATUS = { supported: ["success", t("조사 판정")], refuted: ["stopped", t("배제됨")], inconclusive: ["warning", t("판정 보류")] };
const ROLES = { root_cause: t("근본 원인"), contributing: t("기여 요인"), symptom: t("증상"), rejected: t("배제한 설명"), open: t("추가 확인") };

// 증거에 따로 적힌 트레이스 ID (애플리케이션 조사의 선택 필드 trace_ids). 형식이 맞는 것만, 없으면 아무것도 그리지 않는다
function ObservationTraces({ ids }) {
  const valid = [...new Set((Array.isArray(ids) ? ids : []).filter((id) => typeof id === "string" && TRACE_ID_RE.test(id)))];
  if (!valid.length) return null;
  return <p className="muted">{t("트레이스")} {valid.map((id, i) => <span key={id}>{i > 0 && ", "}<a href={traceHref(id)}>{id}</a></span>)}</p>;
}

export function Observation({ observation: o, base, elementId, register }) {
  const oneCall = o.source.calls.length === 1 && ["exact", "related"].includes(o.source.kind);
  return <article id={elementId} ref={register} className="observation-card" tabIndex={-1}>
    <div className="observation-heading"><span className="observation-number">{o.number}</span><h4>{observationTitle(o)}</h4></div>
    {/* 트레이스 ID 는 워터폴 화면으로 연결한다 (ID 가 없는 문장 = DB 조사는 문자열 그대로) */}
    <p className="observation-fact">{linkTraceIds(readableObservation(o.observation)) || t("관찰 내용이 기록되지 않았습니다.")}</p>
    <ObservationTraces ids={o.trace_ids} />
    {o.observed_at && <p className="muted">{tx("관측 시각 {0}", [fmtTime(o.observed_at)])}</p>}
    {o.collected_at && <p className="muted">{tx("자료 수집 {0} · 장애 발생 시각과는 다릅니다.", [fmtTime(o.collected_at)])}</p>}
    {(o.unverified || o.source.kind === "missing") && <p className="evidence-caution">{t("이 관찰의 출처를 확인하지 못했습니다. 확인된 근거와 구분해 검토해야 합니다.")}</p>}
    {oneCall && !o.unverified && <div className="observation-result">
      <div className="result-caption">{o.source.kind === "exact" ? t("연결된 조회 결과 · 관찰 해석은 별도 검토") : t("관련 조회 결과 · 직접 인용 연결은 미지정")}</div>
      <ToolResult call={o.source.calls[0]} compact observation={o.observation} />
    </div>}
    <details className="source-details"><summary>{tx("출처 정보{0}", [o.source.calls.length > 1 ? t(" · 관련 조회 {0}건", [o.source.calls.length]) : ""])}</summary>
      <div className="source-meta"><code>{o.tool || t("출처 미기록")}</code><span>{o.source.label}</span></div>
      {o.source.kind === "related" && <p className="muted">{t("도구 이름과 조사 단계가 일치하는 조회입니다. 해당 문장의 직접 인용으로 검증된 연결은 아닙니다.")}</p>}
      {o.source.kind === "context" && <p className="muted">{t("상태 점검 또는 컨텍스트에서 수집한 기록입니다.")}</p>}
      {!oneCall && o.source.calls.length > 0 && <ToolCallList calls={o.source.calls} base={base} />}
    </details>
  </article>;
}

export default function FindingChain({ finding, progress = [], base, isRoot = false, audit = false }) {
  const prefix = useId();
  const refs = useRef({});
  const [showMore, setShowMore] = useState(false);
  const observations = observationsFor(finding, progress);
  const cautions = evidenceCautions(finding, progress);
  const [status, label] = STATUS[finding.status] || ["info", t("검증 대기")];
  const reveal = (o) => {
    if (o.number > 3) setShowMore(true);
    requestAnimationFrame(() => {
      refs.current[o.id]?.scrollIntoView({ block: "nearest", behavior: "auto" });
      refs.current[o.id]?.focus({ preventScroll: true });
    });
  };
  return <section className={`finding-chain${isRoot ? " finding-root" : ""}`} aria-label={t("조사 결과 {0}", [finding.id])}>
    <div className="finding-conclusion">
      <div className="message-meta">
        <span className={`kind-tag ${isRoot ? "kind-root" : "kind-finding"}`}>{isRoot ? t("근본 원인") : ROLES[finding.role] || t("조사 결과")}</span>
        <StatusIndicator type={status}>{label}</StatusIndicator>
      </div>
      <h3>{finding.statement}</h3>
      {cautions.map((caution) => <p key={caution} className="evidence-caution">{tx("근거와 다름: {0}", [caution])}</p>)}
      <div className="support-heading">{tx("뒷받침하는 관찰 {0}", [<span>{tx("{0}개", [observations.length])}</span>])}</div>
      <div className="observation-index">{observations.map((o) => <button key={o.id} onClick={() => reveal(o)} aria-controls={`${prefix}-${o.id}`}>
        {o.number}. {observationTitle(o)}
      </button>)}</div>
      {!observations.length && <p className="evidence-caution">{t("이 결과에 연결된 관찰이 기록되지 않았습니다.")}</p>}
    </div>
    <div className="finding-observations">
      {observations.slice(0, 3).map((o) => <Observation key={o.id} observation={o} base={base} elementId={`${prefix}-${o.id}`} register={(el) => { refs.current[o.id] = el; }} />)}
      {observations.length > 3 && <details className="more-observations" open={showMore} onToggle={(e) => setShowMore(e.currentTarget.open)}>
        <summary>{tx("추가 관찰 {0}개", [observations.length - 3])}</summary>
        {showMore && observations.slice(3).map((o) => <Observation key={o.id} observation={o} base={base} elementId={`${prefix}-${o.id}`} register={(el) => { refs.current[o.id] = el; }} />)}
      </details>}
    </div>
    {audit && (finding.reason || finding.evidence_against_checked?.length) && <details className="counter-detail">
      <summary>{t("세부 판단 및 다른 원인 검토")}</summary>
      {finding.reason && <p className="finding-reason">{finding.reason}</p>}
      <CounterList items={finding.evidence_against_checked} hypId={String(finding.id || "").split(".")[0]} progress={progress} base={base} />
    </details>}
  </section>;
}

function Gap({ gap, piDisabled }) {
  return <div className="gap-card">
    <h4>{gap.area || t("추가 확인")}</h4>
    <p>{gap.reason || t("확인하지 못한 이유가 기록되지 않았습니다.")}</p>
    {gap.impact && <p><b>{t("판단에 미치는 영향")}</b> · {gap.impact}</p>}
    {gap.next_check && <p><b>{t("다음 확인")}</b> · {nextCheckText(gap, piDisabled)}</p>}
  </div>;
}

export function GapCards({ gaps = [], piDisabled = false }) {
  if (!gaps.length) return null;
  const important = gaps.filter((g) => (g.fromInvestigation || g.impact || g.next_check) &&
    !/^H\d+|근거 출처|판정 검증/.test(g.area || ""));
  const rest = gaps.filter((g) => !important.includes(g));
  return <section className="gap-section" aria-label={t("추가 확인이 필요한 부분")}>
    {important.length > 0 && <><h3>{t("추가 확인이 필요한 부분")}</h3>
      {important.map((g, i) => <Gap key={i} gap={g} piDisabled={piDisabled} />)}</>}
    {rest.length > 0 && <details><summary>{tx("데이터 수집·출처 검증 제한 {0}건", [rest.length])}</summary>
      {rest.map((g, i) => <Gap key={i} gap={g} piDisabled={piDisabled} />)}</details>}
  </section>;
}
