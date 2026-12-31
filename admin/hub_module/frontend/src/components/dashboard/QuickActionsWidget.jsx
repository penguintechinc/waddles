import PropTypes from 'prop-types';
import { Link } from 'react-router-dom';
import {
  ChatBubbleLeftRightIcon,
  InboxStackIcon,
  ServerStackIcon,
  TicketIcon,
  VideoCameraIcon,
} from '@heroicons/react/24/outline';

function QuickActionsWidget({ id }) {
  const links = [
    { label: 'Chat & Forums', to: `/community/${id}/interact`, icon: ChatBubbleLeftRightIcon },
    { label: 'Town Hall', to: `/community/${id}/town-hall`, icon: VideoCameraIcon },
    { label: 'Inventory', to: `/community/${id}/inventory`, icon: InboxStackIcon },
    { label: 'Game Servers', to: `/community/${id}/game-servers`, icon: ServerStackIcon },
    { label: 'Submit Support Ticket', to: `/community/${id}/support/submit`, icon: TicketIcon },
    { label: 'My Support Tickets', to: `/community/${id}/support/my-tickets`, icon: TicketIcon },
  ];
  return (
    <div className="card">
      <div className="card-header">
        <h2 className="font-semibold text-sky-100">Quick Actions</h2>
      </div>
      <div className="p-2">
        {links.map((link) => (
          <Link
            key={link.to}
            to={link.to}
            className="flex items-center gap-2.5 px-4 py-2 text-sm text-navy-300 hover:bg-navy-800 hover:text-sky-300 rounded-lg transition-colors"
          >
            <link.icon className="h-4 w-4 shrink-0 text-fg-muted" aria-hidden="true" />
            <span>{link.label}</span>
          </Link>
        ))}
      </div>
    </div>
  );
}

QuickActionsWidget.propTypes = {
  id: PropTypes.string.isRequired,
};

export default QuickActionsWidget;
