import base64
import hashlib
import importlib.util
import os
import shutil
import struct
import tempfile
import unittest
from pathlib import Path

from tesentinel import decrypt as dec
from tesentinel.ingest import discover_events

KEY = bytes(range(16))
MAGIC_XOR = 0x3C81B7F5


def _page_iv(key: bytes, page: int) -> bytes:
    # Independent reimplementation of the documented IV derivation.
    material = bytearray(32)
    root = hashlib.md5(key).digest()
    material[:len(root)] = root
    pb = str(page).encode("ascii")
    material[len(root):len(root) + len(pb)] = pb
    return hashlib.md5(bytes(material)).digest()


def _plaintext(n: int = 9000) -> bytes:
    body = bytes((i * 7 + 3) % 256 for i in range(n))
    return b"\x00\x00\x00\x18ftypmp42" + body[:n - 12]


def _encrypt_clip(path: Path, plaintext: bytes, *, seed: int = 0,
                  wrapped_zero: bool = False) -> Path:
    from Crypto.Cipher import AES

    path.parent.mkdir(parents=True, exist_ok=True)
    page0 = bytearray(4096)
    struct.pack_into(">Q", page0, 0, len(plaintext))
    uuid_raw = bytearray(16)
    uuid_raw[0:4] = struct.pack(">Q", len(plaintext))[4:8]  # overlaps size field
    for i in range(4, 16):
        uuid_raw[i] = (seed * 31 + i * 7) % 256
    page0[4:20] = uuid_raw
    magic1 = 0x11223344
    struct.pack_into(">I", page0, 8, magic1)
    struct.pack_into(">I", page0, 12, magic1 ^ MAGIC_XOR)
    struct.pack_into(">I", page0, 16, 0x03000002)
    struct.pack_into(">I", page0, 20, 4096)

    page1 = bytearray(4096)
    if not wrapped_zero:
        struct.pack_into(">I", page1, 0, 1)                       # key_id
        page1[4:69] = b"\x04" + bytes((i * 3) % 256 for i in range(64))  # EC pubkey
        page1[69:86] = b"TESTVIN1234567890"                        # VIN (17)
        struct.pack_into(">Q", page1, 86, 1750000000)              # timestamp
        page1[94:138] = bytes((seed + i) % 256 for i in range(44))  # wrapped key

    padded = plaintext + b"\x00" * ((-len(plaintext)) % 4096)
    ciphertext = b"".join(
        AES.new(KEY, AES.MODE_CBC, _page_iv(KEY, page)).encrypt(
            padded[page * 4096:(page + 1) * 4096])
        for page in range(len(padded) // 4096)
    )
    path.write_bytes(bytes(page0) + bytes(page1) + ciphertext)
    return path


def _fetcher(seen: list):
    def fetch(headers):
        seen.append(list(headers))
        return {h.file_id: KEY for h in headers}, {}
    return fetch


@unittest.skipUnless(importlib.util.find_spec("Crypto"),
                     "pycryptodome not installed (.[decrypt] / .[dev])")
class TestDecrypt(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        self.root = Path(self.td)
        self.src = self.root / "usb" / "TeslaCam"
        self.out = self.root / "staging"

    def test_roundtrip(self):
        plain = _plaintext()
        clip = _encrypt_clip(self.src / "EncryptedClips" / "SentryClips" /
                             "2026-04-01_10-00-00" / "2026-04-01_09-59-00-front.mp4",
                             plain)
        self.assertTrue(dec.is_encrypted_clip(clip))
        self.assertFalse(dec.is_plain_mp4(clip))

        header = dec.read_clip_header(clip)
        self.assertEqual(header.vin, "TESTVIN1234567890")
        self.assertEqual(header.key_id, 1)
        self.assertEqual(header.timestamp, 1750000000)
        self.assertEqual(header.plaintext_size, len(plain))
        self.assertEqual(len(header.file_id), 36)
        item = header.api_item()
        self.assertEqual(set(item), {"id", "vin", "key_id", "timestamp",
                                     "wrapped_key", "public_key"})

        dst = self.root / "back.mp4"
        self.assertEqual(dec.decrypt_file(clip, dst, KEY), len(plain))
        self.assertEqual(dst.read_bytes(), plain)

    def test_plain_mp4_not_encrypted(self):
        p = self.src / "SentryClips" / "2026-01-01_10-00-00" / "front.mp4"
        p.parent.mkdir(parents=True)
        p.write_bytes(_plaintext(2000))
        self.assertTrue(dec.is_plain_mp4(p))
        self.assertFalse(dec.is_encrypted_container(p))
        self.assertFalse(dec.is_encrypted_clip(p))

    def test_unfinalized_zero_wrapped_block(self):
        clip = _encrypt_clip(self.src / "x" / "front.mp4", _plaintext(9000),
                             wrapped_zero=True)
        self.assertTrue(dec.is_encrypted_container(clip))
        self.assertFalse(dec.is_encrypted_clip(clip))
        with self.assertRaisesRegex(ValueError, "all-zero"):
            dec.read_clip_header(clip)

        seen: list = []
        stats = dec.decrypt_tree(self.src.parent, self.out, key_fetcher=_fetcher(seen))
        self.assertEqual(seen, [])
        self.assertEqual(stats["decrypted"], 0)
        self.assertTrue(any("all-zero" in e for e in stats["errors"]))

    def test_decrypt_tree_mixed_then_ingest(self):
        plain_new = _plaintext(9000)
        enc = _encrypt_clip(
            self.src / "EncryptedClips" / "SentryClips" / "2026-04-01_10-00-00" /
            "2026-04-01_09-59-00-front.mp4", plain_new, seed=1)
        plain_old = self.src / "SentryClips" / "2026-01-01_10-00-00" / "front.mp4"
        plain_old.parent.mkdir(parents=True)
        plain_old.write_bytes(b"\x00\x00\x00\x18ftypmp42old-event")
        recent = self.src / "RecentClips" / "2026-04-01_09-00-00-front.mp4"
        recent.parent.mkdir(parents=True)
        recent.write_bytes(b"\x00\x00\x00\x18ftypmp42driving")

        stats = dec.decrypt_tree(self.root / "usb", self.out, key_fetcher=_fetcher([]))
        self.assertEqual(stats["errors"], [])
        self.assertEqual(stats["encrypted_found"], 1)
        self.assertEqual(stats["decrypted"], 1)
        self.assertEqual(stats["files_seen"], 3)
        staged = (self.out / "TeslaCam" / "EncryptedClips" / "SentryClips" /
                  "2026-04-01_10-00-00" / "2026-04-01_09-59-00-front.mp4")
        self.assertEqual(staged.read_bytes(), plain_new)
        # Source untouched.
        self.assertNotEqual(enc.read_bytes()[:12], staged.read_bytes()[:12])

        events = discover_events(self.out)
        names = sorted(e.dir.name for e in events)
        self.assertEqual(names, ["2026-01-01_10-00-00", "2026-04-01_10-00-00"])

        # Second run skips existing output.
        stats2 = dec.decrypt_tree(self.root / "usb", self.out, key_fetcher=_fetcher([]))
        self.assertEqual(stats2["decrypted"], 0)
        self.assertGreaterEqual(stats2["skipped_existing"], 1)

    def test_skip_known_events(self):
        # Events the library already has are not re-decrypted (the
        # decrypt->ingest cycle used to rewrite the whole stick's
        # staging tree on every import).
        known = _encrypt_clip(
            self.src / "EncryptedClips" / "SentryClips" / "2026-04-01_10-00-00" /
            "2026-04-01_09-59-00-front.mp4", _plaintext(9000), seed=5)
        new = _encrypt_clip(
            self.src / "EncryptedClips" / "SentryClips" / "2026-04-02_10-00-00" /
            "2026-04-02_09-59-00-front.mp4", _plaintext(9000), seed=6)
        seen: list = []
        stats = dec.decrypt_tree(self.src.parent, self.out, key_fetcher=_fetcher(seen),
                                 skip_event_names={"2026-04-01_10-00-00"})
        self.assertEqual(stats["errors"], [])
        self.assertEqual(stats["skipped_known"], 1)
        self.assertEqual(stats["decrypted"], 1)
        self.assertFalse(
            (self.out / "TeslaCam" / "EncryptedClips" / "SentryClips" / "2026-04-01_10-00-00" /
             "2026-04-01_09-59-00-front.mp4").exists())
        self.assertTrue(
            (self.out / "TeslaCam" / "EncryptedClips" / "SentryClips" / "2026-04-02_10-00-00" /
             "2026-04-02_09-59-00-front.mp4").exists())
        flat = [h for batch in seen for h in batch]
        self.assertEqual(len(flat), 1)  # keys fetched only for the new event

    def test_dry_run_writes_nothing(self):
        _encrypt_clip(self.src / "e" / "front.mp4", _plaintext(9000), seed=2)
        stats = dec.decrypt_tree(self.src, self.out, key_fetcher=_fetcher([]),
                                 dry_run=True)
        self.assertEqual(stats["would_decrypt"], 1)
        self.assertEqual(stats["decrypted"], 0)
        self.assertFalse((self.out / "e" / "front.mp4").exists())

    def test_output_inside_source_rejected(self):
        self.src.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "separate"):
            dec.decrypt_tree(self.src, self.src / "staging", key_fetcher=_fetcher([]))

    def test_truncated_clip_leaves_no_partial(self):
        clip = _encrypt_clip(self.src / "e" / "front.mp4", _plaintext(9000), seed=3)
        data = clip.read_bytes()
        clip.write_bytes(data[:8192 + 4096 + 100])  # one full page + a partial one
        dst = self.root / "out.mp4"
        with self.assertRaisesRegex(dec.DecryptError, "truncated"):
            dec.decrypt_file(clip, dst, KEY)
        self.assertFalse(dst.exists())
        self.assertFalse((self.root / "out.mp4.part").exists())

    def test_load_token_env_and_dotenv(self):
        self.assertEqual(
            dec.load_token(environ={"TESLA_DASHCAM_TOKEN": "Bearer abc.def"}),
            "abc.def")
        env = self.root / ".env"
        env.write_text('# comment\nTESLA_DASHCAM_TOKEN="tok123"\nOTHER=1\n',
                       encoding="utf-8")
        self.assertEqual(dec.load_token(env_file=env, environ={}), "tok123")
        with self.assertRaisesRegex(dec.DecryptError, "dashcam.tesla.com"):
            dec.load_token(env_file=self.root / "missing.env", environ={})

    def test_fetch_keys_batch_fake_session(self):
        headers_in = self.src / "e" / "front.mp4"
        _encrypt_clip(headers_in, _plaintext(9000), seed=4)
        header = dec.read_clip_header(headers_in)
        captured: dict = {}

        class FakeResp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"results": [
                    {"id": i["id"], "key": base64.b64encode(KEY).decode(),
                     "error": None} for i in captured["json"]["items"]]}

        class FakeSession:
            headers: dict = {}

            def post(self, url, json=None, timeout=None):
                captured.update(url=url, json=json, timeout=timeout,
                                headers=dict(self.headers))
                return FakeResp()

        keys, errors = dec.fetch_keys_batch("SECRET", [header], session=FakeSession())
        self.assertEqual(errors, {})
        self.assertEqual(keys, {header.file_id: KEY})
        # Only header metadata is sent - never file bytes, never the token.
        self.assertEqual(captured["url"], dec.DECRYPT_BATCH_URL)
        self.assertNotIn("SECRET", str(captured["json"]))
        self.assertEqual(captured["json"]["items"][0]["vin"], "TESTVIN1234567890")

    def test_fetch_keys_batch_401(self):
        class FakeResp:
            status_code = 401

            def raise_for_status(self):  # pragma: no cover - must not be reached
                raise AssertionError("raise_for_status should not be called")

            def json(self):
                return {}

        class FakeSession:
            def post(self, url, json=None, timeout=None):
                return FakeResp()

        with self.assertRaisesRegex(dec.TeslaAuthError, "401"):
            dec.fetch_keys_batch("bad", [], session=FakeSession())


if __name__ == "__main__":
    unittest.main()
