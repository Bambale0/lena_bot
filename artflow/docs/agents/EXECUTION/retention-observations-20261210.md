# APIX retention: prospective evidence (draft, no cleanup)

This is not a deploy or an apply command. No legacy timestamps or asset owners
are inferred. It adds two empty, indexed tables via migration 063. No existing
table rewrite, data backfill, FK cascade, payment/ledger/balance/financial
change, or history/result status changes. Application rollback means leave the
additive tables intact; database downgrade deliberately rejects dropping
prospective audit evidence. Future retention/reporting policy for these new
audit rows is not decided by this PR.

Both conditions must match: default-off observation flag is set **and** the
authenticated internal owner is the separately approved ID (default 0, nobody).
This runtime switch is not modified here. Other users take the unchanged path.
The flag is not an entitlement to delete or mark items removed. Invalid or missing owner scope disables capture; internal status reports only a state label, without IDs.

- New publication and withdrawal are observed behind the existing owner check
  and in the transaction that sets the public flag, including every successful
  re-publish through the normal owner-authorized repository, web feed route and
  legacy Telegram library route. Existing mirroring still follows existing
  transaction boundaries. The reviewed legacy maintenance script is not part
  of online event capture and must never be treated as evidence of coverage.
  Observed-first and observed-latest are not lifetime-first/latest outside a
  gap-free verified capture window; historic unknown stays unknown. A withdrawal
  with no earlier event never fabricates a publication. The owner-scoped
  internal read shadow surfaces counts/first/latest only and is not an endpoint.
- Two existing authenticated web media-upload paths share optional evidence.
  A scoped write uses the same miniapp path shape with a unique random suffix,
  an exclusive same-directory staged file and no-clobber publication; there is
  no cross-owner deduplication, historical association, or external fetch. The
  receipt stores the relative key, owner, producer, digest and write identity,
  not contents. There is no client success until the receipt commits. A crash
  between filesystem write and receipt commit may leave unreceipted bytes; such
  bytes remain unknown and must never be treated as eligible. This is not a
  cross-store transaction or proof of a later byte identity.
- No completion/output producer, Telegram upload, existing URL, or copied
  reference receives an ownership receipt in this slice. No path is removed
  and no lease is partially wired into runtime; a complete writer boundary is
  future work after all producer/consumer flows have compatible evidence.
  Synthetic lock/tombstone design from the shadow branch is not shipped here.

Local PostgreSQL fixture runs migration 063, exercises actual repository
publication handlers and actual authenticated upload helper with synthetic
bytes, checks owner-only first/last and unknown legacy state, injects DB audit
failure to check state rollback, and checks prior status and cost unchanged.
Release/flag activation/canary are separate and require fresh Git/host reserve,
exact independent review, lifecycle writer completeness, and proof of no
user-visible regressions. None of those authorizes a deletion pilot.
