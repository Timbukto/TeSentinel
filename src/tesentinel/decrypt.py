"""Batch-decrypt Tesla 2026.20+ encrypted dashcam/Sentry clips before ingest.

Since firmware 2026.20, clips on the USB drive are per-file eCryptfs-style
containers (AES-128-CBC, 4096-byte pages), not plain MP4s. Each clip's AES
file key is wrapped for Tesla's cloud: a decryptor sends only the header
metadata (file UUID, VIN, key_id, timestamp, wrapped key, EC public key) to
``POST https://dashcam.tesla.com/api/1/decrypt/batch`` with a Tesla Bearer
token, gets the per-file key back, and decrypts locally. Video bytes never
leave the machine.

Scheme reverse-engineered from dashcam.tesla.com; see
https://github.com/XGxF3/tesla-dashcam-decrypt (MIT) WRITEUP.md.

Safety invariants:

- The source tree (USB stick) is only ever read. Output must be a separate
  tree (never inside, or containing, the source).
- The Tesla token is read from an environment variable or a gitignored
  ``.env`` file only -- never a CLI argument, never logged, never committed.
- ``event.json`` / ``thumb.png`` containers use a different in-car
  (``_CONSOLE``) passphrase key that never leaves the vehicle; they are not
  decryptable off-car and are ignored here (only ``.mp4`` files are staged).
"""
from __future__ import annotations

import base64
import hashlib
import os
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

DECRYPT_BATCH_URL = "https://dashcam.tesla.com/api/1/decrypt/batch"
TOKEN_ENV_VARS = ("TESLA_DASHCAM_TOKEN", "TESLA_TOKEN")

PAGE_SIZE = 4096
# Header page 0 (offset 0): plaintext size u64 BE, magic pair at 8/12 with
# u32@8 XOR u32@12 == MAGIC_XOR, metadata offset u32@20 == 0x1000.
# Header page 1 (offset 0x1000): key_id, EC public key, VIN, timestamp, wrapped key.
# Ciphertext starts at 0x2000.
MAGIC_XOR = 0x3C81B7F5
METADATA_OFFSET = 0x1000
CIPHERTEXT_OFFSET = 0x2000
UUID_OFFSET = 4
UUID_SIZE = 16
KEY_ID_OFFSET = 0x1000
PUBLIC_KEY_OFFSET = KEY_ID_OFFSET + 4
PUBLIC_KEY_SIZE = 65
VIN_OFFSET = PUBLIC_KEY_OFFSET + PUBLIC_KEY_SIZE
VIN_SIZE = 17
TIMESTAMP_OFFSET = VIN_OFFSET + VIN_SIZE
TIMESTAMP_SIZE = 8
WRAPPED_KEY_OFFSET = TIMESTAMP_OFFSET + TIMESTAMP_SIZE
WRAPPED_KEY_SIZE = 44
VIDEO_SUFFIXES = {".mp4"}

_INSTALL_HINT = 'install the decrypt extra: pip install -e ".[decrypt]"'


class DecryptError(RuntimeError):
    """Decryption cannot proceed (missing deps/token, Tesla API failure)."""


class TeslaAuthError(DecryptError):
    """Tesla rejected the token (expired or wrong account)."""


@dataclass(frozen=True)
class ClipHeader:
    """Ownership metadata read from an encrypted clip's header page."""

    file_id: str
    vin: str
    key_id: int
    timestamp: int
    wrapped_key_b64: str
    public_key_b64: str
    plaintext_size: int

    def api_item(self) -> dict:
        return {
            "id": self.file_id,
            "vin": self.vin,
            "key_id": self.key_id,
            "timestamp": self.timestamp,
            "wrapped_key": self.wrapped_key_b64,
            "public_key": self.public_key_b64,
        }


def is_plain_mp4(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(8)[4:8] == b"ftyp"
    except OSError:
        return False


def _read_header_page(path: Path) -> bytes:
    with path.open("rb") as fh:
        return fh.read(CIPHERTEXT_OFFSET)


def is_encrypted_container(path: Path) -> bool:
    """True if *path* has the Tesla eCryptfs-style container header."""
    path = Path(path)
    try:
        if path.stat().st_size < CIPHERTEXT_OFFSET + PAGE_SIZE:
            return False
        head = _read_header_page(path)
    except OSError:
        return False
    if len(head) < CIPHERTEXT_OFFSET or head[4:8] == b"ftyp":
        return False
    magic = struct.unpack(">I", head[8:12])[0] ^ struct.unpack(">I", head[12:16])[0]
    metadata_offset = struct.unpack(">I", head[20:24])[0]
    return magic == MAGIC_XOR and metadata_offset == METADATA_OFFSET


def _wrapped_block_present(head: bytes) -> bool:
    block = head[KEY_ID_OFFSET:WRAPPED_KEY_OFFSET + WRAPPED_KEY_SIZE]
    return any(block)


def is_encrypted_clip(path: Path) -> bool:
    """True if *path* is an encrypted clip whose wrapped-key block is present.

    A container with an all-zero wrapped-key block was copied mid-write and
    can never be decrypted (see ``read_clip_header``).
    """
    path = Path(path)
    if not is_encrypted_container(path):
        return False
    return _wrapped_block_present(_read_header_page(path))


def _format_uuid(raw: bytes) -> str:
    h = raw.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def read_clip_header(path: Path) -> ClipHeader:
    """Read the API metadata + plaintext size from an encrypted clip."""
    path = Path(path)
    if not is_encrypted_container(path):
        raise ValueError(f"not a Tesla encrypted clip: {path}")
    head = _read_header_page(path)
    if not _wrapped_block_present(head):
        raise ValueError(
            f"{path.name}: wrapped-key block is all-zero (clip copied while "
            "the car was still writing it) - this clip can never be decrypted"
        )
    plaintext_size = struct.unpack(">Q", head[0:8])[0]
    if plaintext_size <= 0:
        raise ValueError(f"{path.name}: invalid plaintext size in header")
    public_key = head[PUBLIC_KEY_OFFSET:PUBLIC_KEY_OFFSET + PUBLIC_KEY_SIZE]
    if not public_key.startswith(b"\x04"):
        raise ValueError(f"{path.name}: invalid EC public key in header")
    vin = head[VIN_OFFSET:VIN_OFFSET + VIN_SIZE].decode("ascii", "ignore").rstrip("\x00")
    if len(vin) != VIN_SIZE:
        raise ValueError(f"{path.name}: invalid VIN in header")
    return ClipHeader(
        file_id=_format_uuid(head[UUID_OFFSET:UUID_OFFSET + UUID_SIZE]),
        vin=vin,
        key_id=struct.unpack(">I", head[KEY_ID_OFFSET:KEY_ID_OFFSET + 4])[0],
        timestamp=struct.unpack(
            ">Q", head[TIMESTAMP_OFFSET:TIMESTAMP_OFFSET + TIMESTAMP_SIZE])[0],
        wrapped_key_b64=base64.b64encode(
            head[WRAPPED_KEY_OFFSET:WRAPPED_KEY_OFFSET + WRAPPED_KEY_SIZE]).decode("ascii"),
        public_key_b64=base64.b64encode(public_key).decode("ascii"),
        plaintext_size=plaintext_size,
    )


def _page_iv(key: bytes, page: int) -> bytes:
    material = bytearray(32)
    root = hashlib.md5(key).digest()
    material[:len(root)] = root
    page_bytes = str(page).encode("ascii")
    material[len(root):len(root) + len(page_bytes)] = page_bytes
    return hashlib.md5(bytes(material)).digest()


def decrypt_file(src: Path, dst: Path, key: bytes) -> int:
    """Decrypt one encrypted clip to *dst* (atomically via a ``.part`` file)."""
    if len(key) != 16:
        raise DecryptError(f"AES-128 key must be 16 bytes, got {len(key)}")
    try:
        from Crypto.Cipher import AES
    except ImportError as exc:
        raise DecryptError(f"pycryptodome is required to decrypt: {_INSTALL_HINT}") from exc

    src, dst = Path(src), Path(dst)
    header = read_clip_header(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    written = 0
    try:
        with src.open("rb") as fin, tmp.open("wb") as fout:
            fin.seek(CIPHERTEXT_OFFSET)
            page = 0
            while written < header.plaintext_size:
                ciphertext = fin.read(PAGE_SIZE)
                if len(ciphertext) != PAGE_SIZE:
                    raise DecryptError(
                        f"{src.name}: truncated ciphertext "
                        f"({written} of {header.plaintext_size} plaintext bytes)")
                plaintext = AES.new(key, AES.MODE_CBC, _page_iv(key, page)).decrypt(ciphertext)
                remaining = header.plaintext_size - written
                fout.write(plaintext[:remaining])
                written += min(remaining, len(plaintext))
                page += 1
        tmp.replace(dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return written


# -- token handling (env / gitignored .env only; never logged) ---------------

def parse_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in Path(path).read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_token(env_file: str | Path | None = None,
               environ: dict | None = None) -> str:
    """Resolve the Tesla Bearer token from the environment or a ``.env`` file."""
    environ = os.environ if environ is None else environ
    token = ""
    for var in TOKEN_ENV_VARS:
        token = (environ.get(var) or "").strip()
        if token:
            break
    if not token:
        dotenv = Path(env_file) if env_file else Path(".env")
        if dotenv.is_file():
            values = parse_dotenv(dotenv)
            for var in TOKEN_ENV_VARS:
                token = (values.get(var) or "").strip()
                if token:
                    break
    if token.lower().startswith("bearer "):
        token = token[len("bearer "):].strip()
    if not token:
        raise DecryptError(
            "no Tesla token found. Set TESLA_DASHCAM_TOKEN in a gitignored "
            ".env file in the working directory (see .env.example). To get "
            "one: open https://dashcam.tesla.com in a browser, sign in with "
            "the Tesla account linked to the vehicle when the clips were "
            "recorded, open DevTools (F12) -> Network, drop any encrypted "
            "clip on the page, copy the Authorization: Bearer value from an "
            "/api/1/ request. Tokens expire - fetch a fresh one per batch; "
            "never commit or share it.")
    return token


# -- Tesla key API ------------------------------------------------------------

def fetch_keys_batch(token: str, headers: list[ClipHeader], session=None,
                     timeout: int = 30) -> tuple[dict[str, bytes], dict[str, str]]:
    """POST header metadata to Tesla; return ({file_id: key}, {file_id: error})."""
    if session is None:
        try:
            import requests
        except ImportError as exc:
            raise DecryptError(f"requests is required to fetch keys: {_INSTALL_HINT}") from exc
        session = requests.Session()
        session.headers.update({
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Origin": "https://dashcam.tesla.com",
            "Referer": "https://dashcam.tesla.com/",
        })
    payload = {"items": [h.api_item() for h in headers]}
    resp = session.post(DECRYPT_BATCH_URL, json=payload, timeout=timeout)
    if getattr(resp, "status_code", None) == 401:
        raise TeslaAuthError(
            "Tesla rejected the token (401): expired, or not the account "
            "linked to the vehicle when the clips were recorded. Fetch a "
            "fresh token from https://dashcam.tesla.com and retry.")
    resp.raise_for_status()
    keys: dict[str, bytes] = {}
    errors: dict[str, str] = {}
    for result in (resp.json() or {}).get("results", []):
        file_id = result.get("id", "")
        if result.get("error"):
            errors[file_id] = str(result["error"])
            continue
        try:
            key = base64.b64decode(result.get("key") or "", validate=True)
        except Exception:
            errors[file_id] = "Tesla returned a malformed key"
            continue
        if len(key) != 16:
            errors[file_id] = f"Tesla returned a {len(key)}-byte key, expected 16"
            continue
        keys[file_id] = key
    return keys, errors


# -- tree staging -------------------------------------------------------------

def find_video_files(root: Path) -> list[Path]:
    return sorted(
        p for p in Path(root).rglob("*")
        if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES
    )


def _copy_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    try:
        shutil.copy2(src, tmp)
        tmp.replace(dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


KeyFetcher = Callable[[list[ClipHeader]], "tuple[dict[str, bytes], dict[str, str]]"]


def decrypt_tree(source: str | Path, output: str | Path, token: str | None = None, *,
                 env_file: str | Path | None = None, batch_size: int = 20,
                 skip_existing: bool = True, dry_run: bool = False,
                 copy_plain: bool = True, key_fetcher: KeyFetcher | None = None,
                 skip_event_names: set[str] | None = None) -> dict:
    """Stage a decrypt-only mirror of *source* under *output*.

    Encrypted ``.mp4`` files are decrypted (keys fetched in batches unless
    *key_fetcher* is injected); plain MP4s are copied through so the output
    is a complete tree the normal ingest can consume. Relative paths are
    preserved. The source is never written to. With ``dry_run=True`` keys are
    fetched/validated but nothing is written.
    """
    src_root = Path(source).resolve()
    out_root = Path(output).resolve()
    if not src_root.is_dir():
        raise FileNotFoundError(f"source not found: {src_root}")
    if src_root == out_root or src_root in out_root.parents or out_root in src_root.parents:
        raise ValueError("decrypt output must be separate from the source tree "
                         "(never write into the USB stick being read)")
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    stats = {
        "source": str(src_root),
        "output": str(out_root),
        "dry_run": bool(dry_run),
        "files_seen": 0,
        "encrypted_found": 0,
        "plain_copied": 0,
        "decrypted": 0,
        "would_decrypt": 0,
        "skipped_existing": 0,
        "skipped_known": 0,
        "bytes_written": 0,
        "errors": [],
    }

    plain: list[tuple[Path, Path]] = []
    encrypted: list[tuple[Path, Path, ClipHeader]] = []
    for f in find_video_files(src_root):
        stats["files_seen"] += 1
        # Events the library already has don't need re-decrypting (the
        # decrypt+ingest cycle used to rewrite the whole stick's staging
        # tree on every import just to be deduped downstream).
        if skip_event_names and f.parent.name in skip_event_names:
            stats["skipped_known"] += 1
            continue
        dst = out_root / f.relative_to(src_root)
        if is_encrypted_clip(f):
            stats["encrypted_found"] += 1
            try:
                header = read_clip_header(f)
            except ValueError as exc:
                stats["errors"].append(f"{f.relative_to(src_root)}: {exc}")
                continue
            encrypted.append((f, dst, header))
        elif is_encrypted_container(f):
            stats["errors"].append(
                f"{f.relative_to(src_root)}: encrypted container with an "
                "all-zero wrapped-key block (copied mid-write) - cannot be decrypted")
        elif is_plain_mp4(f):
            plain.append((f, dst))
        else:
            stats["errors"].append(
                f"{f.relative_to(src_root)}: not a plain MP4 and not a Tesla "
                "encrypted container (no ftyp / no container magic) - skipping")

    worklist: list[tuple[Path, Path, ClipHeader]] = []
    for src, dst, header in encrypted:
        if skip_existing and dst.exists():
            stats["skipped_existing"] += 1
        else:
            worklist.append((src, dst, header))

    if worklist:
        if key_fetcher is None:
            resolved = token or load_token(env_file)
            fetcher: KeyFetcher = lambda hdrs: fetch_keys_batch(resolved, hdrs)  # noqa: E731
        else:
            fetcher = key_fetcher
        by_id = {h.file_id: (s, d, h) for s, d, h in worklist}
        for start in range(0, len(worklist), batch_size):
            batch = worklist[start:start + batch_size]
            keys, api_errors = fetcher([h for _, _, h in batch])
            for file_id, message in api_errors.items():
                rel = by_id[file_id][0].relative_to(src_root) if file_id in by_id else file_id
                stats["errors"].append(f"{rel}: Tesla key API: {message}")
            for src, dst, header in batch:
                key = keys.get(header.file_id)
                if key is None:
                    if header.file_id not in api_errors:
                        stats["errors"].append(
                            f"{src.relative_to(src_root)}: Tesla returned no key for this clip")
                    continue
                if dry_run:
                    stats["would_decrypt"] += 1
                    continue
                try:
                    stats["bytes_written"] += decrypt_file(src, dst, key)
                    stats["decrypted"] += 1
                except Exception as exc:  # per-file isolation: keep staging the rest
                    stats["errors"].append(f"{src.relative_to(src_root)}: {exc}")

    if not dry_run and copy_plain:
        for src, dst in plain:
            if skip_existing and dst.exists():
                stats["skipped_existing"] += 1
                continue
            try:
                _copy_atomic(src, dst)
                stats["plain_copied"] += 1
                stats["bytes_written"] += dst.stat().st_size
            except OSError as exc:
                stats["errors"].append(f"{src.relative_to(src_root)}: {exc}")

    return stats
