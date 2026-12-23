import { observationsFor } from "./investigation-model.js";
import { t } from "./i18n.js";

const transactionSeconds = /\b(?:xact_seconds|xact_age|running_seconds)["']?\s*[=:]\s*(\d+(?:\.\d+)?)/gi;
const knownUser = /\b(?:blocking_user|usename)["']?\s*[=:]\s*["']?([A-Za-z_][A-Za-z0-9_]{0,62})/i;

export function evidenceCautions(finding, progress = []) {
  const statement = String(finding?.statement || "");
  const observations = observationsFor(finding || {}, progress).filter((o) => o.source.kind === "exact" && !o.unverified);
  const cautions = [];
  const duration = statement.match(/(?:트랜잭션|transaction)[^.!?]{0,100}?(\d+)\s*분\s*이상/i)
    || statement.match(/\b(\d+)\s*분\s*이상[^.!?]*(?:트랜잭션|transaction)/i);
  if (duration) {
    const claimed = Number(duration[1]);
    const seconds = observations.flatMap((o) => {
      const text = [o.observation, o.source.calls[0]?.result_preview].filter(Boolean).join(" ");
      return [...text.matchAll(transactionSeconds)].map((m) => Number(m[1]));
    });
    if (seconds.length && seconds.every((value) => Number.isFinite(value) && value < claimed * 60)) {
      cautions.push(t("트랜잭션 관찰값 {0}~{1}초는 {2}분 이상에 못 미칩니다", [Math.round(Math.min(...seconds)), Math.round(Math.max(...seconds)), claimed]));
    }
  }
  if (/(?:실행\s*계정|사용자\s*계정|usename)[^.!?]{0,60}(?:미확인|확인되지\s*않)/i.test(statement)) {
    const users = [...new Set(observations.flatMap((o) => {
      const text = [o.observation, o.source.calls[0]?.result_preview].filter(Boolean).join(" ");
      const user = text.match(knownUser)?.[1];
      return user && !["unknown", "null", "none"].includes(user.toLowerCase()) ? [user] : [];
    }))];
    if (users.length === 1) cautions.push(t("연결된 관찰에는 실행 계정 {0} 값이 있습니다", [users[0]]));
  }
  return cautions;
}
