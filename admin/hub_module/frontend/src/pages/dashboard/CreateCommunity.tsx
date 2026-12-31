import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import CommunityForm from '../../components/CommunityForm';
import { Alert } from '../../components/ui';
import { getErrorMessage } from '../../components/ui/errors';
import { useAuthView } from '../../contexts/authView';
import { communityKeys } from '../../hooks/useMyCommunities';
import { createCommunity, toCreatePayload } from '../../services/communityAdminApi';

/** Create-community page: super admins use the platform route, everyone else the self-service route. */
export default function CreateCommunity() {
  const navigate = useNavigate();
  const { isSuperAdmin, canCreateCommunity } = useAuthView();
  const queryClient = useQueryClient();
  const create = useMutation({
    mutationFn: (raw: unknown) => createCommunity(toCreatePayload(raw, isSuperAdmin), isSuperAdmin),
    onSuccess: async (community) => {
      // The creator is now a member (owner role): refetch "my communities" instead of serving the
      // 5-minute-stale list that does not contain the new community yet.
      await queryClient.invalidateQueries({ queryKey: communityKeys.mine });
      navigate(`/dashboard/community/${community.id}`);
    },
  });

  return (
    <>
      {!isSuperAdmin && canCreateCommunity === false && (
        <div className="max-w-2xl mx-auto px-4 pt-6" data-testid="community-create-notice">
          <Alert tone="warning">
            Community creation requires a verified account (verified email or linked OAuth/SSO account) or may be disabled by your tenant administrator.
          </Alert>
        </div>
      )}
      <CommunityForm
        onSubmit={async (formData: unknown) => {
          await create.mutateAsync(formData).catch(() => undefined);
        }}
        saving={create.isPending}
        error={create.isError ? getErrorMessage(create.error, 'Failed to create community') : null}
        showOwnerFields={isSuperAdmin}
        backLink={isSuperAdmin ? '/superadmin/communities' : '/dashboard'}
      />
    </>
  );
}
