// 조사 도구 호출을 영역별(DB 카탈로그, AMP 지표, CloudWatch·PI, 로그 …)로 묶은 카드.
// 접힌 상태: 영역 이름, 호출 수, 소요 시간, 첫 입력 요약 / 펼치면: 호출마다 입력과 결과 미리보기
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Box from "@cloudscape-design/components/box";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Icon from "@cloudscape-design/components/icon";
import { useState } from "react";
import { dur, rel } from "../format.js";
import { appToolFailed, isAppSignalsTool, stripToolPrefix } from "../investigation-model.js";
import ToolResult from "./ToolResult.jsx";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

export const DOMAINS = [
  { id: "catalog", title: t("DB 카탈로그 직접 조회"), match: /^(get_pg_|get_mysql_|explain_|get_sqlserver_(?!cloudwatch|db_load|error))/ },
  { id: "amp", title: t("AMP 지표 (exporter)"), match: /prometheus/ },
  { id: "cloudwatch", title: "CloudWatch · Performance Insights", match: /(cloudwatch|insight|os_metrics|top_sql|wait_events|db_load|baseline)/ },
  { id: "logs", title: t("DB 로그"), match: /(log)/ },
  { id: "cache", title: "ElastiCache · DynamoDB", match: /(elasticache|dynamodb)/ },
  // 맨 뒤에 둔다: DB 진단 도구의 분류 순서는 그대로다. 접두사 없이 인용된 이름은 정해진 12개 이름으로만 맞춘다
  { id: "appsignals", title: "Application Signals", match: /^(find_traces|get_xray_trace|query_service_metrics|get_endpoint_performance|list_change_events|list_monitored_services|get_group_dependencies|list_slos|get_slo|audit_services|audit_service_operations|audit_slos)$/ },
];
const APPSIGNALS_DOMAIN = DOMAINS[DOMAINS.length - 1];

export function domainOf(tool) {
  // appsignals___ 접두사가 있으면 이름과 무관하게 Application Signals 영역
  if (isAppSignalsTool(tool)) return APPSIGNALS_DOMAIN;
  const name = stripToolPrefix(tool);
  return (DOMAINS.find((d) => d.match.test(name)) || { id: "other", title: t("기타 도구") });
}

function callLine(p) {
  const input = p.input && p.input !== "null" ? p.input : "";
  return input.length > 140 ? `${input.slice(0, 140)}…` : input;
}

export default function ToolGroupCard({ domain, calls, base }) {
  const first = calls[0];
  const last = calls[calls.length - 1];
  const running = calls.some((c) => c.status === "running");
  const errors = calls.filter((c) => c.status === "error" || c.result_has_error || appToolFailed(c)).length;
  const denied = calls.filter((c) => c.status === "denied").length;
  const span = dur(first.started_at || first.at, last.ended_at || last.at);
  const summary = calls.map((c) => stripToolPrefix(c.tool)).filter((v, i, a) => a.indexOf(v) === i).join(", ");

  return (
    <div className="tool-card">
      <ExpandableSection
        variant="container"
        headerText={<SpaceBetween direction="horizontal" size="xs" alignItems="center"><Icon name="gen-ai" /><span>{domain.title}</span></SpaceBetween>}
        headerInfo={
          <SpaceBetween direction="horizontal" size="xs">
            {running ? <StatusIndicator type="in-progress">{t("진행 중")}</StatusIndicator>
              : <StatusIndicator type={errors ? "warning" : "success"}>{calls.length} tool calls{span ? ` · ${span}` : ""}</StatusIndicator>}
            {errors > 0 && <Box color="text-status-warning" fontSize="body-s">{tx("오류 {0}", [errors])}</Box>}
            {denied > 0 && <Box color="text-status-warning" fontSize="body-s">{tx("예산 초과 {0}", [denied])}</Box>}
          </SpaceBetween>
        }
        headerDescription={summary}
      >
        <ToolCallList calls={calls} base={base} />
      </ExpandableSection>
    </div>
  );
}

// 결과는 펼칠 때만 불러온다 (호출마다 원본을 S3 에서 읽으므로)
function ResultSection({ call, open }) {
  const [expanded, setExpanded] = useState(open);
  return (
    <ExpandableSection headerText={t("결과 보기")} variant="footer" expanded={expanded}
      onChange={({ detail }) => setExpanded(detail.expanded)}>
      {expanded && <ToolResult call={call} />}
    </ExpandableSection>
  );
}

// 도구 호출 목록 (영역 카드·가설 검증 카드·근거 원본 공통). openPreview: 결과를 펼친 채로 보여 줌
export function ToolCallList({ calls, base, openPreview = false }) {
  return (
    <SpaceBetween size="s">
      {calls.map((c) => (
        <div key={c.sk} className="tool-call">
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Box variant="code">{stripToolPrefix(c.tool)}</Box>
            <Box fontSize="body-s" color="text-body-secondary">{rel(c.started_at || c.at, base)}{c.ended_at ? ` · ${dur(c.started_at, c.ended_at)}` : ""}</Box>
            {c.status === "running" && <StatusIndicator type="in-progress">{t("실행 중")}</StatusIndicator>}
            {c.status === "denied" && <StatusIndicator type="warning">{t("예산 초과로 건너뜀")}</StatusIndicator>}
            {(c.status === "error" || c.result_has_error || appToolFailed(c)) && <StatusIndicator type="warning">{t("도구 오류")}</StatusIndicator>}
          </SpaceBetween>
          {callLine(c) && <details className="source-details"><summary>{t("조회 조건")}</summary><div className="tool-input">{callLine(c)}</div></details>}
          {(c.result_preview || c.result_ref) && <ResultSection call={c} open={openPreview} />}
          {c.error && <Box color="text-status-error" fontSize="body-s">{c.error}</Box>}
        </div>
      ))}
    </SpaceBetween>
  );
}
