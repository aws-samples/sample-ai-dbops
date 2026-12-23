// 트레이스 목록: 서비스·기간·필터(전체/5xx/4xx/느림)로 저장된(샘플링된) 트레이스를 찾는다. 행을 누르면 워터폴로 간다.
// 필터 식은 서버가 만든다. 화면은 정해진 값(서비스 이름, 분, 필터 이름)만 보낸다.
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import { fmtTime } from "../../format.js";
import {
  OVERVIEW_MINUTES, TRACE_FILTERS, msText, serviceHref, traceHref, traceListState, traceRequestText, traceRowStatus,
} from "../../appsignals-model.js";
import { RequestError } from "./ServiceTable.jsx";
import { t } from "../../i18n.js";

function RootCause({ rc }) {
  if (!rc) return <Box color="text-body-secondary">-</Box>;
  return (
    <SpaceBetween size="xxxs">
      <span>
        {rc.kind === "fault" ? t("5xx 원인 구간") : rc.kind === "error" ? t("4xx 원인 구간") : rc.kind === "slow" ? t("느린 구간") : rc.kind || t("원인 구간")}
        {!!rc.service && <> · <Link href={serviceHref(rc.service)}>{rc.service}</Link></>}
      </span>
      {!!rc.path && <Box fontSize="body-s" color="text-body-secondary">{rc.path}</Box>}
      {!!rc.exception && <Box variant="code" fontSize="body-s">{rc.exception}</Box>}
    </SpaceBetween>
  );
}

export default function TraceList({ services = [], service = "", filter = "all", minutes = 30, onChange, data, error, loading = false, onRetry }) {
  const state = traceListState(data, error);
  const serviceOptions = services.map((s) => ({ value: s, label: s }));
  const minuteOptions = OVERVIEW_MINUTES.map((m) => ({ value: String(m), label: t("최근 {0}분", [m]) }));
  const change = (patch) => onChange?.({ service, filter, minutes, ...patch });
  const rows = data?.traces || [];

  return (
    <SpaceBetween size="m">
      {error && <RequestError error={error} onRetry={onRetry} busy={loading} stale={!!data}
        header={data ? t("트레이스 목록을 갱신하지 못했습니다") : t("트레이스 목록을 불러오지 못했습니다")} />}
      <Table
        trackBy="trace_id" items={rows} variant="container" wrapLines
        loading={!!service && state.kind === "loading"} loadingText={t("트레이스를 찾는 중")}
        header={
          <Header variant="h2" counter={data ? `(${rows.length})` : ""}
            description={data ? t("{0} · 최대 50건, 5xx → 4xx → 긴 순서", [state.summary]) : t("서비스를 고르면 저장된 트레이스를 찾습니다")}
            actions={onRetry && <Button iconName="refresh" ariaLabel={t("트레이스 목록 새로고침")} loading={loading} disabled={!service} onClick={onRetry} />}>
            {t("트레이스")}
          </Header>
        }
        filter={
          <div className="as-trace-filters">
            <Select ariaLabel={t("서비스")} placeholder={t("서비스 선택")} options={serviceOptions} empty={t("보고된 서비스가 없습니다")}
              selectedOption={serviceOptions.find((o) => o.value === service) || null}
              onChange={({ detail }) => change({ service: detail.selectedOption.value })} />
            <Select ariaLabel={t("조회 기간")} options={minuteOptions}
              selectedOption={minuteOptions.find((o) => o.value === String(minutes)) || minuteOptions[1]}
              onChange={({ detail }) => change({ minutes: Number(detail.selectedOption.value) })} />
            <SegmentedControl label={t("트레이스 필터")} selectedId={filter}
              options={TRACE_FILTERS.map((f) => ({ id: f.id, text: f.label }))}
              onChange={({ detail }) => change({ filter: detail.selectedId })} />
          </div>
        }
        columnDefinitions={[
          { id: "status", header: t("결과"), width: 130, cell: (t) => {
            const st = traceRowStatus(t);
            return <StatusIndicator type={st.type}>{st.label}</StatusIndicator>;
          } },
          { id: "trace", header: t("트레이스"), minWidth: 250, cell: (t) => (
            <SpaceBetween size="xxxs">
              <Link href={traceHref(t.trace_id)}><span className="as-trace-id">{t.trace_id}</span></Link>
              <Box fontSize="body-s" color="text-body-secondary">{fmtTime(t.start_time)}</Box>
            </SpaceBetween>
          ) },
          { id: "http", header: t("요청"), minWidth: 170, cell: (t) => {
            const request = traceRequestText(t.http);
            if (!request && t.http?.status == null) return "-";
            return <span>{!!request && <Box variant="code">{request}</Box>}{t.http?.status != null && <> → <b>{t.http.status}</b></>}</span>;
          } },
          { id: "duration", header: t("소요 시간"), width: 120, cell: (t) => msText(t.duration_ms) },
          { id: "root", header: t("원인으로 보이는 구간"), minWidth: 280, cell: (t) => <RootCause rc={t.root_cause} /> },
        ]}
        empty={
          <Box textAlign="center" padding="l">
            <SpaceBetween size="xs">
              <b>{!service ? t("서비스를 선택하세요") : state.kind === "error" ? t("트레이스 목록을 불러올 수 없습니다") : state.title}</b>
              {!!service && state.kind === "empty" && (
                <Box color="text-body-secondary">
                  {t("이 기간·필터에 맞는 트레이스가 저장되지 않았습니다. 트레이스는 일부만 샘플링되어 저장되므로, 요청이 있었더라도 비어 있을 수 있습니다.")}
                </Box>
              )}
            </SpaceBetween>
          </Box>
        }
      />
      {data && state.notes.length > 0 && (
        <Alert type="info">{state.notes.map((n) => <div key={n}>{n}</div>)}</Alert>
      )}
    </SpaceBetween>
  );
}
