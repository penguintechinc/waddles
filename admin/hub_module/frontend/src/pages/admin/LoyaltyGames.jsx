import BundleCategoryHub from '../../components/bundles/BundleCategoryHub';

const GAME_BUNDLES = [
  { appId: 'penguintechinc.waddles.slots', description: 'Slot machine chat game (!slots).' },
  { appId: 'penguintechinc.waddles.coinflip', description: 'Coinflip wagering game (!flip).' },
  { appId: 'penguintechinc.waddles.roulette', description: 'Six-chamber chat roulette (!roulette).' },
  { appId: 'penguintechinc.waddles.gamble', description: 'Odds-based currency gamble (!gamble).' },
  { appId: 'penguintechinc.waddles.blackjack', description: 'Economy-backed blackjack (!blackjack).' },
  { appId: 'penguintechinc.waddles.dice', description: 'Polyhedral dice roller (!dice NdM).' },
  { appId: 'penguintechinc.waddles.duel', description: 'Head-to-head chat duels (!duel).' },
  { appId: 'penguintechinc.waddles.heist', description: 'Cooperative crew heist (!heist).' },
  { appId: 'penguintechinc.waddles.jackpot', description: 'Community jackpot pool (!jackpot).' },
  { appId: 'penguintechinc.waddles.lottery', description: 'Scheduled ticket lottery rounds (!lottery).' },
  { appId: 'penguintechinc.waddles.wheel', description: 'Custom wheel spinner (!wheel).' },
];

function LoyaltyGames() {
  return (
    <BundleCategoryHub
      title="Loyalty Games"
      subtitle="Activate and configure chat games and wagering modules for this community."
      testId="loyalty-games-hub"
      bundles={GAME_BUNDLES}
    />
  );
}

export default LoyaltyGames;
