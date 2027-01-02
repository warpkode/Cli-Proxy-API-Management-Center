#!/usr/bin/env python3
"""Record pooled quota snapshots for the Management Center quota page.

Every run (systemd timer, every 5 min) reads:
- /v8/management/credentials quota signals (Claude + Codex response headers)
- claude-seat-pacer status (fresher Claude usage-endpoint readings)
- quota endpoints of the providers that send no rate-limit headers, via
  /v8/management/requests/api-call: Antigravity, xAI, Kimi, Devin, Copilot, Meta
  and Google AI Ultra
and appends one sample to public/history.json, keeping 14 days. Accounts are
keyed by the hub's auth_index, so the file holds no emails or tokens. Makes no
calls to Anthropic or OpenAI, and never sends an inference request.

Kimi, Copilot and Meta keep what their quota request needs (the account's domain or
a second token) in the credential file, so the hub is asked for that file. It stays
in memory for the one request and is never written, logged or printed.

After a hub restart the cached signals stay empty until traffic flows, so an
account with no reading at all repeats its last known one (src "carry", same
"seen") for up to CARRY_SECONDS; windows that have reset since are dropped.

Per account: "w" the long window, "f" the short one. They are a week and 5 hours
unless the window says otherwise in "len" (seconds): Copilot, Google AI Ultra and
some xAI and Kimi plans are monthly, and Devin's short window is a day. Optionally:
- Claude: "wf" the Fable meter (0..100 over the half of the weekly limit that
  Fable may use).
- Antigravity: "w"/"f" hold the Gemini Models group; "w3p"/"f3p" hold the
  independent Claude and GPT models group when reported.
Optional keys are left out when unknown, so older samples and other providers
simply have none.
"""
import calendar
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HUB = "http://127.0.0.1:8317"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "public", "history.json")
KEEP_SECONDS = 14 * 24 * 3600
CARRY_SECONDS = 6 * 3600
PLAN_REFRESH_SECONDS = 6 * 3600
KEY_FILE = os.path.expanduser("~/.config/cliproxyapi/management-key")
# Windows written only when known, to keep the file small.
OPTIONAL_WINDOWS = ("wf", "w3p", "f3p")
DAY_SECONDS = 24 * 3600
WEEK_SECONDS = 7 * DAY_SECONDS
MONTH_SECONDS = 30 * DAY_SECONDS
FIVE_HOUR_SECONDS = 5 * 3600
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

BEARER = {"Authorization": "Bearer $TOKEN$", "Accept": "application/json"}
XAI_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing"
XAI_SETTINGS_URL = "https://cli-chat-proxy.grok.com/v1/settings"
XAI_USER_URL = "https://cli-chat-proxy.grok.com/v1/user?include=subscription"
XAI_HEADERS = {
    **BEARER,
    "x-xai-token-auth": "xai-grok-cli",
    "x-grok-client-version": "1.0.70",
    "User-Agent": "grok-pager/1.0.70 grok-shell/1.0.70 (macos; aarch64)",
}
KIMI_BASE_URLS = {
    "com": "https://api.kimi.com/coding/v1",
    "ai": "https://api.kimi.ai/coding/v1",
}
DEVIN_STATUS_URL = (
    "https://server.codeium.com/exa.seat_management_pb.SeatManagementService/GetUserStatus"
)
COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"
META_QUOTA_URL = "https://api.meta.ai/muse-code/key"
GOOGLE_ULTRA_QUOTA_URL = (
    "https://generativelanguage.googleapis.com/v1alpha:getUsagePerUserQuota"
)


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


def api_call(auth_index, url, body_dict, headers=None, timeout=20, method="POST"):
    request = {
        "authIndex": auth_index,
        "method": method,
        "url": url,
        "header": dict(headers or ANTIGRAVITY_HEADERS),
    }
    if body_dict is not None:
        request["data"] = json.dumps(body_dict)
    res = post("/v8/management/requests/api-call", request, timeout=timeout)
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


def window(used, resets, length=None):
    """One recorded window; `length` (seconds) is kept only where the slot's default is wrong."""
    if used is None:
        return None
    win = {"used": round(used, 2), "reset": resets}
    if length:
        win["len"] = int(round(length))
    return win


def percent(value):
    """A 0..100 figure; None for anything else, so unknown usage never reads as zero."""
    value = num(value)
    return value if value is not None and 0 <= value <= 100 else None


def utc_epoch(value):
    """Like epoch(), reading a date or time without a zone as UTC; None when unreadable."""
    try:
        if isinstance(value, str) and not value.strip().isdigit():
            at = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return int((at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp())
        return epoch(value) or None
    except (ValueError, OverflowError):
        return None


def month_before(reset):
    """Length of the calendar month that ends at `reset` (30 days when unknown)."""
    if reset is None:
        return MONTH_SECONDS
    end = datetime.fromtimestamp(reset, timezone.utc)
    year, month = (end.year, end.month - 1) if end.month > 1 else (end.year - 1, 12)
    day = min(end.day, calendar.monthrange(year, month)[1])
    return reset - int(end.replace(year=year, month=month, day=day).timestamp())


def slot_windows(rows):
    """Choose (long, short) from (used, reset, length) rows.

    The weekly window is the long one when there is one, else the longest. The short
    one is the shortest of the rest. `len` is left out where it is the slot's default.
    """
    rows = [row for row in rows if row[0] is not None and row[2]]
    if not rows:
        return None, None
    is_week = lambda row: abs(row[2] - WEEK_SECONDS) < 3600
    long = next((row for row in rows if is_week(row)), None) or max(rows, key=lambda row: row[2])
    shorter = [row for row in rows if row[2] < long[2]]
    short = min(shorter, key=lambda row: row[2]) if shorter else None
    return (
        window(long[0], long[1], None if is_week(long) else long[2]),
        window(short[0], short[1], None if short[2] == FIVE_HOUR_SECONDS else short[2])
        if short else None,
    )


def as_dict(value):
    return value if isinstance(value, dict) else {}


def text(value):
    return value.strip() or None if isinstance(value, str) else None


# ---- Providers read from their own quota endpoint -------------------------------
#
# parse_* are pure and take one decoded response. read_* make the calls and return
# (long, short, plan); `plan` is None unless it came with the quota, in which case
# PLAN_READERS is not asked.


def parse_xai_billing(payload):
    """(used, reset, length) of the active period: credits first, else the monthly budget."""
    config = as_dict(as_dict(payload).get("config"))
    field = lambda camel, snake: config.get(camel, config.get(snake))
    cents = lambda value: num(value.get("val") if isinstance(value, dict) else value)
    period = as_dict(field("currentPeriod", "current_period"))
    start = utc_epoch(period.get("start") or field("billingPeriodStart", "billing_period_start"))
    end = utc_epoch(period.get("end") or field("billingPeriodEnd", "billing_period_end"))
    monthly = "monthly" in str(period.get("type") or "").lower()
    used = percent(field("creditUsagePercent", "credit_usage_percent"))
    if used is None and not period:
        monthly = True
        limit, spent = cents(field("monthlyLimit", "monthly_limit")), cents(config.get("used"))
        if limit and limit > 0 and spent is not None:
            used = min(100.0, max(0.0, spent / limit * 100))
    if used is None:
        return None
    if start is not None and end is not None and end > start:
        length = end - start
    else:
        length = month_before(end) if monthly else WEEK_SECONDS
    return used, end, length


def read_xai(cred):
    credits = fetch(cred, XAI_BILLING_URL + "?format=credits", XAI_HEADERS)
    row = parse_xai_billing(credits)
    config = as_dict(as_dict(credits).get("config"))
    # A period without a figure is unknown usage; monthly spending must not stand in for it.
    if row is None and not (config.get("currentPeriod") or config.get("current_period")):
        row = parse_xai_billing(fetch(cred, XAI_BILLING_URL, XAI_HEADERS))
    return (*slot_windows([row] if row else []), None)


def xai_plan(cred):
    settings = as_dict(fetch(cred, XAI_SETTINGS_URL, XAI_HEADERS))
    shown = text(settings.get("subscription_tier_display") or settings.get("subscriptionTierDisplay"))
    if shown:
        return shown
    user = as_dict(fetch(cred, XAI_USER_URL, XAI_HEADERS))
    return text(user.get("subscriptionTier") or user.get("subscription_tier"))


def kimi_domain(credential, cred):
    """"ai" or "com", in the backend's order: domain, base_url, type, then provider."""
    def of(value):
        value = str(value or "").strip().lower()
        if value in ("ai", "kimi-ai", "kimi.ai") or value.endswith(".kimi.ai"):
            return "ai"
        if value in ("com", "kimi", "kimi.com") or value.endswith(".kimi.com"):
            return "com"
        return None
    if text(credential.get("domain")):
        return of(credential["domain"]) or "com"
    base = credential.get("base_url") if "base_url" in credential else credential.get("base-url")
    try:
        host = urllib.parse.urlsplit(str(base or "")).hostname
    except ValueError:
        host = None
    provider = str(cred.get("provider") or cred.get("type") or "").replace("_", "-")
    return of(host) or of(credential.get("type")) or of(provider) or "com"


KIMI_UNIT_SECONDS = (("second", 1), ("hour", 3600), ("day", DAY_SECONDS), ("week", WEEK_SECONDS),
                     ("month", MONTH_SECONDS))


def _kimi_row(data, duration, unit, default):
    limit, used, left = (num(data.get(key)) for key in ("limit", "used", "remaining"))
    if not limit or limit <= 0:
        return None
    if used is None:
        if left is None:
            return None
        used = limit - left
    unit = str(unit or "").lower()
    scale = next((size for name, size in KIMI_UNIT_SECONDS if name in unit), 60)
    length = duration * scale if duration and duration > 0 else default
    reset = next((data[key] for key in ("reset_at", "resetAt", "reset_time", "resetTime")
                  if data.get(key)), None)
    return min(100.0, max(0.0, used / limit * 100)), utc_epoch(reset), length


def parse_kimi_usage(payload):
    """(used, reset, length) rows from the weekly total, the rolling limits and the monthly total."""
    payload = as_dict(payload)
    rows = [_kimi_row(as_dict(payload.get("usage")), None, None, WEEK_SECONDS)]
    limits = payload.get("limits")
    for item in limits if isinstance(limits, list) else []:
        item = as_dict(item)
        detail, span = as_dict(item.get("detail")) or item, as_dict(item.get("window"))
        pick = lambda key: next((d[key] for d in (span, item, detail) if d.get(key)), None)
        rows.append(_kimi_row(detail, num(pick("duration")), pick("timeUnit"), None))
    month = as_dict(as_dict(payload.get("usages")).get("limit_month_total"))
    ratio, reset = num(month.get("used_ratio")), utc_epoch(month.get("reset_time"))
    if ratio is not None:
        rows.append((min(100.0, max(0.0, ratio * 100)), reset, month_before(reset)))
    return [row for row in rows if row]


def read_kimi(cred):
    base = KIMI_BASE_URLS[kimi_domain(credential_file(cred), cred)]
    return (*slot_windows(parse_kimi_usage(fetch(cred, base + "/usages", BEARER))), None)


def kimi_plan(cred):
    base = KIMI_BASE_URLS[kimi_domain(credential_file(cred), cred)]
    return text(as_dict(fetch(cred, base + "/me", BEARER)).get("user_level_name"))


def parse_devin_status(payload):
    """([(used, reset, length)], plan) from GetUserStatus."""
    status = as_dict(as_dict(as_dict(payload).get("userStatus")).get("planStatus"))
    rows = []
    for name, length in (("weekly", WEEK_SECONDS), ("daily", DAY_SECONDS)):
        left = percent(status.get(f"{name}QuotaRemainingPercent"))
        if left is not None:
            rows.append((100 - left, utc_epoch(status.get(f"{name}QuotaResetAtUnix")), length))
    return rows, text(as_dict(status.get("planInfo")).get("planName"))


def read_devin(cred):
    client = {"ideName": "chisel", "ideVersion": "3000.10.21", "apiKey": "$TOKEN$", "locale": "en",
              "os": "darwin", "extensionVersion": "3000.10.21", "clientName": "chisel"}
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1"}
    rows, plan = parse_devin_status(fetch(cred, DEVIN_STATUS_URL, headers, {"metadata": client}))
    return (*slot_windows(rows), plan)


def parse_copilot_user(payload):
    """((used, reset, length) or None, plan) for the monthly premium requests."""
    payload = as_dict(payload)
    premium = as_dict(as_dict(payload.get("quota_snapshots")).get("premium_interactions"))
    left = None if premium.get("unlimited") is True else percent(premium.get("percent_remaining"))
    reset = utc_epoch(payload.get("quota_reset_date_utc") or payload.get("quota_reset_date"))
    row = None if left is None else (100 - left, reset, month_before(reset))
    plan = text(payload.get("copilot_plan"))
    return row, plan and plan.replace("_", " ")


def read_copilot(cred):
    # access_token is for inference; the GitHub OAuth token is the refresh_token.
    token = credential_file(cred).get("refresh_token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
        return None, None, None
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "copilot/1.0.114",
               "Accept": "application/json"}
    row, plan = parse_copilot_user(fetch(cred, COPILOT_USER_URL, headers))
    return (*slot_windows([row] if row else []), plan)


def parse_meta_key(payload):
    """([(used, reset, length)], plan). The response also holds an API key: read nothing else."""
    payload = as_dict(payload)
    usage = as_dict(payload.get("subs_usage"))
    week, short = as_dict(usage.get("weekly")), as_dict(usage.get("window"))
    minutes = num(short.get("window_duration_mins"))
    rows = []
    for data, length in ((week, WEEK_SECONDS),
                         (short, minutes * 60 if minutes and minutes > 0 else FIVE_HOUR_SECONDS)):
        used = num(data.get("used_percent"))
        if used is not None:
            rows.append((min(100.0, max(0.0, used)), utc_epoch(data.get("resets_at")), length))
    return rows, text(payload.get("subs_tier_name")) or text(usage.get("tier"))


def read_meta(cred):
    token = text(credential_file(cred).get("dca_token"))
    if not token or not re.fullmatch(r"dca:\S+", token):
        return None, None, None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json",
               "Content-Type": "application/json", "x-api-version": "1.0.0"}
    rows, plan = parse_meta_key(fetch(cred, META_QUOTA_URL, headers, {}))
    return (*slot_windows(rows), plan)


def parse_google_ultra(payload):
    """(used, reset, length) of the monthly quota, or None."""
    payload = as_dict(payload)
    left = payload.get("remainingPercentage", payload.get("remaining_percentage"))
    reset = utc_epoch(payload.get("resetTime") or payload.get("reset_time"))
    # Proto3 can omit a zero; only a valid reset confirms that the quota is used up.
    left = (0.0 if reset is not None else None) if left is None else percent(left)
    return None if left is None else (100 - left, reset, month_before(reset))


def read_google_ultra(cred):
    config = as_dict(get("/v8/management/config"))
    for key in ("oauth", "providers", "google-ultra"):
        config = as_dict(config.get(key))
    version = str(config.get("client-version") or "").strip()
    if not version:
        return None, None, None
    headers = {**BEARER, "User-Agent": version, "x-goog-api-client": version}
    row = parse_google_ultra(fetch(cred, GOOGLE_ULTRA_QUOTA_URL, headers))
    return (*slot_windows([row] if row else []), None)


QUOTA_READERS = {"xai": read_xai, "kimi": read_kimi, "devin": read_devin, "copilot": read_copilot,
                 "meta": read_meta, "google-ultra": read_google_ultra}
# Plans that take a request of their own: looked up every PLAN_REFRESH_SECONDS.
PLAN_READERS = {"xai": xai_plan, "kimi": kimi_plan}


def fetch(cred, url, headers, body=None):
    """The decoded 2xx answer to a request made as `cred`, else None."""
    status, payload = api_call(cred["auth_index"], url, body, headers,
                               method="GET" if body is None else "POST")
    return payload if isinstance(status, int) and 200 <= status < 300 else None


def credential_file(cred):
    """The credential's own JSON, for the providers whose quota request needs it."""
    name = text(cred.get("name"))
    if not name or cred.get("runtime_only"):
        return {}
    return as_dict(get("/v8/management/credentials/download?name=" + urllib.parse.quote(name)))


def provider_key(cred):
    """The dashboard's provider id (src/utils/quota/validators.ts)."""
    key = str(cred.get("provider") or "").strip().lower().replace("_", "-")
    return {"x-ai": "xai", "grok": "xai", "kimi-ai": "kimi"}.get(key, key)


def read_polled(provider, cred, samples, now):
    """(long, short, plan) for one account; a failed read is an empty one."""
    try:
        long, short, plan = QUOTA_READERS[provider](cred)
    except Exception as error:
        # The type only: a message could quote a response or a token.
        print(f"{provider} {cred['auth_index']}: quota read failed ({type(error).__name__})")
        return None, None, None
    if (long or short) and not plan and provider in PLAN_READERS:
        plan = recent_plan_from_samples(samples, cred["auth_index"], now)
        try:
            plan = plan or PLAN_READERS[provider](cred)
        except Exception:
            plan = None
    return long, short, plan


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
        provider, idx = provider_key(f), f.get("auth_index")
        if provider not in ("claude", "codex", "antigravity", *QUOTA_READERS) or not idx:
            continue
        if provider == "copilot" and f.get("quota_plugin_id"):
            continue  # a plugin reports this account's quota, and the page shows it there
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
        elif provider in QUOTA_READERS:
            weekly, five, seen, src = None, None, None, "usage"
            if on and not f.get("requires_sign_in", False):
                weekly, five, plan = read_polled(provider, f, data["samples"], now)
                if weekly or five:
                    seen = now
                if plan:
                    rec["plan"] = plan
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
