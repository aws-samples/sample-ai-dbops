import { t } from "./i18n.js";
export function isSameMetricRecovery(row) {
  return row?.key?.startsWith("p") && row.by === t("재점검 · Health Check");
}

export function postcheckRows(data) {
  const v = data.verify;
  const checks = v?.action_checks || data.actioncheck?.checks || [];
  const post = v?.postcheck || {};
  const comparisons = v?.comparisons || [];
  const recovered = new Set(comparisons.filter((c) => c.outcome === "IMPROVED" && c.after_status === "OK").map((c) => c.id));
  return [
    ...checks.map((c, i) => ({ key: `c${i}`, step: c.step_id, item: c.check, expected: c.expected, actual: c.actual,
      outcome: c.outcome, by: t("코드 · 실행 전후 값") })),
    ...(post.checks || []).map((c, i) => {
      const criterion = String(c.criterion || "").trim();
      const sameMetric = /^HC-[A-Z0-9-]+(?:\s*[,·/]\s*HC-[A-Z0-9-]+)*\s*(?:헬스\s*체크\s*)?(?:회복|정상|OK)$/i.test(criterion);
      const ids = criterion.match(/HC-[A-Z0-9-]+/g) || [];
      const confirmed = c.unverified && c.outcome === "unclear" && sameMetric && ids.every((id) => recovered.has(id));
      return { key: `p${i}`, step: c.step_id, item: criterion, expected: t("계획의 성공 기준"),
        actual: confirmed ? t("같은 지표의 재점검에서 정상 확인 (에이전트 확인은 미검증)") : c.observed,
        outcome: confirmed ? "IMPROVED" : c.outcome,
        by: confirmed ? t("재점검 · Health Check") : t("에이전트 · {0}{1}", [c.tool || "-", c.unverified ? t(" (미검증)") : ""]) };
    }),
    ...comparisons.map((c) => ({ key: `h${c.id}`, step: "-", item: c.title || c.id, expected: "OK",
      actual: `${c.before ?? "-"} → ${c.after ?? "-"}`, outcome: c.outcome, by: t("재점검 · Health Check") })),
  ];
}
