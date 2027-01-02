/**
 * Everything one provider's pool card draws, derived in one pure pass so the
 * card stays a layout component and the numbers are testable.
 */

import { grantKey, resetGrantEffect, type ResetGrant } from '@/services/api/quotaResets';
import type { PoolAccount } from './accounts';
import { accountRemaining, toSimulationAccounts } from './accounts';
import {
  buildBurnIndex,
  buildRecordedSeries,
  computeBurnRate,
  computeBurnSeries,
  downsampleSeries,
  FUTURE_USAGE_FACTORS,
  projectionHorizonEnd,
  simulatePool,
  summarizePool,
  type BurnRate,
  type FutureUsageMode,
  type GrantOutcome,
  type PoolSummary,
  type SimulationGrant,
  type TimeRange,
} from './poolModel';
import {
  scopedHistoryWindow,
  scopedWindow,
  type PoolScope,
  type QuotaHistory,
  type SeriesPoint,
  type StepUpEvent,
} from './types';

export interface AccountSeries {
  key: string;
  recorded: SeriesPoint[];
  projected: SeriesPoint[];
}

export interface PoolView {
  /** What the pool measures; every figure is in percent of one account's weekly limit. */
  scope: PoolScope;
  /** Accounts with a known window for the scope: the pool's members. */
  members: PoolAccount[];
  /** Accounts of this provider without that window; excluded from capacity. */
  missing: PoolAccount[];
  summary: PoolSummary;
  burn: BurnRate;
  /** burn × future-usage factor: the demand the projection assumes. */
  projectedBurnPerHour: number;
  /**
   * Fable scope: the weekly demand of other models the projection assumes. It
   * lowers the weekly quota that Fable draws on as well. 0 in the `all` scope.
   */
  projectedOtherBurnPerHour: number;
  hasHistory: boolean;
  remaining: {
    recorded: SeriesPoint[];
    projected: SeriesPoint[];
    recordedStepUps: StepUpEvent[];
    projectedStepUps: StepUpEvent[];
    accounts: AccountSeries[];
  };
  drain: {
    recorded: SeriesPoint[];
    projected: SeriesPoint[];
  };
  /** Who drains now, who is next, and when each account runs dry (projection). */
  plan: {
    activeId: string | null;
    nextId: string | null;
    emptyAt: Record<string, number | null>;
  };
  grants: {
    /** Unspent grants on this pool's members, soonest expiry first. */
    pending: ResetGrant[];
    /** Projected outcome per grant, keyed by grantKey(). */
    outcomes: Record<string, GrantOutcome>;
    /** Expiry instants inside the range of grants the projection leaves unspent. */
    expiryMarkers: { t: number; grantKey: string; accountId: string }[];
  };
}

export interface PoolViewInput {
  accounts: readonly PoolAccount[];
  history: QuotaHistory | null;
  nowMs: number;
  range: TimeRange;
  burnWindowHours: number;
  futureUsage: FutureUsageMode;
  /** What to pool: the whole weekly limit (default) or what Fable can still use of it. */
  scope?: PoolScope;
  /** Drawing budget per series; ~one point per horizontal pixel. */
  maxPoints?: number;
  /** Grants and credits from the hub's reset scheduler (any provider; filtered here). */
  grants?: readonly ResetGrant[];
  /** How long before expiry the scheduler's `expiry` policy spends. */
  grantLeadMs?: number;
}

const DEFAULT_GRANT_LEAD_MS = 60 * 60 * 1000;

/**
 * Until when the scheduler refuses to consume this Codex credit: a consume cannot
 * name its credit, so any other live credit on the account set to off blocks it
 * until that one expires (forever without an expiry). Null when nothing blocks.
 */
export function offCreditBlockUntil(
  grant: ResetGrant,
  pending: readonly ResetGrant[]
): number | null {
  if (grant.provider !== 'codex') return null;
  return pending.reduce<number | null>((until, other) => {
    if (other === grant || other.accountId !== grant.accountId || other.policy !== 'off') {
      return until;
    }
    const end = other.expiresAtMs ?? Number.POSITIVE_INFINITY;
    return until === null ? end : Math.max(until, end);
  }, null);
}

/** Grants still available: pending or switched off, with resets left, not yet expired. */
export function pendingGrants(
  grants: readonly ResetGrant[],
  accountIds: ReadonlySet<string>,
  nowMs: number
): ResetGrant[] {
  return grants
    .filter(
      (grant) =>
        accountIds.has(grant.accountId) &&
        (grant.state === 'pending' || grant.state === 'off') &&
        grant.left > 0 &&
        (grant.expiresAtMs === null || grant.expiresAtMs > nowMs)
    )
    .sort(
      (left, right) =>
        (left.expiresAtMs ?? Number.POSITIVE_INFINITY) -
        (right.expiresAtMs ?? Number.POSITIVE_INFINITY)
    );
}

const within = (points: readonly SeriesPoint[], fromMs: number, toMs: number) => {
  // Keep one point either side so lines run to the plot edges.
  let first = points.findIndex((point) => point.t >= fromMs);
  if (first === -1) return [];
  first = Math.max(0, first - 1);
  let last = first;
  while (last < points.length - 1 && points[last].t <= toMs) last += 1;
  return points.slice(first, last + 1);
};

export function buildPoolView(input: PoolViewInput): PoolView {
  const { accounts, history, nowMs, range, burnWindowHours, futureUsage } = input;
  const maxPoints = input.maxPoints ?? 720;
  const scope = input.scope ?? 'all';
  const members = accounts.filter((account) => scopedWindow(account.quota, scope) !== null);
  const missing = accounts.filter((account) => scopedWindow(account.quota, scope) === null);
  const simAccounts = toSimulationAccounts(members, scope);
  const ids = new Set(simAccounts.map((account) => account.id));
  const samples = history?.samples ?? [];
  const hasHistory = samples.some((sample) =>
    sample.accounts.some(
      (account) => ids.has(account.id) && scopedHistoryWindow(account, scope) !== null
    )
  );

  const burnIndex = buildBurnIndex(samples, ids, scope);
  const burn = computeBurnRate(burnIndex, nowMs, burnWindowHours);
  const projectedBurnPerHour = burn.ratePerHour * FUTURE_USAGE_FACTORS[futureUsage];
  // Fable shares the weekly limit with every other model: whatever the weekly
  // meters burn beyond the Fable burn keeps lowering the quota Fable can use.
  // Independent groups (`all`, `third_party`) have no shared weekly ceiling.
  const weeklyBurn =
    scope === 'fable'
      ? computeBurnRate(buildBurnIndex(samples, ids, 'all'), nowMs, burnWindowHours)
      : burn;
  const projectedOtherBurnPerHour =
    scope === 'fable'
      ? Math.max(0, weeklyBurn.ratePerHour - burn.ratePerHour) * FUTURE_USAGE_FACTORS[futureUsage]
      : 0;

  const pending = pendingGrants(input.grants ?? [], ids, nowMs);
  const leadMs = input.grantLeadMs ?? DEFAULT_GRANT_LEAD_MS;
  // A grant that only clears the 5-hour window restores nothing here. A Fable
  // reset gives back the weekly usage spent on Fable; any other refills the account.
  const simGrants: SimulationGrant[] = pending.flatMap((grant) => {
    const effect = resetGrantEffect(grant);
    if (effect === 'none') return [];
    return [
      {
        id: grantKey(grant),
        accountId: grant.accountId,
        expiresAtMs: grant.expiresAtMs,
        startsAtMs: Math.max(
          grant.startsAtMs ?? Number.NEGATIVE_INFINITY,
          offCreditBlockUntil(grant, pending) ?? Number.NEGATIVE_INFINITY
        ),
        policy: grant.policy,
        leadMs,
        requiresLimit: grant.requiresLimit,
        left: grant.left,
        ...(effect === 'fable' ? { fableOnly: true } : {}),
      },
    ];
  });
  // A Fable reset further ahead gives back what the account will have spent on
  // Fable by then: estimate it from the share of the measured burn that is Fable.
  const fableBurn =
    scope === 'all' && burn.ratePerHour > 0 && simGrants.some((grant) => grant.fableOnly)
      ? computeBurnRate(buildBurnIndex(samples, ids, 'fable'), nowMs, burnWindowHours)
      : null;
  const fableShare = fableBurn ? fableBurn.ratePerHour / burn.ratePerHour : 0;
  // Look far enough ahead to place every pending grant's expiry.
  const latestExpiry = pending.reduce(
    (latest, grant) => Math.max(latest, grant.expiresAtMs ?? 0),
    0
  );
  // ... and, for limits longer than a week, each account's next reset.
  const latestReset = simAccounts.reduce(
    (latest, account) => Math.max(latest, account.resetAtMs ?? 0),
    0
  );
  const horizonEndMs = Math.max(
    projectionHorizonEnd(range.endMs, nowMs),
    latestExpiry,
    latestReset
  );
  const simulation = simulatePool(simAccounts, {
    startMs: nowMs,
    endMs: horizonEndMs,
    burnPerHour: projectedBurnPerHour,
    ceilingBurnPerHour: projectedOtherBurnPerHour,
    fableShare,
    grants: simGrants,
  });
  const summary = summarizePool(simAccounts, simulation, nowMs, horizonEndMs);

  // Recorded: history inside the range up to now, then the live value at now.
  const liveByKey = new Map(
    members.map((account) => [account.key, accountRemaining(account, scope) ?? 0])
  );
  const recordedTo = Math.min(nowMs - 1, range.endMs);
  const recorded =
    range.startMs < nowMs
      ? buildRecordedSeries(
          samples,
          simAccounts.map((account) => ({
            id: account.id,
            fallbackRemaining: liveByKey.get(account.id) ?? 0,
          })),
          range.startMs,
          recordedTo,
          scope
        )
      : { pool: [], perAccount: {} as Record<string, SeriesPoint[]>, stepUps: [] };
  const nowVisible = nowMs >= range.startMs && nowMs <= range.endMs;
  const recordedPool = nowVisible
    ? [...recorded.pool, { t: nowMs, value: summary.remaining }]
    : recorded.pool;

  const projectedPool =
    nowMs < range.endMs ? within(simulation.pool, range.startMs, range.endMs) : [];

  const accountSeries: AccountSeries[] = simAccounts.map((account) => {
    const past = recorded.perAccount[account.id] ?? [];
    const live = liveByKey.get(account.id) ?? 0;
    return {
      key: account.id,
      recorded: downsampleSeries(
        nowVisible ? [...past, { t: nowMs, value: live }] : past,
        maxPoints
      ),
      projected:
        nowMs < range.endMs
          ? downsampleSeries(
              within(simulation.perAccount[account.id] ?? [], range.startMs, range.endMs),
              maxPoints
            )
          : [],
    };
  });

  const inRange = (event: StepUpEvent) => event.t >= range.startMs && event.t <= range.endMs;

  const drainRecorded =
    range.startMs < nowMs
      ? computeBurnSeries(burnIndex, burnWindowHours, range.startMs, Math.min(nowMs, range.endMs))
      : [];
  const drainProjected =
    nowMs < range.endMs
      ? [
          { t: Math.max(nowMs, range.startMs), value: projectedBurnPerHour },
          { t: range.endMs, value: projectedBurnPerHour },
        ]
      : [];

  return {
    scope,
    members,
    missing,
    summary,
    burn,
    projectedBurnPerHour,
    projectedOtherBurnPerHour,
    hasHistory,
    remaining: {
      recorded: downsampleSeries(recordedPool, maxPoints),
      projected: downsampleSeries(projectedPool, maxPoints),
      recordedStepUps: recorded.stepUps.filter(inRange),
      projectedStepUps: simulation.stepUps.filter(inRange),
      accounts: accountSeries,
    },
    drain: {
      recorded: downsampleSeries(drainRecorded, maxPoints),
      projected: drainProjected,
    },
    plan: {
      activeId: simulation.activeAccountId,
      nextId: simulation.nextAccountId,
      emptyAt: simulation.emptyAt,
    },
    grants: {
      pending,
      outcomes: simulation.grantOutcomes,
      expiryMarkers: pending.flatMap((grant) =>
        grant.expiresAtMs !== null &&
        simulation.grantOutcomes[grantKey(grant)]?.kind !== 'spent' &&
        grant.expiresAtMs >= range.startMs &&
        grant.expiresAtMs <= range.endMs
          ? [{ t: grant.expiresAtMs, grantKey: grantKey(grant), accountId: grant.accountId }]
          : []
      ),
    },
  };
}

/** Round an axis maximum up to 1, 2, 2.5 or 5 × 10^n. */
export function niceCeiling(value: number): number {
  if (!Number.isFinite(value) || value <= 0) return 1;
  const exponent = Math.floor(Math.log10(value));
  const base = 10 ** exponent;
  for (const step of [1, 2, 2.5, 5, 10]) {
    if (value <= step * base + 1e-9) return step * base;
  }
  return 10 * base;
}
