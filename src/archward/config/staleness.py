"""Detect a config file changed on disk after it was loaded (v0.5.2, #6a).

A long-lived GUI loads config.toml once; a hand-edit to the file is invisible
until restart (proven live 2026-08-15: a run verify-FAILed on a service that
had been removed from the file two days earlier — the GUI predated the edit).
The GUI stamps the file at every (re)load and warns at run start when the
on-disk file no longer matches the stamp.

Qt-free so it unit-tests headless.
"""

from __future__ import annotations

import os
from pathlib import Path

# (st_mtime_ns, st_ino, st_size) — not mtime alone, and compared with `!=`
# rather than `>`: a restore-from-backup (`cp -a`/`mv` of a .bak) gives an
# OLDER mtime yet is still a change, and the loader's atomic write
# (os.replace) always produces a new inode, so even a same-tick rewrite is
# caught. None = the file did not exist at stamp time.
ConfigStamp = tuple[int, int, int] | None


def config_stamp(path: Path | None) -> ConfigStamp:
    """Fingerprint `path` as it exists right now (None if absent/unreadable)."""
    if path is None:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ino, st.st_size)


def is_stale(path: Path | None, stamp: ConfigStamp) -> bool:
    """True when the file on disk no longer matches `stamp`.

    A None stamp (file absent when loaded — e.g. first run before the loader
    wrote defaults) compared against a now-present file reads as stale only
    if the caller didn't re-stamp after the load; callers stamp BEFORE the
    load and re-stamp after when the before-stamp was None.
    """
    if path is None:
        return False
    return config_stamp(path) != stamp
