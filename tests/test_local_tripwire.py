import base64
import os
import subprocess
import sys

import pytest

from radar.builds.local import tripwire

KEY = "sk-ant-oat01-Zq9" + "k3Lm2" * 6


def out_with(tmp_path, blob):
    out = tmp_path / "out"
    (out / "work").mkdir(parents=True)
    (out / "status.json").write_text('{"ran": true}')
    (out / "work" / "demo.ipynb").write_bytes(b"xx " + blob + b" yy")
    return out


def link_or_junction(target, link):
    """A symlink, or on Windows without symlink rights a directory junction (also a link)."""
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError:
        if sys.platform != "win32" or not target.is_dir():
            pytest.skip("symlinks not permitted")
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True
        )


@pytest.mark.parametrize("form", ["raw", "hex", "HEX", "b64-0", "b64-1", "b64-2", "url", "wrapped"])
def test_tripwire_forms(tmp_path, form):
    kb = KEY.encode()
    b64 = base64.b64encode(kb)
    blob = {
        "raw": kb,
        "hex": kb.hex().encode(),
        "HEX": kb.hex().upper().encode(),
        "b64-0": b64,
        "b64-1": base64.b64encode(b"a" + kb),
        "b64-2": base64.b64encode(b"ab" + kb),
        "url": base64.urlsafe_b64encode(b"\xfb" + kb + b"\xff\xfe"),
        "wrapped": b"\n".join(b64[i : i + 12] for i in range(0, len(b64), 12)),
    }[form]
    assert tripwire.scan_dir(out_with(tmp_path, blob), KEY) == "key"


def test_clean_output_passes(tmp_path):
    assert tripwire.scan_dir(out_with(tmp_path, b"hello"), KEY) is None


def test_symlink_is_unscannable_and_wipe_never_follows_it(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("host file")
    out = out_with(tmp_path, b"hello")
    link_or_junction(outside, out / "work" / "link")
    assert tripwire.scan_dir(out, KEY) == "unscannable"
    tripwire.empty(out)
    assert out.is_dir() and list(out.iterdir()) == []
    assert (outside / "keep.txt").read_text() == "host file"


def test_root_link_is_unscannable(tmp_path):
    real = out_with(tmp_path, b"hello")
    root = tmp_path / "root-link"
    link_or_junction(real, root)
    assert tripwire.scan_dir(root, KEY) == "unscannable"


def test_oversize_file_is_unscannable(tmp_path):
    out = out_with(tmp_path, b"a" * (5 * 1024 * 1024 + 1))
    assert tripwire.scan_dir(out, KEY) == "unscannable"


def test_too_many_files_is_unscannable(tmp_path, monkeypatch):
    monkeypatch.setattr(tripwire, "MAX_FILES", 3)
    out = out_with(tmp_path, b"hello")
    for i in range(3):
        (out / "work" / f"f{i}.txt").write_text("x")
    assert tripwire.scan_dir(out, KEY) == "unscannable"


def test_missing_folder_is_unscannable(tmp_path):
    assert tripwire.scan_dir(tmp_path / "nope", KEY) == "unscannable"


def test_short_token_only_checks_structure(tmp_path):
    assert tripwire.scan_dir(out_with(tmp_path, b"abc"), "abc") is None


def test_wipe_removes_read_only_files(tmp_path):
    out = out_with(tmp_path, b"hello")
    ro = out / "work" / "ro.txt"
    ro.write_text("x")
    os.chmod(ro, 0o444)
    tripwire.wipe(out)
    assert not out.exists()
