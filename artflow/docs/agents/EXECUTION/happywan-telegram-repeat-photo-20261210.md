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

## Entry-point verification

| Surface | Available route | Deliberate denial / remaining scope |
| --- | --- | --- |
| Telegram: ordinary expanded video | #410 live release adds native `hw:start`; native catalogue checks availability | No button when model closed |
| Telegram: photo scenario, full list, ordinary i2v group | #417 local fixtures route to a fresh native reference draft | No legacy-priced branch, not in group chat |
| Telegram: owned photo result | #417 native reference draft from own local photo plus unchanged Grok action | Missing/nonlocal original asks for a fresh upload; no foreign result import |
| Telegram: own repeat | #417 restores owned prompt, references and settings; curated owners reach Studio with ownership-bound prior slots | Hidden/foreign recipes cannot be hydrated as ordinary repeat |
| Telegram Feed/Trends | #417 exposes native own reuse or a live curated, rights-bound Studio link | Generic borrowed MP4/public author materials do not enable HappyWan; never link an unauthorized recipe |
| Modern Telegram Mini App / Studio | Existing native HappyWan picker/material uploads and owned or curated recipe re-open | Existing quick photo-result action uses general image-model picker; HappyWan quick prefill needs a separate owner-bound native import |
| Legacy Mini App / web fallback | Existing general video listing and separate dedicated HappyWan service | General image picker intentionally excludes HappyWan; broadening its modes would send inputs into the legacy route. Use dedicated Studio for HappyWan |
| Web dedicated entry and API catalogue | Existing cookie Studio, runtime catalogue, owner-scoped prepare/quote | Signed-out browser, closed model, invalid trend or foreign saved refs cannot start |

#417 changes Telegram entry points only; no physical user message sent.
Local native tests assert state and ownership without contacting Telegram, the
provider, or a billing system. Browser fixtures use test transports; production
health/revision do not substitute for a physical Telegram UI check.
