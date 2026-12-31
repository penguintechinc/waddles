/** SuperAdminServiceDiscovery (no mock fallback) + SuperAdminSoftwareDiscovery tests. */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import api from '../../../services/api';
import { stubHttp } from '../../../test/httpStub';
import SuperAdminServiceDiscovery from '../SuperAdminServiceDiscovery';
import SuperAdminSoftwareDiscovery from '../SuperAdminSoftwareDiscovery';

let http;
afterEach(() => {
  http?.restore();
  vi.restoreAllMocks();
});

describe('SuperAdminServiceDiscovery', () => {
  it('renders honest error and empty state with zero mock services when API fails', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    http = stubHttp([api], {});
    render(<SuperAdminServiceDiscovery />);
    expect(await screen.findByText('Failed to load services. Please try again.')).toBeInTheDocument();
    expect(screen.getByText('No services found')).toBeInTheDocument();
    expect(screen.queryByText('SeaweedFS')).not.toBeInTheDocument();
    expect(screen.queryByText('PostgreSQL')).not.toBeInTheDocument();
  });

  it('renders services returned by hub-api', async () => {
    http = stubHttp([api], {
      'GET /api/v1/superadmin/services': {
        success: true,
        services: [
          {
            id: 1,
            name: 'hub-api',
            description: 'Control plane',
            category: 'admin',
            url: 'hub-api:8204',
            healthEndpoint: '/health',
            status: 'healthy',
            responseTime: 18,
          },
        ],
      },
    });
    render(<SuperAdminServiceDiscovery />);
    expect(await screen.findByText('hub-api')).toBeInTheDocument();
    expect(screen.getByText('18ms')).toBeInTheDocument();
  });
});

describe('SuperAdminSoftwareDiscovery', () => {
  it('renders repositories returned by hub-api', async () => {
    http = stubHttp([api], {
      'GET /api/v1/superadmin/software/repositories': {
        success: true,
        repositories: [
          {
            id: 1,
            provider: 'github',
            url: 'https://github.com/penguintechinc/waddles',
            name: 'waddles',
            branch: 'main',
            status: 'active',
            dependency_count: 2,
            dependencies: [{ name: 'react', version: '^18.2.0' }],
          },
        ],
      },
    });
    render(<SuperAdminSoftwareDiscovery />);
    expect(await screen.findByText('waddles')).toBeInTheDocument();
    expect(screen.getByText('2 dependencies')).toBeInTheDocument();
  });
});
