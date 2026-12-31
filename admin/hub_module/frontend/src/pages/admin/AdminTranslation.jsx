import { Navigate, useParams } from 'react-router-dom';

/**
 * Legacy translation config route superseded by the `penguintechinc.waddles.translate` bundle.
 */
function AdminTranslation() {
  const { communityId } = useParams();
  return <Navigate to={`/admin/${communityId}/settings/penguintechinc.waddles.translate`} replace />;
}

export default AdminTranslation;
