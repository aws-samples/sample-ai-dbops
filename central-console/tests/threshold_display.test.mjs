import assert from "node:assert/strict";
import test from "node:test";
import { fmtLocalTime, fmtRecordedTime } from "../peer-web/src/format.js";
import { identifierExample, runtimeNotice } from "../peer-web/src/thresholdDisplay.js";

const noTargets = {
  configured: true,
  state: "stopped",
  stale: false,
  last_exit: null,
  config: { targets: 0, enabled: false },
  reasons: ["자동 분석 사용이 꺼져 있습니다 (ai-trigger-rules.yaml 의 enabled: false).", "분석 대상이 없습니다. 화면에서 대상을 추가하세요."],
};

test("연결 대상이 없는 정상 대기만 정보로 분류하고 실제 실패를 숨기지 않는다", () => {
  assert.equal(runtimeNotice(noTargets)?.header, "대상 추가 대기");
  assert.equal(runtimeNotice(noTargets)?.message, "대상을 추가하면 연결합니다.");
  assert.equal(runtimeNotice({ ...noTargets, config: { targets: 1 } }), null);
  assert.equal(runtimeNotice({ ...noTargets, state: "running" }), null);
  assert.equal(runtimeNotice({ ...noTargets, stale: true }), null);
  assert.equal(runtimeNotice({ ...noTargets, last_exit: { code: 1 } }), null);
  assert.equal(runtimeNotice({ ...noTargets, reasons: [...noTargets.reasons, "워크플로 조회 실패"] }), null);
});

test("DB 엔진별 식별자 예시는 다른 엔진의 이름을 재사용하지 않는다", () => {
  assert.match(identifierExample("mysql"), /mysql/);
  assert.match(identifierExample("postgresql"), /pg/);
  assert.doesNotMatch(identifierExample("postgresql"), /mysql/);
  assert.match(identifierExample("sqlserver"), /sqlserver/);
});

test("중앙 조회의 UTC 원시는 현지 시각·시간대로 보이고 비정상 값은 그대로 보존한다", () => {
  const input = "2026-12-07T14:00:00+00:00";
  assert.equal(fmtRecordedTime(input), fmtLocalTime(input));
  assert.match(fmtRecordedTime(input), /UTC[+-]\d{2}:\d{2}\)$/);
  assert.equal(fmtRecordedTime("시각 기록 미지원"), "시각 기록 미지원");
  assert.equal(fmtRecordedTime("2026-12-07T14:00:00", "기록 없음"), "2026-12-07T14:00:00");
  assert.equal(fmtRecordedTime("", "기록 없음"), "기록 없음");
  assert.equal(fmtRecordedTime(""), "");
  assert.equal(fmtRecordedTime(null, "조회 시각 없음"), "조회 시각 없음");
});

test("실행 상태 시각은 브라우저 현지 시각·시간대·오프셋으로 표시한다", () => {
  const time = "2026-12-07T14:00:00Z";
  const formatted = fmtLocalTime(time);
  const expectedKst = "2026-12-07 23:00:00 (Asia/Seoul, UTC+09:00)";
  if (process.env.TZ === "Asia/Seoul") assert.equal(formatted, expectedKst);
  const local = new Intl.DateTimeFormat("en-GB", {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date(time));
  for (const key of ["year", "month", "day", "hour", "minute", "second"]) {
    assert.ok(formatted.includes(local.find(part => part.type === key).value), key);
  }
  assert.ok(formatted.includes(Intl.DateTimeFormat().resolvedOptions().timeZone));
  assert.match(formatted, /UTC[+-]\d{2}:\d{2}\)$/);
  assert.equal(fmtLocalTime(""), "기록 없음");
  assert.equal(fmtLocalTime("invalid"), "시각 확인 불가");
  assert.equal(fmtLocalTime("2026-12-07T14:00:00"), "시각 확인 불가");
});
