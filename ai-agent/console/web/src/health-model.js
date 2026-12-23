import { fmtTime } from "./format.js";
import { t } from "./i18n.js";

export function isReaderLagNotApplicable(row) {
  return row.status === "SKIPPED" && ["HC-PG-REPL", "HC-MY-REPL"].includes(row.id)
    && row.note === "해당 없음: reader가 없는 클러스터";
}

export function healthRuleText(row) {
  if (row.unit !== "ratio") return row.rule || "-";
  return (row.rule || "-").replace(/([≥<])\s*(-?[\d,]+(?:\.\d+)?)/g,
    (_, op, value) => `${op} ${+(Number(value.replaceAll(",", "")) * 100).toFixed(2)}%`);
}

export function healthInvestigationSymptom(checks, observedAt) {
  const abnormal = checks.filter((r) => r.status === "ABNORMAL");
  if (!abnormal.length) return t("상태를 점검해줘");
  const facts = abnormal.map((r) => {
    const value = r.value == null ? t("확인 불가") : r.unit === "ratio"
      ? `${+(r.value * 100).toFixed(2)}%` : `${r.value}${r.unit ? ` ${r.unit}` : ""}`;
    return t("{0}: 현재값 {1}; 판정 근거 {2}", [r.title, value, r.note || (r.rule && healthRuleText(r)) || t("상태 점검의 ABNORMAL 판정")]);
  }).join(" / ");
  return t("상태 점검({0})에서 이상으로 판정된 항목입니다. 최근 구간 이상과 현재값은 구분해 확인해줘. {1}. 원인을 찾아줘", [fmtTime(observedAt), facts]);
}
