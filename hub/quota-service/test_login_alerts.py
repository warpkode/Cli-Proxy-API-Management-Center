"""Unit tests for login_alerts.evaluate (no network, no Discord)."""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import login_alerts as la  # noqa: E402

NOW = 1_800_000_000
DAY = 86400
FILE = "claude-abc-a@example.com.json"


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def cred(**extra):
    base = {"id": FILE, "provider": "claude", "email": "a@example.com", "status": "active",
            "status_message": "", "requires_sign_in": False,
            "renewal_state": "renewal_verified", "recovery_stage": "renewal_verified",
            "access_token_expires_at": iso(NOW + 4 * 3600), "disabled": False}
    return {**base, **extra}


EXPIRED = dict(status="error", unavailable=True, requires_sign_in=True,
               status_message="unauthorized (refresh token invalid)",
               renewal_state="expired_sign_in_required", recovery_stage="sign_in_required")


def seat(ends=None, state="ok", began=None):
    login = {"state": state, "ends_around": iso(ends) if ends else None}
    if began:
        login["logged_in_at"] = iso(began)
    return {FILE: {"auth_id": FILE, "login": login}}


def run(steps):
    """Feed (creds, seats, now) steps through evaluate; return lines per step."""
    state, out = {}, []
    for creds, seats, now in steps:
        state, lines = la.evaluate(state, creds, seats, now)
        out.append(lines)
    return state, out


class AccountAlerts(unittest.TestCase):
    def test_healthy_accounts_send_nothing(self):
        _, out = run([([cred()], seat(NOW + 20 * DAY), NOW)])
        self.assertEqual(out, [[]])

    def test_expired_refresh_token_sequence(self):
        # The 2026-11-26 sequence: "invalid grant (retrying)" for hours, then sign-in required.
        failing = cred(status_message="invalid grant (retrying)")
        steps = [([failing], {}, NOW + i * 300) for i in range(4)]
        steps += [([cred(**EXPIRED)], {}, NOW + 4 * 3600)]
        steps += [([cred(**EXPIRED)], {}, NOW + 4 * 3600 + 300)]
        steps += [([cred(**EXPIRED)], {}, NOW + 4 * 3600 + la.REMIND_SECONDS)]
        steps += [([cred()], {}, NOW + 2 * DAY)]
        _, out = run(steps)
        self.assertEqual([len(x) for x in out], [0, 0, 1, 0, 1, 0, 1, 1])
        self.assertIn("renewal is failing", out[2][0])
        self.assertIn("needs a new sign-in", out[4][0])
        self.assertIn("Still waiting", out[6][0])
        self.assertIn("works again", out[7][0])

    def test_short_blip_does_not_alert(self):
        blip = cred(status_message="refresh failed: dial tcp timeout")
        _, out = run([([blip], {}, NOW), ([blip], {}, NOW + 300), ([cred()], {}, NOW + 600)])
        self.assertEqual(out, [[], [], []])

    def test_seat_pacer_failing_state_counts(self):
        steps = [([cred()], seat(NOW + 20 * DAY, "failing"), NOW + i * 300) for i in range(3)]
        _, out = run(steps)
        self.assertIn("seat-pacer: failing", out[2][0])

    def test_ageing_login_is_healthy_and_gets_the_end_warning(self):
        # 2026-12-04: seat-pacer marked a login "ageing" ~3 days before ends_around while
        # renewals still succeeded; that must not read as a failing renewal.
        steps = [([cred()], seat(NOW + 2 * DAY, "ageing"), NOW + i * 300) for i in range(4)]
        state, out = run(steps)
        self.assertEqual([len(x) for x in out], [1, 0, 0, 0])
        self.assertIn("runs out around", out[0][0])
        self.assertEqual(state["accounts"][FILE]["state"], la.OK)

    def test_seat_pacer_expired_and_stalled_states(self):
        _, out = run([([cred()], seat(NOW + 20 * DAY, "expired"), NOW)])
        self.assertIn("needs a new sign-in", out[0][0])
        steps = [([cred()], seat(NOW + 20 * DAY, "stalled"), NOW + i * 300) for i in range(3)]
        _, out = run(steps)
        self.assertIn("seat-pacer: stalled", out[2][0])

    def test_login_end_warns_at_three_days_then_one_day_once_each(self):
        ends = NOW + 5 * DAY
        times = [NOW, NOW + 2 * DAY + 60, NOW + 2 * DAY + 600, NOW + 4 * DAY + 60, NOW + 4 * DAY + 600]
        _, out = run([([cred()], seat(ends), t) for t in times])
        self.assertEqual([len(x) for x in out], [0, 1, 0, 1, 0])
        self.assertIn("runs out around", out[1][0])
        self.assertIn("hours", out[3][0])

    def test_end_is_capped_at_29_days_after_sign_in(self):
        # 2026-12-06: refused at sign-in + 29 days, while ends_around said + 30 days.
        began = NOW - 28 * DAY
        _, out = run([([cred()], seat(began + 30 * DAY, began=began), NOW)])
        self.assertEqual(len(out[0]), 1)
        self.assertIn(la.when(began + 29 * DAY), out[0][0])
        self.assertEqual(la.login_end(seat(None, began=began)[FILE]), began + 29 * DAY)
        self.assertEqual(la.login_end(seat(NOW + DAY)[FILE]), NOW + DAY)

    def test_sign_in_alert_says_how_long_it_still_serves(self):
        _, out = run([([cred(**EXPIRED)], {}, NOW)])
        self.assertIn("keeps serving until", out[0][0])
        gone = dict(EXPIRED, access_token_expires_at=iso(NOW - 60))
        _, out = run([([cred(**gone)], {}, NOW)])
        self.assertIn("it is not serving", out[0][0])

    def test_new_sign_in_resets_the_end_warnings(self):
        ends = NOW + 2 * DAY
        state, out = run([([cred()], seat(ends), NOW)])
        self.assertEqual(len(out[0]), 1)
        state, lines = la.evaluate(state, [cred()], seat(NOW + 30 * DAY), NOW + 300)
        self.assertEqual(lines, [])
        self.assertEqual(state["accounts"][FILE]["ends_warned"], [])

    def test_quota_blocked_and_unknown_entries_are_ignored(self):
        busy = cred(recovery_stage="quota_blocked", quota_blocked=True)
        plugin = {"id": "plugins/x/history.json", "provider": "unknown", "requires_sign_in": True}
        off = cred(id="other.json", disabled=True, **{k: v for k, v in EXPIRED.items()})
        state, out = run([([busy, plugin, off], {}, NOW)])
        self.assertEqual(out, [[]])
        self.assertEqual(list(state["accounts"]), [FILE])

    def test_removed_account_is_dropped_from_state(self):
        state, _ = run([([cred()], {}, NOW)])
        state, _ = la.evaluate(state, [], {}, NOW + 300)
        self.assertEqual(state["accounts"], {})


class HubAlerts(unittest.TestCase):
    def test_hub_down_alerts_after_three_failures_then_recovers(self):
        state, out = {}, []
        for i in range(4):
            state, lines = la.evaluate(state, [], {}, NOW + i * 300, hub_error="refused")
            out.append(lines)
        state, lines = la.evaluate(state, [cred()], {}, NOW + 1500)
        out.append(lines)
        self.assertEqual([len(x) for x in out], [0, 0, 1, 0, 1])
        self.assertIn("isn't answering", out[2][0])
        self.assertIn("answers again", out[4][0])

    def test_hub_outage_keeps_account_state(self):
        state, _ = run([([cred(**EXPIRED)], {}, NOW)])
        state, _ = la.evaluate(state, [], {}, NOW + 300, hub_error="refused")
        self.assertEqual(state["accounts"][FILE]["alerted"], la.SIGNIN)


class Compose(unittest.TestCase):
    def test_fix_hint_only_for_account_problems(self):
        self.assertIn(la.DEFAULT_HINT, la.compose(["🔴 a needs a new sign-in"]))
        self.assertIn("custom", la.compose(["⏳ a: login runs out"], "custom"))
        self.assertNotIn(la.DEFAULT_HINT, la.compose(["🔴 The hub on host isn't answering"]))
        self.assertNotIn(la.DEFAULT_HINT, la.compose(["✅ a works again."]))


if __name__ == "__main__":
    unittest.main()
