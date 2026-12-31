import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';
import { PuzzlePieceIcon } from '@heroicons/react/24/outline';
import { ActionFormCard, DataViewCard } from '../../components/bundles/ModuleToolsView';
import { bundleName, describeError } from '../../components/bundles/settingsHelpers';
import { parseCommunityId } from '../../lib/communityId';
import { bundleAdminApi } from '../../services/bundleAdminApi';

/**
 * Standardized community member module page:
 * - `/community/:communityId/modules`: lists activated bundles exposing `user_page` / `user_tools`.
 * - `/community/:communityId/modules/:appId`: renders the module's header, public config,
 *   member-safe read data views, and member-safe action forms uniformly for any bundle.
 */
export default function CommunityModulePage() {
  const { communityId: cidParam, appId } = useParams<{ communityId: string; appId?: string }>();
  const communityId = parseCommunityId(cidParam) ?? '';

  const modulesQuery = useQuery({
    queryKey: ['member-modules', communityId],
    queryFn: () => bundleAdminApi.listMemberModules(communityId),
    enabled: communityId !== '' && !appId,
    retry: false,
  });

  const descriptorQuery = useQuery({
    queryKey: ['member-module-descriptor', communityId, appId],
    queryFn: () => bundleAdminApi.memberDescriptor(communityId, appId ?? ''),
    enabled: communityId !== '' && Boolean(appId),
    retry: false,
  });

  const readTools = useMemo(
    () => (descriptorQuery.data?.tools ?? []).filter((t) => t.kind === 'read'),
    [descriptorQuery.data?.tools],
  );
  const actionTools = useMemo(
    () => (descriptorQuery.data?.tools ?? []).filter((t) => t.kind === 'action'),
    [descriptorQuery.data?.tools],
  );

  if (communityId === '') {
    return (
      <p role="alert" className="text-danger-fg">
        Invalid community identifier.
      </p>
    );
  }

  if (!appId) {
    const modules = modulesQuery.data ?? [];
    return (
      <div className="space-y-6" data-testid="community-modules-index">
        <header>
          <h1 className="page-title">Modules</h1>
          <p className="page-subtitle">Interactive community modules enabled for members.</p>
        </header>

        {modulesQuery.isLoading && <p className="text-fg-muted">Loading modules…</p>}
        {modulesQuery.isError && (
          <p role="alert" className="text-danger-fg">
            {describeError(modulesQuery.error)}
          </p>
        )}
        {modulesQuery.isSuccess && modules.length === 0 && (
          <p className="text-fg-muted">No member modules are currently active in this community.</p>
        )}

        <ul className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {modules.map((mod) => (
            <li key={mod.appId}>
              <Link
                to={`/community/${cidParam}/modules/${encodeURIComponent(mod.appId)}`}
                data-testid={`member-module-card-${mod.appId}`}
                className="card card-interactive flex h-full items-start gap-3 p-4"
              >
                <PuzzlePieceIcon className="h-7 w-7 shrink-0 text-gold-400" aria-hidden="true" />
                <span className="min-w-0 flex-1">
                  <span className="section-title block truncate">{mod.title}</span>
                  {mod.category && (
                    <span className="mt-0.5 inline-block rounded bg-surface-raised px-2 py-0.5 text-xs text-fg-secondary">
                      {mod.category}
                    </span>
                  )}
                  {mod.description && (
                    <span className="mt-2 block text-sm text-fg-secondary">{mod.description}</span>
                  )}
                  <span className="mt-2 block text-xs text-fg-muted">
                    {mod.toolCount} {mod.toolCount === 1 ? 'tool' : 'tools'} · v{mod.version}
                  </span>
                </span>
              </Link>
            </li>
          ))}
        </ul>
      </div>
    );
  }

  const descriptor = descriptorQuery.data;
  const pageTitle = descriptor?.userPage?.title ?? bundleName(appId);
  const publicEntries = Object.entries(descriptor?.publicConfig ?? {});

  return (
    <div className="space-y-6" data-testid="community-module-page">
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <Link
            to={`/community/${cidParam}/modules`}
            className="text-xs text-fg-muted hover:text-fg"
          >
            ← All modules
          </Link>
          <h1 className="page-title mt-1">{pageTitle}</h1>
          {descriptor?.userPage?.description && (
            <p className="page-subtitle">{descriptor.userPage.description}</p>
          )}
          <p className="mt-1 text-xs text-fg-muted">
            {appId}
            {descriptor?.version ? ` · v${descriptor.version}` : ''}
          </p>
        </div>
      </header>

      {descriptorQuery.isLoading && <p className="text-fg-muted">Loading module…</p>}
      {descriptorQuery.isError && (
        <p role="alert" className="text-danger-fg">
          {describeError(descriptorQuery.error)}
        </p>
      )}

      {publicEntries.length > 0 && (
        <section className="card p-4" aria-label="Module configuration">
          <h2 className="mb-2 text-sm font-semibold text-fg">Overview</h2>
          <dl className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            {publicEntries.map(([key, value]) => (
              <div key={key} className="rounded border border-line/60 bg-surface-raised/30 p-2 text-xs">
                <dt className="text-fg-muted">{key.replace(/_/g, ' ')}</dt>
                <dd className="mt-0.5 font-medium text-fg">{String(value)}</dd>
              </div>
            ))}
          </dl>
        </section>
      )}

      {readTools.length > 0 && (
        <section className="space-y-4" aria-label="Data views">
          <h2 className="text-base font-semibold text-fg">Views</h2>
          {readTools.map((tool) => (
            <DataViewCard
              key={tool.name}
              queryKeyPrefix={['member-module', communityId, appId]}
              tool={tool}
              fetchData={(viewName, params) =>
                bundleAdminApi.fetchMemberData(communityId, appId, viewName, params)
              }
            />
          ))}
        </section>
      )}

      {actionTools.length > 0 && (
        <section className="space-y-4" aria-label="Member actions">
          <h2 className="text-base font-semibold text-fg">Actions</h2>
          {actionTools.map((tool) => (
            <ActionFormCard
              key={tool.name}
              tool={tool}
              invokeAction={(toolName, args) =>
                bundleAdminApi.invokeMemberAction(communityId, appId, toolName, args)
              }
            />
          ))}
        </section>
      )}

      {descriptor && readTools.length === 0 && actionTools.length === 0 && (
        <p className="text-fg-muted">This module does not expose any interactive member tools.</p>
      )}
    </div>
  );
}
