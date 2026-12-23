import test from "node:test";
import assert from "node:assert/strict";
import { investigationStartResult } from "./start-result.js";

test("all investigation entry points reject failed starts instead of showing success", () => {
  for (const r of [null, {outcome:"REJECTED", message:"권한 없음"}, {error:"failed"}]) {
    assert.throws(() => investigationStartResult(r));
  }
});
test("started and merged investigations link to the actual safe incident ID", () => {
  const incident_id = "INC-20261109T061300Z-abcd1234";
  assert.deepEqual(investigationStartResult({incident_id,outcome:"STARTED"}), {
    href:`#/incident/${incident_id}`,type:"success",message:"조사를 시작했습니다",
  });
  assert.equal(investigationStartResult({incident_id,outcome:"MERGED"}).type, "info");
});
test("pending starts and missing IDs go to the list without claiming completion", () => {
  const result = investigationStartResult({outcome:"PENDING"});
  assert.equal(result.href, "#/investigations");
  assert.equal(result.type, "info");
  assert.equal(investigationStartResult({outcome:"MERGED"}).href, "#/investigations");
  assert.equal(investigationStartResult({incident_id:"https://example.com"}).href, "#/investigations");
});
