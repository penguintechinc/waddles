import { apiClient } from '../lib/apiClient';
import {
  expectRecord,
  isRecord,
  readArray,
  readBool,
  readOptNumber,
  readOptString,
  readString,
} from '../lib/wire';

// Typed reads for the community dashboard's secondary panels, from served routes only:
//   GET /api/v1/communities/:id/streams            (live streams, camelCase DTO)
//   GET /api/v1/communities/:id/announcements      (published member announcements, UUID id)
//   GET /api/v1/public/communities/:id/profile     (banner, aboutExtended, socials, links)
//   GET /api/v1/community/:id/interact/channels    (active forum channels for quick composer)
//   POST /api/v1/community/:id/interact/forum/:channelId/posts

export interface LiveStream {
  entityId: string;
  platform: string;
  channelName: string;
  title: string;
  game: string;
  thumbnailUrl: string;
  viewerCount: number;
}

export interface Announcement {
  id: string;
  title: string;
  content: string;
  type: string;
  isPinned: boolean;
  createdByName: string | null;
  createdAt: string | null;
  publishedAt: string | null;
}

export interface CommunityProfile {
  id: string;
  name: string;
  displayName: string;
  description: string | null;
  aboutExtended: string | null;
  socialLinks: Record<string, string>;
  websiteUrl: string | null;
  discordInviteUrl: string | null;
  platform: string | null;
  memberCount: number;
  logoUrl: string | null;
  bannerUrl: string | null;
  createdAt: string | null;
  restricted: boolean;
}

export interface ForumChannelSummary {
  id: string;
  name: string;
  description: string;
  channelType: string;
  isActive: boolean;
}

export interface CreatedForumPost {
  id: string;
  title: string;
  createdAt: string | null;
}

/** Accept only http(s) URLs for externally rendered links (prevents javascript: XSS). */
export function safeExternalUrl(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.toString() : null;
  } catch {
    return null;
  }
}

function parseStream(raw: unknown): LiveStream {
  const row = expectRecord(raw, 'streams[]');
  return {
    entityId: readString(row, 'entityId', 'streams[]'),
    platform: readOptString(row, 'platform') ?? '',
    channelName: readOptString(row, 'channelName') ?? 'Unknown channel',
    title: readOptString(row, 'title') ?? '',
    game: readOptString(row, 'game') ?? '',
    thumbnailUrl: readOptString(row, 'thumbnailUrl') ?? '',
    viewerCount: readOptNumber(row, 'viewerCount') ?? 0,
  };
}

function parseAnnouncement(raw: unknown): Announcement {
  const row = expectRecord(raw, 'announcements[]');
  return {
    id: readString(row, 'id', 'announcements[]'),
    title: readString(row, 'title', 'announcements[]'),
    content: readOptString(row, 'content') ?? '',
    type: readOptString(row, 'announcement_type') ?? 'general',
    isPinned: readBool(row, 'is_pinned'),
    createdByName: readOptString(row, 'created_by_name'),
    createdAt: readOptString(row, 'created_at'),
    publishedAt: readOptString(row, 'published_at'),
  };
}

function parseSocialLinks(raw: unknown): Record<string, string> {
  if (!isRecord(raw)) return {};
  const result: Record<string, string> = {};
  for (const [key, value] of Object.entries(raw)) {
    if (typeof value === 'string') {
      const safe = safeExternalUrl(value);
      if (safe) result[key] = safe;
    }
  }
  return result;
}

function parseCommunityProfile(raw: unknown): CommunityProfile {
  const row = expectRecord(raw, 'community profile');
  const name = readString(row, 'name', 'community profile');
  return {
    id: readString(row, 'id', 'community profile'),
    name,
    displayName: readOptString(row, 'displayName') ?? name,
    description: readOptString(row, 'description'),
    aboutExtended: readOptString(row, 'aboutExtended'),
    socialLinks: parseSocialLinks(row['socialLinks']),
    websiteUrl: safeExternalUrl(readOptString(row, 'websiteUrl')),
    discordInviteUrl: safeExternalUrl(readOptString(row, 'discordInviteUrl')),
    platform: readOptString(row, 'platform'),
    memberCount: readOptNumber(row, 'memberCount') ?? 0,
    logoUrl: readOptString(row, 'logoUrl'),
    bannerUrl: readOptString(row, 'bannerUrl'),
    createdAt: readOptString(row, 'createdAt'),
    restricted: readBool(row, 'restricted'),
  };
}

/** `GET /api/v1/communities/:id/streams`. */
export async function fetchLiveStreams(communityId: string): Promise<LiveStream[]> {
  const { data } = await apiClient.get<unknown>(`/api/v1/communities/${communityId}/streams`);
  return readArray(expectRecord(data, 'streams'), 'streams', 'streams').map(parseStream);
}

/** `GET /api/v1/communities/:id/announcements` -- published announcements accessible to all members. */
export async function fetchPublishedAnnouncements(communityId: string, limit: number): Promise<Announcement[]> {
  const { data } = await apiClient.get<unknown>(`/api/v1/communities/${communityId}/announcements`, {
    params: { limit },
  });
  return readArray(expectRecord(data, 'announcements'), 'data', 'announcements').map(parseAnnouncement);
}

/** `GET /api/v1/public/communities/:id/profile` -- banner, extended about, and social links. */
export async function fetchCommunityProfile(communityId: string): Promise<CommunityProfile> {
  const { data } = await apiClient.get<unknown>(`/api/v1/public/communities/${communityId}/profile`);
  const body = expectRecord(data, 'community profile');
  return parseCommunityProfile(body['community']);
}

/** `GET /api/v1/community/:id/interact/channels` filtered to active forum channels. */
export async function fetchForumChannels(communityId: string): Promise<ForumChannelSummary[]> {
  const { data } = await apiClient.get<unknown>(`/api/v1/community/${communityId}/interact/channels`);
  const body = expectRecord(data, 'interact channels');
  return readArray(body, 'channels', 'interact channels')
    .map((item) => {
      const row = expectRecord(item, 'channels[]');
      return {
        id: readString(row, 'id', 'channels[]'),
        name: readString(row, 'name', 'channels[]'),
        description: readOptString(row, 'description') ?? '',
        channelType: readOptString(row, 'channel_type') ?? 'chat',
        isActive: row['is_active'] !== false,
      };
    })
    .filter((ch) => ch.channelType === 'forum' && ch.isActive);
}

/** `POST /api/v1/community/:id/interact/forum/:channelId/posts` -- quick forum post from overview. */
export async function createQuickForumPost(
  communityId: string,
  channelId: string,
  input: { title: string; body: string },
): Promise<CreatedForumPost> {
  const { data } = await apiClient.post<unknown>(
    `/api/v1/community/${communityId}/interact/forum/${channelId}/posts`,
    { title: input.title, body: input.body },
  );
  const post = expectRecord(expectRecord(data, 'forum post')['post'], 'forum post.post');
  return {
    id: readString(post, 'id', 'forum post.post'),
    title: readString(post, 'title', 'forum post.post'),
    createdAt: readOptString(post, 'created_at'),
  };
}
