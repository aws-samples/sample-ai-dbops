// 다중 가설 조사 화면 조각: 컨텍스트(토폴로지·최근 변경·알람·과거 조사·접속 클라이언트), 가설 생성, 가설별 병렬 검증 카드, steering
import { useState } from "react";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Link from "@cloudscape-design/components/link";
import PromptInput from "@cloudscape-design/components/prompt-input";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { api } from "../api.js";
import { dur, fmtShortTime, fmtTime, statusOf } from "../format.js";
import { ToolCallList } from "./ToolGroupCard.jsx";
import EvidenceLine, { CounterList } from "./Evidence.jsx";
import { SERVICE_NAME_RE, serviceHref } from "../appsignals-model.js";
import { t as tr } from "../i18n.js";
import { tx as trx } from "../i18n-jsx.js";

export const PERSPECTIVE = {
  past_pattern: tr("과거 패턴"), baseline_anomaly: tr("기준선 이상"), change_correlation: tr("변경 상관"),
  dependency: tr("의존성 전파"), resource_constraint: tr("자원 한계"),
};
const CLASS = { root_cause_candidate: ["red", tr("근본 원인 후보")], cause: ["blue", tr("기여 원인")], symptom: ["grey", tr("증상")],
  unrelated: ["grey", tr("무관")], unverified: ["grey", tr("검증 안 됨")] };
const VSTATUS = { supported: ["success", tr("지지됨")], refuted: ["error", tr("반증됨")], inconclusive: ["warning", tr("판정 보류")] };

// ── 컨텍스트 (애플리케이션 서비스): 선언된 의존 서비스·저장소. 측정값이 아니므로 그렇게 적는다 ──
function AppContextView({ ctx }) {
  const topo = ctx.topology || {};
  const deps = topo.declared_dependencies || [];
  const stores = topo.declared_stores || [];
  const changes = ctx.recent_changes || [];
  const alarms = ctx.alarms || [];
  const firing = alarms.filter((a) => a.state === "ALARM");
  return (
    <SpaceBetween size="s">
      <Box variant="h4">{tr("컨텍스트 · 무엇이 영향을 받았고, 최근 무엇이 바뀌었나")}</Box>
      <ColumnLayout columns={3} variant="text-grid">
        <div>
          <Box variant="awsui-key-label">{tr("서비스 구성 (선언)")}</Box>
          <div className="ev-line"><Badge color="blue">{tr("서비스")}</Badge> <Box variant="code">{topo.service || "-"}</Box> <Box variant="span" fontSize="body-s" color="text-body-secondary">{topo.environment}</Box></div>
          {deps.length ? deps.map((d) => (
            <div key={d} className="ev-line"><Badge color="grey">{tr("의존 서비스")}</Badge> {SERVICE_NAME_RE.test(d) ? <Link href={serviceHref(d)}>{d}</Link> : <Box variant="code">{d}</Box>}</div>
          )) : <Box color="text-body-secondary">{tr("선언된 의존 서비스 없음")}</Box>}
          {stores.map((s) => <div key={s} className="ev-line"><Badge color="grey">{tr("저장소")}</Badge> {s}</div>)}
          <Box fontSize="body-s" color="text-status-warning">{tr("선언된 값이며 측정값이 아닙니다")}</Box>
          <Box fontSize="body-s" color="text-body-secondary">{tr("실제 호출 관계는 조사 도구(트레이스·지표)의 결과로 확인합니다.")}</Box>
        </div>
        <div>
          <Box variant="awsui-key-label">{trx("최근 변경 ({0})", [changes.length])}</Box>
          {changes.length ? changes.slice(0, 6).map((c, i) => (
            <div key={i} className="ev-line"><Box variant="span" fontSize="body-s" color="text-body-secondary">{fmtShortTime(c.at)} · {c.source}</Box> {c.detail}</div>
          )) : <Box color="text-body-secondary">{tr("워크플로는 애플리케이션 변경 이벤트를 수집하지 않습니다. 필요하면 조사 도구(list_change_events)로 확인합니다.")}</Box>}
        </div>
        <div>
          <Box variant="awsui-key-label">{tr("알람 · 과거 조사")}</Box>
          {firing.length ? firing.map((a) => <div key={a.name} className="ev-line"><StatusIndicator type="error">{a.name}</StatusIndicator></div>)
            : <Box color="text-body-secondary">{trx("발생 중인 알람 없음 (관련 알람 {0}개)", [alarms.length])}</Box>}
          {(ctx.past_incidents || []).map((p) => (
            <div key={p.incident_id} className="ev-line">
              <Link href={`#/incident/${p.incident_id}`}>{fmtShortTime(p.started_at)}</Link>{" "}
              <Box variant="span" fontSize="body-s">{statusOf(p.status).label} · {(p.findings || []).map((f) => f.case_id || tr("케이스 없음")).join(", ") || tr("원인 없음")}</Box>
            </div>
          ))}
        </div>
      </ColumnLayout>
      {(ctx.gaps || []).length > 0 && <Box fontSize="body-s" color="text-status-warning">{trx("수집 공백: {0}", [ctx.gaps.map((g) => g.area).join(", ")])}</Box>}
    </SpaceBetween>
  );
}

// ── 컨텍스트 ──
export function ContextView({ ctx }) {
  const topo = ctx.topology || {};
  if (topo.kind === "app_service") return <AppContextView ctx={ctx} />;
  const inst = Object.entries(topo.instances || {});
  const changes = ctx.recent_changes || [];
  const alarms = ctx.alarms || [];
  const firing = alarms.filter((a) => a.state === "ALARM");
  return (
    <SpaceBetween size="s">
      <Box variant="h4">{tr("컨텍스트 · 무엇이 영향을 받았고, 최근 무엇이 바뀌었나")}</Box>
      <ColumnLayout columns={3} variant="text-grid">
        <div>
          <Box variant="awsui-key-label">{tr("토폴로지")}</Box>
          {inst.length ? inst.map(([id, i]) => (
            <div key={id} className="ev-line"><Badge color={i.role === "writer" ? "blue" : "grey"}>{i.role}</Badge> <Box variant="code">{id}</Box> <Box variant="span" fontSize="body-s" color="text-body-secondary">{i.class} · {i.az}</Box></div>
          )) : (topo.nodes || []).map((n) => (
            <div key={n.node} className="ev-line"><Badge color={n.role === "primary" ? "blue" : "grey"}>{n.role}</Badge> <Box variant="code">{n.node}</Box></div>
          ))}
          {(topo.rds_proxies || []).length > 0 && <Box fontSize="body-s">RDS Proxy: {topo.rds_proxies.map((p) => p.name).join(", ")}</Box>}
          {topo.cloudformation_stack && <Box fontSize="body-s" color="text-body-secondary">CloudFormation {topo.cloudformation_stack}</Box>}
        </div>
        <div>
          <Box variant="awsui-key-label">{trx("최근 {0}시간 변경 ({1})", [ctx.window?.changes_hours || 24, changes.length])}</Box>
          {changes.length ? changes.slice(0, 6).map((c, i) => (
            <div key={i} className="ev-line"><Box variant="span" fontSize="body-s" color="text-body-secondary">{fmtShortTime(c.at)} · {c.source}</Box> {c.detail}</div>
          )) : <Box color="text-body-secondary">{tr("변경 없음")}</Box>}
          {changes.length > 6 && (
            <ExpandableSection headerText={tr("나머지 {0}건", [changes.length - 6])} variant="footer">
              {changes.slice(6).map((c, i) => <div key={i} className="ev-line"><Box variant="span" fontSize="body-s" color="text-body-secondary">{fmtShortTime(c.at)} · {c.source}</Box> {c.detail}</div>)}
            </ExpandableSection>
          )}
        </div>
        <div>
          <Box variant="awsui-key-label">{tr("알람 · 과거 조사")}</Box>
          {firing.length ? firing.map((a) => <div key={a.name} className="ev-line"><StatusIndicator type="error">{a.name}</StatusIndicator></div>)
            : <Box color="text-body-secondary">{trx("발생 중인 알람 없음 (관련 알람 {0}개)", [alarms.length])}</Box>}
          {(ctx.past_incidents || []).map((p) => (
            <div key={p.incident_id} className="ev-line">
              <Link href={`#/incident/${p.incident_id}`}>{fmtShortTime(p.started_at)}</Link>{" "}
              <Box variant="span" fontSize="body-s">{statusOf(p.status).label} · {(p.findings || []).map((f) => f.case_id || tr("케이스 없음")).join(", ") || tr("원인 없음")}</Box>
            </div>
          ))}
        </div>
      </ColumnLayout>
      {(ctx.runtime_clients || []).length > 0 && (
        <ExpandableSection headerText={tr("접속 중인 클라이언트 {0}그룹 (사용자 · DB)", [ctx.runtime_clients.length])} variant="footer">
          {ctx.runtime_clients.map((r, i) => (
            <div key={i} className="ev-line">
              <Box variant="code">{r.user}</Box> · {r.database} · {Object.entries(r.states).map(([k, v]) => `${k} ${v}`).join(", ")}
              {r.longest_running_s ? tr(" · 최장 {0}s", [r.longest_running_s]) : ""}{Object.keys(r.waits || {}).length ? tr(" · 대기 {0}", [Object.keys(r.waits).join(", ")]) : ""}
            </div>
          ))}
        </ExpandableSection>
      )}
      {(ctx.gaps || []).length > 0 && <Box fontSize="body-s" color="text-status-warning">{trx("수집 공백: {0}", [ctx.gaps.map((g) => g.area).join(", ")])}</Box>}
    </SpaceBetween>
  );
}

// ── 가설 생성 ──
export function HypothesesView({ hyp, calls, base }) {
  return (
    <SpaceBetween size="s">
      <Box variant="h4">{trx("원인을 {0}개 방향으로 확인합니다.", [hyp.hypotheses?.length || 0])}</Box>
      {hyp.symptom_summary && <Box>{hyp.symptom_summary}</Box>}
      {(hyp.hypotheses || []).map((h) => (
        <div key={h.id} className="hypothesis-question">
          <div className="message-meta"><span className="kind-tag">{trx("가설 {0}", [h.id])}</span><span>{PERSPECTIVE[h.perspective] || h.perspective}</span></div>
          <p>{h.statement}</p>
          <ExpandableSection headerText={tr("이 설명을 어떻게 확인하나요?")} variant="footer">
            {h.why_plausible && <p>{h.why_plausible}</p>}
            <Box fontSize="body-s">{trx("지지 근거 확인: {0}", [(h.support_plan || []).join(" / ") || tr("별도 계획 미기록")])}</Box>
            <Box fontSize="body-s">{trx("다른 설명·반대 증거 확인: {0}", [(h.refute_plan || []).join(" / ")])}</Box>
          </ExpandableSection>
        </div>
      ))}
      {hyp.notes && <ExpandableSection headerText={tr("조사 방향 참고")} variant="footer"><Box fontSize="body-s" color="text-body-secondary">{hyp.notes}</Box></ExpandableSection>}
      {calls.length > 0 && (
        <ExpandableSection headerText={tr("가설을 세우려고 조회한 도구 {0}회", [calls.length])} variant="footer">
          <ToolCallList calls={calls} base={base} />
        </ExpandableSection>
      )}
    </SpaceBetween>
  );
}

// ── 가설별 병렬 검증 카드 (DevOps Agent 의 하위 에이전트 카드) ──
export function VerifyCards({ hyp, hypv, progress, base }) {
  const ver = Object.fromEntries((hypv?.verifications || []).map((v) => [v.id, v]));
  return (
    <SpaceBetween size="s">
      <Box>{tr("각 설명을 뒷받침하는 관찰과, 설명이 틀렸을 가능성을 함께 확인합니다.")}</Box>
      {(hyp.hypotheses || []).map((h) => {
        const calls = progress.filter((p) => p.phase === `verify-${h.id.toLowerCase()}`);
        const v = ver[h.id];
        const running = !v;
        const first = calls[0];
        const last = calls[calls.length - 1];
        const span = first ? dur(first.started_at, last.ended_at || last.started_at) : "";
        const [st, stLabel] = v ? (VSTATUS[v.status] || ["info", v.status]) : ["in-progress", tr("검증 중")];
        const [cc, cl] = v ? (CLASS[v.classification] || ["grey", v.classification || "-"]) : [null, null];
        return (
          <div key={h.id} className="tool-card">
            <ExpandableSection
              variant="container"
              headerText={tr("{0} · {1} 검증", [h.id, PERSPECTIVE[h.perspective] || tr("가설")])}
              headerInfo={
                <SpaceBetween direction="horizontal" size="xs" alignItems="center">
                  <StatusIndicator type={running && !v ? "in-progress" : st}>{v ? stLabel : tr("검증 중")}</StatusIndicator>
                  {cl && <Badge color={cc}>{cl}</Badge>}
                  <Box fontSize="body-s" color="text-body-secondary">{calls.length} tool calls{span ? ` · ${span}` : ""}</Box>
                </SpaceBetween>
              }
              headerDescription={h.statement}
            >
              <SpaceBetween size="s">
                {v?.summary && <Box variant="p"><b>{tr("결과")}</b> {v.summary}</Box>}
                {v && (
                  <>
                    {(v.evidence_for || []).map((e, i) => (
                      <EvidenceLine key={`f${i}`} kind={tr("지지")} tool={e.tool} text={e.observation} hypId={h.id}
                        progress={progress} base={base} unverified={e.unverified} traceIds={e.trace_ids} />
                    ))}
                    <CounterList items={v.evidence_against_checked} hypId={h.id} progress={progress} base={base} />
                    {v.timing && <Box fontSize="body-s"><b>{tr("선후 관계")}</b> {v.timing}{v.onset ? tr(" (시작 {0})", [fmtTime(v.onset)]) : ""}</Box>}
                    {v.reason && <Box fontSize="body-s" color="text-body-secondary">{trx("판정 이유: {0}", [v.reason])}</Box>}
                  </>
                )}
                {calls.length > 0 && <ToolCallList calls={calls} base={base} />}
              </SpaceBetween>
            </ExpandableSection>
          </div>
        );
      })}
    </SpaceBetween>
  );
}

// ── 조사 방향 제시 (steering) ──
export function SteerInput({ incidentId, notify, onSent }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const send = async () => {
    const t = text.trim();
    if (!t) return;
    setBusy(true);
    try {
      await api(`/api/incidents/${incidentId}/steer`, { method: "POST", body: JSON.stringify({ text: t }) });
      setText("");
      notify("success", tr("지시를 남겼습니다. 아직 시작하지 않은 단계(가설 생성·검증·판정)부터 반영됩니다"));
      onSent?.();
    } catch (e) { notify("error", e.message); } finally { setBusy(false); }
  };
  return (
    <SpaceBetween size="xxs">
      <Box fontSize="body-s" color="text-body-secondary">{tr("조사 방향을 자연어로 알려 주면 다음 단계에 반영합니다 (예: \"배치 세션은 정상 작업이니 다른 원인도 봐줘\")")}</Box>
      <PromptInput value={text} onChange={({ detail }) => setText(detail.value)} onAction={send} disabled={busy}
        actionButtonIconName="send" actionButtonAriaLabel={tr("지시 보내기")} placeholder={tr("조사 방향 제시")} ariaLabel={tr("조사 방향 제시")} minRows={1} maxRows={4} />
    </SpaceBetween>
  );
}
