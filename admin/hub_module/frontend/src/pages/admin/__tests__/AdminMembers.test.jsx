/**
 * Regression tests for AdminMembers (Q2): MemberDTO contract fields (`roleName`, `userId`,
 * `joinedAt`), null safety, PII removal (no email rendered), temp password request/response
 * (`userIdentifier` + `tempPassword`), and structured `{ code, message }` error rendering.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import AdminMembers from '../AdminMembers';
import { adminApi } from '../../../services/api';

vi.mock('../../../services/api', () => ({
  adminApi: {
    getMembers: vi.fn(),
    generateTempPassword: vi.fn(),
  },
}));

function mount() {
  return render(
    <MemoryRouter initialEntries={['/admin/community-uuid-1/members']}>
      <Routes>
        <Route path="/admin/:communityId/members" element={<AdminMembers />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

describe('AdminMembers', () => {
  it('renders MemberDTO rows safely with null roleName, missing joinedAt, and no email PII', async () => {
    adminApi.getMembers.mockResolvedValue({
      data: {
        members: [
          {
            userId: 'u-1',
            username: 'alice',
            email: 'alice@secret.example',
            roleName: null,
            joinedAt: null,
            reputation: { score: 720, label: 'Good' },
          },
          {
            userId: 'u-2',
            username: 'bob',
            roleName: 'community-admin',
            joinedAt: '2025-05-01T12:00:00Z',
            reputation: { score: 650, label: 'Fair' },
          },
          {
            userId: 'u-3',
            username: null,
            roleName: 'moderator',
            joinedAt: '2025-06-01T12:00:00Z',
          },
        ],
        pagination: { page: 1, limit: 25, total: 3, totalPages: 1 },
      },
    });

    mount();

    expect(await screen.findByText('alice')).toBeInTheDocument();
    expect(screen.getByText('member')).toBeInTheDocument();
    expect(screen.getByText('admin')).toBeInTheDocument();
    expect(screen.getByText('—')).toBeInTheDocument();
    expect(screen.queryByText('alice@secret.example')).not.toBeInTheDocument();

    const resetButtons = screen.getAllByRole('button', { name: 'Reset Password' });
    expect(resetButtons[0]).toBeEnabled();
    expect(resetButtons[2]).toBeDisabled();
  });

  it('sends userIdentifier and reads camelCase tempPassword', async () => {
    adminApi.getMembers.mockResolvedValue({
      data: {
        members: [{ userId: 'u-1', username: 'alice', roleName: 'member', joinedAt: '2025-01-01T00:00:00Z' }],
        pagination: { page: 1, limit: 25, total: 1, totalPages: 1 },
      },
    });
    adminApi.generateTempPassword.mockResolvedValue({
      data: { success: true, tempPassword: 'temp-pass-xyz' },
    });

    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Reset Password' }));

    await waitFor(() =>
      expect(adminApi.generateTempPassword).toHaveBeenCalledWith('community-uuid-1', {
        userIdentifier: 'alice',
      }),
    );
    expect(await screen.findByText('temp-pass-xyz')).toBeInTheDocument();
  });

  it('renders structured { code, message } error objects without crashing React', async () => {
    adminApi.getMembers.mockResolvedValue({
      data: {
        members: [{ userId: 'u-1', username: 'alice', roleName: 'member', joinedAt: null }],
        pagination: { page: 1, limit: 25, total: 1, totalPages: 1 },
      },
    });
    adminApi.generateTempPassword.mockRejectedValue({
      response: {
        status: 403,
        data: { success: false, error: { code: 'FORBIDDEN', message: 'Cannot reset owner password' } },
      },
    });

    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Reset Password' }));

    expect(await screen.findByText('Cannot reset owner password')).toBeInTheDocument();
  });

  it('renders empty state spanning all 5 columns when members payload is missing', async () => {
    adminApi.getMembers.mockResolvedValue({ data: {} });
    mount();
    const cell = await screen.findByText('No members found');
    expect(cell.closest('td')).toHaveAttribute('colspan', '5');
  });
});
