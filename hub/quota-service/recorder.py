#!/usr/bin/env python3
"""Record pooled quota snapshots for the Management Center quota page.

Every run (systemd timer, every 5 min) reads:
- /v8/management/credentials quota signals (Claude + Codex response headers)
- claude-seat-pacer status (fresher Claude usage-endpoint readings)
- Antigravity quota summaries via /v8/management/requests/api-call (Google Cloud
  Code does not emit rate-limit headers on inference responses)
and appends one sample to public/history.json, keeping 14 days. Accounts are
keyed by the hub's auth_index, so the file holds no emails or tokens. Makes no
calls to Anthropic or OpenAI.

After a hub restart the cached signals stay empty until traffic flows, so an
account with no reading at all repeats its last known one (src "carry", same
"seen") for up to CARRY_SECONDS; windows that have reset since are dropped.

Per account: "w" weekly, "f" 5-hour and, optionally:
- Claude: "wf" the Fable meter (0..100 over the half of the weekly limit that
  Fable may use).
- Antigravity: "w"/"f" hold the Gemini Models group; "w3p"/"f3p" hold the
  independent Claude and GPT models group when reported.
Optional keys are left out when unknown, so older samples and other providers
simply have none.
"""
import json
import os
import re
import time
import urllib.request
from datetime import datetime

HUB = "http://127.0.0.1:8317"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "public", "history.json")
KEEP_SECONDS = 14 * 24 * 3600
CARRY_SECONDS = 6 * 3600
PLAN_REFRESH_SECONDS = 6 * 3600
KEY_FILE = os.path.expanduser("~/.config/cliproxyapi/management-key")
# Windows written only when known, to keep the file small.
OPTIONAL_WINDOWS = ("wf", "w3p", "f3p")
# Display names the usage endpoint has used for the Fable-scoped weekly limit.
FABLE_SCOPES = ("fable", "fable 5")

# Mirrors src/utils/quota/constants.ts and src/services/api/antigravitySubscription.ts.
ANTIGRAVITY_QUOTA_URLS = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:retrieveUserQuotaSummary",
    "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
)
ANTIGRAVITY_CODE_ASSIST_URL = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
)
ANTIGRAVITY_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "Content-Type": "application/json",
    "User-Agent": "antigravity/hub/2.23.0 darwin/arm64",
}
ANTIGRAVITY_PLAN_BY_TIER = {
    "free-tier": "free",
    "g1-pro-tier": "pro",
    "g1-ultra-tier": "ultra",
    "g1-ultra-lite-tier": "ultra-lite",
}
ANTIGRAVITY_WEEKLY_LABELS = {"weekly limit"}
ANTIGRAVITY_FIVE_HOUR_LABELS = {
    "5 hour limit", "5-hour limit", "five hour limit", "five-hour limit",
}
ANTIGRAVITY_WEEKLY_WINDOWS = {"weekly", "week"}
ANTIGRAVITY_FIVE_HOUR_WINDOWS = {"5h", "five-hour", "five_hour"}


def _key():
    with open(KEY_FILE) as fh:
        return fh.read().strip()


def get(path):
    req = urllib.request.Request(HUB + path, headers={"Authorization": f"Bearer {_key()}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def post(path, payload, timeout=20):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        HUB + path,
        data=data,
        headers={
            "Authorization": f"Bearer {_key()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def api_call(auth_index, url, body_dict, headers=None, timeout=20):
    res = post(
        "/v8/management/requests/api-call",
        {
            "authIndex": auth_index,
            "method": "POST",
            "url": url,
            "header": dict(headers or ANTIGRAVITY_HEADERS),
            "data": json.dumps(body_dict),
        },
        timeout=timeout,
    )
    status = res.get("status_code")
    if status is None:
        status = res.get("statusCode")
    body = res.get("body")
    if body is None:
        body = res.get("bodyText")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    return status, body


def _norm_text(value):
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _strip_remaining(value):
    return re.sub(r"\s*(?:-|:)?\s*remaining$", "", value).strip()


def antigravity_project_id(cred):
    """Extract the Cloud Code project id from a credential metadata object."""
    if not isinstance(cred, dict):
        return None
    candidates = [cred.get("project_id"), cred.get("projectId")]
    for container_key, extra_keys in (
        ("metadata", ("project_id", "projectId")),
        ("attributes", ("project_id", "projectId", "gemini_virtual_project")),
    ):
        container = cred.get(container_key)
        if isinstance(container, dict):
            candidates.extend(container.get(k) for k in extra_keys)
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _classify_antigravity_group(group, buckets):
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        bid = str(bucket.get("bucketId") or bucket.get("bucket_id") or "").strip().lower()
        if bid.startswith("gemini-"):
            return "gemini"
        if bid.startswith("3p-"):
            return "3p"
    label = _norm_text(group.get("displayName") or group.get("display_name"))
    if "gemini" in label:
        return "gemini"
    if "claude" in label or "gpt" in label:
        return "3p"
    return None


def _classify_antigravity_bucket(bucket):
    win = _norm_text(bucket.get("window"))
    if win in ANTIGRAVITY_WEEKLY_WINDOWS:
        return "weekly"
    if win in ANTIGRAVITY_FIVE_HOUR_WINDOWS:
        return "5h"
    label = _strip_remaining(_norm_text(bucket.get("displayName") or bucket.get("display_name")))
    if label in ANTIGRAVITY_WEEKLY_LABELS:
        return "weekly"
    if label in ANTIGRAVITY_FIVE_HOUR_LABELS:
        return "5h"
    return None


def parse_antigravity_summary(payload):
    """Extract Gemini and Claude/GPT weekly & 5h windows from retrieveUserQuotaSummary."""
    out = {"gemini_w": None, "gemini_f": None, "tp_w": None, "tp_f": None}
    if not isinstance(payload, dict) or not isinstance(payload.get("groups"), list):
        return out
    for group in payload["groups"]:
        if not isinstance(group, dict):
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        kind = _classify_antigravity_group(group, buckets)
        if kind not in ("gemini", "3p"):
            continue
        prefix = "gemini" if kind == "gemini" else "tp"
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            slot = _classify_antigravity_bucket(bucket)
            if slot not in ("weekly", "5h"):
                continue
            raw_frac = bucket.get("remainingFraction")
            if raw_frac is None:
                raw_frac = bucket.get("remaining_fraction")
            frac = num(raw_frac)
            if frac is None:
                continue
            frac = min(1.0, max(0.0, frac))
            used = (1.0 - frac) * 100.0
            reset = epoch(bucket.get("resetTime") or bucket.get("reset_time"))
            key = f"{prefix}_{'w' if slot == 'weekly' else 'f'}"
            if out[key] is None:
                out[key] = window(used, reset)
    return out


def merge_antigravity_summaries(base, extra):
    """Fill missing windows in `base` from `extra` without overwriting found ones."""
    return {
        key: base.get(key) if base.get(key) is not None else extra.get(key)
        for key in ("gemini_w", "gemini_f", "tp_w", "tp_f")
    }


def parse_antigravity_plan(payload):
    """Extract a normalized plan name (ultra, pro, free, ultra-lite) from loadCodeAssist."""
    if not isinstance(payload, dict):
        return None
    paid = payload.get("paidTier") or payload.get("paid_tier")
    current = payload.get("currentTier") or payload.get("current_tier")
    tier = paid if isinstance(paid, dict) and paid.get("id") else current
    if not isinstance(tier, dict):
        return None
    tier_id = str(tier.get("id") or "").strip().lower()
    if tier_id in ANTIGRAVITY_PLAN_BY_TIER:
        return ANTIGRAVITY_PLAN_BY_TIER[tier_id]
    name = str(tier.get("name") or "").strip()
    return name or None


def recent_plan_from_samples(samples, idx, now, max_age=PLAN_REFRESH_SECONDS):
    """Reuse an account's recently recorded plan so loadCodeAssist isn't polled every 5 min."""
    for sample in reversed(samples):
        t = sample.get("t")
        if not isinstance(t, (int, float)) or now - t > max_age:
            break
        for account in sample.get("a", []):
            if account.get("id") == idx and account.get("plan"):
                return account["plan"]
    return None


def fetch_antigravity_summary(auth_index, project_id):
    merged = {"gemini_w": None, "gemini_f": None, "tp_w": None, "tp_f": None}
    for url in ANTIGRAVITY_QUOTA_URLS:
        try:
            status, body = api_call(auth_index, url, {"project": project_id})
        except Exception:
            continue
        if not isinstance(status, int) or status < 200 or status >= 300:
            continue
        merged = merge_antigravity_summaries(merged, parse_antigravity_summary(body))
        if merged["gemini_w"] is not None or merged["gemini_f"] is not None:
            break
    return merged


def fetch_antigravity_plan(auth_index):
    try:
        status, body = api_call(
            auth_index,
            ANTIGRAVITY_CODE_ASSIST_URL,
            {"metadata": {"ideType": "ANTIGRAVITY"}},
        )
    except Exception:
        return None
    if not isinstance(status, int) or status < 200 or status >= 300:
        return None
    return parse_antigravity_plan(body)


def epoch(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or str(value).isdigit():
        return int(float(value))
    return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def window(used, resets):
    return None if used is None else {"used": round(used, 2), "reset": resets}


def header_window(sig, name):
    """One Claude unified-header window ("7d", "5h", "7d_oi"), or None."""
    used = num(sig.get(f"Anthropic-Ratelimit-Unified-{name}-Utilization"))
    return window(None if used is None else used * 100,
                  epoch(sig.get(f"Anthropic-Ratelimit-Unified-{name}-Reset")))


def pacer_window(snap, kind, scopes=None):
    """The first seat-pacer window of `kind` (and one of `scopes`, if given), or None."""
    for w in (snap or {}).get("windows", []):
        if w.get("kind") != kind:
            continue
        if scopes is not None and str(w.get("scope") or "").strip().lower() not in scopes:
            continue
        used = num(w.get("utilization"))
        if used is not None:
            return window(used * 100, epoch(w.get("resets_at")))
    return None


def claude_reading(sig, seen, snap):
    """(weekly, five_hour, fable, seen, src) for one Claude account.

    Header signals by default; a seat-pacer snapshot at least as fresh replaces
    the windows it reports. The Fable-scoped weekly window is "7d_oi" in the
    headers and a "weekly_scoped" window scoped to Fable in the snapshot; when the
    preferred source has none, the other one is used.
    """
    weekly, five, fable = (header_window(sig, name) for name in ("7d", "5h", "7d_oi"))
    src = "headers"
    pacer_fable = pacer_window(snap, "weekly_scoped", FABLE_SCOPES)
    pacer_seen = epoch(snap.get("observed_at")) if snap else None
    if snap and (seen is None or (pacer_seen is not None and pacer_seen >= seen)):
        weekly = pacer_window(snap, "seven_day") or weekly
        five = pacer_window(snap, "five_hour") or five
        fable = pacer_fable or fable
        seen, src = pacer_seen, "usage"
    elif fable is None:
        fable = pacer_fable
    return weekly, five, fable, seen, src


def carry_forward(accounts, samples, now):
    """Fill accounts without any reading from their newest earlier one (<= CARRY_SECONDS old)."""
    for rec in accounts:
        if rec.get("seen") is not None:
            continue
        for sample in reversed(samples):
            prev = next((a for a in sample.get("a", []) if a.get("id") == rec["id"]), None)
            if prev is None or prev.get("seen") is None:
                continue
            if now - prev["seen"] <= CARRY_SECONDS:
                for key in ("w", "f") + OPTIONAL_WINDOWS:
                    win = prev.get(key)
                    win = win if win and (win.get("reset") is None or win["reset"] > now) \
                        else None
                    if win is not None or key not in OPTIONAL_WINDOWS:
                        rec[key] = win
                if prev.get("plan") and not rec.get("plan"):
                    rec["plan"] = prev["plan"]
                rec.update({"seen": prev["seen"], "src": "carry"})
            break
    return accounts


def main():
    now = int(time.time())
    try:
        data = json.load(open(OUT))
    except (OSError, ValueError):
        data = {"version": 1, "interval": 300, "samples": []}
    data["samples"] = [s for s in data["samples"] if s["t"] >= now - KEEP_SECONDS]

    accounts = []
    pacer = {}
    try:
        for a in get("/v0/management/plugins/claude-seat-pacer/status").get("auths", []):
            snap = a.get("snapshot") or {}
            if snap.get("auth_index"):
                pacer[snap["auth_index"]] = snap
    except Exception:
        pass  # plugin missing or down: fall back to header signals

    for f in get("/v8/management/credentials").get("files", []):
        provider, idx = f.get("provider"), f.get("auth_index")
        if provider not in ("claude", "codex", "antigravity") or not idx:
            continue
        sig = (f.get("quota") or {}).get("signals") or {}
        seen = epoch((f.get("quota") or {}).get("observed_at"))
        on = not f.get("disabled", False)
        rec = {"id": idx, "p": provider, "on": on}
        fable = None
        tp_w = None
        tp_f = None
        if provider == "claude":
            weekly, five, fable, seen, src = claude_reading(sig, seen, pacer.get(idx))
        elif provider == "codex":
            primary_minutes = num(sig.get("X-Codex-Primary-Window-Minutes")) or 0
            secondary_minutes = num(sig.get("X-Codex-Secondary-Window-Minutes")) or 0
            primary = window(num(sig.get("X-Codex-Primary-Used-Percent")),
                             epoch(sig.get("X-Codex-Primary-Reset-At")))
            secondary = window(num(sig.get("X-Codex-Secondary-Used-Percent")),
                               epoch(sig.get("X-Codex-Secondary-Reset-At")))
            weekly = primary if primary_minutes >= 10080 else (secondary if secondary_minutes >= 10080 else primary)
            five = primary if 0 < primary_minutes <= 300 else (secondary if 0 < secondary_minutes <= 300 else None)
            src = "headers"
            rec["plan"] = sig.get("X-Codex-Plan-Type")
        else:
            weekly = None
            five = None
            seen = None
            src = "usage"
            project_id = antigravity_project_id(f)
            if on and not f.get("requires_sign_in", False) and project_id:
                summary = fetch_antigravity_summary(idx, project_id)
                weekly = summary["gemini_w"]
                five = summary["gemini_f"]
                tp_w = summary["tp_w"]
                tp_f = summary["tp_f"]
                if any(v is not None for v in (weekly, five, tp_w, tp_f)):
                    seen = now
                    plan = recent_plan_from_samples(data["samples"], idx, now) or fetch_antigravity_plan(idx)
                    if plan:
                        rec["plan"] = plan
        rec.update({"w": weekly, "f": five, "seen": seen, "src": src})
        if fable is not None:
            rec["wf"] = fable
        if tp_w is not None:
            rec["w3p"] = tp_w
        if tp_f is not None:
            rec["f3p"] = tp_f
        accounts.append(rec)

    carry_forward(accounts, data["samples"], now)
    data["samples"].append({"t": now, "a": accounts})
    data["updated"] = now
    tmp = OUT + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, separators=(",", ":"))
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)
    print(f"recorded {len(accounts)} accounts, {len(data['samples'])} samples")


if __name__ == "__main__":
    main()
