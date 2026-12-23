import { t } from "./i18n.js";
// 표시 형식 공통
// 저장/API의 UTC 원본은 유지하고, 콘솔 표시만 한국 표준시로 변환한다.
export const DISPLAY_TIME_ZONE = "Asia/Seoul";
export const DISPLAY_TIME_LABEL = "KST";

function timeParts(value) {
  if (value === null || value === undefined || value === "") return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return null;
  return Object.fromEntries(new Intl.DateTimeFormat("en-GB", {
    timeZone: DISPLAY_TIME_ZONE, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).formatToParts(date).map(({ type, value: part }) => [type, part]));
}

export const ENGINE_LABEL = {
  postgresql: "PostgreSQL",
  mysql: "MySQL",
  sqlserver: "RDS for SQL Server",
  valkey: "ElastiCache (Valkey)",
  application: t("애플리케이션"),
};

// 인시던트 상태 → Cloudscape StatusIndicator type + 한국어
const STATUS = {
  INVESTIGATING: ["in-progress", t("조사 중")],
  AWAITING_APPROVAL: ["pending", t("승인 대기")],
  EXECUTING: ["in-progress", t("실행 중")],
  Resolved: ["success", t("해결됨")],
  Healthy: ["success", t("정상")],
  "Recommendation only": ["info", t("완화 계획 제시")],
  "Not approved": ["stopped", t("승인 안 됨")],
  "Data insufficient": ["warning", t("데이터 부족")],
  Escalate: ["error", t("사람 확인 필요")],
  REJECTED: ["error", t("시작 거부")],
};

export function statusOf(status) {
  const [type, label] = STATUS[status] || ["info", status || "-"];
  return { type, label };
}

export function isRunning(meta) {
  return !!meta && (["INVESTIGATING", "AWAITING_APPROVAL", "EXECUTING"].includes(meta.status) || !meta.finished_at);
}

export function fmtTime(iso, { showZone = true } = {}) {
  const p = timeParts(iso);
  return p ? `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}${showZone ? " KST" : ""}` : iso || "-";
}

export function fmtShortTime(iso) {
  const p = timeParts(iso);
  return p ? `${p.month}.${p.day} ${p.hour}:${p.minute} KST` : iso || "-";
}

export function fmtClock(iso) {
  const p = timeParts(iso);
  return p ? `${p.hour}:${p.minute}` : "-";
}

// 시간대가 명시된 독립된 타임스탬프만 변환. SQL/자유 서술/시간대 없는 DB 값은 추측하지 않는다.
export function fmtTimestampValue(value) {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$/.test(value)
    ? fmtTime(value) : value;
}

// 기준 시각 대비 "+1m26s"
export function rel(iso, base) {
  if (!iso || !base) return "";
  const s = Math.max(0, Math.round((new Date(iso) - new Date(base)) / 1000));
  if (s < 60) return `+${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `+${m}m${String(s % 60).padStart(2, "0")}s`;
  return `+${Math.floor(m / 60)}h${String(m % 60).padStart(2, "0")}m`;
}

export function dur(fromIso, toIso) {
  if (!fromIso || !toIso) return "";
  const s = Math.max(0, Math.round((new Date(toIso) - new Date(fromIso)) / 1000));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s`;
}

export function fmtNum(v) {
  if (v === null || v === undefined || v === "") return "-";
  const n = Number(v);
  if (Number.isNaN(n)) return String(v);
  return Math.abs(n) >= 1000 ? n.toLocaleString("ko-KR", { maximumFractionDigits: 0 })
    : n.toLocaleString("ko-KR", { maximumFractionDigits: 4 });
}

export function shortTarget(id) {
  return (id || "").replace(/^integrated-db-monitoring-/, "");
}

// STEP#<ts>#<name> → ts
export function stepTime(step) {
  return (step.sk || "").split("#")[1] || step.updated_at;
}
