#!/usr/bin/env python3
"""Idempotent retroactive purge via the sentinel bot (operator-run tool).

Usage:
  python3 scripts/retro_purge.py <chat_id> <mid> <uid> [<mid> <uid> ...]

Env: SENTINEL_BOT_TOKEN (required), SENTINEL_EXPECT_BOT_USERNAME
     (optional; when set, aborts if getMe username differs — use it to
     make running with the wrong bot's token impossible).

Flow: verify bot identity -> skip admins -> deleteMessage per pair ->
banChatMember(revoke_messages=true) per unique uid -> re-check
getChatMember status after a short propagation delay.
400 "message to delete not found" counts as already-deleted (the normal
idempotent-rerun case), not as failure. This script performs no
classification: coordinates must come from human-confirmed instances.
"""

import os
import sys
import time

import requests


def load_token():
    token = (os.environ.get("SENTINEL_BOT_TOKEN") or "").strip().strip('"').strip("'")
    if token:
        return token
    env_path = os.environ.get("SENTINEL_ENV_FILE", ".env")
    with open(env_path, encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("SENTINEL_BOT_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("SENTINEL_BOT_TOKEN not set (env or .env)")


def post(base, method, payload):
    resp = requests.post(base + method, json=payload, timeout=30)
    try:
        body = resp.json()
    except ValueError:
        body = {"ok": False, "raw": resp.text[:200]}
    return resp.status_code, body


def main(argv):
    if len(argv) < 4 or (len(argv) - 2) % 2 != 0:
        print(__doc__, file=sys.stderr)
        return 2
    chat_id = argv[1]
    try:
        nums = [int(x) for x in argv[2:]]
    except ValueError:
        print("mid/uid must be integers", file=sys.stderr)
        return 2
    pairs = [(nums[i], nums[i + 1]) for i in range(0, len(nums), 2)]

    token = load_token()
    base = f"https://api.telegram.org/bot{token}"
    _, me = post(base, "/getMe", {})
    username = (me.get("result") or {}).get("username")
    print(f"bot={username}")
    expected = os.environ.get("SENTINEL_EXPECT_BOT_USERNAME", "").strip()
    if expected and username != expected:
        print("bot identity mismatch, aborting (wrong token?)", file=sys.stderr)
        return 1

    _, admins_body = post(base, "/getChatAdministrators", {"chat_id": chat_id})
    if not admins_body.get("ok"):
        print(f"getChatAdministrators failed: {admins_body}", file=sys.stderr)
        return 1
    admin_ids = {u["user"]["id"] for u in admins_body["result"]}
    print(f"chat={chat_id} admins={sorted(admin_ids)}")

    todo = [(m, u) for m, u in pairs if u not in admin_ids]
    for mid, uid in pairs:
        if uid in admin_ids:
            print(f"SKIP admin mid={mid} uid={uid}")

    all_ok = True
    deleted_or_gone = 0
    for mid, uid in todo:
        code, body = post(base, "/deleteMessage", {"chat_id": chat_id, "message_id": mid})
        ok = bool(body.get("ok"))
        err = body.get("description") or ""
        gone = (code == 400 and "not found" in err)
        if not (ok or gone):
            all_ok = False
        if ok or gone:
            deleted_or_gone += 1
        print(f"del mid={mid} uid={uid} -> {code} ok={ok} err={err}")
        time.sleep(0.5)

    seen = []
    for _, uid in todo:
        if uid not in seen:
            seen.append(uid)
    for uid in seen:
        code, body = post(base, "/banChatMember",
                          {"chat_id": chat_id, "user_id": uid, "revoke_messages": True})
        ok = bool(body.get("ok"))
        all_ok = all_ok and ok
        print(f"ban uid={uid} -> {code} ok={ok} err={body.get('description')}")
        time.sleep(0.5)

    print(f"summary del deleted_or_gone={deleted_or_gone}/{len(todo)}")
    time.sleep(3)  # ban status has propagation delay; re-check after a beat
    for uid in seen:
        _, body = post(base, "/getChatMember", {"chat_id": chat_id, "user_id": uid})
        status = (body.get("result") or {}).get("status")
        print(f"check uid={uid} status={status}")
        if status != "kicked":
            all_ok = False
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
