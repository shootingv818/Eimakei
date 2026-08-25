"""Temporary browser profiles for in-flight logins.

WHY THIS EXISTS
---------------
An account IS a directory. `bot.app.list_accounts()` is a plain listing of
`PROFILES_DIR`, so whatever sits in there is an account as far as the panel is
concerned. Chromium, meanwhile, creates `user_data_dir` when it LAUNCHES --
before any code has been entered and long before we know whether the login will
succeed. Nothing removed that directory afterwards: `delete_account_files()` was
only ever called from the manual "🗑 Delete Account" button.

The result was a phantom account. A login that hit FLOOD_WAIT, a wrong code, a
320s timeout, or a Force Stop left a fully-formed profile directory behind, and
that directory then appeared in the account list, in the pager counts, and in
Multi Send as if it were a real logged-in account. Picking it produced a run
that opened a browser, found no session, and failed - with nothing pointing at
the abandoned login that created it.

"Only create the profile after a successful login" is not possible: the login
happens INSIDE the browser. So the profile is created under a name that is
deliberately not a valid account name, and is either promoted or destroyed once
the outcome is known:

    1. lease/launch as   _pending_<digits>_<token>
    2. login succeeded   -> os.replace() to <digits>          (atomic, same fs)
    3. anything else     -> rmtree, nothing is left behind
    4. process died      -> sweep() removes it on the next boot

Real account names are all digits (`account_name_for_phone` strips everything
else), so the `_pending_` prefix can never collide with one, and filtering the
prefix out of the account list is enough to hide an in-flight login.

IMPORTANT ORDERING: promote() and discard() must run when NO browser is still
using the directory. `session_pool.lease()` keeps the session WARM after a
normal exit, so the caller must close the pool entry for the pending name first
(see `bot/runner.py::_bridge_login_job`). Renaming a directory out from under a
live Chromium leaves the pool holding a session whose path no longer exists, and
the next job would launch a SECOND Chromium on the same profile - which is how
profiles get corrupted and sessions get lost.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
from pathlib import Path

from config import config

PENDING_PREFIX = "_pending_"

# _pending_<digits>_<hex token>
_PENDING_RE = re.compile(r"^" + re.escape(PENDING_PREFIX) + r"(\d+)_([0-9a-f]+)$")


def is_pending(name: str) -> bool:
    """True for a profile directory that belongs to an in-flight login."""
    return str(name or "").startswith(PENDING_PREFIX)


def new_name(phone_digits: str) -> str:
    """A fresh, collision-proof pending name for this phone.

    The token means two logins for the same number (a retry racing an abandoned
    attempt) never share a directory, so cleaning up one cannot delete the other.
    """
    digits = re.sub(r"\D", "", str(phone_digits or "")) or "0"
    return f"{PENDING_PREFIX}{digits}_{secrets.token_hex(4)}"


def phone_of(pending_name: str) -> str | None:
    """The account name a pending profile would be promoted to, or None."""
    m = _PENDING_RE.match(str(pending_name or ""))
    return m.group(1) if m else None


def list_pending() -> list[str]:
    """Every pending profile currently on disk."""
    d = config.PROFILES_DIR
    if not d.is_dir():
        return []
    try:
        return sorted(p.name for p in d.iterdir() if p.is_dir() and is_pending(p.name))
    except OSError as exc:
        print(f"[pending] cannot list {d}: {type(exc).__name__}: {exc}", flush=True)
        return []


def promote(pending: str, final: str) -> tuple[bool, str]:
    """Rename a pending profile to its real account name.

    Returns (ok, reason). `reason` is empty on success and carries a real
    explanation otherwise - a silent False here would look exactly like a login
    that never happened.
    """
    src = config.profile_dir(pending)
    dst = config.profile_dir(final)
    if not src.is_dir():
        return False, f"pending profile {pending} is gone (nothing to promote)"
    if dst.exists():
        # Re-login of an existing account: the real profile is already there and
        # is the one holding the session. Keep it and drop the pending copy.
        ok, why = discard(pending)
        if ok:
            return True, f"{final} already existed; kept it and dropped {pending}"
        return False, f"{final} already exists and {pending} could not be removed: {why}"
    try:
        os.replace(src, dst)   # atomic within one filesystem
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def discard(pending: str) -> tuple[bool, str]:
    """Delete a pending profile. Returns (ok, reason)."""
    if not is_pending(pending):
        # Refuse to point rmtree at a real account by accident.
        return False, f"refusing to discard {pending!r}: not a pending profile"
    p = config.profile_dir(pending)
    if not p.exists():
        return True, ""
    try:
        shutil.rmtree(p)
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def sweep() -> tuple[list[str], list[str]]:
    """Remove pending profiles left behind by a crash or a kill.

    Called once at startup. Returns (removed, failed) so the caller can report
    both - a sweep that could not delete something must not look like a clean
    one.
    """
    removed: list[str] = []
    failed: list[str] = []
    for name in list_pending():
        ok, why = discard(name)
        if ok:
            removed.append(name)
            print(f"[pending] swept abandoned login profile {name}", flush=True)
        else:
            failed.append(f"{name}: {why}")
            print(f"[pending] could not sweep {name}: {why}", flush=True)
    return removed, failed


def dir_size_bytes(name: str) -> int:
    """Disk used by one profile directory. 0 if it cannot be read."""
    total = 0
    root = config.profile_dir(name)
    if not root.is_dir():
        return 0
    for dirpath, _dirnames, filenames in os.walk(root, onerror=None):
        for fn in filenames:
            try:
                total += os.stat(Path(dirpath) / fn).st_size
            except OSError:
                continue
    return total
