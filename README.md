# Eimakei — Eitaa account manager, driven from Telegram

An owner-only **Telegram control panel** that manages your own **Eitaa**
accounts: log them in, build and cache their contacts, and send text or files to
those contacts in bulk — with live progress cards, a resume ledger, and server
resource accounting built into the panel.

> Scope: this automates **your own accounts only**. It does not bypass login,
> OTP, CAPTCHA, or Eitaa's rate limits, and it never stores secrets in clear text
> outside the gitignored `.env` and browser profiles on your own server.

Derived from `shootingv818/Mkwlsoso`. The byte-exact protocol work, the send
loop, the cards and the offline test suites come from there; this repository adds
the resource guard and the Phase-0 correctness fixes listed in
[What changed here](#what-changed-here).

---

## Contents

- [How it works](#how-it-works) · [Requirements](#requirements)
- [Install](#install) · [Configure](#configure) · [First run](#first-run)
- [Using the panel](#using-the-panel) · [Resource guard](#resource-guard)
- [Configuration reference](#configuration-reference)
- [Troubleshooting](#troubleshooting) · [Tests](#tests)
- [What changed here](#what-changed-here) · [Project layout](#project-layout)

---

## How it works

The panel drives the real Eitaa web app inside a headless Chromium — the
**bridge** engine. A job leases a browser from a warm pool, drives Eitaa's own
in-page API, and reports into a live card that edits itself in place.

**The bridge engine is the only supported path.** Two browser-free engines
(`hybrid`, `direct`) exist in the source and are documented in
`docs/ROADMAP.md`, but they are **not stable** and stay disabled:
`MKWL_ENABLE_DIRECT=0`. Leave it that way unless you are deliberately testing
them.

The consequence shapes everything else: **one working account means one
Chromium**, roughly 0.7–1 GB of RAM, plus a browser profile on disk that only
grows. RAM and disk are the real limits on how much this bot can do, which is
why the panel now reports them (see [Resource guard](#resource-guard)).

---

## Requirements

| | |
|---|---|
| OS | Linux with systemd (tested on Ubuntu 22.04) |
| Python | 3.9+ (3.10/3.11 used in practice) |
| RAM | 2 GB bare minimum; **4 GB+** for two concurrent browsers |
| Disk | 20 GB+ — Chromium profiles grow, one per account |
| CPU | 2 cores is workable. **Low steal time matters more than core count** |
| Network | The server must reach **both** Eitaa and Telegram |

### Check the server BEFORE installing

Eitaa is not reachable from every datacentre, and Telegram is blocked from some
(any host routed through mainland China, for instance). Both are fatal and
neither is a configuration problem, so test first:

```bash
for h in google.com api.telegram.org web.eitaa.com majid.eitaa.com fateme.eitaa.com; do
  timeout 6 bash -c "exec 3<>/dev/tcp/$h/443" 2>/dev/null && echo "$h  OK" || echo "$h  BLOCKED"
done
```

Read it like this:

- `google.com` **must** be OK. If it is not, the test itself or the server's
  network is broken and the other lines mean nothing.
- All the rest must be OK too. `api.telegram.org` is the panel itself;
  `fateme.eitaa.com` is the **media host**, so if only that one fails, text will
  send and files will not.
- A **timeout** (rather than "connection refused") on the Eitaa hosts means the
  traffic is being blackholed. That server cannot be used — pick another
  provider or region.

Do not trust a bare `curl` for this: a failed connection still prints
`0.000000s` for `time_connect`, which reads like success.

---

## Install

### One command (recommended)

```bash
apt-get update -qq && apt-get install -y -qq git
git clone https://github.com/shootingv818/Eimakei.git /root/Eimakei
cd /root/Eimakei
bash deploy/full_setup.sh
```

It installs system packages (including `xvfb`), creates `.venv`, installs
`telethon` + `playwright`, downloads Chromium (~450 MB), copies
`.env.example` → `.env`, and runs the offline suites. It then **stops** and tells
you to fill in credentials — that is expected.

Useful switches:

```bash
SKIP_TESTS=1    bash deploy/full_setup.sh   # skip the suites (they take a few minutes)
SKIP_CHROMIUM=1 bash deploy/full_setup.sh   # no browser download
BRANCH=some/branch bash deploy/full_setup.sh
```

> The suites are slow rather than stuck: `test_login_settle` deliberately waits
> out real timeouts. Give the whole run several minutes before assuming a hang.

### Manual

```bash
apt-get install -y git python3 python3-venv python3-pip xvfb
git clone https://github.com/shootingv818/Eimakei.git /root/Eimakei
cd /root/Eimakei
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m playwright install --with-deps chromium
cp .env.example .env
```

---

## Configure

You need four values from Telegram, and **nothing from Eitaa**:

| Setting | Where to get it |
|---|---|
| `API_ID`, `API_HASH` | <https://my.telegram.org> → API development tools |
| `BOT_TOKEN` | [@BotFather](https://t.me/BotFather) → `/newbot` |
| `OWNER_ID` | your numeric Telegram id (e.g. [@userinfobot](https://t.me/userinfobot)) |

Only `OWNER_ID` may use the panel. Everyone else gets "This panel is private."

### ⚠️ Edit keys IN PLACE. Never append a second copy

`.env` is read with **setdefault** semantics, so **the first occurrence of a key
wins**:

- A key written twice → only the first line has any effect.
- An **empty** value still counts as set. `API_ID=` near the top **beats** a real
  `API_ID` added at the bottom. Appending credentials to the end of the file is
  the single most common way to get
  `ValueError: Your API ID or Hash cannot be empty or None` from a file that
  visibly contains them.
- A real environment variable (systemd `Environment=`, docker `-e`) outranks the
  file entirely.

The bot no longer keeps quiet about any of this: every duplicate, every
empty-that-shadows-a-later-value, and every key the process environment is
overriding is printed at startup as an `[env]` line, naming the winning line
number. If a setting seems ignored, look there first.

### About Eitaa's api_id / api_hash

Eitaa has no developer portal. `EITAA_API_ID` / `EITAA_API_HASH` are the **web
app's own public constants**, only used by the login path, and they are extracted
automatically from Eitaa's JS the first time a capture runs. You normally never
set them.

If a login fails with `missing api_id/api_hash`, extract them once:

```bash
# fastest: pull them straight out of the web app's JS bundle
curl -s https://web.eitaa.com/ | grep -oE '(src|href)="[^"]*\.js[^"]*"' \
  | sed -E 's/.*="//;s/"$//' | sort -u > /tmp/js.txt
for u in $(cat /tmp/js.txt); do
  case $u in http*) U=$u;; /*) U=https://web.eitaa.com$u;; *) U=https://web.eitaa.com/$u;; esac
  curl -s "$U"; echo
done > /tmp/eitaa.js
grep -oP 'id\s*:\s*\d{3,9}\s*,\s*hash\s*:\s*.[0-9a-fA-F]{32}' /tmp/eitaa.js | sort -u
grep -oP 'hash\s*:\s*.[0-9a-fA-F]{32}.\s*,\s*id\s*:\s*\d{3,9}' /tmp/eitaa.js | sort -u
```

If the bundle is loaded in lazy chunks and the above finds nothing, use the
project's own capture, which sees every chunk the browser fetches:

```text
# prints a run_id; substitute it in the next two commands
DISPLAY=:99 .venv/bin/python cli.py probe --account _paramscan --op login --auto
.venv/bin/python cli.py extract --run RUN_ID
grep -iE 'api_?id|api_?hash' artifacts/RUN_ID/params.json
rm -rf profiles/_paramscan       # a throwaway profile, not an account
```

Then put them at the **top** of `.env` (first occurrence wins):

```bash
sed -i '1i EITAA_API_ID=1234567' .env
sed -i '1i EITAA_API_HASH=0123456789abcdef0123456789abcdef' .env
```

Verify what Python actually read — not what the file says:

```bash
.venv/bin/python -c "from eitaa.login_flow import resolve_api_creds; print(resolve_api_creds())"
```

---

## First run

```bash
bash deploy/install_service.sh
journalctl -u eimakei-bot -n 30 --no-pager
```

Two systemd units are installed: `xvfb.service` (the virtual display `:99` the
browser draws on) and `eimakei-bot.service`. Both restart on failure and start at
boot.

A healthy start looks like this:

```
[bot] starting Telegram panel...
[bot] pool max_open = 2
[bot] logged in as @yourbot (id=…)
[bot] online. OWNER_ID=… REPORT_TO=…
```

Then send `/start` to your bot.

`⚠️ portal: fastapi/uvicorn not installed — staying off` is **normal**. The web
login portal is optional and off by default; see
[Configuration reference](#configuration-reference).

### Recommended settings for a 2-core / 4–8 GB server

Add these at the **top** of `.env`:

```bash
MKWL_POOL_MAX_OPEN=2       # warm browsers. 2 cores -> do not exceed 2
MKWL_WARMPATH=1            # reuse the booted page: 5 boots per session -> 1
MKWL_ENABLE_DIRECT=0       # keep the unstable engines locked
MKWL_HEADED_JOBS=0         # jobs need no pixels
MKWL_LIGHT_ASSETS=1        # block images/video/fonts
TEXT_SEND_DELAY=3          # seconds between sends
SEND_CONCURRENCY=1         # raise slowly, watch for limit cards
MKWL_LOGIN_TTL=320         # seconds to wait for the SMS code
```

Throughput follows `rate = concurrency / (RTT + delay)`. The delay and the round
trip **add up**, they do not overlap — so `conc=3, delay=3` is *slower* than
`conc=1, delay=1`. Change one knob at a time and read the `⏱ RUN TIMING` card.

---

## Using the panel

`/start` opens Home:

```
🤖 EITAA MANAGER
-------------------------------
• Eitaa: 🟢 101 ms
• Server: 🟢 RAM 48% · 🟢 disk 12.4GB free · 🌐 1/2 browsers
• Accounts: 3 (2 ready · 1 without contacts)
• Contacts: 1,094 sendable
• Active: 98912…
• Job: ⏳ 1 running
• Content: Text (42 chars): …
• Engine: bridge
-------------------------------
```

Sections: 👤 **Accounts** · 🚀 **Multi Send** · 📝 **Content** · ⚙ **Settings** ·
📊 **Resources** · ➕ **Add Account**.

### Adding an account

The phone number **is** the account name — `0930…`, `930…` and `+98930…` all map
to the same `98930…`. Send the number, then the SMS code, both inside Telegram.
You have `MKWL_LOGIN_TTL` seconds (default 320) to send the code before the
attempt is abandoned and its browser slot released.

A login that fails, times out, or is force-stopped leaves **nothing** behind: it
runs in a temporary `_pending_*` profile that is promoted on success and deleted
otherwise, and anything orphaned by a crash is swept at the next boot. (Before
this, every abandoned attempt left a directory that the panel then listed as a
real account.)

2FA accounts are detected but not supported yet.

### Per-account panel

📤 **Send** · ➕ **Build Contacts** (from a mobile prefix) · 📥 **Update
Contacts** · 🔄 **Refresh** · 🩺 **Session Check** · 🖼 **Photos → PDF** ·
⏹ **Stop** · 🗑 **Delete Account**.

**📥 Update Contacts is worth doing once per account.** Eitaa's contact list is
virtualized, so reading it from the DOM takes minutes and comes back truncated.
The API path returns the whole list in one call — measured at 1,094 contacts in
4 seconds — and caches it, so later sends start delivering immediately.

### Multi Send

Tick accounts, see the combined reach before starting, then send from all of them
into **one** live card with a per-account breakdown. Accounts already running a
job are skipped and named.

An account that reaches nobody is never dressed up as success: it is reported as
`failed` or `no_targets` **with the reason**, and the summary line says
`⚠️ Done — 1 failed, 1 with no peers` rather than a green ✅.

### Limits, and what they mean

`bot/cards.py::limit_kind()` classifies Eitaa's limits by **scope**, which is the
difference between "skip this person" and "this account is done":

| Server code | Scope | Self-heals? | Right action |
|---|---|---|---|
| `FLOOD_WAIT_n` | timed wait | ✅ after n seconds | wait; do **not** mark the recipient refused |
| `PEER_FLOOD` | this one recipient | ❌ | skip that recipient; it is remembered so later runs do not retry it |
| `ALL_PEER_FLOOD` | the whole account | ❌ | stop the run |

---

## Resource guard

Because one account means one Chromium, the panel accounts for the server
itself. 📊 **Resources**:

```
📊 SERVER RESOURCES
-------------------------------
• RAM: 🟢 5.8GB free of 7.8GB  (25.6% used)
• CPU: 2 cores · load 0.41 🟢
• Steal: 🟢 0.2%
• Disk: 🟡 6.1GB free of 42.0GB  (85.4% used)
• Swap: 2.0GB free of 2.0GB
• /dev/shm: 64MB
-------------------------------
• Browsers: 1 warm of 2 allowed · 1 in use
• Room: 1 more can start now (capped by the pool ceiling)
• Profiles: 12 profiles · 18.4GB
• Cache: 3.2GB reclaimable (cache only, no logouts)
• Idle: 2 with no session on disk: 98912…, 98935…
-------------------------------
🟡 Caches are large. 🧹 Clear Caches frees space, nobody logs out.
```

- **Steal** is the number that explains the most. On the old host, Chromium took
  158–203 s to boot; that was 30–89 % steal, not slow code, and no amount of
  tuning would have helped.
- **Room** states how many more browsers can start **and which limit binds
  first** (RAM, disk, or the pool ceiling).
- Under a container ceiling the cgroup limit is reported, not host RAM — mixing
  them is how "7.2 GB free of 1.0 GB" happened.

### 🧹 Resource Guard (Settings), two tiers

| Action | What it deletes | Logs anyone out? |
|---|---|---|
| 🧹 **Clear Caches** | `Cache/`, `Code Cache/`, `GPUCache/`, `DawnCache/`, `ShaderCache/`, `Service Worker/CacheStorage/` … | ❌ **No** |
| 🗂 **Dead Profiles** | whole profiles that hold **no session on disk** | ❌ nothing to lose |

**Why clearing caches is safe:** the Eitaa session lives in **IndexedDB**, which
is on a protected list along with `Local Storage`, `Cookies` and `Preferences`.
The sweep matches directory names against a cache allow-list and prunes the
session directories from the walk, so it cannot reach them even if a future
Chromium hides something called `Cache` inside one. This is why it is a one-tap
button while a full reset needs a typed confirmation.

**An account whose browser is open is skipped, not swept** — deleting cache from
under a running Chromium risks corrupting the very profile we are protecting. A
warm-but-idle session is closed first; an account mid-job is left alone and named
in the result card. Any failure is reported rather than folded into a
clean-looking number.

**Dead Profiles** uses an on-disk heuristic: it answers "is a session stored
here", not "does Eitaa still accept it". Chromium creates `IndexedDB/` on first
launch, so the check requires real bytes. If an account you believe is logged in
appears here, run 🩺 **Session Check** first — that one actually asks Eitaa.

---

## Configuration reference

Full annotated list: [`.env.example`](.env.example). The knobs that matter most:

### Credentials
`API_ID` · `API_HASH` · `BOT_TOKEN` · `OWNER_ID` · `REPORT_TO` (where log cards
go; defaults to the owner)

### Browser cost — the ones that decide capacity
| Key | Default | Notes |
|---|---|---|
| `MKWL_POOL_MAX_OPEN` | `1` | warm browsers. ~1 GB each. 2 cores → 2 |
| `MKWL_SESSION_POOL` | `1` | `0` = a fresh browser per job |
| `MKWL_POOL_IDLE_TTL` | `240` | close a standby session after this idle time |
| `MKWL_WARMPATH` | `0` | `1` reuses the booted page: 5 boots → 1 per session |
| `MKWL_HEADED_JOBS` | `0` | jobs need no pixels |
| `MKWL_LIGHT_ASSETS` | `1` | block images/video/fonts |

### Sending
`TEXT_SEND_DELAY` (3) · `SEND_CONCURRENCY` (1) · `MAX_FLOOD_WAIT` (90) ·
`MAX_CONSECUTIVE_FAILURES` (5) · `MKWL_STOP_ON_LIMIT` (1)

The CLI campaign has its **own** pacing (`SEND_MIN_DELAY`, `SEND_MAX_DELAY`,
`SEND_BATCH_SIZE`, `SEND_BATCH_COOLDOWN`) which the panel ignores by design.

### Login
`MKWL_LOGIN_TTL` (320) — **the** login window. Used by the panel login, the
portal, and the portal's internal fallback. It replaced four separate numbers
(300 hardcoded, 350, 600, 600) that all answered this same question, which is why
editing the one you found used to change nothing.

### Engine
`MKWL_ENABLE_DIRECT` (**0**) — leave off. Unlocks the engine switch for the
unstable browser-free engines.

### Off by default
`MKWL_PORTAL_ENABLED` (web login portal; also needs
`pip install fastapi uvicorn httpx` and a `cloudflared` binary) ·
`MKWL_LOG_GROUP_ID` (mirror cards to a Telegram group) · `MKWL_BOOST` +
`MKWL_BOOST_PREFIX` (contact boost) · `MKWL_APK_OCTET` (`.apk` sending)

Optional dependencies are imported lazily, so a missing one leaves the feature
off instead of crashing the bot — and now says so at startup.

---

## Troubleshooting

**`/start` does nothing**
Check `journalctl -u eimakei-bot -n 50`. If the bot logged `online`, confirm your
numeric id matches `OWNER_ID` — a non-owner is answered "This panel is private."

**`ValueError: Your API ID or Hash cannot be empty or None`**
`.env` has an empty `API_ID=` earlier in the file than your real value. Fill the
existing line in; do not append. The `[env]` lines at startup name the winning
line number.

**A setting has no effect**
Read the `[env]` warnings. Most likely a duplicate key (first wins) or a systemd
`Environment=` override.

**Login fails with `missing api_id/api_hash`**
See [About Eitaa's api_id / api_hash](#about-eitaas-api_id--api_hash).

**Login: `🚫 RATE LIMITED` / `FLOOD_WAIT_n`**
Eitaa is throttling code requests for that number. Wait the stated time; retrying
sooner makes it worse.

**`⌛ LOGIN TIMEOUT`**
The code did not arrive within `MKWL_LOGIN_TTL`. Nothing is left behind — start
again.

**`⚠️ LOGIN NOT CONFIRMED`**
The code was accepted but the app did not reach the chat list in time, which on a
slow host usually means it is still booting. The session is probably fine: open
the account and tap 📥 **Update Contacts**. If that reads your contacts, the login
worked. The profile is deliberately kept in this case.

**A send delivers nothing / a phantom account**
Phantom accounts from abandoned logins are fixed in this repository, but a
pre-existing one may remain from an older install. Settings → 🧹 **Resource
Guard** → 🗂 **Dead Profiles** lists profiles with no session.

**Jobs are slow / the browser takes minutes to boot**
Open 📊 **Resources** and read **Steal** first. Above ~20 % the host is the
problem, not the bot. Then check RAM and whether **Room** says another browser
can even start.

**Disk filling up**
Settings → 🧹 **Resource Guard** → 🧹 **Clear Caches**. Nobody is logged out.

**`.apk` files are rejected**
Eitaa filters the MIME type, not the name or the bytes. Toggle 📦 **APK send
mode** (`MKWL_APK_OCTET=1`), which sends as `application/octet-stream` while
keeping the real filename. Details: `docs/APK_SEND_STATUS.md`.

**Eitaa unreachable**
Re-run the reachability check in [Requirements](#requirements). A timeout on the
Eitaa hosts with `google.com` OK means this server's route is blackholed; no
setting fixes that.

---

## Tests

No CI: the offline suites are the gate. They stub Playwright at import and touch
neither a browser nor the network.

```bash
cd /root/Eimakei && . .venv/bin/activate
for t in bot_logic send_loop engines scenarios multi_parallel contacts_boost \
         photo_export warmpath portal portal_login worker logbus live_card \
         login_settle pool resources; do
  printf '%-16s ' "$t"; python -m bot.tests.test_$t >/dev/null 2>&1 && echo PASS || echo FAIL
done
python -m direct.tests.test_direct
```

All 16 bot suites plus the wire-format suite pass. `test_login_settle` takes
~20 s on purpose (it waits out real timeouts).

**Not covered**, so check these by hand after touching them: the
FastAPI/uvicorn/cloudflared layers (`portal/app.py`, `net.py`, `page.py`),
`worker/transport.py`, `worker/agent.py`, real Chromium/pool session opening,
`cli.py`, `jobs/campaign.py`, and everything under `deploy/`.

---

## What changed here

Relative to the `Mkwlsoso` baseline. Every entry was reproduced first, then
fixed, then mutation-checked — each fix was reverted to confirm the new tests go
red.

| Fix | Symptom it caused |
|---|---|
| `/start` decorator was on the wrong function | the panel never opened, and **no** error appeared in `journalctl` — the real handler was dead code while `/start` called a two-argument callback dispatcher |
| Temporary `_pending_*` login profiles | every abandoned login left a directory the panel listed as a real account |
| One `MKWL_LOGIN_TTL` | four different numbers answered "how long to wait for the code", so editing the one you found did nothing |
| `.env` trap reporting | a duplicated or blank key silently ate the value you set; credentials appended to the end of the file were ignored |
| Failures carry a reason | an account whose contact read crashed was queued as "0 contacts" and later opened a browser to reach nobody, with the exception discarded |
| Resource accounting + guard | RAM, disk, steal and browser headroom were invisible; caches grew unbounded with no safe way to reclaim them |
| `deploy/` pointed at the old repo | following the README installed the previous project's code, without any of the above |

Two defects were found **while writing the tests** and are fixed too: `cpu()`
reset its own sampling baseline on every call (so a rapidly refreshed panel would
have shown "measuring…" forever), and the cgroup reconciliation was untestable
inside `memory()` — it is now the pure function `reconcile_limits()`, whose
extraction immediately exposed an uncovered case.

---

## Project layout

```
bot/                the Telegram panel
  app.py            UI, callbacks, conversation flow, LiveCard, paging
  runner.py         JobManager: send, contacts, login, multi-account runs
  cards.py          every card + the bar()/eta() helpers
  resources.py      RAM/disk/CPU accounting and the cache sweep   [new]
  pending_profile.py temporary login profiles                     [new]
  contacts_store.py per-account contact cache
  progress_store.py resume ledger
  blocked_store.py  remembered PEER_FLOOD refusals
  transports.py     one interface over the three engines
  tests/            16 offline suites
eitaa/              the web-app driver (bridge engine) + login flow
capture/            browser session, warm pool, protocol capture
direct/             browser-free client (unstable; kept, gated off)
portal/             optional web login portal (off by default)
worker/             multi-server scaffolding (not wired in)
photo_export/ contacts_boost/ session_check/    feature packages
deploy/             systemd units + install scripts
docs/               ROADMAP.md (canonical status), protocol records
```

Every feature package is imported lazily, so deleting its folder reverts that
feature without breaking the bot.

**Status of everything, honestly labelled** (shipped / built-but-unverified /
scaffold / settled dead end): [`docs/ROADMAP.md`](docs/ROADMAP.md).
