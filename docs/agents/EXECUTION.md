# APIX execution ledger

## 2026-10-26 — Seedance repeat aspect ratio and resolution

- Baseline: current `origin/main` at task start (`216e2fd7`).
- User outcome: every Seedance 2.5 repeat exposes aspect-ratio and resolution choices before launch; an explicit choice is used for quote and generation.
- Current-state audit: Telegram exact-repeat keyboards remove both controls, Mini App disables both selects, and both server paths restore the creator values over the draft.
- Safe default: when the user does not change either field, keep the creator's stored aspect ratio and resolution.
- Scope: Telegram bot and shared site/Mini App repeat surfaces; provider schema, prices, prompt privacy, references, payments, migrations, and admin settings remain unchanged.
- Test seams: Telegram keyboard/state restoration unit tests, FastAPI quote/launch test, Mini App Playwright repeat journey, focused lint/type/syntax checks.
- Steps:
  1. [x] Reproduce the missing/disabled controls and server overwrite from current code.
  2. [x] Add regression assertions for explicit aspect-ratio and resolution overrides.
  3. [x] Implement typed overrides in bot, API, and Mini App.
  4. [x] Run focused backend and frontend checks.
  5. [x] Review the final diff and record delivery evidence.
- Verification:
  - Telegram/FSM and keyboard suites: `204 passed`.
  - Feed repeat API/prelaunch/security suites: `179 passed`.
  - Web unit suite: `148 passed`; TypeScript check and production Vite build passed.
  - Playwright exact-repeat journey: `4 passed` across iPhone SE, iPhone 13, Pixel 5, and Desktop.
  - Focused Ruff, Python compileall, and `git diff --check`: passed.
- Review: no unresolved correctness, security, privacy, pricing, or compatibility findings. Invalid overrides fail before provider submission; unchanged repeats retain creator settings.
- Rollout: no migration, mutable configuration, admin, or provider-contract change. Delivery remains through the protected `main` PR and production autodeploy.

## 2026-10-25 — production trend repeat recovery

- Baseline: `8e0384f5d6885153508a184fd33ea8464d809e5d` (`origin/main`).
- User outcome: public users can stay on the selected Mini App tab and repeat every published trend with an exact server price and a retry-safe launch.
- Confirmed production failures:
  - ordinary-user polling forces the active tab back to `feed` every five seconds;
  - nine public Seedance 2.5 trends store a pricing variant as the model key;
  - 10-second 720p trends quote the 7-credit per-second rate as a flat total instead of 70 credits;
  - launch rejects the pricing variant as an unknown runtime model, then rollback-expired ORM state masks the useful rejection as HTTP 500;
  - failed pre-submit attempts leave `running` trend claims without a generation, so retries return conflict.
- Safety: no provider submission or credit charge is needed to reproduce or verify the failures. Existing public prompt text and user media stay untouched.
- Configuration decision: canonical runtime model and resolution remain separate, typed settings. Prices continue to come from active database tariffs; no price is hardcoded.
- Surfaces:
  - `site`: shares the web application and API; verify navigation and trend API behavior.
  - `mini_app`: primary affected surface; verify mobile navigation, quote, upload, launch contract and friendly errors.
  - `telegram_bot`: shares trend records/admin publishing; verify model selection only offers canonical runtime models and existing trend entry remains compatible.
- Data rollout: add an idempotent migration that converts affected trend model keys to their canonical model and preserves the resolution in trend tags. Running orphan claims with no generation are released only for the affected invalid-model trends.
- Observability: keep structured trend id/user id/failure type logging while preserving the original HTTP error; never log prompt text, init data, or media contents.
- Test seams: FastAPI route tests with provider calls mocked below the submission boundary; Playwright navigation test with controlled `/me` polling; bot admin selector unit test; migration SQL assertions.
- Acceptance criteria:
  1. Seedance 2.5, 720p, 10-second trend checkout returns `70` credits.
  2. Launch uses canonical model `bytedance/seedance-2-5` and resolution `720p`.
  3. Any pre-submit rejection releases its claim and returns the intended 4xx response, not 500.
  4. Ordinary-user polling preserves the selected tab; permission revocation still exits restricted Studio modes.
  5. Admin web and Telegram selectors cannot persist pricing-variant keys as runtime models.
  6. Existing affected production trends and their orphan claims are repaired by migration.
  7. Required local checks, GitHub gates, production autodeploy, exact-SHA host state, health and live read-only smoke checks pass.
- Progress:
  1. [x] Production evidence and root causes captured.
  2. [x] Regression tests failed for all confirmed behaviors before implementation.
  3. [x] Minimal backend, frontend, bot-admin and migration fixes implemented.
  4. [ ] Focused and full maintained checks pass.
  5. [ ] Open code review has no unresolved high-severity findings.
  6. [ ] PR merged through required checks and auto-merge.
  7. [ ] Production exact-SHA and live behavior verified.

- Local verification completed:
  - focused backend/migration suite: 34 passed, 2 PostgreSQL-only skipped;
  - web unit suite: 126 passed;
  - production frontend build and TypeScript check: passed;
  - full Playwright Mini App smoke: 340 passed; strengthened tab-refresh regression: 4 passed;
  - Ruff application check, Python compileall and provider-contract inventory: passed.
- Independent code review: no remaining P0/P1/P2 findings after the 5xx
  idempotency guard and asynchronous tab-refresh test were strengthened.
- Local full pytest note: the Windows run completed but retains pre-existing POSIX,
  Docker/Nginx-fixture and generated-site contract failures. The required Linux
  `backend-quality` gate with disposable PostgreSQL remains authoritative and pending.

### 2026-11-15 — Seedance invalid-reference preflight does not trigger paid fallback
- Baseline: origin/main at 5ab974b9.
- Observed: a Seedance 2.5 prompt named @Image2 without a matching uploaded reference; the primary local contract error triggered an unnecessary KIE fallback (which returned 402), yielding 502 at /api/v1/feed/{id}/remix.
- Fix: route SeedanceContractError as a definitive local validation error, including both primary and fallback paths. Never execute a second paid provider call for this error.
- Regression: failing test captured fallback before code change; after change the specific test and complete nearby admission/runtime/video modules passed (101 tests).
- Invariants: preserve no-double-billing guarantees, other provider fallback for real post-submission rejections, original prompt and selected media.
- Follow-up: feed user-facing reference validation and recovery of historical missing media are independent from provider routing.

## 2026-12-09 — HappyWan native Neironych adapter

- Baseline APIX main: `59446a461c2166f0767aae60e1427ecf61be7175`. Open PRs #395 and #400 concern Telegram update durability and Suno.
- Existing native WAN transport provides durable pre-submit condition, one POST, and recovery IDs. Existing Wan3 product limits, KIE standby, pricing, and media routing are model-specific.
- Neironych `ee5a1f98c54563e7c35b5bee81ef97889e759fdb` and the public catalog confirm base HappyWan. Public status returns `usage.billed_seconds` after upstream exact-use processing.
- First slice: regressions at native HTTP boundary, then strict payload and catalog admission using existing native transport. Preserve ordered photo, video and audio refs and edit-specific omissions. No fallback or automatic replay on ambiguous acceptance.
- Product wiring requires separately priced quote and wallet settlement, owned media, durable recipe restoration, UI, and end-to-end verification. No migrations, prices, runtime switches or production actions in this slice. Internal transport accepts only server-resolved URLs. Rollback: revert the feature branch change.
Local verification: missing contract reproduced on baseline; 85 focused HappyWan and Wan3 transport, routing and contract tests passed. Ruff passed for all changed Python files. Exact-head GitHub Actions and real paid smoke are release gates.

## 2026-12-09 — HappyWan APIX retail boundary

- Baseline #402 `7bd6b612`; current main `59446a46`. Published Neironych base HappyWan adapter uses one POST and a durable journal. No public catalog entry or operational retail config yet.
- Product source: HappyWan integration plan, all 1,488 user-supplied lines; APIX sets independent retail credits, no approved rates in the plan. Relevant source guides: project TDD, Claw, Release It, Webapp Testing, Open Code Review.
- Reuse APIX model-cost and generation boundaries; do not extend WAN3 limits or tariffs implicitly, and do not conflate upstream provider usage with retail costs. APIX's shared website/Mini App and text bot require parity before opening.
- First slice: tests for exact fractional reserve, invalid rates and provider settlement that never collects above the admitted amount. No production config, migration, paid request or UI changes in this slice. Follow-up: ownership probes + verified rate config, atomic intent/settlement, real surface flows and a scoped smoke.
- Operator approved APIX retail rates (480p/720p/1080p: 2/4/6 credits per billed second) after checking live adjacent WAN rates and package conversion. These are approved initial control-plane values, not the upstream RUB rate. No live model-cost rows were created or activated in this slice.
- 2026-12-09 implementation: pure Decimal retail reserve, exact usage settlement rejecting missing/malformed/excessive evidence, one complete pricing snapshot, and server-owned source validation before reserving. Preserve every reference slot; probe duplicates once. Contract deliberately excludes unverified first/end-frame, Prime, auto-duration and extend. Development uses mock provider and synthetic media. Remaining: authenticated upload creation, durable atomic wallet/intent use and result reconciliation, catalogue/control-plane setup, site/Mini App/bot workflow and no-charge staging/readback.
- Second slice: account-scoped durable intent, generation-ready marker, selected-rate revalidation under locks and atomic wallet/ledger/job commit. Proposed forward-only additive migration 060 creates only the intent table; no production migration run, pricing write, customer access switch or external submission. SQLite transaction tests cover replay/scope and tariff conflict; PostgreSQL concurrent execution still required. No runtime entry point exposes the queued marker until worker bindings exist.
- Third slice: existing common authenticated quote/launch routes admit only complete live APIX tariffs; no catalogue visibility was added. Existing video worker picks the durable ready job, persists one pre-POST identity, polls recoverably and books only verified provider billed seconds. SQLite/mocked HTTP proofs cover replay, concurrent-safety boundary, missing usage and one atomic partial refund. Public activation remains blocked on PostgreSQL concurrency, upload/content safety and actual site/Mini App/text bot/trend parity tests. No paid smoke authorization assumed.
- Fourth slice: the same dark-gated native workflow for web, Telegram Mini App and text bot. Text and PRO/editor payloads stay distinct; slot order is preserved and HTTP upload ownership is authenticated. The release migration seeds owner-approved 2/4/6 credit/second prices as database data while keeping the base model explicitly disabled. No custom existing row is overwritten. On production, verify migration revision, base disabled, 480p/720p/1080p rates, public catalogue excludes HappyWan and old video flows still work. Activation and a paid APIX smoke are separate decisions. Existing supplier smoke and the APIX-only authenticated quote readback already confirm procurement tier 3.063125/6.12625/12.2525 RUB/s and do not require a second upstream model test.
- Dark rollout keeps the authenticated personal repeat read-only and owner-only; no hidden prompt or public trend source is accepted by the new launcher before rights-aware event callbacks are implemented. The operator intends a disabled release independent of a provider test. Verify exact main deploy, retained pages, disabled HappyWan and symmetric control-plane rates before any canary; no public announcement. The protected CI loopback PostgreSQL suite additionally exercises concurrent same-intent admission and proves one balance/ledger reservation.

## 2026-12-13 — Winter decorative motion, isolated feature branch

- Baseline 10e5aaf4ed1c0da5eafe3121d3d272df19f3cdaf; user asked to handle small animations with 150 frames. Independent from opening branch. No merge/deploy. Reuse global .agents React/TDD/verification guidance from opening work.
- Initial slice: real SVG decorative foliage/ornament, snow crystals, card frost and create orbit in existing Lilac home and nav. Five-second 150-sample procedural loops, plus seam endpoint, WAAPI; actual painted frames depend on browser refresh/performance, not pre-rendered video frames. Pause offscreen/hidden, respect reduced motion. No external files or API calls; no changes to navigation or business logic.
- This is not a pixel-match or completed winter redesign. Final reference artwork/approved hero MP4, broader screens and real visual WebKit review remain open; the procedural branch artwork is illustrative, not the photoreal reference asset. Unit and build verification pending at commit.

### 2026-12-13 — Winter preview: working home and shared theme

- Baseline feature head 2c27a66995bcfc8b93c8255f1340ed541624c62d; main has since advanced to 746625f1fa4e00c511585c91f7ce15e4bcac7a34 (independent HappyWan fix; not merged here). User requests reference-match design, no merge/deploy. Reused .agents frontend-design/React and project-local TDD/verification. Scope: admitted Studio UI only; opt-in winter=1 query is an isolated visual preview, not production admission or rollout config.
- Red: two new Playwright tests failed on old branch because winter preview was missing. Green: both pass after implementation (one initially hit a malformed test fixture for trend categories; fixed only that test fixture to the documented TrendCategoryPage shape). Earlier four ordinary Studio layout/nav/workflow tests passed unchanged. Build and 186 unit tests passed during this slice; fresh checks after final CSS adjustment required.
- Winter hero independent video + real DOM copy and actions; portrait-aware positioning, paused when hidden/out of view, reduced motion uses static poster. Five bottom destinations from approved layout; retained secondary real workflows and existing profile, language, classic-exit and balance controls. Shared scoped visual tokens style generation, profile, trends, library, sheets and other Studio components. Not a pixel-perfect sign-off; missing binaries prevent full appearance verification. Existing repository vector wordmark adapted for header, not byte-identical to user JPEG.
- Media packaging: local container generated muted H.264 hero from owner clip (834x1112, 24 fps, 409 frames, 17.041667 s, 4456419 bytes). SHA256 37e5fb024f960bd532757c96217dce6fe3fa764667b9b371b5397569c822b845; poster SHA256 a0871a97ec981dd419284db25598522bcea3f64f1f19689cdc9a5cab9876b4f8. Exact opening unchanged SHA256 1ca886463523b19e8095ed749be258c234fe8cd6429bd43f43635778f336f511. Target paths artflow/webapp/public/winter/{opening.mp4,hero.mp4,hero.webp}. Asset transfer blocked: SentinelX attachment upload has no writable file_ops paths, container cannot resolve github.com, no exact matching filenames on APIX host. No permission bypass. Separate validated ZIP ready; original videos not committed. Real playback, WebKit and visual matching remain required before merging.
- No backend/auth/payment/provider changes, DB migrations or production deployment.

- Final local check: production Vite build/TypeScript passed; 186/186 unit and 6/6 focused Chromium Playwright tests passed, including original Studio regression cases. Reduced-motion explicitly disables decorative CSS transitions; verified zero active decorative animations. No real media/WebKit or pixel-match claim.



## 2026-12-13 — APIX winter opening (isolated branch, NO MERGE/DEPLOY)

- Baseline `10e5aaf4ed1c0da5eafe3121d3d272df19f3cdaf`. User approved `video_92330.mp4`, exact original only; reference: `Bambale0/ooo` OpeningGate and Playwright startup tests.
- Scope: ordinary Mini App entry, not standalone HappyWan or legacy entry. Do not change auth, billing, provider, data or navigation contracts. No separate poster, black loading screen or normal-path overlays.
- Skills inspected: global router, React best practices, TDD, verification before completion from Bambale0/.agents. User explicitly authorized global .agents instead of inaccessible root skill paths.
- Startup: early video, lazy application module, parallel bootstrap, actual ended plus committed startup settlement, final-frame hold, bounded media stall and startup failure recovery. Preserve deep-link processing before settle. No timing cap on healthy playback.
- Asset blocker: host attachment upload rejected (no writable file_ops path). Expected exact original at artflow/webapp/public/winter/opening.mp4. Do not merge or deploy this branch until binary is present and hash/real Chromium/WebKit playback are verified. No substitute.
- Regression tests use controlled media events (not decoding), fast/slow bootstrap, navigation and media failure. Verification status pending.

- First implementation commit 723f5ca: isolated startup bundle, hidden app, native video events, readiness gate. In isolated checkout: TypeScript + Vite build passed, 184/184 existing unit tests passed, 12/12 focused Chromium Playwright cases passed (four viewport profiles). Media events simulated; real MP4 decoding and WebKit remain unverified. Initial small JS entry 5.2 KB uncompressed, bootstrap chunk 475.7 KB; no claim about live latency.
- Original attachment inspected locally: SHA-256 1ca886463523b19e8095ed749be258c234fe8cd6429bd43f43635778f336f511; 14,447,601 bytes; H.264 720x1280 at 24 fps, AAC, duration 10.08 s. Preserve exact file, not a purported 4K or 7 s substitute. Added a blocking owner-asset integrity test; it is expected to fail until the file is committed. Transition now fades the final frame over the ready app rather than fading in from an empty screen. No merge/deploy.

## 2026-12-13 — Combined seasonal feature and admin rollout

- Integrated the two winter feature branches with current main 746625f1fa4e00c511585c91f7ce15e4bcac7a34. No main merge or deploy.
- Database singleton, revision-checked row lock, audited actor, strict boolean API, default disabled. Public no-store read before opening; failure returns normal Studio after bounded request. Existing explicit legacy/UX1/UX2 and standalone HappyWan excluded. Single launch snapshot governs both opening and theme. No query-string bypass. Admin uses existing confirmation/readback and permissions. Tests and migration verification pending.
- Original binary transfer still requires authorized upload; no change to SentinelX permissions. Do not mark ready until both real videos and poster are present and browser playback verified.

- Combined checks: Vite/TypeScript build passed; 186/186 frontend unit tests; 4/4 winter/admin Chromium workflows and 12/12 opening lifecycle cases over four Chromium viewport profiles; 15/15 focused backend tests including isolated SQLite persistence and audit across sessions. Alembic single head 064_winter_theme; PostgreSQL offline upgrade SQL generated successfully (no live migration). Asset integrity tests intentionally fail on missing opening/hero files; validated ZIP hashes separately. WebKit/real playback/pixel match remain unverified. No deploy.

## 2026-12-14 — Continuous hero scene and real trend catalog

- User preview feedback: eliminate half-width hero, keep actual trend previews, increase snowfall and Christmas ornaments. Full first-viewport scene with centered original portrait video, blurred ambient backdrop on wide screens, real greeting and launch controls over the scene. 24 local and 32 viewport snow particles, 5 ornaments, two decorated branches; 150-sample existing motion system, reduced-motion and pointer-event safeguards. Hidden native trend scrollbar, horizontal scrolling retained.
- Catalog remains server-backed; winter home refreshes visible trends on return with abort/actor guards, no-store and preservation of last valid response on failure. No synthetic trend URLs. Local Windows preview used demo rows; production catalog GET returned 401 unauthenticated, agent has no Docker access. Do not copy private credentials or claim a live snapshot is present.
- TDD: first decoration and trend refresh tests failed on old code; then Vite/TypeScript build passed, 186/186 frontend unit tests and 8/8 focused Chromium workflows (including 390x844 and 1280x800 geometry, real API fixture URLs, refresh and admin switch). Real video/WebKit visual verification still separate; no merge or deploy.

## 2026-12-14 — Approved raster artwork and 30 FPS media

- Baseline remote f6c0bf6, verified tree 68f0bf2. Owner approved the generated pink-neon assets and minimum 30 FPS. Keep draft PR, no merge/deploy. Reuse earlier approved .agents guidance and project TDD/verification. Isolated checkout only. Preserve existing global theme policy and real trend catalog. New raster layers use five-second 150-sample cycles; show previous decor if image loading fails; respect reduced motion and offscreen/hidden state. Generated stills are below 4K native, so 4K masters are explicitly upscaled. Existing 24 FPS owner videos require derived 30 FPS playback copies, originals preserved. Binary transfer to repo remains restricted; asset integrity tests must fail closed until files are placed.

- Red/green: two new Chromium regression tests failed before integration and passed after. Final build, 186/186 unit and 10/10 focused Chromium scenarios passed. 24 FPS originals preserved; CFR30 motion-compensated copies: opening 301 frames 720x1280, hero 511 frames 834x1112. 4K still masters upscaled, not native. Release hash gate for nine runtime files correctly fails in checkout until binary pack is placed. Real Windows playback, native 4K video and real-device sustained 30 FPS not verified. No deploy.

## 2026-12-14 — V4 binary transfer complete

- Exact V4 archive read from owner's private Drive and validated locally. All 13 media files transferred through authorized GitHub blob operations, MP4s in 500,000-byte pieces reassembled in isolated preview branch by a branch-scoped workflow (run 49294667748); SHA-256 and Git blob identities verified before commit. No SentinelX permissions changed, no main merge/deploy. Updated release gate to pin all 13 actual V4 byte lengths and SHA-256 values. Full binary files in feature tree (not chunks, not LFS pointers). V4 side landscapes, nav frost and snow texture still require UI integration and final browser verification.

- V4 integration: connected all four additional artwork files (landscape left/right, snow texture, navigation frost). Removed blurred duplicated poster background; portrait video remains centered with real scenery behind it. Retained real trend preview URLs and theme toggle. TDD: new real-asset browser test failed before V4 components, passed after. Fresh 186/186 unit, 12/12 focused Chromium workflows (including native H.264 opening progression and ended event, real hero video progress, decoded WebP assets, and mobile/desktop geometry), 6/6 backend hash/setting tests, Vite/TypeScript build passed. ffprobe verifies CFR30: opening 301 frames 720x1280, hero 511 frames 834x1112. No native 4K or native 30 FPS claim. WebKit/Windows and live backend rollout not verified, no merge/deploy.

## 2026-12-14 — Winter home uses ranked community feed

- Baseline 3dd1b4d8b59f4fdb225581d57e22c473140b5767; #435 and #437 merged, independent media lazy-load PR #441 remains separate. Current winter nav points to the admin trend catalog and groups the community feed under trends. Home reads admin templates instead of ranked community works, despite an existing authenticated `getFeed("top", limit, signal)` API and shared FeedScreen.
- User outcome: winter dock's second slot opens the real community feed; home uses the server-ranked public works, keeps preview media genuine and opens the exact work in the existing viewer. See-all opens the existing feed; its filters and trend subtab remain intact. Ordinary Studio, UX1/2, existing deep links, admin template publishing, text-bot menus, providers, balances and V4 art are unchanged. Site/Mini App share the React surface; text bot does not have this seasonal dock or home rail. No migration, new backend route or business/config change.
- Plan: (1) regression tests for dock, rank-vs-recent/trend identity, actual media, exact viewer navigation, refresh/error/empty states; (2) implement scoped ranked fetch with abort and owner isolation; (3) update winter route highlighting; (4) verify protected exact-head CI and browser journeys before merge. Reuse existing preview, feed viewer, ranking and API contract. No local browser runner available in connected mode; CI validation required before release. Skills: project-local TDD, Bambale0/claw frontend UX audit, Anthropic webapp-testing, wondelai top-design (preserve established composition).

## 2026-12-23 — Channel publication with inline repeat button
- Baseline 2d04f7de0cb1c7573944391f2687498f72cc1aa3 (#448); APIX healthy. Current bot share only returns a link; public feed and own published works share the same repository visibility. Active site and Mini App use React TypeScript; feed viewer lacks channel share. Existing bot/mini-app repeat admission, attribution and billing unchanged.
- Outcome: an explicit "Поделиться с кнопкой" entry from Telegram feed/after publishing and site/Mini App published work; Telegram channel selection, rights check for both actor and bot, private preview of canonical published media, optional caption edit, explicit confirmation/cancel and one-shot Redis claim. Channel media uses the real Telegram file_id and inline URL button; never send on stale/unpublished item or ambiguous transport outcome. For video preserve verified geometry, not an invented ratio. The existing text-only share and HappyWan repeat buttons remain. No private media publication, DB migration, price or provider change.
- APIX aiogram 3.27 supports button style, not send_rich_message. Scope is the requested button below the post; existing link-only share remains. Implement through shared channel handler and canonical mini-app repeat start link, not WebAppInfo on a channel message. Site and Mini App handoff to Telegram is required; bot-only channel chooser cannot run in browser.
- Tests: start link and token validation; authorized preview, rights checks, public media revalidation, duplicate confirmation rejection, video geometry, non-confirmed and failed/ambiguous delivery, frontend link and access restrictions. Use local TDD, verification; claw backend-integration / telegram-miniapp / release-hardening; review exact CI before merge.
- Implementation: bot /start sharefeed_, channel rights rechecked before single-use confirmation, canonical public media preview and editable caption; actual Telegram inline URL button below media, preserving exact feed ID and referral on Mini App link/registration; shared FeedScreen and TaskDetailSheet entry points.
- Verification: focused 51 Python tests and all 189 frontend unit tests passed; full Ruff, TypeScript/Vite production build and diff whitespace check passed. Includes mocked Telegram preview/send boundary and duplicate/unknown-outcome, unpublished item, rights and caption checks. No real channel post or paid generation; physical Telegram/iPhone and protected CI remain release gates. No direct production changes.

## HappyWan full prompts (2026-12-24)
- Baseline 1a6fe99e0f3253cc565acf47391edb5d92943f4b; 61 HappyWan generations in last 24h, max 4061 characters, zero over 4096. Telegram client splits may be shorter than 4096 and JS maxlength truncates pasted text/uses UTF-16; curated editor had separate 8000 limit.
- Goal: preserve prompts up to native 20000 Unicode codepoints including multipart, no accidental partial paid submission, explicit over-limit feedback, parity site/Mini App/Telegram. No price, reference, schema or provider routing change. Synthetic tests only; no paid generation.

- Implemented: conservative near-limit/UTF-16 buffering and explicit long mode; explicit final submit and overflow/retry fencing, unchanged short auto-launch; shared native cap and codepoint validation in website, Mini App and trend editor.
- Red: 4 Python tests reproduced premature partial admission and 8000-character trend rejection; TS helper import failed pre-fix. Green: 182 focused Python passed/2 skipped/18 subtests, 190 TS units, typecheck/build, focused Ruff. Local Playwright could not launch (bundled browser missing, CDN download 403); new mocked checkout E2E is part of PR for CI. No paid request.

## 2026-12-24 — Feed publication success entry point
- Baseline 80a7b15c4ab9a3bd163a1aaf336031c9070bf2b6, production confirmed. Screenshot and running code identify the missed path: gen:share / gen:share:ok in image_gen.py retains the old owner settings shortcut; #449 already adds channel sharing to other feed paths and the shared React task/feed views.
- Goal: after publishing image/video in a private Telegram chat, replace the obsolete shortcut with existing channel-share action for the exact published work, including HappyWan and derived works. Preserve confirmation, owner/reference permissions available from task detail, public visibility, referral link, navigation and existing channel rights/preview/confirmation guard. Audio/non-private not eligible. No schema, financial/config, provider, or frontend changes. Existing Mini App/web entry points already present; verify contract. No live post or paid generation.
- Steps: (1) reproduce missing callback in handler tests across photo/video/HappyWan/derived; (2) reuse channel_share_button; (3) focused tests, Ruff, protected PR CI and production check. Skills: local systematic debugging, TDD, verification; claw Telegram Mini App, wondelai clean-code, Anthropic webapp-testing (existing React entry point unchanged).
- Verified red: five missed-button assertions failed on unmodified production baseline. Green: 57 focused Python handler tests (including existing rights, preview, confirm, duplicate and ambiguous send tests); 9 existing React channel-share/selection tests; focused Ruff. Reused the existing one-shot callback without touching its private channel validation. Existing prompt privacy and publication confirmation remain, settings are still available in the author task detail. Physical Telegram and live channel sending not performed.

## 2026-12-24 — Refunded image supplier review model identity
- Production baseline 61c7e0efd51a526abc8bdec186b41078168f0b22: repeated 344 exceptions/hour for 43 already-refunded image rows (Muse and Nano Banana 3). The scheduler omits expected_model, and the legacy default allowlist rejects their upstream model identity. Relevant blobs were compared against exact production.
- Goal: use each persisted model's existing canonical transport mapping in the read-only supplier status check, preserve strict matching, and never retry paid submissions, alter customer refunds or bypass owner/task fences. Shared backend, site/Mini App/bot unchanged. No schema or config changes. Unknown model remains unresolved.
- Steps: reproduce with parameterized scheduler tests, implement explicit mapping, verify existing billing tests and adapter mismatch checks, protected PR and deploy gates. Skills: systematic-debugging, TDD, verification-before-completion, backend-integration, clean-code.

- Red: mocked HTTP GET reproduced both production model mismatch errors and erroneous acceptance of a different known model. Green: 251 focused tests passed, Ruff and diff check passed. Existing refund/late outcome identity compare-and-set preserved; no new paid POST. CI and production rollout pending.
