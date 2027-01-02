"""Unit tests for the recorder: pure parts, and the provider readers on a fake hub (no network)."""
import contextlib
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import recorder  # noqa: E402

NOW = 1_800_000_000


def rec(idx, seen=None, w=None, f=None, src="headers", **extra):
    return {"id": idx, "p": "codex", "on": True, "w": w, "f": f, "seen": seen, "src": src, **extra}


class CarryTests(unittest.TestCase):
    def test_carries_last_reading_after_restart(self):
        week = {"used": 48.0, "reset": NOW + 86400}
        five = {"used": 30.0, "reset": NOW - 60}          # reset since: must not be carried
        samples = [{"t": NOW - 600, "a": [rec("a", NOW - 900, week, five, plan="pro")]},
                   {"t": NOW - 300, "a": [rec("a")]}]     # first sample after the restart
        out = recorder.carry_forward([rec("a")], samples, NOW)[0]
        self.assertEqual((out["src"], out["seen"], out["w"], out["f"], out["plan"]),
                         ("carry", NOW - 900, week, None, "pro"))

    def test_leaves_fresh_and_stale_readings_alone(self):
        week = {"used": 10.0, "reset": NOW + 86400}
        samples = [{"t": NOW - 7 * 3600, "a": [rec("a", NOW - 7 * 3600, week)]}]
        self.assertIsNone(recorder.carry_forward([rec("a")], samples, NOW)[0]["w"])
        fresh = rec("a", NOW - 10, {"used": 1.0, "reset": None})
        self.assertEqual(recorder.carry_forward([fresh], samples, NOW)[0]["src"], "headers")
        self.assertEqual(recorder.carry_forward([rec("b")], samples, NOW)[0]["src"], "headers")

    def test_carries_the_fable_window_only_when_it_is_still_open(self):
        week = {"used": 48.0, "reset": NOW + 86400}
        fable = {"used": 20.0, "reset": NOW + 86400}
        samples = [{"t": NOW - 600, "a": [rec("a", NOW - 900, week, wf=fable)]}]
        self.assertEqual(recorder.carry_forward([rec("a")], samples, NOW)[0]["wf"], fable)
        # Reset since, or never recorded: the key stays out rather than becoming null.
        stale = [{"t": NOW - 600, "a": [rec("a", NOW - 900, week, wf={"used": 9.0, "reset": NOW - 1})]}]
        self.assertNotIn("wf", recorder.carry_forward([rec("a")], stale, NOW)[0])
        plain = [{"t": NOW - 600, "a": [rec("a", NOW - 900, week)]}]
        self.assertNotIn("wf", recorder.carry_forward([rec("a")], plain, NOW)[0])

    def test_carries_antigravity_third_party_windows_when_open(self):
        week = {"used": 6.0, "reset": NOW + 86400}
        tp_week = {"used": 0.0, "reset": None}
        tp_five = {"used": 12.5, "reset": NOW - 10}
        samples = [{"t": NOW - 600, "a": [
            {"id": "ag1", "p": "antigravity", "on": True, "w": week, "f": None,
             "w3p": tp_week, "f3p": tp_five, "seen": NOW - 900, "src": "usage", "plan": "ultra"}
        ]}]
        out = recorder.carry_forward(
            [{"id": "ag1", "p": "antigravity", "on": True, "w": None, "f": None, "seen": None, "src": "usage"}],
            samples,
            NOW,
        )[0]
        self.assertEqual((out["src"], out["w"], out["w3p"], out["plan"]), ("carry", week, tp_week, "ultra"))
        self.assertNotIn("f3p", out)


class AntigravityParsingTests(unittest.TestCase):
    def test_extracts_project_id_from_direct_metadata_and_attributes(self):
        self.assertEqual(recorder.antigravity_project_id({"project_id": " aicode-consumers "}), "aicode-consumers")
        self.assertEqual(recorder.antigravity_project_id({"metadata": {"projectId": "proj-meta"}}), "proj-meta")
        self.assertEqual(
            recorder.antigravity_project_id({"attributes": {"gemini_virtual_project": "proj-virt"}}),
            "proj-virt",
        )
        self.assertIsNone(recorder.antigravity_project_id({}))

    def test_parses_gemini_and_third_party_quota_groups(self):
        payload = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {
                            "bucketId": "gemini-weekly",
                            "displayName": "Weekly Limit Remaining",
                            "window": "weekly",
                            "resetTime": "2026-12-08T14:05:28Z",
                            "remainingFraction": 0.9396836,
                        },
                        {
                            "bucketId": "gemini-5h",
                            "displayName": "Five Hour Limit Remaining",
                            "window": "5h",
                            "resetTime": "2026-12-02T23:54:36Z",
                            "remainingFraction": 0.8505681,
                        },
                    ],
                },
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {
                            "bucketId": "3p-weekly",
                            "displayName": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remainingFraction": 1,
                        },
                        {
                            "bucketId": "3p-5h",
                            "displayName": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remainingFraction": 0.75,
                        },
                    ],
                },
            ]
        }
        parsed = recorder.parse_antigravity_summary(payload)
        self.assertEqual(parsed["gemini_w"], {"used": 6.03, "reset": recorder.epoch("2026-12-08T14:05:28Z")})
        self.assertEqual(parsed["gemini_f"], {"used": 14.94, "reset": recorder.epoch("2026-12-02T23:54:36Z")})
        self.assertEqual(parsed["tp_w"], {"used": 0.0, "reset": None})
        self.assertEqual(parsed["tp_f"], {"used": 25.0, "reset": None})

    def test_merges_partial_host_summaries(self):
        first = recorder.parse_antigravity_summary({
            "groups": [{
                "displayName": "Claude and GPT models",
                "buckets": [{"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 0.9}],
            }]
        })
        second = recorder.parse_antigravity_summary({
            "groups": [{
                "displayName": "Gemini Models",
                "buckets": [{"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.8}],
            }]
        })
        merged = recorder.merge_antigravity_summaries(first, second)
        self.assertEqual(merged["gemini_w"], {"used": 20.0, "reset": None})
        self.assertEqual(merged["tp_w"], {"used": 10.0, "reset": None})

    def test_parses_plan_and_reuses_recent_cached_plan(self):
        self.assertEqual(
            recorder.parse_antigravity_plan({
                "currentTier": {"id": "free-tier", "name": "Antigravity"},
                "paidTier": {"id": "g1-ultra-tier", "name": "Google AI Ultra"},
            }),
            "ultra",
        )
        self.assertEqual(
            recorder.parse_antigravity_plan({"currentTier": {"id": "g1-pro-tier"}}),
            "pro",
        )
        self.assertIsNone(recorder.parse_antigravity_plan({}))
        samples = [
            {"t": NOW - 7 * 3600, "a": [{"id": "ag1", "plan": "pro"}]},
            {"t": NOW - 300, "a": [{"id": "ag1", "plan": "ultra"}]},
        ]
        self.assertEqual(recorder.recent_plan_from_samples(samples, "ag1", NOW), "ultra")
        self.assertIsNone(recorder.recent_plan_from_samples(samples[:1], "ag1", NOW))


def headers(weekly=None, five=None, fable=None, reset=NOW + 86400):
    sig = {}
    for name, used in (("7d", weekly), ("5h", five), ("7d_oi", fable)):
        if used is not None:
            sig[f"Anthropic-Ratelimit-Unified-{name}-Utilization"] = str(used)
            sig[f"Anthropic-Ratelimit-Unified-{name}-Reset"] = str(reset)
    return sig


def snapshot(observed, *windows):
    return {"observed_at": observed, "windows": [
        {"kind": kind, "utilization": used, "resets_at": NOW + 3600, **({"scope": scope} if scope else {})}
        for kind, used, scope in windows]}


class ClaudeReadingTests(unittest.TestCase):
    def test_headers_alone_give_weekly_five_hour_and_fable(self):
        weekly, five, fable, seen, src = recorder.claude_reading(
            headers(weekly=0.77, five=0.1, fable=0.55), NOW - 60, None)
        self.assertEqual(weekly, {"used": 77.0, "reset": NOW + 86400})
        self.assertEqual(five, {"used": 10.0, "reset": NOW + 86400})
        self.assertEqual(fable, {"used": 55.0, "reset": NOW + 86400})
        self.assertEqual((seen, src), (NOW - 60, "headers"))
        self.assertEqual(recorder.claude_reading({}, None, None), (None, None, None, None, "headers"))

    def test_a_fresher_snapshot_replaces_the_windows_it_reports(self):
        snap = snapshot(NOW - 30, ("seven_day", 0.78, None), ("weekly_scoped", 0.2, "Opus"),
                        ("weekly_scoped", 0.56, "Fable"))
        weekly, five, fable, seen, src = recorder.claude_reading(
            headers(weekly=0.77, five=0.1, fable=0.55), NOW - 60, snap)
        self.assertEqual(weekly, {"used": 78.0, "reset": NOW + 3600})
        self.assertEqual(five["used"], 10.0)             # not in the snapshot: headers stay
        self.assertEqual(fable, {"used": 56.0, "reset": NOW + 3600})  # Fable, not the Opus scope
        self.assertEqual((seen, src), (NOW - 30, "usage"))

    def test_fable_falls_back_to_whichever_source_has_it(self):
        fable_only = snapshot(NOW - 600, ("weekly_scoped", 0.3, "fable 5"))
        # Headers are newer and win, but carry no Fable window: the snapshot's is kept.
        weekly, _, fable, seen, src = recorder.claude_reading(headers(weekly=0.5), NOW - 60, fable_only)
        self.assertEqual((weekly["used"], fable["used"], seen, src), (50.0, 30.0, NOW - 60, "headers"))
        # The snapshot is newer but has no Fable window: the header's is kept.
        no_fable = snapshot(NOW - 30, ("seven_day", 0.6, None))
        weekly, _, fable, seen, src = recorder.claude_reading(
            headers(weekly=0.5, fable=0.04), NOW - 60, no_fable)
        self.assertEqual((weekly["used"], fable["used"], seen, src), (60.0, 4.0, NOW - 30, "usage"))
        # A snapshot without a timestamp never outranks dated headers.
        undated = snapshot(None, ("seven_day", 0.9, None))
        self.assertEqual(recorder.claude_reading(headers(weekly=0.5), NOW - 60, undated)[0]["used"], 50.0)


WEEK, DAY, FIVE_HOURS = 7 * 86400, 86400, 5 * 3600
# Shaped like the live answers; figures and names invented.
XAI_CREDITS = {"config": {
    "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2026-12-29T00:52:23.275+00:00",
                      "end": "2027-01-05T00:52:23.275+00:00"},
    "creditUsagePercent": 48.0,
    "productUsage": [{"product": "GrokBot", "usagePercent": 48.0}]}}
XAI_MONTHLY = {"config": {"monthlyLimit": {"val": 2000}, "used": {"val": 500},
                          "billingPeriodStart": "2027-01-01T00:00:00+00:00",
                          "billingPeriodEnd": "2027-02-01T00:00:00+00:00"}}


class WindowTests(unittest.TestCase):
    def test_only_an_unusual_length_is_recorded(self):
        long, short = recorder.slot_windows([(10, NOW, WEEK), (20, NOW, FIVE_HOURS)])
        self.assertEqual((long, short), ({"used": 10, "reset": NOW}, {"used": 20, "reset": NOW}))
        long, short = recorder.slot_windows([(30, NOW, 31 * DAY), (5, None, DAY)])
        self.assertEqual(long, {"used": 30, "reset": NOW, "len": 31 * DAY})
        self.assertEqual(short, {"used": 5, "reset": None, "len": DAY})

    def test_the_week_is_the_long_window_even_beside_a_month(self):
        long, short = recorder.slot_windows([(1, NOW, 30 * DAY), (2, NOW, WEEK), (3, NOW, FIVE_HOURS)])
        self.assertEqual((long["used"], short["used"]), (2, 3))
        self.assertEqual(recorder.slot_windows([(None, NOW, WEEK), (4, NOW, None)]), (None, None))

    def test_month_length_follows_the_calendar(self):
        at = recorder.utc_epoch
        self.assertEqual(recorder.month_before(at("2027-03-01")), 28 * DAY)
        self.assertEqual(recorder.month_before(at("2027-01-01T00:00:00Z")), 31 * DAY)
        self.assertEqual(recorder.month_before(at("2027-03-31")), 31 * DAY)
        self.assertEqual(recorder.month_before(None), 30 * DAY)

    def test_dates_without_a_zone_are_utc_and_junk_is_unknown(self):
        self.assertEqual(recorder.utc_epoch("2027-02-01"), 1801440000)
        self.assertEqual(recorder.utc_epoch("1801440000"), 1801440000)
        for junk in (None, "", "soon", 0):
            self.assertIsNone(recorder.utc_epoch(junk))


class ProviderParsingTests(unittest.TestCase):
    def test_xai_weekly_credits_and_monthly_budget(self):
        end = recorder.epoch("2027-01-05T00:52:23.275+00:00")
        self.assertEqual(recorder.parse_xai_billing(XAI_CREDITS), (48.0, end, WEEK))
        self.assertEqual(recorder.parse_xai_billing(XAI_MONTHLY),
                         (25.0, recorder.epoch("2027-02-01T00:00:00+00:00"), 31 * DAY))
        # No usage figure, or no budget at all, is unknown rather than 0%.
        period = {"config": {"currentPeriod": XAI_CREDITS["config"]["currentPeriod"]}}
        self.assertIsNone(recorder.parse_xai_billing(period))
        self.assertIsNone(recorder.parse_xai_billing(
            {"config": {"monthlyLimit": {"val": 0}, "used": {"val": 0}}}))
        self.assertIsNone(recorder.parse_xai_billing(None))

    def test_kimi_weekly_rolling_and_monthly_limits(self):
        rows = recorder.parse_kimi_usage({
            "usage": {"limit": "100", "used": "40", "resetTime": "2027-01-05T00:00:00Z"},
            "limits": [{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                        "detail": {"limit": "100", "remaining": "90", "resetTime": "2027-01-02T05:00:00Z"}}]})
        self.assertEqual([(round(used), length) for used, _, length in rows],
                         [(40, WEEK), (10, FIVE_HOURS)])
        rows = recorder.parse_kimi_usage(
            {"usages": {"limit_month_total": {"used_ratio": "0.25", "reset_time": "2027-02-01T00:00:00Z"}}})
        self.assertEqual(rows, [(25.0, recorder.epoch("2027-02-01T00:00:00Z"), 31 * DAY)])
        self.assertEqual(recorder.parse_kimi_usage({"usage": {"limit": 0, "used": 0}}), [])

    def test_kimi_domain_follows_the_backend_order(self):
        com, ai = {"provider": "kimi"}, {"provider": "kimi-ai"}
        self.assertEqual(recorder.kimi_domain({}, com), "com")
        self.assertEqual(recorder.kimi_domain({}, ai), "ai")
        self.assertEqual(recorder.kimi_domain({"base_url": "https://api.kimi.ai/coding"}, com), "ai")
        self.assertEqual(recorder.kimi_domain({"domain": "kimi.com", "type": "kimi-ai"}, ai), "com")
        # A lookalike host never gets the token.
        self.assertEqual(recorder.kimi_domain({"base_url": "https://kimi.ai.evil.example"}, com), "com")

    def test_devin_daily_and_weekly(self):
        rows, plan = recorder.parse_devin_status({"userStatus": {"planStatus": {
            "planInfo": {"planName": "Pro"}, "dailyQuotaRemainingPercent": 70,
            "dailyQuotaResetAtUnix": str(NOW), "weeklyQuotaRemainingPercent": 95,
            "weeklyQuotaResetAtUnix": str(NOW + DAY)}}})
        long, short = recorder.slot_windows(rows)
        self.assertEqual(long, {"used": 5, "reset": NOW + DAY})
        self.assertEqual((short, plan), ({"used": 30, "reset": NOW, "len": DAY}, "Pro"))
        self.assertEqual(recorder.parse_devin_status({}), ([], None))

    def test_copilot_premium_requests(self):
        row, plan = recorder.parse_copilot_user({
            "copilot_plan": "individual_pro", "quota_reset_date": "2027-02-01",
            "quota_snapshots": {"premium_interactions": {"percent_remaining": 80.5, "unlimited": False}}})
        self.assertEqual((row, plan), ((19.5, 1801440000, 31 * DAY), "individual pro"))
        unlimited = {"quota_snapshots": {"premium_interactions": {"percent_remaining": 100, "unlimited": True}}}
        self.assertIsNone(recorder.parse_copilot_user(unlimited)[0])

    def test_meta_window_and_week(self):
        rows, plan = recorder.parse_meta_key({"api_key": "secret", "subs_tier_name": "Plus", "subs_usage": {
            "window": {"used_percent": 12, "resets_at": NOW, "window_duration_mins": 180},
            "weekly": {"used_percent": "34", "resets_at": NOW + DAY}}})
        self.assertEqual(rows, [(34.0, NOW + DAY, WEEK), (12.0, NOW, 10800)])
        self.assertEqual(plan, "Plus")
        self.assertEqual(recorder.parse_meta_key({"is_subs_active": True}), ([], None))

    def test_google_ultra_monthly(self):
        reset = recorder.utc_epoch("2027-02-01T00:00:00Z")
        self.assertEqual(recorder.parse_google_ultra(
            {"remainingPercentage": 60, "resetTime": "2027-02-01T00:00:00Z"}), (40, reset, 31 * DAY))
        # An omitted figure means used up only when the reset confirms it.
        self.assertEqual(recorder.parse_google_ultra({"resetTime": "2027-02-01T00:00:00Z"})[0], 100)
        self.assertIsNone(recorder.parse_google_ultra({}))
        self.assertIsNone(recorder.parse_google_ultra({"remainingPercentage": 140}))


class ReaderTests(unittest.TestCase):
    """read_polled against a fake hub: `files` are downloads, `answers` map a URL to (status, body)."""

    def setUp(self):
        self.calls, self.files, self.answers, self.config = [], {}, {}, {}
        self.saved = recorder.get, recorder.post
        recorder.get, recorder.post = self.fake_get, self.fake_post

    def tearDown(self):
        recorder.get, recorder.post = self.saved

    def fake_get(self, path):
        return self.config if path.endswith("/config") else self.files[path.split("name=")[1]]

    def fake_post(self, path, payload, timeout=20):
        self.calls.append(payload)
        answer = self.answers.get(payload["url"], (404, {"error": "no"}))
        if isinstance(answer, Exception):
            raise answer
        return {"status_code": answer[0], "body": json.dumps(answer[1])}

    def read(self, provider, samples=(), **cred):
        cred = {"provider": provider, "auth_index": "a1", "name": "acct.json", **cred}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reading = recorder.read_polled(provider, cred, list(samples), NOW)
        self.printed = out.getvalue()
        return reading

    def test_xai_reads_credits_then_the_plan_once_per_refresh(self):
        self.answers = {recorder.XAI_BILLING_URL + "?format=credits": (200, XAI_CREDITS),
                        recorder.XAI_SETTINGS_URL: (200, {"subscription_tier_display": "SuperGrok"})}
        long, short, plan = self.read("xai")
        self.assertEqual((long["used"], "len" in long, short, plan), (48.0, False, None, "SuperGrok"))
        self.assertTrue(all(call["method"] == "GET" and "data" not in call for call in self.calls))
        self.calls.clear()
        recent = [{"t": NOW - 300, "a": [{"id": "a1", "plan": "SuperGrok"}]}]
        self.assertEqual(self.read("xai", recent)[2], "SuperGrok")
        self.assertEqual(len(self.calls), 1)

    def test_xai_monthly_budget_never_replaces_an_unknown_week(self):
        credits = recorder.XAI_BILLING_URL + "?format=credits"
        self.answers = {recorder.XAI_BILLING_URL: (200, XAI_MONTHLY)}
        self.assertEqual(self.read("xai")[0]["len"], 31 * DAY)     # no credits endpoint: monthly plan
        period = {"config": {"currentPeriod": XAI_CREDITS["config"]["currentPeriod"]}}
        self.answers[credits] = (200, period)
        self.assertEqual(self.read("xai"), (None, None, None))

    def test_copilot_and_meta_use_the_token_in_the_credential_file(self):
        self.files["acct.json"] = {"refresh_token": "gho_abc", "access_token": "nope", "dca_token": "dca:xyz"}
        self.answers = {
            recorder.COPILOT_USER_URL: (200, {"quota_snapshots": {"premium_interactions": {"percent_remaining": 50}}}),
            recorder.META_QUOTA_URL: (200, {"subs_usage": {"weekly": {"used_percent": 9}}})}
        self.assertEqual(self.read("copilot")[0]["used"], 50)
        self.assertEqual(self.read("meta")[0]["used"], 9)
        self.assertEqual([call["header"]["Authorization"] for call in self.calls],
                         ["Bearer gho_abc", "Bearer dca:xyz"])
        self.files["acct.json"] = {"refresh_token": "bad\r\nheader", "dca_token": "sk-llm-key"}
        self.calls.clear()
        self.assertEqual((self.read("copilot")[0], self.read("meta")[0], self.calls), (None, None, []))

    def test_devin_kimi_and_google_ultra(self):
        self.files["acct.json"] = {"type": "kimi-ai"}
        self.config = {"oauth": {"providers": {"google-ultra": {"client-version": "v1"}}}}
        self.answers = {
            recorder.DEVIN_STATUS_URL: (200, {"userStatus": {"planStatus": {"weeklyQuotaRemainingPercent": 20}}}),
            recorder.KIMI_BASE_URLS["ai"] + "/usages": (200, {"usage": {"limit": 10, "used": 1}}),
            recorder.KIMI_BASE_URLS["ai"] + "/me": (200, {"user_level_name": "Allegro"}),
            recorder.GOOGLE_ULTRA_QUOTA_URL: (200, {"remainingPercentage": 75})}
        self.assertEqual(self.read("devin")[0]["used"], 80)
        self.assertEqual(self.read("kimi")[::2], ({"used": 10.0, "reset": None}, "Allegro"))
        self.assertEqual(self.read("google-ultra")[0], {"used": 25, "reset": None, "len": 30 * DAY})
        self.config = {}
        self.assertEqual(self.read("google-ultra"), (None, None, None))

    def test_a_failed_read_is_empty_and_leaks_nothing(self):
        for failure in ((401, {"error": "token abc rejected"}), RuntimeError("Bearer abc")):
            self.answers = {recorder.XAI_BILLING_URL + "?format=credits": failure}
            self.assertEqual(self.read("xai"), (None, None, None))
            self.assertNotIn("abc", self.printed)

    def test_provider_names_match_the_dashboard(self):
        names = ("xai", "x_ai", "grok", "kimi-ai", "google_ultra", "Codex")
        self.assertEqual([recorder.provider_key({"provider": name}) for name in names],
                         ["xai", "xai", "xai", "kimi", "google-ultra", "codex"])


if __name__ == "__main__":
    unittest.main()
