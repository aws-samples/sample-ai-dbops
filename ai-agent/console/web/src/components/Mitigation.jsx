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
import Modal from "@cloudscape-design/components/modal";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { api } from "../api.js";
import { fmtTime } from "../format.js";
import PostCheck from "./PostCheck.jsx";
import { appWording } from "../appsignals-model.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

const RISK_COLOR = { HIGH: "severity-high", MEDIUM: "severity-medium", LOW: "severity-low" };
const REC_STATUS = { PENDING: "pending", APPROVED: "success", CONSUMED: "success", REJECTED: "stopped", EXPIRED: "stopped" };
const REC_LABEL = { PENDING: t("승인 대기"), APPROVED: t("승인됨"), CONSUMED: t("실행됨"), REJECTED: t("거절됨"), EXPIRED: t("기간 만료") };

export function approvalRecordText(record) {
  const approver = String(record?.approver || "").trim();
  const identity = approver.replace(/^cognito:/, "").split("/").pop();
  const [displayName, shortId] = identity.split("#");
  const name = displayName.includes("@") ? (shortId?.slice(0, 8) || displayName.split("@")[0])
    : (/^[0-9a-f]{16,}$/i.test(displayName) ? displayName.slice(0, 8) : displayName);
  return `${REC_LABEL[record.status] || record.status}${name ? t(" · 승인자 {0}", [name]) : ""}`;
}

function List({ items }) {
  if (!items?.length) return "-";
  return <ul className="md-list">{items.map((x, i) => <li key={i}>{x}</li>)}</ul>;
}

function StepCard({ step, record, decision, onDecision }) {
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
          ) : record ? <StatusIndicator type={REC_STATUS[record.status] || "info"}>{approvalRecordText(record)}</StatusIndicator> : null}>
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <span>{step.step_id} {step.title}</span>
            {risk && <Badge color={RISK_COLOR[risk] || "grey"}>{tx("위험도 {0}", [risk])}</Badge>}
          </SpaceBetween>
        </Header>
      }
    >
      <div className="plan-rationale"><b>{t("원인과 조치의 연결")}</b><p>{step.rationale || t("근거 미기록")}</p></div>
      <div className="plan-phases">
        <section className="plan-phase"><h4>{t("01 · 준비와 영향 범위")}</h4>{step.blast_radius || t("영향 범위 미기록")}</section>
        <section className="plan-phase"><h4>{t("02 · 사전 검증")}</h4><List items={step.pre_validate} /></section>
        <section className="plan-phase"><h4>{t("03 · 적용")}</h4><code>{step.action} {JSON.stringify(step.params || {})}</code><p>{step.expected_effect || step.title}</p></section>
        <section className="plan-phase"><h4>{t("04 · 사후 검증 / 성공 기준")}</h4><List items={step.post_validate} /></section>
        <section className="plan-phase"><h4>{t("05 · 롤백")}</h4>{step.rollback || t("되돌리는 절차 미기록")}</section>
        <section className="plan-phase"><h4>{t("실행 정책")}</h4>{gate.class || "-"} · {gate.reason || t("별도 기록 없음")}</section>
      </div>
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
    return <div className="empty-investigation">
      {data.inv?.verdict ? appWording(data.meta?.target, "mitigation:empty", t("이 조사에는 완화 계획이 기록되지 않았습니다."))
        : appWording(data.meta?.target, "mitigation:pending", t("조사가 끝나면 완화 계획이 여기에 나옵니다."))}
    </div>;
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
      <PostCheck data={data} />
      <Container header={<Header variant="h2" description={plan.state === "valid" ? t("원인 해소에 필요한 조치와 실행 전후 확인 절차") : t("계획이 출력 계약을 만족하지 못했습니다")}>{t("완화 계획")}</Header>}>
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
          <Header variant="h2" counter={`(${steps.length})`} description={t("각 조치의 근거·영향·성공 기준을 확인한 뒤 승인합니다")}>{t("승인이 필요한 단계")}</Header>
          {steps.map((s) => (
            <StepCard key={s.step_id} step={s} record={records[s.step_id]}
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
                  <Box variant="h5">{t("사전 검증")}</Box><List items={s.pre_validate} />
                  <Box variant="h5">{t("사후 검증 / 성공 기준")}</Box><List items={s.post_validate} />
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
