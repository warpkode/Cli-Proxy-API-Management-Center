/**
 * Static render of the pooled quota view with hub-shaped fixtures. Covers markup
 * only: hover, keyboard and resize behavior need a browser and are not exercised.
 */

import { afterAll, beforeAll, describe, expect, test } from 'bun:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import i18n from '@/i18n';
import { normalizeAuthFilesResponse } from '@/services/api/authFiles';
import { normalizeSeatPacerStatus } from '@/services/api/seatPacer';
import { classifyQuotaFiles } from '@/features/quota/logic';
import { buildPoolAccounts } from '@/features/quota/pool/accounts';
import { normalizeQuotaHistory } from '@/features/quota/pool/history';
import { poolRange } from '@/features/quota/pool/poolModel';
import { POOL_PROVIDERS, type PoolProvider, type QuotaHistory } from '@/features/quota/pool/types';
import { PoolCard, type PoolCardProps } from '@/features/quota/components/PoolCard';
import { PoolControls } from '@/features/quota/components/PoolControls';
import { QuotaHeader } from '@/features/quota/components/QuotaHeader';
import {
  credentialsPayload,
  DAY,
  historyPayload,
  HOUR,
  NOW,
  seatPacerPayload,
} from './fixtures/quotaPool';

const previousLanguage = i18n.language;
beforeAll(async () => {
  await i18n.changeLanguage('en');
});
afterAll(async () => {
  await i18n.changeLanguage(previousLanguage);
});

const history = normalizeQuotaHistory(historyPayload()) as QuotaHistory;
const accounts = buildPoolAccounts(
  {
    files: classifyQuotaFiles(normalizeAuthFilesResponse(credentialsPayload(), NOW).files),
    seatPacer: normalizeSeatPacerStatus(seatPacerPayload()),
    history,
  },
  NOW
);

const cardProps = (overrides: Partial<PoolCardProps> = {}): PoolCardProps => ({
  provider: 'claude',
  accounts: accounts.filter((account) => account.provider === 'claude'),
  history,
  nowMs: NOW,
  range: poolRange(NOW),
  metric: 'remaining',
  burnWindow: 3,
  futureUsage: 'same',
  showAccounts: false,
  showEmails: false,
  resolvedTheme: 'dark',
  initialChartWidth: 1200,
  ...overrides,
});

const render = (overrides: Partial<PoolCardProps> = {}) =>
  renderToStaticMarkup(createElement(PoolCard, cardProps(overrides)));

const text = (markup: string) => markup.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ');

describe('pool card static render', () => {
  test('renders the pooled hero, the four stats and both chart series', () => {
    const markup = render();
    const plain = text(markup);
    // c1 55 + c2 90 + c3 0 + c4 100 (rolled) = 245 of 400.
    expect(plain).toContain('245%');
    expect(plain).toContain('of 400%');
    expect(plain).toContain('4 accounts');
    expect(plain).toContain('Pool empty');
    expect(plain).toMatch(/Not by \w+ \d+/);
    // c3 is already exhausted: first empty "now".
    expect(plain).toContain('First empty');
    expect(plain).toMatch(/First empty [^ ]+ now/);
    // c3 resets in 20 h with nothing left: +100%.
    expect(plain).toMatch(/Next reset \+100%/);
    // History burns 1%/h (c1) + 0.5%/h (c2).
    expect(plain).toContain('Burn, last 3h 1.5%/h');
    // Chart: solid recorded + dashed projected paths, the Now marker and a legend.
    expect(markup).toContain('<svg');
    // Claude's hue token; solid recorded line, dashed projection, one faded area.
    const lines = markup.match(/<path[^>]*style="stroke:var\(--brand-claude\)"[^>]*>/g) ?? [];
    expect(lines).toHaveLength(2);
    expect(lines.filter((line) => line.includes('stroke-dasharray="6 6"'))).toHaveLength(1);
    expect(markup.match(/<path[^>]*d="M[^"]*Z" fill="url\(#pool-fill-[^"]+\)"/g)).toHaveLength(1);
    // Each step names the account that refills (short names, masked by default).
    expect(plain).toMatch(/\+100% c•+/);
    expect(plain).toContain('Now');
    expect(plain).toContain('Recorded');
    expect(plain).toContain('Projected');
    expect(plain).toContain('+100%');
    expect(markup).toContain('role="group"');
    expect(markup).toContain('tabindex="0"');
    expect(markup).toContain('aria-label="Claude pool: 245% of 400% remaining.');
    expect(markup).not.toContain('Not enough history');
  });

  test('emails are masked and blurred by default and never reach the markup', () => {
    const markup = render({ showAccounts: true });
    expect(markup).not.toMatch(/(alpha|bravo|charlie|delta)@example\.com/);
    expect(markup).toContain('a••••@e••••••.com');
    const shown = render({ showAccounts: true, showEmails: true });
    expect(shown).toContain('alpha@example.com');
  });

  test('accounts mode lists what each account is doing, active first', () => {
    const markup = render({ showAccounts: true, showEmails: true });
    const plain = text(markup);
    expect(markup).toContain('aria-label="Claude accounts"');
    expect(markup).not.toContain('<table');
    // c1 resets soonest with quota left, so it serves now; c2 is next; c3 is dry.
    const order = ['alpha', 'charlie', 'bravo', 'delta'].map((name) =>
      plain.indexOf(`${name}@example.com`)
    );
    expect(order).toEqual([...order].sort((left, right) => left - right));
    expect(plain).toMatch(/alpha@example\.com 55% In use · empties in \d+d \d+h/);
    expect(plain).toMatch(/charlie@example\.com 0% Empty · refills /);
    expect(plain).toMatch(/bravo@example\.com 90% Up next/);
    expect(plain).toMatch(/delta@example\.com 100% Waiting/);
    expect(markup.match(/role="meter"/g)).toHaveLength(4);
  });

  test('drain-rate mode charts %/h', () => {
    const plain = text(render({ metric: 'drain' }));
    expect(plain).toContain('Burn rate');
    expect(plain).toContain('%/h');
  });

  test('without history: projection only and "not enough history"', () => {
    const plain = text(render({ history: null }));
    expect(plain).toContain('Not enough history');
    expect(plain).toContain('No recorded history yet; the chart shows the projection only.');
  });

  test('a single Codex account is one line with its plan', () => {
    const plain = text(
      render({
        provider: 'codex',
        accounts: accounts.filter((account) => account.provider === 'codex'),
      })
    );
    expect(plain).toContain('45%');
    expect(plain).toContain('of 100%');
    expect(plain).toContain('pro');
  });
});

describe('pool scope switch (Fable share of the weekly limit)', () => {
  const noop = () => undefined;
  const claude = accounts.filter((account) => account.provider === 'claude');

  test('the switch appears on Claude once an account reports Fable, with comparable totals', () => {
    const markup = render({ onScopeChange: noop });
    expect(markup).toContain('role="group" aria-label="Weekly limit"');
    // All-model view stays selected. The Fable figure is in the same unit, so it
    // can be read against the all-models one and is never the larger.
    expect(markup).toMatch(/aria-pressed="true"[^>]*><span>All models<\/span><span[^>]*>245%</);
    expect(markup).toMatch(/aria-pressed="false"[^>]*><span>Fable<\/span><span[^>]*>65%</);
    expect(text(markup)).not.toContain('of 400% Fable');
    expect(text(markup)).not.toContain('Fable can use up to half');
    expect(markup).toContain('aria-label="Claude pool: 245% of 400% remaining.');
  });

  test('no switch without a handler, without Fable data, or on Codex', () => {
    expect(render()).not.toContain('aria-label="Weekly limit"');
    const withoutFable = claude.map((account) => ({
      ...account,
      quota: { ...account.quota, fable: null },
    }));
    const plain = render({ accounts: withoutFable, scope: 'fable', onScopeChange: noop });
    expect(plain).not.toContain('aria-label="Weekly limit"');
    // A remembered Fable choice falls back to the all-model pool.
    expect(text(plain)).toContain('245%');
    expect(text(plain)).toContain('of 400%');

    const codex = render({
      provider: 'codex',
      accounts: accounts.filter((account) => account.provider === 'codex'),
      scope: 'fable',
      onScopeChange: noop,
    });
    expect(codex).not.toContain('aria-label="Weekly limit"');
    expect(text(codex)).toContain('of 100%');
  });

  test('the Fable scope shows what Fable can still use, in weekly points', () => {
    const markup = render({ scope: 'fable', onScopeChange: noop });
    const plain = text(markup);
    expect(markup).toMatch(/aria-pressed="true"[^>]*><span>Fable</);
    expect(markup).toMatch(/aria-pressed="false"[^>]*><span>All models</);
    // c1 20 (40% of its allowance) + c2 45 + c3 0 (weekly limit reached), of the
    // 50 each of the three can hold; c4 reports no Fable window.
    expect(plain).toContain('65% of 150% Fable Pool empty');
    expect(plain).toContain('4 accounts');
    // c1's Fable meter climbs a point an hour: half a weekly point.
    expect(plain).toContain('Burn, last 3h 0.5%/h');
    // c3 gets its whole allowance back with its weekly reset.
    expect(plain).toMatch(/Next reset \+50%/);
    expect(plain).toMatch(/First empty [^ ]+ now/);
    expect(markup).toContain('aria-label="Claude · Fable pool: 65% of 150% remaining.');
    // The rule behind the figure is spelled out on the card.
    expect(plain).toContain('Fable can use up to half of each account');
    expect(plain).toContain(
      'Each account counts the smaller of its Fable allowance left and its weekly quota left.'
    );
    expect(plain).toContain('1 account without cached quota data is not counted.');
    expect(plain).not.toContain('No recorded history yet');
    // Both chart series are still drawn in Claude's hue.
    const lines = markup.match(/<path[^>]*style="stroke:var\(--brand-claude\)"[^>]*>/g) ?? [];
    expect(lines).toHaveLength(2);
  });

  test('Fable account rows show usable quota and name the weekly limit where it binds', () => {
    const rowProps = { scope: 'fable' as const, onScopeChange: noop, showAccounts: true };
    const markup = render({ ...rowProps, showEmails: true });
    const plain = text(markup);
    expect(markup).toContain('aria-label="Claude · Fable accounts"');
    expect(markup).toContain('aria-label="alpha@example.com Fable weekly remaining"');
    // c1 serves; c3 has allowance left but is at its weekly limit, so it shows
    // none and says why; c2 is next; c4 has nothing to show.
    const order = ['alpha', 'charlie', 'bravo', 'delta'].map((name) =>
      plain.indexOf(`${name}@example.com`)
    );
    expect(order).toEqual([...order].sort((left, right) => left - right));
    expect(plain).toMatch(/alpha@example\.com 20% In use · empties in \d+d \d+h/);
    expect(plain).toMatch(/charlie@example\.com 0% Weekly limit · back /);
    expect(plain).toMatch(/bravo@example\.com 45% Up next/);
    expect(plain).toMatch(/delta@example\.com — No data yet/);
    expect(markup).toMatch(/data-tone="held"[^>]*>.*charlie@example\.com/);
    // Meters run to the 50% an account can hold: alpha has 20 of it.
    expect(markup).toContain('aria-valuemax="50" aria-valuenow="20"');
    expect(markup).toContain('width:40%');
    expect(plain).not.toContain('capped by weekly limit');

    // Less weekly quota left (4%) than Fable allowance (45%): weekly sets the figure.
    const nearLimit = claude.map((account) =>
      account.key === 'c2'
        ? {
            ...account,
            quota: { ...account.quota, weekly: { ...account.quota.weekly!, used: 96 } },
          }
        : account
    );
    const capped = text(render({ ...rowProps, accounts: nearLimit, showEmails: true }));
    expect(capped).toContain('24% of 150% Fable Pool empty');
    expect(capped).toMatch(/bravo@example\.com 4% Up next[^@]*capped by weekly limit · resets /);
  });

  test('the Fable scope shows no history note only once Fable was recorded', () => {
    // Three days of samples, Fable in the last one only: a recorded line exists.
    expect(text(render({ scope: 'fable', onScopeChange: noop }))).not.toContain(
      'No recorded history yet'
    );
    const weeklyOnly: QuotaHistory = {
      ...history,
      samples: history.samples.map((sample) => ({
        ...sample,
        accounts: sample.accounts.map((account) => ({ ...account, fable: null })),
      })),
    };
    const plain = text(render({ scope: 'fable', onScopeChange: noop, history: weeklyOnly }));
    expect(plain).toContain('Not enough history');
    expect(plain).toContain('No recorded history yet; the chart shows the projection only.');
    // The all-model view of the same file is unaffected.
    expect(text(render({ history: weeklyOnly }))).toContain('Burn, last 3h 1.5%/h');
  });

  test('Antigravity pool card shows Gemini and Claude & GPT scopes in its own brand hue', () => {
    const agHistory = normalizeQuotaHistory({
      version: 1,
      interval: 300,
      updated: Math.floor(NOW / 1000),
      samples: [
        {
          t: Math.floor((NOW - 3 * 3_600_000) / 1000),
          a: [
            {
              id: 'ag1',
              p: 'antigravity',
              on: true,
              w: { used: 3, reset: Math.floor((NOW + 5 * 86_400_000) / 1000) },
              f: { used: 10, reset: Math.floor((NOW + 3_600_000) / 1000) },
              w3p: { used: 10, reset: Math.floor((NOW + 6 * 86_400_000) / 1000) },
              f3p: { used: 0, reset: null },
              seen: Math.floor((NOW - 3 * 3_600_000) / 1000),
              src: 'usage',
              plan: 'ultra',
            },
          ],
        },
        {
          t: Math.floor((NOW - 300_000) / 1000),
          a: [
            {
              id: 'ag1',
              p: 'antigravity',
              on: true,
              w: { used: 6, reset: Math.floor((NOW + 5 * 86_400_000) / 1000) },
              f: { used: 15, reset: Math.floor((NOW + 3_600_000) / 1000) },
              w3p: { used: 10, reset: Math.floor((NOW + 6 * 86_400_000) / 1000) },
              f3p: { used: 0, reset: null },
              seen: Math.floor((NOW - 300_000) / 1000),
              src: 'usage',
              plan: 'ultra',
            },
          ],
        },
      ],
    }) as QuotaHistory;
    const agAccounts = buildPoolAccounts(
      {
        files: classifyQuotaFiles(
          normalizeAuthFilesResponse(
            {
              observed_at: new Date(NOW).toISOString(),
              files: [
                {
                  name: 'antigravity-foxtrot@example.com.json',
                  provider: 'antigravity',
                  auth_index: 'ag1',
                  email: 'foxtrot@example.com',
                  status: 'active',
                  disabled: false,
                  quota: { signals: {} },
                },
              ],
            },
            NOW
          ).files
        ),
        seatPacer: null,
        history: agHistory,
      },
      NOW
    );

    const geminiMarkup = render({
      provider: 'antigravity',
      accounts: agAccounts,
      history: agHistory,
      onScopeChange: noop,
      showAccounts: true,
      showEmails: true,
    });
    const geminiPlain = text(geminiMarkup);
    expect(geminiMarkup).toContain('role="group" aria-label="Weekly limit"');
    expect(geminiMarkup).toMatch(/aria-pressed="true"[^>]*><span>Gemini<\/span><span[^>]*>94%/);
    expect(geminiMarkup).toMatch(
      /aria-pressed="false"[^>]*><span>Claude &amp; GPT<\/span><span[^>]*>90%/
    );
    expect(geminiPlain).toContain('94% of 100% Gemini ultra');
    expect(geminiMarkup).toContain('stroke:var(--brand-antigravity)');
    expect(geminiPlain).not.toContain('Fable can use up to half');

    const thirdPartyMarkup = render({
      provider: 'antigravity',
      accounts: agAccounts,
      history: agHistory,
      scope: 'third_party',
      onScopeChange: noop,
      showAccounts: true,
      showEmails: true,
    });
    const thirdPartyPlain = text(thirdPartyMarkup);
    expect(thirdPartyMarkup).toMatch(/aria-pressed="true"[^>]*><span>Claude &amp; GPT</);
    expect(thirdPartyPlain).toContain('90% of 100% Claude &amp; GPT ultra');
    expect(thirdPartyMarkup).toContain(
      'aria-label="foxtrot@example.com Claude &amp; GPT weekly remaining"'
    );
  });
});

describe('pool controls and header static render', () => {
  test('controls expose pressed states, the future-usage choice and the range', () => {
    const markup = renderToStaticMarkup(
      createElement(PoolControls, {
        metric: 'remaining',
        onMetricChange: () => undefined,
        burnWindow: 3,
        onBurnWindowChange: () => undefined,
        futureUsage: 'same',
        onFutureUsageChange: () => undefined,
        showAccounts: false,
        onShowAccountsChange: () => undefined,
        rangeLabel: 'Oct 19 to Nov 2',
        rangeOffset: 0,
        onRangeOffsetChange: () => undefined,
      })
    );
    expect(markup).toMatch(/aria-pressed="true"[^>]*>Remaining</);
    expect(markup).toMatch(/aria-pressed="false"[^>]*>Drain rate</);
    expect(markup).toMatch(/aria-pressed="true"[^>]*>3h</);
    expect(markup).toMatch(/aria-pressed="false"[^>]*>Accounts</);
    expect(markup).toContain('Same as now');
    expect(markup).toContain('Oct 19 to Nov 2');
    expect(markup).toContain('aria-label="Previous week"');
    expect(markup).toContain('aria-label="Next week"');
    expect(markup).toMatch(/disabled=""[^>]*>Today</);
  });

  test('header shows counts, the email toggle and a hub-only refresh', () => {
    const markup = renderToStaticMarkup(
      createElement(QuotaHeader, {
        totalCount: 5,
        loadedCount: 5,
        attentionCount: 1,
        refreshing: false,
        disableControls: false,
        showEmails: false,
        onShowEmailsChange: () => undefined,
        onRefresh: () => undefined,
      })
    );
    const plain = text(markup);
    expect(plain).toContain('Quota Management');
    expect(plain).toContain('5 credentials');
    expect(markup).toMatch(/aria-pressed="false"[^>]*>.*Show emails/);
    expect(markup).toContain('title="Reload hub-cached quota data. Providers are not queried."');
  });
});

describe('providers the recorder reads', () => {
  const at = (ms: number) => Math.floor(ms / 1000);
  const card = (provider: PoolProvider, windows: Record<string, unknown> | null) => {
    const recorded = normalizeQuotaHistory({
      samples: windows ? [{ t: at(NOW - 60_000), a: [{ id: 'a1', p: provider, ...windows }] }] : [],
    });
    const file = { name: `${provider}.json`, provider, auth_index: 'a1', status: 'active' };
    const files = classifyQuotaFiles(normalizeAuthFilesResponse({ files: [file] }, NOW).files);
    return render({
      provider,
      accounts: buildPoolAccounts({ files, seatPacer: null, history: recorded }, NOW),
      history: recorded,
      showAccounts: true,
    });
  };

  test('xAI shows its weekly pool with its plan, and no cadence note', () => {
    const markup = card('xai', { w: { used: 48, reset: at(NOW + 3 * DAY) }, plan: 'SuperGrok' });
    expect(text(markup)).toContain('52% of 100% SuperGrok');
    expect(text(markup)).toContain('Next reset +48%');
    expect(text(markup)).not.toContain('Monthly limit');
    expect(markup).toContain('--brand-xai');
    expect(markup).toMatch(/aria-label="[^"]+ weekly remaining"/);
  });

  test('a monthly pool says so and still finds a reset weeks away', () => {
    const month = { used: 20, reset: at(NOW + 20 * DAY), len: (31 * DAY) / 1000 };
    const markup = card('copilot', { w: month });
    expect(text(markup)).toContain('80% of 100% Monthly limit');
    expect(text(markup)).toContain('Next reset +20%');
    expect(markup).toMatch(/aria-label="[^"]+ monthly remaining"/);
  });

  test('the short limit that holds an account is named by its real length', () => {
    const held = (len?: number) =>
      text(
        card('devin', {
          w: { used: 5, reset: at(NOW + 2 * DAY) },
          f: { used: 100, reset: at(NOW + 2 * HOUR), ...(len ? { len } : {}) },
        })
      );
    expect(held(DAY / 1000)).toContain('Daily limit · back');
    expect(held(10_800)).toContain('3-hour limit · back');
    expect(held()).toContain('5-hour limit · back');
  });

  test('without a reading, the card says who will read it', () => {
    expect(text(card('kimi', null))).toContain('reads this provider every 5 minutes');
    for (const provider of POOL_PROVIDERS) expect(card(provider, null)).toContain('<h2');
  });
});
