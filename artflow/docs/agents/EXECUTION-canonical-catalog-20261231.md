# Canonical catalog Stage A (read only)
Baseline exact #459 d7fe2f6. No migration or previous branch mutation.
Signed GET /internal/v1/catalog; default-off APIX_CANONICAL_CATALOG_ENABLED and
explicit catalog subjects (empty) plus linked actor. Emits only actual finite
reviewed NB2 single variant when canonical generation/worker gates, generation
subject allowlist, explicit generation model allowlist, positive active TG tariff,
and Neironych direct route all agree. Unlimited-pilot unsupported entitlement is
not advertised. Unknown configured model keys never produce catalog records.
Shared APIX_CANONICAL_GENERATION_MODEL_KEYS (default empty) also gates new quote/
admit calls; already admitted jobs continue reconciliation on model removal.
Exact DTO {revision,items}; NB2 item model_key/provider_model nano-banana-2, kind
image, contract_revision canonical-nb2-text-1k-1to1-v1, variants [{mode:text,
settings:{quality:1K,aspect_ratio:1:1,count:1},max_prompt_bytes:16000,
max_prompt_chars:null}]. Provider model only in server-to-server catalog; not
for user display. No prices in catalog; central quote is the authority.
Revision SHA256 of exact ordered items JSON, ensure_ascii=False, sort_keys=True,
separators=(",",":"), UTF-8 bytes no newline. Empty catalog has corresponding
hash of []. Active tariff changes need a new quote, not an invented price.
Raw UTF-8 max 16000 bytes is enforced by same central NB2 quote; signed serialized
request max 65536 bytes independent (escaping can enlarge). This keeps the exact
NB2 persisted ASCII-escaped body within existing cached response recovery cap
131072 even for worst-case characters, with no silent truncation.
Synthetic tests verify default-off/empty/active/unknown keys, linked/unlinked/
banned/non-pilot actor, positive route and active tariff gate, stable hash,
4000 emoji at limit retained, above raw or serialized limits rejected, plus
canonical PG admission/worker, works and identity regression. Full Ruff green.
No production media access, paid provider calls, main merge or deployment.
