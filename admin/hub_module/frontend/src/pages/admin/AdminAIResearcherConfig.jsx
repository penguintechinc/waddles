import { Navigate, useParams } from 'react-router-dom';

/**
 * Legacy AI researcher config route superseded by the `penguintechinc.waddles.ai-teammates` bundle.
 */
function AdminAIResearcherConfig() {
  const { communityId } = useParams();
  return <Navigate to={`/admin/${communityId}/settings/penguintechinc.waddles.ai-teammates`} replace />;
}

export default AdminAIResearcherConfig;
