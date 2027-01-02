# APIX server-to-server identity contract, slice 1

Disabled by default via `APIX_INTERNAL_LINK_ENABLED=false`. Enable only after migration, independent MAX client agreement, verified production ingress and secret provisioning. No browser/client calls, no shared DB, no transfer or account creation. TG serves one canonical view; no linked MAX actor may spend or receive credits in its old local wallet. Site/Mini App remain unchanged; Telegram private link command is the proof. MAX-only identity provisioning and central generation, purchase, royalty and publication writes are later slices.

## Pilot access boundary

The bridge requires a nonempty explicit `APIX_INTERNAL_LINK_PILOT_MAX_SUBJECTS` JSON list (at most 16 positive integer MAX subjects), after verified HMAC and before any replay/business records. Empty denies all actors even with a valid key. A removed subject cannot read feed, media, balance or finalize an existing link; Telegram claim/confirm also recheck the subject. Configure only approved operator test accounts. No wildcard or automatic account creation. The separate default-off `APIX_INTERNAL_LINK_ALL_MAX_ENABLED=true` explicitly opens the read/link routes to every authenticated MAX actor asserted by the trusted HMAC service, without broadening the route scope. When false the explicit list is still required. Both settings remain under operator control. This is a read/link-only slice; paid routes, royalties, publication writes and local balance transfer are absent. Disable the feature to stop the pilot; retain additive evidence and existing data.

## Authentication

HTTPS only at ingress, dedicated MAX server key IDs (`APIX_INTERNAL_MAX_KEYS` JSON mapping up to four IDs to >=32-byte secrets, rotate by provision/revoke; do not share Telegram/MAX bot tokens). Key permits only these link/read routes. MAX must derive actor from verified platform event/launch, never accept a browser-supplied actor. No client direct access. Server verifies exactly one header each: `X-APIX-Key-Id`, `X-APIX-Actor` (positive int64 decimal, no leading zero), `X-APIX-Timestamp` (unix seconds ±60), `X-APIX-Nonce` (32 lower hex CSPRNG), `X-APIX-Signature` (64 lower hex MAC). HMAC-SHA256 UTF-8 bytes:

```
apix-internal-v1
METHOD
RAW_PATH[?RAW_QUERY]
KEY_ID
ACTOR
TIMESTAMP
NONCE
BODY_SHA256
```

No trailing newline. Raw target ASCII exactly as received, method uppercase, raw body SHA256 lower hex. No body on GET; POST accepts empty body or exact `{}`. Replay evidence durable before business processing; new nonce for every retry by same actor. Conflict 409, unauthenticated 401, disabled 404, rate limit 429, no arbitrary inbound actor/owner IDs or secrets echoed. Bounded replay-window cleanup; request rate per key and actor. Scope is fixed to this link/me/feed surface only; no administrative or financial permissions.

## Endpoints

- `POST /internal/v1/links/challenges` -> 201 `{"challenge_id":"<uuid>","code":"<128-bit base64url>","expires_at":"<ISO UTC>","state":"pending_tg"}`. One active challenge per MAX actor; repeated same-actor creation returns 200 with existing status DTO and no code (if original code lost, explicitly cancel then create afresh). 10 minutes validity; persist digest only.
- Private Telegram `/link <code>` with existing authenticated Telegram account; then explicit confirmation button on same private dialog, then final MAX confirmation. Do not share the code. No auto-registration, user role or referral binding changes.
- `GET /internal/v1/links/challenges/{id}` -> `{challenge_id,state,expires_at}`, owner-only. States: pending_tg, pending_max, linked, expired, cancelled. No Telegram ID/username or other identity data.
- `POST /internal/v1/links/challenges/{id}/confirm`: owner-only after Telegram confirmation. Atomically create unique existing-user binding; repeat confirmed request returns linked, conflicting account gets generic 409. No link by phone, username or email. No unlink/rebind API.
- `POST /internal/v1/links/challenges/{id}/cancel`: owner-only unlinked challenge.
- `GET /internal/v1/me`: `{"linked":false}` or `{"linked":true,"account_id":"<stable uuid>","credits":"<decimal>","referral_balance_rub":"<decimal>"}`. No local wallet mutation.
- `GET /internal/v1/feed?limit=1..50&cursor=...`: authenticated MAX actor including unlinked. Recent public feed only, stable keyset descending created_at/id (not relevance score). Signed cursor; `{"items":[{"id":"<canonical generation id>","kind":"image|video","model":"...","created_at":"<ISO UTC>","media":[{"url":"<verified APIX public result>","type":"image|video"}],"likes":0,"shares":0,"repeat_count":0,"can_repeat":false}],"next_cursor":null}`. Media URL points only to authenticated `GET /internal/v1/feed/{generation_id}/media/{index}` (index 0–5, up to 6 verified outputs), not static or provider URLs. Revalidates current public status and same-origin local safe file, signature/MIME allowlist, no redirects; private no-store response. Unpublished/missing ->404. Omits external/absent/invalid media; no provider URLs, prompt, references, owner identifiers, private paths or source recipe. Empty page with non-null cursor may indicate filtered media, client should continue boundedly. No SSRF requests.

Error JSON `{"detail":{"code":"..."}}`; 422 also standard query validation. Migration adds tables only; never edit existing users, balances or history. Keep disabled until both sides and exact migrations tested; disable on incident without deleting mapping/audit history. Future paid admission must commit claim, debit/reserve, immutable recipe and outbox atomically; completion and fixed royalty (5 RUB to immediate source owner, not root) must not have a crash gap. Existing ordinary republication policy must be reconciled before publication writes.

### Dedicated secret configuration in production

Compose mounts only the configurable dedicated bridge directory (default current approved APIX service storage `/opt/apix-canonical-stage-494/activation/tg-bridge`) read-only at `/app/canonical-bridge`. It does not read or overwrite the primary `.env`. The optional `bridge.json` must be a regular private mode0600 file with exactly `enabled`, `all_max`, `subjects`, `keys`; missing/invalid/too broad configuration disables only the bridge, ordinary Telegram remains available. Override `APIX_INTERNAL_BRIDGE_CONFIG_DIR` for future host migration. Dedicated HMAC key only, never bot/provider/bank secrets; rotate separately and maintain per-key rate/replay protection. No secret committed.
