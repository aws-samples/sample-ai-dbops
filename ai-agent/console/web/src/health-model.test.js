import test from "node:test";
import assert from "node:assert/strict";
import { healthInvestigationSymptom, healthRuleText, isReaderLagNotApplicable } from "./health-model.js";

test("reader lag is not applicable only with confirmed readerless evidence", () => {
  const row = { id: "HC-PG-REPL", status: "SKIPPED", note: "해당 없음: reader가 없는 클러스터" };
  assert.equal(isReaderLagNotApplicable(row), true);
  assert.equal(isReaderLagNotApplicable({ ...row, id: "HC-MY-REPL" }), true);
  assert.equal(isReaderLagNotApplicable({ ...row, status: "UNKNOWN" }), false);
  assert.equal(isReaderLagNotApplicable({ ...row, note: "no_data: CloudWatch 데이터포인트 없음" }), false);
  assert.equal(isReaderLagNotApplicable({ ...row, id: "HC-SS-CPU" }), false);
});

test("ratio thresholds use the same percentage unit as values without changing the baseline multiplier", () => {
  assert.equal(healthRuleText({unit:"ratio",rule:"≥ 0.8 또는 직전 1시간 평균의 3배 이상 (현재값 ≥ 0.3)"}),
    "≥ 80% 또는 직전 1시간 평균의 3배 이상 (현재값 ≥ 30%)");
  assert.equal(healthRuleText({unit:"ratio",rule:"< 0.95"}), "< 95%");
  assert.equal(healthRuleText({unit:"%",rule:"≥ 80"}), "≥ 80");
  assert.equal(healthRuleText({unit:"ratio"}), "-");
});

test("starting from a past spike preserves current zero and the reason instead of claiming current contention", () => {
  const text = healthInvestigationSymptom([
    {title:"행 잠금",status:"ABNORMAL",value:0,unit:"waits",note:"최근 15m 최악 1 (임계 >= 1), 현재 0"},
    {title:"CPU",status:"OK",value:5,unit:"%"},
  ], "2026-11-09T06:30:00Z");
  assert.match(text, /15:30:00 KST/);
  assert.match(text, /현재값 0 waits/);
  assert.match(text, /최근 15m 최악 1/);
  assert.doesNotMatch(text, /CPU/);
});
test("health start symptoms preserve unavailable data and percentage units", () => {
  const text = healthInvestigationSymptom([
    {title:"비율",status:"ABNORMAL",value:0.85,unit:"ratio",rule:"80% 이상"},
    {title:"제한",status:"ABNORMAL",value:null},
  ]);
  assert.match(text, /85%/);
  assert.match(text, /확인 불가/);
  assert.equal(healthInvestigationSymptom([]), "상태를 점검해줘");
});
