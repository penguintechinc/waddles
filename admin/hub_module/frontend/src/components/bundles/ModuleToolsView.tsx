import { useMemo, useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import BundleSettingsForm from './BundleSettingsForm';
import { describeError } from './settingsHelpers';
import { BundleAdminError, type BundleToolResult, type DataViewParams } from '../../services/bundleAdminApi';

export interface GenericToolDef {
  name: string;
  kind: string;
  description?: string | null;
  scope?: string;
  permitted?: boolean;
  targetAppId: string;
  inputSchema?: Record<string, unknown> | null;
  outputSchema?: Record<string, unknown> | null;
}

const EMPTY_SCHEMA: Record<string, unknown> = { type: 'object', properties: {} };

function humanize(name: string): string {
  return name.replace(/[._-]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

function extractRows(result: Record<string, unknown>): Array<Record<string, unknown>> | null {
  for (const key of ['entries', 'items', 'rows', 'requests', 'history', 'data']) {
    const val = result[key];
    if (Array.isArray(val) && (val.length === 0 || (typeof val[0] === 'object' && val[0] !== null))) {
      return val as Array<Record<string, unknown>>;
    }
  }
  return null;
}

function formatCell(val: unknown): string {
  if (val === null || val === undefined) return '—';
  if (typeof val === 'object') return JSON.stringify(val);
  return String(val);
}

interface DataViewCardProps {
  queryKeyPrefix: readonly unknown[];
  tool: GenericToolDef;
  fetchData: (viewName: string, params: DataViewParams) => Promise<BundleToolResult>;
}

/**
 * Renders one `kind: "read"` tool with filter inputs inferred from its JSON Schema,
 * a Refresh button, optional cursor pagination, and an automatic table/card view.
 */
export function DataViewCard({ queryKeyPrefix, tool, fetchData }: DataViewCardProps) {
  const permitted = tool.permitted !== false;
  const schemaProps = useMemo(() => {
    const props = tool.inputSchema?.properties;
    return props && typeof props === 'object' ? (props as Record<string, Record<string, unknown>>) : {};
  }, [tool.inputSchema]);

  const filterKeys = useMemo(
    () => Object.keys(schemaProps).filter((k) => k !== 'limit' && k !== 'cursor'),
    [schemaProps],
  );

  const [filterValues, setFilterValues] = useState<Record<string, string>>({});
  const [appliedArgs, setAppliedArgs] = useState<Record<string, unknown>>({});
  const [cursor, setCursor] = useState<string | null>(null);

  const hasLimit = 'limit' in schemaProps;
  const query = useQuery({
    queryKey: [...queryKeyPrefix, 'data', tool.name, appliedArgs, cursor],
    queryFn: () =>
      fetchData(tool.name, {
        ...(hasLimit ? { limit: 25 } : {}),
        ...(cursor ? { cursor } : {}),
        args: appliedArgs,
      }),
    enabled: permitted,
    retry: false,
  });

  const applyFilters = () => {
    const next: Record<string, unknown> = {};
    for (const key of filterKeys) {
      const raw = filterValues[key]?.trim();
      if (!raw) continue;
      const propType = schemaProps[key]?.type;
      if (propType === 'integer' || propType === 'number') {
        const parsed = Number(raw);
        if (!Number.isNaN(parsed)) next[key] = parsed;
      } else if (propType === 'boolean') {
        next[key] = raw === 'true';
      } else {
        next[key] = raw;
      }
    }
    setCursor(null);
    setAppliedArgs(next);
  };

  const rows = query.data ? extractRows(query.data.result) : null;
  const columns =
    rows && rows.length > 0 ? Array.from(new Set(rows.flatMap((r) => Object.keys(r)))) : [];

  return (
    <div
      className="rounded-lg border border-line bg-surface-raised/40 p-4"
      data-testid={`data-view-${tool.name}`}
    >
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-fg">{humanize(tool.name)}</h3>
          {tool.description && <p className="text-xs text-fg-muted">{tool.description}</p>}
          {tool.scope && <p className="text-xs text-fg-muted">Scope: {tool.scope}</p>}
        </div>
        {permitted && (
          <button
            type="button"
            onClick={() => void query.refetch()}
            disabled={query.isFetching}
            className="btn btn-secondary text-xs"
          >
            {query.isFetching ? 'Refreshing…' : 'Refresh'}
          </button>
        )}
      </div>

      {!permitted && (
        <p className="text-xs text-fg-muted">
          You do not have permission ({tool.scope}) to view this data.
        </p>
      )}

      {permitted && filterKeys.length > 0 && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            applyFilters();
          }}
          className="mb-3 flex flex-wrap items-end gap-2"
        >
          {filterKeys.map((key) => {
            const prop = schemaProps[key] ?? {};
            const enumVals = Array.isArray(prop.enum) ? (prop.enum as string[]) : null;
            const inputId = `filter-${tool.name}-${key}`;
            return (
              <div key={key} className="min-w-[140px]">
                <label htmlFor={inputId} className="mb-1 block text-xs text-fg-muted">
                  {typeof prop.title === 'string' ? prop.title : humanize(key)}
                </label>
                {enumVals ? (
                  <select
                    id={inputId}
                    value={filterValues[key] ?? ''}
                    onChange={(e) => setFilterValues((prev) => ({ ...prev, [key]: e.target.value }))}
                    className="w-full rounded border border-line bg-surface px-2 py-1 text-xs text-fg"
                  >
                    <option value="">All</option>
                    {enumVals.map((v) => (
                      <option key={v} value={v}>
                        {v}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    id={inputId}
                    type={prop.type === 'integer' || prop.type === 'number' ? 'number' : 'text'}
                    value={filterValues[key] ?? ''}
                    onChange={(e) => setFilterValues((prev) => ({ ...prev, [key]: e.target.value }))}
                    className="w-full rounded border border-line bg-surface px-2 py-1 text-xs text-fg"
                  />
                )}
              </div>
            );
          })}
          <button type="submit" className="btn btn-secondary text-xs">
            Apply
          </button>
        </form>
      )}

      {permitted && query.isLoading && <p className="text-xs text-fg-muted">Loading data…</p>}
      {permitted && query.isError && (
        <p role="alert" className="text-xs text-red-300">
          {describeError(query.error)}
        </p>
      )}

      {permitted && query.data && rows !== null && (
        rows.length === 0 ? (
          <p className="text-xs text-fg-muted">No entries found.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-line text-fg-muted">
                  {columns.map((col) => (
                    <th key={col} className="px-2 py-1.5 font-medium">
                      {humanize(col)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row, idx) => (
                  <tr key={idx} className="border-b border-line/50">
                    {columns.map((col) => (
                      <td key={col} className="px-2 py-1.5 text-fg">
                        {formatCell(row[col])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      )}

      {permitted && query.data && rows === null && (
        <dl className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          {Object.entries(query.data.result).map(([k, v]) => (
            <div key={k} className="rounded border border-line/60 bg-surface p-2 text-xs">
              <dt className="text-fg-muted">{humanize(k)}</dt>
              <dd className="mt-0.5 break-all text-fg">{formatCell(v)}</dd>
            </div>
          ))}
        </dl>
      )}

      {permitted && query.data?.nextCursor && (
        <div className="mt-3 flex justify-end">
          <button
            type="button"
            onClick={() => setCursor(query.data.nextCursor ?? null)}
            className="btn btn-secondary text-xs"
          >
            Next page
          </button>
        </div>
      )}
    </div>
  );
}

interface ActionFormCardProps {
  tool: GenericToolDef;
  invokeAction: (toolName: string, args: Record<string, unknown>) => Promise<BundleToolResult>;
}

/**
 * Renders one `kind: "action"` tool as an `@rjsf/core` form derived from its input schema,
 * with execute button and structured result/error feedback.
 */
export function ActionFormCard({ tool, invokeAction }: ActionFormCardProps) {
  const permitted = tool.permitted !== false;
  const schema = tool.inputSchema ?? EMPTY_SCHEMA;
  const [formData, setFormData] = useState<Record<string, unknown>>({});

  const execute = useMutation({
    mutationFn: (args: Record<string, unknown>) => invokeAction(tool.name, args),
  });

  const fieldErrors =
    execute.error instanceof BundleAdminError && execute.error.status === 422
      ? execute.error.fieldErrors
      : [];

  return (
    <div
      className="rounded-lg border border-line bg-surface-raised/40 p-4"
      data-testid={`action-form-${tool.name}`}
    >
      <div className="mb-3">
        <h3 className="text-sm font-semibold text-fg">{humanize(tool.name)}</h3>
        {tool.description && <p className="text-xs text-fg-muted">{tool.description}</p>}
        {tool.scope && <p className="text-xs text-fg-muted">Scope: {tool.scope}</p>}
      </div>

      {!permitted ? (
        <p className="text-xs text-fg-muted">
          You do not have permission ({tool.scope}) to run this action.
        </p>
      ) : (
        <BundleSettingsForm
          schema={schema}
          value={formData}
          readOnly={false}
          serverErrors={fieldErrors}
          onChange={setFormData}
          onSubmit={(args) => execute.mutate(args)}
        >
          <div className="mt-3">
            <button type="submit" disabled={execute.isPending} className="btn btn-primary text-xs">
              {execute.isPending ? 'Running…' : 'Execute'}
            </button>
          </div>
        </BundleSettingsForm>
      )}

      {execute.isError && (
        <p role="alert" className="mt-3 text-xs text-red-300">
          {describeError(execute.error)}
        </p>
      )}

      {execute.isSuccess && (
        <div role="status" className="mt-3 rounded border border-emerald-600/50 bg-emerald-950/30 p-2 text-xs text-emerald-200">
          <p className="font-medium">Action succeeded.</p>
          <pre className="mt-1 overflow-x-auto whitespace-pre-wrap break-all">
            {JSON.stringify(execute.data.result, null, 2)}
          </pre>
        </div>
      )}
    </div>
  );
}
