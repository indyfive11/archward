"""Pacnew discovery, classification, diff rendering, action application.

Per audit C1: take_new must preserve original file ownership and mode.
"""

from __future__ import annotations

import difflib
import fnmatch
import logging
import os
import subprocess
from datetime import datetime
from pathlib import Path

from archward.models.config import PacnewConfig
from archward.models.pacnew import PacnewAction, PacnewFile, PacnewRecommendation
from archward.privilege.sudo import SudoStrategy

log = logging.getLogger(__name__)


def find_pacnew_files(roots: tuple[Path, ...] = (Path("/etc"),), since_epoch: int | None = None) -> list[Path]:
    """Find .pacnew files under `roots`. If `since_epoch` is given, keep files changed after it.

    "Changed" is the inode change time: pacman extracts files with the package's
    build time as their mtime, so a .pacnew written by this very update can
    carry an mtime older than the snapshot.

    Test-mode env var: setting `ARCHWARD_PACNEW_INCLUDE_ALL=1` bypasses the age
    filter so all .pacnew files are returned regardless of age. Used to exercise
    PacnewView's per-row buttons against pre-staged files without triggering a
    real update. Logs a warning so the override isn't silent.

    Uses `sudo find` so the scan can traverse root-only directories like /etc/sudoers.d.
    """
    include_all = os.environ.get("ARCHWARD_PACNEW_INCLUDE_ALL") == "1"
    if include_all and since_epoch is not None:
        log.warning(
            "ARCHWARD_PACNEW_INCLUDE_ALL=1 — bypassing since_epoch filter; "
            "all .pacnew files will be reported"
        )

    found: list[Path] = []
    for root in roots:
        cmd = ["sudo", "-n", "find", str(root), "-name", "*.pacnew"]
        # -n on sudo so we don't spawn askpass for what is normally a NOPASSWD
        # operation; if the user lacks NOPASSWD, we fall back to a non-sudo find
        # which may produce permission-denied warnings but still picks up most files.
        try:
            r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                # Fall back to unprivileged find.
                r = subprocess.run(
                    ["find", str(root), "-name", "*.pacnew"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            log.error("pacnew scan error for %s: %s", root, e)
            continue
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            p = Path(line)
            if since_epoch is not None and not include_all:
                try:
                    if p.stat().st_ctime <= since_epoch:
                        continue
                except OSError:
                    continue
            found.append(p)
    return sorted(set(found))


def classify(path: Path, cfg: PacnewConfig) -> PacnewFile:
    """Match `path` against config rules; first fnmatch wins.

    Rules are matched against the **original** (.pacnew-stripped) path because
    users write rules thinking about target files (e.g. `*.hook` should match
    `/etc/.../foo.hook.pacnew`, not require `*.hook.pacnew`).
    """
    spath = str(path)
    original = spath.removesuffix(".pacnew")
    for rule in cfg.rules:
        if fnmatch.fnmatch(original, rule.pattern):
            return PacnewFile(
                path=path,
                original_path=Path(original),
                recommendation=rule.strategy,
                rule_pattern=rule.pattern,
                note=rule.note,
                detected_at=datetime.now(),
            )
    return PacnewFile(
        path=path,
        original_path=Path(original),
        recommendation=cfg.default_strategy,
        rule_pattern=None,
        note=None,
        detected_at=datetime.now(),
    )


def render_diff(orig: Path, new: Path, n_context: int = 3) -> str:
    """Return a unified diff of orig vs new. Falls back to a stub on read errors."""
    try:
        a = orig.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    except OSError as e:
        return f"(could not read {orig}: {e})\n"
    try:
        b = new.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    except OSError as e:
        return f"(could not read {new}: {e})\n"
    return "".join(
        difflib.unified_diff(a, b, fromfile=str(orig), tofile=str(new), n=n_context)
    )


def pacnew_trash_dir() -> Path:
    """Where discarded .pacnew files are parked by Keep Ours (v0.4.18)."""
    from archward.config import paths

    return paths.state_dir() / "pacnew_trash"


def apply_action(pacnew: PacnewFile, action: PacnewAction, strategy: SudoStrategy) -> str | None:
    """Apply the user's chosen action to a pacnew file.

    Returns an optional informational message for the caller to surface
    (currently only Keep Ours: where the discarded .pacnew was parked).
    """
    from archward.pacman.runner import run_capture  # local import to avoid cycle

    if action is PacnewAction.LEAVE:
        return None

    if action is PacnewAction.KEEP_OURS:
        # Discard the .pacnew side — but park a copy in the trash dir first
        # (v0.4.18; previously an unrecoverable `sudo rm -f`). The copy may
        # be root-owned; that's fine, it exists to be restorable.
        trash = pacnew_trash_dir()
        trash.mkdir(parents=True, exist_ok=True)
        flat = str(pacnew.path).lstrip("/").replace("/", "_")
        dest = trash / f"{datetime.now():%Y%m%d-%H%M%S}_{flat}"
        code, _, err = run_capture(
            ["cp", "-a", str(pacnew.path), str(dest)], strategy=strategy
        )
        if code != 0:
            raise RuntimeError(f"cp -a (trash backup) failed: {err.strip()} — .pacnew not removed")
        code, _, err = run_capture(["rm", "-f", str(pacnew.path)], strategy=strategy)
        if code != 0:
            raise RuntimeError(f"rm failed: {err.strip()}")
        return f"discarded .pacnew saved to {dest}"

    if action is PacnewAction.TAKE_NEW:
        _apply_take_new(pacnew, strategy)
        return None

    if action is PacnewAction.EDIT:
        # sudoedit (v0.4.18): the plain-$EDITOR invocation could read but not
        # write /etc files unless archward ran as root. sudoedit elevates the
        # write-back while the editor itself runs unprivileged, and honors
        # SUDO_EDITOR — pinned to the user's $VISUAL/$EDITOR choice.
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vim"
        env = dict(os.environ, SUDO_EDITOR=editor)
        subprocess.run(
            ["sudoedit", str(pacnew.original_path), str(pacnew.path)],
            check=False,
            env=env,
        )
        return None

    raise ValueError(f"Unknown PacnewAction: {action}")


def _apply_take_new(pacnew: PacnewFile, strategy: SudoStrategy) -> None:
    """Replace the original with the .pacnew, preserving ownership and mode,
    atomically, using only commonly-NOPASSWD verbs (cp, rm, ln).

    v0.5.2 rewrite. The old chain (`mv` + `chown` + `chmod`) failed on
    NOPASSWD boxes — `mv`/`chown` are rarely allowlisted while `cp`/`rm`
    are (EM incident 2026-09-09: "mv failed: sudo: no password was
    provided") — and its unprivileged `orig.stat()` crashed on root-only
    directories (/etc/sudoers.d). New chain:

      1. cp -a  orig -> orig.pre-archward.bak   (recovery point, as before)
      2. cp -aL orig -> orig.archward-new       (temp in the same dir keeps
         the original's owner/mode/xattrs; -L dereferences; any stale temp
         from an earlier partial run is removed first — it may hard-link the
         live file, and cp refuses "same file")
      3. cp     pacnew -> orig.archward-new     (content into the temp;
         attributes stay — cp truncates the existing inode)
      4. ln -fT orig.archward-new orig          (GNU ln -f links to a temp
         name then renameat()s over the target: the LIVE file changes
         atomically — never a truncation window, unlike cp-over-live, which
         could leave /etc/sudoers half-written on a crash. On failure the
         live file is UNTOUCHED and the .pacnew still exists: nothing is
         restored, nothing lost)
      5. rm -f  pacnew                          (only after a successful
         swap — removing it earlier made the temp the ONLY copy of the new
         content, which the old failure path then deleted)
      6. rm -f  orig.archward-new               (drop the extra hard link; a
         failure leaves a harmless stray, named in the error)

    Symlinked originals are refused up front: both mv (replaces the link —
    broke /etc/resolv.conf's stub-resolve management) and cp (writes through
    the link AND quietly turns the `cp -a` backup into a link at the new
    content, destroying the recovery point) are wrong there — resolve those
    by hand.
    """
    from archward.pacman.runner import run_capture  # local import to avoid cycle

    orig = pacnew.original_path
    new = pacnew.path

    try:
        is_link = orig.is_symlink()
    except OSError:
        # Unreadable parent dir (root-only, e.g. /etc/sudoers.d): cannot
        # lstat unprivileged. Proceed — a hidden symlink would be REPLACED
        # by the atomic swap (the old mv semantic), and the privileged
        # `cp -a` backup of the link itself stays valid. No silent loss.
        is_link = False
    if is_link:
        raise RuntimeError(
            f"{orig} is a symlink (-> {os.readlink(orig)}): take_new would "
            "overwrite the link target or replace the link — resolve this "
            "file manually."
        )

    backup = orig.with_suffix(orig.suffix + ".pre-archward.bak")
    temp = orig.with_suffix(orig.suffix + ".archward-new")

    # 1. Recovery point. A "No such file" failure means no original exists —
    # degrade to a plain copy-into-place (perms become the .pacnew's, as the
    # old mv fallback did). The privileged cp doubles as the existence check:
    # an unprivileged stat() cannot see into root-only directories.
    code, _, err = run_capture(["cp", "-a", str(orig), str(backup)], strategy=strategy)
    if code != 0:
        if "No such file" in err:
            code, _, err = run_capture(["cp", str(new), str(orig)], strategy=strategy)
            if code != 0:
                raise RuntimeError(f"cp (no original present) failed: {err.strip()}")
            code, _, err = run_capture(["rm", "-f", str(new)], strategy=strategy)
            if code != 0:
                raise RuntimeError(f"rm of {new} failed: {err.strip()}")
            return
        raise RuntimeError(f"cp -a (backup) failed: {err.strip()}")

    # 2. Temp file carrying the original's attributes. A stale temp from an
    # earlier partial run may hard-link the live file — cp refuses "same
    # file" — so clear it first.
    run_capture(["rm", "-f", str(temp)], strategy=strategy)
    code, _, err = run_capture(["cp", "-aL", str(orig), str(temp)], strategy=strategy)
    if code != 0:
        raise RuntimeError(f"cp -aL (temp) failed: {err.strip()}")

    # 3. New content into the temp (attributes preserved by in-place truncate).
    code, _, err = run_capture(["cp", str(new), str(temp)], strategy=strategy)
    if code != 0:
        run_capture(["rm", "-f", str(temp)], strategy=strategy)
        raise RuntimeError(f"cp (content into temp) failed: {err.strip()} — live file untouched")

    # 4. Atomic swap. ln -fT renames over the target, so a FAILURE here means
    # the live file was not touched at all — nothing to restore, and the
    # .pacnew still exists for a retry (removing it before the swap made the
    # temp the only copy of the new content, which the failure path then
    # deleted — v0.5.2 bug-hunt finding).
    code, _, err = run_capture(["ln", "-fT", str(temp), str(orig)], strategy=strategy)
    if code != 0:
        ln_err = err.strip()
        run_capture(["rm", "-f", str(temp)], strategy=strategy)
        raise RuntimeError(
            f"ln -fT (swap) failed: {ln_err} — live file untouched, "
            f".pacnew kept, backup at {backup}."
        )

    # 5. Drop the .pacnew — the new content is live now. A failure just
    # leaves the .pacnew behind (it will be re-detected; harmless).
    code, _, err = run_capture(["rm", "-f", str(new)], strategy=strategy)
    if code != 0:
        run_capture(["rm", "-f", str(temp)], strategy=strategy)
        raise RuntimeError(
            f"applied, but could not remove {new}: {err.strip()} — it will "
            "be re-detected as an unresolved .pacnew; remove it manually."
        )

    # 6. Remove the temp name (orig now hard-links the same inode).
    code, _, err = run_capture(["rm", "-f", str(temp)], strategy=strategy)
    if code != 0:
        raise RuntimeError(
            f"applied, but could not remove the temp link {temp}: {err.strip()} "
            "— delete it manually (harmless leftover)."
        )


