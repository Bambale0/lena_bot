# HappyWan numeric entry hotfix
Baseline df13a49. The shared HappyWan materials component controls the input with the last valid number and rejects empty or intermediate values on every keypress. Deleting 5 or typing the first digit of 10 forces the old value back.
1. Reproduce in the web studio with actual keystrokes, including 5 → empty → 1 → 10.
2. Keep the display draft separate from committed numeric duration; quote only sends valid 2–45 s, and an invalid blur restores the last valid value. Shared component affects site and Mini App. Telegram bot has no such input. Edit-mode duration rules unchanged.
3. Test quote payload and keyboard flow using mocked requests; protected production after green checks. No prices, payment, generation, media or data changes.
