import test from "node:test";
import assert from "node:assert/strict";
import { evidenceCautions } from "./evidence-cautions.js";

const progress = [{ sk: "PROGRESS#observed", tool: "diag___get_pg_stat_activity", phase: "verify-h1", status: "done",
  result_preview: '{"sessions":[{"usename":"workshop_loadgen","xact_seconds":191},{"usename":"workshop_loadgen","xact_seconds":278}]}' }];
const finding = (statement, evidence_for = [{ tool: "get_pg_stat_activity", tool_use_id: "observed",
  observation: "xact_seconds=191 → 278초, blocking_user=workshop_loadgen" }]) => ({
  id: "H1", statement, evidence_for,
});

test("observed 191~278 seconds cannot substantiate a 15 minute transaction statement", () => {
  const statement = "PID 12345가 커밋 전 상태로 트랜잭션을 15분 이상 열어두어 대기 체인이 생겼습니다.";
  const warnings = evidenceCautions(finding(statement), progress);
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /191~278초는 15분 이상에 못 미칩니다/);
  assert.equal(finding(statement).statement, statement);
});

test("missing account claim is cautioned only when one directly cited observation has a real user", () => {
  const statement = "실행 계정(usename)이 확인되지 않아 소유자를 알 수 없습니다.";
  assert.deepEqual(evidenceCautions(finding(statement), progress), ["연결된 관찰에는 실행 계정 workshop_loadgen 값이 있습니다"]);
  assert.deepEqual(evidenceCautions(finding(statement, [{ tool: "get_pg_stat_activity", observation: "usename=workshop_loadgen" }]), progress), [],
    "legacy related calls cannot be promoted to exact evidence");
});

test("ambiguous, unsupported and consistent claims are not annotated", () => {
  const statement = "트랜잭션을 15분 이상 열어두었습니다.";
  assert.deepEqual(evidenceCautions(finding(statement), []), []);
  assert.deepEqual(evidenceCautions(finding(statement), [{ ...finding(statement).evidence_for[0], unverified: true }]), []);
  assert.deepEqual(evidenceCautions(finding("트랜잭션을 3분 이상 열어두었습니다."), progress), []);
  assert.deepEqual(evidenceCautions(finding("최근 15분 동안 트랜잭션이 있었습니다."), progress), []);
  const mixed = [...progress, { ...progress[0], sk: "PROGRESS#another", result_preview: '{"xact_seconds":1200}' }];
  assert.deepEqual(evidenceCautions(finding(statement, [...finding(statement).evidence_for, { tool: "get_pg_stat_activity",
    tool_use_id: "another", observation: "xact_seconds=1200" }]), mixed), []);
});
