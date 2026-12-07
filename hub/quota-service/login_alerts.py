#!/usr/bin/env python3
"""DM the owner on Discord when a hub login needs attention.

Runs every 5 min (login-alerts.timer) and reads only the hub:
- /v8/management/credentials: each OAuth account's status and renewal state
- claude-seat-pacer status: when each Claude login started and roughly when it ends

Each run sends at most one Discord DM listing what changed:
- a login whose renewal keeps failing (it serves until its access token runs out)
- a login that needs a new sign-in (it serves nothing), repeated once a day
- a Claude login that runs out within 3 days, and again within 1 day
- an account that works again after an alert
- the hub not answering for about 15 minutes, and when it is back

State is kept in ~/quota-history/login-alerts-state.json (0600) and saved only after
the DM went out, so a failed send is retried on the next run.

Setup: ~/.config/login-alerts/discord-token (bot token, 0600) and
~/.config/login-alerts/discord-user-id. The bot needs no permissions, only a server
in common with the recipient. An optional ~/.config/login-alerts/fix-hint replaces the
line appended under account problems. `--test` sends a test DM; `--dry-run` prints
instead.
"""
import argparse
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime

HUB = "http://127.0.0.1:8317"
KEY_FILE = os.path.expanduser("~/.config/cliproxyapi/management-key")
CONF_DIR = os.path.expanduser("~/.config/login-alerts")
STATE_FILE = os.path.expanduser("~/quota-history/login-alerts-state.json")
DISCORD = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (login-alerts, 1)"

OK, FAILING, SIGNIN = "ok", "failing", "signin"
FAILING_RUNS = 3              # ~15 min, so a short network blip doesn't alert
HUB_DOWN_RUNS = 3
REMIND_SECONDS = 24 * 3600
ENDS_WARN_DAYS = (3, 1)
# 2026-12-06: a Claude login signed in at 03:27:24 had its refresh refused at 03:27:24
# 29 days later (the 4-hourly refresh before it succeeded). Refreshes don't extend it.
LOGIN_DAYS = 29
FAILING_HINTS = ("invalid grant", "invalid_grant", "refresh")
# claude-seat-pacer login states: ok, ageing (renews fine, ends within days; covered by
# the ends_around warning), failing, stalled (renewal overdue) and expired.
SEAT_OK = (None, "", "ok", "ageing")
SEAT_SIGNIN = ("expired",)
DEFAULT_HINT = "Sign in to these accounts again to restore them."


def epoch(value):
    if value in (None, ""):
        return None
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def when(ts):
    return datetime.fromtimestamp(ts).strftime("%a %d %b %H:%M")


def label(cred):
    who = cred.get("email") or cred.get("label") or cred.get("name") or cred.get("id")
    return f"{who} ({cred.get('provider')})"


def classify(cred, seat):
    """Return (state, detail) for one credential."""
    detail = cred.get("status_message") or cred.get("renewal_state") or ""
    if (cred.get("requires_sign_in") or cred.get("renewal_state") == "expired_sign_in_required"
            or cred.get("recovery_stage") == "sign_in_required"):
        return SIGNIN, detail
    login_state = ((seat or {}).get("login") or {}).get("state")
    if login_state in SEAT_SIGNIN:
        return SIGNIN, f"seat-pacer: {login_state}"
    if login_state not in SEAT_OK:
        return FAILING, f"seat-pacer: {login_state}"
    if any(hint in (cred.get("status_message") or "").lower() for hint in FAILING_HINTS):
        return FAILING, detail
    return OK, detail


def login_end(seat):
    """When renewals stop: seat-pacer's ends_around (sign-in + 30 days), capped at
    sign-in + LOGIN_DAYS, since Anthropic refused a refresh at exactly 29 days."""
    login = (seat or {}).get("login") or {}
    ends, began = epoch(login.get("ends_around")), epoch(login.get("logged_in_at"))
    if began:
        return min(ends or began + LOGIN_DAYS * 86400, began + LOGIN_DAYS * 86400)
    return ends


def watched(cred):
    return cred.get("provider") not in (None, "", "unknown") and not cred.get("disabled")


def step_account(prev, cred, seat, now):
    """Advance one account's record. Returns (record, message lines)."""
    state, detail = classify(cred, seat)
    rec = dict(prev or {})
    rec.setdefault("alerted", None)
    lines = []
    name = label(cred)

    if state == OK:
        if rec["alerted"]:
            lines.append(f"✅ {name} works again.")
        rec.update(state=OK, streak=0, alerted=None)
    elif state == FAILING:
        rec["streak"] = rec.get("streak", 0) + 1 if rec.get("state") == FAILING else 1
        rec["state"] = FAILING
        if not rec["alerted"] and rec["streak"] >= FAILING_RUNS:
            until = epoch(cred.get("access_token_expires_at"))
            tail = f" It keeps serving until about {when(until)}, then" if until else " It"
            lines.append(f"⚠️ {name}: login renewal is failing ({detail}).{tail} "
                         "needs a new sign-in.")
            rec["alerted"] = FAILING
    else:
        rec.update(state=SIGNIN, streak=0)
        if rec["alerted"] != SIGNIN:
            # The hub flags sign-in as soon as a renewal is refused, while the current
            # access token keeps serving until it expires.
            until = epoch(cred.get("access_token_expires_at"))
            serving = (f"it keeps serving until about {when(until)}" if until and until > now
                       else "it is not serving")
            lines.append(f"🔴 {name} needs a new sign-in ({detail}); {serving}.")
            rec.update(alerted=SIGNIN, reminded=now, since=now)
        elif now - rec.get("reminded", 0) >= REMIND_SECONDS:
            since = rec.get("since") or rec["reminded"]
            lines.append(f"🔴 Still waiting: {name} needs a new sign-in (since {when(since)}).")
            rec["reminded"] = now

    ends = login_end(seat)
    if ends != rec.get("ends"):
        rec.update(ends=ends, ends_warned=[])
    if state == OK and ends and ends > now:
        due = [d for d in ENDS_WARN_DAYS if ends - now <= d * 86400]
        if due and min(due) not in rec["ends_warned"]:
            hours = (ends - now) // 3600
            left = f"{hours // 24} days" if hours >= 48 else f"{hours} hours"
            lines.append(f"⏳ {name}: login runs out around {when(ends)} (in {left}). "
                         "Sign in again before then.")
            rec["ends_warned"] = sorted(set(rec["ends_warned"]) | set(due))
    return rec, lines


def evaluate(state, creds, seats, now, hub_error=None):
    """Pure core: returns (new state, message lines). Never mutates `state`."""
    new = {"accounts": dict(state.get("accounts") or {}), "hub": dict(state.get("hub") or {})}
    hub = new["hub"]
    lines = []
    if hub_error is not None:
        hub["fails"] = hub.get("fails", 0) + 1
        if hub["fails"] >= HUB_DOWN_RUNS and not hub.get("alerted"):
            lines.append(f"🔴 The hub on {socket.gethostname()} isn't answering ({hub_error}).")
            hub["alerted"] = True
        return new, lines
    if hub.get("alerted"):
        lines.append("✅ The hub answers again.")
    new["hub"] = {"fails": 0}

    seen = set()
    for cred in creds:
        if not watched(cred) or not cred.get("id"):
            continue
        seen.add(cred["id"])
        rec, more = step_account(new["accounts"].get(cred["id"]), cred, seats.get(cred["id"]), now)
        new["accounts"][cred["id"]] = rec
        lines += more
    for gone in set(new["accounts"]) - seen:
        del new["accounts"][gone]
    return new, lines


def compose(lines, hint=DEFAULT_HINT):
    text = "\n".join(lines)
    if any(line.startswith(("🔴", "⚠️", "⏳")) and not line.startswith("🔴 The hub")
           for line in lines):
        text += "\n\n" + hint
    return text[:2000]


def hub_get(path):
    with open(KEY_FILE) as fh:
        key = fh.read().strip()
    req = urllib.request.Request(HUB + path, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def read_hub():
    creds = hub_get("/v8/management/credentials").get("files", [])
    seats = {}
    try:
        for a in hub_get("/v0/management/plugins/claude-seat-pacer/status").get("auths", []):
            if a.get("auth_id"):
                seats[a["auth_id"]] = a
    except (OSError, ValueError):
        pass  # the plugin is optional; hub fields still drive the alerts
    return creds, seats


def conf(name):
    with open(os.path.join(CONF_DIR, name)) as fh:
        return fh.read().strip()


def fix_hint():
    try:
        return conf("fix-hint") or DEFAULT_HINT
    except OSError:
        return DEFAULT_HINT


def discord(path, body):
    req = urllib.request.Request(
        DISCORD + path, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bot {conf('discord-token')}",
                 "Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        try:
            info = json.load(exc)
            reason = f"{info.get('code')} {info.get('message')}"
        except ValueError:
            reason = exc.reason
        raise RuntimeError(f"Discord {path.split('/')[1]} failed: HTTP {exc.code} {reason}")


def send_dm(text):
    channel = discord("/users/@me/channels", {"recipient_id": conf("discord-user-id")})
    discord(f"/channels/{channel['id']}/messages",
            {"content": text, "allowed_mentions": {"parse": []}})


def load_state():
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print, send and save nothing")
    parser.add_argument("--test", action="store_true", help="send a test DM and exit")
    args = parser.parse_args()

    if args.test:
        send_dm(f"👋 Test from login alerts on {socket.gethostname()}. "
                "Hub login alerts will arrive here.")
        print("test DM sent")
        return 0

    now = int(datetime.now().timestamp())
    state = load_state()
    try:
        creds, seats = read_hub()
        hub_error = None
    except (OSError, ValueError) as exc:
        creds, seats, hub_error = [], {}, str(exc)[:120] or type(exc).__name__
    new, lines = evaluate(state, creds, seats, now, hub_error)

    if args.dry_run:
        for cred in creds:
            if watched(cred):
                st, detail = classify(cred, seats.get(cred.get("id")))
                ends = login_end(seats.get(cred.get("id")))
                print(f"{st:8} {label(cred):40} ends~{when(ends) if ends else '?':16} {detail}")
        print("\n--- would send ---\n" + (compose(lines, fix_hint()) if lines else "(nothing)"))
        return 0

    if lines:
        send_dm(compose(lines, fix_hint()))
    save_state(new)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError) as exc:
        print(f"login-alerts: {exc}", file=sys.stderr)
        sys.exit(1)
