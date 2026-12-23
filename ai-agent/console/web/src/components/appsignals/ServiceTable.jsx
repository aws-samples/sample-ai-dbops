// 서비스 목록: Application Signals 가 보고한 서비스와 골든 시그널(요청 수, p99, 5xx, 4xx), SLO, 추이.
// 수집하지 않은 값은 "수집 없음"으로 적고 0 으로 바꾸지 않는다. 빈 화면·부분 실패·오류 문구도 여기서 함께 쓴다.
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import Toggle from "@cloudscape-design/components/toggle";
import {
  OVERVIEW_MINUTES, errorView, expectedText, goldenCells, overviewState, sectionErrors, serviceHref, sloSummaryText, windowText,
} from "../../appsignals-model.js";
import { t } from "../../i18n.js";
import { tx } from "../../i18n-jsx.js";

const W = 150;
const H = 34;

// 표 한 칸에 들어가는 추이 (SVG, 인라인 스타일 없음). 점이 2개 미만이면 그리지 않는다.
export function MiniTrend({ points, label, bad = false }) {
  const pts = (points || []).filter((p) => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1]));
  if (pts.length < 2) return <span className="spark-empty">{t("수집 없음")}</span>;
  const xs = pts.map((p) => p[0]);
  const ys = pts.map((p) => p[1]);
  const x0 = Math.min(...xs);
  const x1 = Math.max(...xs);
  const lo = Math.min(...ys);
  const span = Math.max(...ys) - lo || 1;
  const sx = (x) => ((x - x0) / (x1 - x0 || 1)) * (W - 4) + 2;
  const sy = (y) => H - 3 - ((y - lo) / span) * (H - 6);
  const d = pts.map(([x, y], i) => `${i ? "L" : "M"}${sx(x).toFixed(1)},${sy(y).toFixed(1)}`).join(" ");
  const last = pts[pts.length - 1];
  return (
    <svg className="spark" viewBox={`0 0 ${W} ${H}`} width={W} height={H} role="img" aria-label={label}>
      <path d={d} className={bad ? "spark-line bad" : "spark-line"} />
      <circle cx={sx(last[0])} cy={sy(last[1])} r="2.5" className={bad ? "spark-dot bad" : "spark-dot"} />
    </svg>
  );
}

// 요청 실패. code=internal 이면 고정 문구만 보여 준다 (상세 없음). view: 이미 해석한 문구가 있으면 그것을 쓴다.
export function RequestError({ error, view: given, onRetry, header = t("불러오지 못했습니다"), stale = false, busy = false }) {
  const view = given?.text ? given : errorView(error);
  if (!view) return null;
  return (
    <Alert type="error" header={header}
      action={onRetry && view.retry !== false ? <Button onClick={onRetry} disabled={busy}>{t("다시 시도")}</Button> : undefined}>
      {view.text}{stale && t(" · 마지막으로 불러온 결과를 표시하고 있습니다. 현재 상태로 판단하지 마세요.")}
    </Alert>
  );
}

// 응답의 errors[]: 실패한 구간만 알리고 나머지는 그대로 보여 준다.
export function SectionErrors({ errors, onRetry, busy = false }) {
  const rows = sectionErrors(errors);
  if (!rows.length) return null;
  return (
    <Alert type="warning" header={t("일부 정보를 불러오지 못했습니다: {0}", [rows.map((r) => r.label).join(", ")])}
      action={onRetry ? <Button onClick={onRetry} disabled={busy}>{t("다시 시도")}</Button> : undefined}>
      <SpaceBetween size="xxs">
        {rows.map((r, i) => <div key={i} className="ev-line"><b>{r.label}</b> <Box variant="code">{r.detail || t("오류 내용 없음")}</Box></div>)}
        <Box color="text-body-secondary" fontSize="body-s">{t("실패한 구간의 값은 \"수집 없음\"으로 표시됩니다. 0 이나 정상이라는 뜻이 아닙니다.")}</Box>
      </SpaceBetween>
    </Alert>
  );
}

// 클러스터 미선택 · 보고된 서비스 없음: 무엇이 필요한지 함께 적는다.
export function Prerequisites({ state, onRetry, busy = false }) {
  return (
    <Alert type="info" header={state.title}
      action={onRetry && state.kind !== "no_cluster" ? <Button onClick={onRetry} disabled={busy}>{t("다시 확인")}</Button> : undefined}>
      <SpaceBetween size="xs">
        <Box>{state.kind === "no_cluster" ? t("Application Signals 화면에 필요한 것") : t("서비스가 보이려면 다음 세 가지가 필요합니다")}</Box>
        <ol className="md-list">{state.body.map((line) => <li key={line}>{line}</li>)}</ol>
        {state.kind === "no_services" && !!state.cluster && <Box color="text-body-secondary" fontSize="body-s">{tx("조회한 클러스터 {0}", [state.cluster])}</Box>}
        {state.kind === "no_cluster" && <Box color="text-body-secondary" fontSize="body-s">{t("클러스터가 설정되지 않아 AWS 를 조회하지 않았습니다.")}</Box>}
      </SpaceBetween>
    </Alert>
  );
}

export default function ServiceTable({ overview, error, loading = false, onRetry, minutes = 60, onMinutes, auto = false, onAuto }) {
  const state = overviewState(overview, error);
  if (state.kind === "loading") return <Box textAlign="center" padding="xxl"><Spinner size="large" /> {t("서비스 목록을 불러오는 중")}</Box>;
  if (state.kind === "error") return <RequestError error={error} view={state} onRetry={onRetry} busy={loading} header={t("서비스 목록을 불러오지 못했습니다")} />;
  if (state.kind === "no_cluster") return <Prerequisites state={state} />;

  const options = OVERVIEW_MINUTES.map((m) => ({ value: String(m), label: t("최근 {0}분", [m]) }));
  const rows = overview.services || [];
  // 5xx 비율의 정의는 서버의 안내문(notes)에 있으면 그것으로 충분하다. 없을 때만 표 설명에 적는다
  const defined = (overview.notes || []).some((note) => String(note).includes("5xx 비율"));
  const columns = [
    { id: "service", header: t("서비스"), minWidth: 190, cell: (s) => (
      <div className="investigation-target">
        <Link href={serviceHref(s.service)}>{s.service}</Link>{" "}
        {s.investigable && <Badge color="blue">{t("조사 가능")}</Badge>}
        <div className="muted">{s.environment}</div>
      </div>
    ) },
    { id: "requests", header: t("요청 수"), minWidth: 90, cell: (s) => goldenCells(s).requests },
    { id: "p99", header: t("p99 지연"), minWidth: 100, cell: (s) => goldenCells(s).p99 },
    { id: "fault", header: t("5xx (장애)"), minWidth: 125, cell: (s) => {
      const g = goldenCells(s);
      return <Box fontWeight={g.faulty ? "bold" : "normal"} color={g.faulty ? "text-status-error" : "inherit"}>
        {g.fault}<Box variant="span" color="text-body-secondary" fontSize="body-s"> · {g.faultRate}</Box>
      </Box>;
    } },
    { id: "error", header: t("4xx (오류)"), minWidth: 105, cell: (s) => goldenCells(s).error },
    { id: "slo", header: "SLO", minWidth: 100, cell: (s) => (
      <Box color={Number(s.slo?.breaching) > 0 ? "text-status-error" : "inherit"}>{sloSummaryText(s.slo)}</Box>
    ) },
    { id: "trend", header: t("p99 추이"), minWidth: 160, cell: (s) => (
      s.collected?.latency === false ? <span className="spark-empty">{t("수집 없음")}</span>
        : <MiniTrend points={s.series?.latency_p99_ms} label={t("{0} p99 지연 추이", [s.service])} bad={goldenCells(s).faulty} />
    ) },
  ];

  return (
    <SpaceBetween size="m">
      {error && <RequestError error={error} onRetry={onRetry} busy={loading} stale header={t("서비스 목록을 갱신하지 못했습니다")} />}
      <SectionErrors errors={overview.errors} onRetry={onRetry} busy={loading} />
      {state.kind === "no_services" && <Prerequisites state={state} onRetry={onRetry} busy={loading} />}
      {state.kind === "ok" && (
        <Table
          trackBy="service" items={rows} columnDefinitions={columns} variant="container" wrapLines
          header={
            <Header variant="h2" counter={`(${rows.length})`}
              description={[windowText(overview.window), expectedText(state), defined ? "" : t("5xx 비율 = 5xx 합계 ÷ 요청 수")].filter(Boolean).join(" · ")}
              actions={
                <SpaceBetween direction="horizontal" size="xs" alignItems="center">
                  {onAuto && <Toggle checked={auto} onChange={({ detail }) => onAuto(detail.checked)}>{t("30초마다 갱신")}</Toggle>}
                  {onMinutes && <Select ariaLabel={t("조회 기간")} options={options}
                    selectedOption={options.find((o) => o.value === String(minutes)) || options[2]}
                    onChange={({ detail }) => onMinutes(Number(detail.selectedOption.value))} />}
                  {onRetry && <Button iconName="refresh" ariaLabel={t("서비스 목록 새로고침")} loading={loading} onClick={onRetry} />}
                </SpaceBetween>
              }>
              {t("서비스")}
            </Header>
          }
          empty={<Box textAlign="center">{t("표시할 서비스가 없습니다")}</Box>}
        />
      )}
      {(overview.notes || []).map((note) => <Box key={note} color="text-body-secondary" fontSize="body-s">{note}</Box>)}
    </SpaceBetween>
  );
}
