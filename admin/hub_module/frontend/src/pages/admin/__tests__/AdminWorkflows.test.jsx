/** AdminWorkflows + WorkflowTestPanel wired directly to workflowApi with zero mocks. */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import api from '../../../services/api';
import { stubHttp } from '../../../test/httpStub';
import AdminWorkflows from '../AdminWorkflows';
import WorkflowTestPanel from '../../../components/workflow/WorkflowTestPanel';

vi.mock('reactflow', () => ({
  __esModule: true,
  default: ({ children }) => <div data-testid="react-flow">{children}</div>,
  ReactFlowProvider: ({ children }) => <div>{children}</div>,
  addEdge: (edge, edges) => [...edges, edge],
  useNodesState: (initial) => {
    const { useState } = require('react');
    const [nodes, setNodes] = useState(initial);
    return [nodes, setNodes, vi.fn()];
  },
  useEdgesState: (initial) => {
    const { useState } = require('react');
    const [edges, setEdges] = useState(initial);
    return [edges, setEdges, vi.fn()];
  },
  Controls: () => null,
  Background: () => null,
  MiniMap: () => null,
  MarkerType: { ArrowClosed: 'arrowclosed' },
}));

let http;
afterEach(() => {
  http?.restore();
  vi.restoreAllMocks();
});

describe('AdminWorkflows', () => {
  it('loads workflows from workflowApi and never renders hardcoded wf1/wf2 mocks', async () => {
    http = stubHttp([api], {
      'GET /api/v1/admin/comm-1/workflows': {
        success: true,
        workflows: [
          {
            id: 'real-wf-1',
            name: 'Server Greeting',
            description: 'Greets real members',
            status: 'draft',
            triggerCount: 1,
            definition: {
              nodes: [{ id: 'n1', type: 'trigger', data: { label: 'Join' } }],
              edges: [],
            },
          },
        ],
      },
      'POST /api/v1/admin/comm-1/workflows/real-wf-1/validate': {
        success: true,
        isValid: true,
        errors: [],
        warnings: [],
      },
      'POST /api/v1/admin/comm-1/workflows/real-wf-1/publish': {
        success: true,
        workflow: {
          id: 'real-wf-1',
          name: 'Server Greeting',
          description: 'Greets real members',
          status: 'published',
          triggerCount: 1,
          definition: { nodes: [], edges: [] },
        },
      },
      'PUT /api/v1/admin/comm-1/workflows/real-wf-1': {
        success: true,
        workflow: {
          id: 'real-wf-1',
          name: 'Server Greeting',
          description: 'Greets real members',
          status: 'draft',
          triggerCount: 1,
          definition: { nodes: [], edges: [] },
        },
      },
    });

    render(
      <MemoryRouter initialEntries={['/admin/comm-1/workflows']}>
        <Routes>
          <Route path="/admin/:communityId/workflows" element={<AdminWorkflows />} />
        </Routes>
      </MemoryRouter>,
    );

    expect((await screen.findAllByText('Server Greeting')).length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText('Welcome New Members')).not.toBeInTheDocument();
    expect(screen.queryByText('Auto Moderation')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTitle('Validate Workflow'));
    expect(await screen.findByText('Workflow is valid')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText('Workflow published')).toBeInTheDocument();
  });

  it('shows an error banner when loading workflows fails instead of falling back to mocks', async () => {
    http = stubHttp([api], {});
    render(
      <MemoryRouter initialEntries={['/admin/comm-1/workflows']}>
        <Routes>
          <Route path="/admin/:communityId/workflows" element={<AdminWorkflows />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByRole('status')).toBeInTheDocument();
    expect(screen.queryByText('Welcome New Members')).not.toBeInTheDocument();
  });
});

describe('WorkflowTestPanel', () => {
  it('calls workflowApi.testWorkflow and renders returned steps', async () => {
    http = stubHttp([api], {
      'POST /api/v1/admin/comm-1/workflows/real-wf-1/test': {
        success: true,
        result: {
          executionId: 'exec-1',
          status: 'completed',
          durationMs: 4,
          nodesExecuted: 1,
          steps: [
            { nodeId: 'n1', status: 'completed', duration: 2, output: { label: 'Join' } },
          ],
        },
      },
    });
    const highlight = vi.fn();
    render(
      <WorkflowTestPanel
        communityId="comm-1"
        workflowId="real-wf-1"
        onClose={vi.fn()}
        onHighlightNode={highlight}
      />,
    );
    fireEvent.change(screen.getByLabelText('Test Input (JSON)'), {
      target: { value: '{"msg":"hi"}' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Run Test' }));
    expect(await screen.findByText('Step 1')).toBeInTheDocument();
    await waitFor(() => expect(highlight).toHaveBeenCalledWith('n1'));
    expect(http.seen.map((r) => `${r.method} ${r.url}`)).toContain(
      'POST /api/v1/admin/comm-1/workflows/real-wf-1/test',
    );
  });
});
