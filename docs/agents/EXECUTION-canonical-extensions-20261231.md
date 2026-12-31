# Canonical extension integration — review-only

Baseline #464 exact remote 42a7b64364a7f0df86ca456639257ec8939306d2
(tree 4274f5598fb1c6bf996715240b2cc9a3b4b294cf).
Inputs: #468 repeat 2d08f310c85907051b53c23b95b4a5294164293f
(tree c58c7405099c733d14ea1bea5a2fa74d53c41113) and #469 four-photo
b37c567da34b853e28eeb93edfc00461dd883dfc
(tree c95c914bcedc06232080bbd97deec7fcd1a12bf4, including #466).

Photo delta relative to #462 applied atop exact integrated baseline plus
repeat. Eleven non-overlap source blobs byte-identical to photo tree. Three
shared files .env.example, core/config.py, db/canonical_generation.py unioned;
sole content conflict in admission explicitly reconciled. Preserve ordinary
per-model permitted_models check, exact payload/refs and model-specific revision,
price and outbox model receipt. Add repeat_source_id fence before receipt replay,
repeat eligible only NB2 body, current protected source check under same lock as
reserve/outbox, hidden child/source lineage and immutable configured reward
snapshot. Existing same owned receipt replay survives source withdrawal.
Direct generic admit cannot consume repeat quote; repeat cannot admit ordinary
quote. Repeat availability/quote/admit HMAC and router additionally require
per-model NB2 subject allowlist. Actor allowed NB3 but not NB2 cannot repeat.
No global/batch repeat assertion.

Four finite photo profiles only: NB2, NB2.1, NB3 and Nano Banana Pro, text
1K/1:1/count1. Retain supplier-specific exact receipt recovery and no fallback;
NB2.1 GET-only missing-media recovery; NB3/Pro strict completed receipt.
No model beyond finite reviewed registry. All feature flags remain false,
empty global/model/subject allowlists, payment runtime absent. Identity schema
unchanged; MAX-only branch #467 intentionally excluded. No new migration;
single Alembic 069.

Full Ruff passes; focused actual PostgreSQL+signed ASGI/fake provider four model
and repeat, works/catalog, payments, feed, migration rehearsal: 36 passed.
No production DB, actual provider requests, user data or real payment access.
Main remains unchanged. This branch is review/CI only, never automatic deploy.
