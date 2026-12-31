import type { ReactNode } from 'react';
import { EmptyState } from './EmptyState';

export interface UpgradeNoticeProps {
  /** Human name of the gated feature, e.g. "Polls". Used when the server sent no message. */
  feature: string;
  /** The API's own 402 message, when it sent one. Presentation only; never parsed for logic. */
  serverMessage?: string | undefined;
  /** Optional next step (a link to plan/allocation settings); omitted when none applies. */
  action?: ReactNode;
  className?: string;
}

/**
 * The one friendly "Upgrade to Premium" state shown wherever hub-api answers a licensed-feature 402
 * (`error.code === 'FEATURE_NOT_ENABLED'`). A gated widget or page renders this instead of an error
 * or a blank/broken panel; the server stays the only authority on what is gated.
 */
export function UpgradeNotice({ feature, serverMessage, action, className }: UpgradeNoticeProps) {
  return (
    <div data-testid="panel-upgrade" data-feature={feature}>
      <EmptyState
        title="Upgrade to Premium for this feature"
        description={serverMessage ?? `${feature} is not included in this community's current plan.`}
        testId="upgrade-notice"
        {...(action ? { action } : {})}
        {...(className ? { className } : {})}
      />
    </div>
  );
}

/** True when a thrown request error is a licensed-feature 402 (status only; the body is never parsed). */
export function isLicensedFeatureError(error: unknown): boolean {
  if (typeof error !== 'object' || error === null) return false;
  const response = (error as { response?: unknown }).response;
  return typeof response === 'object' && response !== null && (response as { status?: unknown }).status === 402;
}

export interface FeatureDisabledNoticeProps {
  /** Human name of the disabled feature, e.g. "Loyalty". */
  feature: string;
  /** Optional server message (e.g. from `error.message`). */
  serverMessage?: string | undefined;
  className?: string;
}

/**
 * Shown when hub-api answers HTTP 403 with `error.code === 'FEATURE_DISABLED'` (flag OFF for this
 * deployment/environment, distinct from a paid-tier 402 upsell).
 */
export function FeatureDisabledNotice({ feature, serverMessage, className }: FeatureDisabledNoticeProps) {
  return (
    <div data-testid="panel-feature-disabled" data-feature={feature}>
      <EmptyState
        title={`${feature} is currently disabled for this deployment`}
        description={
          serverMessage ??
          `${feature} is turned off in this environment. Contact your administrator to enable it.`
        }
        testId="feature-disabled-notice"
        {...(className ? { className } : {})}
      />
    </div>
  );
}

/** True when a thrown request error is HTTP 403 with `error.code === 'FEATURE_DISABLED'`. */
export function isFeatureDisabledError(error: unknown): boolean {
  if (typeof error !== 'object' || error === null) return false;
  const response = (error as { response?: unknown }).response;
  if (typeof response !== 'object' || response === null) return false;
  if ((response as { status?: unknown }).status !== 403) return false;
  const data = (response as { data?: unknown }).data;
  if (typeof data !== 'object' || data === null) return false;
  const errObj = (data as { error?: unknown }).error;
  const code =
    typeof errObj === 'object' && errObj !== null
      ? (errObj as { code?: unknown }).code
      : (data as { code?: unknown }).code;
  return code === 'FEATURE_DISABLED';
}
