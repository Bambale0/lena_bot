# HappyWan: отдельные входы повтора и пополнение

- Baseline: `7b67835507826440e3e567457993ced4f22b848a` (main); #421 remains broader than this fix.
- Telegram feed: existing native repeat; Mini App already handles the public recipe through its authenticated remix entry. Add both buttons without changing permission checks.
- Shortages: Telegram quote branches only print text. Mini App regular composer does have a balance sheet, but the disabled HappyWan submit cannot reach it; curated repeat is an independent sheet. Website already has authenticated billing at account.html#billing.
- Reuse the current payment methods, actor checks and quote/admission. No migrations, payment creation on open, provider calls, consent changes, or automatic launch after top-up. No new sensitive logging.
- Plan: regressions (buttons, shortage CTA, deep-link open, no side effects), scoped fix, local backend/browser verification, four protected gates, production health, physical Telegram device verification recorded separately.
- Results before PR: missing keyboard action and missing Mini App button reproduced in two failing backend tests. Focused Python suite: 76 passed. Chromium mobile viewport and desktop: 24 scenarios passed with synthetic accounts, including authenticated repeat, separate checkout, closing it without losing the repeat, and no generation/payment on open. The default browser download was unavailable; local browser checks used a separate executable. Protected CI and real Telegram/iPhone remain separate.

Review follow-up: Telegram top-up is scoped to the current HappyWan intent and payment message.
It pauses authoring without clearing the draft and explicitly returns to the composer or curated repeat,
without dispatching. Unrelated public menus retain their normal reset behavior.
