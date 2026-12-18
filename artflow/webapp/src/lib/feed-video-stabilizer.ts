const FEED_VIDEO_SELECTOR = 'video[preload="metadata"]:not([controls]):not([autoplay]):not([data-apix-home-preview])';
// Only static cards opt in; their URLs are not browser resource attributes until activation.
const DEFERRED_VIDEO_SELECTOR = 'video[data-apix-preview-src]:not([controls]):not([autoplay])';
const PREVIEW_SELECTOR = `${FEED_VIDEO_SELECTOR}, ${DEFERRED_VIDEO_SELECTOR}`;
const PRIME_TIME_SECONDS = 0.08;

const registered = new WeakSet<HTMLVideoElement>();

function primeVideoFrame(video: HTMLVideoElement): void {
  if (video.dataset.apixFramePrimed === "1") return;
  if (!Number.isFinite(video.duration) || video.duration <= 0) return;

  if (video.dataset.apixFrameSeekRequested === "1") {
    if (video.seeking || video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA) return;
    video.dataset.apixFramePrimed = "1";
    video.pause();
    return;
  }

  const target = Math.min(PRIME_TIME_SECONDS, Math.max(0.01, video.duration / 100));
  try {
    video.currentTime = target;
    // Assigning currentTime requests a seek; it does not confirm a decoded frame.
    video.dataset.apixFrameSeekRequested = "1";
    video.pause();
  } catch {
    // Some WebViews reject seeking until the first media data arrives.
  }
}

function activateVideo(video: HTMLVideoElement): void {
  if (video.dataset.apixPreviewActive === "1") return;
  video.dataset.apixPreviewActive = "1";
  video.preload = "auto";

  const prime = () => primeVideoFrame(video);
  const resetFrame = () => {
    delete video.dataset.apixFramePrimed;
    delete video.dataset.apixFrameSeekRequested;
  };
  video.addEventListener("emptied", resetFrame, { passive: true });
  video.addEventListener("loadedmetadata", prime, { passive: true });
  video.addEventListener("loadeddata", prime, { passive: true });
  video.addEventListener("canplay", prime, { passive: true });
  video.addEventListener("seeked", prime, { passive: true });

  const deferredSrc = video.dataset.apixPreviewSrc;
  if (deferredSrc) {
    const poster = video.dataset.apixPreviewPoster;
    if (poster) video.poster = poster;
    // Assigning src already initiates native resource selection. Do not reload it twice.
    video.src = deferredSrc;
    return;
  }

  // Reload before seeking: load() discards the old resource's playback position.
  try {
    video.load();
  } catch {
    // The browser can still load the existing src normally.
  }
  if (video.readyState >= HTMLMediaElement.HAVE_METADATA) prime();
}

function registerVideo(video: HTMLVideoElement, observer: IntersectionObserver | null): void {
  if (registered.has(video)) return;
  registered.add(video);

  if (observer) observer.observe(video);
  else activateVideo(video);
}

export function installFeedVideoStabilizer(): void {
  if (typeof window === "undefined" || typeof document === "undefined") return;

  function createObserver(options: IntersectionObserverInit): IntersectionObserver | null {
    if (typeof IntersectionObserver !== "function") return null;
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          const video = entry.target as HTMLVideoElement;
          observer.unobserve(video);
          if (video.isConnected === false) continue;
          activateVideo(video);
        }
      },
      options,
    );
    return observer;
  }

  // Preserve the established WebKit frame-priming window for legacy previews.
  const intersection = createObserver({ root: null, rootMargin: "720px 0px", threshold: 0 });
  const deferredIntersection = createObserver({ root: null, rootMargin: "240px 0px", threshold: 0 });
  const visit = (root: ParentNode, callback: (video: HTMLVideoElement) => void) => {
    if (root instanceof HTMLVideoElement && root.matches(PREVIEW_SELECTOR)) callback(root);
    root.querySelectorAll(PREVIEW_SELECTOR).forEach(node => callback(node as HTMLVideoElement));
  };
  const scan = (root: ParentNode) => visit(root, video => {
    registerVideo(video, video.dataset.apixPreviewSrc ? deferredIntersection : intersection);
  });

  scan(document);

  const mutations = new MutationObserver((records) => {
    for (const record of records) {
      for (const node of record.removedNodes) {
        if (node instanceof HTMLElement) visit(node, video => {
          if (video.isConnected) return;
          intersection?.unobserve(video);
          deferredIntersection?.unobserve(video);
          registered.delete(video);
        });
      }
      for (const node of record.addedNodes) {
        if (node instanceof HTMLElement) scan(node);
      }
    }
  });
  mutations.observe(document.documentElement, { childList: true, subtree: true });
}
