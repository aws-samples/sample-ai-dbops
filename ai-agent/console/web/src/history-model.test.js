import test from "node:test";
import assert from "node:assert/strict";
import { filterInvestigations, investigationTitle, sortInvestigations } from "./history-model.js";
import { fmtTime, fmtShortTime, fmtClock, fmtTimestampValue, rel, dur } from "./format.js";

test("console times use KST with date rollover and no double offset", () => {
  assert.equal(fmtTime("2026-11-09T15:01:02Z"), "2026-11-10 00:01:02 KST");
  assert.equal(fmtTime("2026-11-10T00:01:02+09:00"), "2026-11-10 00:01:02 KST");
  assert.equal(fmtTime("2026-12-31T23:01:02Z"), "2027-01-01 08:01:02 KST");
  assert.equal(fmtTime("2026-11-09T15:00:00Z"), "2026-11-10 00:00:00 KST");
  assert.equal(fmtShortTime("2026-11-09T06:13:00Z"), "11.09 15:13 KST");
  assert.equal(fmtClock(new Date("2026-11-09T06:13:00Z")), "15:13");
  assert.equal(fmtTime("2026-11-09T06:13:00Z", {showZone:false}), "2026-11-09 15:13:00");
});

test("missing or invalid timestamps do not turn into epoch dates", () => {
  assert.equal(fmtTime(null), "-");
  assert.equal(fmtShortTime(""), "-");
  assert.equal(fmtClock(undefined), "-");
  assert.equal(fmtTime("unrecorded"), "unrecorded");
});

test("only explicit timestamp cells are converted; evidence text and ambiguous DB times stay intact", () => {
  assert.equal(fmtTimestampValue("2026-11-09T06:13:00Z"), "2026-11-09 15:13:00 KST");
  for (const text of ["2026-11-09 06:13:00", "06:13 UTC에 발생", "SELECT '2026-11-09T06:13:00Z'", "INC-20261109T061300Z-abcd1234"]) {
    assert.equal(fmtTimestampValue(text), text);
  }
  assert.equal(fmtTimestampValue(123), 123);
  assert.equal(rel("2026-11-09T06:14:26Z", "2026-11-09T06:13:00Z"), "+1m26s");
  assert.equal(dur("2026-11-09T06:13:00Z", "2026-11-09T06:14:26Z"), "1m26s");
});

const cases = [
  { incident_id: "a", target_id: "mysql-cluster", engine: "mysql", symptom: "MY07 행 잠금", status: "INVESTIGATING", started_at: "2026-11-09T06:13:00Z" },
  { incident_id: "b", target_id: "postgresql-cluster", engine: "postgresql", symptom: "CPU 급등", status: "Resolved", started_at: "2026-11-08T16:13:00Z", finished_at: "2026-11-08T16:20:00Z" },
  { incident_id: "c", target_id: "mysql-cluster", engine: "mysql", symptom: "", status: "Healthy", started_at: "2026-11-09T04:13:00Z" },
];

test("history search combines DB, symptom, status and KST date; all filters intersect", () => {
  assert.equal(investigationTitle(cases[2]), "mysql-cluster 상태 조사");
  assert.deepEqual(filterInvestigations(cases, {query:"my07 mysql 조사 중 15:13"}).map((i) => i.incident_id), ["a"]);
  assert.deepEqual(filterInvestigations(cases, {query:"2026-11-09", target:"postgresql-cluster"}).map((i) => i.incident_id), ["b"]);
  assert.equal(filterInvestigations(cases, {target:"mysql-cluster", status:"Resolved"}).length, 0);
  assert.deepEqual(filterInvestigations(cases, {query:"   "}), cases);
});

test("history is newest first, supports reverse sorting and leaves input untouched", () => {
  assert.deepEqual(sortInvestigations(cases).map((i) => i.incident_id), ["a", "c", "b"]);
  assert.deepEqual(sortInvestigations(cases, "started_at", false).map((i) => i.incident_id), ["b", "c", "a"]);
  assert.deepEqual(cases.map((i) => i.incident_id), ["a", "b", "c"]);
  assert.equal(sortInvestigations(cases, "finished_at", true)[0].incident_id, "b");
  assert.equal(sortInvestigations(cases, "finished_at", false)[0].incident_id, "b");
});
