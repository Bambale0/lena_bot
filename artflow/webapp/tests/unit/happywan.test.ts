import test from "node:test";
import assert from "node:assert/strict";
import { decodeHappyWan, defaultHappyWan, happyWanBody, singleHappyWanPhoto } from "../../src/lib/happywan.ts";

test("text never forwards parked refs unlike PRO", () => {
  const options = { ...defaultHappyWan(), image_urls: ["https://media.example/first.jpg"] };
  assert.deepEqual(happyWanBody(options).image_urls, []);
  assert.deepEqual(happyWanBody({ ...options, scenario: "reference" }).image_urls, options.image_urls);
});

test("edit inherits duration and ratio, retains ordered and repeated source roles", () => {
  const refs = ["https://media.example/a.mp4", "https://media.example/b.mp4", "https://media.example/a.mp4"];
  const body = happyWanBody({ ...defaultHappyWan(), scenario: "edit", video_urls: refs });
  assert.equal("duration" in body, false);
  assert.equal("aspect_ratio" in body, false);
  assert.deepEqual(body.video_urls, refs);
});

test("restored drafts reject bad options or injected URLs and discard unknown fields", () => {
  const options = defaultHappyWan();
  assert.equal(decodeHappyWan({ ...options, duration: 46 }), undefined);
  assert.equal(decodeHappyWan({ ...options, image_urls: ["javascript:alert(1)"] }), undefined);
  assert.deepEqual(decodeHappyWan({ ...options, model: "alien", billing: 0 }), options);
});

test("owner photo shortcut requires precisely one completed image result", () => {
  const url = "https://apix.example/static/result.png";
  const photo = { status: "done", gen_type: "image", result_url: url, result_urls: [url] };
  assert.equal(singleHappyWanPhoto(photo), url);
  assert.equal(singleHappyWanPhoto({ ...photo, result_urls: [url, "https://apix.example/static/second.png"] }), undefined);
  assert.equal(singleHappyWanPhoto({ ...photo, gen_type: "video" }), undefined);
  assert.equal(singleHappyWanPhoto({ ...photo, status: "pending" }), undefined);
});
