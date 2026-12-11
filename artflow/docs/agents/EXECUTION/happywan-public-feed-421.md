# Public HappyWan repeat · #421
Baseline d2be07f. #423 is separate. Current public feed shares output only. #404 grants belong to UserPrompt, not Generation.
1. Test owner consent, replacement slots, immutable revisions and withdrawal. Reject derived and legacy unsafe records.
2. Add append-only generation grants. Reuse private uploads, #402 wallet, #404 confirmation and worker checks. No tariff or routing changes. Observe through generation source and grant revision, never log prompt/media.
3. Exercise site, Mini App and Telegram entries. Check unauthorized access, stale quotes, replay and privacy before protected deployment. Migration must precede application. No paid QA.

## Integration evidence
Rebased via fast-forward onto ff01e97 (#423). The feed recipe test first failed on absent implementation, and the desktop browser regression failed before native routing. Independent review identified namespace separation in signed fetch, availability checks, failed-upload cleanup, retention revocation, compact gallery routing, import mocks and account changes. Implemented fixes. SQLite tested owner/reader isolation, stale grant, replay, one ledger debit, fixed video duration with a synthetic probe and withdrawal on removal. Playwright uses intercepted API calls. Telegram uses the shared studio for public repeat and native FSM for own input. Owner fixed slots require fresh uploads. No production data used. Windows lacks Linux file flags, so full Linux and PostgreSQL evidence must come from CI. Deployment and authorized smoke pending.
