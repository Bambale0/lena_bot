# Owner-only canonical read pilot — 2027-01-02

Baseline prod TG SHA 5aa68f822a8a6aa383739f406255fa8f079684cd, live Alembic 064_winter_theme; read-only #454 SHA 2ed4f8fd2ccb0176513dbb0d15d85a50a4831b57. Existing production public recent list returned 12/12 cards with media, no prompts; aggregate count 10806 published generations (not all necessarily available locally). Health verified, no production changes. Stage #494/#133 previously deployed in a no-egress synthetic network; current MAX integration #142 retains native payment/result parity.

1. Keep pilot small: use only existing #454 link/me/feed routes and additive 065 identity/replay tables; no 066–074 or paid/royalty/publication writes. Keep old TG app, site, Mini App and existing wallets unaffected.
2. Add explicit fail-closed MAX subject allowlist, independent of signed HMAC. Verify no rejected requests create replay records; revocation blocks already pending Telegram confirmation and read/media. Config only, no hardcoded real IDs, no secret values.
3. CI exact SHA and stage test against compatible MAX read-only client pending; all gates off by default. Review route scope, signed identity, nonce, cursor, original media revocation, author/privacy and rollback.
4. Production activation NOT authorized by this draft. Require independent encrypted backup plus actual isolated restore/upgrade from production revision, no local data copy to MAX, exact approved owner IDs, TLS ingress/nonsecret flags and secret provisioning; maintain prior app compatibility, no paid requests, no current production merge or deployment. Test actual owner device. A separate rollout approval is required.

Use .agents authentication implementation patterns/verification, explicit repository AGENTS and existing parity tests. Stage mocks are not production proof.
