import test from "node:test";
import assert from "node:assert/strict";
import { formatLocalTime } from "../src/time.js";

test("job times use local time and an explicit timezone", () => {
  assert.equal(formatLocalTime(null), "-");
  const formatted = formatLocalTime("2026-12-10T15:00:00Z");
  const date = new Date("2026-12-10T15:00:00Z");
  assert.match(formatted, /2026/);
  assert.match(formatted, /\d{1,2}(?:시|:)\s*\d{1,2}/);
  assert.ok(formatted.includes(Intl.DateTimeFormat("ko-KR", { timeZoneName: "short" }).formatToParts(date).find((part) => part.type === "timeZoneName").value));
});

test("an unreadable time is shown as received instead of Invalid Date", () => {
  assert.equal(formatLocalTime("not-a-time"), "not-a-time");
  assert.equal(formatLocalTime(""), "-");
  assert.doesNotMatch(formatLocalTime("2026-13-45T99:00:00Z"), /Invalid Date/);
});