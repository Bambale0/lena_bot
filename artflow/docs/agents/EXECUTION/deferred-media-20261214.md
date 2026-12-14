# Deferred media loading — APIX, 2026-12-14

Baseline main: 3dd1b4d8b59f4fdb225581d57e22c473140b5767. Independent of winter PR #435; no winter files/assets, provider, payment, auth, database, config, or bot logic changes.

## Evidence and scope
- FeedPreview previously supplied src/poster and metadata preload as soon as cards mounted; TrendCard also supplied src and metadata preload. The existing observer only primed frames, not initial network requests. Work history supplied src with preload none, which is only a browser hint.
- Modern site and Telegram Mini App share the React surfaces. Native Telegram bot does not use a browser media element; no change to its delivery contract. Legacy/standalone bootstrap paths and existing animated home previews are intentionally unchanged.
- TrendItem has only preview_url, no distinct thumbnail field; retain canonical feed media selection and viewer/repeat behavior. Do not invent a thumbnail API or claim a reduction in original file sizes. Existing card aspect ratios, lazy images, and fallback styling are retained.
- Read root/artflow AGENTS, local systematic-debugging, test-driven-development, verification-before-completion, Bambale0/claw frontend audit, Bambale0/skills code-review, wondelai high-perf-browser and anthropics webapp-testing through connected GitHub. Local tool repository bootstrap and complete project checkout unavailable in this isolated context. No production checkout or access policy changed.

## Implementation and verification
1. RED: three new Node tests failed on exact baseline stabilizer blob 515c697f68bf73742055fd8083bcebb4bbdd7358: no registration for deferred source, no source in unsupported observer fallback, no removal handling.
2. GREEN: 3/3 tests passed after changes; isolated TypeScript compilation passed with ES2022, DOM, DOM.Iterable. Uploaded blobs match the locally tested stabilizer (6e3840335c26d6dc4d1abea11abac4ce21bc2b56) and unit tests (7871cf62973ac0ca6c564c6fd96c0f1eb3e7686e).
3. Static feed/trend/history video cards opt into deferred source assignment with preload none; 240px observer margin, existing 720px legacy behavior retained. Deferred source assignment avoids an extra load() call; decoded-frame priming retained. Removed nodes unobserved, unsupported observer fallback available. Trend card and work image decode async, failed trend media fallback.
4. Added two Playwright product regression cases (gallery and trend offscreen request gating). Browser execution not confirmed: isolated Chromium local navigation blocked by administrator. Full app build, browser WebKit/Chromium, CI and production measurements pending. No claim about measured latency, bytes saved, or production performance.
5. Review: keep original viewer and repeat URLs, no API or database changes. Browser request gating is an acceptance criterion; verify visible first frame, slow network, scroll/filter/navigation, error fallback, and site/Mini App parity in CI/QA before merge. No user-visible errors or retries silently swallowed beyond existing playback handling. Draft PR only until required gates pass.
