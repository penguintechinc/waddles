import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from '@tanstack/react-query';
import {
  changeMemberRole,
  fetchCommunityMembers,
  removeMember,
  type MemberPage,
  type MemberQuery,
} from '../services/communityMembersApi';
import { fetchCommunityRoles, type CommunityRoleOption } from '../services/communityRolesApi';
import {
  fetchCommunityProfile,
  fetchForumChannels,
  fetchLiveStreams,
  fetchPublishedAnnouncements,
  type Announcement,
  type CommunityProfile,
  type ForumChannelSummary,
  type LiveStream,
} from '../services/communityOverviewApi';
import { fetchRooms, type CallRoom } from '../services/callsApi';
import { fetchReputationLeaderboard, type ReputationEntry } from '../services/reputationApi';

/** Query keys for the community panels (members, streams, announcements, reputation). */
export const panelKeys = {
  members: (communityId: string, query: MemberQuery) => ['community', communityId, 'members', query] as const,
  streams: (communityId: string) => ['community', communityId, 'streams'] as const,
  announcements: (communityId: string, limit: number) => ['community', communityId, 'announcements', limit] as const,
  profile: (communityId: string) => ['community', communityId, 'profile'] as const,
  forumChannels: (communityId: string) => ['community', communityId, 'forum-channels'] as const,
  voiceRooms: (communityId: string) => ['community', communityId, 'voice-rooms'] as const,
  reputation: (communityId: string, limit: number) => ['community', communityId, 'reputation-board', limit] as const,
};

/** Paged roster; keeps the previous page on screen while the next loads. `enabled` gates non-admins. */
export function useCommunityMembers(
  communityId: string,
  query: MemberQuery,
  enabled: boolean,
): UseQueryResult<MemberPage> {
  return useQuery({
    queryKey: panelKeys.members(communityId, query),
    queryFn: () => fetchCommunityMembers(communityId, query),
    placeholderData: keepPreviousData,
    enabled,
  });
}

/** The community's roles (role filter + change-role options). `enabled` gates callers without `community.members:view`. */
export function useCommunityRoles(communityId: string, enabled: boolean): UseQueryResult<CommunityRoleOption[]> {
  return useQuery({
    queryKey: ['community', communityId, 'roles'] as const,
    queryFn: () => fetchCommunityRoles(communityId),
    enabled,
  });
}

/** Changes one member's role, then refreshes the roster and role member counts. */
export function useChangeMemberRole(communityId: string): UseMutationResult<void, unknown, { userId: string; roleId: string }> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ userId, roleId }) => changeMemberRole(communityId, userId, roleId),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['community', communityId] }),
  });
}

/** Removes one member, then refreshes the roster and role member counts. */
export function useRemoveMember(communityId: string): UseMutationResult<void, unknown, string> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (userId: string) => removeMember(communityId, userId),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['community', communityId] }),
  });
}

/** Live streams for a community, refreshed on demand through `refetch`. */
export function useLiveStreams(communityId: string): UseQueryResult<LiveStream[]> {
  return useQuery({ queryKey: panelKeys.streams(communityId), queryFn: () => fetchLiveStreams(communityId) });
}

/** Published announcements for all active community members. */
export function useAnnouncements(communityId: string, limit: number, enabled = true): UseQueryResult<Announcement[]> {
  return useQuery({
    queryKey: panelKeys.announcements(communityId, limit),
    queryFn: () => fetchPublishedAnnouncements(communityId, limit),
    enabled,
    retry: false,
  });
}

/** Rich public profile (banner, extended about, website, Discord invite, social links). */
export function useCommunityProfile(communityId: string): UseQueryResult<CommunityProfile> {
  return useQuery({
    queryKey: panelKeys.profile(communityId),
    queryFn: () => fetchCommunityProfile(communityId),
    enabled: communityId !== '',
    retry: false,
  });
}

/** Active forum channels for the overview quick post composer (fails gracefully). */
export function useForumChannels(communityId: string): UseQueryResult<ForumChannelSummary[]> {
  return useQuery({
    queryKey: panelKeys.forumChannels(communityId),
    queryFn: () => fetchForumChannels(communityId),
    enabled: communityId !== '',
    retry: false,
  });
}

/** Active voice / Town Hall rooms (fails gracefully when RTC is disabled or forbidden). */
export function useActiveVoiceRooms(communityId: string): UseQueryResult<CallRoom[]> {
  return useQuery({
    queryKey: panelKeys.voiceRooms(communityId),
    queryFn: () => fetchRooms('member', communityId),
    enabled: communityId !== '',
    retry: false,
  });
}

/** Top reputation scorers (display names only). */
export function useReputationLeaderboard(communityId: string, limit: number): UseQueryResult<ReputationEntry[]> {
  return useQuery({
    queryKey: panelKeys.reputation(communityId, limit),
    queryFn: () => fetchReputationLeaderboard(communityId, limit),
  });
}
