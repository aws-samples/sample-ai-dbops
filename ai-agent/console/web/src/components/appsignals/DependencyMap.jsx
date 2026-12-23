// 의존성 지도: 서비스 → 호출 대상(서비스·DB·캐시·AWS). 차트 라이브러리 없이 SVG 로 그린다 (CSP: 외부 자원·인라인 스타일 없음).
// 간선의 숫자는 조회 기간의 호출 수, 붉은 간선은 그 호출에서 5xx 가 관측된 것이다. 지도는 관측된 호출만 보여 준다.
import Box from "@cloudscape-design/components/box";
import { countText, mapLayout, remoteTypeLabel } from "../../appsignals-model.js";
import { t } from "../../i18n.js";

export default function DependencyMap({ map, label = t("서비스 의존성 지도"), emptyText = t("관측된 의존성 호출이 없습니다") }) {
  const layout = mapLayout(map);
  if (!layout.nodes.length) return <Box color="text-body-secondary">{emptyText}</Box>;
  return (
    <div className="as-map-wrap">
      <svg className="as-map" viewBox={`0 0 ${layout.width} ${layout.height}`} width={layout.width} height={layout.height}
        role="img" aria-label={label}>
        {layout.edges.map((e) => (
          <g key={`${e.from}>${e.to}`}>
            <path d={e.d} className={e.faulty ? "as-map-edge bad" : "as-map-edge"}>
              <title>{t("{0} → {1} · 호출 {2} · 5xx {3}", [e.from, e.to, countText(e.calls), countText(e.fault)])}</title>
            </path>
            <text x={e.labelX} y={e.labelY} className={e.faulty ? "as-map-edge-label bad" : "as-map-edge-label"}>
              {e.calls == null ? "" : countText(e.calls)}{e.faulty ? ` · 5xx ${countText(e.fault)}` : ""}
            </text>
          </g>
        ))}
        {layout.nodes.map((n) => {
          const body = (
            <g className={`as-map-node kind-${n.kind}`}>
              <title>{`${n.id} · ${remoteTypeLabel(n.kind)}`}</title>
              <rect x={n.x} y={n.y} width={n.width} height={n.height} rx="8" />
              <text x={n.x + 10} y={n.y + 15} className="as-map-kind">{remoteTypeLabel(n.kind)}</text>
              <text x={n.x + 10} y={n.y + 29}>{n.label}</text>
            </g>
          );
          return n.href ? <a key={n.id} href={n.href} aria-label={t("{0} 서비스 상세", [n.id])}>{body}</a> : <g key={n.id}>{body}</g>;
        })}
      </svg>
    </div>
  );
}
