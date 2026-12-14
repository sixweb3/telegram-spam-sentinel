# Telegram Spam Sentinel

**A fail-closed Telegram group anti-spam daemon.** Long-polls `getUpdates`, matches incoming images against a folder of reference templates by perceptual hash, and matches message text against exact ad phrases you control. Hits are deleted and the sender banned — unless `DRY_RUN` is on, in which case everything is log-only.

- Pure Python + public Bot API · no telemetry · no privacy-hostile heuristics
- Actions are taken **only** on matches against operator-owned libraries (image templates / exact phrases). Broad keywords only flag for human review. No username, account-age, or activity scoring — those misfire on real members.
- Admins/creators are exempt; an admin-check failure fails **closed** (message skipped, nothing deleted).

Author: [sixweb3](https://github.com/sixweb3)

## Why this exists

Spam advertisers re-post the same creative from fresh throwaway accounts. Account-based blocking chases accounts; this blocks the *creative*: drop the ad image into `refs/`, restart, and every re-post of that template is deleted and banned automatically. Text CTAs get the same treatment with exact phrases. The threshold is deliberately conservative — a missed variant costs a manual review; a false positive costs a real member.

## Rules of engagement

1. **Dry-run first.** Default `DRY_RUN=true`. Watch the logs for days, eyeball hit/miss rates, then flip to live enforcement.
2. **Libraries are the law.** Only content matching `refs/` templates or `phrases.txt` is ever deleted/banned. New variants are added by a human after confirmation — never by loosening thresholds or guessing from look-alike images.
3. **Bans are one-way.** `banChatMember(revoke_messages=true)` removes the account's messages irreversibly. `unbanChatMember` restores the account, never the deleted messages. Treat template/phrase updates as production changes.
4. **Dedicated bot token.** The sentinel must run on its own bot. Sharing a token with another long-polling bot makes both steal each other's updates. Grant the bot admin with *Delete messages* + *Restrict members* in each target group (the startup check verifies this and refuses to run otherwise).

## Install

```bash
git clone https://github.com/sixweb3/telegram-spam-sentinel
cd telegram-spam-sentinel
python3 -m pip install -r requirements.txt   # requests, Pillow, ImageHash
mkdir -p refs
cp .env.example .env        # fill in the dedicated bot token, chmod 600 .env
cp examples/phrases.txt phrases.txt     # your confirmed ad CTAs
cp examples/keywords.txt keywords.txt   # flag-only review keywords
```

Systemd: copy `deploy/telegram-spam-sentinel.service`, point it at a dedicated user and a state directory outside the checkout, install with `systemctl enable --now`.

## Configuration

All configuration is via environment variables (see `config.example.yaml`).

| Variable | Default | Meaning |
|---|---|---|
| `SENTINEL_BOT_TOKEN` | *(required)* | Dedicated bot token (or read from `SENTINEL_ENV_FILE`) |
| `SENTINEL_CHATS` | *(all chats)* | Comma-separated chat IDs to police, e.g. `-1001234567890` |
| `SENTINEL_STATE_DIR` | `.` | Where logs, offset, and captures live |
| `SENTINEL_REFS_DIR` | `<state>/refs` | Reference template images |
| `SENTINEL_PHRASES_FILE` | `<state>/phrases.txt` | Exact CTAs that auto-delete + ban |
| `SENTINEL_KEYWORDS_FILE` | `<state>/keywords.txt` | Flag-only review keywords |
| `SENTINEL_DRY_RUN` | `true` | `true` = log only; `false` = enforce |
| `SENTINEL_PHASH_THRESHOLD` | `10` | Hamming distance ≤ value = image hit |
| `SENTINEL_SAVE_MISSED` | `false` | Save non-matching images (640px thumbs + sidecar metadata) for review |
| `SENTINEL_CHECK_PERMISSIONS` | `true` | Startup verify delete/restrict rights |
| `SENTINEL_POLL_TIMEOUT` | `30` | `getUpdates` long-poll seconds |
| `SENTINEL_MAX_IMAGE_BYTES` | `20971520` | Download cap per image file (Bot API limit) |
| `SENTINEL_MAX_UPDATE_FAILURES` | `12` | Give up (exit) after N consecutive poll failures |
| `SENTINEL_MISSED_MAX` | `300` | Retention cap for saved missed images |

State files created in `SENTINEL_STATE_DIR`: `sentinel.log` (rotates at 20 MB, 3 backups), `offset.json` (persisted only *after* handling, so a crash replays at most one update), `text_messages.jsonl` (every text message + keyword flags, for human review; rotates by halving at 10 MB), and optionally `missed/` diagnostics.

## How matching works

- **Images:** `photo` (largest size) and image `document` uploads (ads sent "as file" to dodge photo filters). pHash per reference; hit = min distance ≤ threshold. Logs always name the matched template file.
- **Text:** caption/text is checked against phrases with all whitespace removed, so spacing/line-break tricks don't bypass. Keyword hits are recorded + warned, never actioned.
- **Ordering guarantees:** delete is verified before banning (failed delete ⇒ no ban, error logged); 429 responses sleep `retry_after` (≤60 s) and retry once; network errors don't advance the offset, so Telegram redelivers — nothing is silently dropped.

## Operator tools

- `scripts/phash_batch.py <img...>` — read-only kinship check: distances to every reference, pairwise distances among inputs, and same-template instances in `missed/` with their chat/mid/uid coordinates. Use it to dedupe new variants before adding templates.
- `scripts/retro_purge.py <chat> <mid> <uid> [...]` — idempotent retroactive delete+ban for human-confirmed instances. Skips admins, treats 400-not-found as already-clean, re-verifies ban status. Set `SENTINEL_EXPECT_BOT_USERNAME` to make wrong-token runs abort.

Adding a template: confirm the image is genuinely an ad variant (distance > threshold from every existing reference), drop it in `refs/` with a descriptive name, restart, and confirm the startup banner's reference count increased and the new hash is listed.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Offline unit tests: phrase/keyword matching, pHash distance incl. JPEG/re-size robustness, 429 retry, permission-check failures, delete-before-ban ordering, admin exemption and fail-closed behavior, offset persistence, and import side-effect freedom (importing `sentinel.py` does no I/O).

## Limitations

- pHash catches reposts of known creatives; a recolored/redrawn variant is a new template until a human adds it. Do not raise the threshold to compensate — real member screenshots live in the same distance range.
- No history enumeration: the Bot API cannot list past group messages, so retroactive cleanup relies on your own logs/captures (or forwarded message links).
- Long-poll only; run one instance per token.

## License

MIT — see `LICENSE`.
