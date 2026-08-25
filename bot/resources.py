"""Server resource accounting, and the cache sweep that keeps it in range.

WHY THIS EXISTS
---------------
The panel runs the `bridge` engine: every account that works sends from inside
a real Chromium, and each of those costs roughly 0.7-1 GB of RAM plus a browser
profile on disk that only ever grows. That makes RAM and disk the two limits
that actually decide how much this bot can do, and until now neither was visible
anywhere. Diagnosing "why did it get slow" or "why did a job die" meant SSH-ing
in and running `free -m` by hand.

Everything here is stdlib only, reads /proc and statvfs, and never raises: a
resource card that fails is worse than no card, and requirements.txt is
deliberately minimal because a fresh server installs from it.

THE ONE THING THAT MATTERS FOR SAFETY
-------------------------------------
A Chromium profile holds two very different kinds of directory:

  PURE CACHE   Cache/, Code Cache/, GPUCache/, DawnCache/, ShaderCache/,
               Service Worker/CacheStorage/ ...
               Deleting these frees space and NOBODY is logged out. They are
               rebuilt on the next page load.

  THE SESSION  IndexedDB/, Local Storage/, Cookies, Preferences
               The Eitaa session lives in IndexedDB (see config.py). Deleting
               any of these logs that account out, and getting back in needs a
               fresh SMS code.

So the sweep in this module matches directories by name against CACHE_DIR_NAMES
ONLY, and refuses outright to touch anything named in SESSION_NAMES. That is why
a cache sweep can be a one-tap button while a full reset needs a typed
confirmation: they are not the same operation and must never share a code path.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from config import config

# ---------------------------------------------------------------- constants

#: Directory basenames that hold nothing but regenerable cache. Matched anywhere
#: inside a profile, because Chromium's layout differs between versions and
#: between a persistent context and a normal profile (some land under Default/).
CACHE_DIR_NAMES = frozenset({
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "ShaderCache",
    "GrShaderCache",
    "CacheStorage",      # under Service Worker/
    "ScriptCache",       # under Service Worker/
    "component_crx_cache",
    "extensions_crx_cache",
})

#: Anything that carries the login. NEVER deleted by a cache sweep. Deliberately
#: broad: it costs nothing to keep a file, and being wrong here costs an SMS code.
SESSION_NAMES = frozenset({
    "IndexedDB",         # <- the Eitaa session itself
    "Local Storage",
    "Session Storage",
    "Cookies",
    "Cookies-journal",
    "Preferences",
    "Login Data",
})

#: Where the Eitaa session actually lives. Used as EVIDENCE that a login
#: completed, which is a different question from "what must never be deleted".
#:
#: SESSION_NAMES cannot answer it: Chromium writes Preferences (a populated JSON
#: document) and creates the Cookies SQLite file with its schema on the very
#: first launch of a persistent context, before any login. Using that set as
#: evidence made every profile look logged in -- including the abandoned ones the
#: Dead Profiles feature exists to find -- so the feature was inert.
#:
#: The real marker is an IndexedDB origin directory for Eitaa carrying bytes.
_EVIDENCE_PARENT = "IndexedDB"
_EVIDENCE_HINT = "eitaa"


def _fmt(n: float | None) -> str:
    """Bytes as a short human string. None -> '?'."""
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit in ("B", "KB") else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


fmt_bytes = _fmt


# ------------------------------------------------------------------- system

def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


# Previous /proc/stat sample, so steal% can be computed as a DELTA without
# blocking for a sampling window. The panel is refreshed often enough that the
# gap between two calls is a meaningful interval; the first call reports None
# rather than inventing a number from boot-time totals.
_last_cpu: tuple[float, list[int]] | None = None


def cpu() -> dict:
    """Cores, load average, and steal/iowait percentages since the last call.

    `steal` is the single most useful number on a VPS: it is time the hypervisor
    gave to somebody else. Chromium taking 158-203s to boot on the old host was
    30-89% steal, not slow code, and no amount of tuning would have fixed it.
    """
    global _last_cpu
    out: dict = {"cores": os.cpu_count(), "load1": None, "load5": None,
                 "load15": None, "steal_pct": None, "iowait_pct": None,
                 "sample_s": None}
    try:
        out["load1"], out["load5"], out["load15"] = os.getloadavg()
    except OSError:
        pass

    raw = _read("/proc/stat")
    if raw:
        for line in raw.splitlines():
            if not line.startswith("cpu "):
                continue
            try:
                vals = [int(x) for x in line.split()[1:]]
            except ValueError:
                break
            now = time.time()
            prev = _last_cpu
            usable = False
            if prev and len(prev[1]) == len(vals):
                delta = [b - a for a, b in zip(prev[1], vals)]
                total = sum(delta)
                usable = total > 0
                if total > 0:
                    # /proc/stat order: user nice system idle iowait irq
                    #                   softirq steal guest guest_nice
                    if len(delta) > 7:
                        out["steal_pct"] = round(delta[7] * 100.0 / total, 1)
                    if len(delta) > 4:
                        out["iowait_pct"] = round(delta[4] * 100.0 / total, 1)
                    out["sample_s"] = round(now - prev[0], 1)
            # Two calls inside the same jiffy have nothing to measure. Keep the
            # OLDER baseline instead of replacing it, otherwise a rapidly
            # refreshed panel resets the window every time and steal is stuck on
            # "measuring..." forever. Advancing only on a usable sample means the
            # interval grows until it can be measured.
            if usable or prev is None:
                _last_cpu = (now, vals)
            break
    return out


def reconcile_limits(total: int | None, available: int | None,
                     used: int | None, cgroup_limit: int | None) -> dict:
    """Turn host RAM plus an optional cgroup ceiling into ONE coherent pair.

    Kept as a pure function on purpose: the numbers it reconciles come from two
    different worlds and mixing them produced a card that read
    "7.2GB free of 1.0GB". /proc/meminfo always describes the HOST, so inside a
    container a comfortable "28 GB available" can sit right next to a 1 GB
    ceiling and an OOM kill. Whichever limit is LOWER is the one that actually
    stops a browser from starting, so that is the one reported.

    Being pure also makes it testable: a real cgroup limit cannot be conjured on
    the machine running the suite, and this reconciliation is exactly the part
    that must not regress.
    """
    eff_total = cgroup_limit or total
    avail = available
    if cgroup_limit and used is not None:
        room = max(0, cgroup_limit - used)
        avail = room if avail is None else min(avail, room)
    if eff_total and avail is not None:
        # Free can never exceed the ceiling, whatever the host reported.
        avail = min(avail, eff_total)
    used_pct = (round(used * 100.0 / eff_total, 1)
                if (eff_total and used is not None) else None)
    return {"effective_total": eff_total, "effective_available": avail,
            "used_pct": used_pct}


def memory() -> dict:
    """RAM/swap in bytes, plus any cgroup ceiling.

    The cgroup limit matters: inside a container /proc/meminfo reports the HOST's
    memory, so a 'plenty free' reading can sit next to an OOM kill. When a limit
    is present it is the number that decides how many browsers fit.
    """
    out: dict = {"total": None, "available": None, "used": None,
                 "swap_total": None, "swap_free": None,
                 "cgroup_limit": None, "shm_total": None, "shm_free": None,
                 "effective_total": None, "effective_available": None,
                 "used_pct": None}
    raw = _read("/proc/meminfo")
    if raw:
        vals: dict[str, int] = {}
        for line in raw.splitlines():
            key, _, rest = line.partition(":")
            try:
                vals[key.strip()] = int(rest.strip().split()[0]) * 1024
            except (ValueError, IndexError):
                continue
        out["total"] = vals.get("MemTotal")
        out["available"] = vals.get("MemAvailable")
        out["swap_total"] = vals.get("SwapTotal")
        out["swap_free"] = vals.get("SwapFree")
        if out["total"] is not None and out["available"] is not None:
            out["used"] = out["total"] - out["available"]

    for p in ("/sys/fs/cgroup/memory.max",
              "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        txt = (_read(p) or "").strip()
        if txt and txt != "max":
            try:
                lim = int(txt)
            except ValueError:
                continue
            # cgroup v1 reports a sentinel near 2^63 when unlimited.
            if 0 < lim < (1 << 62):
                out["cgroup_limit"] = lim
            break

    out.update(reconcile_limits(out["total"], out["available"], out["used"],
                                out["cgroup_limit"]))

    # Chromium is unhappy with a tiny /dev/shm; --disable-dev-shm-usage exists
    # in capture/browser.py precisely because of that, so surface the size.
    try:
        st = shutil.disk_usage("/dev/shm")
        out["shm_total"], out["shm_free"] = st.total, st.free
    except OSError:
        pass
    return out


def disk(path: str | os.PathLike | None = None) -> dict:
    """Disk usage for a path (default: where the browser profiles live)."""
    target = Path(path) if path is not None else config.PROFILES_DIR
    # A path that does not exist yet (fresh install) still has a filesystem.
    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    out: dict = {"path": str(target), "total": None, "free": None, "used": None,
                 "used_pct": None}
    try:
        st = shutil.disk_usage(probe)
    except OSError:
        return out
    out.update(total=st.total, free=st.free, used=st.used)
    if st.total:
        out["used_pct"] = round(st.used * 100.0 / st.total, 1)
    return out


# ------------------------------------------------------------------ profiles

def du(root: str | os.PathLike) -> int:
    """Bytes used under a directory. Unreadable entries are skipped, not fatal."""
    total = 0
    r = Path(root)
    if not r.is_dir():
        return 0
    for dirpath, _dirnames, filenames in os.walk(r, onerror=None):
        for fn in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, fn)).st_size
            except OSError:
                continue
    return total


def _cache_dirs_in(profile: Path) -> list[Path]:
    """Every pure-cache directory inside one profile.

    Walks top-down and prunes session directories from the descent, so the sweep
    can never reach inside IndexedDB even if a future Chromium puts something
    named "Cache" under it.
    """
    found: list[Path] = []
    if not profile.is_dir():
        return found
    for dirpath, dirnames, _files in os.walk(profile, topdown=True, onerror=None):
        dirnames[:] = [d for d in dirnames if d not in SESSION_NAMES]
        for d in list(dirnames):
            if d in CACHE_DIR_NAMES:
                found.append(Path(dirpath) / d)
        # Do not descend into a directory that is itself being removed.
        dirnames[:] = [d for d in dirnames if d not in CACHE_DIR_NAMES]
    return found


def session_state(account: str) -> str | None:
    """Is a login stored in this profile? "yes", "no", or None for unknown.

    HEURISTIC, and deliberately named so. It answers "is a session stored here",
    NOT "does Eitaa still accept it" -- only opening the app can answer that, and
    session_check/ does exactly that with a browser.

    THREE outcomes, not two. An I/O or permission error is reported as unknown
    rather than folded into "no", because a caller that deletes on "no" would
    otherwise destroy a perfectly good account -- profile, cached contacts, sent
    ledger, saved peers and boost history -- because a directory was briefly
    unreadable.

    Evidence is an Eitaa IndexedDB origin directory carrying bytes; see
    _EVIDENCE_PARENT for why the broader SESSION_NAMES set cannot be used.
    """
    p = config.profile_dir(account)
    if not p.is_dir():
        return "no"
    unreadable = False

    def _onerror(_exc: OSError) -> None:
        nonlocal unreadable
        unreadable = True

    for dirpath, dirnames, _filenames in os.walk(p, topdown=True,
                                                 onerror=_onerror):
        if Path(dirpath).name == _EVIDENCE_PARENT:
            for origin in list(dirnames):
                if _EVIDENCE_HINT not in origin.lower():
                    continue
                target = Path(dirpath) / origin
                try:
                    if du(target) > 0:
                        return "yes"
                except OSError:
                    unreadable = True
        dirnames[:] = [d for d in dirnames if d not in CACHE_DIR_NAMES]
    return None if unreadable else "no"


def has_session(account: str) -> bool:
    """session_state() as a plain bool, treating unknown as "yes".

    Erring towards "there is a session" is the safe direction for every current
    caller: it keeps a profile rather than offering it for deletion.
    """
    return session_state(account) != "no"


def profile_report(accounts: list[str]) -> list[dict]:
    """Per-account disk breakdown: total, reclaimable cache, session present."""
    rows: list[dict] = []
    for acc in accounts:
        p = config.profile_dir(acc)
        cache = sum(du(c) for c in _cache_dirs_in(p))
        state = session_state(acc)
        rows.append({
            "account": acc,
            "total": du(p),
            "cache": cache,
            "session": state,                    # "yes" | "no" | None (unknown)
            "has_session": state != "no",        # safe direction: unknown -> keep
        })
    return rows


def dead_profiles(accounts: list[str]) -> tuple[list[str], list[str]]:
    """(definitely no session, could not be determined).

    Only the first list is safe to delete. The second is surfaced so an unreadable
    profile is visible rather than silently treated as either.
    """
    dead: list[str] = []
    unknown: list[str] = []
    for acc in accounts:
        state = session_state(acc)
        if state == "no":
            dead.append(acc)
        elif state is None:
            unknown.append(acc)
    return dead, unknown


def purge_cache(account: str) -> tuple[int, list[str]]:
    """Delete only the pure-cache directories of one profile.

    Returns (bytes_freed, errors). Nobody is logged out by this: the session
    lives in IndexedDB, which is pruned from the walk.

    The CALLER must make sure no browser is using this profile right now.
    Removing cache under a running Chromium risks a corrupt profile, which is
    why the panel closes the pool session for the account first.
    """
    p = config.profile_dir(account)
    freed = 0
    errors: list[str] = []
    if not p.is_dir():
        return 0, [f"{account}: no profile directory"]
    for d in _cache_dirs_in(p):
        # Belt and braces: never remove something whose name is not in the
        # allow-list, whatever the walk produced.
        if d.name not in CACHE_DIR_NAMES:
            errors.append(f"{account}: refused {d.name} (not a cache dir)")
            continue
        size = du(d)
        try:
            shutil.rmtree(d)
            freed += size
        except OSError as exc:
            errors.append(f"{account}/{d.name}: {type(exc).__name__}: {exc}")
    return freed, errors


def reclaimable(accounts: list[str]) -> int:
    """Total bytes a cache sweep would free right now."""
    return sum(r["cache"] for r in profile_report(accounts))


# ------------------------------------------------------------------ headroom

#: Measured cost of one warm Chromium on this project's hosts.
BROWSER_RAM_BYTES = 900 * 1024 * 1024


def headroom(warm: int = 0, max_open: int | None = None) -> dict:
    """How many more browsers fit, and what the binding limit is.

    With the bridge engine this is the real capacity question: a job that cannot
    get a browser cannot send at all.
    """
    mem = memory()
    d = disk()
    # memory() already reconciles host RAM with any cgroup ceiling, so there is
    # one place that decides "how much is really left" instead of two.
    avail = mem.get("effective_available")
    fits_ram = int(avail // BROWSER_RAM_BYTES) if avail else 0
    out = {
        "warm": warm,
        "max_open": max_open,
        "fits_ram": fits_ram,
        "ram_available": avail,
        "disk_free": d.get("free"),
        "limit": "ram",
    }
    if max_open is not None and max_open - warm < fits_ram:
        out["limit"] = "pool_ceiling"
    if (d.get("free") or 0) < 2 * 1024 * 1024 * 1024:
        out["limit"] = "disk"
    return out


def snapshot(accounts: list[str] | None = None,
             pool_status: dict | None = None) -> dict:
    """One call for the whole picture, for the resource card."""
    accounts = accounts or []
    warm = int((pool_status or {}).get("warm", 0) or 0)
    max_open = (pool_status or {}).get("max_open")
    profiles = profile_report(accounts)
    return {
        "cpu": cpu(),
        "memory": memory(),
        "disk": disk(),
        "root_disk": disk("/"),
        "profiles": {
            "count": len(profiles),
            "total": sum(p["total"] for p in profiles),
            "cache": sum(p["cache"] for p in profiles),
            "without_session": [p["account"] for p in profiles
                                if p["session"] == "no"],
            "unknown_session": [p["account"] for p in profiles
                                if p["session"] is None],
            "rows": profiles,
        },
        "pool": {"warm": warm, "max_open": max_open,
                 "leased": [a for a, v in ((pool_status or {}).get("accounts") or {}).items()
                            if v.get("leased")]},
        "headroom": headroom(warm, max_open),
    }
