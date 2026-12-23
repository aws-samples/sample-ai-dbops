// 조사 도구 호출을 영역별(DB 카탈로그, AMP 지표, CloudWatch·PI, 로그 …)로 묶은 카드.
// 접힌 상태: 영역 이름, 호출 수, 소요 시간, 첫 입력 요약 / 펼치면: 호출마다 입력과 결과 미리보기
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Box from "@cloudscape-design/components/box";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Icon from "@cloudscape-design/components/icon";
import { dur, rel } from "../format.js";
import { t } from "../i18n.js";
import { tx } from "../i18n-jsx.js";

export const DOMAINS = [
  { id: "catalog", title: t("DB 카탈로그 직접 조회"), match: /^(get_pg_|get_mysql_|explain_|get_sqlserver_(?!cloudwatch|db_load|error))/ },
  { id: "amp", title: t("AMP 지표 (exporter)"), match: /prometheus/ },
  { id: "cloudwatch", title: "CloudWatch · Performance Insights", match: /(cloudwatch|insight|os_metrics|top_sql|wait_events|db_load|baseline)/ },
  { id: "logs", title: t("DB 로그"), match: /(log)/ },
  { id: "cache", title: "ElastiCache · DynamoDB", match: /(elasticache|dynamodb)/ },
];

export function domainOf(tool) {
  const name = (tool || "").replace(/^diag___/, "");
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
  const errors = calls.filter((c) => c.status === "error" || c.result_has_error).length;
  const denied = calls.filter((c) => c.status === "denied").length;
  const span = dur(first.started_at || first.at, last.ended_at || last.at);
  const summary = calls.map((c) => (c.tool || "").replace(/^diag___/, "")).filter((v, i, a) => a.indexOf(v) === i).join(", ");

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

// 도구 호출 목록 (영역 카드·가설 검증 카드 공통)
export function ToolCallList({ calls, base }) {
  return (
    <SpaceBetween size="s">
      {calls.map((c) => (
        <div key={c.sk} className="tool-call">
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Box variant="code">{(c.tool || "").replace(/^diag___/, "")}</Box>
            <Box fontSize="body-s" color="text-body-secondary">{rel(c.started_at || c.at, base)}{c.ended_at ? ` · ${dur(c.started_at, c.ended_at)}` : ""}</Box>
            {c.status === "running" && <StatusIndicator type="in-progress">{t("실행 중")}</StatusIndicator>}
            {c.status === "denied" && <StatusIndicator type="warning">{t("예산 초과로 건너뜀")}</StatusIndicator>}
            {(c.status === "error" || c.result_has_error) && <StatusIndicator type="warning">{t("도구 오류")}</StatusIndicator>}
            {c.result_chars ? <Box fontSize="body-s" color="text-body-secondary">{tx("결과 {0}자", [c.result_chars.toLocaleString()])}</Box> : null}
          </SpaceBetween>
          {callLine(c) && <div className="tool-input">{callLine(c)}</div>}
          {c.result_preview && (
            <ExpandableSection headerText={t("결과 미리보기")} variant="footer">
              <pre className="md-pre">{c.result_preview}</pre>
            </ExpandableSection>
          )}
          {c.error && <Box color="text-status-error" fontSize="body-s">{c.error}</Box>}
        </div>
      ))}
    </SpaceBetween>
  );
}
