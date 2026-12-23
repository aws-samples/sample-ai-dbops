// 관리 상태 화면의 값 표시 (central-console/peer-web/src/format.js healthValue)
import assert from "node:assert/strict";
import test from "node:test";
import { healthValue } from "../../../../central-console/peer-web/src/format.js";

test("health values are shown in a readable unit, not as raw floats or byte counts", () => {
  assert.equal(healthValue(0.9500000000000001, "cores"), "0.95 cores");
  assert.equal(healthValue(1.93, "cores"), "1.93 cores");
  assert.equal(healthValue(3, "cores"), "3 cores");
  assert.equal(healthValue(0.5518134715025906, "ratio"), "55.2%");
  assert.equal(healthValue(7404843008, "bytes"), "6.90 GiB");
  assert.equal(healthValue(512, "bytes"), "512 bytes");
  assert.equal(healthValue(13, ""), "13");
  assert.equal(healthValue(13, undefined), "13");
});

test("a value that is not a finite number is shown as it came", () => {
  assert.equal(healthValue("Running", ""), "Running");
  assert.equal(healthValue(Number.NaN, "cores"), "NaN cores");
});
