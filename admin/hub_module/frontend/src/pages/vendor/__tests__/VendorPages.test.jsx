/** VendorSubmissions + VendorGithubSync render real hub-api responses. */
import { afterEach, describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import api from '../../../services/api';
import { stubHttp } from '../../../test/httpStub';
import VendorSubmissions from '../VendorSubmissions';
import VendorGithubSync from '../VendorGithubSync';

let http;
afterEach(() => {
  http?.restore();
});

describe('VendorSubmissions', () => {
  it('renders submissions returned by /api/v1/marketplace/vendor/submissions', async () => {
    http = stubHttp([api], {
      'GET /api/v1/marketplace/vendor/submissions': {
        success: true,
        submissions: [
          {
            id: 'sub-uuid-1',
            moduleName: 'Alerts Pro',
            moduleDescription: 'Stream alerts',
            moduleCategory: 'interactive',
            moduleVersion: '1.2.0',
            status: 'pending',
            submittedAt: '2026-02-01T00:00:00Z',
            scopeCount: 2,
          },
        ],
      },
    });
    render(
      <MemoryRouter>
        <VendorSubmissions />
      </MemoryRouter>,
    );
    expect(await screen.findByText('Alerts Pro')).toBeInTheDocument();
    expect(screen.getByText('1.2.0')).toBeInTheDocument();
  });
});

describe('VendorGithubSync', () => {
  it('renders connections returned by /api/v1/marketplace/vendor/github-sync/connections', async () => {
    http = stubHttp([api], {
      'GET /api/v1/marketplace/vendor/github-sync/connections': {
        success: true,
        connections: [
          {
            id: 7,
            repoOwner: 'penguintechinc',
            repoName: 'waddles',
            syncMode: 'tickets_only',
            status: 'active',
            defaultLabels: ['bug'],
            autoClose: true,
          },
        ],
      },
    });
    render(<VendorGithubSync />);
    expect(await screen.findByText('penguintechinc/waddles')).toBeInTheDocument();
    expect(screen.getByText('bug')).toBeInTheDocument();
  });
});
