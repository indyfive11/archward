"""Non-mutating pacman queries.

All functions return parsed Python data; none of them require sudo.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass

from archward.locale_env import c_locale_env
from archward.logging_setup import strip_ansi

log = logging.getLogger(__name__)


_QUERY_TIMEOUT_S = 30


def _run(argv: list[str]) -> tuple[int, str, str]:
    """Run a command, return (returncode, stdout, stderr). Locale forced to C."""
    try:
        r = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=_QUERY_TIMEOUT_S,
            env=c_locale_env(),
        )
    except FileNotFoundError as e:
        log.error("command not found: %s", argv[0])
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        log.warning("pacman query timed out after %ss: %s", _QUERY_TIMEOUT_S, argv)
        return 1, "", "timeout"
    return r.returncode, r.stdout, r.stderr


def list_explicit() -> list[str]:
    """pacman -Qe → just package names."""
    _, out, _ = _run(["pacman", "-Qe"])
    return [line.split()[0] for line in out.splitlines() if line]


def list_all() -> list[tuple[str, str]]:
    """pacman -Q → [(name, version), ...]."""
    _, out, _ = _run(["pacman", "-Q"])
    pairs: list[tuple[str, str]] = []
    for line in out.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            pairs.append((parts[0], parts[1]))
    return pairs


def list_foreign() -> list[tuple[str, str]]:
    """pacman -Qm → [(name, version), ...] (AUR + locally-built)."""
    _, out, _ = _run(["pacman", "-Qm"])
    pairs: list[tuple[str, str]] = []
    for line in out.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            pairs.append((parts[0], parts[1]))
    return pairs


def installed_version(pkg: str) -> str | None:
    """Return installed version of `pkg`, or None if not installed."""
    code, out, _ = _run(["pacman", "-Q", pkg])
    if code != 0 or not out:
        return None
    parts = out.split(maxsplit=1)
    return parts[1].strip() if len(parts) == 2 else None


@dataclass(frozen=True)
class PendingPkg:
    name: str
    old_version: str
    new_version: str


_PENDING_RE = re.compile(r"^(\S+)\s+(\S+)\s+->\s+(\S+)\s*$")


@dataclass(frozen=True)
class CheckupdatesResult:
    """Outcome of `checkupdates` — distinguishes "no updates" from "check failed"."""

    pending: tuple[PendingPkg, ...] = ()
    ok: bool = True
    error: str | None = None


def checkupdates() -> CheckupdatesResult:
    """Run `checkupdates`; return pending packages plus whether the check worked.

    `checkupdates` (from pacman-contrib) syncs into a separate DB at
    /tmp/checkup-db-<uid>/ — it never touches the system database, so it's safe
    to call without sudo and without risk of partial-update breakage.

    Exit codes: 0 = updates available, 2 = none pending — both trustworthy
    (ok=True). Anything else (error, timeout, binary missing) returns ok=False:
    an empty pending list then means "unknown", not "nothing pending".
    """
    if not shutil.which("checkupdates"):
        return CheckupdatesResult(ok=False, error="checkupdates not installed (pacman-contrib)")
    code, out, err = _run(["checkupdates"])
    if code not in (0, 2):
        reason = "checkupdates timed out" if err == "timeout" else f"checkupdates exited {code}"
        log.warning("%s", reason)
        return CheckupdatesResult(ok=False, error=reason)
    pending: list[PendingPkg] = []
    for line in out.splitlines():
        m = _PENDING_RE.match(line.strip())
        if not m:
            continue
        pending.append(PendingPkg(m.group(1), m.group(2), m.group(3)))
    return CheckupdatesResult(pending=tuple(pending))


@dataclass(frozen=True)
class TransactionPreview:
    """Result of `pacman -Sup` — what pacman *would* do for `-Syu`."""

    package_count: int
    replacements: tuple[tuple[str, str], ...]
    conflicts: tuple[str, ...]
    raw: str


def checkup_db_path() -> str:
    """The private sync DB checkupdates maintains (and archward reuses).

    Mirrors checkupdates' own resolution: $CHECKUPDATES_DB wins, else
    ${TMPDIR:-/tmp}/checkup-db-<UID> — bash's :- also covers TMPDIR set but
    EMPTY, which os.environ.get alone would not (pre-v0.5.2 bug: an empty
    TMPDIR produced "/checkup-db-<uid>").
    """
    import os

    explicit = os.environ.get("CHECKUPDATES_DB")
    if explicit:
        return explicit
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return f"{tmp}/checkup-db-{os.getuid()}"


def preview_transaction() -> TransactionPreview:
    """Run `pacman -Sup --print-format '%n %v'` to preview without acting.

    `-Sup` operates on a locally-cached DB. The *system* DB is only updated by
    `pacman -Sy` which archward never runs standalone. So instead we use the
    checkupdates fake DB (see checkup_db_path), which is freshly synced by our
    prior `checkupdates()` call in the same pipeline. If that DB doesn't exist
    yet (caller skipped checkupdates), fall back to the system DB and accept
    that the preview may be empty.

    Replacements and dependency errors surface in stderr. NOTE (v0.5.2,
    proven live): `--print` SKIPS the conflicting-packages check entirely, so
    a removal-requiring conflict is INVISIBLE here — that class is covered by
    `probe_conflicts()` below, not by this preview.
    """
    import os

    checkup_db = checkup_db_path()
    cmd = ["pacman", "-Sup", "--print-format", "%n %v"]
    if os.path.isdir(checkup_db):
        cmd = ["pacman", "--dbpath", checkup_db, *cmd[1:]]
    code, out, err = _run(cmd)
    pkg_count = sum(1 for line in out.splitlines() if line.strip())
    # Replacements look like:  ":: <old> will be replaced by <repo>/<new>"
    repl_re = re.compile(r":: (\S+) will be replaced by \S+?/(\S+)")
    replacements = tuple(
        (m.group(1), m.group(2)) for m in repl_re.finditer(err + "\n" + out)
    )
    # Surfaced lines: stderr "warning:"/"error:" lines, and — when the
    # resolution itself failed (rc!=0, previously ignored) — the ":: …"
    # detail lines that say WHY (e.g. "installing X breaks dependency 'Y'
    # required by Z"), which used to be dropped.
    conflicts = [
        strip_ansi(line).strip()
        for line in err.splitlines()
        if line.lower().startswith(("warning:", "error:"))
    ]
    if code != 0:
        conflicts.extend(
            strip_ansi(line).strip()
            for line in err.splitlines()
            if line.startswith(":: ")
        )
    return TransactionPreview(
        package_count=pkg_count,
        replacements=replacements,
        conflicts=tuple(dict.fromkeys(conflicts)),
        raw=err + ("\n" if err else "") + out,
    )


@dataclass(frozen=True)
class ConflictProbe:
    """Result of the fakeroot dry-prepare conflict probe (v0.5.2).

    status:
      "clean"   — pacman reached "Proceed with installation?" (or had nothing
                  to do): the transaction prepares without conflicts.
      "blocked" — prepare failed on the removable-conflict class; `conflicts`
                  holds the (new_pkg, other_pkg) pairs pacman named, `detail`
                  the filtered ::/error lines.
      "failed"  — prepare failed for a reason no prompt can fix (dependency
                  breakage etc.); `reason` carries the first error line,
                  `detail` the specifics. The update WILL fail either way.
      "skip"    — the probe could not run or could not classify; `reason`
                  says why. A skip is NOT evidence of a clean transaction.
    """

    status: str
    conflicts: tuple[tuple[str, str], ...] = ()
    detail: tuple[str, ...] = ()
    reason: str | None = None


_PROBE_TIMEOUT_S = 90

# Conflict summary as pacman prints it on stdout: ":: new-ver and old-ver are
# in conflict" (optionally "(…)" detail). Versions ride on the names; split
# them off for the report.
_CONFLICT_SUMMARY_RE = re.compile(r"^:: (\S+) and (\S+) are in conflict")


def _strip_pkgver(token: str) -> str:
    """'plasma-workspace-6.8.2-1.1' -> 'plasma-workspace'.

    pacman prints name-pkgver-pkgrel; pkgver/pkgrel never contain '-' (the
    epoch uses ':'), so dropping the last two dash-fields is exact — a
    leading-digit heuristic mangled qt6-3d and xorg-fonts-75dpi.
    """
    parts = token.rsplit("-", 2)
    return parts[0] if len(parts) == 3 else token


def probe_conflicts(extra_args: tuple[str, ...] = ()) -> ConflictProbe:
    """Dry-run the real transaction prepare under fakeroot to catch the one
    class `-Sup` cannot see: an installed package that must be removed.

    `fakeroot pacman -Su --dbpath <checkup-db>` with stdin closed answers
    every prompt with pacman's own default — identical to --noconfirm — so a
    removal conflict aborts at prepare ("unresolvable package conflicts"),
    and a CLEAN transaction stops at "Proceed with installation?" (default on
    EOF never fires because the probe classifies on the prompt's presence and
    the process is torn down; belt-and-braces: a scratch --cachedir and
    --logfile /dev/null mean even a runaway cannot touch the system).

    Known approximation: a ":: Replace X? [Y/n]" prompt gets No here where
    --noconfirm answers Yes; when replacements are pending the caller labels
    the result approximate. Classification is positive-control based — rc=1
    is ambiguous (conflict abort, user abort, locked DB all exit 1), so only
    recognized output classifies, everything else is a loud SKIP.
    """
    import os
    import shutil
    import signal as _signal
    import subprocess
    import tempfile

    from archward.locale_env import c_locale_env

    if shutil.which("fakeroot") is None:
        return ConflictProbe(status="skip", reason="fakeroot not installed")
    db = checkup_db_path()
    if not os.path.isdir(db):
        return ConflictProbe(status="skip", reason=f"checkupdates DB missing ({db})")

    scratch_cache = tempfile.mkdtemp(prefix="archward-probe-cache-")
    argv = [
        "fakeroot", "--", "pacman", "-Su",
        "--dbpath", db,
        "--cachedir", scratch_cache,
        "--logfile", "/dev/null",
        "--noprogressbar", "--color=never",
        # The user's extra_args (--ignore=pkg in particular) shape the real
        # transaction — without them the probe reports conflicts the real
        # run would never hit.
        *extra_args,
    ]
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env=c_locale_env(dict(os.environ)),
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=_PROBE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            # fakeroot is a wrapper script that doesn't exec its child —
            # killing only the leader orphans pacman, which keeps holding
            # the checkup-db lock. Kill the whole session: TERM first so
            # pacman's handler releases the lock, then KILL.
            try:
                os.killpg(proc.pid, _signal.SIGTERM)
                proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, ProcessLookupError, PermissionError):
                try:
                    # NOTE: on this path fakeroot's cleanup trap never runs,
                    # so its faked daemon may be orphaned — accepted; the
                    # TERM path (first resort) exits cleanly.
                    os.killpg(proc.pid, _signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.communicate()
            return ConflictProbe(
                status="skip", reason=f"probe timed out after {_PROBE_TIMEOUT_S}s"
            )
    except OSError as e:
        return ConflictProbe(status="skip", reason=f"probe failed to start: {e}")
    except Exception as e:  # noqa: BLE001 — the probe must never sink a run
        return ConflictProbe(status="skip", reason=f"probe error: {e}")
    finally:
        shutil.rmtree(scratch_cache, ignore_errors=True)

    return _classify_probe_output(out, err)


def _classify_probe_output(out: str, err: str) -> ConflictProbe:
    """Positive-control classification of the probe's captured streams.

    rc alone cannot classify — a conflict abort, a declined Proceed, and a
    locked DB all exit 1 — so only recognized output gets a verdict and
    everything else is a loud SKIP (a skip is never evidence of clean).
    """
    merged = out + "\n" + err
    lines = [strip_ansi(ln).strip() for ln in merged.splitlines()]

    if "failed to prepare transaction" in merged:
        pairs: list[tuple[str, str]] = []
        for ln in lines:
            m = _CONFLICT_SUMMARY_RE.match(ln)
            if m:
                pair = (_strip_pkgver(m.group(1)), _strip_pkgver(m.group(2)))
                if pair not in pairs:
                    pairs.append(pair)
        detail = tuple(
            dict.fromkeys(
                ln for ln in lines
                if ln.lower().startswith("error:")
                or ("in conflict" in ln or "breaks dependency" in ln
                    or "unable to satisfy" in ln)
            )
        )
        if pairs and "(conflicting dependencies)" in merged:
            return ConflictProbe(status="blocked", conflicts=tuple(pairs), detail=detail)
        # Prepare failed but not on the ask-to-remove class (dependency
        # breakage, etc.) — no decision fixes it; report honestly.
        first_error = next(
            (ln for ln in lines if ln.lower().startswith("error:")),
            "failed to prepare transaction",
        )
        return ConflictProbe(status="failed", detail=detail, reason=first_error)

    if "Proceed with installation?" in merged or "there is nothing to do" in merged:
        return ConflictProbe(status="clean")

    first_error = next(
        (ln for ln in lines if ln.lower().startswith("error:")), "unrecognized output"
    )
    return ConflictProbe(status="skip", reason=first_error)


def vercmp(a: str, b: str) -> int:
    """Compare two pacman version strings using pacman's `vercmp`.

    Returns:
        -1, 0, or 1 for a<b, a==b, a>b. Honors epoch prefixes (`1:`), pkgrel
        suffixes (`-1`, `-1.2`), alpha/beta/rc tokens — same rules pacman
        uses internally for dependency resolution and upgrade ordering.

    Falls back to lexical comparison if the `vercmp` binary is somehow
    unavailable (it ships with pacman, so this is mostly defensive).
    """
    code, out, _ = _run(["vercmp", a, b])
    if code != 0:
        if a == b:
            return 0
        return -1 if a < b else 1
    try:
        result = int(out.strip())
    except ValueError:
        return 0
    # vercmp returns the raw difference; normalize to -1/0/+1.
    if result < 0:
        return -1
    if result > 0:
        return 1
    return 0


def scan_pacman_log(since_epoch: int, max_lines: int = 500) -> tuple[int, int, list[str]]:
    """Tail /var/log/pacman.log, count [ALPM] error/warning entries newer than `since_epoch`.

    No sudo — /var/log/pacman.log is mode 644 by default.
    Returns (error_count, warning_count, sample_lines).
    """
    log_path = "/var/log/pacman.log"
    code, out, _ = _run(["tail", "-n", str(max_lines), log_path])
    if code != 0:
        return 0, 0, []
    err_re = re.compile(r"^\[(.+?)\] \[ALPM\] error", re.IGNORECASE)
    warn_re = re.compile(r"^\[(.+?)\] \[ALPM\] warning", re.IGNORECASE)
    errors = 0
    warnings = 0
    samples: list[str] = []
    for line in out.splitlines():
        if err_re.match(line):
            errors += 1
            if len(samples) < 10:
                samples.append(line)
        elif warn_re.match(line):
            warnings += 1
            if len(samples) < 10:
                samples.append(line)
    return errors, warnings, samples
