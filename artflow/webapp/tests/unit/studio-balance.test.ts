import assert from "node:assert/strict";
import { test } from "node:test";
import { openStudioBalance, publishStudioActor, publishStudioBalance, readStudioBalance, subscribeStudioBalance, studioBalanceRevoked } from "../../src/lib/studio-balance.ts";

test("balance bridge has a stable immutable snapshot and revokes stale actor actions", () => {
  let opened = 0, updates = 0;
  const stop = subscribeStudioBalance(() => updates++);
  publishStudioBalance({ actorId: 7, credits: 12, language: "ru", open: false, onOpen: () => opened++ });
  const first = readStudioBalance()!;
  assert.equal(first, readStudioBalance()); assert.equal(Object.isFrozen(first), true);
  first.onOpen(); assert.equal(opened, 1);
  publishStudioBalance(null); first.onOpen(); assert.equal(opened, 1);
  publishStudioBalance({ actorId: 9, credits: 3, language: "en", open: false, onOpen: () => opened++ });
  first.onOpen(); assert.equal(opened, 1); readStudioBalance()!.onOpen(); assert.equal(opened, 2);
  assert.equal(updates, 3); stop(); publishStudioBalance(null); assert.equal(updates, 3);
});

test("opens the payment form only for the current actor", () => {
  let opened = 0;
  publishStudioActor(7);
  publishStudioBalance({ actorId: 7, credits: 0, language: "ru", open: false, onOpen: () => opened++ });
  assert.equal(openStudioBalance(9), false);
  assert.equal(openStudioBalance(7), true);
  assert.equal(opened, 1);
  publishStudioActor(9);
  assert.equal(openStudioBalance(7), false);
  assert.equal(opened, 1);
  publishStudioBalance(null); publishStudioActor(null);
});

test("revocation survives downgrade to the standard skin with the same actor", () => {
  const enhanced = { actorId: 7, credits: 12, language: "ru", open: false, showHeader: true, onOpen() {} };
  const standard = { ...enhanced, showHeader: false };
  assert.equal(studioBalanceRevoked(enhanced, standard), true);
  assert.equal(studioBalanceRevoked(standard, { ...standard, credits: 20 }), false);
  assert.equal(studioBalanceRevoked(standard, null), true);
  assert.equal(studioBalanceRevoked(standard, { ...standard, actorId: 8 }), true);
});
