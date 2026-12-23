import { t } from "./i18n.js";
// Presentation model only. Legacy evidence is never promoted to an exact source citation.
export function flattenFindings(items = []) {
  return items.flatMap((h) => [h, ...flattenFindings(h.children || [])]);
}

// 게이트웨이 대상 접두사: DB 진단 도구(diag___)와 Application Signals 도구(appsignals___)
export const TOOL_PREFIX_RE = /^(diag|appsignals)___/;
export const APPSIGNALS_TOOL_PREFIX = "appsignals___";
// appsignals 래퍼가 실패한 호출 결과 앞에 붙이는 표식 (workflow/src/reasoning.py 의 _app_tool_failed 와 같은 규칙)
export const APPSIGNALS_ERROR_MARKER = "APPSIGNALS_TOOL_ERROR";

export function stripToolPrefix(value) {
  return String(value || "").replace(TOOL_PREFIX_RE, "");
}

export function isAppSignalsTool(value) {
  return String(value || "").trim().replace(/^already_observed\s*:\s*/, "").startsWith(APPSIGNALS_TOOL_PREFIX);
}

// 실패 표식이 있는 appsignals 호출. 다른 도구의 기록은 항상 false (기존 판정 그대로).
export function appToolFailed(call) {
  return isAppSignalsTool(call?.tool) && String(call?.result_preview || "").includes(APPSIGNALS_ERROR_MARKER);
}

export function normalizeTool(value) {
  return String(value || "").trim().replace(/^already_observed\s*:\s*/, "").replace(TOOL_PREFIX_RE, "").split(/[\s(:]/)[0];
}

export function resolveEvidence(evidence, hypothesisId, progress = []) {
  const raw = String(evidence.tool || "").trim();
  const name = normalizeTool(raw);
  if (["health_check", "health check", "context", "컨텍스트", "조사 결과"].includes(raw.toLowerCase()) || name.startsWith("HC-")) {
    return { kind: "context", calls: [], label: t("워크플로 수집 데이터") };
  }
  const sourceId = evidence.tool_use_id || evidence.toolUseId;
  const sourceRef = evidence.result_ref;
  const phase = `verify-${String(hypothesisId || "").split(".")[0].toLowerCase()}`;
  const inScope = (p) => [phase, "hypothesize", "investigate", undefined, ""].includes(p.phase);
  if (sourceId || sourceRef) {
    const calls = progress.filter((p) => inScope(p) && p.status === "done" && !p.result_has_error && !p.error && !appToolFailed(p) &&
      (!name || normalizeTool(p.tool) === name) &&
      (!sourceId || [p.tool_use_id, p.toolUseId, (p.sk || "").split("#").at(-1)].includes(sourceId)) &&
      (!sourceRef || p.result_ref === sourceRef));
    return { kind: calls.length === 1 ? "exact" : "missing", calls,
      label: calls.length === 1 ? t("지정된 도구 원본") : t("지정된 원본을 확인할 수 없음") };
  }
  if (!name) return { kind: "missing", calls: [], label: t("출처 기록 없음") };
  const matching = progress.filter((p) => normalizeTool(p.tool) === name && p.status === "done" && !p.result_has_error && !p.error && !appToolFailed(p));
  const own = matching.filter((p) => p.phase === phase);
  const shared = matching.filter((p) => p.phase === "hypothesize");
  const legacy = matching.filter((p) => !p.phase || p.phase === "investigate");
  const calls = own.length ? own : shared.length ? shared : legacy;
  return { kind: calls.length ? "related" : "missing", calls,
    label: calls.length ? t("관련 호출 {0}건 · 직접 출처 지정 없음", [calls.length]) : t("일치하는 조회 기록 없음") };
}

export function observationsFor(finding, progress = []) {
  return (finding.evidence_for || []).map((e, i) => ({
    ...e, id: e.id || `${finding.id || "finding"}-observation-${i + 1}`, number: i + 1,
    source: resolveEvidence(e, finding.id, progress),
  }));
}

// Translate old journals' field labels without inferring new facts or changing numbers.
export function readableObservation(text = "") {
  const names = {
    n_live_tup: t("추정 유효 행"), n_dead_tup: t("추정 정리 대기 행"), n_tup_upd: t("누적 UPDATE 행"), n_tup_ins: t("누적 INSERT 행"),
    autovacuum_count: t("자동 VACUUM 횟수"), vacuum_count: t("수동 VACUUM 횟수"),
    load_contribution: t("DB 부하 기여율"), backend_xid_age: t("트랜잭션 XID 경과"),
    xact_age: t("트랜잭션 경과"), query_start: t("쿼리 시작"), active_workers: t("실행 중인 워커"),
    max_workers: t("최대 워커"), reloptions: t("테이블별 설정"), schemaname: t("스키마"), relname: t("테이블"),
  };
  return String(text).replace(new RegExp(`\\b(${Object.keys(names).join("|")})\\b`, "g"), (key) => names[key]);
}

export function observationTitle(observation) {
  if (observation.title) return observation.title;
  const tool = normalizeTool(observation.tool);
  // Application Signals 도구는 이름이 정해져 있다 (DB 진단 도구 이름과 겹치지 않음)
  if (/^(find_traces|get_xray_trace)$/.test(tool)) return t("트레이스에서 확인한 호출 경로와 구간");
  if (/^query_service_metrics$/.test(tool)) return t("서비스 지표(지연·오류) 변화");
  if (/^get_endpoint_performance$/.test(tool)) return t("오퍼레이션별 요청·오류·지연");
  if (/^list_change_events$/.test(tool)) return t("서비스 변경 이벤트");
  if (/^(get_slo|list_slos|audit_slos)$/.test(tool)) return t("SLO 상태");
  if (/^(audit_services|audit_service_operations)$/.test(tool)) return t("서비스 상태 점검 결과");
  if (/^(get_group_dependencies|list_monitored_services)$/.test(tool)) return t("서비스 구성과 의존성");
  if (/autovacuum/.test(tool)) return t("자동 정리 설정과 실행 상태");
  if (/explain/.test(tool)) return t("쿼리 실행 계획");
  if (/table_stat|relation_stat|bloat/.test(tool)) return t("테이블의 행 통계와 정리 이력");
  if (/horizon|transaction/.test(tool)) return t("트랜잭션 경과와 정리 지연");
  if (/top_sql/.test(tool)) return t("DB 부하를 많이 차지한 SQL");
  if (/stat_activity|session/.test(tool)) return t("실행 중인 세션과 쿼리");
  if (/lock/.test(tool)) return t("잠금과 대기 상태");
  if (/insight|wait_event/.test(tool) || /\bAAS\b|wait.type|db.load/i.test(observation.observation || "")) return t("DB 부하와 대기 유형");
  if (/CPUUtilization|CPU 사용률|cpu_usage/i.test(observation.observation || "")) return t("CPU 사용률 변화");
  if (/cloudwatch|prometheus|os_metrics/.test(tool)) return t("장애 시간대의 지표 변화");
  return t("조회에서 확인한 내용");
}

// Select meaningful result content rather than envelopes like sql_count or collection_duration.
export function primaryResultSection(sections = [], observation = "") {
  const text = String(observation).toLowerCase();
  const envelope = /^(observed_at|collection_.*|.*_count|truncated|timestamp|status|note)$/;
  const score = (s) => {
    if (s.kind === "error") return 1000;
    if (s.kind === "series") return 20;
    if (s.kind === "plan") return 15;
    if (s.kind === "table") return 10 + (s.rows || []).flat().filter((v) => typeof v === "string" && v.length > 4 && text.includes(v.toLowerCase())).length * 3;
    if (s.kind === "kv") {
      const matches = s.items.filter(([k]) => text.includes(k.toLowerCase())).length;
      const meaningful = s.items.filter(([k]) => !envelope.test(k)).length;
      return matches * 5 + (meaningful ? 2 : -10);
    }
    return -20;
  };
  return sections.reduce((best, s) => !best || score(s) > score(best) ? s : best, null);
}

export function investigationGaps(data) {
  const rows = [...(data.inv?.investigation_gaps || []).map((g) => ({ ...g, fromInvestigation: true })),
    ...(data.context?.gaps || [])];
  const seen = new Set();
  return rows.filter((g) => {
    const key = `${g.area}:${g.reason}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export function workflowChecks(data) {
  const finalChecks = (data.inv?.investigation_gaps || [])
    .filter((gap) => gap && gap.area === "판정 검증" && gap.reason)
    .map((gap) => t("최종 판정 검사: {0}", [gap.reason]));
  return [...new Set([...(data.hypv?.workflow_checks || []), ...finalChecks])];
}

export function investigationTime(data) {
  for (const phase of ["judge", "investigate"]) {
    const value = (data.usage_by_phase || []).filter((u) => u.phase === phase)
      .map((u) => (u.sk || "").split("#")[2]).filter(Boolean).sort().at(-1);
    if (value) return value;
  }
  return data.inv?.updated_at;
}

// Public result projection is generated after backend validation. Old journals stay untouched.
export function displayFindings(data) {
  const view = data.inv?.result_view;
  if (view?.schema_version !== 2) return flattenFindings(data.inv?.hypotheses);
  const observations = new Map((view.observations || []).map((o) => [o.id, o]));
  return (view.findings || []).map((f) => ({
    ...f, id: f.hypothesis_id, finding_id: f.id,
    evidence_for: (f.observation_ids || []).map((id) => observations.get(id)).filter(Boolean),
  }));
}

export function selectSummaryMetrics(data) {
  const findings = displayFindings(data).filter((f) => f.status === "supported");
  const evidence = findings.flatMap((f) => f.evidence_for || []);
  const refs = new Set(evidence.map((e) => normalizeTool(e.tool)));
  // Keep unrelated healthy/exporter checks out. No padding to make exactly four cards.
  return (data.hc?.results || []).filter((r) => r.status === "ABNORMAL" || refs.has(r.id))
    .sort((a, b) => Number(b.status === "ABNORMAL") - Number(a.status === "ABNORMAL")).slice(0, 4);
}

// A past-window anomaly is not the current value, nor proof of recovery.
export function summaryMetricReading(row) {
  const recent = row.status === "ABNORMAL" && /최근 15m 최악/.test(row.note || "")
    && row.peak_15m != null && Number.isFinite(Number(row.peak_15m));
  return {
    recent,
    value: recent ? row.peak_15m : row.value,
    label: recent ? t("최근 15분 최악값") : t("점검 시점 값"),
    status: row.status === "ABNORMAL" ? (recent ? t("최근 구간 이상") : t("이상"))
      : row.status === "UNKNOWN" ? t("데이터 미확인") : t("점검 기준 정상"),
  };
}

export function primaryFinding(data) {
  const findings = displayFindings(data);
  return findings.find((f) => f.id === data.inv?.root_cause?.hypothesis_id && f.status === "supported");
}

export function planHeadline(plan) {
  if (!plan) return "";
  const steps = [...(plan.executable_steps || []), ...(plan.human_steps || [])];
  const titles = steps.map((s) => s.title).filter(Boolean);
  return titles.length ? titles.slice(0, 2).join(" → ") + (titles.length > 2 ? t(" · 총 {0}단계", [titles.length]) : "") : plan.summary || "";
}

export function savedMetricCalls(data) {
  // Saved series are incident context, not retroactively exact citations for legacy prose.
  const seen = new Set();
  return (data.progress || []).filter((p) => {
    if (p.status !== "done" || p.result_has_error || p.error || String(p.phase || "").startsWith("ask")) return false;
    if (!/database_insight_metrics|cloudwatch|prometheus/.test(normalizeTool(p.tool))) return false;
    const input = typeof p.input === "string" ? p.input : JSON.stringify(p.input || {});
    if (!/CPUUtilization|metric_type.{0,8}cpu|query.{0,8}.*(?:pg_|mysql_|rate\()/i.test(input)) return false;
    if (seen.has(input)) return false;
    seen.add(input);
    return true;
  }).slice(0, 2);
}

export function metricValue(value, unit) {
  if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
  const number = unit === "ratio" ? Number(value) * 100 : Number(value);
  return number.toLocaleString("ko-KR", { maximumFractionDigits: 2 });
}

export function metricUnit(unit) {
  return {ratio: "%", blockers: t("개"), waits: t("개"), s: t("초")}[unit] || unit || "";
}
