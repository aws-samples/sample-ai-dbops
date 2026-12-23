import test from "node:test";
import assert from "node:assert/strict";
import { clearFieldErrors } from "../src/field-errors.js";

test("selecting valid EKS options removes stale messages without hiding unrelated missing fields", () => {
  const errors = ["eks.version", "eks.node_instance_type", "eks.vpc_id", "eks.subnet_ids", "databases"].map((field) => ({ field, message: "required" }));
  const options = clearFieldErrors(errors, "eks.version", "eks.node_instance_type");
  assert.deepEqual(options.map((e) => e.field), ["eks.vpc_id", "eks.subnet_ids", "databases"]);
  const network = clearFieldErrors(options, "eks.vpc_id", "eks.subnet_ids");
  assert.deepEqual(network.map((e) => e.field), ["databases"]);
  assert.equal(errors.length, 5);
});

test("changing a parent clears nested stale errors but preserves similarly named fields", () => {
  const errors = ["eks.subnet_ids[0]", "eks.subnet_ids[1]", "eks.subnet_ids_extra", "eks.node_count"].map((field) => ({ field }));
  assert.deepEqual(clearFieldErrors(errors, "eks.subnet_ids").map((e) => e.field),
    ["eks.subnet_ids_extra", "eks.node_count"]);
});

test("editing a DB field clears its aggregate error while keeping other DB and secret errors", () => {
  const errors = ["databases", "databases[0].username", "databases[0].secret_arn", "databases[1].username"].map((field) => ({ field }));
  assert.deepEqual(clearFieldErrors(errors, "databases[0].username").map((e) => e.field),
    ["databases[0].secret_arn", "databases[1].username"]);
});
