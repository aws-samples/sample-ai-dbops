import test from "node:test";
import assert from "node:assert/strict";
import { resolveEvidence, observationsFor, investigationTime, investigationGaps, workflowChecks, readableObservation, observationTitle, primaryResultSection,
  displayFindings, primaryFinding, selectSummaryMetrics, summaryMetricReading, planHeadline, normalizeTool, savedMetricCalls, metricValue, metricUnit } from "./investigation-model.js";

test("final judgment downgrade appears even when verification recorded no warnings", () => {
  const data = {hypv: {workflow_checks: []}, inv: {investigation_gaps: [
    {area: "판정 검증", reason: "root cause H1 는 서로 다른 도구의 지지 증거가 2개 미만"},
    {area: "애플리케이션 식별", reason: "계정 미확인"},
  ]}};
  assert.deepEqual(workflowChecks(data), [
    "최종 판정 검사: root cause H1 는 서로 다른 도구의 지지 증거가 2개 미만",
  ]);
  assert.deepEqual(workflowChecks({}), []);
  assert.deepEqual(workflowChecks({hypv: {workflow_checks: ["a", "a"]}}), ["a"]);
});

test("MY07 summary distinguishes past-window anomaly from a current zero and does not claim recovery", () => {
  const reading = summaryMetricReading({status:"ABNORMAL",value:0,peak_15m:1,note:"최근 15m 최악 1 (임계 >= 1), 현재 0"});
  assert.deepEqual(reading, {recent:true,value:1,label:"최근 15분 최악값",status:"최근 구간 이상"});
  assert.equal(summaryMetricReading({status:"ABNORMAL",value:90,peak_15m:95,note:"임계 >= 80"}).value, 90);
  assert.equal(summaryMetricReading({status:"UNKNOWN",value:0,peak_15m:1}).status, "데이터 미확인");
  assert.equal(summaryMetricReading({status:"ABNORMAL",value:0,note:"최근 15m 최악 1"}).recent, false);
  assert.equal(summaryMetricReading({status:"ABNORMAL",value:.98,peak_15m:.8,note:"최근 15m 최악 0.8"}).value,.8);
});

const calls = [
  { sk: "PROGRESS#a", tool: "diag___get_top_sql", phase: "verify-h1", status: "done" },
  { sk: "PROGRESS#b", tool: "diag___get_top_sql", phase: "verify-h1", status: "done" },
  { sk: "PROGRESS#c", tool: "diag___get_top_sql", phase: "verify-h2", status: "done" },
];
test("legacy evidence retains ambiguity and does not mix other hypotheses", () => {
  const source = resolveEvidence({ tool: "get_top_sql" }, "H1", calls);
  assert.equal(source.kind, "related");
  assert.deepEqual(source.calls.map((p) => p.sk), ["PROGRESS#a", "PROGRESS#b"]);
  assert.equal(resolveEvidence({ tool: "get_top_sql" }, "H3", calls).kind, "missing");
});
test("explicit citations resolve one call, missing citations never fall back", () => {
  assert.equal(resolveEvidence({ tool: "get_top_sql", tool_use_id: "b" }, "H1", calls).kind, "exact");
  assert.equal(resolveEvidence({ tool: "get_top_sql", tool_use_id: "unknown" }, "H1", calls).kind, "missing");
  assert.equal(resolveEvidence({ tool: "get_pg_locks", tool_use_id: "b" }, "H1", calls).kind, "missing");
  assert.equal(resolveEvidence({ tool: "get_top_sql", tool_use_id: "b", result_ref: "different" }, "H1", calls).kind, "missing");
});
test("failed and running calls cannot become supporting source matches", () => {
  for (const extra of [{ status: "running" }, { status: "error" }, { status: "denied" }, { result_has_error: true }]) {
    assert.equal(resolveEvidence({ tool: "get_top_sql" }, "H1", [{ ...calls[0], ...extra }]).kind, "missing");
  }
});
test("workflow evidence and legacy observations remain readable without progress", () => {
  assert.equal(resolveEvidence({ tool: "HC-PG-CPU" }, "H1").kind, "context");
  const rows = observationsFor({ id: "H1", evidence_for: [{ tool: "get_top_sql", observation: "CPU 80%" }] });
  assert.equal(rows[0].observation, "CPU 80%");
  assert.equal(rows[0].id, "H1-observation-1");
  assert.equal(rows[0].source.kind, "missing");
});
test("investigation timestamp is independent of approval updates; duplicate gaps collapse", () => {
  assert.equal(investigationTime({ inv: { updated_at: "later" }, usage_by_phase: [{ phase: "judge", sk: "USAGE#judge#original" }] }), "original");
  assert.equal(investigationGaps({ inv: { investigation_gaps: [{ area: "logs", reason: "disabled" }] },
    context: { gaps: [{ area: "logs", reason: "disabled" }, { area: "metrics", reason: "missing" }] } }).length, 2);
});

test("readable observations translate labels without changing values or inventing facts", () => {
  assert.equal(readableObservation("n_dead_tup=19,984,844, autovacuum_count=0 (04:04:55Z)"),
    "추정 정리 대기 행=19,984,844, 자동 VACUUM 횟수=0 (04:04:55Z)");
  assert.equal(readableObservation("autovacuum_enabled=false"), "autovacuum_enabled=false");
  assert.equal(observationTitle({ title: "기록된 제목", tool: "get_pg_locks" }), "기록된 제목");
  assert.equal(observationTitle({ tool: "get_pg_autovacuum_status" }), "자동 정리 설정과 실행 상태");
});

test("investigation gaps remain prominent while context-only limitations stay secondary", () => {
  const rows = investigationGaps({ inv: { investigation_gaps: [{ area: "직접 조회", reason: "승인 필요" }] },
    context: { gaps: [{ area: "직접 조회", reason: "승인 필요" }, { area: "로그", reason: "미설정" }] } });
  assert.equal(rows.length, 2);
  assert.equal(rows[0].fromInvestigation, true);
  assert.equal(rows[1].fromInvestigation, undefined);
});

test("important results surface data rather than collection metadata or record counts", () => {
  const meta = { kind: "kv", items: [["sql_count", 6]] };
  const table = { kind: "table", columns: ["query", "load"], rows: [["UPDATE bloat_target", 0.71]] };
  assert.equal(primaryResultSection([meta, table]), table);
  const collection = { kind: "kv", items: [["collection_status", "OK"], ["observed_at", "now"]] };
  assert.equal(primaryResultSection([collection, table]), table);
  const facts = { kind: "kv", items: [["n_dead_tup", 19984844], ["vacuum_count", 0]] };
  assert.equal(primaryResultSection([collection, facts], "n_dead_tup=19984844"), facts);
  assert.equal(primaryResultSection([]), null);
});

test("explicit source IDs cannot cross hypothesis or follow-up session boundaries", () => {
  assert.equal(resolveEvidence({tool: "get_top_sql", tool_use_id: "c"}, "H1", calls).kind, "missing");
  assert.equal(resolveEvidence({tool: "get_top_sql", tool_use_id: "ask"}, "H1", [
    { ...calls[0], sk: "PROGRESS#ask", phase: "ask-followup" }]).kind, "missing");
  assert.equal(normalizeTool("already_observed:diag___get_pg_stat_activity"), "get_pg_stat_activity");
});

test("AAS/CPU wait categories are not mislabeled CPU utilization", () => {
  assert.equal(observationTitle({tool:"get_wait_events", observation:"CPU wait 99.9% AAS .43"}), "DB 부하와 대기 유형");
  assert.equal(observationTitle({tool:"get_cloudwatch_metrics", observation:"CPUUtilization 56.87%"}), "CPU 사용률 변화");
});

for (const scenario of ["PG CPU", "MySQL lock", "PG dead tuple"]) {
  test(`${scenario}: public findings retain stable observation references without internal candidates`, () => {
    const data = {inv: {root_cause:{hypothesis_id:"H1"}, hypotheses:[{id:"H2", status:"refuted"}],
      result_view:{schema_version:2,
        findings:[{id:"F-H1", hypothesis_id:"H1", status:"supported", role:"root_cause", statement:scenario, observation_ids:["O-a"]}],
        observations:[{id:"O-a", tool:"get_top_sql", observation:"synthetic test fact", tool_use_id:"a"}]}}};
    assert.equal(displayFindings(data).length, 1);
    assert.equal(primaryFinding(data).statement, scenario);
    assert.equal(observationsFor(primaryFinding(data), calls)[0].id, "O-a");
    assert.equal(observationsFor(primaryFinding(data), calls)[0].source.kind, "exact");
  });
}

test("summary never fills spare metric tiles with unrelated healthy or unavailable checks", () => {
  const data = {hc:{results:[
    {id:"HC-CPU", status:"ABNORMAL"}, {id:"HC-exporter", status:"OK"}, {id:"HC-unknown", status:"UNKNOWN"}]}};
  assert.deepEqual(selectSummaryMetrics(data).map((r) => r.id), ["HC-CPU"]);
  assert.deepEqual(selectSummaryMetrics({hc:{results:[{id:"HC-exporter",status:"OK"}]}}), []);
  assert.equal(primaryFinding({inv:{verdict:"data_insufficient",hypotheses:[]}}), undefined);
});

test("summary uses actual mitigation step titles instead of repeating the root cause paragraph", () => {
  assert.equal(planHeadline({summary:"long internal report", human_steps:[
    {title:"부하 일시 중지"}, {title:"쿼리 개선"}, {title:"재발 확인"}]}), "부하 일시 중지 → 쿼리 개선 · 총 3단계");
  assert.equal(planHeadline(null), "");
});

test("switching investigation data does not reuse previous findings or sources", () => {
  const first = {inv:{root_cause:{hypothesis_id:"H1"},hypotheses:[{id:"H1",status:"supported",statement:"CPU"}]}};
  const second = {inv:{verdict:"healthy",root_cause:{hypothesis_id:null},hypotheses:[]}};
  assert.equal(primaryFinding(first).statement, "CPU");
  assert.equal(primaryFinding(second), undefined);
  assert.deepEqual(displayFindings(second), []);
});

test("saved chart context excludes failed, follow-up, duplicate and non-metric calls", () => {
  const cpu = {sk:"PROGRESS#cpu",tool:"get_database_insight_metrics",phase:"verify-h1",status:"done", input:'{"metric_type":"cpu"}'};
  const data = {progress:[cpu, {...cpu,sk:"PROGRESS#duplicate"}, {...cpu,phase:"ask-later",input:'{"metric_type":"cpu","later":true}'},
    {...cpu,status:"error"}, {...cpu,tool:"get_pg_locks"}]};
  assert.deepEqual(savedMetricCalls(data).map((r) => r.sk), ["PROGRESS#cpu"]);
});

test("fraction ratios display as percentages without replacing unknown values by zero", () => {
  assert.equal(metricValue(.975, "ratio"), "97.5");
  assert.equal(metricUnit("ratio"), "%");
  assert.equal(metricValue(null, "%"), "—");
  assert.equal(metricValue(0, "%"), "0");
});
