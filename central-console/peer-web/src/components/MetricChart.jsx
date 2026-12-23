// Health Check 지표 시계열 (AMP query_range). 쿼리는 서버가 Journal 에서 꺼내므로 브라우저는 점검 ID 만 보낸다
import { useEffect, useState } from "react";
import Box from "@cloudscape-design/components/box";
import LineChart from "@cloudscape-design/components/line-chart";
import { api } from "../api.js";
import { t } from "../i18n.js";

function threshold(note) {
  const m = (note || "").match(/임계\s*(>=|<)\s*([\d.eE+-]+)/);
  return m ? Number(m[2]) : null;
}

const hhmm = (d) => d.toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", hour12: false });

export default function MetricChart({ incidentId, check, height = 160 }) {
  const [state, setState] = useState({ status: "loading", data: null, error: null });

  useEffect(() => {
    let alive = true;
    api(`/api/incidents/${incidentId}/metrics?check=${encodeURIComponent(check.id)}`)
      .then((d) => alive && setState({ status: "finished", data: d }))
      .catch((e) => alive && setState({ status: "error", error: e.message }));
    return () => { alive = false; };
  }, [incidentId, check.id]);

  const d = state.data;
  const series = (d?.series || []).filter((s) => s.points.length).map((s, i) => ({
    title: d.series.length > 1 ? s.label : `${check.title}${check.unit ? ` (${check.unit})` : ""}`,
    type: "line",
    data: s.points.map(([x, y]) => ({ x: new Date(x), y })),
    ...(i === 0 ? {} : {}),
  }));
  const th = threshold(check.note);
  if (th !== null && series.length) series.push({ title: t("임계 {0}", [th]), type: "threshold", y: th });
  if (d?.started_at && series.length) series.push({ title: t("조사 시작"), type: "threshold", x: new Date(d.started_at) });

  if (state.status === "finished" && !series.length) {
    return <Box color="text-body-secondary" fontSize="body-s">{d?.note || t("시계열 데이터가 없습니다")}</Box>;
  }
  return (
    <LineChart
      series={series}
      statusType={state.status}
      errorText={state.error || t("불러오지 못했습니다")}
      loadingText={t("AMP 에서 불러오는 중")}
      xScaleType="time"
      height={height}
      hideFilter
      hideLegend={series.length <= 2}
      xTickFormatter={hhmm}
      yTickFormatter={(v) => (Math.abs(v) >= 1000 ? v.toLocaleString("ko-KR", { maximumFractionDigits: 0 }) : `${+v.toFixed(3)}`)}
      ariaLabel={check.title}
      i18nStrings={{ xTickFormatter: hhmm, detailPopoverDismissAriaLabel: t("닫기"), legendAriaLabel: t("범례"), chartAriaRoleDescription: t("선 그래프") }}
      empty={<Box textAlign="center" color="inherit">{t("데이터 없음")}</Box>}
    />
  );
}
