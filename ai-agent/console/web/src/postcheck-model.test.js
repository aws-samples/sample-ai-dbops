import test from "node:test";
import assert from "node:assert/strict";
import { isSameMetricRecovery, postcheckRows } from "./postcheck-model.js";

const comparison = (id, outcome = "IMPROVED", after_status = "OK") => ({ id, title: id, before: 1, after: 0, outcome, after_status });
const data = (criterion, comparisons, outcome = "unclear", unverified = true) => ({ verify: { verdict: "RESOLVED",
  postcheck: { checks: [{ step_id: "S1", criterion, tool: "N/A", observed: "-", outcome, unverified }] }, comparisons } });

test("same-metric success criterion follows verified OK rechecks on screen without changing the verdict", () => {
  const input = data("HC-PG-BLOCKING, HC-PG-LONG-QUERY 헬스체크 회복",
    [comparison("HC-PG-BLOCKING"), comparison("HC-PG-LONG-QUERY")]);
  const result = postcheckRows(input);
  assert.equal(result[0].outcome, "IMPROVED");
  assert.equal(isSameMetricRecovery(result[0]), true);
  assert.equal(isSameMetricRecovery(result[1]), false);
  assert.match(result[0].actual, /같은 지표의 재점검에서 정상 확인/);
  assert.match(result[0].actual, /에이전트 확인은 미검증/);
  assert.deepEqual(result.slice(1).map((r) => r.outcome), ["IMPROVED", "IMPROVED"]);
  assert.equal(input.verify.postcheck.checks[0].outcome, "unclear");
  assert.equal(input.verify.verdict, "RESOLVED");
});

test("missing, failed, non-OK, mixed or unrelated rechecks retain the agent's unclear result", () => {
  const criterion = "HC-PG-BLOCKING, HC-PG-LONG-QUERY 헬스체크 회복";
  for (const comparisons of [[], [comparison("HC-PG-BLOCKING")],
    [comparison("HC-PG-BLOCKING"), comparison("HC-PG-LONG-QUERY", "NOT_IMPROVED", "ABNORMAL")],
    [comparison("HC-PG-BLOCKING"), comparison("HC-PG-LONG-QUERY", "IMPROVED", "UNKNOWN")],
    [comparison("HC-PG-BLOCKING"), comparison("HC-PG-OTHER")]]) {
    assert.equal(postcheckRows(data(criterion, comparisons))[0].outcome, "unclear");
    assert.equal(isSameMetricRecovery(postcheckRows(data(criterion, comparisons))[0]), false);
  }
  assert.equal(postcheckRows(data("HC-PG-BLOCKING 감소", [comparison("HC-PG-BLOCKING")]))[0].outcome, "unclear");
  assert.equal(postcheckRows(data("HC-PG-BLOCKING 회복", [comparison("HC-PG-BLOCKING")], "fail"))[0].outcome, "fail");
  assert.equal(postcheckRows(data("HC-PG-BLOCKING 회복", [comparison("HC-PG-BLOCKING")], "unclear", false))[0].outcome, "unclear");
});
