/**
 * Accounts whose OAuth login needs a new sign-in now (renewal refused or failing) or
 * soon (within LOGIN_RENEW_LEAD_MS of its end). Each button opens the Auth Files page's
 * targeted re-sign-in dialog for that credential: the backend updates it in place and
 * refuses a different account.
 */

import { useCallback, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/Button';
import { CredentialRecoveryDialog } from '@/features/authFiles/components/CredentialRecoveryDialog';
import { getAuthFileIcon, getTypeLabel } from '@/features/authFiles/constants';
import { apiClient } from '@/services/api/client';
import type { ResolvedTheme } from '@/types';
import { accountLabel, type PoolAccount } from '../pool/accounts';
import { formatInstant } from '../pool/format';
import { isPoolProvider } from '../pool/types';
import styles from './LoginAttention.module.scss';

export interface LoginAttentionProps {
  accounts: readonly PoolAccount[];
  showEmails: boolean;
  nowMs: number;
  canAct: boolean;
  resolvedTheme: ResolvedTheme;
  /** Reload hub sources after a sign-in settles. */
  onRenewed?: () => void;
}

const URGENT = new Set(['expired', 'failing']);

export function LoginAttention(props: LoginAttentionProps) {
  const { accounts, showEmails, nowMs, canAct, resolvedTheme, onRenewed } = props;
  const { t, i18n } = useTranslation();
  const headingId = useId();
  const [target, setTarget] = useState<{ name: string; revision: number } | null>(null);
  const closeDialog = useCallback(() => setTarget(null), []);
  const when = (ms: number) => formatInstant(ms, nowMs, i18n.resolvedLanguage);

  const flagged = accounts
    // Pool providers only: the accounts this page shows and knows how to word.
    .filter((account) => account.login !== null && isPoolProvider(account.provider))
    .sort(
      (left, right) =>
        Number(URGENT.has(right.login!.reason)) - Number(URGENT.has(left.login!.reason)) ||
        (left.login!.endsAtMs ?? 0) - (right.login!.endsAtMs ?? 0)
    );
  // The dialog keeps working on the credential it opened for, even after it signs in and
  // drops out of `flagged`; a reconnect closes it (the dialog checks the revision too).
  const dialogFile =
    target && target.revision === apiClient.getConnectionRevision()
      ? accounts.find((account) => account.file.name === target.name)?.file
      : undefined;

  const reasonText = (account: PoolAccount): string => {
    const login = account.login!;
    if (login.reason === 'ending') {
      return login.endsAtMs !== null
        ? t('quota_management.login_ends_at', { time: when(login.endsAtMs) })
        : t('quota_management.login_ends_soon');
    }
    const lead =
      login.reason === 'failing'
        ? t('quota_management.login_renewal_failing')
        : t('quota_management.login_renewal_refused');
    const tail =
      login.servesUntilMs !== null
        ? t('quota_management.login_serves_until', { time: when(login.servesUntilMs) })
        : t('quota_management.login_not_serving');
    return `${lead} · ${tail}`;
  };

  const urgent = flagged.filter((account) => URGENT.has(account.login!.reason)).length;

  return (
    <>
      {flagged.length > 0 && (
        <section className={styles.panel} aria-labelledby={headingId}>
          <div className={styles.head}>
            <h2 id={headingId} className={styles.title}>
              {urgent > 0
                ? t('quota_management.login_attention_title', { count: urgent })
                : t('quota_management.login_attention_soon_title', { count: flagged.length })}
            </h2>
            <p className={styles.hint}>
              {t(
                // The 29-day lifetime is Claude's; other providers' logins have none known.
                flagged.some((account) => account.provider === 'claude')
                  ? 'quota_management.login_attention_hint'
                  : 'quota_management.login_attention_hint_general'
              )}
            </p>
          </div>
          <ul className={styles.list}>
            {flagged.map((account) => {
              const label = accountLabel(account.file, showEmails);
              const icon = getAuthFileIcon(account.provider, resolvedTheme);
              const isUrgent = URGENT.has(account.login!.reason);
              return (
                <li
                  key={account.key}
                  className={styles.item}
                  data-tone={isUrgent ? 'urgent' : 'soon'}
                >
                  <span className={styles.who}>
                    {icon && <img className={styles.icon} src={icon} alt="" aria-hidden="true" />}
                    <span
                      className={label.masked ? styles.masked : styles.label}
                      title={label.masked ? undefined : label.text}
                    >
                      {label.text}
                    </span>
                    <span className={styles.provider}>{getTypeLabel(t, account.provider)}</span>
                  </span>
                  <span className={styles.reason}>{reasonText(account)}</span>
                  <Button
                    size="sm"
                    variant={isUrgent ? 'primary' : 'secondary'}
                    disabled={!canAct}
                    aria-label={t(
                      isUrgent
                        ? 'quota_management.login_sign_in_again_for'
                        : 'quota_management.login_renew_for',
                      { account: label.text }
                    )}
                    onClick={() =>
                      setTarget({
                        name: account.file.name,
                        revision: apiClient.getConnectionRevision(),
                      })
                    }
                  >
                    {isUrgent
                      ? t('quota_management.login_sign_in_again')
                      : t('quota_management.login_renew')}
                  </Button>
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {target && dialogFile && canAct && (
        <CredentialRecoveryDialog
          key={target.name}
          file={dialogFile}
          revision={target.revision}
          onClose={closeDialog}
          onRefresh={() => onRenewed?.()}
        />
      )}
    </>
  );
}
