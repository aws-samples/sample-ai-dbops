import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import assert from "node:assert/strict";

const src = dirname(fileURLToPath(import.meta.url));
const text = (file) => readFileSync(join(src, file), "utf8");

test("restart navigation only prefills forms; explicit submit still owns both POST calls", () => {
  const incident = text("pages/Incident.jsx");
  const app = text("App.jsx");
  const db = text("pages/TargetHealth.jsx");
  const service = text("components/appsignals/ServiceDetail.jsx");
  const appsignals = text("pages/AppSignals.jsx");
  assert.match(incident, /meta\.status === "Data insufficient" && !live/);
  assert.match(incident, /<Button href=\{startHref\}>\{tr\("다시 조사 시작"\)\}<\/Button>/);
  assert.match(app, /<TargetHealth[^\n]*openStartForm=\{route\.hash\.endsWith\("\?start=1"\)\}/);
  assert.match(appsignals, /<ServiceTab[^\n]*openStartForm=\{route\.hash\.endsWith\("\?start=1"\)\}/);
  for (const [source, target] of [[db, "targetId"], [service, "name"]]) {
    assert.match(source, /if \(!openStartForm\) \{/);
    assert.match(source, new RegExp(`openedFor !== ${target}`));
    assert.ok(source.includes(`setOpenedFor(${target})`));
    assert.match(source, /setAsking\(true\)/);
    assert.match(source, /onClick=\{(?:start|submit)\}>\{t\("조사 시작"\)\}<\/Button>/);
  }
  assert.match(db, /const start = async \(\) => \{[\s\S]*?method: "POST"/);
  assert.match(service, /const submit = async \(\) => \{[\s\S]*?onInvestigate\?\.\(svc\.service, symptom\)/);
  assert.match(appsignals, /const start = useCallback\(async \(service, symptom\) => \{[\s\S]*?method: "POST"/);
});
