// 근본 원인 탭: 영향 → 근본 원인(근거 관찰 펼치기) → 기여 요인 → 기각한 가설 → 수집 공백
import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Badge from "@cloudscape-design/components/badge";
import { fmtTime } from "../format.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

function flatten(hyps, out = []) {
  for (const h of hyps || []) { out.push(h); flatten(h.children, out); }
  return out;
}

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

function Evidence({ h }) {
  const items = [...(h.evidence_for || []).map((e) => ({ kind: t("지지"), text: e.observation, tool: e.tool })),
    ...(h.evidence_against_checked || []).map((e) => ({ kind: t("반증 확인"), text: `${e.check} → ${e.result}`, tool: e.tool }))];
  if (!items.length) return null;
  return (
    <ExpandableSection headerText={t("관찰 {0}건 보기", [items.length])} variant="footer">
      <SpaceBetween size="xs">
        {items.map((e, i) => (
          <div key={i} className="ev-line">
            <Badge color={e.kind === t("지지") ? "green" : "grey"}>{e.kind}</Badge> {e.tool && <Box variant="code">{e.tool}</Box>} {e.text}
          </div>
        ))}
      </SpaceBetween>
    </ExpandableSection>
  );
}

export default function RootCause({ data }) {
  const inv = data.inv;
  if (!inv?.verdict) {
    return <Box textAlign="center" padding="xxl" color="text-body-secondary">{t("조사가 끝나면 근본 원인이 여기에 정리됩니다.")}</Box>;
  }
  const all = flatten(inv.hypotheses);
  const root = all.find((h) => h.id === inv.root_cause?.hypothesis_id);
  const contributing = all.filter((h) => h.role === "contributing" && h.status === "supported");
  const symptoms = all.filter((h) => h.role === "symptom");
  const rejected = all.filter((h) => h.status === "refuted");
  const open = all.filter((h) => h.status === "inconclusive");
  const meta = data.meta || {};
  // INV.updated_at 은 승인 만료 등 이후 갱신에도 바뀌므로, 조사 종료는 hook 의 USAGE#investigate 시각을 쓴다
  const doneAt = (data.usage_by_phase || []).filter((u) => u.phase === "investigate").map((u) => (u.sk || "").split("#")[2]).sort().pop() || inv.updated_at;

  return (
    <SpaceBetween size="l">
      <Container header={<Header variant="h2" description={t("조사 완료 {0}", [fmtTime(doneAt)])}>{t("조사 요약")}</Header>}>
        <SpaceBetween size="l">
          <div>
            <Box variant="h3" padding={{ bottom: "s" }}>{t("영향")}</Box>
            <Numbered n={1} title={(meta.signal || {}).symptom || t("증상")}>
              <Box>{inv.symptom_summary}</Box>
              {inv.user_answer && <Box padding={{ top: "xs" }}><b>{t("질문에 대한 답")}</b> · {inv.user_answer}</Box>}
            </Numbered>
          </div>
          <div>
            <Box variant="h3" padding={{ bottom: "s" }}>{t("근본 원인")}</Box>
            {root ? (
              <Numbered n={1} title={root.statement}>
                <SpaceBetween size="xs">
                  <SpaceBetween direction="horizontal" size="xs">
                    <StatusIndicator type="success">{tx("확신도 {0}", [inv.root_cause?.confidence])}</StatusIndicator>
                    {root.case_id && <Badge>{root.case_id}</Badge>}
                    <Box fontSize="body-s" color="text-body-secondary">{inv.root_cause?.basis}</Box>
                  </SpaceBetween>
                  {root.reason && <Box>{root.reason}</Box>}
                  <Evidence h={root} />
                </SpaceBetween>
              </Numbered>
            ) : (
              <Box color="text-body-secondary">{inv.verdict === "healthy" ? t("이상이 없어 근본 원인이 없습니다.") : t("근거가 부족해 근본 원인을 판정하지 못했습니다.")}</Box>
            )}
          </div>
          {contributing.length > 0 && (
            <div>
              <Box variant="h3" padding={{ bottom: "s" }}>{t("기여 요인")}</Box>
              <SpaceBetween size="s">
                {contributing.map((h, i) => (
                  <Numbered key={h.id} n={i + 1} title={h.statement}>
                    {h.reason && <Box>{h.reason}</Box>}
                    <Evidence h={h} />
                  </Numbered>
                ))}
              </SpaceBetween>
            </div>
          )}
        </SpaceBetween>
      </Container>

      {symptoms.length > 0 && (
        <Container header={<Header variant="h2" description={t("실제로 일어났지만 근본 원인보다 늦게 시작해 결과로 판정한 현상")}>{t("증상으로 판정")}</Header>}>
          <SpaceBetween size="s">
            {symptoms.map((h) => (
              <div key={h.id} className="ev-line"><Badge>{t("증상")}</Badge> <b>{h.id}</b> {h.statement}
                {h.reason && <Box fontSize="body-s" color="text-body-secondary">{h.reason}</Box>}</div>
            ))}
          </SpaceBetween>
        </Container>
      )}

      {(rejected.length > 0 || open.length > 0) && (
        <Container header={<Header variant="h2" description={t("반증 조회로 배제했거나 증거가 부족한 가설")}>{t("검토한 다른 가설")}</Header>}>
          <SpaceBetween size="s">
            {[...rejected, ...open].map((h) => (
              <div key={h.id} className="ev-line">
                <StatusIndicator type={h.status === "refuted" ? "error" : "warning"}>{h.status === "refuted" ? t("반증됨") : t("판정 보류")}</StatusIndicator>
                {" "}<b>{h.id}</b> {h.statement}
                {h.reason && <Box fontSize="body-s" color="text-body-secondary">{h.reason}</Box>}
              </div>
            ))}
          </SpaceBetween>
        </Container>
      )}

      {(inv.investigation_gaps || []).length > 0 && (
        <Container header={<Header variant="h2">{t("수집 공백")}</Header>}>
          <SpaceBetween size="xs">
            {inv.investigation_gaps.map((g, i) => <div key={i} className="ev-line"><StatusIndicator type="warning">{g.area}</StatusIndicator> {g.reason}</div>)}
          </SpaceBetween>
        </Container>
      )}
    </SpaceBetween>
  );
}
