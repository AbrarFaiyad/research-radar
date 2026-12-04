"""Token tripwire for local builds, ported from the tripwire step in template/build.yml.

scan_dir returns None when the folder is clean, "key" when the token appears in its raw, hex,
base64 or base64url form, and "unscannable" for anything odd: a link or junction, a special
file, too many files, a file over the cap, or an error while walking. Nothing is ever followed
through a link, by the scan or by wipe.
"""

from __future__ import annotations

import base64
import os
import stat
from pathlib import Path

CAP = 5 * 1024 * 1024
MAX_FILES = 2000


def _forms(token: str) -> set[bytes]:
    key = token.strip().encode()
    forms: set[bytes] = set()
    if len(key) >= 8:
        forms |= {key, key.hex().encode(), key.hex().upper().encode()}
        for off, skip in ((0, 0), (1, 2), (2, 3)):
            padded = b"\x00" * off + key
            for enc in (base64.b64encode(padded), base64.urlsafe_b64encode(padded)):
                # the last characters mix key bits with whatever follows the key
                forms.add(enc.rstrip(b"=")[skip:-2])
    return forms


def _is_link(path: str, mode: int) -> bool:
    return stat.S_ISLNK(mode) or os.path.isjunction(path)


def _raise(err: OSError) -> None:
    raise err


def _tripped(out: str, forms: set[bytes]) -> str | None:
    if _is_link(out, os.lstat(out).st_mode):
        return "unscannable"
    count = 0
    for root, dirs, files in os.walk(out, followlinks=False, onerror=_raise):
        for name in dirs + files:
            path = os.path.join(root, name)
            mode = os.lstat(path).st_mode
            if _is_link(path, mode) or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                return "unscannable"
        for name in files:
            count += 1
            path = os.path.join(root, name)
            if count > MAX_FILES or os.lstat(path).st_size > CAP:
                return "unscannable"
            with open(path, "rb") as fh:
                data = fh.read(CAP + 1)
            squashed = b"".join(data.split())
            if any(f in data or f in squashed for f in forms):
                return "key"
    return None


def scan_dir(out: Path, token: str) -> str | None:
    """None when clean, "key" for a token hit, "unscannable" for anything odd."""
    try:
        return _tripped(str(out), _forms(token))
    except Exception:  # noqa: BLE001 - any failure to check fails closed
        return "unscannable"


def wipe(path: Path) -> None:
    """Delete path and everything under it; a link or junction is removed, never followed."""
    p = str(path)
    mode = os.lstat(p).st_mode
    if _is_link(p, mode):
        os.unlink(p)
    elif stat.S_ISDIR(mode):
        os.chmod(p, 0o700)
        for name in os.listdir(p):
            wipe(Path(p, name))
        os.rmdir(p)
    else:
        os.chmod(p, stat.S_IREAD | stat.S_IWRITE)
        os.unlink(p)


def empty(path: Path) -> None:
    """Delete everything inside the folder path, keeping the folder."""
    os.chmod(path, 0o700)
    for name in os.listdir(path):
        wipe(Path(path, name))
