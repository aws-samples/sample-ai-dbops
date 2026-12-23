import { ENGINE_LABEL, fmtTime, shortTarget, statusOf } from "./format.js";
import { t } from "./i18n.js";

export function investigationTitle(item) {
  return (item.symptom || "").trim() || t("{0} 상태 조사", [shortTarget(item.target_id) || "DB"]);
}

export function filterInvestigations(items, { query = "", status = "", target = "" } = {}) {
  const words = query.toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
  return items.filter((item) => {
    if (status && item.status !== status || target && item.target_id !== target) return false;
    const text = [item.incident_id, item.target_id, item.engine, ENGINE_LABEL[item.engine],
      investigationTitle(item), statusOf(item.status).label, fmtTime(item.started_at)]
      .join(" ").toLocaleLowerCase();
    return words.every((word) => text.includes(word));
  });
}

export function sortInvestigations(items, field = "started_at", descending = true) {
  return [...items].sort((a, b) => {
    const x = a[field], y = b[field];
    // 완료 시각이 없는 진행 중 조사는 정렬 방향과 무관하게 마지막에 둔다.
    if (!x && y) return 1;
    if (x && !y) return -1;
    const comparison = field.endsWith("_at")
      ? (Date.parse(x) || 0) - (Date.parse(y) || 0)
      : String(x || "").localeCompare(String(y || ""), "ko");
    return (descending ? -comparison : comparison) || String(a.incident_id).localeCompare(String(b.incident_id));
  });
}
