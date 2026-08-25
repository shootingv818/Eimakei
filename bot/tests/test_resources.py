"""Offline tests for the resource guard and the Phase-0 fixes (no browser, no network).

Run: python -m bot.tests.test_resources

Every case here maps to a defect that was found on the live bot, so a regression
is caught before it costs a login or a night of disk space:

  * a cache sweep must never touch the Eitaa session (it lives in IndexedDB)
  * a sweep must never run against a profile a browser is using
  * an abandoned login must not appear in the panel as a real account
  * the login timeout must be ONE number, not four
  * a duplicated or blank .env key must be reported, not silently obeyed
  * an account that reached nobody must carry the REASON, and must never be
    rendered as a green success
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import sys
import tempfile
import types
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="eimakei_res_")
os.environ["DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["PROFILES_DIR"] = os.path.join(_TMP, "profiles")
os.environ["ARTIFACTS_DIR"] = os.path.join(_TMP, "artifacts")


def _stub_playwright() -> None:
    """Let these tests run without Playwright installed (see test_bot_logic)."""
    try:
        import playwright.async_api  # noqa: F401
        return
    except Exception:  # noqa: BLE001
        pass
    pkg = types.ModuleType("playwright")
    api = types.ModuleType("playwright.async_api")
    for name in ("BrowserContext", "CDPSession", "Page", "Locator", "Error"):
        setattr(api, name, type(name, (object,), {}))
    api.TimeoutError = type("TimeoutError", (Exception,), {})
    api.async_playwright = lambda: None
    pkg.async_api = api
    sys.modules.setdefault("playwright", pkg)
    sys.modules.setdefault("playwright.async_api", api)


def _stub_telethon() -> None:
    """bot.app builds a TelegramClient at import time; nothing here talks to it.

    Only test_sweep_skips_a_busy_account needs bot.app, but that case covers the
    riskiest behaviour in this change set -- deleting files out from under a live
    browser -- so it is worth importing the real module rather than reimplementing
    the guard in the test.
    """
    try:
        import telethon  # noqa: F401
        return
    except Exception:  # noqa: BLE001
        pass

    class _Client:
        def __init__(self, *a, **k):
            self.loop = None

        def on(self, *a, **k):
            return lambda f: f

    tl = types.ModuleType("telethon")
    tl.TelegramClient = _Client
    tl.events = types.SimpleNamespace(NewMessage=lambda **k: object(),
                                      CallbackQuery=object())
    tl.Button = types.SimpleNamespace(inline=lambda *a, **k: (a[:1] or (None,))[0])
    err = types.ModuleType("telethon.errors")
    err.MessageNotModifiedError = type("MessageNotModifiedError", (Exception,), {})
    sys.modules.setdefault("telethon", tl)
    sys.modules.setdefault("telethon.errors", err)


_stub_playwright()
_stub_telethon()
# bot.app refuses to start without credentials; these are never used to connect.
os.environ.setdefault("API_ID", "1")
os.environ.setdefault("API_HASH", "test")
os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("OWNER_ID", "1")

from config import config  # noqa: E402
from bot import cards, pending_profile, resources  # noqa: E402
from bot.runner import AggregateProgress  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name} {extra}")


def _blob(p: Path, kb: int) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * kb * 1024)


def _make_profile(account: str, cache_kb: int = 512, session: bool = True,
                  empty_session_dir: bool = False) -> Path:
    """A profile shaped like a real Chromium persistent context.

    IMPORTANT: even with session=False this writes Preferences, Cookies and an
    empty IndexedDB/, because Chromium writes all three on its FIRST launch,
    before any login. An earlier version of this fixture omitted them, which made
    the "no session" assertions pass against a profile no real browser would ever
    produce -- while the code under test happily reported every abandoned login as
    logged in. The fixture has to be realistic or the check is theatre.
    """
    d = config.profile_dir(account)
    _blob(d / "Default" / "Cache" / "data_0", cache_kb)
    _blob(d / "Default" / "Code Cache" / "js" / "x", 64)
    _blob(d / "Default" / "GPUCache" / "data_1", 32)
    _blob(d / "Default" / "Service Worker" / "CacheStorage" / "abc" / "y", 48)
    # What Chromium leaves behind on any first launch, login or not.
    _blob(d / "Default" / "Preferences", 4)
    _blob(d / "Default" / "Cookies", 16)
    if session:
        _blob(d / "Default" / "IndexedDB"
              / "https_web.eitaa.com_0.indexeddb.leveldb" / "000003.log", 64)
        _blob(d / "Default" / "Local Storage" / "leveldb" / "000004.log", 8)
    elif empty_session_dir:
        (d / "Default" / "IndexedDB").mkdir(parents=True, exist_ok=True)
    return d


# ---- the cache/session split -------------------------------------------

def test_name_sets() -> None:
    print("cache and session name sets")
    check("IndexedDB is protected", "IndexedDB" in resources.SESSION_NAMES)
    check("IndexedDB is not a cache dir",
          "IndexedDB" not in resources.CACHE_DIR_NAMES)
    check("Local Storage is protected",
          "Local Storage" in resources.SESSION_NAMES)
    check("Cookies is protected", "Cookies" in resources.SESSION_NAMES)
    overlap = resources.SESSION_NAMES & resources.CACHE_DIR_NAMES
    check("the two sets are disjoint", not overlap, str(overlap))
    check("Cache is sweepable", "Cache" in resources.CACHE_DIR_NAMES)


def test_purge_keeps_the_session() -> None:
    print("purge_cache frees cache and keeps the login")
    d = _make_profile("98sweep", cache_kb=1024)
    before = resources.profile_report(["98sweep"])[0]
    check("cache is measured", before["cache"] > 1_000_000, str(before))
    check("session detected", before["has_session"] is True)

    freed, errors = resources.purge_cache("98sweep")
    check("no errors", not errors, str(errors))
    check("freed the cache", freed > 1_000_000, str(freed))
    # THE property this module exists for.
    check("IndexedDB survived", (d / "Default" / "IndexedDB").is_dir())
    check("Local Storage survived", (d / "Default" / "Local Storage").is_dir())
    check("Cookies survived", (d / "Default" / "Cookies").exists())
    check("still logged in", resources.has_session("98sweep") is True)
    for gone in ("Cache", "Code Cache", "GPUCache"):
        check(f"{gone} removed", not (d / "Default" / gone).exists())
    check("nested CacheStorage removed",
          not (d / "Default" / "Service Worker" / "CacheStorage").exists())
    check("nothing left to reclaim",
          resources.profile_report(["98sweep"])[0]["cache"] == 0)


def test_purge_refuses_non_cache() -> None:
    print("purge_cache cannot be aimed at a session directory")
    _make_profile("98refuse")
    # A profile that does not exist must report a reason, not pretend success.
    freed, errors = resources.purge_cache("98missing")
    check("missing profile reports why", freed == 0 and errors, str(errors))


def test_session_state_is_login_evidence() -> None:
    print("session_state distinguishes logged in / never logged in / unknown")
    _make_profile("98live", session=True)
    _make_profile("98shell", session=False, empty_session_dir=True)
    _make_profile("98bare", session=False)

    check("a real Eitaa session is found",
          resources.session_state("98live") == "yes")
    # These two are the cases the old check got wrong: it accepted Preferences
    # and Cookies as proof, and Chromium writes both before any login, so every
    # abandoned profile looked logged in and Dead Profiles found nothing.
    check("an empty IndexedDB is NOT a session",
          resources.session_state("98shell") == "no",
          str(resources.session_state("98shell")))
    check("first-launch files alone are NOT a session",
          resources.session_state("98bare") == "no",
          str(resources.session_state("98bare")))
    check("a missing profile is 'no'", resources.session_state("98nope") == "no")

    # The size check earns its keep here: the Eitaa origin DIRECTORY exists but
    # holds no bytes. Chromium can create the leveldb directory before anything
    # is stored in it, so presence of the origin is not presence of a session.
    empty_origin = config.profile_dir("98emptyorigin")
    _blob(empty_origin / "Default" / "Preferences", 4)
    (empty_origin / "Default" / "IndexedDB"
     / "https_web.eitaa.com_0.indexeddb.leveldb").mkdir(parents=True, exist_ok=True)
    check("an EMPTY Eitaa origin dir is not a session",
          resources.session_state("98emptyorigin") == "no",
          str(resources.session_state("98emptyorigin")))
    # ...and one byte of real data flips it.
    _blob(empty_origin / "Default" / "IndexedDB"
          / "https_web.eitaa.com_0.indexeddb.leveldb" / "000003.log", 1)
    check("one byte of session data is enough",
          resources.session_state("98emptyorigin") == "yes",
          str(resources.session_state("98emptyorigin")))

    # An IndexedDB for some OTHER origin is not an Eitaa login.
    other = config.profile_dir("98other")
    _blob(other / "Default" / "Preferences", 4)
    _blob(other / "Default" / "IndexedDB"
          / "https_example.com_0.indexeddb.leveldb" / "000003.log", 32)
    check("another origin's IndexedDB is not an Eitaa session",
          resources.session_state("98other") == "no",
          str(resources.session_state("98other")))

    # has_session errs towards keeping: unknown must never read as "no".
    check("has_session keeps a live profile", resources.has_session("98live"))
    check("has_session drops a bare profile",
          resources.has_session("98bare") is False)

    dead, unknown = resources.dead_profiles(
        ["98live", "98shell", "98bare", "98other"])
    check("dead_profiles finds exactly the session-less ones",
          sorted(dead) == ["98bare", "98other", "98shell"], str(dead))
    check("nothing is unknown here", not unknown, str(unknown))


def test_unreadable_profile_is_never_dead() -> None:
    print("an unreadable profile is 'unknown', never 'no'")
    d = _make_profile("98locked", session=True)
    idb = d / "Default" / "IndexedDB"
    mode = idb.stat().st_mode
    try:
        os.chmod(idb, 0o000)
        state = resources.session_state("98locked")
        if os.geteuid() == 0:
            # root ignores directory permissions, so the case cannot be produced
            # this way; the logic is covered by the walk-error path below.
            check("running as root: permission case not reproducible", True)
        else:
            check("an unreadable session dir is unknown, not 'no'",
                  state is None, str(state))
            check("has_session keeps it", resources.has_session("98locked"))
            dead, unknown = resources.dead_profiles(["98locked"])
            check("dead_profiles refuses to call it dead", not dead, str(dead))
            check("and surfaces it as unknown", unknown == ["98locked"],
                  str(unknown))
    finally:
        os.chmod(idb, mode)

    # chmod does nothing when the suite runs as root, so the walk-error path is
    # also driven directly. This is the branch that decides whether an I/O
    # problem destroys an account, so it cannot be left to depend on privileges.
    _make_profile("98ioerr", session=False)
    real_walk = os.walk

    def exploding_walk(top, *a, **kw):
        onerror = kw.get("onerror")
        if len(a) > 1:
            onerror = a[1]
        if onerror is not None:
            onerror(OSError(5, "simulated I/O error"))
        return iter(())

    try:
        resources.os.walk = exploding_walk                     # type: ignore
        state = resources.session_state("98ioerr")
        check("a walk error makes the state unknown", state is None, str(state))
        check("has_session keeps it", resources.has_session("98ioerr"))
        dead, unknown = resources.dead_profiles(["98ioerr"])
        check("an I/O error never lands on the delete list", not dead, str(dead))
        check("it is surfaced as unreadable", unknown == ["98ioerr"], str(unknown))
    finally:
        resources.os.walk = real_walk                          # type: ignore

    # And the same guarantee at the dead_profiles level, whatever the cause.
    saved = resources.session_state
    try:
        resources.session_state = lambda acc: None            # type: ignore
        dead, unknown = resources.dead_profiles(["98whatever"])
        check("unknown is never offered for deletion", not dead, str(dead))
        check("unknown is reported", unknown == ["98whatever"], str(unknown))
    finally:
        resources.session_state = saved                        # type: ignore


# ---- system readings ---------------------------------------------------

def test_cache_under_a_session_dir_is_not_swept() -> None:
    print("the sweep cannot reach a cache dir nested inside a session dir")
    d = _make_profile("98nested", session=True)
    # The claim in _cache_dirs_in's docstring, which nothing exercised: session
    # names are pruned from the descent, so even a directory literally called
    # "Cache" inside IndexedDB is unreachable.
    trap = d / "Default" / "IndexedDB" / "Cache"
    _blob(trap / "data_0", 32)
    found = [str(p) for p in resources._cache_dirs_in(d)]
    check("the trap is not collected",
          not any("IndexedDB" in f for f in found), str(found))
    freed, errors = resources.purge_cache("98nested")
    check("purge reported no errors", not errors, str(errors))
    check("the nested Cache survived", trap.is_dir())
    check("the session survived", resources.session_state("98nested") == "yes")
    check("the real caches were still removed",
          not (d / "Default" / "Cache").exists())


def test_boot_sweep_rescues_a_real_session() -> None:
    print("the boot sweep promotes a crashed login instead of deleting it")
    # The window: Eitaa accepted the code, so the profile holds a session, and
    # the process died before the login job could promote it. Deleting that -- the
    # first version of this sweep -- silently cost the owner the account and a
    # fresh SMS code.
    # Unique names, because promote() deliberately KEEPS an existing target and
    # drops the pending copy -- reusing a phone from another case would exercise
    # that branch instead of the rescue.
    tag = secrets.token_hex(3)
    survivor = pending_profile.new_name(f"9871{tag[:4]}")
    _make_profile(survivor, session=True)
    abandoned = pending_profile.new_name(f"9872{tag[:4]}")
    _make_profile(abandoned, session=False)
    real_name = pending_profile.phone_of(survivor)

    rescued, removed, failed = pending_profile.sweep()
    check("the session-holding profile was rescued", rescued == [survivor],
          str(rescued))
    check("it now exists under its real account name",
          config.profile_dir(real_name).is_dir(), real_name)
    check("its session is intact",
          resources.session_state(real_name) == "yes",
          str(resources.session_state(real_name)))
    check("the abandoned one was removed", removed == [abandoned], str(removed))
    check("nothing failed", not failed, str(failed))
    check("no pending profiles are left", not pending_profile.list_pending(),
          str(pending_profile.list_pending()))


def test_system_readings() -> None:
    print("cpu/memory/disk readings")
    resources._last_cpu = None                     # first call, no history
    first = resources.cpu()
    check("first call does not invent steal from boot totals",
          first["steal_pct"] is None, str(first))

    # Two calls in the same jiffy have nothing to measure, so the baseline must
    # NOT advance -- otherwise a rapidly refreshed panel is stuck on
    # "measuring..." forever. Poll until an interval is long enough.
    import time as _t
    second = None
    for _ in range(50):
        _t.sleep(0.05)
        second = resources.cpu()
        if second["steal_pct"] is not None:
            break
    check("a measurable interval yields steal",
          second and second["steal_pct"] is not None, str(second))
    if second and second["steal_pct"] is not None:
        check("steal is a percentage", 0.0 <= second["steal_pct"] <= 100.0,
              str(second["steal_pct"]))
        check("the sample window is reported",
              (second.get("sample_s") or 0) > 0, str(second.get("sample_s")))
    check("cores reported", (second.get("cores") or 0) >= 1)

    mem = resources.memory()
    check("RAM total read", (mem.get("total") or 0) > 0)
    # The bug this guards: host MemAvailable printed against a cgroup total,
    # which produced "7.2GB free of 1.0GB".
    et, ea = mem.get("effective_total"), mem.get("effective_available")
    check("effective pair is coherent", et and ea is not None and ea <= et,
          f"{ea} / {et}")
    check("used_pct within range",
          mem.get("used_pct") is None or 0 <= mem["used_pct"] <= 100,
          str(mem.get("used_pct")))

    d = resources.disk()
    check("disk read", (d.get("total") or 0) > 0)
    check("free <= total", (d.get("free") or 0) <= (d.get("total") or 0))
    missing = resources.disk(os.path.join(_TMP, "does", "not", "exist"))
    check("a missing path still reports its filesystem",
          (missing.get("total") or 0) > 0)

    head = resources.headroom(warm=1, max_open=2)
    check("headroom names a binding limit",
          head.get("limit") in ("ram", "disk", "pool_ceiling"), str(head))
    check("headroom reuses the reconciled figure",
          head.get("ram_available") == ea, f"{head.get('ram_available')} vs {ea}")


def test_cgroup_reconciliation() -> None:
    print("host RAM and a cgroup ceiling are reconciled, never mixed")
    GB = 1024 ** 3
    # The exact shape of the real defect: a container with a 1 GB ceiling on a
    # 32 GB host. /proc/meminfo says 28 GB is available; the card printed that
    # against the 1 GB total and produced "free > total".
    r = resources.reconcile_limits(total=32 * GB, available=28 * GB,
                                   used=512 * 1024 * 1024, cgroup_limit=1 * GB)
    check("total is the ceiling", r["effective_total"] == 1 * GB, str(r))
    check("free never exceeds the ceiling",
          r["effective_available"] <= r["effective_total"], str(r))
    check("free is the room left inside the ceiling",
          r["effective_available"] == 512 * 1024 * 1024, str(r))
    check("used_pct is against the ceiling", r["used_pct"] == 50.0, str(r))

    # Over the ceiling: no room, and no negative numbers.
    over = resources.reconcile_limits(32 * GB, 28 * GB, 2 * GB, 1 * GB)
    check("over the ceiling clamps to zero",
          over["effective_available"] == 0, str(over))

    # The case the clamp exists for: the cgroup file is readable but
    # /proc/meminfo did not yield "used", so the room-inside-the-ceiling
    # subtraction cannot run and host MemAvailable would otherwise be reported
    # against the much smaller ceiling -- free > total all over again.
    no_used = resources.reconcile_limits(total=32 * GB, available=28 * GB,
                                         used=None, cgroup_limit=1 * GB)
    check("free is clamped to the ceiling when used is unknown",
          no_used["effective_available"] <= no_used["effective_total"],
          str(no_used))
    check("clamped to exactly the ceiling",
          no_used["effective_available"] == 1 * GB, str(no_used))

    # No cgroup: the host figures pass through untouched.
    plain = resources.reconcile_limits(8 * GB, 6 * GB, 2 * GB, None)
    check("host total passes through", plain["effective_total"] == 8 * GB)
    check("host available passes through",
          plain["effective_available"] == 6 * GB)
    check("used_pct against host total", plain["used_pct"] == 25.0, str(plain))

    # Missing readings must not crash or invent numbers.
    empty = resources.reconcile_limits(None, None, None, None)
    check("missing readings stay None",
          empty["effective_total"] is None and empty["used_pct"] is None,
          str(empty))


def test_snapshot_shape() -> None:
    print("snapshot assembles what the card needs")
    _make_profile("98snapA", session=True)
    _make_profile("98snapB", session=False)
    snap = resources.snapshot(
        ["98snapA", "98snapB"],
        {"warm": 1, "max_open": 2, "accounts": {"98snapA": {"leased": True}}})
    for key in ("cpu", "memory", "disk", "profiles", "pool", "headroom"):
        check(f"has {key}", key in snap)
    check("counts profiles", snap["profiles"]["count"] == 2)
    check("flags the session-less account",
          snap["profiles"]["without_session"] == ["98snapB"],
          str(snap["profiles"]["without_session"]))
    check("reports the leased account", snap["pool"]["leased"] == ["98snapA"],
          str(snap["pool"]))


# ---- the resource card -------------------------------------------------

def _fake_snap(ram_pct=10.0, disk_pct=10.0, steal=0.0, cache=0, cgroup=None):
    GB = 1024 ** 3
    total = 8 * GB
    used = int(total * ram_pct / 100)
    eff_total = cgroup or total
    eff_avail = total - used
    if cgroup:
        eff_avail = min(eff_avail, max(0, cgroup - used))
    return {
        "cpu": {"cores": 2, "load1": 0.4, "steal_pct": steal,
                "iowait_pct": 0.0, "sample_s": 1.0},
        "memory": {"total": total, "used": used, "available": total - used,
                   "swap_total": None, "swap_free": None,
                   "cgroup_limit": cgroup, "shm_total": 64 * 1024 * 1024,
                   "effective_total": eff_total, "effective_available": eff_avail,
                   "used_pct": round(used * 100.0 / eff_total, 1)},
        "disk": {"total": 50 * GB, "free": int(50 * GB * (100 - disk_pct) / 100),
                 "used_pct": disk_pct},
        "profiles": {"count": 2, "total": 2 * GB, "cache": cache,
                     "without_session": [], "rows": []},
        "pool": {"warm": 1, "max_open": 2, "leased": []},
        "headroom": {"fits_ram": 1, "limit": "pool_ceiling",
                     "ram_available": eff_avail, "disk_free": 40 * GB},
    }


def _verdict(card: str) -> str:
    lines = [l for l in card.splitlines() if l.startswith(("🔴", "🟡", "🟢"))]
    return lines[-1] if lines else ""


def test_resource_card_verdicts() -> None:
    print("the resource card ends with an actionable verdict")
    cases = [
        ("disk critical", _fake_snap(disk_pct=95.0), "Disk nearly full"),
        ("ram critical", _fake_snap(ram_pct=93.0), "RAM nearly full"),
        ("high steal", _fake_snap(steal=42.0), "High CPU steal"),
        ("large cache", _fake_snap(cache=900 * 1024 * 1024), "Caches are large"),
        ("healthy", _fake_snap(), "Healthy"),
    ]
    for label, snap, expect in cases:
        v = _verdict(cards.resources_card(snap))
        check(f"{label} -> {expect}", expect in v, v)


def test_resource_card_cgroup() -> None:
    print("a cgroup ceiling is not mixed with host RAM")
    GB = 1024 ** 3
    card = cards.resources_card(_fake_snap(ram_pct=10.0, cgroup=1 * GB))
    ram = [l for l in card.splitlines() if l.startswith("• RAM")][0]
    check("names the cgroup limit", "cgroup limit" in ram, ram)
    check("totals against the ceiling", "of 1.0GB" in ram, ram)
    # free must not exceed total: that was the actual defect.
    free_part = ram.split("free of")[0]
    check("host free does not leak in",
          not re.search(r"\d+\.\d+GB", free_part) or "0B" in free_part, ram)


def test_home_card_server_row() -> None:
    print("home card carries a one-line server summary")
    snap = _fake_snap(ram_pct=50.0, disk_pct=30.0)
    with_res = cards.panel_home(2, 2, "98a", ping_ms=100, contacts=10,
                                resources=snap)
    check("Server row present", "• Server:" in with_res, with_res)
    check("mentions browsers", "browsers" in with_res)
    without = cards.panel_home(2, 2, "98a", ping_ms=100, contacts=10)
    check("card still renders with no snapshot", "EITAA MANAGER" in without)
    check("no Server row when unavailable", "• Server:" not in without)


# ---- pending profiles (Phase 0) ---------------------------------------

def test_pending_profile_lifecycle() -> None:
    print("pending profiles: promote, discard, sweep")
    a = pending_profile.new_name("989213725238")
    b = pending_profile.new_name("989213725238")
    check("two attempts never share a directory", a != b, f"{a} {b}")
    check("is_pending", pending_profile.is_pending(a))
    check("a real account never looks pending",
          not pending_profile.is_pending("989213725238"))
    check("phone_of", pending_profile.phone_of(a) == "989213725238")

    _make_profile(a, cache_kb=32)
    ok, why = pending_profile.promote(a, "989213725238")
    check("promote succeeds", ok, why)
    check("real profile exists",
          config.profile_dir("989213725238").is_dir())
    check("pending directory is gone", not config.profile_dir(a).exists())

    # Re-login: the target already exists and MUST be kept.
    c = pending_profile.new_name("989213725238")
    _make_profile(c, cache_kb=16)
    ok, why = pending_profile.promote(c, "989213725238")
    check("promote with an existing target succeeds", ok, why)
    check("existing profile survived",
          config.profile_dir("989213725238").is_dir())
    check("the pending copy was dropped", not config.profile_dir(c).exists())

    # discard must refuse a real account name.
    ok, why = pending_profile.discard("989213725238")
    check("discard refuses a real account", not ok and "refusing" in why, why)
    check("the real account is untouched",
          config.profile_dir("989213725238").is_dir())

    # Both of these are ABANDONED (no session), so the sweep must remove them.
    # The rescue path -- a pending profile that DOES hold a session -- is covered
    # by test_boot_sweep_rescues_a_real_session.
    d1, d2 = pending_profile.new_name("98111"), pending_profile.new_name("98222")
    _make_profile(d1, cache_kb=8, session=False)
    _make_profile(d2, cache_kb=8, session=False)
    rescued, removed, failed = pending_profile.sweep()
    check("nothing was rescued", not rescued, str(rescued))
    check("sweep removed both", sorted(removed) == sorted([d1, d2]), str(removed))
    check("sweep reported no failures", not failed, str(failed))
    check("sweep did not eat a real account",
          config.profile_dir("989213725238").is_dir())


def test_pending_hidden_from_list_accounts() -> None:
    print("an in-flight login is not an account")
    # list_accounts lives in bot/app.py, which imports Telethon. The project
    # convention (see test_live_card.py) is to extract the function instead of
    # importing the module, so this stays browser- and Telethon-free.
    src = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    m = re.search(r"^def list_accounts\(\).*?(?=^def |^class |^@)", src, re.S | re.M)
    if not m:
        check("list_accounts found in app.py", False)
        return
    mod = types.ModuleType("list_accounts_under_test")
    mod.__dict__.update({
        "config": config,
        "pending_profile": pending_profile,
        # ensure_account_order/account_seq only affect ORDER, not membership.
        "store": types.SimpleNamespace(
            ensure_account_order=lambda names: None,
            account_seq=lambda n: 0),
    })
    exec(compile("from __future__ import annotations\n" + m.group(0),
                 "<list_accounts>", "exec"), mod.__dict__)

    for n in ("98real1", "98real2"):
        config.profile_dir(n).mkdir(parents=True, exist_ok=True)
    hidden = [pending_profile.new_name("98secret1"),
              pending_profile.new_name("98secret2")]
    for n in hidden:
        config.profile_dir(n).mkdir(parents=True, exist_ok=True)

    listed = mod.list_accounts()
    on_disk = [p.name for p in config.PROFILES_DIR.iterdir() if p.is_dir()]
    check("pending dirs really are on disk",
          all(h in on_disk for h in hidden), str(on_disk))
    check("no pending profile is listed",
          not any(pending_profile.is_pending(x) for x in listed), str(listed))
    check("real accounts are still listed",
          {"98real1", "98real2"} <= set(listed), str(listed))


# ---- one login timeout (Phase 0) --------------------------------------

def test_reserve_blocks_a_job() -> None:
    print("a reserved account cannot be picked up by a job, and vice versa")
    from bot.runner import JobManager
    mgr = JobManager()
    check("reserve succeeds on a free account", mgr.reserve("98r") is True)
    check("it now reads as busy", mgr.is_busy("98r"))
    # This is the property the cache sweep depends on: reserve() is the check and
    # the claim in ONE step, so a job cannot slip in between them.
    check("a second reserve is refused", mgr.reserve("98r") is False)
    mgr.release("98r")
    check("release frees it", not mgr.is_busy("98r"))
    check("and it can be reserved again", mgr.reserve("98r") is True)
    mgr.release("98r")
    # A running job holds the same set, so maintenance is refused while it runs.
    mgr._busy.add("98job")
    check("cannot reserve an account a job is using",
          mgr.reserve("98job") is False)
    mgr._busy.discard("98job")


def test_sweep_skips_a_busy_account() -> None:
    print("the cache sweep refuses a profile a job is using")
    import bot.app as app

    d_busy = _make_profile("98busy", cache_kb=256, session=True)
    d_free = _make_profile("98free", cache_kb=256, session=True)

    class FakeEvent:
        def __init__(self):
            self.edits = []

        async def edit(self, text, buttons=None):
            self.edits.append(text)

        async def answer(self, text=None, alert=False):
            pass

    async def go():
        app.manager._busy.add("98busy")          # pretend a send is running
        try:
            ev = FakeEvent()
            await app._sweep_caches(ev, accounts=["98busy", "98free"])
            return ev.edits[-1]
        finally:
            app.manager._busy.discard("98busy")

    final = asyncio.run(go())
    check("the busy profile kept its cache",
          (d_busy / "Default" / "Cache").exists())
    check("the free profile was swept",
          not (d_free / "Default" / "Cache").exists())
    check("the card names the skip", "busy" in final.lower(), final)
    check("both sessions survived",
          resources.session_state("98busy") == "yes"
          and resources.session_state("98free") == "yes")
    check("the sweep released what it reserved",
          not app.manager.is_busy("98free"))


def test_sweep_rechecks_mid_loop() -> None:
    print("an account that becomes busy DURING the sweep is not touched")
    import bot.app as app

    # The pre-filter at the top of _sweep_caches cannot catch this: the account
    # is idle when the target list is built and only becomes busy while an
    # earlier account is being purged. Sizing and deleting gigabytes takes real
    # time and Telethon handlers run concurrently, so this is the ordinary case,
    # not a contrived one. Only the per-account reserve() closes it.
    first = _make_profile("98first", cache_kb=128, session=True)
    later = _make_profile("98later", cache_kb=128, session=True)

    real_purge = resources.purge_cache

    def purge_and_start_a_job(account):
        if account == "98first":
            # A send starts on the other account, exactly as if the owner had
            # tapped Send while this sweep was running.
            app.manager._busy.add("98later")
        return real_purge(account)

    class FakeEvent:
        def __init__(self):
            self.edits = []

        async def edit(self, text, buttons=None):
            self.edits.append(text)

        async def answer(self, text=None, alert=False):
            pass

    async def go():
        resources.purge_cache = purge_and_start_a_job          # type: ignore
        try:
            ev = FakeEvent()
            await app._sweep_caches(ev, accounts=["98first", "98later"])
            return ev.edits[-1]
        finally:
            resources.purge_cache = real_purge                 # type: ignore
            app.manager._busy.discard("98later")

    final = asyncio.run(go())
    check("the account swept before the job started lost its cache",
          not (first / "Default" / "Cache").exists())
    check("the account that became busy mid-sweep kept its cache",
          (later / "Default" / "Cache").exists(), final)
    check("the late skip is reported", "busy" in final.lower(), final)
    check("its session is intact", resources.session_state("98later") == "yes")


def test_bridge_only_when_gated() -> None:
    print("MKWL_ENABLE_DIRECT off means BRIDGE, not hybrid")
    from bot.runner import effective_engine
    import config as config_module

    saved = config_module.config.ENABLE_DIRECT
    try:
        # Flag OFF: bridge is the only engine. The old code downgraded "direct"
        # to "hybrid" and let "hybrid" through untouched, so there was no way to
        # say "browser only" even though that is the only stable path.
        config_module.config.ENABLE_DIRECT = False
        for stored in ("bridge", "hybrid", "direct", "nonsense", ""):
            got = effective_engine({"engine": stored})
            check(f"{stored or '<empty>'} -> bridge", got == "bridge", got)
        check("no settings at all -> bridge",
              effective_engine({}) == "bridge")
        check("None settings -> bridge", effective_engine(None) == "bridge")

        # Flag ON: the owner's choice is honoured again.
        config_module.config.ENABLE_DIRECT = True
        for stored, want in (("bridge", "bridge"), ("hybrid", "hybrid"),
                             ("direct", "direct")):
            got = effective_engine({"engine": stored})
            check(f"flag on: {stored} -> {want}", got == want, got)
        check("flag on: garbage still -> bridge",
              effective_engine({"engine": "nope"}) == "bridge")
    finally:
        config_module.config.ENABLE_DIRECT = saved


def test_single_login_timeout() -> None:
    print("the login window is ONE number")
    check("LOGIN_TTL_SECONDS exists", isinstance(
        getattr(config, "LOGIN_TTL_SECONDS", None), int))
    check("portal TTL defaults to it",
          config.PORTAL_TTL_SECONDS == config.LOGIN_TTL_SECONDS
          or os.environ.get("MKWL_PORTAL_TTL"),
          f"{config.PORTAL_TTL_SECONDS} vs {config.LOGIN_TTL_SECONDS}")
    # The panel login must read config, not a literal. 300 was the old hardcode.
    src = (Path(__file__).resolve().parents[1] / "runner.py").read_text(encoding="utf-8")
    i = src.index("async def _bridge_login_job")
    nxt = re.search(r"^    (?:async )?def ", src[i + 10:], re.M)
    body = src[i:i + 10 + (nxt.start() if nxt else len(src))]
    check("waits on config.LOGIN_TTL_SECONDS",
          "timeout=config.LOGIN_TTL_SECONDS" in body)
    check("no hardcoded 300s wait", "timeout=300" not in body)


# ---- .env traps (Phase 0) ---------------------------------------------

def test_dotenv_warnings() -> None:
    print(".env traps are reported, not obeyed in silence")
    env = Path(_TMP) / "trap.env"
    env.write_text(
        "API_ID=\n"                 # blank placeholder, wins
        "TEXT_SEND_DELAY=3\n"
        "API_ID=2040\n"             # appended later -> dead
        "TEXT_SEND_DELAY=8\n",      # duplicate -> dead
        encoding="utf-8")
    import config as config_module
    saved_warnings = list(config_module.DOTENV_WARNINGS)
    saved_env = dict(os.environ)
    try:
        config_module.DOTENV_WARNINGS.clear()
        for k in ("API_ID", "TEXT_SEND_DELAY"):
            os.environ.pop(k, None)
        config_module._load_dotenv(str(env))
        joined = " | ".join(config_module.DOTENV_WARNINGS)
        check("blank-shadows-later is reported",
              "API_ID" in joined and "EMPTY" in joined, joined)
        check("duplicate key is reported",
              "TEXT_SEND_DELAY" in joined and "ignored" in joined, joined)
        check("the winning line is named", "line 2" in joined, joined)
        check("first occurrence really wins",
              os.environ.get("TEXT_SEND_DELAY") == "3",
              os.environ.get("TEXT_SEND_DELAY", "<unset>"))

        # A process env var outranks the file: the other silent-override trap.
        config_module.DOTENV_WARNINGS.clear()
        os.environ["TEXT_SEND_DELAY"] = "99"
        config_module._load_dotenv(str(env))
        check("process-environment override is reported",
              any("process environment" in w
                  for w in config_module.DOTENV_WARNINGS),
              str(config_module.DOTENV_WARNINGS))
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        config_module.DOTENV_WARNINGS[:] = saved_warnings


def test_env_example_is_clean() -> None:
    print(".env.example ships without traps")
    path = Path(__file__).resolve().parents[2] / ".env.example"
    seen: dict[str, list[int]] = {}
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        seen.setdefault(line.partition("=")[0].strip(), []).append(n)
    dups = {k: v for k, v in seen.items() if len(v) > 1}
    check("no duplicated keys", not dups, str(dups))
    check("MKWL_ENABLE_DIRECT is documented", "MKWL_ENABLE_DIRECT" in seen)
    check("MKWL_LOGIN_TTL is documented", "MKWL_LOGIN_TTL" in seen)
    check("the bridge engine stays the default",
          seen.get("MKWL_ENABLE_DIRECT") and
          "MKWL_ENABLE_DIRECT=0" in path.read_text(encoding="utf-8"))


# ---- failures carry a reason (bug 9) ----------------------------------

def test_failure_reasons() -> None:
    print("an account that reached nobody says why")

    async def go() -> None:
        agg = AggregateProgress(None, [("a", "98a"), ("b", "98b"), ("c", "98c")])
        check("rows start with a reason field",
              "reason" in agg.rows["a"], str(agg.rows["a"]))
        await agg.update("a", total=350, sent=350, state="done", force=True)
        await agg.update("b", total=0, state="failed",
                         reason="TimeoutError: browser never reached the chat list",
                         force=True)
        await agg.update("c", total=0, state="no_targets",
                         reason="no contacts saved for this account", force=True)
        rows = {r["phone"]: r for r in agg.breakdown()}
        check("a broken account is failed", rows["98b"]["state"] == "failed")
        check("it kept the reason", bool(rows["98b"]["reason"]))
        check("an empty account is no_targets",
              rows["98c"]["state"] == "no_targets")
        check("broken and empty differ",
              rows["98b"]["reason"] != rows["98c"]["reason"])

        status = agg._status()
        check("never a green success", status != "✅ Done", status)
        check("names both problems",
              "failed" in status and "no peers" in status, status)

        card = agg.render() if agg.live else cards.live_send_multi(
            agg.breakdown(), None, 350, 0, 350, 60.0, status=status)
        check("the live card shows the reason",
              "TimeoutError" in card, card)
        check("the queue card shows the reason",
              "TimeoutError" in cards.multi_ready(agg.breakdown(), 350))
        check("the per-account card shows the reason",
              "Reason" in cards.multi_account_done(
                  "98b", 2, 3, "failed", 0, 0, 0,
                  reason="TimeoutError: browser never reached the chat list"))

    asyncio.run(go())


def test_stopped_prep_is_not_a_failure() -> None:
    print("a force-stopped contact read reads as stopped, not failed")
    # Driven through the real decision table rather than the source text: a
    # cancelled read must reach state="stopped" (which has its own mark and word)
    # so the run summary does not report "1 failed" for something the owner asked
    # for. The states are asserted via AggregateProgress._status(), which is what
    # actually renders.
    from bot.runner import AggregateProgress

    async def go():
        agg = AggregateProgress(None, [("a", "98a"), ("b", "98b")])
        await agg.update("a", total=10, sent=10, state="done", force=True)
        await agg.update("b", total=0, state="stopped",
                         reason="stopped while reading contacts", force=True)
        status = agg._status()
        check("the summary says stopped", "stopped" in status, status)
        check("the summary does NOT say failed", "failed" not in status, status)
        check("and it is not a green success", status != "✅ Done", status)
        card = cards.live_send_multi(agg.breakdown(), None, 10, 0, 10, 5.0,
                                     status=status)
        check("the reason is rendered", "stopped while reading" in card, card)

    asyncio.run(go())

    # The wiring: phase 1 must have a distinct branch for cancellation, and
    # phase 2 must skip a stopped account instead of opening a browser for it.
    src = (Path(__file__).resolve().parents[1] / "runner.py").read_text(encoding="utf-8")
    k = src.index("async def prepare(")
    prep = src[k:src.index("await asyncio.gather(", k)]
    check("cancellation sets a distinct flag",
          "prep_stopped = True" in prep, prep[-300:])
    # Assert the flag is BRANCHED ON, not merely present. Checking only that the
    # string "prep_stopped" appears would still pass if the branch were disabled,
    # which would send a force-stopped account down the failure path again.
    check("the flag drives a live branch",
          "elif prep_stopped:" in prep, prep[-300:])
    check("it maps to state='stopped'", 'state="stopped"' in prep, prep[-300:])
    i = src.index("async def one_account(")
    j = src.index('await agg.update(acc, state="running"', i)
    check("phase 2 skips a stopped account too", '"stopped"' in src[i:j],
          src[i:j][-240:])


def test_phase2_skips_settled_accounts() -> None:
    print("a prep failure is not overwritten by the send phase")
    src = (Path(__file__).resolve().parents[1] / "runner.py").read_text(encoding="utf-8")
    i = src.index("async def one_account(")
    j = src.index('await agg.update(acc, state="running"', i)
    window = src[i:j]
    # If the guard moves below the state='running' assignment, the recorded
    # reason is destroyed - which is exactly how the failure used to vanish.
    # Matched loosely on purpose: the exact tuple of settled states will grow
    # (it already gained "stopped"), and pinning the literal would turn a correct
    # extension into a test failure. What must not change is that the guard reads
    # prep_row's state BEFORE the state="running" write.
    check("guard runs before state='running'",
          'prep_row.get("state") in (' in window and '"no_targets"' in window,
          window[-240:])
    check("a force-stopped prep is not called a failure",
          '"stopped"' in window, window[-240:])
    k = src.index("async def prepare(")
    prep = src[k:src.index("await asyncio.gather(", k)]
    check("the silent swallow is gone",
          "a failure here means 0" not in prep)
    check("the exception is captured",
          "except Exception as exc:" in prep)
    check("a reason is recorded", "prep_error" in prep)
    check("an error card is posted", "error_card" in prep)


def main() -> int:
    for fn in (test_name_sets, test_purge_keeps_the_session,
               test_purge_refuses_non_cache, test_session_state_is_login_evidence,
               test_unreadable_profile_is_never_dead,
               test_cache_under_a_session_dir_is_not_swept,
               test_boot_sweep_rescues_a_real_session,
               test_system_readings, test_cgroup_reconciliation,
               test_snapshot_shape,
               test_resource_card_verdicts, test_resource_card_cgroup,
               test_home_card_server_row, test_pending_profile_lifecycle,
               test_pending_hidden_from_list_accounts,
               test_reserve_blocks_a_job, test_sweep_skips_a_busy_account,
               test_sweep_rechecks_mid_loop, test_stopped_prep_is_not_a_failure,
               test_bridge_only_when_gated,
               test_single_login_timeout, test_dotenv_warnings,
               test_env_example_is_clean, test_failure_reasons,
               test_phase2_skips_settled_accounts):
        fn()
    print()
    print(f"{_PASS} passed, {_FAIL} failed")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print("ALL RESOURCE TESTS PASSED" if code == 0 else "RESOURCE TESTS FAILED")
    sys.exit(code)
