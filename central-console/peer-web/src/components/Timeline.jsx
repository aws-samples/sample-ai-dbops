// 조사 타임라인 (AWS DevOps Agent 형식): 왼쪽에 단계 이름과 경과 시간(+1m26s), 오른쪽에 내용.
// 질문 → 접수 → Health Check(이상 지표 그래프) → 컨텍스트(토폴로지·최근 변경·과거 조사) → 가설 생성 → 병렬 검증(가설별 카드)
// → 반증 강제(워크플로) → Observation(판정) → 결론 → 계획·승인·실행 → 후속 질문. 조사 중에는 steering 입력
import Box from "@cloudscape-design/components/box";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Badge from "@cloudscape-design/components/badge";
import Table from "@cloudscape-design/components/table";
import LoadingBar from "@cloudscape-design/chat-components/loading-bar";
import { fmtNum, rel, stepTime, statusOf } from "../format.js";
import Markdown from "../markdown.jsx";
import MetricChart from "./MetricChart.jsx";
import ToolGroupCard, { DOMAINS, domainOf } from "./ToolGroupCard.jsx";
import AskPanel, { ChatExchange } from "./AskPanel.jsx";
import { ContextView, HypothesesView, SteerInput, VerifyCards } from "./Reasoning.jsx";
import { t as tr } from "../i18n.js";
import { tx as trx } from "../i18n-jsx.js";

const H_STATUS = { supported: ["success", tr("지지됨")], refuted: ["error", tr("반증됨")], inconclusive: ["warning", tr("판정 보류")] };
const ROLE = { root_cause: tr("근본 원인"), contributing: tr("기여 요인"), symptom: tr("증상"), rejected: tr("기각"), open: tr("미결") };

function Entry({ label, time, base, accent, children }) {
  return (
    <div className={`tl-entry${accent ? " tl-accent" : ""}`}>
      <div className="tl-left">
        <div className="tl-label">{label}</div>
        <div className="tl-time">{rel(time, base)}</div>
      </div>
      <div className="tl-rail"><span className="tl-dot" /></div>
      <div className="tl-body">{children}</div>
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

function Observation({ h, isRoot }) {
  const [type, label] = H_STATUS[h.status] || ["info", h.status];
  return (
    <SpaceBetween size="xs">
      <SpaceBetween direction="horizontal" size="xs" alignItems="center">
        <Box variant="h4">{h.statement}</Box>
      </SpaceBetween>
      <SpaceBetween direction="horizontal" size="xs" alignItems="center">
        <StatusIndicator type={type}>{label}</StatusIndicator>
        <Badge color={isRoot ? "red" : h.role === "contributing" ? "blue" : "grey"}>{ROLE[h.role] || h.role}</Badge>
        <Box variant="code">{h.id}</Box>
        {h.case_id ? <Badge>{h.case_id}</Badge> : <Box fontSize="body-s" color="text-body-secondary">{tr("카탈로그 케이스 없음")}</Box>}
      </SpaceBetween>
      {(h.evidence_for || []).map((e, i) => (
        <div key={`f${i}`} className="ev-line"><Box variant="code">{e.tool}</Box> {e.observation}</div>
      ))}
      {(h.evidence_against_checked || []).length > 0 && (
        <ExpandableSection headerText={tr("반증 확인 {0}건", [h.evidence_against_checked.length])} variant="footer">
          <SpaceBetween size="xxs">
            {h.evidence_against_checked.map((e, i) => (
              <div key={`a${i}`} className="ev-line"><b>{e.check}</b>{e.tool ? <> · <Box variant="code">{e.tool}</Box></> : null} → {e.result}</div>
            ))}
          </SpaceBetween>
        </ExpandableSection>
      )}
      {h.reason && <Box fontSize="body-s" color="text-body-secondary">{trx("판정 이유: {0}", [h.reason])}</Box>}
    </SpaceBetween>
  );
}

function HealthCheck({ hc, incidentId }) {
  const results = hc.results || [];
  const abnormal = results.filter((r) => r.status === "ABNORMAL");
  const unknown = results.filter((r) => r.status === "UNKNOWN");
  const ok = results.filter((r) => r.status === "OK");
  return (
    <SpaceBetween size="s">
      <Box variant="h4">{trx("Health Check · 이상 {0} · 확인 불가 {1} · 정상 {2}", [abnormal.length, unknown.length, ok.length])}</Box>
      <Box color="text-body-secondary">{tr("LLM 없이 엔진별 고정 점검을 먼저 실행했습니다. 현재값을 직전 1시간·전주 같은 시각과 비교합니다.")}</Box>
      {abnormal.map((r) => (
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
      ))}
      {unknown.length > 0 && (
        <div className="obs-card">
          <SpaceBetween size="xxs">
            <Box variant="h5">{tr("확인하지 못한 항목 (0 이나 정상으로 취급하지 않음)")}</Box>
            {unknown.map((r) => <div key={r.id} className="ev-line"><StatusIndicator type="warning">{r.title}</StatusIndicator> <Box variant="span" color="text-body-secondary">{r.note}</Box></div>)}
          </SpaceBetween>
        </div>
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
  const hyps = flatten(inv.hypotheses);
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
    <Entry key="q" label={tr("질문")} time={signal.received_at || base} base={base}>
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
      <Box>
        {trx("대상 {0} 를 확인했습니다. 현재 writer 는 {1}{2}입니다.", [<Box variant="code">{t.target_id}</Box>, <Box variant="code">{t.writer_instance || t.primary_node || "-"}</Box>,
          t.grade ? trx(", 서버 등급 {0}", [<b>{t.grade.toUpperCase()}</b>]) : null])}
      </Box>
    </Entry>);

  if (data.hc) {
    entries.push(
      <Entry key="hc" label="Health Check" time={stepAt("health_check") || data.hc.updated_at} base={base}>
        <HealthCheck hc={data.hc} incidentId={data.incident_id} />
      </Entry>);
  }

  if (data.context) {
    entries.push(
      <Entry key="ctx" label={tr("컨텍스트")} time={stepAt("context") || data.context.updated_at} base={base}>
        <ContextView ctx={data.context} />
      </Entry>);
  }

  for (const s of data.steering || []) {
    entries.push(
      <Entry key={`steer-${s.at}`} label="Steering" time={s.at} base={base}>
        <Box>{s.text}</Box>
        <Box fontSize="body-s" color="text-body-secondary">{trx("{0} · 이후 단계에 반영", [(s.by || "").split("/").pop()])}</Box>
      </Entry>);
  }

  if (data.hyp) {
    const hypCalls = allProgress.filter((p) => p.phase === "hypothesize");
    entries.push(
      <Entry key="hyp" label={tr("가설 생성")} time={usageAt("hypothesize") || stepAt("hypothesize")} base={base}>
        <HypothesesView hyp={data.hyp} calls={hypCalls} base={base} />
      </Entry>);
    const firstVerify = allProgress.find((p) => String(p.phase || "").startsWith("verify-"));
    entries.push(
      <Entry key="verify" label={tr("병렬 검증")} time={firstVerify?.started_at || usageAt("hypothesize")} base={base}>
        <VerifyCards hyp={data.hyp} hypv={data.hypv} progress={allProgress} base={base} />
      </Entry>);
    if ((data.hypv?.workflow_checks || []).length) {
      entries.push(
        <Entry key="enforce" label={tr("반증 강제")} time={stepAt("verify")} base={base}>
          <SpaceBetween size="xxs">
            <Box>{tr("워크플로가 검증 결과를 결정론으로 확인했습니다 (프롬프트가 아닌 단계로 강제).")}</Box>
            {data.hypv.workflow_checks.map((c, i) => <div key={i} className="ev-line"><StatusIndicator type="warning">{c}</StatusIndicator></div>)}
          </SpaceBetween>
        </Entry>);
    }
  }

  if (progress.length) {
    const groups = [...DOMAINS, { id: "other", title: tr("기타 도구") }]
      .map((d) => ({ domain: d, calls: progress.filter((p) => domainOf(p.tool).id === d.id) }))
      .filter((g) => g.calls.length);
    entries.push(
      <Entry key="inv" label={tr("조사")} time={progress[0].started_at || progress[0].at} base={base}>
        <SpaceBetween size="s">
          <Box>{trx("Health Check 결과로 가설을 세우고, {0}개 영역에서 증거를 조회했습니다 (도구 호출 {1}회).", [groups.length, progress.length])}</Box>
          {groups.map((g) => <ToolGroupCard key={g.domain.id} domain={g.domain} calls={g.calls} base={base} />)}
        </SpaceBetween>
      </Entry>);
  } else if (meta.status === "INVESTIGATING" && data.hc && !data.hyp && !data.context) {
    entries.push(<Entry key="inv-wait" label={tr("조사")} time={stepAt("health_check")} base={base}><Box>{tr("조사 에이전트를 시작했습니다…")}</Box></Entry>);
  }

  if (hyps.length) {
    const ordered = [...hyps].sort((a, b) => (b.id === rootId) - (a.id === rootId));
    ordered.forEach((h) => entries.push(
      <Entry key={`h-${h.id}`} label="Observation" time={invAt} base={base} accent={h.id === rootId}>
        <Observation h={h} isRoot={h.id === rootId} />
      </Entry>));
  }

  if (inv.verdict) {
    entries.push(
      <Entry key="verdict" label={tr("결론")} time={invAt} base={base} accent>
        <SpaceBetween size="xs">
          <Box variant="h4">{inv.user_answer || inv.symptom_summary || (inv.verdict === "healthy" ? tr("이상 없음") : tr("조사 완료"))}</Box>
          {rootId && <Box>{trx("근본 원인 {0} · 확신도 {1} · {2}", [<b>{rootId}</b>, inv.root_cause?.confidence, inv.root_cause?.basis])}</Box>}
          {(inv.investigation_gaps || []).length > 0 && (
            <Box fontSize="body-s" color="text-body-secondary">{trx("수집 공백: {0}", [inv.investigation_gaps.map((g) => g.area).join(", ")])}</Box>
          )}
        </SpaceBetween>
      </Entry>);
  }

  if (data.plan) {
    const p = data.plan;
    entries.push(
      <Entry key="plan" label={tr("조치 계획")} time={planAt} base={base}>
        <SpaceBetween size="xxs">
          <Box>{p.summary || (p.state === "valid" ? tr("조치 계획을 만들었습니다") : tr("조치 계획을 만들지 못했습니다"))}</Box>
          <Box fontSize="body-s" color="text-body-secondary">
            {trx("승인 필요 {0} · 사람 절차 {1} · 차단 {2} — 자세한 내용은 조치 계획 탭", [(p.executable_steps || []).length, (p.human_steps || []).length, (p.blocked_steps || []).length])}
          </Box>
        </SpaceBetween>
      </Entry>);
  }

  if (data.approval) {
    const a = data.approval;
    entries.push(
      <Entry key="approval" label={tr("사람 승인")} time={a.decided_at || a.waiting_since} base={base}>
        {a.state === "WAITING" ? <StatusIndicator type="pending">{tr("승인 대기 중 · 조치 계획 탭에서 결정하세요")}</StatusIndicator>
          : a.state === "DECIDED" ? <Box>{trx("승인 {0} · 거절 {1} · {2}", [(a.approved || []).join(", ") || tr("없음"), (a.rejected || []).join(", ") || tr("없음"), (a.approver || "").split("/").pop()])}</Box>
            : <StatusIndicator type="stopped">{a.state === "EXPIRED" ? tr("승인 시간이 지나 실행하지 않았습니다") : a.state}</StatusIndicator>}
      </Entry>);
  }

  if (data.verify) {
    const v = data.verify;
    entries.push(
      <Entry key="verify" label={tr("실행·검증")} time={v.updated_at} base={base} accent>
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
        <StatusIndicator type={st.type}>{st.label}</StatusIndicator>
      </Entry>);
  }


  return (
    <div className="timeline">
      <div className="tl-ask">
        <AskPanel incidentId={data.incident_id} notify={notify} onDone={onAsked} />
        {(data.chats || []).length > 0 && (
          <Box margin={{ top: "s" }}>
            <SpaceBetween size="s">
              {[...data.chats].reverse().slice(0, 3).map((c) => <ChatExchange key={`c-${c.asked_at}-${c.session_id}`} chat={c} />)}
              {data.chats.length > 3 && (
                <ExpandableSection headerText={tr("이전 질문 {0}건", [data.chats.length - 3])}>
                  <SpaceBetween size="s">
                    {[...data.chats].reverse().slice(3).map((c) => <ChatExchange key={`o-${c.asked_at}-${c.session_id}`} chat={c} />)}
                  </SpaceBetween>
                </ExpandableSection>)}
            </SpaceBetween>
          </Box>)}
      </div>
      {entries}
      {live && meta.status === "INVESTIGATING" && (
        <Entry key="live" label={tr("진행 중")} time={new Date().toISOString()} base={base}>
          <SpaceBetween size="s">
            <Box color="text-body-secondary">{tr("에이전트가 조사하고 있습니다…")}</Box>
            <LoadingBar variant="gen-ai" />
            <SteerInput incidentId={data.incident_id} notify={notify} onSent={onAsked} />
          </SpaceBetween>
        </Entry>
      )}
    </div>
  );
}

export { Markdown };
