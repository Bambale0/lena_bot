# Unified credit shortfall recovery (2026-12-19)

Baseline: `7b67835507826440e3e567457993ced4f22b848a` (main, #445).

## User acceptance
All models and creation/repeat surfaces (site, Mini App, Telegram bot) offer the existing top-up form on a generation attempt with insufficient balance. For background quotes, expose a clearly labelled top-up action rather than repeatedly stealing focus. Do not create an invoice until the user chooses the existing plan/provider; never auto-admit a generation after payment. Retain the recipe/draft and re-quote after returning, where the flow supports continuation.

## Preflight
Production API is healthy. 45/45 published HappyWan recipes resolved in a read-only check. 16 successful prepare, 12 upload, 23 quote and 1 run requests in the preceding 21 hours; HTTP statuses do not prove a specific account's shortfall. No provider or payment outage inferred.
Current gaps: generic video price confirmation does not open top-up on insufficient quote; image/music/tools have inconsistent disabled buttons/errors; curated HappyWan only displays refresh balance. Feed and trend generic runners already expose inline configured payment plans. The landing site has independent billing controls and a separate cookie-authenticated HappyWan studio; native bot has common topup_kb but several model paths emit only a warning/alert.
Reuse studio balance owner bridge, existing shared cabinet (pending-payment guard), native payment plan keyboard and existing website billing. No tariff/provider, balance ledger, webhook, migration, or admin change. Never intercept upstream provider 402 errors indiscriminately.
Tests: exact credit-shortage classifier, UI close/requote/no auto-launch, generic model image/video and music, HappyWan feed/trend, bot keyboard/shortfall, web billing. Browser/dispatcher and required CI gates before protected release.
Steps: 1. Inventory source/preflight complete. 2. Add failing regression(s). 3. Implement scoped adapters and reuse payment entry points. 4. Review and test exact commit. 5. Protected PR/autodeploy and verify public health.

### Implementation and verification progress
- PR #446 created; common Mini App balance bridge and standard-skin support, landing payment dialog, native active plan picker, HappyWan web handoff, generic feed/trend fallback and explicit post-402 refresh implemented.
- Local regression suite 5/5, Python compile and JS parse passed. CI on 447b64cc: backend-quality, bot-navigation, provider-contracts, repeat-references, photo-prompt passed; browser checks not yet confirmed. Added final standalone late-rejection regression; rerun exact head before release.
- No ledger, database, tariff, provider or migration changes. Retained existing payment selection and no paid auto-launch. Production verification remains outstanding.
