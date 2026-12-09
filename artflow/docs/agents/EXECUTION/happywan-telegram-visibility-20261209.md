# HappyWan — Telegram video menu (2026-12-09)

- Baseline production and PR base: `3695c3f6c0aa46363a012a13915dd89f63020b0e`. HappyWan is active and visible in the ordinary API video catalogue with 2/4/6 credits per second; no tariff/config change needed.
- Reproduced with the deployed router and a synthetic non-admin callback, with Telegram output intercepted: `video_wizard_v2` precedes `video_gen` for `menu:video`; the former has no HappyWan row. The registered private `/happywan` route still works as the direct entry but is not in the autocomplete command list.
- Scope: prepend the existing guarded `hw:start` row to the actual wizard home and manual chooser. Reuse the shared availability rule and the original composer callback; no provider, payment, menu command registration, startup, migrations or admin changes. Explicitly Telegram-only; Mini App and web keep the existing catalogue and composer.
- Acceptance: ordinary user sees one row when open and none when unavailable; existing wizard links remain. Test the actual rendering handlers, then exact CI and protected deploy; verify the ordinary live keyboard with synthetic read-only instrumentation, no sends or generation.
- Evidence: pre-fix deployed handler omitted the row and the local advanced-handler regression failed because it did not consult the guard. Protected production deploy remains subject to ordinary disk preflight; do not lower or bypass that guard.

- Independent review found group wizard screens can be opened even though `hw:start` only accepts private chats. Private chat is now a prerequisite before querying availability; supergroup regressions cover both menus and leave the existing callback restriction intact.
