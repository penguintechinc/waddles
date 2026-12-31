import BundleCategoryHub from '../../components/bundles/BundleCategoryHub';

const GIVEAWAY_BUNDLES = [
  {
    appId: 'penguintechinc.waddles.giveaway',
    description: 'Timed open-entry giveaways with !giveaway start, enter, draw, and cancel.',
  },
  {
    appId: 'penguintechinc.waddles.keywordgiveaway',
    description: 'Keyword-triggered giveaways (!kgiveaway) with configurable default keyword.',
  },
  {
    appId: 'penguintechinc.waddles.raffle',
    description: 'Moderator-managed raffles (!raffle open, close, draw) and ticket rules.',
  },
];

function LoyaltyGiveaways() {
  return (
    <BundleCategoryHub
      title="Loyalty Giveaways"
      subtitle="Activate and configure giveaway and raffle modules for this community."
      testId="loyalty-giveaways-hub"
      bundles={GIVEAWAY_BUNDLES}
    />
  );
}

export default LoyaltyGiveaways;
