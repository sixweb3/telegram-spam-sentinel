import importlib.util
import os
import sys
import tempfile
import unittest
from io import BytesIO
from unittest import mock

# Loading must be side-effect free: importing the module performs no I/O
# (no token read, no ref load, no log file). Sentinel tests rely on this.
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "sentinel_mod", os.path.join(REPO, "sentinel.py"))
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

from PIL import Image  # noqa: E402


def flat_image(color=(200, 30, 30), size=(64, 64)):
    return Image.new("RGB", size, color)


def pattern_image(size=(64, 64)):
    img = Image.new("RGB", size)
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            px[x, y] = ((x * 4) % 256, (y * 4) % 256, ((x + y) * 2) % 256)
    return img


class TestPureHelpers(unittest.TestCase):
    def test_normalize_ws(self):
        self.assertEqual(s.normalize_ws("a b\tc\nd"), "abcd")
        self.assertEqual(s.normalize_ws(""), "")
        self.assertEqual(s.normalize_ws(None), "")

    def test_phrase_hit_exact_and_spaced(self):
        compiled = s.compile_phrases(["DM me for free picks", "  "])
        self.assertEqual(s.phrase_hit(compiled, "DM me for free picks"), "DM me for free picks")
        # whitespace differences are tolerated
        self.assertEqual(s.phrase_hit(compiled, "DM  me\nfor free picks!!"), "DM me for free picks")
        self.assertIsNone(s.phrase_hit(compiled, "nice game last night"))
        self.assertIsNone(s.phrase_hit(compiled, ""))
        self.assertIsNone(s.phrase_hit([], "anything"))

    def test_compile_phrases_drops_empty(self):
        self.assertEqual(s.compile_phrases(["", "   "]), [])

    def test_keyword_hits_flag_only(self):
        self.assertEqual(s.keyword_hits(["bonus", "free money"], "got a free money tip?"),
                         ["free money"])
        self.assertEqual(s.keyword_hits(["bonus"], "hello"), [])

    def test_extract_image_file_id(self):
        msg = {"photo": [{"width": 90, "height": 90, "file_id": "small"},
                         {"width": 800, "height": 600, "file_id": "big"}]}
        self.assertEqual(s.extract_image_file_id(msg), ("big", "photo"))
        doc = {"document": {"mime_type": "image/png", "file_id": "doc1"}}
        self.assertEqual(s.extract_image_file_id(doc), ("doc1", "document(image/png)"))
        pdf = {"document": {"mime_type": "application/pdf", "file_id": "f"}}
        self.assertEqual(s.extract_image_file_id(pdf), (None, None))
        self.assertEqual(s.extract_image_file_id({}), (None, None))

    def test_phash_same_image_distance_zero(self):
        a, b = pattern_image(), pattern_image()
        d, _ = s.min_phash_distance(a, [("ref.png", s.phash_of_image(b))])
        self.assertEqual(d, 0)

    def test_phash_different_images_far(self):
        a = pattern_image()
        b = flat_image((10, 10, 10))
        d, _ = s.min_phash_distance(a, [("ref.png", s.phash_of_image(b))])
        self.assertGreater(d, 10)

    def test_phash_jpeg_recompress_still_close(self):
        # Smooth low-frequency content (gradients + large blocks, like
        # real ad cards) survives the transforms Telegram applies:
        # JPEG recompression and resizing. (Synthetic checkerboards
        # alias against the DCT grid and are NOT representative.)
        img = Image.new("RGB", (200, 160))
        for y in range(160):
            for x in range(200):
                img.putpixel((x, y), (x % 256, y % 256, (x + y) // 2 % 256))
        img.paste(Image.new("RGB", (120, 60), (240, 220, 40)), (40, 50))
        href = s.phash_of_image(img)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=60)
        buf.seek(0)
        recompressed = Image.open(buf).convert("RGB")
        self.assertLessEqual(int(s.phash_of_image(recompressed) - href), 10)
        self.assertLessEqual(int(s.phash_of_image(img.resize((100, 80))) - href), 10)

    def test_load_wordlist(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "w.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write("# comment\n\n  spaced phrase  \nsecond\n")
            self.assertEqual(s.load_wordlist(p), ["spaced phrase", "second"])
            self.assertEqual(s.load_wordlist(os.path.join(td, "missing.txt")), [])

    def test_offset_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "offset.json")
            self.assertEqual(s.load_offset(p), 0)
            s.save_offset(p, 4242)
            self.assertEqual(s.load_offset(p), 4242)

    def test_parse_bool(self):
        self.assertTrue(s.parse_bool("true", False))
        self.assertTrue(s.parse_bool("1", False))
        self.assertFalse(s.parse_bool("false", True))
        self.assertTrue(s.parse_bool(None, True))       # unset -> default
        self.assertFalse(s.parse_bool("", False))      # empty -> default
        self.assertFalse(s.parse_bool("unrecognized", True))   # unknown -> False
        self.assertFalse(s.parse_bool("unrecognized", False))

    def test_load_token_strips_quotes(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, ".env")
            with open(p, "w", encoding="utf-8") as f:
                f.write('OTHER=1\nSENTINEL_BOT_TOKEN="123:ABC"\n')
            self.assertEqual(s.load_token_from_env_file(p), "123:ABC")


class TestConfig(unittest.TestCase):
    def test_from_env_defaults(self):
        cfg = s.Config.from_env({"SENTINEL_BOT_TOKEN": "t"})
        self.assertTrue(cfg.dry_run)
        self.assertEqual(cfg.phash_threshold, 10)
        self.assertEqual(cfg.chats, set())
        self.assertTrue(cfg.refs_dir.endswith("refs"))

    def test_from_env_full(self):
        cfg = s.Config.from_env({
            "SENTINEL_BOT_TOKEN": "t",
            "SENTINEL_STATE_DIR": "/tmp/state",
            "SENTINEL_CHATS": "-1001, -1002",
            "SENTINEL_DRY_RUN": "false",
            "SENTINEL_PHASH_THRESHOLD": "12",
            "SENTINEL_SAVE_MISSED": "yes",
        })
        self.assertEqual(cfg.chats, {"-1001", "-1002"})
        self.assertFalse(cfg.dry_run)
        self.assertEqual(cfg.phash_threshold, 12)
        self.assertTrue(cfg.save_missed)
        self.assertEqual(cfg.refs_dir, "/tmp/state/refs")

    def test_missing_token_raises(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(Exception):
                s.Config.from_env({"SENTINEL_STATE_DIR": td,
                                   "SENTINEL_ENV_FILE": os.path.join(td, "nope.env")})


def fake_response(payload, status=200):
    r = mock.Mock()
    r.status_code = status
    r.json.return_value = payload
    return r


class TestSentinelApi(unittest.TestCase):
    def make(self, **kw):
        cfg = s.Config(token="test-token", dry_run=kw.pop("dry_run", True),
                       chats=set(kw.pop("chats", {"-1001"})), **kw)
        ref = pattern_image()
        return s.Sentinel(cfg, [("ref.png", s.phash_of_image(ref))],
                          ["DM me for free picks"], ["bonus"])

    def test_429_retries_once_after_sleep(self):
        sent = self.make()
        calls = {"n": 0}

        def fake_post(url, json=None, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return fake_response({"ok": False, "error_code": 429,
                                      "parameters": {"retry_after": 2}}, 429)
            return fake_response({"ok": True, "result": []})

        with mock.patch.object(s.requests, "post", side_effect=fake_post), \
             mock.patch.object(s.time, "sleep") as slept:
            out = sent.api("getUpdates", offset=0)
        self.assertTrue(out["ok"])
        self.assertEqual(calls["n"], 2)
        slept.assert_called_once_with(2)

    def test_429_second_failure_returned(self):
        sent = self.make()
        with mock.patch.object(s.requests, "post",
                               return_value=fake_response(
                                   {"ok": False, "error_code": 429,
                                    "parameters": {"retry_after": 1}}, 429)), \
             mock.patch.object(s.time, "sleep"):
            out = sent.api("getUpdates", offset=0)
        self.assertFalse(out["ok"])

    def test_non_json_response_handled(self):
        sent = self.make()
        bad = mock.Mock(status_code=502)
        bad.json.side_effect = ValueError("no json")
        with mock.patch.object(s.requests, "post", return_value=bad):
            out = sent.api("getUpdates", offset=0)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], 502)

    def test_check_permissions_missing_rights_raises(self):
        sent = self.make()

        def fake_api(method, **params):
            if method == "getMe":
                return {"ok": True, "result": {"id": 999}}
            return {"ok": True, "result": [
                {"user": {"id": 999}, "status": "administrator",
                 "can_delete_messages": True, "can_restrict_members": False}]}

        with mock.patch.object(sent, "api", side_effect=fake_api):
            with self.assertRaises(RuntimeError):
                sent.check_bot_permissions()

    def test_check_permissions_passes(self):
        sent = self.make()

        def fake_api(method, **params):
            if method == "getMe":
                return {"ok": True, "result": {"id": 999}}
            return {"ok": True, "result": [
                {"user": {"id": 999}, "status": "administrator",
                 "can_delete_messages": True, "can_restrict_members": True}]}

        with mock.patch.object(sent, "api", side_effect=fake_api):
            sent.check_bot_permissions()  # must not raise


class TestHandleMessage(unittest.TestCase):
    def make(self, dry_run=True):
        cfg = s.Config(token="test-token", dry_run=dry_run, chats={"-1001"})
        ref = pattern_image()
        return s.Sentinel(cfg, [("ref.png", s.phash_of_image(ref))],
                          ["DM me for free picks"], ["bonus"])

    def text_msg(self, text, uid=42):
        return {"chat": {"id": -1001}, "message_id": 7,
                "from": {"id": uid, "username": "alice"}, "text": text}

    def test_phrase_hit_dry_run_never_deletes(self):
        sent = self.make(dry_run=True)
        with mock.patch.object(sent, "is_admin", return_value=False), \
             mock.patch.object(sent, "assert_deleted") as dele, \
             mock.patch.object(sent, "assert_banned") as ban, \
             mock.patch.object(sent, "log_text"):
            sent.handle_message(self.text_msg("DM me for free picks now"))
        dele.assert_not_called()
        ban.assert_not_called()

    def test_phrase_hit_live_deletes_then_bans(self):
        sent = self.make(dry_run=False)
        order = []
        with mock.patch.object(sent, "is_admin", return_value=False), \
             mock.patch.object(sent, "assert_deleted",
                               side_effect=lambda c, m: order.append("del") or True), \
             mock.patch.object(sent, "assert_banned",
                               side_effect=lambda c, u, n, note="": order.append("ban") or True), \
             mock.patch.object(sent, "log_text"):
            sent.handle_message(self.text_msg("DM me for free picks now"))
        self.assertEqual(order, ["del", "ban"])

    def test_delete_failure_never_bans(self):
        sent = self.make(dry_run=False)
        with mock.patch.object(sent, "is_admin", return_value=False), \
             mock.patch.object(sent, "assert_deleted", return_value=False), \
             mock.patch.object(sent, "assert_banned") as ban, \
             mock.patch.object(sent, "log_text"):
            sent.handle_message(self.text_msg("DM me for free picks now"))
        ban.assert_not_called()

    def test_admin_sender_exempt(self):
        sent = self.make(dry_run=False)
        with mock.patch.object(sent, "is_admin", return_value=True), \
             mock.patch.object(sent, "assert_deleted") as dele, \
             mock.patch.object(sent, "log_text"):
            sent.handle_message(self.text_msg("DM me for free picks now"))
        dele.assert_not_called()

    def test_admin_check_failure_fails_closed(self):
        sent = self.make(dry_run=False)

        def boom(chat_id, uid):
            raise RuntimeError("api down")

        with mock.patch.object(sent, "is_admin", side_effect=boom), \
             mock.patch.object(sent, "assert_deleted") as dele, \
             mock.patch.object(sent, "log_text"):
            sent.handle_message(self.text_msg("DM me for free picks now"))
        dele.assert_not_called()

    def test_wrong_chat_ignored(self):
        sent = self.make(dry_run=False)
        msg = self.text_msg("DM me for free picks now")
        msg["chat"]["id"] = -2002
        with mock.patch.object(sent, "assert_deleted") as dele, \
             mock.patch.object(sent, "log_text") as lt:
            sent.handle_message(msg)
        dele.assert_not_called()
        lt.assert_not_called()

    def test_keyword_only_never_actions(self):
        sent = self.make(dry_run=False)
        with mock.patch.object(sent, "assert_deleted") as dele, \
             mock.patch.object(sent, "assert_banned") as ban, \
             mock.patch.object(sent, "log_text") as lt:
            sent.handle_message(self.text_msg("what a bonus game"))
        lt.assert_called_once()      # recorded for review...
        dele.assert_not_called()     # ...but never auto-actioned
        ban.assert_not_called()

    def test_image_hit_dry_run(self):
        sent = self.make(dry_run=True)
        msg = {"chat": {"id": -1001}, "message_id": 9,
               "from": {"id": 42, "username": "bob"},
               "photo": [{"width": 90, "height": 90, "file_id": "f1"}]}
        with mock.patch.object(sent, "is_admin", return_value=False), \
             mock.patch.object(sent, "download_image", return_value=pattern_image()), \
             mock.patch.object(sent, "assert_deleted") as dele:
            sent.handle_message(msg)
        dele.assert_not_called()

    def test_image_miss_records_only(self):
        sent = self.make(dry_run=False)
        msg = {"chat": {"id": -1001}, "message_id": 10,
               "from": {"id": 42, "username": "bob"},
               "photo": [{"width": 90, "height": 90, "file_id": "f1"}]}
        with mock.patch.object(sent, "is_admin", return_value=False), \
             mock.patch.object(sent, "download_image",
                               return_value=flat_image((5, 5, 5))), \
             mock.patch.object(sent, "assert_deleted") as dele, \
             mock.patch.object(sent, "assert_banned") as ban:
            sent.handle_message(msg)
        dele.assert_not_called()
        ban.assert_not_called()


class TestIsAdminSemantics(unittest.TestCase):
    def make(self):
        cfg = s.Config(token="test-token", chats={"-1001"})
        return s.Sentinel(cfg, [], [], [])

    def test_api_failure_raises_not_false(self):
        sent = self.make()
        with mock.patch.object(sent, "api",
                               return_value={"ok": False, "error_code": 500}):
            with self.assertRaises(RuntimeError):
                sent.is_admin("-1001", 42)

    def test_empty_admin_list_means_not_admin(self):
        sent = self.make()
        with mock.patch.object(sent, "api",
                               return_value={"ok": True, "result": []}):
            self.assertFalse(sent.is_admin("-1001", 42))

    def test_admin_found(self):
        sent = self.make()
        body = {"ok": True, "result": [
            {"user": {"id": 42}, "status": "administrator"}]}
        with mock.patch.object(sent, "api", return_value=body):
            self.assertTrue(sent.is_admin("-1001", 42))


if __name__ == "__main__":
    unittest.main()
