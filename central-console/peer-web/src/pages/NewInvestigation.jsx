// 새 조사: 자연어 질문 → 대상 추정(키워드) → 사람이 확인 → 조사 시작
import { useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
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
  [t("가설 생성"), t("서로 다른 관점의 경쟁 가설 2~5개와 반증 계획")],
  [t("병렬 검증 · 판정"), t("가설마다 별도 세션이 지지·반증 조회, 반증 없으면 워크플로가 강등")],
  [t("조치 계획 · 사람 승인"), t("승인한 단계만 실행하고 다시 점검")],
];

export default function NewInvestigation({ notify, onStarted }) {
  const [text, setText] = useState("");
  const [triage, setTriage] = useState(null);
  const [target, setTarget] = useState(null);
  const [busy, setBusy] = useState(false);
  const [targets, setTargets] = useState([]);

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
      const r = await api("/api/incidents", { method: "POST", body: JSON.stringify({ target_id: target.value, symptom: text, language: getLang() }) });
      if (r.outcome === "REJECTED") throw new Error(r.message || r.error || t("조사를 시작하지 못했습니다"));
      onStarted?.();
      if (r.outcome === "MERGED") notify("info", t("같은 대상에 진행 중인 조사가 있어 질문을 그 조사에 합쳤습니다"));
      if (r.incident_id) location.hash = `#/incident/${r.incident_id}`;
      else notify("info", t("조사를 시작했습니다. 잠시 후 왼쪽 히스토리에 나타납니다"));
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
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="primary" iconName="search" loading={busy} disabled={!target} onClick={start}>{t("조사 시작")}</Button>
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
