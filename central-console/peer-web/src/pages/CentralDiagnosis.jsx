import { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Textarea from "@cloudscape-design/components/textarea";
import { api } from "../api.js";
import { t } from "../i18n.js";

export default function CentralDiagnosis({ data, session, onUpdated, loading = false, unavailable = false }) {
  const [scope, setScope] = useState("target");
  const [target, setTarget] = useState(null);
  const [engine, setEngine] = useState({ value: "all", label: t("전체 연결 엔진") });
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState(null);
  const targets = (data.targets || []).map(row => ({ value: row.id, label: row.id, description: row.engine }));
  const engines = [{ value: "all", label: t("전체 연결 엔진") }, ...[...new Set((data.targets || []).map(row => row.engine))].map(value => ({ value, label: value }))];
  const allowed = data.configured && ["editor", "approver", "admin"].includes(session.user.role);
  async function run() {
    if (!allowed || !question.trim() || (scope === "target" && !target)) return;
    setBusy(true); setError(""); setResult(null);
    try {
      const body = scope === "target" ? { target_id: target.value, question } : { scope: "fleet", engine: engine.value, question };
      const response = await api("/api/diagnoses", { method: "POST", body: JSON.stringify(body) });
      setResult(response.diagnosis);
      // The read-only analysis is stored by the existing service and remains
      // available in the history below even after leaving this page.
      onUpdated();
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }
  return <Container header={<Header variant="h2" description={t("중앙 작업공간에 연결한 수집 지표를 읽고 분석합니다. DB 조치를 실행하지 않습니다.")}>{t("중앙 수집 지표 진단")}</Header>}><SpaceBetween size="m">
    {!data.configured && <Alert type={unavailable ? "warning" : "info"}>{loading ? t("중앙 진단 연결과 등록 대상을 확인하는 중입니다.") : unavailable ? t("중앙 진단 연결 정보를 조회하지 못했습니다. 아래 조회 오류를 확인하세요.") : t("중앙 진단 연결이 구성되지 않았습니다. 별도 AI 조사 메뉴의 인시던트 연결 상태와 구분됩니다.")}</Alert>}
    <ColumnLayout columns={2}>
      <FormField label={t("진단 범위")}><Select disabled={!allowed || busy} selectedOption={{ value: scope, label: scope === "target" ? t("개별 대상") : t("연결 대상 전체") }} options={[{ value: "target", label: t("개별 대상") }, { value: "fleet", label: t("연결 대상 전체") }]} onChange={({ detail }) => setScope(detail.selectedOption.value)} /></FormField>
      {scope === "target" ? <FormField label={t("등록된 진단 대상")}><Select disabled={!allowed || busy} selectedOption={target} options={targets} placeholder={t("대상 선택")} onChange={({ detail }) => setTarget(detail.selectedOption)} /></FormField> :
        <FormField label={t("DB 엔진")}><Select disabled={!allowed || busy} selectedOption={engine} options={engines} onChange={({ detail }) => setEngine(detail.selectedOption)} /></FormField>}
    </ColumnLayout>
    <FormField label={t("확인할 내용")} constraintText={t("1~2000자. 현재 연결한 대상의 수집 지표만 조회합니다.")}><Textarea disabled={!allowed || busy} value={question} onChange={({ detail }) => setQuestion(detail.value)} rows={3} /></FormField>
    <Button variant="primary" loading={busy} disabled={!allowed || question.trim().length < 1 || question.length > 2000 || (scope === "target" && !target)} onClick={run}>{t("읽기 전용 진단 실행")}</Button>
    {error && <Alert type="error">{error}</Alert>}
    {result && <><Box>{t("수집 데이터와 분석 결과를 확인하세요. 데이터가 없으면 정상으로 판단하지 않습니다.")}</Box><ExpandableSection headerText={t("저장된 진단 결과")} defaultExpanded><pre className="settings-diff">{JSON.stringify(result, null, 2)}</pre></ExpandableSection></>}
  </SpaceBetween></Container>;
}
