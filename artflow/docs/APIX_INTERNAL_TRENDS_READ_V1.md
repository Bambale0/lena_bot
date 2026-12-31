# Canonical public trends — signed read-only v1

The router is absent unless both APIX_INTERNAL_LINK_ENABLED and independent
APIX_CANONICAL_TRENDS_READ_ENABLED (default false) are true at startup.
The same server HMAC, nonce, body and rate limits apply. Signed unlinked MAX
actors may browse public trends; linked banned accounts are refused.

- GET /internal/v1/trends?limit=1..50&cursor=opaque → {items:[card],next_cursor:string|null}
- GET /internal/v1/trends/{id} → card
- GET /internal/v1/trends/{id}/preview → actual local image/video file, signed,
  private/no-store. A new request re-evaluates visibility; prior copies or
  already accepted streams cannot be revoked.

Card exact keys:
- id: canonical decimal string (UserPrompt.id)
- kind: image|video
- category, category_title, title, description: public strings
- created_at: ISO datetime
- likes, uses_count: integers
- preview: null or {path:"/internal/v1/trends/{id}/preview",type:"image"|"video"}
- can_run: false

Approved, public trend and visible category only; same existing TG category
join (relation first, compatible legacy tag). If multiple malformed legacy
category tags exist, only the first matching detail-route category qualifies;
a visible second tag cannot bypass a hidden first category. Stable newest-first
cursor by created_at/id (not mutable popularity counters), domain-separated HMAC.
Only explicit projected fields are selected: no prompt_text, model/provider,
raw tags/settings, input/reference or author identifiers, external preview URL,
personalization schema, or generation/run capability. Preview uses existing
local-origin safe path and header validator (no new mirror/provider fetching);
unavailable/nonlocal preview is null and direct media route 404. Hidden or
unapproved trend and hidden category return 404 on detail/preview, absent list.
No publish, run, share, charge, upload, or payment. MAX must not substitute a
local trend ID. Physical client, staging data and production remain unverified.
