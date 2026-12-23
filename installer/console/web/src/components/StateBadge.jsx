import React from "react";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { t } from "../i18n.js";

const MAP = {
  on: ["success", t("켜짐")], off: ["stopped", t("꺼짐")], unknown: ["warning", t("확인 불가")], warning: ["warning", t("경고")],
  running: ["in-progress", t("실행 중")], cancelling: ["in-progress", t("취소 중")], succeeded: ["success", t("성공")],
  failed: ["error", t("실패")], cancelled: ["stopped", t("취소됨")], interrupted: ["warning", t("중단됨")],
  ACTIVE: ["success", "ACTIVE"], CREATING: ["in-progress", "CREATING"], NOT_FOUND: ["stopped", t("없음")],
  UNKNOWN: ["warning", t("확인 불가")],
  configured: ["info", t("저장된 설정")],
  ready: ["success", t("준비 완료")], verified: ["success", t("검증 완료")],
  missing: ["stopped", t("미설치")], degraded: ["error", t("확인 필요")],
  pending: ["in-progress", t("준비 중")], waiting: ["pending", t("검증 대기")], stopped: ["stopped", t("중지")],
};
export default function StateBadge({ state, children }) {
  const [type, label] = MAP[state] || ["info", state || "-"];
  return <StatusIndicator type={type}>{children || label}</StatusIndicator>;
}
