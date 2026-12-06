import assert from "node:assert/strict";
import { test } from "node:test";
import {
  CUSTOM_SUNO_PROMPT_MAX_CHARS,
  SIMPLE_SUNO_PROMPT_MAX_CHARS,
  getSunoBalanceQuote,
  getSunoPromptLimit,
  isSunoPromptWithinLimit,
} from "../../src/lib/suno-prompt.ts";

test("simple and custom Suno prompt boundaries match the provider contract", () => {
  assert.equal(SIMPLE_SUNO_PROMPT_MAX_CHARS, 500);
  assert.equal(CUSTOM_SUNO_PROMPT_MAX_CHARS, 5000);
  assert.equal(getSunoPromptLimit(false), 500);
  assert.equal(getSunoPromptLimit(true), 5000);
  assert.equal(isSunoPromptWithinLimit("x".repeat(500), false), true);
  assert.equal(isSunoPromptWithinLimit("x".repeat(501), false), false);
  assert.equal(isSunoPromptWithinLimit("x".repeat(5000), true), true);
  assert.equal(isSunoPromptWithinLimit("x".repeat(5001), true), false);
});

test("music balance quote reports exact shortfall and allows an exact balance", () => {
  assert.deepEqual(getSunoBalanceQuote(19, 20), {
    available: 19, required: 20, missing: 1, insufficient: true,
  });
  assert.deepEqual(getSunoBalanceQuote(20, 20), {
    available: 20, required: 20, missing: 0, insufficient: false,
  });
  assert.equal(getSunoBalanceQuote(undefined, 20).insufficient, false);
});
