import { t } from "./i18n.js";
// 표시 형식 공통

export const ENGINE_LABEL = {
  postgresql: "PostgreSQL",
  mysql: "MySQL",
  sqlserver: "RDS for SQL Server",
  valkey: "ElastiCache (Valkey)",
};

// 인시던트 상태 → Cloudscape StatusIndicator type + 한국어
const STATUS = {
  INVESTIGATING: ["in-progress", t("조사 중")],
  AWAITING_APPROVAL: ["pending", t("승인 대기")],
  EXECUTING: ["in-progress", t("실행 중")],
  Resolved: ["success", t("해결됨")],
  Healthy: ["success", t("정상")],
  "Recommendation only": ["info", t("권고만")],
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

export function fmtLocalTime(iso) {
  if (!iso) return t("기록 없음");
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$/.test(iso)) return t("시각 확인 불가");
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return t("시각 확인 불가");
  const offsetMinutes = -date.getTimezoneOffset();
  const offset = `${offsetMinutes < 0 ? "-" : "+"}${String(Math.floor(Math.abs(offsetMinutes) / 60)).padStart(2, "0")}:${String(Math.abs(offsetMinutes) % 60).padStart(2, "0")}`;
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || t("현지 시간");
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-GB", {year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"}).formatToParts(date).map(({type,value})=>[type,value]));
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second} (${zone}, UTC${offset})`;
}

export function fmtRecordedTime(iso, missing="") {
  if (!iso) return missing;
  const local = fmtLocalTime(iso);
  return local === t("시각 확인 불가") ? iso : local;
}

export function fmtTime(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toLocaleString("ko-KR", { hour12: false });
}

export function fmtShortTime(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toLocaleString("ko-KR", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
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

// 관리 상태 화면의 값 표시. 조회한 숫자를 그대로 붙이면 "0.9500000000000001 cores", "7404843008 bytes"처럼 읽기 어렵다.
// 비율은 %, 바이트는 2진 단위, 그 밖의 소수는 셋째 자리까지. 원래 숫자는 화면의 "조회 근거 전체"에 그대로 남는다.
export function healthValue(value, unit) {
  const label = unit || "";
  if (typeof value !== "number" || !Number.isFinite(value)) return `${value} ${label}`.trim();
  if (label === "ratio") return `${(value * 100).toFixed(1)}%`;
  if (label === "bytes") {
    const units = ["bytes", "KiB", "MiB", "GiB", "TiB"];
    let scaled = value, index = 0;
    while (Math.abs(scaled) >= 1024 && index < units.length - 1) { scaled /= 1024; index += 1; }
    return `${index ? scaled.toFixed(2) : scaled} ${units[index]}`;
  }
  return `${Number.isInteger(value) ? value : Number(value.toFixed(3))} ${label}`.trim();
}
