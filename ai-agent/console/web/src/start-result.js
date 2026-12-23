import { t } from "./i18n.js";
// 모든 시작 버튼이 REJECTED/MERGED/PENDING을 동일하게 처리한다.
export function investigationStartResult(result) {
  if (!result || result.outcome === "REJECTED" || result.error) {
    throw new Error(result?.message || result?.error || t("조사를 시작하지 못했습니다"));
  }
  const href = /^INC-[0-9TZ]+-[0-9a-f]{8}$/.test(result.incident_id || "")
    ? `#/incident/${result.incident_id}` : "#/investigations";
  if (result.outcome === "MERGED") return { href, type: "info", message: t("같은 대상의 진행 중인 조사에 연결했습니다. 조사 목록에서 확인할 수 있습니다.") };
  if (result.outcome === "PENDING" || !result.incident_id) {
    return { href, type: "info", message: t("조사 시작 요청을 접수했습니다. 생성 결과는 조사 목록에서 확인하세요.") };
  }
  return { href, type: "success", message: t("조사를 시작했습니다") };
}
