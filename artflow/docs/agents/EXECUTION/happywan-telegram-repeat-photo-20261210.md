# APIX Telegram HappyWan repeat and photo entry

Baseline e350510b (#410): general video menu already uses the native HappyWan
composer. Image/animation and repeat paths still use legacy model catalogs;
HappyWan must not be added as a legacy-priced model. Native Telegram action
arguments must use the existing middleware's db_user injection.

| Step | Acceptance |
|---|---|
| 1. Diagnose | Reproduce missing buttons/state gaps with synthetic updates |
| 2. Route | Reference-mode photo and own-result copy; safely owned native repeat; rights-bound public trend only |
| 3. Check | Existing rates/quote/confirm unchanged, no private author data, no auto-start, no real provider/Telegram spend |
| 4. Review | Scoped tests + exact draft CI, no deployment below disk reserve |

No migrations, new provider, credentials, or tariff changes. Web and Mini App
already use the same backend but separately enforce asset/recipe binding.

Implemented Telegram i2v group, recommendation and expanded scenario lists;
the original photo card offers both Grok and HappyWan when open. Photo draft
starts in reference mode and carries only the authenticated owner's verified
local completed image. Missing/remote originals prompt an explicit upload.
Owned native repeat restores the exact stored HappyWan input and opens a new
quote flow, never a paid legacy repeat. A public HappyWan result only offers
owned native repeat or the existing authenticated curated Studio route after
checking a live bound recipe. No arbitrary public feed-to-HappyWan copying,
cross-model conversion or hidden author prompt/reference reuse.

Web/Mini App remain unchanged: the dedicated HappyWan Studio handles native
materials; the public catalogue intentionally marks a legacy-compatible text
mode so old UI must not be tricked into pricing image references incorrectly.
Do not describe this Telegram fix as a Web/Mini App legacy animation update.
The normal quote checks owner, durations and credits; only the separate
explicit native confirmation can invoke the existing admission flow.
