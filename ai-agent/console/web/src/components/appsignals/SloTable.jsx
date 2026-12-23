// SLO 목록: 목표, 달성률, 상태, 남은 오류 예산. 이름만 보여 주고 ARN 은 받지도 보여 주지도 않는다.
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import { SLO_EMPTY_TEXT, pctText, sectionEmptyText, serviceHref, sloGoalText, sloState, sloStatus } from "../../appsignals-model.js";
import { RequestError, SectionErrors } from "./ServiceTable.jsx";
import { t } from "../../i18n.js";
import { tx } from "../../i18n-jsx.js";

// 서비스 상세에도 같은 표를 쓴다 (embedded: 서비스 열 없이)
export function SloRows({ slos, embedded = false }) {
  const columns = [
    { id: "status", header: t("상태"), minWidth: 130, cell: (s) => {
      const st = sloStatus(s.status);
      return <StatusIndicator type={st.type}>{st.label}</StatusIndicator>;
    } },
    { id: "name", header: "SLO", minWidth: 240, cell: (s) => <Box variant="code">{s.name}</Box> },
    ...(embedded ? [] : [{ id: "service", header: t("서비스"), minWidth: 150,
      cell: (s) => (s.service ? <Link href={serviceHref(s.service)}>{s.service}</Link> : "-") }]),
    { id: "operation", header: t("오퍼레이션"), minWidth: 150, cell: (s) => s.operation || "-" },
    { id: "goal", header: t("기준"), minWidth: 170, cell: (s) => (
      <span>{sloGoalText(s)}<Box variant="span" color="text-body-secondary" fontSize="body-s"> {tx("· 목표 {0}{1}", [pctText(s.goal_pct), s.interval ? ` · ${s.interval}` : ""])}</Box></span>
    ) },
    { id: "attainment", header: t("달성률"), minWidth: 110, cell: (s) => pctText(s.attainment_pct) },
    { id: "budget", header: t("남은 오류 예산"), minWidth: 130, cell: (s) => pctText(s.budget_remaining_pct) },
  ];
  return <Table trackBy="name" items={slos || []} columnDefinitions={columns} variant={embedded ? "embedded" : "container"} wrapLines
    header={embedded ? undefined : <Header variant="h2" counter={`(${(slos || []).length})`}
      description={t("달성률·오류 예산이 수집 없음이면 아직 계산할 데이터가 없다는 뜻입니다 (0% 가 아님)")}>{t("서비스 수준 목표 (SLO)")}</Header>}
    empty={<Box textAlign="center">{sectionEmptyText(slos, SLO_EMPTY_TEXT, t("SLO 를"))}</Box>} />;
}

export default function SloTable({ data, error, loading = false, onRetry }) {
  const state = sloState(data, error);
  if (state.kind === "loading") return <Box textAlign="center" padding="xxl"><Spinner size="large" /> {t("SLO 를 불러오는 중")}</Box>;
  if (state.kind === "error") return <RequestError error={error} onRetry={onRetry} busy={loading} header={t("SLO 를 불러오지 못했습니다")} />;
  return (
    <SpaceBetween size="m">
      {error && <RequestError error={error} onRetry={onRetry} busy={loading} stale header={t("SLO 를 갱신하지 못했습니다")} />}
      <SectionErrors errors={data.errors} onRetry={onRetry} busy={loading} />
      {state.kind === "no_cluster" && <Alert type="info" header={state.title}>{t("클러스터가 설정되지 않아 AWS 를 조회하지 않았습니다.")}</Alert>}
      {state.kind === "none" && (
        <Alert type="info" header={state.title} action={onRetry ? <Button onClick={onRetry} disabled={loading}>{t("다시 확인")}</Button> : undefined}>
          {t("서비스의 오퍼레이션이 지표를 보고하기 시작한 뒤 (보통 15분 이상) Application Signals SLO 를 만들면 여기에 나타납니다.")}
        </Alert>
      )}
      {state.kind === "ok" && <SloRows slos={data.slos} />}
    </SpaceBetween>
  );
}
