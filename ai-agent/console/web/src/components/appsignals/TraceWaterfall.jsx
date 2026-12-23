// 트레이스 워터폴: 구간(span)을 부모-자식 순서로 놓고, 시작 위치와 길이를 막대로 그린다.
// 막대는 SVG 사각형이고 색은 CSS 클래스로 정한다 (CSP: 인라인 스타일 없음). 5xx 구간은 붉게, SQL·예외 문구는 구간 아래에 적는다.
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import { errorView, serviceHref, waterfallLayout, waterfallTicks } from "../../appsignals-model.js";
import { RequestError } from "./ServiceTable.jsx";
import { t } from "../../i18n.js";
import { tx } from "../../i18n-jsx.js";

const BAR_H = 18;

function Row({ row, scale }) {
  const depth = Math.min(row.depth, 8);
  const status = row.status === "fault" ? " fault" : row.status === "error" ? " error" : "";
  return (
    <div className={`as-wf-row${status}`} role="listitem">
      <div className={`as-wf-name as-wf-d${depth}`}>
        {row.serviceChanged && !!row.service && <span className="kind-tag">{row.service}</span>}
        <span className="as-wf-label" title={row.name}>{row.name || t("(이름 없음)")}</span>
        <span className="as-wf-kind">{row.kindLabel}{row.httpStatus != null ? ` · HTTP ${row.httpStatus}` : ""}</span>
      </div>
      <svg className="as-wf-bar" viewBox={`0 0 ${scale} ${BAR_H}`} preserveAspectRatio="none" role="img"
        aria-label={t("{0} 시작 {1}ms, 소요 {2}", [row.name, row.startMs, row.durationText])}>
        <rect x={row.x} y="3" width={row.w} height={BAR_H - 6} rx="2" className={`as-wf-rect kind-${row.kind}${status}`} />
      </svg>
      <div className="as-wf-dur">
        {row.durationText}
        {row.status === "fault" && <> <Badge color="red">5xx</Badge></>}
        {row.status === "error" && <> <Badge color="severity-medium">4xx</Badge></>}
      </div>
      {!!(row.sql || row.exception) && (
        <div className={`as-wf-note as-wf-d${depth}`}>
          {!!row.sql && <div><span className="tr-k">SQL</span> <code>{row.sql}</code></div>}
          {!!row.exception && <div><span className="tr-k">{t("예외")}</span> <code>{row.exception}</code></div>}
        </div>
      )}
    </div>
  );
}

export default function TraceWaterfall({ id, trace, error, loading = false, onRetry, backHref = "#/appsignals/traces" }) {
  if (!trace) {
    const view = errorView(error);
    if (view?.code === "not_found") {
      return (
        <SpaceBetween size="m">
          <Link href={backHref}>{t("← 트레이스 목록으로")}</Link>
          <Alert type="warning" header={t("이 트레이스를 열 수 없습니다")}>
            {t("이 콘솔의 클러스터에서 계측된 서비스의 트레이스만 열 수 있습니다. 보존 기간(30일)이 지났거나, 다른 클러스터의 트레이스이거나, ID 가 잘못됐을 수 있습니다.")}
          </Alert>
        </SpaceBetween>
      );
    }
    if (error) {
      return (
        <SpaceBetween size="m">
          <Link href={backHref}>{t("← 트레이스 목록으로")}</Link>
          <RequestError error={error} onRetry={onRetry} busy={loading} header={t("트레이스를 불러오지 못했습니다")} />
        </SpaceBetween>
      );
    }
    return <Box textAlign="center" padding="xxl"><Spinner size="large" /> {t("트레이스를 불러오는 중")}</Box>;
  }
  const layout = waterfallLayout(trace);
  const ticks = waterfallTicks(layout.totalMs, layout.scale);
  return (
    <SpaceBetween size="m">
      <Link href={backHref}>{t("← 트레이스 목록으로")}</Link>
      {error && <RequestError error={error} onRetry={onRetry} busy={loading} stale header={t("트레이스를 갱신하지 못했습니다")} />}
      {layout.truncated && <Alert type="warning">{tx("구간이 많아 앞의 {0}개만 표시했습니다. 뒤쪽 구간은 이 화면에 없습니다.", [layout.rows.length])}</Alert>}
      <Container header={
        <Header variant="h2"
          description={t("전체 {0} · 구간 {1}개 · 5xx 구간 {2}개 · 막대 위치는 트레이스 시작 기준", [layout.totalText, layout.rows.length, layout.faults])}
          actions={onRetry && <Button iconName="refresh" ariaLabel={t("트레이스 새로고침")} loading={loading} onClick={onRetry} />}>
          <span className="as-trace-id">{trace.trace_id || id}</span>
        </Header>}>
        <SpaceBetween size="s">
          <SpaceBetween direction="horizontal" size="xs">
            <Box color="text-body-secondary">{t("서비스")}</Box>
            {layout.services.map((s) => <Link key={s} href={serviceHref(s)}>{s}</Link>)}
          </SpaceBetween>
          {layout.rows.length ? (
            <div className="as-wf" role="list" aria-label={t("트레이스 워터폴")}>
              <div className="as-wf-row as-wf-head" aria-hidden="true">
                <div className="as-wf-name">{t("구간")}</div>
                <svg className="as-wf-bar" viewBox={`0 0 ${layout.scale} ${BAR_H}`} preserveAspectRatio="none">
                  {ticks.map((t) => <line key={t.x} x1={t.x} x2={t.x} y1="0" y2={BAR_H} className="as-wf-tick" />)}
                </svg>
                <div className="as-wf-dur">0 ~ {ticks[ticks.length - 1].label}</div>
              </div>
              {layout.rows.map((row) => <Row key={row.id} row={row} scale={layout.scale} />)}
            </div>
          ) : <Box color="text-body-secondary">{t("이 트레이스에 표시할 구간이 없습니다")}</Box>}
          <Box color="text-body-secondary" fontSize="body-s">
            {t("DB 호출 구간은 호출한 쪽에서 본 시간과 오류 문구입니다. 누가 잠금을 쥐고 있는지 같은 DB 내부 원인은 여기서 보이지 않습니다.")}
          </Box>
        </SpaceBetween>
      </Container>
    </SpaceBetween>
  );
}
