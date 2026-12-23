import { t } from "./i18n.js";
export const identifierExample = engine => ({mysql:t("예: demo-mysql-cluster"),postgresql:t("예: demo-pg-cluster"),sqlserver:t("예: demo-sqlserver-db")})[engine] || t("예: demo-db");

export function runtimeNotice(runtime) {
  if (!runtime || runtime.state !== "stopped" || runtime.stale || runtime.last_exit) return null;
  const reasons = runtime.reasons || [];
  if (runtime.configured && runtime.config?.targets === 0 && reasons.some(text => text.includes("분석 대상이 없습니다")) &&
      reasons.every(text => text.includes("분석 대상이 없습니다") || text.includes("자동 분석 사용이 꺼져 있습니다"))) {
    return {type:"info", header:t("대상 추가 대기"), message:t("대상을 추가하면 연결합니다."), details:reasons};
  }
  return null;
}
