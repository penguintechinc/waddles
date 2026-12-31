import axios from 'axios';
import { apiClient } from '../lib/apiClient';

// Typed client for the generic bundle-admin gateway -- mirrors
// `hub_api/blueprints/v1/bundle_admin_gateway.py` (field names, casing,
// status codes). hub-api owns ALL validation; this module only moves data.

/** One admin tool the bundle manifest declares, and whether the caller may use it. */
export interface BundleAdminTool {
  name: string;
  kind: 'read' | 'action' | string;
  scope: string;
  permitted: boolean;
  targetAppId: string;
  inputSchema?: Record<string, unknown> | null;
  outputSchema?: Record<string, unknown> | null;
}

/** `GET .../admin-actions/<tool>` / `GET .../data/<view>` / member equivalents. */
export interface BundleToolResult {
  success: boolean;
  result: Record<string, unknown>;
  limit?: number | null;
  nextCursor?: string | null;
}

/** Member-facing metadata for `/community/:communityId/modules/:appId`. */
export interface UserPageMeta {
  title: string;
  description: string | null;
  icon: string | null;
  category: string | null;
}

/** One member-safe tool declared under `user_tools`. */
export interface UserTool {
  name: string;
  kind: 'read' | 'action' | string;
  description: string | null;
  targetAppId: string;
  inputSchema?: Record<string, unknown> | null;
  outputSchema?: Record<string, unknown> | null;
}

/** One summary entry returned by `GET .../member-modules`. */
export interface MemberModuleSummary {
  appId: string;
  version: string;
  title: string;
  description: string | null;
  icon: string | null;
  category: string | null;
  toolCount: number;
}

/** `GET .../bundles/<appId>/member`. */
export interface MemberDescriptor {
  success: boolean;
  appId: string;
  version: string;
  userPage: UserPageMeta | null;
  publicConfig: Record<string, unknown>;
  tools: UserTool[];
}

export interface DataViewParams {
  limit?: number;
  cursor?: string | null;
  args?: Record<string, unknown>;
}

/** `GET .../admin` -- the bundle's declared config schema + admin tools. */
export interface BundleDescriptor {
  success: boolean;
  appId: string;
  version: string;
  configSchema: Record<string, unknown> | null;
  tools: BundleAdminTool[];
}

/** `GET/PUT .../config` -- latest saved config; `version` 0 means never saved. */
export interface BundleConfig {
  success: boolean;
  appId: string;
  version: number;
  config: Record<string, unknown>;
  updatedBy: number | null;
  createdAt: string | null;
}

/** One saved config version (metadata only). */
export interface BundleConfigHistoryEntry {
  version: number;
  updatedBy: number | null;
  createdAt: string | null;
}

/** One value-free schema violation hub-api reports on a 422 (`$.a.b` JSON path + rule). */
export interface ConfigFieldError {
  path: string;
  rule: string;
}

/** Normalized gateway failure: HTTP status + hub-api error code + optional details. */
export class BundleAdminError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown> | undefined;

  /** Wraps one non-2xx gateway response so the UI can branch on status/code. */
  constructor(status: number, code: string, message: string, details?: Record<string, unknown>) {
    super(message);
    this.name = 'BundleAdminError';
    this.status = status;
    this.code = code;
    this.details = details;
  }

  /** The 422 `{path, rule}` list, or an empty list for any other failure. */
  get fieldErrors(): ConfigFieldError[] {
    const errors = this.details?.errors;
    return Array.isArray(errors) ? (errors as ConfigFieldError[]) : [];
  }
}

/** Error code hub-api returns when a bundle declares no `community_config_schema`. */
export const NO_CONFIG_CODE = 'bundle_has_no_config';

interface ErrorEnvelope {
  error?: { message?: string; code?: string; details?: Record<string, unknown> };
}

/** Rethrows an axios failure as a `BundleAdminError`; anything else propagates unchanged. */
function rethrow(err: unknown): never {
  if (axios.isAxiosError(err) && err.response) {
    const body = (err.response.data ?? {}) as ErrorEnvelope;
    throw new BundleAdminError(
      err.response.status,
      body.error?.code ?? `ERROR_${err.response.status}`,
      body.error?.message ?? err.message,
      body.error?.details,
    );
  }
  throw err;
}

const base = (communityId: string, appId: string) =>
  `/api/v1/apps/community/${communityId}/bundles/${encodeURIComponent(appId)}`;

export const bundleAdminApi = {
  /** `GET .../admin` -- community moderator+. */
  descriptor: (communityId: string, appId: string) =>
    apiClient
      .get<BundleDescriptor>(`${base(communityId, appId)}/admin`)
      .then((res) => res.data)
      .catch(rethrow),

  /** `GET .../config` -- community moderator+; 404 `bundle_has_no_config` when schema-less. */
  getConfig: (communityId: string, appId: string) =>
    apiClient
      .get<BundleConfig>(`${base(communityId, appId)}/config`)
      .then((res) => res.data)
      .catch(rethrow),

  /** `PUT .../config` -- community admin; 409 on a stale `expectedVersion`, 422 on schema errors. */
  saveConfig: (communityId: string, appId: string, config: Record<string, unknown>, expectedVersion: number) =>
    apiClient
      .put<BundleConfig>(`${base(communityId, appId)}/config`, { config, expectedVersion })
      .then((res) => res.data)
      .catch(rethrow),

  /** `GET .../config/history` -- newest first, metadata only. */
  history: (communityId: string, appId: string, limit = 20) =>
    apiClient
      .get<{ success: boolean; versions: BundleConfigHistoryEntry[] }>(
        `${base(communityId, appId)}/config/history`,
        { params: { limit } },
      )
      .then((res) => res.data.versions)
      .catch(rethrow),

  /** `POST .../admin-actions/<tool>` -- invokes a manifest-declared admin action tool. */
  invokeAdminAction: (
    communityId: string,
    appId: string,
    toolName: string,
    args: Record<string, unknown> = {},
  ) =>
    apiClient
      .post<BundleToolResult>(
        `${base(communityId, appId)}/admin-actions/${encodeURIComponent(toolName)}`,
        { args },
      )
      .then((res) => res.data)
      .catch(rethrow),

  /** `GET .../data/<view>` -- invokes a manifest-declared read data view with optional paging/filter args. */
  fetchAdminData: (
    communityId: string,
    appId: string,
    viewName: string,
    params: DataViewParams = {},
  ) => {
    const query: Record<string, string | number> = {};
    if (params.limit !== undefined) query.limit = params.limit;
    if (params.cursor) query.cursor = params.cursor;
    if (params.args && Object.keys(params.args).length > 0) {
      query.args = JSON.stringify(params.args);
    }
    return apiClient
      .get<BundleToolResult>(
        `${base(communityId, appId)}/data/${encodeURIComponent(viewName)}`,
        { params: query },
      )
      .then((res) => res.data)
      .catch(rethrow);
  },

  /** `GET /api/v1/apps/community/<id>/member-modules` -- lists activated bundles exposing user pages/tools. */
  listMemberModules: (communityId: string) =>
    apiClient
      .get<{ success: boolean; modules: MemberModuleSummary[] }>(
        `/api/v1/apps/community/${communityId}/member-modules`,
      )
      .then((res) => res.data.modules)
      .catch(rethrow),

  /** `GET .../bundles/<appId>/member` -- member descriptor (`userPage`, `publicConfig`, `tools`). */
  memberDescriptor: (communityId: string, appId: string) =>
    apiClient
      .get<MemberDescriptor>(`${base(communityId, appId)}/member`)
      .then((res) => res.data)
      .catch(rethrow),

  /** `GET .../member/data/<view>` -- invokes a member-safe read tool. */
  fetchMemberData: (
    communityId: string,
    appId: string,
    viewName: string,
    params: DataViewParams = {},
  ) => {
    const query: Record<string, string | number> = {};
    if (params.limit !== undefined) query.limit = params.limit;
    if (params.cursor) query.cursor = params.cursor;
    if (params.args && Object.keys(params.args).length > 0) {
      query.args = JSON.stringify(params.args);
    }
    return apiClient
      .get<BundleToolResult>(
        `${base(communityId, appId)}/member/data/${encodeURIComponent(viewName)}`,
        { params: query },
      )
      .then((res) => res.data)
      .catch(rethrow);
  },

  /** `POST .../member/actions/<tool>` -- invokes a member-safe action tool. */
  invokeMemberAction: (
    communityId: string,
    appId: string,
    toolName: string,
    args: Record<string, unknown> = {},
  ) =>
    apiClient
      .post<BundleToolResult>(
        `${base(communityId, appId)}/member/actions/${encodeURIComponent(toolName)}`,
        { args },
      )
      .then((res) => res.data)
      .catch(rethrow),
};

export const invokeBundleAdminAction = (
  communityId: string,
  appId: string,
  toolName: string,
  args: Record<string, unknown> = {},
) => bundleAdminApi.invokeAdminAction(communityId, appId, toolName, args);

export const fetchBundleAdminData = (
  communityId: string,
  appId: string,
  viewName: string,
  params: DataViewParams = {},
) => bundleAdminApi.fetchAdminData(communityId, appId, viewName, params);
