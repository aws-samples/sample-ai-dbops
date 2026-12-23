import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { flattenFindings, investigationGaps, observationsFor, workflowChecks } from "../investigation-model.js";
import { GapCards } from "./FindingChain.jsx";
import { isPerformanceInsightsDisabled } from "../investigation-guidance.js";
import Markdown from "../markdown.jsx";
import { HypothesesView, VerifyCards } from "./Reasoning.jsx";
import FindingChain from "./FindingChain.jsx";
import { appWording, incidentRecommendations, isApplicationTarget } from "../appsignals-model.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

export default function InvestigationReview({ data }) {
  const findings = flattenFindings(data.inv?.hypotheses);
  const observations = findings.flatMap((h) => observationsFor(h, data.progress));
  const counters = findings.flatMap((h) => h.evidence_against_checked || []);
  const checks = workflowChecks(data);
  const missing = observations.filter((o) => o.source.kind === "missing" || o.unverified);
  const related = observations.filter((o) => o.source.kind === "related");
  const recommendations = incidentRecommendations(data);      // 애플리케이션 조사의 권고 (DB 조사는 항상 빈 목록)
  return <div className="investigation-review">
    <section className="review-intro">
      <span className="kind-tag kind-finding">{t("조사 검토")}</span>
      <h2>{t("결론을 뒷받침하는 근거가 충분한가")}</h2>
      <p>{t("저장된 관찰 연결, 반증 기록, 워크플로 검사 결과를 확인합니다. 이 화면은 별도의 AI 품질 재평가 결과가 아닙니다.")}</p>
      {data.inv?.verdict && data.inv?.result_view?.schema_version !== 2 &&
        <p className="muted">{t("이 기록은 개편 전 결과 형식입니다. 과거 후보 수와 판정은 보존하며 새 규칙으로 재조사한 결과를 뜻하지 않습니다.")}</p>}
    </section>
    {!data.inv?.verdict && <div className="empty-investigation">{t("아직 최종 조사 판정이 없습니다. 아래는 현재까지 기록된 내용입니다.")}</div>}
    <div className="review-grid">
      <section className="review-card"><h3>{t("관찰과 출처")}</h3><strong className="review-number">{observations.length}<small>{t("개 관찰")}</small></strong>
        <p>{tx("직접 출처 지정 {0} · 관련 호출 연결 {1} · 워크플로 데이터 {2}", [observations.filter((o) => o.source.kind === "exact").length, related.length, observations.filter((o) => o.source.kind === "context").length])}</p>
        <StatusIndicator type={missing.length ? "warning" : "info"}>{missing.length ? t("출처 확인이 필요한 관찰 {0}개", [missing.length]) : t("출처 연결은 내용의 정확성을 보증하지 않습니다.")}</StatusIndicator>
        {related.length > 0 && <p className="muted">{t("관련 호출은 도구 이름·조사 단계로 찾은 후보입니다. 원본의 대상·시간대를 대조해야 합니다.")}</p>}
      </section>
      <section className="review-card"><h3>{t("반대 증거와 다른 설명")}</h3><strong className="review-number">{counters.length}<small>{t("개 확인 기록")}</small></strong>
        <p>{tx("가설 유지 {0} · 모순 {1} · 판단 불가 {2}", [counters.filter((c) => c.outcome === "holds").length, counters.filter((c) => c.outcome === "contradicts").length, counters.filter((c) => c.outcome === "unclear").length])}</p>
        <p className="muted">{tx("배제된 가설 {0} · 판정 보류 {1}. 반증의 적절성은 실제 조회 내용과 함께 확인하세요.", [findings.filter((h) => h.status === "refuted").length, findings.filter((h) => h.status === "inconclusive").length])}</p>
      </section>
    </div>
    <section className="review-card"><h3>{t("워크플로 검사 기록")}</h3>
      {checks.length ? checks.map((check, i) => <p key={i}><StatusIndicator type="warning">{check}</StatusIndicator></p>)
        : <p className="muted">{data.hypv ? t("기록된 강등·경고가 없습니다. 조사 품질 전체가 검증되었다는 의미는 아닙니다.") : t("이 조사에는 가설 검증 단계의 검사 기록이 없습니다.")}</p>}
    </section>
    <section className="review-card"><h3>{appWording(data.meta?.target, "review:heading", t("원인과 완화 계획의 연결"))}</h3>
      <p>{appWording(data.meta?.target, "review:lead", t("각 조치가 확인된 원인을 해소하는지, 실행 전 조건과 복구 성공 기준이 구체적인지 검토해야 합니다."))}</p>
      {data.plan ? [...(data.plan.executable_steps || []), ...(data.plan.human_steps || [])].map((s) => <div key={s.step_id} className="review-plan-row">
        <h4>{s.step_id} · {s.title}</h4><p>{s.rationale || t("원인과 조치의 연결 근거가 기록되지 않았습니다.")}</p>
        <p className="muted">{tx("성공 기준: {0}", [(s.post_validate || []).join(" / ") || t("미기록")])}</p>
      </div>) : isApplicationTarget(data.meta?.target) && recommendations.length
        ? recommendations.map((r, i) => <div key={i} className="review-plan-row"><h4>{i + 1}. {r.title || t("권고")}</h4>{!!r.detail && <p>{r.detail}</p>}</div>)
        : <p className="muted">{appWording(data.meta?.target, "review:empty", t("기록된 완화 계획이 없습니다."))}</p>}
    </section>
    <GapCards gaps={investigationGaps(data)} piDisabled={isPerformanceInsightsDisabled(data.context)} />
    <details className="review-card"><summary>{t("내부 조사 기록 · 원인 후보와 검증")}</summary>
      {data.hyp && <HypothesesView hyp={data.hyp} calls={(data.progress || []).filter((p) => p.phase === "hypothesize")} base={data.meta?.started_at} />}
      {data.hypv && <VerifyCards hyp={data.hyp || {}} hypv={data.hypv} progress={data.progress || []} base={data.meta?.started_at} />}
      {findings.map((f) => <FindingChain key={f.id} finding={f} progress={data.progress} base={data.meta?.started_at} audit />)}
    </details>
    {data.report_md && <details className="review-report"><summary>{t("전체 조사 리포트")}</summary><Markdown text={data.report_md} /></details>}
  </div>;
}
