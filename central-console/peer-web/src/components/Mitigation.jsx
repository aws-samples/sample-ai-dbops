// 조치 계획 탭: 단계별 승인/거절(승인 대기 중), 실행 SQL·사전/사후 확인·롤백·영향 범위, 사람 절차, 차단된 단계.
// 승인은 콘솔 → 승인 Lambda 경로 하나뿐이며, 승인자는 서버가 STS 로 확인한 ARN 이다
import { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Modal from "@cloudscape-design/components/modal";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { api } from "../api.js";
import { fmtTime } from "../format.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const RISK_COLOR = { HIGH: "severity-high", MEDIUM: "severity-medium", LOW: "severity-low" };
const REC_STATUS = { PENDING: "pending", APPROVED: "success", CONSUMED: "success", REJECTED: "stopped", EXPIRED: "stopped" };

function List({ items }) {
  if (!items?.length) return "-";
  return <ul className="md-list">{items.map((x, i) => <li key={i}>{x}</li>)}</ul>;
}

// 종료 대상 세션: 승인 직전 지금 상태를 다시 조회한다 (읽기 전용). 조사 시점과 달라졌을 수 있다
function TargetSession({ incidentId, step }) {
  const [s, setS] = useState(null);
  const [busy, setBusy] = useState(false);
  const load = async () => {
    setBusy(true);
    try { setS(await api(`/api/incidents/${incidentId}/steps/${step.step_id}/session`)); }
    catch (e) { setS({ status: "ERROR", error: e.message }); }
    finally { setBusy(false); }
  };
  const x = s?.session || {};
  return (
    <div className="spec-card">
      <SpaceBetween size="xs">
        <SpaceBetween direction="horizontal" size="xs" alignItems="center">
          <Box variant="h4">{tx("종료 대상 세션 (thread {0})", [step.params?.thread_id])}</Box>
          <Button iconName="refresh" loading={busy} onClick={load}>{s ? t("다시 조회") : t("현재 상태 조회")}</Button>
        </SpaceBetween>
        {!s && <Box fontSize="body-s" color="text-body-secondary">{t("승인 전에 이 세션이 지금도 다른 세션을 막고 있는지, 무슨 쿼리를 실행 중인지 확인하세요 (읽기 전용 조회).")}</Box>}
        {s?.status === "ERROR" && <StatusIndicator type="error">{tx("조회 실패: {0}", [s.error])}</StatusIndicator>}
        {s?.status === "OK" && !s.is_blocking && s.blocking_known !== false && (
          <Alert type="success">{tx("조회 시각 {0} 기준, 이 세션은 지금 다른 세션을 막고 있지 않습니다. 승인해도 실행 직전 재확인에서 건너뜁니다.", [fmtTime(s.observed_at)])}</Alert>)}
        {/* performance_schema 가 꺼진 DB: 잠금 대기 쌍을 볼 수 없다. "막고 있지 않다" 가 아니라 "여기서는 알 수 없다" 이고,
            승인하면 실행기가 트랜잭션 정보로 다시 확인한 뒤 종료할 수 있다 */}
        {s?.status === "OK" && !s.is_blocking && s.blocking_known === false && (
          <Alert type="warning">{tx("조회 시각 {0} 기준, 이 DB는 performance_schema가 꺼져 있어 이 세션이 다른 세션을 막고 있는지 여기서 확인할 수 없습니다. 승인하면 실행 직전에 트랜잭션 정보(INNODB_TRX)로 다시 확인합니다. 이 세션이 잠금을 기다리는 쪽이 아니고, 잠금을 쥐고 있으며, 이 세션의 트랜잭션이 시작된 뒤부터 잠금을 기다리는 세션이 있으면 {1} 어느 세션이 어느 세션을 막는지까지는 확인하지 못하므로, 조사 결과의 근거를 보고 결정하세요.", [fmtTime(s.observed_at), <b>{t("종료합니다.")}</b>])}</Alert>)}
        {s?.status === "OK" && s.is_blocking && (
          <KeyValuePairs columns={3} items={[
            { label: t("사용자@호스트"), value: `${x.user || "-"}@${x.host || "-"}` },
            { label: t("DB · 상태"), value: `${x.db || "-"} · ${x.command || "-"} · ${x.trx_state || "-"}` },
            { label: t("트랜잭션 시작 · 경과"), value: `${fmtTime(x.trx_started)} · ${x.duration_sec ?? "-"}s` },
            { label: t("잠근 행 · 변경 행"), value: `${(x.rows_locked ?? "-").toLocaleString?.() ?? x.rows_locked} · ${x.rows_modified ?? "-"}` },
            { label: t("막고 있는 세션"), value: `${s.waiting_sessions.join(", ") || "-"}${s.truncated ? t(" (일부)") : ""}` },
            { label: t("대상 테이블"), value: s.tables.join(", ") || "-" },
          ]} />)}
        {s?.status === "OK" && s.is_blocking && (
          <FormField label={t("실행 중인 쿼리 (원문 앞 1KB)")}>
            <Box variant="code">{x.info || x.query || t("(현재 실행 문장 없음 — idle in transaction 상태일 수 있습니다)")}</Box>
          </FormField>)}
      </SpaceBetween>
    </div>
  );
}

function StepCard({ step, record, decision, onDecision, incidentId }) {
  const risk = step.risk_level || step.risk;
  const gate = step.gate || {};
  return (
    <Container
      header={
        <Header variant="h3"
          description={<Box variant="code">{step.action} {JSON.stringify(step.params || {})}</Box>}
          actions={onDecision ? (
            <SegmentedControl selectedId={decision} onChange={({ detail }) => onDecision(detail.selectedId)} label={t("{0} 결정", [step.step_id])}
              options={[{ id: "reject", text: t("거절") }, { id: "approve", text: t("승인") }]} />
          ) : record ? <StatusIndicator type={REC_STATUS[record.status] || "info"}>{record.status}{record.approver ? ` · ${record.approver.split("/").pop()}` : ""}</StatusIndicator> : null}>
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <span>{step.step_id} {step.title}</span>
            {risk && <Badge color={RISK_COLOR[risk] || "grey"}>{tx("위험도 {0}", [risk])}</Badge>}
          </SpaceBetween>
        </Header>
      }
    >
      <KeyValuePairs
        columns={2}
        items={[
          { label: t("근거"), value: step.rationale || "-" },
          { label: t("분류"), value: `${gate.class || "-"} — ${gate.reason || ""}` },
          { label: t("실행 전 확인"), value: <List items={step.pre_validate} /> },
          { label: t("실행 후 확인"), value: <List items={step.post_validate} /> },
          { label: t("롤백"), value: step.rollback || "-" },
          { label: t("영향 범위"), value: step.blast_radius || "-" },
        ]}
      />
      {step.action === "MY_KILL_BLOCKING" && onDecision && <Box margin={{ top: "m" }}><TargetSession incidentId={incidentId} step={step} /></Box>}
    </Container>
  );
}

function humanSpec(step) {
  return [`[${step.step_id}] ${step.title || ""}`, step.rationale && t("근거: {0}", [step.rationale]),
    ...(step.pre_validate || []).map((x) => t("- 실행 전 확인: {0}", [x])), ...(step.post_validate || []).map((x) => t("- 실행 후 확인: {0}", [x])),
    step.rollback && t("롤백: {0}", [step.rollback])].filter(Boolean).join("\n");
}

export default function Mitigation({ data, notify, onDecided }) {
  const plan = data.plan;
  const waiting = data.approval?.state === "WAITING";
  const steps = plan?.executable_steps || [];
  const [decisions, setDecisions] = useState({});
  const [comment, setComment] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const records = Object.fromEntries((data.approval_records || []).map((r) => [r.step_id, r]));
  const grade = data.meta?.target?.grade;

  if (!plan) {
    return <Box textAlign="center" padding="xxl" color="text-body-secondary">
      {data.inv?.verdict && data.inv.verdict !== "root_cause_found" ? t("근본 원인이 없어 조치 계획을 만들지 않았습니다.") : t("조사가 끝나면 조치 계획이 여기에 나옵니다.")}
    </Box>;
  }

  const approved = steps.filter((s) => decisions[s.step_id] === "approve");
  const submit = async () => {
    setBusy(true);
    try {
      const body = { decisions: Object.fromEntries(steps.map((s) => [s.step_id, decisions[s.step_id] || "reject"])), comment };
      const r = await api(`/api/incidents/${data.incident_id}/approval`, { method: "POST", body: JSON.stringify(body) });
      if (!r.ok) throw new Error(r.error || t("승인 실패"));
      notify("success", t("승인 {0} · 거절 {1}. 승인한 단계를 실행합니다", [r.approved.length, r.rejected.length]));
      setConfirming(false);
      onDecided?.();
    } catch (e) {
      notify("error", e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <SpaceBetween size="l">
      <Container header={<Header variant="h2" description={plan.state === "valid" ? undefined : t("계획이 출력 계약을 만족하지 못했습니다")}>{t("조치 계획")}</Header>}>
        <SpaceBetween size="s">
          <Box>{plan.summary}</Box>
          {waiting && grade === "gold" && (
            <Alert type="error" header={t("GOLD 등급 대상")}>{t("운영 영향이 큰 서버입니다. 실행 SQL·영향 범위·롤백을 다시 확인하세요.")}</Alert>
          )}
          {waiting && (
            <Alert type="warning">{tx("승인 만료 {0} · 승인한 단계만 실행되고, 실행 60초 뒤 처음 이상이던 점검을 다시 확인합니다.", [fmtTime(data.approval.expires_at)])}</Alert>
          )}
        </SpaceBetween>
      </Container>

      {steps.length > 0 && (
        <SpaceBetween size="s">
          <Header variant="h2" counter={`(${steps.length})`} description={t("승인 후 Executor 가 고정 템플릿으로 실행합니다")}>{t("승인이 필요한 단계")}</Header>
          {steps.map((s) => (
            <StepCard key={s.step_id} step={s} record={records[s.step_id]} incidentId={data.incident_id}
              decision={decisions[s.step_id] || "reject"}
              onDecision={waiting ? (v) => setDecisions((d) => ({ ...d, [s.step_id]: v })) : null} />
          ))}
          {waiting && (
            <Container>
              <SpaceBetween size="s">
                <FormField label={t("코멘트 (선택)")}>
                  <Input value={comment} onChange={({ detail }) => setComment(detail.value)} placeholder={t("승인 사유, 작업 공지 등")} />
                </FormField>
                <Button variant="primary" onClick={() => setConfirming(true)}>{tx("결정 제출 (승인 {0} · 거절 {1})", [approved.length, steps.length - approved.length])}</Button>
              </SpaceBetween>
            </Container>
          )}
        </SpaceBetween>
      )}

      {(plan.human_steps || []).length > 0 && (
        <Container header={<Header variant="h2" description={t("에이전트가 실행할 수단이 없는 조치입니다. 담당자에게 전달하세요.")}>{t("다음 할 일 (사람 절차)")}</Header>}>
          <SpaceBetween size="m">
            {plan.human_steps.map((s) => (
              <div key={s.step_id} className="spec-card">
                <SpaceBetween size="xs">
                  <Box variant="h4">{s.step_id} {s.title}</Box>
                  {s.rationale && <Box>{s.rationale}</Box>}
                  <List items={[...(s.pre_validate || []), ...(s.post_validate || [])]} />
                  {s.rollback && <Box fontSize="body-s" color="text-body-secondary">{tx("롤백: {0}", [s.rollback])}</Box>}
                  <CopyToClipboard variant="button" textToCopy={humanSpec(s)} copyButtonText={t("절차 복사")} copySuccessText={t("복사했습니다")} copyErrorText={t("복사 실패")} />
                </SpaceBetween>
              </div>
            ))}
          </SpaceBetween>
        </Container>
      )}

      {(plan.blocked_steps || []).length > 0 && (
        <Container header={<Header variant="h2" description={t("정책 게이트가 막은 단계 (실행되지 않음)")}>{t("차단된 단계")}</Header>}>
          <SpaceBetween size="xs">
            {plan.blocked_steps.map((s) => <div key={s.step_id} className="ev-line"><StatusIndicator type="error">{s.step_id} {s.action}</StatusIndicator> {(s.gate || {}).reason}</div>)}
          </SpaceBetween>
        </Container>
      )}

      <Modal visible={confirming} onDismiss={() => setConfirming(false)} header={t("결정을 제출할까요?")}
        footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={() => setConfirming(false)}>{t("취소")}</Button>
          <Button variant="primary" loading={busy} onClick={submit}>{t("제출")}</Button>
        </SpaceBetween></Box>}>
        <SpaceBetween size="s">
          <Box>{tx("승인 {0}개 단계는 바로 실행됩니다. 나머지 {1}개는 거절로 기록됩니다.", [approved.length, steps.length - approved.length])}</Box>
          {approved.map((s) => <div key={s.step_id} className="ev-line"><Box variant="code">{s.step_id} {s.action} {JSON.stringify(s.params || {})}</Box></div>)}
        </SpaceBetween>
      </Modal>
    </SpaceBetween>
  );
}
