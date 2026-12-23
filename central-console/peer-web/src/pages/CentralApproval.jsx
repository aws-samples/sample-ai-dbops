import { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Textarea from "@cloudscape-design/components/textarea";
import { api } from "../api.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

export default function CentralApproval({ item, session, onUpdated }) {
  const [reason, setReason] = useState("");
  const [action, setAction] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState(null);
  const id = item.request_id || item.id;
  const path = typeof id === "string" ? `/api/execution-approvals/${encodeURIComponent(id)}` : "";
  const permitted = ["approver", "admin"].includes(session.user.role);
  const bound = item.approvable === true && item.approve_url === `${path}/approve`
    && item.deny_url === `${path}/deny`
    && [item.action, item.target, item.params_hash].every(value => typeof value === "string" && value.length > 0)
    && typeof item.summary === "string" && item.summary.length > 0;
  async function submit() {
    if (!bound || !permitted || !["approve", "deny"].includes(action) || reason.trim().length < 4) return;
    setBusy(true); setError("");
    try {
      const response = await api(`${path}/${action}`, { method: "POST", body: JSON.stringify({
        reason, expected_action: item.action, expected_target: item.target, expected_params_hash: item.params_hash,
      }) });
      setResult(response.approval); setAction(""); setReason(""); onUpdated();
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }
  return <Container header={<Header variant="h3" description={id}>{t("승인 요청 상세")}</Header>}><SpaceBetween size="m">
    <Box>{tx("대상: {0} · 조치: {1} · 상태: {2}", [item.target || t("미확인"), item.action || t("미확인"), item.status || t("미확인")])}</Box>
    <Box>{item.summary || t("요청 근거가 없어 이 화면에서 승인할 수 없습니다.")}</Box>
    <Box>{tx("파라미터 해시: {0}", [item.params_hash || t("미확인")])}</Box>
    {(item.blockers || []).map((blocker, index) => <Alert key={index} type="warning">{typeof blocker === "string" ? blocker : blocker.message || blocker.code || JSON.stringify(blocker)}</Alert>)}
    <ExpandableSection headerText={t("요청 근거 전체")}><pre className="settings-diff">{JSON.stringify(item, null, 2)}</pre></ExpandableSection>
    {error && <Alert type="error">{error}</Alert>}
    {result && <Alert type="info">{tx("{0} 상태: {1}", [result.note || t("승인 상태가 기록되었습니다. 실제 실행과 완료는 별도로 확인하세요."), result.status])}</Alert>}
    {permitted && !bound && <Alert type="info">{t("서버가 현재 요청의 승인 경로·대상·조치·파라미터 해시를 모두 제공한 경우에만 처리할 수 있습니다.")}</Alert>}
    {permitted && bound && !result && <>
      <FormField label={t("판단 사유")} constraintText={t("4자 이상 입력하세요. 선택한 대상·조치·파라미터에만 적용됩니다.")}><Textarea value={reason} disabled={busy} onChange={({ detail }) => setReason(detail.value)} /></FormField>
      <SpaceBetween direction="horizontal" size="s">
        <Button variant="primary" disabled={busy || reason.trim().length < 4} onClick={() => setAction("approve")}>{t("승인 검토")}</Button>
        <Button disabled={busy || reason.trim().length < 4} onClick={() => setAction("deny")}>{t("거부 검토")}</Button>
      </SpaceBetween>
    </>}
    <Modal visible={!!action} onDismiss={() => { if (!busy) setAction(""); }} header={action === "approve" ? t("중앙 실행 요청 승인") : t("중앙 실행 요청 거부")}
      footer={<SpaceBetween direction="horizontal" size="s"><Button disabled={busy} onClick={() => setAction("")}>{t("취소")}</Button><Button variant="primary" loading={busy} onClick={submit}>{tx("선택한 요청 {0}", [action === "approve" ? t("승인") : t("거부")])}</Button></SpaceBetween>}>
      <SpaceBetween size="m">{error && <Alert type="error">{error}</Alert>}<Box>{tx("대상: {0}", [item.target])}</Box><Box>{tx("조치: {0}", [item.action])}</Box><Box>{tx("파라미터 해시: {0}", [item.params_hash])}</Box><Box>{tx("사유: {0}", [reason])}</Box><Alert type="warning">{action === "approve" ? t("승인은 실행기에서 이 조치를 수행할 수 있도록 승인 상태를 변경합니다. 실행 결과는 사후 리포트에서 확인하세요.") : t("거부는 이 실행 요청의 승인 상태를 거부로 기록합니다.")}</Alert></SpaceBetween>
    </Modal>
  </SpaceBetween></Container>;
}
