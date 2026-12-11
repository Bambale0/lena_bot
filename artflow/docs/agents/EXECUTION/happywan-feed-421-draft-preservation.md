# HappyWan feed #421 — draft preservation prerequisite

Baseline `d2be07f1a9d26d04969f4d26caab26ea93929668`. This slice fixes the #418 P2 and shared draft persistence only; public cross-owner Feed repeat remains #421, not implemented here.

## Evidence and scope
- #417 provides own and authorized curated repeat, not arbitrary public feed. #418 checks a normalized provider payload rather than the stored editor state. `happyWanBody` correctly omits parked refs in text mode; the shared `hasDraftInput` ignores native HappyWan entirely. This can both allow destructive import and discard native material-only drafts on save/reload.
- Read root/artflow AGENTS and repository `.clinerules` systematic-debugging, test-driven-development, writing-good-tests and verification-before-completion; owner clarified repository-local engineering guidance. Attempted `.agents` paths through GitHub but no matching file returned. SentinelX normal checkout writes are forbidden; isolated script-run tests are available without deployment or production data access.
- No provider, payment, catalog, migration, prices, authorization, Telegram FSM, or public feed recipe change. Keep request projection unchanged, preserve owner-scoped sessionStorage and never persist template/hidden prompts. Modern Mini App and shared editor draft storage affected; native Telegram and standalone curated Studio are separate and do not use this guard.
- RED: exact baseline `happywan.ts`, `kling4.ts`, `reference-selection.ts`, `draft-storage.ts` executed with 8 new Node tests in temporary SentinelX script workdir. 6 expected failures at hasDraftInput (parked photo/video/audio, reference/edit, changed settings); 2 controls pass. No provider calls, DB writes or project checkout changes.

## Steps
1. [x] Inspect code and review #418, record baseline, RED.
2. [x] Add regression tests and shared canonical draft-state guard; remove duplicate lossy App guard.
3. [x] Focused GREEN on exact branch source commit `393eaecfb30c6df7b07807bb7ae002753d065f22`: 12/12 passed, including 8 new regression/control cases and 4 existing HappyWan tests. Full CI, typecheck, browser, independent review still pending.
4. [ ] Verify exact merge/deploy and browser behavior before declaring release. No claim of completion for #421.

No production changes, paid generation, tariff edits, or runtime permissions changes. Public feed #421 remains open. This branch is a prerequisite, not its complete implementation.
