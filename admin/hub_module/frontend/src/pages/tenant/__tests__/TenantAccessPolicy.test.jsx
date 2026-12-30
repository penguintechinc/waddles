/** TenantAccessPolicy card: load, toggle self-create, switch modes, validation, 403/400/500. */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../../services/api', () => ({
  tenantApi: { getAccessPolicy: vi.fn(), updateAccessPolicy: vi.fn() },
}));
import { tenantApi } from '../../../services/api';
import TenantAccessPolicy from '../TenantAccessPolicy';

const basePolicy = (overrides = {}) => ({
  data: {
    success: true,
    allowVerifiedCommunityCreation: true,
    registrationMode: 'allow_all',
    registrationModeCode: 1,
    allowedDomains: [],
    platformDomains: [],
    effectiveDomains: [],
    discordGuildIds: [],
    discordClanIds: [],
    ...overrides,
  },
});

beforeEach(() => {
  vi.clearAllMocks();
  tenantApi.getAccessPolicy.mockResolvedValue(basePolicy());
});

describe('TenantAccessPolicy', () => {
  it('loads default policy and saves self-create toggle off + disabled mode', async () => {
    tenantApi.updateAccessPolicy.mockResolvedValue(
      basePolicy({ allowVerifiedCommunityCreation: false, registrationMode: 'disabled', registrationModeCode: 4 }),
    );
    render(<TenantAccessPolicy tenantSlug="acme" />);
    const toggle = await screen.findByTestId('allow-community-self-create-toggle');
    await waitFor(() => expect(toggle.checked).toBe(true));
    expect(tenantApi.getAccessPolicy).toHaveBeenCalledWith('acme');

    fireEvent.click(toggle);
    fireEvent.click(screen.getByLabelText(/no registrations/i));
    fireEvent.click(screen.getByRole('button', { name: /save access policy/i }));

    await waitFor(() =>
      expect(tenantApi.updateAccessPolicy).toHaveBeenCalledWith('acme', {
        allowVerifiedCommunityCreation: false,
        registrationMode: 'disabled',
        allowedDomains: [],
        discordGuildIds: [],
        discordClanIds: [],
      }),
    );
    expect(await screen.findByText('Access policy saved.')).toBeTruthy();
  });

  it('validates and saves email_domains mode with platform intersection note', async () => {
    tenantApi.getAccessPolicy.mockResolvedValue(
      basePolicy({
        registrationMode: 'email_domains',
        allowedDomains: ['acme.test'],
        platformDomains: ['acme.test', 'corp.test'],
        effectiveDomains: ['acme.test'],
      }),
    );
    tenantApi.updateAccessPolicy.mockResolvedValue(
      basePolicy({
        registrationMode: 'email_domains',
        allowedDomains: ['acme.test', 'corp.test'],
        platformDomains: ['acme.test', 'corp.test'],
        effectiveDomains: ['acme.test', 'corp.test'],
      }),
    );
    render(<TenantAccessPolicy tenantSlug="acme" />);
    const input = await screen.findByLabelText(/allowed email domains/i);
    expect(screen.getByTestId('access-policy-effective-domains').textContent).toMatch(/acme\.test/);

    fireEvent.change(input, { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: /save access policy/i }));
    expect(await screen.findByText(/at least one allowed email domain/i)).toBeTruthy();
    expect(tenantApi.updateAccessPolicy).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: 'acme.test, corp.test' } });
    fireEvent.click(screen.getByRole('button', { name: /save access policy/i }));
    await waitFor(() =>
      expect(tenantApi.updateAccessPolicy).toHaveBeenCalledWith('acme', {
        allowVerifiedCommunityCreation: true,
        registrationMode: 'email_domains',
        allowedDomains: ['acme.test', 'corp.test'],
        discordGuildIds: [],
        discordClanIds: [],
      }),
    );
  });

  it('validates and saves discord_members mode with server and clan IDs', async () => {
    tenantApi.updateAccessPolicy.mockResolvedValue(
      basePolicy({
        registrationMode: 'discord_members',
        discordGuildIds: ['123456789012345678'],
        discordClanIds: ['987654321098765432'],
      }),
    );
    render(<TenantAccessPolicy tenantSlug="acme" />);
    await screen.findByTestId('allow-community-self-create-toggle');
    fireEvent.click(screen.getByLabelText(/restrict to discord server or clan members/i));
    fireEvent.click(screen.getByRole('button', { name: /save access policy/i }));
    expect(await screen.findByText(/at least one discord server id or clan id/i)).toBeTruthy();
    expect(tenantApi.updateAccessPolicy).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText(/discord server \(guild\) ids/i), {
      target: { value: '123456789012345678' },
    });
    fireEvent.change(screen.getByLabelText(/discord clan \/ server tag ids/i), {
      target: { value: '987654321098765432' },
    });
    fireEvent.click(screen.getByRole('button', { name: /save access policy/i }));
    await waitFor(() =>
      expect(tenantApi.updateAccessPolicy).toHaveBeenCalledWith('acme', {
        allowVerifiedCommunityCreation: true,
        registrationMode: 'discord_members',
        allowedDomains: [],
        discordGuildIds: ['123456789012345678'],
        discordClanIds: ['987654321098765432'],
      }),
    );
  });

  it('shows permission message on 403 and surfaces load failure', async () => {
    tenantApi.updateAccessPolicy.mockRejectedValueOnce({ response: { status: 403 } });
    render(<TenantAccessPolicy tenantSlug="acme" />);
    await screen.findByTestId('allow-community-self-create-toggle');
    await waitFor(() => expect(screen.getByRole('button', { name: /save access policy/i }).disabled).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: /save access policy/i }));
    expect(await screen.findByText(/do not have permission/i)).toBeTruthy();

    tenantApi.getAccessPolicy.mockRejectedValueOnce({
      response: { status: 500, data: { error: { message: 'boom' } } },
    });
    render(<TenantAccessPolicy tenantSlug="other" />);
    expect(await screen.findByText('boom')).toBeTruthy();
  });
});
