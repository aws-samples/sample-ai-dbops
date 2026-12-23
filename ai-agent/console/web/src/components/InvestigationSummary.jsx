import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Button from "@cloudscape-design/components/button";
import { fmtTime, shortTarget, statusOf } from "../format.js";
import { investigationGaps, investigationTime, selectSummaryMetrics, summaryMetricReading, primaryFinding, observationsFor, normalizeTool, displayFindings, planHeadline, savedMetricCalls, metricValue, metricUnit } from "../investigation-model.js";
import { GapCards } from "./FindingChain.jsx";
import MetricChart from "./MetricChart.jsx";
import ToolResult from "./ToolResult.jsx";
import { appWording } from "../appsignals-model.js";
import { evidenceCautions } from "../evidence-cautions.js";
import { isPerformanceInsightsDisabled } from "../investigation-guidance.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

export default function InvestigationSummary({ data, onNavigate }) {
  const inv = data.inv || {};
  const root = primaryFinding(data);
  const cautions = root ? evidenceCautions(root, data.progress) : [];
  const metrics = selectSummaryMetrics(data);
  const trendCalls = new Set();
  const savedTrends = displayFindings(data).filter((f) => f.status === "supported")
    .flatMap((f) => observationsFor(f, data.progress)).filter((o) => {
      if (o.unverified || o.source.calls.length !== 1 || !/cloudwatch|prometheus/.test(normalizeTool(o.tool))) return false;
      const key = o.source.calls[0].sk;
      if (trendCalls.has(key)) return false;
      trendCalls.add(key);
      return true;
    });
  const relatedTrends = savedTrends.length ? [] : savedMetricCalls(data);
  const plan = data.plan;
  const target = data.meta?.target || {};
  const status = statusOf(data.meta?.status);
  // 애플리케이션 조사는 권고까지만 낸다: 그 대상일 때만 "완화 계획" 대신 "권고"라고 적는다 (DB 대상은 아래 기본 문구 그대로)
  const word = (key, fallback) => appWording(target, key, fallback);
  const gaps = investigationGaps(data);
  const piDisabled = isPerformanceInsightsDisabled(data.context);
  return <div className="investigation-summary">
    <section className="summary-hero">
      <div className="message-meta"><span className="kind-tag kind-finding">{inv.verdict ? t("조사 완료") : t("조사 중")}</span><StatusIndicator type={status.type}>{word(`status:${data.meta?.status}`, status.label)}</StatusIndicator></div>
      <h2>{tx("{0} 조사 요약", [shortTarget(target.target_id) || t("대상 확인 중")])}</h2>
      <div className="summary-narrative">
        <div><h3>{t("증상과 영향")}</h3><p>{inv.symptom_summary || data.hyp?.symptom_summary || data.meta?.signal?.symptom || t("관측된 증상과 영향을 확인하고 있습니다.")}</p></div>
        <div><h3>{tx("근본 원인 {0}", [<span className="kind-tag">{root ? t("확인됨") : inv.verdict === "healthy" ? t("조사 범위에서 정상") : inv.verdict ? t("확정되지 않음") : t("조사 중")}</span>])}</h3>
          <p>{root?.statement || inv.user_answer || (inv.verdict === "data_insufficient" ? t("근거가 부족해 원인을 확정하지 못했습니다.") : t("수집한 관찰을 바탕으로 원인 후보를 검증합니다."))}</p>
          {cautions.map((caution) => <p key={caution} className="evidence-caution">{tx("근거와 다름: {0}", [caution])}</p>)}
          {root && <Button variant="inline-link" onClick={() => onNavigate("rootcause")}>{t("뒷받침하는 관찰 확인")}</Button>}</div>
        <div><h3>{word("summary:heading", t("완화 계획"))} <span className="kind-tag">{data.verify?.verdict === "RESOLVED" ? t("복구 확인") : data.approval?.state === "WAITING" ? t("승인 대기") : data.meta?.status === "Recommendation only" ? t("제시 · 실행 없음") : plan ? t("계획 기록") : t("미수립")}</span></h3>
          <p>{planHeadline(plan) || inv.recommendations?.map((r) => r.title).join(" · ") || (inv.verdict ? word("summary:empty", t("기록된 완화 계획이 없습니다.")) : t("조사 결과에 따라 필요한 조치를 정리합니다."))}</p>
          {plan && <Button variant="inline-link" onClick={() => onNavigate("mitigation")}>{t("완화 계획 확인")}</Button>}</div>
      </div>
      <div className="summary-footnote">{tx("{0} · 복구 여부는 실행 후 검증 결과로 별도 확인합니다.", [inv.verdict ? t("조사 판정 {0}", [fmtTime(investigationTime(data))]) : t("조사가 진행되면 이 요약이 갱신됩니다.")])}</div>
    </section>
    {metrics.length > 0 && <section aria-label={t("대상 상태 점검")}>
      <div className="section-heading"><h3>{t("주요 지표")}</h3><span>{tx("점검 시점 {0} · 장애 시간대와 다를 수 있음", [fmtTime(data.hc?.updated_at)])}</span></div>
      <div className="summary-metrics">{metrics.map((r) => {
        const reading = summaryMetricReading(r);
        return <article key={r.id} className={`metric-tile${r.status === "ABNORMAL" ? " metric-abnormal" : ""}`}>
        <div className="metric-name">{r.title}</div>
        <div className="muted">{reading.label}</div>
        <strong>{r.status === "UNKNOWN" ? t("확인 불가") : metricValue(reading.value, r.unit)} <small>{r.status !== "UNKNOWN" && metricUnit(r.unit)}</small></strong>
        <StatusIndicator type={r.status === "ABNORMAL" ? "error" : r.status === "UNKNOWN" ? "warning" : "success"}>{reading.status}</StatusIndicator>
        {reading.recent && <div>{tx("점검 시점 {0} {1}", [metricValue(r.value, r.unit), metricUnit(r.unit)])}</div>}
        <div className="muted">{tx("직전 1시간 평균 {0} {1}", [metricValue(r.baseline_1h, r.unit), metricUnit(r.unit)])}{r.baseline_1w != null && <> {tx("· 전주 {0} {1}", [metricValue(r.baseline_1w, r.unit), metricUnit(r.unit)])}</>}</div>
        {reading.value != null && Number(r.baseline_1h) > 0 && <div className="metric-delta">{tx("{0}직전 1시간 대비 {1}배", [reading.recent ? t("최근 최악값은 ") : "", (Number(reading.value) / Number(r.baseline_1h)).toFixed(1)])}</div>}
      </article>; })}</div>
      {metrics.some((r) => summaryMetricReading(r).recent) && <p className="muted">{t("최근 구간의 이상과 점검 시점 값을 구분해 표시합니다. 값이 낮아진 것만으로 에이전트 조치 실행이나 복구 완료를 뜻하지 않습니다.")}</p>}
    </section>}
    {(savedTrends.length > 0 || relatedTrends.length > 0 || metrics.some((r) => r.status === "ABNORMAL")) && <section className="summary-chart" aria-label={t("주요 지표 추세")}>
      <div className="section-heading"><h3>{t("주요 지표 추세")}</h3><Button variant="inline-link" onClick={() => onNavigate("timeline")}>{t("조사 과정 보기")}</Button></div>
      <p className="muted">{tx("{0} 표시 시각은 KST입니다. 조사 시작과 장애 발생 시각은 구분하며, 원본 문장·로그의 시간 표기는 보존합니다.", [relatedTrends.length ? t("이 조사에서 수집한 관련 지표입니다. 과거 관찰 문장의 직접 인용으로 확정된 연결은 아닙니다.") : t("관찰 또는 상태 점검에 연결된 실제 조회 결과입니다.")])}</p>
      {savedTrends.length ? savedTrends.slice(0, 2).map((o) => <ToolResult key={o.id} call={o.source.calls[0]} compact observation={o.observation} />)
        : relatedTrends.length ? relatedTrends.map((call) => <ToolResult key={call.sk} call={call} compact />)
        : <div className="metric-chart-grid">{metrics.filter((r) => r.status === "ABNORMAL").slice(0, 2).map((r) => <div className="metric-chart-panel" key={r.id}>
          <h4>{r.title}</h4><MetricChart incidentId={data.incident_id} check={r} height={210} /></div>)}</div>}
    </section>}
    {inv.verdict === "data_insufficient" ? <GapCards gaps={gaps} piDisabled={piDisabled} /> : gaps.length > 0 &&
      <details className="summary-limitations"><summary>{t("결론의 제한과 추가 확인")}</summary><GapCards gaps={gaps} piDisabled={piDisabled} /></details>}
  </div>;
}
