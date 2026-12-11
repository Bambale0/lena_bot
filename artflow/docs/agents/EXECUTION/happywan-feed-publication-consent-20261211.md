# HappyWan repeat from publication
Baseline 5316f5f. Production read-only: three public HappyWan posts, zero repeat grant rows. Telegram shows generic Repeat in chat regardless; the shared prepare endpoint demands a separate grant. Decision: publishing an eligible original enables repeat with viewer-owned uploads; keep prompt server-only and never copy author input URLs. Hidden, derived, malformed, withdrawn or explicitly disabled originals fail closed. Explicitly attached new publication files retain existing separate rights and revocation.
- Red: exercise the shared prepare route on a public work with no separate grant.
- Change: project published originals into the existing checked checkout, protect revision transitions, surface semantics in publish UI, and route Telegram into the same flow.
- Test: owner/readers, revoke/republish and stale checkout, stable rate, no production generation. Release via protected main and verify exact production SHA on each interface.
