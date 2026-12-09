# HappyWan on APIX: public trend release gate

The dark catalog release does not accept a generic video prompt_id for HappyWan. Keep that guard. This follow-up owns the curated trend path and has no access to media from private or personal history.

## Two media sources, never inferred

- Fixed material: an administrator explicitly uploads a new copy through the trend publication workflow, marks the slot fixed and attests to public recipe reuse. Store a durable object handle and attribution, not an external URL or a reader-visible presigned URL. Never auto-import from a generation, feed, or private composer, including the owner's. Public preview availability is not permission to reuse a source.
- Replacement media: the viewer explicitly supplies their own image, video or audio through account-bound upload. A typed, ordered slot requires the matching kind; owner and lifetime are validated on both quote and launch. The viewer cannot replace fixed slots. The public response exposes slot metadata and validation only, not the template or private addresses.

## Publish, prepare, quote, launch

1. Admin publishes a versioned immutable recipe (private prompt, base controls, ordered per-kind slots, fixed asset grants). Validate slot indices and provider tokens at publication. Reject unfilled fixed slots, out-of-range tokens, duplicate slot IDs, unsupported settings, and malformed grants. Changes publish a new revision; archive/revocation stops new quotes/launches.
2. Opening the public card prepares only: show expected controls and slot labels, open the editor, do not quote or generate by default. In particular do not synthesize uploads or auto-submit.
3. Quote by reconstructing the exact private recipe server-side, fetching the current version and resolving slot grants and reader assets. Probe actual duration; charge all fixed+reader video input seconds and output seconds plus live tier selection. Return a short-lived quote binding owner, trend/revision, canonical slot digest, controls, amount, and expiry.
4. Explicit launch must recheck quote binding, permissions and current tariff/metadata; archived, edited, expired, changed media or changed price rejects before debit. Use server-issued opaque intent bound to owner and revision with the existing atomic HappyWan wallet/queue transaction. No separate unlinked credit debit.
5. Delivery/settlement uses existing authenticated upstream usage. Preserve public-safe trend/revision/slot descriptors for retry and re-edit; never serialize private prompt or fixed asset URLs in history, payloads, UI, or logs.

## Must-pass regressions

- Opening/editing the card causes no paid POST, wallet entry, or queued generation.
- Fixed video remains fixed; replacement photo, video and audio retain independent order. Cross-account, expired, wrong kind, missing and forged IDs fail closed. Private and preview-only assets never become references.
- Tariff and grant/publication changes between quote and launch stop the launch. Two submissions and an ambiguous timeout create only one reserve/task.
- Both browser and Telegram Mini App flows respect their existing identity/auth boundary; display quote, duration and safe retry. An ordinary trend and other video models must not change.
- Real paid canary and public activation require the separately agreed release gate; this design is not implementation or production evidence.

## APIX integration boundaries

- Use dedicated publication tables rather than serializing recipe/grants into legacy UserPrompt tags. Keep immutable publication revisions; the existing public trend logically points to its latest revision. Fixed asset grant rows must bind a new upload's stable digest, content type, kind, issuer, upload time, and explicit attestation; a normal HappyWan upload must not be promotable by supplying a URL, path, or old reader handle.
- The only API allowed to construct a mixed worker recipe is the curated, authenticated path. Keep the existing owned-reference validator for every ordinary HappyWan path. Measure a publication file in the exact dedicated folder by scoped handle; no arbitrary URLs or expanded owner-prefix allowlist. Mint confidential supplier fetch URLs just before first dispatch using an expiring read-only capability, not a public directory listing or a web response.
- Existing Generation serializers recognize hidden_prompt. Persist that true, present only a generic safe public title/description, suppress retries that expose private fields, and keep the raw canonical worker recipe internal. A separate history reopen visits the same publication, preselecting only still-available user-owned handles and the currently permitted controls.
- Bind a quote to one server-issued UUID and re-use that UUID on network retries. Check an existing owner-bound admitted receipt before requiring an unexpired quote; an expired quote must never admit a *new* job. Use a scope-specific generation lookup, not raw prompt/media equality from browser data. During the reserve transaction, lock and recheck active publication/revision and grants alongside tariff and wallet; prior authenticated success may still be returned read-only after archival. Media URLs in the final wire payload must not change under a provider request ID after the first submit marker.
- Per-slot count/duration mismatches, archived resources, missing publication / TTL failures must fail before spend and before supplier request. Rights and effective quote failures emit only generic descriptions, not author data or file paths.

## Rollout

The implementation wires the curated Telegram and cookie-authenticated web
endpoints, authoring, immutable grants, scoped fetch, reserve, and history
reopen in a separate PR. Model Cost remains disabled from #402. Migration 061
does not enable the model or install a trend. Worker paths are covered using
mock receipts and local fixtures only. Do not market the release or turn on the
model until protected checks and exact production SHA are verified, and the
owner has agreed to the separate real-run/activation gate. The first signed
supplier GET must be checked with a synthetic asset; do not copy any customer's
private content for smoke testing.
