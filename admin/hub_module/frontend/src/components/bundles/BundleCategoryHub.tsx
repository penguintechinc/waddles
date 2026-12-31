import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { PuzzlePieceIcon } from '@heroicons/react/24/outline';
import { useParams } from 'react-router-dom';
import { useCommunityScopes } from '../../hooks/useCommunityScopes';
import { COMMUNITY_SCOPES } from '../../lib/communityScopes';
import { parseCommunityId } from '../../lib/communityId';
import { bundleActivationApi } from '../../services/bundleActivationApi';
import BundleSettingsPanel from './BundleSettingsPanel';
import { bundleName, describeError } from './settingsHelpers';

export interface CategoryBundleEntry {
  appId: string;
  description: string;
}

interface Props {
  title: string;
  subtitle: string;
  testId: string;
  bundles: CategoryBundleEntry[];
}

/**
 * Shared category hub for bundle-backed admin views (Giveaways, Games).
 * Displays activation state for each curated bundle, one-click activation (honouring
 * dangerous access-grant acknowledgements), and inline `BundleSettingsPanel`.
 */
export default function BundleCategoryHub({ title, subtitle, testId, bundles }: Props) {
  const { communityId: cidParam } = useParams<{ communityId: string }>();
  const communityId = parseCommunityId(cidParam) ?? '';
  const qc = useQueryClient();
  const { has, hasAny } = useCommunityScopes(communityId);
  const canEdit = has(COMMUNITY_SCOPES.bundlesAdmin);
  const canView = hasAny(COMMUNITY_SCOPES.bundlesModerate, COMMUNITY_SCOPES.bundlesAdmin);

  const [selectedAppId, setSelectedAppId] = useState<string | null>(null);
  const [activateError, setActivateError] = useState<string | null>(null);

  const listQuery = useQuery({
    queryKey: ['community-bundle-activations', communityId],
    queryFn: () => bundleActivationApi.list(communityId),
    enabled: communityId !== '',
    retry: false,
  });

  const activeById = new Map((listQuery.data ?? []).map((b) => [b.appId, b]));

  const activate = useMutation({
    mutationFn: async (appId: string) => {
      const grants = await bundleActivationApi.accessGrants(communityId, appId);
      const ack = grants.dangerousIds ?? [];
      return bundleActivationApi.activate(communityId, appId, ack);
    },
    onMutate: () => setActivateError(null),
    onSuccess: async (_res, appId) => {
      await qc.invalidateQueries({ queryKey: ['community-bundle-activations', communityId] });
      setSelectedAppId(appId);
    },
    onError: (err) => setActivateError(describeError(err)),
  });

  return (
    <div className="space-y-6" data-testid={testId}>
      <header>
        <h1 className="page-title">{title}</h1>
        <p className="page-subtitle">{subtitle}</p>
      </header>

      {communityId === '' && (
        <p role="alert" className="text-danger-fg">
          Select a valid community to manage these modules.
        </p>
      )}
      {listQuery.isError && (
        <p role="alert" className="text-danger-fg">
          {describeError(listQuery.error)}
        </p>
      )}
      {activateError && (
        <p role="alert" className="text-danger-fg">
          {activateError}
        </p>
      )}

      {selectedAppId && communityId !== '' && (
        <BundleSettingsPanel
          key={selectedAppId}
          communityId={communityId}
          appId={selectedAppId}
          canEdit={canEdit}
          onClose={() => setSelectedAppId(null)}
        />
      )}

      <ul className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3" aria-label={title}>
        {bundles.map((entry) => {
          const active = activeById.get(entry.appId);
          const isActivating = activate.isPending && activate.variables === entry.appId;
          return (
            <li
              key={entry.appId}
              data-testid={`category-bundle-${entry.appId}`}
              className="card flex flex-col justify-between gap-3 p-4"
            >
              <div className="flex items-start gap-3">
                <PuzzlePieceIcon className="h-7 w-7 shrink-0 text-gold-400" aria-hidden="true" />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="section-title truncate">{bundleName(entry.appId)}</h2>
                    <span
                      className={`rounded px-2 py-0.5 text-xs ${
                        active
                          ? 'bg-emerald-900/40 text-emerald-300'
                          : 'bg-surface-raised text-fg-muted'
                      }`}
                    >
                      {active ? `Active${active.version ? ` v${active.version}` : ''}` : 'Inactive'}
                    </span>
                  </div>
                  <p className="mt-1 text-xs text-fg-muted">{entry.appId}</p>
                  <p className="mt-2 text-sm text-fg-secondary">{entry.description}</p>
                </div>
              </div>

              <div className="flex flex-wrap gap-2">
                {active ? (
                  <button
                    type="button"
                    onClick={() => setSelectedAppId(entry.appId)}
                    disabled={!canView}
                    data-testid={`configure-${entry.appId}`}
                    className="btn btn-primary text-xs"
                  >
                    Configure
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={() => activate.mutate(entry.appId)}
                    disabled={!canEdit || communityId === '' || isActivating}
                    data-testid={`activate-${entry.appId}`}
                    className="btn btn-secondary text-xs"
                  >
                    {isActivating ? 'Activating…' : 'Activate'}
                  </button>
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
