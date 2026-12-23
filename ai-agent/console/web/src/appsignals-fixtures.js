// 테스트 전용 예시 응답 (appsignals-model.test.js, appsignals-shell.test.js). 화면 코드는 이 파일을 가져오지 않는다.
// 모양은 /api/appsignals/* 응답과 같고 값은 모두 지어낸 것이다 (실제 계정·클러스터·호스트 이름 없음).
const ENV = "eks:example-eks/shop";
const T0 = Date.parse("2026-11-18T01:00:00Z");
const minute = (i) => T0 + i * 60000;

export const TRACE_ID = "1-691bd0a4-0123456789abcdef01234567";
export const TRACE_ID_2 = "1-691bd0b9-89abcdef0123456701234567";

export const overviewOk = {
  state: "ok", cluster: "example-eks", environment_prefix: "eks:example-eks/",
  window: { start: "2026-11-18T01:00:00Z", end: "2026-11-18T02:00:00Z", minutes: 60, period_s: 60 },
  expected: [{ service: "order-api", reported: true }, { service: "inventory-service", reported: true },
    { service: "payment-service", reported: true }],
  services: [
    { service: "order-api", environment: ENV, target_id: "svc-order-api", investigable: true,
      golden: { requests: 17820, latency_p99_ms: 212.4, fault: 0, error: 3, fault_rate_pct: 0.0 },
      collected: { latency: true, fault: true, error: true },
      series: { latency_p99_ms: [[minute(0), 201.2], [minute(1), 208.9], [minute(2), 212.4]],
        requests: [[minute(0), 298], [minute(1), 301]], fault: [[minute(0), 0], [minute(1), 0]] },
      slo: { total: 2, breaching: 0 } },
    { service: "payment-service", environment: ENV, target_id: "svc-payment-service", investigable: true,
      golden: { requests: 6210, latency_p99_ms: 5012.0, fault: 1931, error: 0, fault_rate_pct: 31.09 },
      collected: { latency: true, fault: true, error: true },
      series: { latency_p99_ms: [[minute(0), 41.0], [minute(1), 5012.0]], requests: [[minute(0), 103]], fault: [[minute(0), 0], [minute(1), 61]] },
      slo: { total: 2, breaching: 1 } },
    { service: "inventory-service", environment: ENV, target_id: "svc-inventory-service", investigable: true,
      golden: { requests: 9000, latency_p99_ms: 38.0, fault: 0, error: 0, fault_rate_pct: 0.0 },
      collected: { latency: true, fault: true, error: true },
      series: { latency_p99_ms: [[minute(0), 37.1], [minute(1), 38.0]], requests: [], fault: [] },
      slo: { total: 2, breaching: 0 } },
  ],
  slo_summary: { total: 6, breaching: 1 },
  investigate_ready: true,
  errors: [],
  notes: ["트레이스는 샘플링되어 저장됩니다. 트레이스 수는 요청 수가 아닙니다."],
};

export const overviewNoCluster = {
  state: "no_cluster", services: [],
  expected: [{ service: "order-api", reported: false }, { service: "inventory-service", reported: false },
    { service: "payment-service", reported: false }],
  investigate_ready: false, errors: [], notes: [],
};

export const overviewNoServices = {
  ...overviewNoCluster, state: "no_services", cluster: "example-eks", environment_prefix: "eks:example-eks/",
  window: overviewOk.window, slo_summary: { total: 0, breaching: 0 }, investigate_ready: true,
};

// 지표 조회만 실패: 서비스는 보이고 값은 null (수집 없음). 0 이 아니다.
export const overviewPartial = {
  ...overviewOk,
  services: overviewOk.services.slice(0, 1).map((s) => ({
    ...s, golden: { requests: null, latency_p99_ms: null, fault: null, error: null, fault_rate_pct: null },
    collected: { latency: false, fault: false, error: false }, series: { latency_p99_ms: [], requests: [], fault: [] },
  })),
  errors: [{ scope: "metrics", error: "GetMetricData: ThrottlingException" }],
};

export const serviceDetail = {
  service: { service: "order-api", environment: ENV, target_id: "svc-order-api", investigable: true },
  window: overviewOk.window,
  operations: [
    { operation: "POST /orders", requests: 6210, latency_p99_ms: 240.1, fault: 0, error: 0,
      series: { latency_p99_ms: [[minute(0), 231.0], [minute(1), 240.1]], fault: [[minute(0), 0]] } },
    { operation: "GET /health", requests: 720, latency_p99_ms: null, fault: null, error: null, series: { latency_p99_ms: [], fault: [] } },
  ],
  dependencies: [
    { operation: "POST /orders", remote_type: "service", remote_name: "payment-service", remote_operation: "POST /payments",
      calls: 6210, latency_p99_ms: 38.0, fault: 0 },
    { operation: "POST /orders", remote_type: "database", remote_name: "example-mysql-cluster.rds", remote_operation: "UPDATE",
      calls: 12420, latency_p99_ms: 9.3, fault: 0 },
  ],
  dependents: [],
  map: {
    nodes: [{ id: "order-api", kind: "service" }, { id: "payment-service", kind: "service" },
      { id: "example-mysql-cluster.rds", kind: "database" }],
    edges: [{ from: "order-api", to: "payment-service", calls: 6210, fault: 0 },
      { from: "order-api", to: "example-mysql-cluster.rds", calls: 12420, fault: 0 }],
  },
  slos: [{ name: "example-order-api-latency", operation: "POST /orders", kind: "latency", goal_pct: 99.0, attainment_pct: 99.6,
    status: "OK", budget_remaining_pct: 61.0 }],
  errors: [],
};

export const healthSignal = {
  service: "order-api", target_id: "svc-order-api", observed_at: "2026-11-18T02:00:05Z", since: "2026-11-18T01:52:00Z",
  checks: [
    { id: "HC-APP-FAULT-RATE", title: "5xx 장애 비율", unit: "ratio", kind: "cloudwatch", rule: "≥ 0.05", threshold: 0.05,
      status: "ABNORMAL", value: 0.31, baseline_1h: 0.0, peak: 0.36, note: "임계 >= 0.05",
      points: [[minute(52), 0.0], [minute(53), 0.28], [minute(54), 0.31]] },
    { id: "HC-APP-LATENCY-P99", title: "p99 지연", unit: "ms", kind: "cloudwatch", rule: "≥ 1,000", threshold: 1000,
      status: "ABNORMAL", value: 5012, baseline_1h: 210, peak: 5020, note: "임계 >= 1000",
      points: [[minute(52), 212], [minute(53), 4980], [minute(54), 5012]] },
    { id: "HC-APP-REQUESTS", title: "요청 수", unit: "count", kind: "cloudwatch", rule: "< 1", threshold: 1,
      status: "OK", value: 298, baseline_1h: 300, peak: 301, note: "", points: [[minute(52), 300], [minute(53), 298]] },
    { id: "HC-APP-ERROR", title: "4xx 오류", unit: "count", kind: "cloudwatch", rule: "≥ 50", threshold: 50,
      status: "UNKNOWN", value: null, baseline_1h: null, peak: null, note: "데이터 없음", points: [] },
  ],
  counts: { ABNORMAL: 2, OK: 1, UNKNOWN: 1 },
  signal: true,
};

export const healthQuiet = {
  ...healthSignal, signal: false, counts: { ABNORMAL: 0, OK: 3, UNKNOWN: 1 },
  checks: healthSignal.checks.map((c) => (c.status === "ABNORMAL" ? { ...c, status: "OK", value: c.baseline_1h, peak: c.baseline_1h } : c)),
};

export const slosOk = {
  state: "ok",
  slos: [
    { name: "example-order-api-latency", service: "order-api", operation: "POST /orders", kind: "latency", threshold: 1000, unit: "ms",
      goal_pct: 99.0, interval: "rolling 1d", attainment_pct: 99.6, status: "OK", budget_remaining_pct: 61.0 },
    { name: "example-payment-service-availability", service: "payment-service", operation: "POST /payments", kind: "availability",
      threshold: null, unit: null, goal_pct: 99.9, interval: "rolling 1d", attainment_pct: 68.9, status: "BREACHED", budget_remaining_pct: 0.0 },
    { name: "example-inventory-service-latency", service: "inventory-service", operation: "POST /reserve", kind: "latency", threshold: 1000,
      unit: "ms", goal_pct: 99.0, interval: "rolling 1d", attainment_pct: null, status: "INSUFFICIENT_DATA", budget_remaining_pct: null },
  ],
  errors: [],
};
export const slosNone = { state: "none", slos: [], errors: [] };

export const tracesFault = {
  service: "order-api", window: { start: "2026-11-18T01:30:00Z", end: "2026-11-18T02:00:00Z", minutes: 30 },
  filter: "fault", sampled: true, counts: { scanned: 212, fault: 37, error: 2 }, scan_complete: true,
  traces: [
    { trace_id: TRACE_ID, start_time: "2026-11-18T01:53:12Z", duration_ms: 5012,
      http: { method: "POST", status: 502, path: "/orders" }, fault: true, error: false,
      root_cause: { kind: "fault", service: "payment-service", path: "order-api > payment-service",
        exception: "RequestError: Timeout: Request failed to complete in 5000ms" } },
    { trace_id: TRACE_ID_2, start_time: "2026-11-18T01:54:40Z", duration_ms: 44, http: { method: "GET", status: 404, path: "/products/x" },
      fault: false, error: true, root_cause: null },
  ],
};
export const tracesEmpty = { ...tracesFault, counts: { scanned: 0, fault: 0, error: 0 }, traces: [] };

export const traceDetail = {
  trace_id: TRACE_ID, duration_ms: 5012, truncated: false,
  spans: [
    { id: "s1", parent: null, depth: 0, service: "order-api", name: "POST /orders", kind: "server", start_offset_ms: 0, duration_ms: 5012,
      fault: true, error: false, http_status: 502, sql: null, exception: null },
    { id: "s2", parent: "s1", depth: 1, service: "order-api", name: "example-mysql-cluster.rds", kind: "db", start_offset_ms: 12, duration_ms: 9,
      fault: false, error: false, http_status: null, sql: "INSERT INTO orders …", exception: null },
    { id: "s4", parent: "s1", depth: 1, service: "order-api", name: "payment-service:8080", kind: "client", start_offset_ms: 31, duration_ms: 4978,
      fault: true, error: false, http_status: 500, sql: null, exception: null },
    { id: "s5", parent: "s4", depth: 2, service: "payment-service", name: "POST /payments", kind: "server", start_offset_ms: 33, duration_ms: 4975,
      fault: true, error: false, http_status: 500, sql: null, exception: null },
    { id: "s6", parent: "s5", depth: 3, service: "payment-service", name: "example-sqlserver.rds", kind: "db", start_offset_ms: 36, duration_ms: 4969,
      fault: true, error: false, http_status: null, sql: "UPDATE accounts SET balance = balance + @amount …", exception: "RequestError: Timeout …" },
  ],
};

// ── 인시던트 (Journal 을 읽은 /api/incidents/<id> 응답 모양) ──
export const dbIncident = {
  incident_id: "INC-20261117T023456Z-abcdef12",
  meta: { status: "Recommendation only", started_at: "2026-11-17T02:34:56Z", finished_at: "2026-11-17T02:41:10Z",
    signal: { symptom: "쿼리 응답이 느려졌습니다", source: "console", requested_by: "role/example-operator", received_at: "2026-11-17T02:34:56Z" },
    target: { target_id: "example-postgresql-cluster", engine: "postgresql", engine_version: "16.4",
      writer_instance: "example-postgresql-instance-1", grade: "gold" } },
  steps: [{ sk: "STEP#2026-11-17T02:35:00Z#intake", step: "intake" }, { sk: "STEP#2026-11-17T02:35:20Z#context", step: "context" }],
  signals: [], steering: [], chats: [], usage_by_phase: [],
  context: {
    updated_at: "2026-11-17T02:35:20Z",
    topology: { instances: { "example-postgresql-instance-1": { role: "writer", class: "db.r6g.large", az: "ap-northeast-2a" },
      "example-postgresql-instance-2": { role: "reader", class: "db.r6g.large", az: "ap-northeast-2c" } } },
    recent_changes: [{ at: "2026-11-17T01:10:00Z", source: "CloudTrail", detail: "ModifyDBParameterGroup" }],
    alarms: [{ name: "example-cpu-high", state: "ALARM" }, { name: "example-connections", state: "OK" }],
    past_incidents: [{ incident_id: "INC-20261110T010101Z-0123abcd", started_at: "2026-11-10T01:01:01Z", status: "Resolved",
      findings: [{ case_id: "PG-TS-001" }] }],
    runtime_clients: [], gaps: [{ area: "Performance Insights", reason: "꺼져 있음" }], window: { changes_hours: 24, past_days: 30 },
  },
  progress: [
    { pk: "INC-20261117T023456Z-abcdef12", sk: "PROGRESS#tooluse_db1", tool: "diag___get_pg_stat_activity", phase: "investigate", status: "done",
      started_at: "2026-11-17T02:36:00Z", ended_at: "2026-11-17T02:36:02Z", at: "2026-11-17T02:36:00Z", input: "{\"limit\": 20}",
      result_preview: "{\"sessions\": []}" },
    { pk: "INC-20261117T023456Z-abcdef12", sk: "PROGRESS#tooluse_db2", tool: "diag___get_cloudwatch_metric", phase: "investigate", status: "error",
      started_at: "2026-11-17T02:36:05Z", ended_at: "2026-11-17T02:36:06Z", at: "2026-11-17T02:36:05Z", input: "{}", error: "timeout" },
  ],
};

export const appTarget = {
  target_id: "svc-order-api", engine: "application", service: "order-api", environment: ENV, namespace: "shop", grade: "gold",
  depends_on: ["inventory-service", "payment-service"], stores: ["Aurora MySQL (database shop)", "Valkey (keys product:*)"], role: "service",
};

export const appIncident = {
  incident_id: "INC-20261118T015700Z-1a2b3c4d",
  meta: { status: "Recommendation only", started_at: "2026-11-18T01:57:00Z", finished_at: "2026-11-18T02:03:30Z",
    signal: { symptom: "주문 API(order-api)에서 오류와 응답 지연이 늘었습니다", source: "console", requested_by: "operator", received_at: "2026-11-18T01:57:00Z" },
    target: appTarget },
  steps: [{ sk: "STEP#2026-11-18T01:57:02Z#intake", step: "intake" }, { sk: "STEP#2026-11-18T01:57:10Z#context", step: "context" }],
  signals: [], steering: [], chats: [], usage_by_phase: [],
  context: {
    updated_at: "2026-11-18T01:57:10Z",
    topology: { kind: "app_service", service: "order-api", environment: ENV,
      declared_dependencies: ["inventory-service", "payment-service"],
      declared_stores: ["Aurora MySQL (database shop)", "Valkey (keys product:*)"],
      note: "declared in app_services.json, not measured; confirm with a tool before citing" },
    runtime_clients: [], recent_changes: [], alarms: [], past_incidents: [],
    gaps: [{ area: "application change events", reason: "not collected by the workflow; use appsignals___list_change_events" }],
    window: { changes_hours: 0, past_days: 30 },
  },
  progress: [
    { pk: "INC-20261118T015700Z-1a2b3c4d", sk: "PROGRESS#tooluse_a1", tool: "appsignals___find_traces", phase: "hypothesize", status: "done",
      started_at: "2026-11-18T01:57:20Z", ended_at: "2026-11-18T01:57:24Z", at: "2026-11-18T01:57:20Z",
      input: "{\"service_name\": \"order-api\", \"has_fault\": true}", result_preview: `{"service_name":"order-api","traces":[{"trace_id":"${TRACE_ID}"}]}` },
    { pk: "INC-20261118T015700Z-1a2b3c4d", sk: "PROGRESS#tooluse_a2", tool: "appsignals___get_xray_trace", phase: "verify-h1", status: "done",
      started_at: "2026-11-18T01:58:00Z", ended_at: "2026-11-18T01:58:01Z", at: "2026-11-18T01:58:00Z",
      input: `{"trace_ids": "${TRACE_ID}"}`, result_preview: `{"traces":[{"trace_id":"${TRACE_ID}","duration_s":5.012}]}` },
    { pk: "INC-20261118T015700Z-1a2b3c4d", sk: "PROGRESS#tooluse_a3", tool: "appsignals___query_service_metrics", phase: "verify-h1", status: "done",
      started_at: "2026-11-18T01:58:05Z", ended_at: "2026-11-18T01:58:06Z", at: "2026-11-18T01:58:05Z",
      input: "{\"service_name\": \"payment-service\", \"metric_name\": \"Fault\"}", result_preview: "Recent Values:\n11/18 01:53 61" },
    { pk: "INC-20261118T015700Z-1a2b3c4d", sk: "PROGRESS#tooluse_a4", tool: "appsignals___query_service_metrics", phase: "verify-h1", status: "done",
      started_at: "2026-11-18T01:58:08Z", ended_at: "2026-11-18T01:58:09Z", at: "2026-11-18T01:58:08Z",
      input: "{\"service_name\": \"other-service\"}", result_preview: "APPSIGNALS_TOOL_ERROR: service is outside the allowed environments" },
  ],
  inv: {
    verdict: "root_cause_found", root_cause: { hypothesis_id: "H1" }, symptom_summary: "order-api 5xx 와 지연 증가",
    recommendations: [
      { action_id: null, title: "payment-service 의 SQL Server 잠금 확인", detail: "해당 DB 대상으로 DB 조사를 시작해 차단 세션을 확인합니다.", risk: "LOW", requires_approval: true },
    ],
  },
};
