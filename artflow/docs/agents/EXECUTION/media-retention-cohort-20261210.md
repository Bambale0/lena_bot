# APIX one-time retention cohort: isolated draft, no production apply

Authorized business cutoff: strictly before 2026-09-09 22:35:45 UTC (three
calendar months). Consent includes removing confirmed old media from personal
history, not touching any credits/ledgers, misreporting successful jobs, or
retiring assets protected by a current reference. It is not a recurring policy.

## Observation and limits

Initial cutoff upper bound: 40,488 regular single-link files, 100,135,841,792 B
allocated, with both mtime and ctime strictly old. This is not a deletion list or
proof of ownership. Positive exact-path matches from one read-only PG snapshot
include 1,872 canonical paid outputs on old-generation feed posts, 14,668 other
history outputs, 4,318 generation/session/voice input references, and 16
trend/recipe references by mutually exclusive priority buckets. 19,614 files
(15,148,519,424 B) remain unclassified; absence of a match is not orphan proof.
There were 1,982 public posts whose **generation** was old, including 990
already used as repeat sources; that is not their publication age. Existing
`share_to_feed` can rewrite the personal history result URL to the same mirror.
No trustworthy historical publication or republish timestamp is persisted.
Neither old feed visibility nor no extra exact link makes a file feed-only.

The positively identified old preview family tops out at 10,666 files and
438,288,384 B, provided follow-up exact DB/url alias checks do not exclude more.
A current original determines each matching name from size/quality and mtime
digest. Preview deletion still causes stale cached URLs to fail and cold
re-encoding to increase CPU. No production manifest or active deletion cohorts.

No separate data or off-site mount was observed. No APIX-isolated independently
restore-tested backup for these bytes is verified. Don't treat another project's
object store, provider URL, single-disk directory or database dump as recovery.
Only an independently verified identically scoped, encrypted, separate storage
and a restore sample could provide a later rollback. The user's accepted
irreversibility is an operational decision, not a way around missing fencing.

## Admission: an exact logical work, not an arbitrary age sweep

1. Read-only collector binds exact service/source and actual mount ID plus device;
   check POSIX dirfd walks with no symlink or cross-mount, regular nlink=1, unique
   identity by inode, positive size and allocated bytes. Output absolute paths
   and customer identifiers nowhere. Detached directories and file replacement
   must fail closed. No comparison on mtime alone.
2. Require trusted terminal generation completion plus server write provenance
   for output. For uploaded refs, require immutable server upload receipt;
   legacy path-only refs have no such proof. For a live feed item require
   verified publication/republish and terminal write; do not infer publication
   from the generation or media ctime. Preview needs current reproducible
   source/path/digest and corroborated birth. Unknown fields and contradictory
   timestamps exclude the entire logical work.
3. Build closed reverse-reference edges from typed database relations, generation
   result/input URLs, image sessions, prompts and all revisions/assets, voice,
   Telegram/media mirror and active job state. Normalize only verified local
   aliases including escaping and query/fragment; remote/cloud canonical items,
   unknown origins, favourites/pinned, active or newer uses, templates and
   trends are protected. Unregistered browser-only references and legacy URL
   aliases need positive ownership and a known consumer rule; missing coverage
   is not harmless. All siblings/direct links of one history result retire
   together or none. DB and filesystem snapshots are read-only and report redacted
   aggregates only. Exact digest covers approved identities/evidence and limits.
4. Promoting this draft requires a verified live collector. A candidate pilot
   is at most 100 files and 512 MiB, independently reviewed; assessed bytes are
   not a target and unknowns never get added to reach it.

## Execution phases (not implemented or approved for production)

- Add one APIX-owned asset state boundary: live → retiring → retired; new
  authorizations take an asset-specific shared lease in the same transaction
  that binds/stages the source, while the retirement transaction owns the
  exclusive lease and rechecks every persistent/transient edge. The critical
  boundary covers all publish/upload/repeat/quote/start and old URL resolution,
  including bot/web and workers, or the asset stays ineligible. Expired
  anonymous previews can have their own bounded, noncanonical path. Existing
  deployment flock and finance-only PG locks are not this boundary. Avoid
  site-wide outage: fence selected asset IDs only, drain outstanding leases and
  skip if provider delivery or known downloads aren't quiescent.
- A successful retirement first persists explicit owner-visible "Материал удалён"
  without changing finished/paid/audit state; selected historical publication is
  withdrawn through equivalent authorization, not global feed truncation.
  Readers must not offer a broken repeat or show an error/failure as status.
  Missing or partially known work must not be retired. Job plan uses the existing
  auth and never accepts a string parameter as proof of exclusive fencing.
- Filesystem removal cannot be one PostgreSQL transaction. Implement durable
  per-work journal, recoverable rename/reconciliation and lease fencing across
  process restart. Same-volume quarantine does not reclaim space. Perform
  physical delete only in a dedicated dispatch with precise approved digest,
  fresh metadata and authorization/identity recheck while writers remain fenced;
  halt on drift/partial failure. Never use global prune or mutate external
  storage. After service health, tests and a reviewed tiny canary, compare
  allocated estimates with actual df; record bytes, statuses and blockers.
- Pilot cap is intentionally unrelated to 100 GB. The present production app
  provides no all-writer asset fence, terminal media UX or complete registry/
  backup adapter. `simulate_guarded_apply` verifies only the control protocol
  against fixtures. Never wire it to raw OS unlink or give it production
  credentials before these gaps are independently implemented and reviewed.

Current tests exercise strict age, cross-group protection, mount/symlink/link
identity, atomic inclusion of multi-file results, and stale plans under a
synthetic exclusive writer fence. No production action, backup transfer or
activation is performed by this branch.

### Fixture-backed terminal reference collector

`scripts/apix_retention_collect.py` is a no-I/O collector for complete synthetic
evidence. It binds fixed same-origin route aliases to one local identity, retains
new or nonterminal work in the reverse map, requires explicit write provenance
for every result, and refuses an incomplete evidence channel. An ambiguous
potentially local edge fails closed; public URLs are not retrieved. Work groups
containing a remote canonical sibling cannot be selected as partially local.
Reference-only legacy rows are deliberately not admitted by this terminal-work
slice. Verified old own work returns a count and allocated bytes through
`Plan.public_summary()`; pilot plans do not expose source URLs or file names.

The synthetic closed-graph proof selects one old work / one 4,096-byte file,
and zero after protected associations, recent republish, cross-work ownership,
unknown write age/source, or an external result is introduced. This is not a
production capacity claim. Production admission remains **0 bytes proved
eligible for removing canonical originals**, not “0 files exist”. In particular
the upstream coverage gates for previously published feed works (latest
publication audit), legacy uploads (immutable registration/origin), and
client-only saved references are not assertable today. The live DB aggregate
is higher-level evidence only, not a closed graph. First stage an actual
authoritative collector and owned-media lease/receipt path with read shadowing;
only then propose a separate guarded deployment, with disk preflight (~12.5 GiB
available launch target). Do not apply a removal in that deployment.

Lifetime publication state is independent of current visibility. A hidden work
with a recent last publication remains ineligible; ambiguous or contradictory
publication history is rejected. Unknown or unparseable output aliases fail
the graph, including on a non-candidate work. Only an authoritative external
storage classification permits an output to be treated as nonlocal; the
collector never fetches it.
