import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { installFeedVideoStabilizer } from "../../src/lib/feed-video-stabilizer.ts";

function setup(t: TestContext, withObserver = true) {
  class ElementStub extends EventTarget {
    isConnected = true;
    querySelectorAll(_selector: string) { return []; }
  }
  class VideoStub extends ElementStub {
    static HAVE_METADATA = 1;
    static HAVE_CURRENT_DATA = 2;
    dataset: Record<string, string> = {
      apixPreviewSrc: "https://example.test/clip.mp4",
      apixPreviewPoster: "https://example.test/poster.webp",
    };
    preload = "none";
    poster = "";
    private source = "";
    sourceAssignments = 0;
    loadCalls = 0;
    readyState = 0;
    duration = Number.NaN;
    currentTime = 0;
    seeking = false;
    paused = true;
    get src() { return this.source; }
    set src(value: string) { this.source = value; this.sourceAssignments++; }
    matches(selector: string) { return selector.includes("[data-apix-preview-src]"); }
    pause() { this.paused = true; }
    load() { this.loadCalls++; }
  }
  const video = new VideoStub();
  const observers: IntersectionStub[] = [];
  class IntersectionStub {
    targets = new Set<VideoStub>();
    callback: (entries: { target: VideoStub; isIntersecting: boolean }[]) => void;
    options: IntersectionObserverInit;
    constructor(callback: IntersectionStub["callback"], options: IntersectionObserverInit) {
      this.callback = callback; this.options = options; observers.push(this);
    }
    observe(target: VideoStub) { this.targets.add(target); }
    unobserve(target: VideoStub) { this.targets.delete(target); }
    emit(target: VideoStub, isIntersecting: boolean) { this.callback([{ target, isIntersecting }]); }
  }
  let mutate: (records: { addedNodes: ElementStub[]; removedNodes: ElementStub[] }[]) => void = () => {};
  class MutationStub {
    constructor(callback: typeof mutate) { mutate = callback; }
    observe() {}
  }
  const globals: Record<string, unknown> = {
    window: {},
    document: { documentElement: new ElementStub(), querySelectorAll: (selector: string) => video.matches(selector) ? [video] : [] },
    HTMLElement: ElementStub,
    HTMLMediaElement: VideoStub,
    HTMLVideoElement: VideoStub,
    IntersectionObserver: withObserver ? IntersectionStub : undefined,
    MutationObserver: MutationStub,
  };
  const old = new Map(Object.keys(globals).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  t.after(() => {
    for (const [key, descriptor] of old) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  });
  for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  installFeedVideoStabilizer();
  return { video, observers, mutate: (records: Parameters<typeof mutate>[0]) => mutate(records) };
}

test("deferred video and poster have no source until near viewport; activation happens once without forced reload", (t) => {
  const { video, observers } = setup(t);
  const observer = observers.find(item => item.targets.has(video));
  assert.ok(observer, "deferred preview must be registered");
  assert.equal(observer.options.rootMargin, "240px 0px");
  observer.emit(video, false);
  assert.equal(video.src, "");
  assert.equal(video.poster, "");
  assert.equal(video.preload, "none");
  assert.equal(video.loadCalls, 0);
  observer.emit(video, true);
  assert.equal(video.src, video.dataset.apixPreviewSrc);
  assert.equal(video.poster, video.dataset.apixPreviewPoster);
  assert.equal(video.preload, "auto");
  assert.equal(observer.targets.has(video), false);
  observer.emit(video, true);
  assert.equal(video.sourceAssignments, 1);
  assert.equal(video.loadCalls, 0, "setting src starts native resource selection; no second forced load");
  video.duration = 8;
  video.readyState = 1;
  video.dispatchEvent(new Event("loadedmetadata"));
  assert.ok(video.currentTime > 0);
  video.readyState = 2;
  video.dispatchEvent(new Event("seeked"));
  assert.equal(video.dataset.apixFramePrimed, "1");
});

test("deferred previews still work without IntersectionObserver", (t) => {
  const { video } = setup(t, false);
  assert.equal(video.src, video.dataset.apixPreviewSrc);
  assert.equal(video.poster, video.dataset.apixPreviewPoster);
  assert.equal(video.sourceAssignments, 1);
});

test("removing an offscreen card cancels observation and queued activation", (t) => {
  const { video, observers, mutate } = setup(t);
  const observer = observers.find(item => item.targets.has(video));
  assert.ok(observer);
  video.isConnected = false;
  mutate([{ addedNodes: [], removedNodes: [video] }]);
  assert.equal(observer.targets.has(video), false);
  observer.emit(video, true);
  assert.equal(video.src, "");
  video.isConnected = true;
  mutate([{ addedNodes: [video], removedNodes: [] }]);
  assert.equal(observer.targets.has(video), true);
  observer.emit(video, true);
  assert.equal(video.src, video.dataset.apixPreviewSrc);
});
