/**
 * Which OAuth logins need a new sign-in, now or soon. React-free.
 *
 * A Claude login can be renewed for a fixed time after sign-in, however often it
 * refreshes: on 2026-12-06 Anthropic refused a refresh exactly 29 days after the
 * sign-in. claude-seat-pacer's `ends_around` assumes 30 days, so the end is capped at
 * sign-in + LOGIN_LIFETIME_MS. Once a renewal is refused, the backend flags the
 * credential `requires_sign_in` while its current access token keeps serving.
 */

import { needsRecoverySignIn } from '@/features/authFiles/recoveryValue';
import type { SeatPacerLogin } from '@/services/api/seatPacer';
import type { AuthFileItem } from '@/types';

const DAY_MS = 24 * 60 * 60 * 1000;

export const LOGIN_LIFETIME_MS = 29 * DAY_MS;
/** Offer a renewal this long before the login ends. */
export const LOGIN_RENEW_LEAD_MS = 3 * DAY_MS;

/**
 * - `expired`: renewal refused; serves until `servesUntilMs` (if still ahead), then nothing.
 * - `failing`: the plugin reports renewals failing or overdue; it may still recover.
 * - `ending`: renews today but stops within LOGIN_RENEW_LEAD_MS, at `endsAtMs`.
 */
export type LoginAttentionReason = 'expired' | 'failing' | 'ending';

export interface LoginAttention {
  reason: LoginAttentionReason;
  endsAtMs: number | null;
  /** When the current access token stops serving, if known and still ahead. */
  servesUntilMs: number | null;
}

/** When renewals stop: the plugin's estimate, capped at sign-in + LOGIN_LIFETIME_MS. */
export function loginEndsAtMs(login: SeatPacerLogin | null | undefined): number | null {
  if (!login) return null;
  const capped = login.loggedInAtMs !== null ? login.loggedInAtMs + LOGIN_LIFETIME_MS : null;
  if (capped === null) return login.endsAroundMs;
  return login.endsAroundMs === null ? capped : Math.min(capped, login.endsAroundMs);
}

const ahead = (value: number | null | undefined, nowMs: number): number | null =>
  typeof value === 'number' && Number.isFinite(value) && value > nowMs ? value : null;

export function resolveLoginAttention(
  file: AuthFileItem,
  login: SeatPacerLogin | null | undefined,
  nowMs: number
): LoginAttention | null {
  if (file.disabled === true) return null;
  const endsAtMs = loginEndsAtMs(login);
  const servesUntilMs = ahead(login?.accessExpiresAtMs, nowMs);
  const state = login?.state;
  if (needsRecoverySignIn(file.recovery) || state === 'expired') {
    return { reason: 'expired', endsAtMs, servesUntilMs };
  }
  if (state === 'failing' || state === 'stalled') {
    return { reason: 'failing', endsAtMs, servesUntilMs };
  }
  if (endsAtMs !== null && endsAtMs > nowMs && endsAtMs - nowMs <= LOGIN_RENEW_LEAD_MS) {
    return { reason: 'ending', endsAtMs, servesUntilMs };
  }
  if (state === 'ageing') {
    return { reason: 'ending', endsAtMs: ahead(endsAtMs, nowMs), servesUntilMs };
  }
  return null;
}
