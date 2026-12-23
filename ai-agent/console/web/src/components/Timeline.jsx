// 조사 타임라인 (AWS DevOps Agent 형식): 왼쪽에 단계 이름과 경과 시간(+1m26s), 오른쪽에 내용.
// 질문 → 접수 → Health Check(이상 지표 그래프) → 컨텍스트(토폴로지·최근 변경·과거 조사) → 가설 생성 → 병렬 검증(가설별 카드)
// → 반증 강제(워크플로) → 판정(지지·보류 가설 하나씩, 배제한 가설은 한 묶음) → 결론 → 계획·승인·실행 → 후속 질문. 조사 중에는 steering 입력
import Box from "@cloudscape-design/components/box";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Badge from "@cloudscape-design/components/badge";
import Table from "@cloudscape-design/components/table";
import LoadingBar from "@cloudscape-design/chat-components/loading-bar";
import { fmtClock, fmtNum, fmtTime, rel, stepTime, statusOf } from "../format.js";
import Markdown from "../markdown.jsx";
import MetricChart from "./MetricChart.jsx";
import ToolGroupCard, { DOMAINS, domainOf } from "./ToolGroupCard.jsx";
import AskPanel, { ChatExchange } from "./AskPanel.jsx";
import { ContextView, SteerInput } from "./Reasoning.jsx";
import FindingChain, { GapCards } from "./FindingChain.jsx";
import { isPerformanceInsightsDisabled } from "../investigation-guidance.js";
import { investigationGaps, displayFindings, planHeadline } from "../investigation-model.js";
import { appWording, isApplicationTarget, serviceHref, serviceOfTarget } from "../appsignals-model.js";
import { t as tr } from "../i18n.js";
import { tx as trx } from "../i18n-jsx.js";

function Entry({ label, time, base, accent, author = "AI DBOps", children }) {
  return (
    <div className={`tl-entry${accent ? " tl-accent" : ""}`}>
      <div className="tl-left">
        <time className="tl-time" dateTime={time || undefined} title={fmtTime(time)}>{time ? `${fmtClock(time)} KST` : tr("시각 미기록")}</time>
        {time && <span className="tl-label">{rel(time, base)}</span>}
        <span className="tl-label">{label}</span>
      </div>
      <div className="tl-rail"><span className="tl-dot" /></div>
      <article className="tl-body">
        <header className="message-meta">
          <span className="message-author">{author}</span>
          <span className={`kind-tag${accent ? " kind-finding" : ""}`}>{label}</span>
        </header>
        {children}
      </article>
    </div>
  );
}

function flatten(hyps, depth = 0, out = []) {
  for (const h of hyps || []) {
    out.push({ ...h, depth });
    flatten(h.children, depth + 1, out);
  }
  return out;
}

function HealthCheck({ hc, incidentId }) {
  const results = hc.results || [];
  const abnormal = results.filter((r) => r.status === "ABNORMAL");
  const unknown = results.filter((r) => r.status === "UNKNOWN");
  const ok = results.filter((r) => r.status === "OK");
  return (
    <SpaceBetween size="s">
      <Box variant="h4">{trx("대상 상태 점검 · 이상 {0} · 정상 {1}{2}", [abnormal.length, ok.length, unknown.length ? tr(" · 수집 제한 {0}", [unknown.length]) : ""])}</Box>
      <Box color="text-body-secondary">{tr("현재 상태를 직전 1시간·전주 같은 시각과 비교했습니다. 이 점검이 정상이더라도 장애 시간대의 이상 여부는 별도로 확인합니다.")}</Box>
      <div className="metric-chart-grid">{abnormal.map((r) => (
        <div key={r.id} className="obs-card">
          <SpaceBetween size="xs">
            <SpaceBetween direction="horizontal" size="xs" alignItems="center">
              <StatusIndicator type="error">{r.title}</StatusIndicator>
              <Box variant="code">{r.id}</Box>
            </SpaceBetween>
            <Box>
              {trx("현재 {0}", [<b>{fmtNum(r.value)} {r.unit}</b>])}
              <Box variant="span" color="text-body-secondary"> {trx("· 직전 1시간 {0} · 전주 {1} · {2}", [fmtNum(r.baseline_1h), fmtNum(r.baseline_1w), r.note])}</Box>
            </Box>
            <MetricChart incidentId={incidentId} check={r} />
          </SpaceBetween>
        </div>
      ))}</div>
      {unknown.length > 0 && (
        <details className="compact-stage">
          <summary>{trx("수집이 제한된 점검 {0}개", [unknown.length])}</summary>
          <SpaceBetween size="xxs">
            <Box variant="h5">{tr("확인하지 못한 항목 (0 이나 정상으로 취급하지 않음)")}</Box>
            {unknown.map((r) => <div key={r.id} className="ev-line"><StatusIndicator type="warning">{r.title}</StatusIndicator> <Box variant="span" color="text-body-secondary">{r.note}</Box></div>)}
          </SpaceBetween>
        </details>
      )}
      {ok.length > 0 && (
        <ExpandableSection headerText={tr("정상 {0}개 보기", [ok.length])} variant="footer">
          <Table
            variant="embedded"
            items={ok}
            columnDefinitions={[
              { id: "t", header: tr("점검"), cell: (r) => r.title },
              { id: "v", header: tr("현재"), cell: (r) => `${fmtNum(r.value)} ${r.unit || ""}` },
              { id: "b", header: tr("직전 1시간"), cell: (r) => fmtNum(r.baseline_1h) },
              { id: "w", header: tr("전주"), cell: (r) => fmtNum(r.baseline_1w) },
            ]}
          />
        </ExpandableSection>
      )}
    </SpaceBetween>
  );
}

export default function Timeline({ data, live, notify, onAsked }) {
  const meta = data.meta || {};
  const base = meta.started_at;
  const signal = meta.signal || {};
  const steps = data.steps || [];
  const stepAt = (name) => stepTime(steps.find((s) => s.step === name) || {}) || null;
  const inv = data.inv || {};
  const hyps = displayFindings(data);
  const rootId = inv.root_cause?.hypothesis_id;
  const allProgress = (data.progress || []).filter((p) => !String(p.phase || "").startsWith("ask"));
  // 이전 방식(단일 조사 에이전트)의 도구 호출만 영역 카드로 묶는다. 새 방식은 가설별 검증 카드에 들어간다
  const progress = allProgress.filter((p) => !p.phase || p.phase === "investigate");
  // 조사·계획 종료 시각: hook 의 USAGE#<phase>#<시각>. 없으면(이전 기록) 마지막 도구 호출 시각
  const usageAt = (phase) => ((data.usage_by_phase || []).filter((u) => u.phase === phase).map((u) => (u.sk || "").split("#")[2]).sort().pop());
  const lastTool = progress.length ? (progress[progress.length - 1].ended_at || progress[progress.length - 1].at) : null;
  const invAt = usageAt("judge") || usageAt("investigate") || lastTool || inv.updated_at;
  const planAt = usageAt("plan") || stepAt("gate") || data.plan?.updated_at;
  const entries = [];

  entries.push(
    <Entry key="q" label={tr("질문")} time={signal.received_at || base} base={base}
      author={["manual", "console"].includes(signal.source) ? tr("사용자") : tr("입력 신호")}>
      <Box variant="h3">{signal.symptom || tr("(증상 입력 없음)")}</Box>
      <Box color="text-body-secondary" fontSize="body-s">{(signal.requested_by || "").split("/").pop()} · {signal.source}</Box>
    </Entry>);

  for (const s of (data.signals || []).filter((x) => !(x.sk || "").endsWith("#first"))) {
    entries.push(
      <Entry key={s.sk} label={tr("신호 병합")} time={stepTime(s) || s.received_at} base={base}>
        <Box>{s.symptom}</Box>
      </Entry>);
  }

  const t = meta.target || {};
  entries.push(
    <Entry key="intake" label={tr("접수")} time={stepAt("intake") || base} base={base}>
      {isApplicationTarget(t) ? (
        // 애플리케이션 대상에는 writer 가 없다. 서비스와 환경을 적는다
        <Box>
          {trx("대상 {0} 를 확인했습니다. 서비스 {1} ({2}){3}입니다.", [<Box variant="code">{t.target_id}</Box>, <Link href={serviceHref(serviceOfTarget(t))}>{serviceOfTarget(t) || "-"}</Link>, t.environment || tr("환경 미기록"),
            t.grade ? trx(", 등급 {0}", [<b>{t.grade.toUpperCase()}</b>]) : null])}
        </Box>
      ) : (
      <Box>
        {trx("대상 {0} 를 확인했습니다. 현재 writer 는 {1}{2}입니다.", [<Box variant="code">{t.target_id}</Box>, <Box variant="code">{t.writer_instance || t.primary_node || "-"}</Box>,
          t.grade ? trx(", 서버 등급 {0}", [<b>{t.grade.toUpperCase()}</b>]) : null])}
      </Box>
      )}
    </Entry>);

  if (data.hc) {
    entries.push(
      <Entry key="hc" label="Health Check" time={stepAt("health_check") || data.hc.updated_at} base={base}>
        <Box>{trx("상태 점검에서 이상 {0}개를 확인했습니다.", [data.hc.results?.filter((r) => r.status === "ABNORMAL").length || 0])}</Box>
        <details className="compact-stage"><summary>{tr("상태 점검과 지표 추세")}</summary><HealthCheck hc={data.hc} incidentId={data.incident_id} /></details>
      </Entry>);
  }

  if (data.context) {
    entries.push(
      <Entry key="ctx" label={tr("조사 범위")} time={stepAt("context") || data.context.updated_at} base={base}>
        <Box variant="h4">{tr("대상 구성과 최근 변경, 관련 알람을 확인했습니다.")}</Box>
        <ExpandableSection headerText={tr("수집한 컨텍스트 보기")} variant="footer"><ContextView ctx={data.context} /></ExpandableSection>
      </Entry>);
  }

  for (const s of data.steering || []) {
    entries.push(
      <Entry key={`steer-${s.at}`} label={tr("조사 방향")} time={s.at} base={base} author={tr("사용자")}>
        <Box>{s.text}</Box>
        <Box fontSize="body-s" color="text-body-secondary">{trx("{0} · 이후 단계에 반영", [(s.by || "").split("/").pop()])}</Box>
      </Entry>);
  }

  if (data.hyp) {
    entries.push(
      <Entry key="hyp" label={tr("조사 방향")} time={usageAt("hypothesize") || stepAt("hypothesize")} base={base}>
        <Box>{data.hyp.symptom_summary || tr("증상을 설명할 수 있는 원인과 대안 설명을 구분해 확인합니다.")}</Box>
        <p className="muted">{tr("수집한 사실을 재사용하고, 대안 설명과 시간 선후를 확인합니다. 내부 검증 기록은 검토 탭에서 볼 수 있습니다.")}</p>
      </Entry>);
  }

  if (progress.length) {
    const groups = [...DOMAINS, { id: "other", title: tr("기타 도구") }]
      .map((d) => ({ domain: d, calls: progress.filter((p) => domainOf(p.tool).id === d.id) }))
      .filter((g) => g.calls.length);
    entries.push(
      <Entry key="inv" label={tr("조사")} time={progress[0].started_at || progress[0].at} base={base}>
        <SpaceBetween size="s">
          <Box>{trx("{0}개 영역에서 증거를 조회했습니다.", [groups.length])}</Box>
          <details><summary>{tr("조회 기록")}</summary>{groups.map((g) => <ToolGroupCard key={g.domain.id} domain={g.domain} calls={g.calls} base={base} />)}</details>
        </SpaceBetween>
      </Entry>);
  } else if (meta.status === "INVESTIGATING" && data.hc && !data.hyp && !data.context) {
    entries.push(<Entry key="inv-wait" label={tr("조사")} time={stepAt("health_check")} base={base}><Box>{tr("조사 에이전트를 시작했습니다…")}</Box></Entry>);
  }

  if (!hyps.length && data.hypv?.verifications?.length) {
    for (const v of data.hypv.verifications.filter((v) => v.status === "supported")) {
      const h = (data.hyp?.hypotheses || []).find((h) => h.id === v.id);
      entries.push(<Entry key={`preliminary-${v.id}`} label={tr("중간 조사 결과")} time={usageAt(`verify-${v.id.toLowerCase()}`)} base={base}>
        <Box color="text-body-secondary">{tr("현재까지 확인한 관찰입니다. 최종 근본 원인 판정 전입니다.")}</Box>
        <FindingChain finding={{ ...v, statement: h?.statement || v.summary, role: "open" }} progress={allProgress} base={base} />
      </Entry>);
    }
  }

  if (hyps.length) {
    const live = hyps.filter((h) => h.status === "supported" && h.id === rootId);
    const contributing = hyps.filter((h) => h.id !== rootId && h.status === "supported" && h.role === "contributing");
    live.forEach((h) => entries.push(
      <Entry key={`h-${h.id}`} label={tr("조사 결과")} time={invAt} base={base} accent={h.id === rootId}>
        <FindingChain finding={h} isRoot={h.id === rootId} progress={allProgress} base={base} />
      </Entry>));
    if (contributing.length) {
      entries.push(
        <Entry key="contributing" label={tr("관련 결과")} time={invAt} base={base}>
          <details><summary>{trx("함께 영향을 준 요인 {0}개", [contributing.length])}</summary>
            {contributing.map((h) => <FindingChain key={h.id} finding={h} progress={allProgress} base={base} />)}
          </details>
        </Entry>);
    }
  }

  if (inv.verdict && !rootId) {
    entries.push(
      <Entry key="verdict" label={tr("결론")} time={invAt} base={base} accent>
        <SpaceBetween size="xs">
          <Box variant="h4">{inv.user_answer || inv.symptom_summary || (inv.verdict === "healthy" ? tr("이상 없음") : tr("조사 완료"))}</Box>
        </SpaceBetween>
      </Entry>);
  }

  if (data.plan) {
    const p = data.plan;
    entries.push(
      <Entry key="plan" label={tr("완화 계획")} time={planAt} base={base}>
        <SpaceBetween size="xxs">
          <Box>{planHeadline(p) || (p.state === "valid" ? tr("조치 계획을 만들었습니다") : tr("조치 계획을 만들지 못했습니다"))}</Box>
          <Box fontSize="body-s" color="text-body-secondary">
            {trx("승인 필요 {0} · 사람 절차 {1} · 차단 {2} — 자세한 내용은 완화계획 탭", [(p.executable_steps || []).length, (p.human_steps || []).length, (p.blocked_steps || []).length])}
          </Box>
        </SpaceBetween>
      </Entry>);
  }

  if (data.approval) {
    const a = data.approval;
    entries.push(
      <Entry key="approval" label={tr("사람 승인")} time={a.decided_at || a.waiting_since} base={base}>
        {a.state === "WAITING" ? <StatusIndicator type="pending">{tr("승인 대기 중 · 완화계획 탭에서 결정하세요")}</StatusIndicator>
          : a.state === "DECIDED" ? <Box>{trx("승인 {0} · 거절 {1} · {2}", [(a.approved || []).join(", ") || tr("없음"), (a.rejected || []).join(", ") || tr("없음"), (a.approver || "").split("/").pop()])}</Box>
            : <StatusIndicator type="stopped">{a.state === "EXPIRED" ? tr("승인 시간이 지나 실행하지 않았습니다") : a.state}</StatusIndicator>}
      </Entry>);
  }

  if (data.verify) {
    const v = data.verify;
    entries.push(
      <Entry key="execution-verify" label={tr("실행·검증")} time={v.updated_at} base={base} accent>
        <SpaceBetween size="xxs">
          <StatusIndicator type={v.verdict === "RESOLVED" ? "success" : "warning"}>{v.verdict}</StatusIndicator>
          <Box>{v.verdict_basis}</Box>
          {(v.exec_results || []).map((r) => <div key={r.step_id} className="ev-line"><Box variant="code">{r.step_id} {r.action}</Box> {r.status} {(r.result || {}).sql_executed || (r.result || {}).message || r.reason || ""}</div>)}
        </SpaceBetween>
      </Entry>);
  }

  if (meta.finished_at) {
    const st = statusOf(meta.status);
    entries.push(
      <Entry key="end" label={tr("종료")} time={meta.finished_at} base={base}>
        <StatusIndicator type={st.type}>{appWording(meta.target, `status:${meta.status}`, st.label)}</StatusIndicator>
      </Entry>);
  }

  for (const c of data.chats || []) {
    entries.push(
      <Entry key={`c-${c.asked_at}-${c.session_id}`} label={tr("후속 질문")} time={c.asked_at} base={base}>
        <ChatExchange chat={c} />
      </Entry>);
  }

  return (
    <div className="timeline">
      <p className="timeline-note muted">{tr("왼쪽은 KST 시각과 조사 시작 후 경과 시간입니다. 관찰의 측정 시각·자료 수집 시각은 카드 안에 따로 표시합니다. 원본 문장·로그의 시간 표기는 그대로 보존합니다.")}</p>
      {entries.sort((a, b) => {
        const at = Date.parse(a.props.time), bt = Date.parse(b.props.time);
        return Number.isFinite(at) && Number.isFinite(bt) ? at - bt : 0;
      })}
      <GapCards gaps={investigationGaps(data)} piDisabled={isPerformanceInsightsDisabled(data.context)} />
      {live && meta.status === "INVESTIGATING" && (
        <Entry key="live" label={tr("진행 중")} time={new Date().toISOString()} base={base}>
          <SpaceBetween size="s">
            <Box color="text-body-secondary">{tr("에이전트가 조사하고 있습니다…")}</Box>
            <LoadingBar variant="gen-ai" />
            <SteerInput incidentId={data.incident_id} notify={notify} onSent={onAsked} />
          </SpaceBetween>
        </Entry>
      )}
      <div className="tl-ask">
        <AskPanel incidentId={data.incident_id} notify={notify} onDone={onAsked} target={meta.target} />
      </div>
    </div>
  );
}

export { Markdown };
