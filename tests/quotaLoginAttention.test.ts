/**
 * Quota page sign-in renewal: which logins need attention, the seat-pacer login fields
 * behind it, and the static markup of the attention card and pool rows. The renewal itself
 * runs in the Auth Files page's CredentialRecoveryDialog (covered by its own suites);
 * browser interaction (opening the consent page, polling) is not exercised here.
 */

import { afterAll, beforeAll, describe, expect, test } from 'bun:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import i18n from '@/i18n';
import { normalizeAuthFilesResponse } from '@/services/api/authFiles';
import { normalizeSeatPacerStatus } from '@/services/api/seatPacer';
import type { AuthFileItem } from '@/types';
import { LoginAttention } from '@/features/quota/components/LoginAttention';
import { PoolAccountRows } from '@/features/quota/components/PoolAccountRows';
import { classifyQuotaFiles } from '@/features/quota/logic';
import { buildPoolAccounts } from '@/features/quota/pool/accounts';
import {
  LOGIN_LIFETIME_MS,
  loginEndsAtMs,
  resolveLoginAttention,
} from '@/features/quota/pool/login';

const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const NOW = Date.UTC(2026, 11, 7, 12, 0, 0);
const iso = (ms: number) => new Date(ms).toISOString();

const previousLanguage = i18n.language;
beforeAll(async () => {
  await i18n.changeLanguage('en');
});
afterAll(async () => {
  await i18n.changeLanguage(previousLanguage);
});

const file = (extra: Partial<AuthFileItem> = {}): AuthFileItem => ({
  name: 'claude-a@example.com.json',
  type: 'claude',
  ...extra,
});

const login = (state: string, extra: Record<string, number | null> = {}) => ({
  state,
  loggedInAtMs: NOW - 10 * DAY,
  endsAroundMs: NOW + 20 * DAY,
  accessExpiresAtMs: NOW + HOUR,
  ...extra,
});

describe('resolveLoginAttention', () => {
  test('a refused renewal needs a sign-in and says how long the access token still serves', () => {
    const signedOut = file({ recovery: { requiresSignIn: true } });
    expect(
      resolveLoginAttention(signedOut, login('ok', { accessExpiresAtMs: NOW + 3 * HOUR }), NOW)
    ).toMatchObject({ reason: 'expired', servesUntilMs: NOW + 3 * HOUR });
    expect(
      resolveLoginAttention(signedOut, login('ok', { accessExpiresAtMs: NOW - 1 }), NOW)
        ?.servesUntilMs
    ).toBeNull();
    // next_action alone also asks for a sign-in, as on the Auth Files page.
    expect(
      resolveLoginAttention(file({ recovery: { action: 'sign_in' } }), null, NOW)?.reason
    ).toBe('expired');
  });

  test('seat-pacer states: expired → sign in, failing and stalled → failing, ok → nothing', () => {
    expect(resolveLoginAttention(file(), login('expired'), NOW)?.reason).toBe('expired');
    expect(resolveLoginAttention(file(), login('failing'), NOW)?.reason).toBe('failing');
    expect(resolveLoginAttention(file(), login('stalled'), NOW)?.reason).toBe('failing');
    expect(resolveLoginAttention(file(), login('ok'), NOW)).toBeNull();
  });

  test('renewal is offered within 3 days of the 29-day end, not on the plugin 30-day estimate', () => {
    // 2026-12-06: Anthropic refused the refresh exactly 29 days after sign-in.
    const signedIn = NOW - 26 * DAY - HOUR;
    const ending = login('ok', { loggedInAtMs: signedIn, endsAroundMs: signedIn + 30 * DAY });
    expect(loginEndsAtMs(ending)).toBe(signedIn + LOGIN_LIFETIME_MS);
    expect(resolveLoginAttention(file(), ending, NOW)).toEqual({
      reason: 'ending',
      endsAtMs: signedIn + 29 * DAY,
      servesUntilMs: NOW + HOUR,
    });
    const fresh = login('ok', { loggedInAtMs: NOW - DAY, endsAroundMs: NOW + 29 * DAY });
    expect(resolveLoginAttention(file(), fresh, NOW)).toBeNull();
  });

  test('ageing without dates still asks for a renewal; disabled credentials never do', () => {
    const ageing = login('ageing', { loggedInAtMs: null, endsAroundMs: null });
    expect(resolveLoginAttention(file(), ageing, NOW)?.reason).toBe('ending');
    expect(
      resolveLoginAttention(file({ disabled: true, recovery: { requiresSignIn: true } }), null, NOW)
    ).toBeNull();
  });
});

describe('seat-pacer login fields', () => {
  test('login is normalized per account', () => {
    const status = normalizeSeatPacerStatus({
      auths: [
        {
          auth_id: 'claude-a@example.com.json',
          login: {
            state: 'ageing',
            logged_in_at: iso(NOW - 27 * DAY),
            ends_around: iso(NOW + 3 * DAY),
            access_expires_at: iso(NOW + 2 * HOUR),
          },
          snapshot: { windows: [] },
        },
        { auth_id: 'claude-b@example.com.json', snapshot: { windows: [] } },
      ],
    });
    expect(status?.accounts[0].login).toEqual({
      state: 'ageing',
      loggedInAtMs: NOW - 27 * DAY,
      endsAroundMs: NOW + 3 * DAY,
      accessExpiresAtMs: NOW + 2 * HOUR,
    });
    expect(status?.accounts[1].login).toBeUndefined();
  });
});

describe('attention card and pool rows static render', () => {
  const accounts = buildPoolAccounts(
    {
      files: classifyQuotaFiles(
        normalizeAuthFilesResponse(
          {
            files: [
              {
                name: 'claude-gone@example.com.json',
                provider: 'claude',
                auth_index: 'g1',
                email: 'gone@example.com',
                status: 'error',
                unavailable: true,
                requires_sign_in: true,
                renewal_state: 'expired_sign_in_required',
              },
              {
                name: 'claude-soon@example.com.json',
                provider: 'claude',
                auth_index: 's1',
                email: 'soon@example.com',
                status: 'active',
              },
              {
                name: 'claude-fine@example.com.json',
                provider: 'claude',
                auth_index: 'f1',
                email: 'fine@example.com',
                status: 'active',
              },
            ],
          },
          NOW
        ).files
      ),
      seatPacer: normalizeSeatPacerStatus({
        auths: [
          {
            auth_id: 'claude-gone@example.com.json',
            login: { state: 'expired', access_expires_at: iso(NOW + 2 * HOUR) },
            snapshot: { auth_index: 'g1', windows: [] },
          },
          {
            auth_id: 'claude-soon@example.com.json',
            login: { state: 'ageing', logged_in_at: iso(NOW - 27 * DAY) },
            snapshot: { auth_index: 's1', windows: [] },
          },
          {
            auth_id: 'claude-fine@example.com.json',
            login: { state: 'ok', logged_in_at: iso(NOW - DAY) },
            snapshot: { auth_index: 'f1', windows: [] },
          },
        ],
      }),
      history: null,
    },
    NOW
  );

  const render = (showEmails: boolean, list = accounts) =>
    renderToStaticMarkup(
      createElement(LoginAttention, {
        accounts: list,
        showEmails,
        nowMs: NOW,
        canAct: true,
        resolvedTheme: 'light',
      })
    );

  test('lists the signed-out account first, then the one ending soon, with their buttons', () => {
    const html = render(true);
    expect(html).toContain('1 account needs a new sign-in');
    expect(html.indexOf('gone@example.com')).toBeLessThan(html.indexOf('soon@example.com'));
    expect(html).not.toContain('fine@example.com');
    expect(html).toContain('Renewal refused · still serving until');
    expect(html).toContain('Login ends');
    expect(html).toContain('aria-label="Sign in again as gone@example.com"');
    expect(html).toContain('aria-label="Renew the login for soon@example.com"');
  });

  test('only logins ending soon use the softer title', () => {
    const html = render(
      true,
      accounts.filter((account) => account.key !== 'g1')
    );
    expect(html).toContain('1 login ends soon');
  });

  test('hidden emails stay masked in the card', () => {
    const html = render(false);
    expect(html).not.toContain('gone@example.com');
    expect(html).toContain('g•••');
  });

  test('renders nothing when no login needs attention', () => {
    expect(
      render(
        true,
        accounts.filter((account) => account.login === null)
      )
    ).toBe('');
  });

  test('pool rows name a signed-out account instead of "No data"', () => {
    const html = renderToStaticMarkup(
      createElement(PoolAccountRows, {
        caption: 'Claude accounts',
        accounts: accounts.filter((account) => account.key === 'g1'),
        color: 'red',
        showEmails: true,
        nowMs: NOW,
        plan: { activeId: null, nextId: null, emptyAt: {} },
        grants: [],
        outcomes: {},
      })
    );
    expect(html).toContain('Needs sign-in');
    expect(html).not.toContain(i18n.t('quota_management.pool_row_no_data'));
  });
});
