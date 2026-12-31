import { useCallback, useEffect, useRef, useState } from 'react';
import { tenantApi } from '../../services/api';
import { Alert, Button, Card, CardBody, TextField } from '../../components/ui';
import { serverErrorMessage } from '../../lib/reputationPolicy';

/** "a, b\nc" -> ['a', 'b', 'c'] (server re-validates and normalizes). */
const parseList = (text) => text.split(/[\s,]+/).map((item) => item.trim()).filter(Boolean);

const MODE_OPTIONS = [
  {
    value: 'allow_all',
    label: 'Allow all registrations',
    description: 'Anyone can sign up (subject to platform settings and any platform email-domain rule).',
  },
  {
    value: 'email_domains',
    label: 'Restrict to email domains',
    description: 'Every new account (email, OAuth or SSO) must verify an email address in one of these domains.',
  },
  {
    value: 'discord_members',
    label: 'Restrict to Discord server or clan members',
    description: 'New users must sign in with Discord and belong to an allowed server ID or wear an allowed clan / server tag ID. Existing and manually added users can still sign in.',
  },
  {
    value: 'disabled',
    label: 'No registrations (must be manually added)',
    description: 'Disable self-service signup. Existing and manually added users can still sign in.',
  },
];

/**
 * Tenant access & registration policy card:
 * - Toggle whether verified users can create their own communities (default ON).
 * - Choose the registration restriction mode (allow all, email domains, Discord server/clan IDs, or disabled).
 * Server: GET/PUT /api/v1/tenant/:slug/access-policy (PUT needs tenant.access_policy:write).
 */
function TenantAccessPolicy({ tenantSlug }) {
  const [loaded, setLoaded] = useState(false);
  const [allowSelfCreate, setAllowSelfCreate] = useState(true);
  const [mode, setMode] = useState('allow_all');
  const [domainsText, setDomainsText] = useState('');
  const [guildIdsText, setGuildIdsText] = useState('');
  const [clanIdsText, setClanIdsText] = useState('');
  const [platformDomains, setPlatformDomains] = useState([]);
  const [effectiveDomains, setEffectiveDomains] = useState([]);
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);

  const seq = useRef(0);

  const applyPolicy = (data) => {
    setAllowSelfCreate(data?.allowVerifiedCommunityCreation !== false);
    setMode(data?.registrationMode ?? 'allow_all');
    setDomainsText((data?.allowedDomains ?? []).join(', '));
    setGuildIdsText((data?.discordGuildIds ?? []).join(', '));
    setClanIdsText((data?.discordClanIds ?? []).join(', '));
    setPlatformDomains(data?.platformDomains ?? []);
    setEffectiveDomains(data?.effectiveDomains ?? []);
    setLoaded(true);
  };

  const load = useCallback(async () => {
    const mine = ++seq.current;
    setError(null);
    setLoaded(false);
    setSaved(false);
    try {
      const res = await tenantApi.getAccessPolicy(tenantSlug);
      if (mine !== seq.current) return;
      applyPolicy(res.data);
    } catch (err) {
      if (mine !== seq.current) return;
      setError(serverErrorMessage(err, 'Failed to load access policy'));
    }
  }, [tenantSlug]);

  useEffect(() => {
    load();
    return () => {
      seq.current += 1;
    };
  }, [load]);

  async function handleSave(e) {
    e.preventDefault();
    setSaved(false);
    setError(null);

    const allowedDomains = parseList(domainsText);
    const discordGuildIds = parseList(guildIdsText);
    const discordClanIds = parseList(clanIdsText);

    if (mode === 'email_domains' && allowedDomains.length === 0) {
      setError('Enter at least one allowed email domain.');
      return;
    }
    if (mode === 'discord_members' && discordGuildIds.length === 0 && discordClanIds.length === 0) {
      setError('Enter at least one Discord server ID or clan ID.');
      return;
    }

    const payload = {
      allowVerifiedCommunityCreation: allowSelfCreate,
      registrationMode: mode,
      allowedDomains: mode === 'email_domains' ? allowedDomains : [],
      discordGuildIds: mode === 'discord_members' ? discordGuildIds : [],
      discordClanIds: mode === 'discord_members' ? discordClanIds : [],
    };

    setSaving(true);
    try {
      const res = await tenantApi.updateAccessPolicy(tenantSlug, payload);
      applyPolicy(res.data);
      setSaved(true);
    } catch (err) {
      setError(
        err?.response?.status === 403
          ? 'You do not have permission to change the tenant access policy.'
          : serverErrorMessage(err, 'Failed to save access policy'),
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <Card className="mb-6" data-testid="tenant-access-policy">
      <CardBody>
        <h2 className="text-lg font-semibold text-gold-400">Community creation &amp; registration</h2>
        <p className="mt-1 text-sm text-fg-muted">
          Control whether verified members can create communities and who can register new accounts in this tenant.
        </p>
        {!loaded && !error && <p className="mt-3 text-sm text-fg-muted">Loading…</p>}
        <form onSubmit={handleSave} noValidate className="mt-4 space-y-5">
          <div className="space-y-1">
            <label className="flex items-start gap-3 cursor-pointer">
              <input
                type="checkbox"
                className="mt-1 h-4 w-4 accent-gold-400"
                data-testid="allow-community-self-create-toggle"
                checked={allowSelfCreate}
                onChange={(e) => {
                  setSaved(false);
                  setAllowSelfCreate(e.target.checked);
                }}
              />
              <span>
                <span className="block text-sm font-medium text-fg">
                  Allow verified users to create communities
                </span>
                <span className="block text-xs text-fg-muted">
                  Users with a verified email address or linked OAuth/SSO account can create communities. Tenant admins can always create communities.
                </span>
              </span>
            </label>
          </div>

          <fieldset className="space-y-2">
            <legend className="text-sm font-medium text-fg mb-2">User registration policy</legend>
            {MODE_OPTIONS.map((option) => (
              <label key={option.value} className="flex items-start gap-3 cursor-pointer">
                <input
                  type="radio"
                  name="registrationMode"
                  value={option.value}
                  checked={mode === option.value}
                  className="mt-1 h-4 w-4 accent-gold-400"
                  onChange={() => {
                    setSaved(false);
                    setError(null);
                    setMode(option.value);
                  }}
                />
                <span>
                  <span className="block text-sm font-medium text-fg">{option.label}</span>
                  <span className="block text-xs text-fg-muted">{option.description}</span>
                </span>
              </label>
            ))}
          </fieldset>

          {mode === 'email_domains' && (
            <div className="space-y-2 pl-7">
              <TextField
                label="Allowed email domains (comma-separated)"
                value={domainsText}
                placeholder="example.com, example.org"
                onChange={(e) => {
                  setSaved(false);
                  setDomainsText(e.target.value);
                }}
              />
              {platformDomains.length > 0 && (
                <p className="text-xs text-fg-muted" data-testid="access-policy-effective-domains">
                  The platform also limits signups to {platformDomains.join(', ')}. Effective:{' '}
                  {effectiveDomains.length ? effectiveDomains.join(', ') : 'no domain can sign up'}.
                </p>
              )}
            </div>
          )}

          {mode === 'discord_members' && (
            <div className="space-y-3 pl-7">
              <TextField
                label="Discord Server (Guild) IDs (comma-separated)"
                value={guildIdsText}
                placeholder="123456789012345678"
                onChange={(e) => {
                  setSaved(false);
                  setGuildIdsText(e.target.value);
                }}
              />
              <TextField
                label="Discord Clan / Server Tag IDs (comma-separated)"
                value={clanIdsText}
                placeholder="987654321098765432"
                onChange={(e) => {
                  setSaved(false);
                  setClanIdsText(e.target.value);
                }}
              />
              <p className="text-xs text-fg-muted">
                New users must sign in with Discord and match at least one listed server ID or active clan tag ID. Existing and manually added users can still sign in.
              </p>
            </div>
          )}

          {error && <Alert tone="danger">{error}</Alert>}
          {saved && <Alert tone="success">Access policy saved.</Alert>}
          <Button type="submit" variant="primary" loading={saving} disabled={!loaded && !error}>
            Save access policy
          </Button>
        </form>
      </CardBody>
    </Card>
  );
}

export default TenantAccessPolicy;
