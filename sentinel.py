#!/usr/bin/env python3
"""Telegram group anti-spam sentinel (generic public build).

Long-polls getUpdates for the configured chats and enforces two explicit,
operator-owned rule sets:

1. Image templates — perceptual-hash (pHash) distance to any reference
   image in the refs directory <= threshold -> delete + ban.
2. Exact text phrases — whitespace-normalized substring match against
   the phrases file -> delete + ban.

Broad keywords only flag messages for human review (logged + recorded);
they never delete or ban. There is deliberately no username/activity
heuristics: a message is acted on only when it matches a template or a
phrase the operator put in the library.

Safety properties:
- DRY_RUN is on unless SENTINEL_DRY_RUN=false (log-only mode).
- Admin/creator senders are exempt; an admin-check failure fails closed
  (message skipped, nothing deleted). is_admin() raises on API failure;
  handle_message catches it and skips — it never returns a guessed False.
- Delete is verified before banning; a failed delete never bans.
- Message-image downloads are size-capped (Bot API 20 MB) before buffering; oversized files are skipped.
- Persistent poll failures (revoked token, dead network) exit loudly after N consecutive errors (SENTINEL_MAX_UPDATE_FAILURES, default 12) instead of spinning forever; transient errors retry with a bounded counter.
- Log file rotates (20 MB x 3) via RotatingFileHandler.
- 429 responses sleep for retry_after and retry once.
- getUpdates offset is persisted only after handling, so a crash
  replays at most one update (delete/ban are idempotent).
- Startup permission check refuses to run when the bot lacks
  delete/restrict rights in a configured chat.
- Importing this module performs no I/O (no token read, no ref load,
  no log file). All setup happens in main().

Run:  SENTINEL_BOT_TOKEN=... SENTINEL_CHATS=-1001234567890 python3 sentinel.py
See README.md for the full configuration table.
"""

import glob
import json
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from io import BytesIO
from logging.handlers import RotatingFileHandler

import imagehash
import requests
from PIL import Image

API = "https://api.telegram.org/bot{token}/{method}"
IMAGE_MIMES = {
    "image/jpeg", "image/png", "image/webp",
    "image/bmp", "image/gif", "image/tiff",
}
REF_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff")
TEXT_LOG_MAX_BYTES = 10 * 1024 * 1024
log = logging.getLogger("sentinel")


# --------------------------------------------------------------------------
# Pure helpers (no I/O beyond what their arguments name; unit-tested)
# --------------------------------------------------------------------------

def parse_bool(value, default):
    """Parse an env boolean; unset/empty -> default, anything else that
    is not a recognized true value -> False."""
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def normalize_ws(s):
    """Remove all whitespace (phrase matching tolerates spacing/newlines)."""
    return "".join((s or "").split())


def compile_phrases(phrases):
    """Precompute (normalized, original) pairs once at startup."""
    return [(normalize_ws(p), p) for p in phrases if normalize_ws(p)]


def phrase_hit(compiled, text):
    """Return the first phrase whose normalized form is a substring of the
    normalized text, else None. Empty phrases never match."""
    t = normalize_ws(text)
    if not t:
        return None
    for normed, original in compiled:
        if normed in t:
            return original
    return None


def keyword_hits(keywords, text):
    """Return keywords present in text (flag-only; never auto-action)."""
    return [k for k in keywords if k and k in (text or "")]


def largest_photo_file_id(photos):
    return max(photos, key=lambda p: p.get("width", 0) * p.get("height", 0))["file_id"]


def extract_image_file_id(msg):
    """Return (file_id, kind). Photo first, then image/* documents
    (ads are often sent 'as file' to dodge photo-only filters)."""
    if msg.get("photo"):
        return largest_photo_file_id(msg["photo"]), "photo"
    doc = msg.get("document")
    if doc:
        mime = (doc.get("mime_type") or "").lower()
        if mime in IMAGE_MIMES:
            return doc.get("file_id"), "document(%s)" % mime
    return None, None


def phash_of_image(img):
    return imagehash.phash(img)


def min_phash_distance(img, ref_hashes):
    """Return (min Hamming distance, ref path) over all references."""
    h = phash_of_image(img)
    best_path, best_dist = None, 10 ** 9
    for path, ref in ref_hashes:
        d = h - ref
        if d < best_dist:
            best_dist, best_path = d, path
    return best_dist, best_path


def load_ref_hashes(refs_dir):
    """Load every image in refs_dir as a pHash reference."""
    hashes = []
    for path in sorted(glob.glob(os.path.join(refs_dir, "*"))):
        if os.path.splitext(path)[1].lower() not in REF_EXTS:
            continue
        try:
            hashes.append((path, imagehash.phash(Image.open(path).convert("RGB"))))
        except Exception as e:  # one bad template must not blind the rest
            log.warning("reference image failed to load %s: %s", path, e)
    if not hashes:
        raise RuntimeError("no usable reference images in %s" % refs_dir)
    return hashes


def load_wordlist(path):
    """Load a one-entry-per-line wordlist; '#' comments and blanks skipped.
    A missing file yields an empty list (caller logs a warning)."""
    if not path or not os.path.exists(path):
        return []
    words = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            w = line.strip()
            if w and not w.startswith("#"):
                words.append(w)
    return words


def load_offset(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return int(json.load(f).get("offset", 0))
    except Exception:
        return 0


def save_offset(path, offset):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"offset": offset}, f)
    os.replace(tmp, path)


def load_token_from_env_file(env_path, key="SENTINEL_BOT_TOKEN"):
    """Read KEY=value from a .env file, stripping surrounding quotes.
    (A quoted token sent verbatim returns 404, not 401 — strip them.)"""
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("%s not found in %s" % (key, env_path))


# --------------------------------------------------------------------------
# Configuration (environment only; see README table)
# --------------------------------------------------------------------------

@dataclass
class Config:
    token: str
    state_dir: str = "."
    refs_dir: str = ""
    chats: set = field(default_factory=set)          # empty = all chats the bot sees
    dry_run: bool = True
    phash_threshold: int = 10
    poll_timeout: int = 30
    phrases_file: str = ""
    keywords_file: str = ""
    save_missed: bool = False
    missed_max: int = 300
    check_permissions: bool = True
    max_image_bytes: int = 20 * 1024 * 1024   # Telegram Bot API file limit
    max_update_failures: int = 12             # give up after N consecutive poll failures

    def __post_init__(self):
        if not self.refs_dir:
            self.refs_dir = os.path.join(self.state_dir, "refs")
        if not self.phrases_file:
            self.phrases_file = os.path.join(self.state_dir, "phrases.txt")
        if not self.keywords_file:
            self.keywords_file = os.path.join(self.state_dir, "keywords.txt")

    @property
    def missed_dir(self):
        return os.path.join(self.state_dir, "missed")

    @property
    def offset_file(self):
        return os.path.join(self.state_dir, "offset.json")

    @property
    def text_log_file(self):
        return os.path.join(self.state_dir, "text_messages.jsonl")

    @property
    def log_file(self):
        return os.path.join(self.state_dir, "sentinel.log")

    @classmethod
    def from_env(cls, environ=None):
        env = environ if environ is not None else os.environ
        state_dir = env.get("SENTINEL_STATE_DIR", ".")
        token = (env.get("SENTINEL_BOT_TOKEN") or "").strip().strip('"').strip("'")
        if not token:
            env_file = env.get("SENTINEL_ENV_FILE", os.path.join(state_dir, ".env"))
            token = load_token_from_env_file(env_file)
        chats = {c.strip() for c in env.get("SENTINEL_CHATS", "").split(",") if c.strip()}
        return cls(
            token=token,
            state_dir=state_dir,
            refs_dir=env.get("SENTINEL_REFS_DIR", ""),
            chats=chats,
            dry_run=parse_bool(env.get("SENTINEL_DRY_RUN"), True),
            phash_threshold=int(env.get("SENTINEL_PHASH_THRESHOLD", "10")),
            poll_timeout=int(env.get("SENTINEL_POLL_TIMEOUT", "30")),
            phrases_file=env.get("SENTINEL_PHRASES_FILE", ""),
            keywords_file=env.get("SENTINEL_KEYWORDS_FILE", ""),
            save_missed=parse_bool(env.get("SENTINEL_SAVE_MISSED"), False),
            missed_max=int(env.get("SENTINEL_MISSED_MAX", "300")),
            check_permissions=parse_bool(env.get("SENTINEL_CHECK_PERMISSIONS"), True),
            max_image_bytes=int(env.get("SENTINEL_MAX_IMAGE_BYTES",
                                        str(20 * 1024 * 1024))),
            max_update_failures=int(env.get("SENTINEL_MAX_UPDATE_FAILURES", "12")),
        )


# --------------------------------------------------------------------------
# Sentinel
# --------------------------------------------------------------------------

class Sentinel:
    def __init__(self, config, ref_hashes, phrases, keywords):
        self.cfg = config
        self.ref_hashes = ref_hashes
        self.phrases = compile_phrases(phrases)
        self.keywords = keywords
        self._admin_cache = {}
        self._admin_ttl = 600
        self._running = True

    # -- Bot API -----------------------------------------------------------
    def api(self, method, **params):
        url = API.format(token=self.cfg.token, method=method)
        data = {"ok": False, "error_code": -1, "description": "unattempted"}
        for attempt in range(2):
            r = requests.post(url, json=params, timeout=60)
            try:
                data = r.json()
            except ValueError:
                data = {"ok": False, "error_code": r.status_code,
                        "description": "non-JSON response"}
            if data.get("ok"):
                return data
            if data.get("error_code") == 429 and attempt == 0:
                try:
                    wait = int(data.get("parameters", {}).get("retry_after", 1))
                except (TypeError, ValueError):
                    wait = 1
                log.warning("API %s 429 rate-limited, retrying in %ds", method, wait)
                time.sleep(min(wait, 60))
                continue
            log.error("API %s failed: %s", method, data)
            return data
        return data

    def get_updates(self, offset):
        return self.api("getUpdates", offset=offset, timeout=self.cfg.poll_timeout,
                        allowed_updates=json.dumps(["message"]))

    def download_image(self, file_id):
        d = self.api("getFile", file_id=file_id)
        if not d.get("ok"):
            return None
        result = d["result"]
        # Respect the Bot API's 20MB getFile cap before downloading:
        # an oversized "image document" must not exhaust memory.
        if int(result.get("file_size") or 0) > self.cfg.max_image_bytes:
            log.warning("skipping oversized file_id=%s size=%s",
                        file_id, result.get("file_size"))
            return None
        url = "https://api.telegram.org/file/bot{token}/{fp}".format(
            token=self.cfg.token, fp=result["file_path"])
        r = requests.get(url, timeout=60, stream=True)
        buf = BytesIO()
        total = 0
        for chunk in r.iter_content(chunk_size=64 * 1024):
            buf.write(chunk)
            total += len(chunk)
            if total > self.cfg.max_image_bytes:
                log.warning("download aborted, exceeds max_image_bytes file_id=%s", file_id)
                return None
        buf.seek(0)
        return Image.open(buf).convert("RGB")

    def is_admin(self, chat_id, user_id):
        """True/False from the admin list. Raises on API failure so
        callers fail closed (skip the message) instead of acting on an
        unchecked sender. A successful empty list means not-an-admin."""
        key = (str(chat_id), int(user_id))
        now = time.monotonic()
        hit = self._admin_cache.get(key)
        if hit and now - hit[1] < self._admin_ttl:
            return hit[0]
        d = self.api("getChatAdministrators", chat_id=chat_id)
        if not d.get("ok"):
            raise RuntimeError("getChatAdministrators failed: %s" % d)
        res = any(m.get("user", {}).get("id") == user_id
                  and m.get("status") in ("administrator", "creator")
                  for m in d.get("result", []))
        self._admin_cache[key] = (res, now)
        return res

    def delete_message(self, chat_id, message_id):
        return self.api("deleteMessage", chat_id=chat_id, message_id=message_id)

    def ban_member(self, chat_id, user_id):
        return self.api("banChatMember", chat_id=chat_id, user_id=user_id,
                        revoke_messages=True)

    def assert_deleted(self, chat_id, message_id):
        d = self.delete_message(chat_id, message_id)
        if d.get("ok"):
            log.warning("deleted message mid=%s chat=%s", message_id, chat_id)
            return True
        log.error("delete failed mid=%s chat=%s: %s", message_id, chat_id, d)
        return False

    def assert_banned(self, chat_id, user_id, uname, note=""):
        d = self.ban_member(chat_id, user_id)
        if d.get("ok"):
            log.warning("banned uid=%s (%s) chat=%s%s", user_id, uname, chat_id, note)
            return True
        log.error("ban failed uid=%s (%s) chat=%s%s: %s",
                  user_id, uname, chat_id, note, d)
        return False

    # -- Text capture (record-only; keywords never auto-action) ------------
    def log_text(self, chat_id, mid, uid, uname, text):
        try:
            path = self.cfg.text_log_file
            if os.path.exists(path) and os.path.getsize(path) > TEXT_LOG_MAX_BYTES:
                with open(path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                with open(path, "w", encoding="utf-8") as f:
                    f.writelines(lines[len(lines) // 2:])
            hits = keyword_hits(self.keywords, text)
            rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "chat": chat_id,
                   "mid": mid, "uid": uid, "uname": uname,
                   "suspect": hits, "text": text}
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if hits:
                log.warning("suspect text chat=%s mid=%s uid=%s (%s) keywords=%s: %s",
                            chat_id, mid, uid, uname, hits, text[:120])
        except Exception as e:
            log.warning("text capture failed: %s", e)

    # -- Missed-image diagnostics (opt-in; never affects decisions) ----------
    def save_missed_image(self, img, uid, uname, chat_id, mid, dist, ref_path, kind):
        os.makedirs(self.cfg.missed_dir, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        tag = "".join(c for c in (uname or "") if c.isalnum())[:12] or str(uid)
        base = os.path.join(self.cfg.missed_dir,
                            "miss_%s_%s_%s" % (ts, str(chat_id).replace("-", ""), tag))
        try:
            thumb = img.copy()
            thumb.thumbnail((640, 640))
            thumb.save(base + ".png")
            with open(base + ".txt", "w", encoding="utf-8") as f:
                f.write("time=%s\nchat=%s\nmid=%s\nuid=%s\nuname=%s\ndist=%d\nref=%s\nkind=%s\n"
                        % (time.strftime("%Y-%m-%d %H:%M:%S"), chat_id, mid, uid, uname,
                           dist, os.path.basename(ref_path or ""), kind))
            pngs = sorted(glob.glob(os.path.join(self.cfg.missed_dir, "miss_*.png")))
            for old in pngs[:-self.cfg.missed_max]:
                try:
                    os.remove(old)
                    t = old[:-4] + ".txt"
                    if os.path.exists(t):
                        os.remove(t)
                except OSError:
                    pass
        except OSError as e:
            log.warning("missed image save failed: %s", e)

    # -- Startup permission check -------------------------------------------
    def check_bot_permissions(self):
        dme = self.api("getMe")
        if not dme.get("ok"):
            raise RuntimeError("startup permission check failed getMe: %s" % dme)
        bot_id = dme["result"]["id"]
        if not self.cfg.chats:
            log.warning("no chats configured (SENTINEL_CHATS empty); "
                        "permission check skipped, all chats the bot sees are processed")
            return
        for cid in sorted(self.cfg.chats):
            d = self.api("getChatAdministrators", chat_id=cid)
            if not d.get("ok"):
                raise RuntimeError("startup permission check failed "
                                   "getChatAdministrators chat=%s: %s" % (cid, d))
            me = next((m for m in d.get("result", [])
                       if m.get("user", {}).get("id") == bot_id), None)
            if me is None:
                raise RuntimeError("bot is not an administrator in chat %s" % cid)
            missing = [k for k in ("can_delete_messages", "can_restrict_members")
                       if not me.get(k)]
            if missing:
                raise RuntimeError("chat %s missing permissions %s" % (cid, missing))
            log.info("permission check passed chat=%s delete=%s restrict=%s",
                     cid, me.get("can_delete_messages"), me.get("can_restrict_members"))

    # -- Message handling -----------------------------------------------------
    def handle_message(self, msg):
        chat = msg.get("chat", {})
        chat_id = str(chat.get("id"))
        if self.cfg.chats and chat_id not in self.cfg.chats:
            return

        frm = msg.get("from", {})
        uid = frm.get("id")
        uname = frm.get("username") or frm.get("first_name") or str(uid)
        mid = msg.get("message_id")

        text = msg.get("text") or msg.get("caption")
        if text:
            self.log_text(chat_id, mid, uid, uname, text)
            hit = phrase_hit(self.phrases, text)
            if hit:
                # Deleting the message here deletes its caption image too,
                # so there is nothing left for the image channel to judge.
                log.warning("phrase hit %s chat=%s mid=%s uid=%s (%s) | DRY_RUN=%s",
                            hit, chat_id, mid, uid, uname, self.cfg.dry_run)
                try:
                    if self.is_admin(chat_id, uid):
                        log.info("phrase hit from admin/creator, skipped uid=%s", uid)
                        return
                except Exception as e:  # fail closed
                    log.warning("admin check failed, skipping phrase message: %s", e)
                    return
                if self.cfg.dry_run:
                    log.warning("[DRY-RUN] phrase hit recorded only, uid=%s mid=%s", uid, mid)
                    return
                if self.assert_deleted(chat_id, mid):
                    self.assert_banned(chat_id, uid, uname, " (phrase hit)")
                return

        file_id, kind = extract_image_file_id(msg)
        if not file_id:
            return

        try:
            if self.is_admin(chat_id, uid):
                log.info("skipping admin/creator uid=%s (%s) in chat %s", uid, uname, chat_id)
                return
        except Exception as e:  # fail closed
            log.warning("admin check failed, skipping message: %s", e)
            return

        try:
            img = self.download_image(file_id)
            if img is None:
                return
            dist, ref_path = min_phash_distance(img, self.ref_hashes)
        except Exception as e:
            if kind and kind.startswith("document"):
                return  # non-image documents failing to decode is normal
            log.warning("image processing failed uid=%s mid=%s: %s", uid, mid, e)
            return

        if dist > self.cfg.phash_threshold:
            log.info("miss dist=%d (%s) uid=%s (%s) chat=%s mid=%s source=%s",
                     dist, os.path.basename(ref_path or ""), uid, uname, chat_id, mid, kind)
            if self.cfg.save_missed:
                self.save_missed_image(img, uid, uname, chat_id, mid, dist, ref_path, kind)
            return

        log.warning("image hit dist=%d ref=%s uid=%s (%s) chat=%s mid=%s source=%s | DRY_RUN=%s",
                    dist, os.path.basename(ref_path or ""), uid, uname, chat_id, mid, kind,
                    self.cfg.dry_run)
        if self.cfg.dry_run:
            log.warning("[DRY-RUN] image hit recorded only, uid=%s mid=%s", uid, mid)
            return
        if self.assert_deleted(chat_id, mid):
            self.assert_banned(chat_id, uid, uname)

    # -- Main loop --------------------------------------------------------------
    def stop(self, signum=None, frame=None):
        self._running = False
        log.info("shutdown signal received, wrapping up...")

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        if self.cfg.check_permissions:
            self.check_bot_permissions()
        offset = load_offset(self.cfg.offset_file)
        log.info("sentinel started offset=%d", offset)
        consecutive_failures = 0
        while self._running:
            try:
                d = self.get_updates(offset)
                if not d.get("ok"):
                    consecutive_failures += 1
                    if consecutive_failures >= self.cfg.max_update_failures:
                        raise RuntimeError(
                            "getUpdates failed %d times in a row, giving up: %s"
                            % (consecutive_failures, d))
                    log.warning("getUpdates failed (%d/%d), retrying in 5s: %s",
                                consecutive_failures, self.cfg.max_update_failures, d)
                    time.sleep(5)
                    continue
                consecutive_failures = 0
                for upd in d.get("result", []):
                    msg = upd.get("message")
                    if msg:
                        try:
                            self.handle_message(msg)
                        except Exception:
                            log.exception("error handling message")
                    # Offset advances only after handling: a crash replays
                    # at most one update, and delete/ban are idempotent.
                    offset = upd["update_id"] + 1
                    save_offset(self.cfg.offset_file, offset)
            except requests.RequestException as e:
                consecutive_failures += 1
                if consecutive_failures >= self.cfg.max_update_failures:
                    raise RuntimeError(
                        "network errors %d in a row, giving up: %s"
                        % (consecutive_failures, e)) from e
                log.warning("network error (%d/%d), retrying in 5s: %s",
                            consecutive_failures, self.cfg.max_update_failures, e)
                time.sleep(5)
            except Exception:
                # Programming errors still exit loudly (systemd restarts
                # with backoff); only expected transient failures above
                # are retried in-process. RuntimeErrors raised by the
                # give-up guards land here too.
                log.exception("main loop error — exiting")
                raise
        log.info("sentinel exiting, final offset=%d", offset)


def main():
    cfg = Config.from_env()

    os.makedirs(cfg.state_dir, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[RotatingFileHandler(cfg.log_file, maxBytes=20 * 1024 * 1024,
                                      backupCount=3, encoding="utf-8"),
                  logging.StreamHandler(sys.stdout)],
        force=True,
    )

    ref_hashes = load_ref_hashes(cfg.refs_dir)
    phrases = load_wordlist(cfg.phrases_file)
    keywords = load_wordlist(cfg.keywords_file)
    if not phrases:
        log.warning("no phrases loaded from %s (phrase auto-ban disabled)", cfg.phrases_file)
    log.info("refs=%d | %s | chats=%s | DRY_RUN=%s | threshold<=%d | phrases=%d keywords=%d",
             len(ref_hashes),
             ["%s=%s" % (os.path.basename(p), str(h)) for p, h in ref_hashes],
             sorted(cfg.chats) or ["*"], cfg.dry_run, cfg.phash_threshold,
             len(phrases), len(keywords))

    Sentinel(cfg, ref_hashes, phrases, keywords).run()


if __name__ == "__main__":
    main()
