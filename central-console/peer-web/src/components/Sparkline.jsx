import { t } from "../i18n.js";
// 최근 30분 미니 그래프 (표 한 칸에 들어가는 크기). 차트 라이브러리 없이 SVG 로 그려 30초 갱신 때도 깜박이지 않는다
const W = 160;
const H = 36;

export default function Sparkline({ points, threshold, abnormal }) {
  if (!points || points.length < 2) return <span className="spark-empty">{t("데이터 없음")}</span>;
  const xs = points.map((p) => p[0]);
  const ys = points.map((p) => p[1]);
  const x0 = Math.min(...xs);
  const x1 = Math.max(...xs);
  // 임계선이 그래프 안에 보이도록 범위에 포함
  const lo = Math.min(...ys, threshold ?? Infinity);
  const hi = Math.max(...ys, threshold ?? -Infinity);
  const span = hi - lo || 1;
  const sx = (x) => ((x - x0) / (x1 - x0 || 1)) * (W - 4) + 2;
  const sy = (y) => H - 3 - ((y - lo) / span) * (H - 6);
  const d = points.map(([x, y], i) => `${i ? "L" : "M"}${sx(x).toFixed(1)},${sy(y).toFixed(1)}`).join(" ");
  const last = points[points.length - 1];
  return (
    <svg className="spark" viewBox={`0 0 ${W} ${H}`} width={W} height={H} role="img" aria-label={t("최근 30분 추이")}>
      {threshold != null && (
        <line x1="0" x2={W} y1={sy(threshold)} y2={sy(threshold)} className="spark-th" />
      )}
      <path d={d} className={abnormal ? "spark-line bad" : "spark-line"} />
      <circle cx={sx(last[0])} cy={sy(last[1])} r="2.5" className={abnormal ? "spark-dot bad" : "spark-dot"} />
    </svg>
  );
}
