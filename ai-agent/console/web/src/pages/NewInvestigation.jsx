// 새 조사: 자연어 질문 → 대상 추정(키워드) → 사람이 확인 → 조사 시작
import { useEffect, useState } from "react";
import { investigationStartResult } from "../start-result.js";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import PromptInput from "@cloudscape-design/components/prompt-input";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import SupportPromptGroup from "@cloudscape-design/chat-components/support-prompt-group";
import { api } from "../api.js";
import { ENGINE_LABEL, shortTarget } from "../format.js";
import { t, getLang } from "../i18n.js";

const EXAMPLES = [
  { id: "pg", text: t("PostgreSQL 클러스터가 배치 이후 쿼리 응답이 느려졌어. 원인을 찾아줘") },
  { id: "my", text: t("MySQL CPU 사용률이 갑자기 올라갔는데 어떤 쿼리 때문인지 알려줘") },
  { id: "ss", text: t("SQL Server 에 블로킹이 걸려 있는지 확인해줘") },
  { id: "vk", text: t("Valkey 캐시 메모리가 부족해서 eviction 이 나는지 봐줘") },
];

const FLOW = [
  [t("Health Check · 컨텍스트"), t("엔진별 점검과 토폴로지·최근 변경·과거 조사 (LLM 없음)")],
  [t("원인 후보 비교"), t("서로 다른 원인 설명을 비교하고 확인할 근거를 정합니다")],
  [t("관찰 수집 · 판정"), t("실제 조회로 원인 설명을 확인하고, 근거가 부족하면 판단을 보류합니다")],
  [t("조치 계획 · 사람 승인"), t("승인한 단계만 실행하고 다시 점검")],
];

export default function NewInvestigation({ notify, onStarted }) {
  const [text, setText] = useState("");
  const [triage, setTriage] = useState(null);
  const [target, setTarget] = useState(null);
  const [busy, setBusy] = useState(false);
  const [targets, setTargets] = useState([]);
  // 증상이 보인 시각 (선택, UTC ISO). 비우면 접수 시각 → 조사 시간창 기준 (workflow/src/window.py)
  const [when, setWhen] = useState("");
  const whenInvalid = when.trim() !== "" && Number.isNaN(Date.parse(when.trim()));

  useEffect(() => { api("/api/fleet").then(setTargets).catch(() => {}); }, []);

  const options = (triage?.candidates || targets).map((t) => ({
    value: t.target_id, label: shortTarget(t.target_id), description: ENGINE_LABEL[t.engine] || t.engine,
  }));

  const analyze = async (value) => {
    const q = (value ?? text).trim();
    if (!q) return;
    setText(q);
    try {
      const r = await api("/api/triage", { method: "POST", body: JSON.stringify({ text: q }) });
      setTriage(r);
      setTarget(r.target_id ? options.find((o) => o.value === r.target_id)
        || { value: r.target_id, label: shortTarget(r.target_id), description: ENGINE_LABEL[r.engine] } : null);
    } catch (e) { notify("error", e.message); }
  };

  const start = async () => {
    if (!target) return;
    setBusy(true);
    try {
      const r = await api("/api/incidents", { method: "POST", body: JSON.stringify({ target_id: target.value, symptom: text, language: getLang(),
        ...(when.trim() ? { incident_time: new Date(when.trim()).toISOString() } : {}) }) });
      const result = investigationStartResult(r);
      onStarted?.();
      notify(result.type, result.message);
      location.hash = result.href;
    } catch (e) {
      notify("error", e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <ContentLayout header={<Header variant="h1" description={t("증상이나 궁금한 점을 자연어로 적으면 대상 DB 를 추정하고, 확인 후 조사를 시작합니다.")}>{t("무엇을 조사할까요?")}</Header>}>
      <SpaceBetween size="l">
        <Container>
          <SpaceBetween size="m">
            <PromptInput
              value={text}
              onChange={({ detail }) => { setText(detail.value); setTriage(null); }}
              onAction={() => analyze()}
              actionButtonAriaLabel={t("대상 확인")}
              actionButtonIconName="send"
              placeholder={t("예: PostgreSQL 클러스터가 배치 이후 쿼리 응답이 느려졌어. 원인을 찾아줘")}
              minRows={3}
              maxRows={8}
              ariaLabel={t("조사 질문")}
            />
            {!triage && (
              <SupportPromptGroup ariaLabel={t("예시 질문")} alignment="horizontal" items={EXAMPLES}
                onItemClick={({ detail }) => analyze(EXAMPLES.find((e) => e.id === detail.id).text)} />
            )}
          </SpaceBetween>
        </Container>

        {triage && (
          <Container header={<Header variant="h2" description={t("에이전트는 이 대상만 조회합니다. 맞지 않으면 바꾸세요.")}>{t("조사 대상 확인")}</Header>}>
            <SpaceBetween size="m">
              <Box variant="p"><Box variant="span" color="text-body-secondary">{t("질문")} </Box>{text}</Box>
              <FormField label={t("대상 DB")} description={triage.reason}>
                <Select selectedOption={target} onChange={({ detail }) => setTarget(detail.selectedOption)}
                  options={options} placeholder={t("대상을 고르세요")} />
              </FormField>
              <FormField label={t("증상이 보인 시각 (선택)")} errorText={whenInvalid ? t("시각 형식이 잘못됐습니다") : ""}
                description={t("이미 끝난 장애나 지난 배치를 조사할 때 넣으세요. 이 시각 30분 전부터 지금까지를 조사합니다.")}
                constraintText={t("UTC ISO 8601, 예: 2026-11-09T12:00:00Z. 비우면 지금")}>
                <Input value={when} onChange={({ detail }) => setWhen(detail.value)} placeholder="2026-11-09T12:00:00Z" />
              </FormField>
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="primary" iconName="search" loading={busy} disabled={!target || whenInvalid} onClick={start}>{t("조사 시작")}</Button>
                <Button variant="link" onClick={() => setTriage(null)}>{t("질문 고치기")}</Button>
              </SpaceBetween>
            </SpaceBetween>
          </Container>
        )}

        <Container header={<Header variant="h2">{t("진행 방식")}</Header>}>
          <ColumnLayout columns={4} variant="text-grid">
            {FLOW.map(([title, desc], i) => (
              <div key={title}>
                <Box variant="awsui-key-label">{i + 1}. {title}</Box>
                <Box color="text-body-secondary">{desc}</Box>
              </div>
            ))}
          </ColumnLayout>
        </Container>
        <Alert type="info" header={t("안전장치")}>
          {t("에이전트는 읽기 전용 진단 도구만 씁니다. DB 를 바꾸는 조치는 조치 계획 탭에서 사람이 승인한 단계만, 고정 템플릿으로 실행됩니다.")}{" "}<StatusIndicator type="success">{t("무승인 실행 경로 없음")}</StatusIndicator>
        </Alert>
      </SpaceBetween>
    </ContentLayout>
  );
}
