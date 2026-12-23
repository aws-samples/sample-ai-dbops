// 원인 → 관찰 → 판단에 필요한 추가 확인. 내부 후보/반대 증거는 검토 탭.
import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { fmtTime } from "../format.js";
import FindingChain, { GapCards } from "./FindingChain.jsx";
import { isPerformanceInsightsDisabled } from "../investigation-guidance.js";
import { investigationTime, investigationGaps, displayFindings } from "../investigation-model.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

function Numbered({ n, title, children }) {
  return (
    <div className="num-card">
      <div className="num-badge">{n}</div>
      <div className="num-body">
        <Box variant="h4">{title}</Box>
        {children}
      </div>
    </div>
  );
}

export default function RootCause({ data }) {
  const inv = data.inv;
  if (!inv?.verdict) {
    return <Box textAlign="center" padding="xxl" color="text-body-secondary">{t("조사가 끝나면 근본 원인이 여기에 정리됩니다.")}</Box>;
  }
  const all = displayFindings(data);
  const root = all.find((h) => h.id === inv.root_cause?.hypothesis_id);
  const contributing = all.filter((h) => h.role === "contributing" && h.status === "supported");
  const meta = data.meta || {};
  const progress = data.progress || [];
  const base = meta.started_at;
  // INV.updated_at 은 승인 만료 등 이후 갱신에도 바뀌므로, 조사 종료는 hook 의 USAGE#investigate 시각을 쓴다
  const doneAt = investigationTime(data);

  return (
    <SpaceBetween size="l">
      <Container header={<Header variant="h2" description={t("조사 완료 {0}", [fmtTime(doneAt)])}>{t("조사 요약")}</Header>}>
        <SpaceBetween size="l">
          <div>
            <Box variant="h3" padding={{ bottom: "s" }}>{t("영향")}</Box>
            <Numbered n={1} title={(meta.signal || {}).symptom || t("증상")}>
              <Box>{inv.symptom_summary}</Box>
            </Numbered>
          </div>
          <div>
            <Box variant="h3" padding={{ bottom: "s" }}>{t("근본 원인")}</Box>
            {root ? (
              <FindingChain finding={root} isRoot progress={progress} base={base} />
            ) : (
              <Box color="text-body-secondary">{inv.verdict === "healthy" ? t("조사 범위에서 이상을 찾지 못했습니다.") : t("근거가 부족해 근본 원인을 판정하지 못했습니다.")}</Box>
            )}
          </div>
          {contributing.length > 0 && (
            <details>
              <summary>{tx("함께 영향을 준 요인 {0}개", [contributing.length])}</summary>
              <SpaceBetween size="s">
                {contributing.map((h) => <FindingChain key={h.id} finding={h} progress={progress} base={base} />)}
              </SpaceBetween>
            </details>
          )}
        </SpaceBetween>
      </Container>

      <GapCards gaps={investigationGaps(data)} piDisabled={isPerformanceInsightsDisabled(data.context)} />
      <p className="muted">{t("검토한 대안 설명과 내부 검증 기록은 ‘검토’ 탭에 있습니다.")}</p>
    </SpaceBetween>
  );
}
