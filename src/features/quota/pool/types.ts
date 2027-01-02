/**
 * Pooled quota model types. React-free; consumed by poolModel.ts and the pool UI.
 *
 * Units: every `used` / `remaining` is a percentage of one account's window
 * (0..100). A pool of N accounts therefore holds N×100%.
 */

import { DAY_MS, HOUR_MS } from '@/utils/time/durations';

/** Providers with a pooled view, in tab order. */
export const POOL_PROVIDERS = [
  'claude',
  'antigravity',
  'codex',
  'xai',
  'kimi',
  'devin',
  'copilot',
  'meta',
  'google-ultra',
] as const;
export type PoolProvider = (typeof POOL_PROVIDERS)[number];

export const isPoolProvider = (value: unknown): value is PoolProvider =>
  typeof value === 'string' && (POOL_PROVIDERS as readonly string[]).includes(value);

/**
 * Providers whose quota only the hub's recorder reads: they send no rate-limit
 * headers, so their readings arrive with history.json rather than with traffic.
 */
const RECORDER_ONLY: ReadonlySet<PoolProvider> = new Set<PoolProvider>(
  POOL_PROVIDERS.filter((provider) => provider !== 'claude' && provider !== 'codex')
);
export const isRecorderOnly = (provider: PoolProvider) => RECORDER_ONLY.has(provider);

/**
 * How often a window renews. The long window is weekly for most providers and
 * monthly for some (Copilot, Google AI Ultra, some xAI and Kimi plans); the short
 * one is a number of hours or, on Devin, a day.
 */
export type WindowCadence = 'hours' | 'daily' | 'weekly' | 'monthly';

export const windowCadence = (periodMs: number): WindowCadence => {
  if (periodMs < 20 * HOUR_MS) return 'hours';
  if (periodMs < 4 * DAY_MS) return 'daily';
  return periodMs < 20 * DAY_MS ? 'weekly' : 'monthly';
};

/**
 * What a pool measures:
 * - `all`: the primary limit, usually weekly (all models; Gemini Models on Antigravity);
 * - `fable`: Claude's Fable share of the weekly limit (up to 50%, capped by weekly remaining);
 * - `third_party`: Antigravity's independent Claude & GPT models weekly limit (0..100%).
 */
export const POOL_SCOPES = ['all', 'fable', 'third_party'] as const;
export type PoolScope = (typeof POOL_SCOPES)[number];

/**
 * The share of an account's weekly limit that Fable may use. Anthropic's help
 * center ("Claude Fable models on your plan"): "You can use up to 50% of your
 * weekly usage limits on Fable models", and that use draws from the regular
 * weekly limit. The Fable meter reads in percent of this share, so one point on
 * it is half a point of the weekly limit.
 */
export const FABLE_WEEKLY_SHARE = 0.5;

/** One point on a scope's own meter, in points of the weekly limit. */
export const scopeShare = (scope: PoolScope) => (scope === 'fable' ? FABLE_WEEKLY_SHARE : 1);

/** The most one account can hold for a scope, in percent of its weekly limit. */
export const scopeCapacity = (scope: PoolScope) => 100 * scopeShare(scope);

/**
 * What a scope has left on one account, in percent of its weekly limit. `used`
 * is the scope's own meter (0..100). Fable also draws on the weekly limit, so it
 * has the smaller of its allowance left and `weeklyLeft` (null: unknown).
 * Independent groups (`all`, `third_party`) read directly as `100 - used`.
 */
export function scopeLeft(scope: PoolScope, used: number, weeklyLeft: number | null): number {
  if (scope !== 'fable') return 100 - used;
  const allowance = FABLE_WEEKLY_SHARE * (100 - used);
  return weeklyLeft === null ? allowance : Math.min(allowance, weeklyLeft);
}

export const isPoolScope = (value: unknown): value is PoolScope =>
  typeof value === 'string' && (POOL_SCOPES as readonly string[]).includes(value);

const CLAUDE_SCOPES: readonly PoolScope[] = ['all', 'fable'];
const ANTIGRAVITY_SCOPES: readonly PoolScope[] = ['all', 'third_party'];
const ALL_ONLY: readonly PoolScope[] = ['all'];

/** Scopes a provider's pool card can switch between. */
export const poolScopesFor = (provider: PoolProvider): readonly PoolScope[] =>
  provider === 'claude'
    ? CLAUDE_SCOPES
    : provider === 'antigravity'
      ? ANTIGRAVITY_SCOPES
      : ALL_ONLY;

/** Where a reading came from, in preference order. */
export type QuotaReadingSource = 'seat-pacer' | 'signals' | 'history';

export interface QuotaWindowReading {
  /** 0..100 */
  used: number;
  resetAtMs: number | null;
  /** Window length, used to roll a passed reset forward. */
  periodMs: number;
  /** Upstream status for the window, e.g. Anthropic's `allowed` / `rejected`. */
  status?: string;
}

/**
 * One observation of an account's windows from a single source. `weekly` is the
 * account's long window and `fiveHour` its short one, whatever their `periodMs`.
 */
export interface QuotaReading {
  source: QuotaReadingSource;
  observedAtMs: number | null;
  weekly: QuotaWindowReading | null;
  fiveHour: QuotaWindowReading | null;
  /**
   * Claude's Fable meter: 0..100 over the share of the weekly limit Fable may
   * use. Other providers never report one.
   */
  fable?: QuotaWindowReading | null;
  /** Antigravity's independent Claude & GPT weekly and 5-hour windows. */
  thirdParty?: QuotaWindowReading | null;
  thirdPartyFiveHour?: QuotaWindowReading | null;
  plan?: string;
}

/** A window after applying "now": a passed reset reads as a fresh window. */
export interface ResolvedWindow {
  used: number;
  resetAtMs: number | null;
  periodMs: number;
  /** True when the observed reset already passed and the window was rolled forward. */
  rolled: boolean;
  status?: string;
}

export interface ResolvedAccountQuota {
  weekly: ResolvedWindow | null;
  fiveHour: ResolvedWindow | null;
  /** The Fable meter, from its own freshest reading (see scopeLeft for what is usable). */
  fable?: ResolvedWindow | null;
  /** Antigravity's independent Claude & GPT weekly and 5-hour windows. */
  thirdParty?: ResolvedWindow | null;
  thirdPartyFiveHour?: ResolvedWindow | null;
  /** Source and time of the weekly reading (or the 5-hour one when weekly is absent). */
  source: QuotaReadingSource | null;
  observedAtMs: number | null;
  plan?: string;
}

/** history.json, normalized (milliseconds, sorted ascending). */
export interface HistoryWindow {
  used: number;
  resetAtMs: number | null;
  /** Recorded only when it is not the slot's usual length (a week, or 5 hours). */
  periodMs?: number;
}

export interface HistoryAccountSample {
  id: string;
  provider: string;
  on: boolean;
  weekly: HistoryWindow | null;
  fiveHour: HistoryWindow | null;
  /** Recorded only once the hub's recorder writes the Fable window. */
  fable?: HistoryWindow | null;
  /** Antigravity's independent Claude & GPT weekly and 5-hour windows (`w3p`/`f3p`). */
  thirdParty?: HistoryWindow | null;
  thirdPartyFiveHour?: HistoryWindow | null;
  seenMs: number | null;
  src?: string;
  plan?: string;
}

/** The meter a scope reads on a resolved account. */
export const scopedWindow = (
  quota: ResolvedAccountQuota,
  scope: PoolScope
): ResolvedWindow | null =>
  (scope === 'fable' ? quota.fable : scope === 'third_party' ? quota.thirdParty : quota.weekly) ??
  null;

/** The meter a scope reads in one recorded sample. */
export const scopedHistoryWindow = (
  sample: HistoryAccountSample,
  scope: PoolScope
): HistoryWindow | null =>
  (scope === 'fable'
    ? sample.fable
    : scope === 'third_party'
      ? sample.thirdParty
      : sample.weekly) ?? null;

export interface HistorySample {
  t: number;
  accounts: HistoryAccountSample[];
}

export interface QuotaHistory {
  intervalMs: number;
  updatedMs: number | null;
  samples: HistorySample[];
}

export interface SeriesPoint {
  t: number;
  value: number;
}

export interface StepUpEvent {
  t: number;
  /** Percentage points restored (summed across accounts resetting together). */
  amount: number;
  accountIds: string[];
  /** `grant`: a reset grant or credit was spent; absent or `reset`: the weekly window reset. */
  kind?: 'reset' | 'grant';
  grantId?: string;
}
