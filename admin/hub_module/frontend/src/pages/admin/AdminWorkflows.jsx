import { useState, useCallback, useRef, useEffect } from 'react';
import { useParams } from 'react-router-dom';
import ReactFlow, {
  ReactFlowProvider,
  addEdge,
  useNodesState,
  useEdgesState,
  Controls,
  Background,
  MiniMap,
  MarkerType,
} from 'reactflow';
import 'reactflow/dist/style.css';

import { workflowApi } from '../../services/api';
import TriggerNode from '../../components/workflow/nodes/TriggerNode';
import ConditionNode from '../../components/workflow/nodes/ConditionNode';
import ActionNode from '../../components/workflow/nodes/ActionNode';
import DataNode from '../../components/workflow/nodes/DataNode';
import LoopNode from '../../components/workflow/nodes/LoopNode';
import FlowNode from '../../components/workflow/nodes/FlowNode';

import WorkflowSidebar from '../../components/workflow/WorkflowSidebar';
import WorkflowToolbar from '../../components/workflow/WorkflowToolbar';
import WorkflowNodePalette from '../../components/workflow/WorkflowNodePalette';
import WorkflowPropertiesPanel from '../../components/workflow/WorkflowPropertiesPanel';
import WorkflowTestPanel from '../../components/workflow/WorkflowTestPanel';

const nodeTypes = {
  trigger: TriggerNode,
  condition: ConditionNode,
  action: ActionNode,
  data: DataNode,
  loop: LoopNode,
  flow: FlowNode,
};

const defaultEdgeOptions = {
  type: 'smoothstep',
  animated: false,
  markerEnd: {
    type: MarkerType.ArrowClosed,
  },
};

function apiErrorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.response?.data?.message || fallback;
}

function cloneSnapshot(nodes, edges) {
  return {
    nodes: JSON.parse(JSON.stringify(nodes)),
    edges: JSON.parse(JSON.stringify(edges)),
  };
}

function WorkflowCanvas() {
  const { communityId } = useParams();
  const reactFlowWrapper = useRef(null);
  const highlightTimerRef = useRef(null);
  const [reactFlowInstance, setReactFlowInstance] = useState(null);

  const [workflows, setWorkflows] = useState([]);
  const [activeWorkflowId, setActiveWorkflowId] = useState(null);
  const [activeWorkflow, setActiveWorkflow] = useState(null);
  const [loading, setLoading] = useState(true);
  const [banner, setBanner] = useState(null);

  const [nodes, setNodes, onNodesChange] = useNodesState([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState([]);

  const [selectedNode, setSelectedNode] = useState(null);
  const [showPropertiesPanel, setShowPropertiesPanel] = useState(false);
  const [showTestPanel, setShowTestPanel] = useState(false);

  const [isSaving, setIsSaving] = useState(false);
  const [isTesting, setIsTesting] = useState(false);
  const [isPublishing, setIsPublishing] = useState(false);

  const [history, setHistory] = useState([]);
  const [historyStep, setHistoryStep] = useState(-1);

  const resetHistory = useCallback((nextNodes, nextEdges) => {
    setHistory([cloneSnapshot(nextNodes, nextEdges)]);
    setHistoryStep(0);
  }, []);

  const pushHistory = useCallback(
    (nextNodes, nextEdges) => {
      setHistory((prev) => {
        const sliced = prev.slice(0, historyStep + 1);
        return [...sliced, cloneSnapshot(nextNodes, nextEdges)];
      });
      setHistoryStep((step) => step + 1);
    },
    [historyStep]
  );

  const applyWorkflow = useCallback(
    (workflow) => {
      if (!workflow) {
        setActiveWorkflowId(null);
        setActiveWorkflow(null);
        setNodes([]);
        setEdges([]);
        resetHistory([], []);
        return;
      }
      const nextNodes = Array.isArray(workflow.definition?.nodes) ? workflow.definition.nodes : [];
      const nextEdges = Array.isArray(workflow.definition?.edges) ? workflow.definition.edges : [];
      setActiveWorkflowId(workflow.id);
      setActiveWorkflow(workflow);
      setNodes(nextNodes);
      setEdges(nextEdges);
      setSelectedNode(null);
      setShowPropertiesPanel(false);
      resetHistory(nextNodes, nextEdges);
    },
    [resetHistory, setEdges, setNodes]
  );

  const loadWorkflows = useCallback(async () => {
    if (!communityId) return;
    setLoading(true);
    setBanner(null);
    try {
      const response = await workflowApi.listWorkflows(communityId);
      const list = response.data?.workflows || [];
      setWorkflows(list);
      if (list.length > 0) {
        applyWorkflow(list[0]);
      } else {
        applyWorkflow(null);
      }
    } catch (err) {
      setWorkflows([]);
      applyWorkflow(null);
      setBanner({ type: 'error', text: apiErrorMessage(err, 'Failed to load workflows') });
    } finally {
      setLoading(false);
    }
  }, [applyWorkflow, communityId]);

  useEffect(() => {
    loadWorkflows();
    return () => {
      if (highlightTimerRef.current) clearTimeout(highlightTimerRef.current);
    };
  }, [loadWorkflows]);

  const onNodeClick = useCallback((event, node) => {
    setSelectedNode(node);
    setShowPropertiesPanel(true);
  }, []);

  const onConnect = useCallback(
    (params) => {
      setEdges((eds) => {
        const nextEdges = addEdge({ ...params, ...defaultEdgeOptions }, eds);
        pushHistory(nodes, nextEdges);
        return nextEdges;
      });
    },
    [nodes, pushHistory, setEdges]
  );

  const onDragOver = useCallback((event) => {
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
  }, []);

  const onDrop = useCallback(
    (event) => {
      event.preventDefault();
      if (!reactFlowInstance || !reactFlowWrapper.current) return;

      const reactFlowBounds = reactFlowWrapper.current.getBoundingClientRect();
      const rawType = event.dataTransfer.getData('application/reactflow');
      if (!rawType) return;

      const nodeData = JSON.parse(rawType);
      const position = reactFlowInstance.project({
        x: event.clientX - reactFlowBounds.left,
        y: event.clientY - reactFlowBounds.top,
      });

      const newNode = {
        id: `node-${Date.now()}`,
        type: nodeData.type,
        position,
        data: {
          label: nodeData.label,
          config: {},
        },
      };

      setNodes((nds) => {
        const nextNodes = nds.concat(newNode);
        pushHistory(nextNodes, edges);
        return nextNodes;
      });
    },
    [edges, pushHistory, reactFlowInstance, setNodes]
  );

  const onUpdateNode = useCallback(
    (nodeId, newData) => {
      setNodes((nds) => {
        const nextNodes = nds.map((node) => (node.id === nodeId ? { ...node, data: newData } : node));
        pushHistory(nextNodes, edges);
        return nextNodes;
      });
    },
    [edges, pushHistory, setNodes]
  );

  const handleSelectWorkflow = useCallback(
    async (workflowId) => {
      if (!communityId) return;
      setBanner(null);
      try {
        const response = await workflowApi.getWorkflow(communityId, workflowId);
        const workflow = response.data?.workflow;
        if (workflow) {
          applyWorkflow(workflow);
        }
      } catch (err) {
        setBanner({ type: 'error', text: apiErrorMessage(err, 'Failed to load workflow') });
      }
    },
    [applyWorkflow, communityId]
  );

  const handleCreateWorkflow = useCallback(async () => {
    if (!communityId) return;
    setBanner(null);
    try {
      const response = await workflowApi.createWorkflow(communityId, {
        name: 'New Workflow',
        description: '',
        definition: { nodes: [], edges: [] },
      });
      const created = response.data?.workflow;
      if (created) {
        setWorkflows((wfs) => [created, ...wfs]);
        applyWorkflow(created);
        setBanner({ type: 'success', text: 'Workflow created' });
      }
    } catch (err) {
      setBanner({ type: 'error', text: apiErrorMessage(err, 'Failed to create workflow') });
    }
  }, [applyWorkflow, communityId]);

  const handleDeleteWorkflow = useCallback(
    async (workflowId) => {
      if (!communityId) return;
      if (!window.confirm('Are you sure you want to delete this workflow?')) return;
      setBanner(null);
      try {
        await workflowApi.deleteWorkflow(communityId, workflowId);
        const remaining = workflows.filter((w) => w.id !== workflowId);
        setWorkflows(remaining);
        if (activeWorkflowId === workflowId) {
          applyWorkflow(remaining.length > 0 ? remaining[0] : null);
        }
        setBanner({ type: 'success', text: 'Workflow deleted' });
      } catch (err) {
        setBanner({ type: 'error', text: apiErrorMessage(err, 'Failed to delete workflow') });
      }
    },
    [activeWorkflowId, applyWorkflow, communityId, workflows]
  );

  const handleSave = useCallback(async () => {
    if (!communityId || !activeWorkflowId) {
      setBanner({ type: 'error', text: 'Create or select a workflow before saving' });
      return;
    }
    setIsSaving(true);
    setBanner(null);
    try {
      const response = await workflowApi.updateWorkflow(communityId, activeWorkflowId, {
        name: activeWorkflow?.name,
        description: activeWorkflow?.description,
        definition: { nodes, edges },
      });
      const saved = response.data?.workflow;
      if (saved) {
        setActiveWorkflow(saved);
        setWorkflows((wfs) => wfs.map((w) => (w.id === saved.id ? saved : w)));
        setBanner({ type: 'success', text: 'Workflow saved' });
      }
    } catch (err) {
      setBanner({ type: 'error', text: apiErrorMessage(err, 'Failed to save workflow') });
    } finally {
      setIsSaving(false);
    }
  }, [activeWorkflow, activeWorkflowId, communityId, edges, nodes]);

  const handleTest = useCallback(() => {
    if (!activeWorkflowId) {
      setBanner({ type: 'error', text: 'Create or select a workflow before testing' });
      return;
    }
    setIsTesting(true);
    setShowTestPanel(true);
    setShowPropertiesPanel(false);
  }, [activeWorkflowId]);

  const handlePublish = useCallback(async () => {
    if (!communityId || !activeWorkflowId) return;
    setIsPublishing(true);
    setBanner(null);
    try {
      await workflowApi.updateWorkflow(communityId, activeWorkflowId, {
        definition: { nodes, edges },
      });
      const response = await workflowApi.publishWorkflow(communityId, activeWorkflowId);
      const published = response.data?.workflow;
      if (published) {
        setActiveWorkflow(published);
        setWorkflows((wfs) => wfs.map((w) => (w.id === published.id ? published : w)));
        setBanner({ type: 'success', text: 'Workflow published' });
      }
    } catch (err) {
      setBanner({ type: 'error', text: apiErrorMessage(err, 'Failed to publish workflow') });
    } finally {
      setIsPublishing(false);
    }
  }, [activeWorkflowId, communityId, edges, nodes]);

  const handleUnpublish = useCallback(async () => {
    if (!communityId || !activeWorkflowId) return;
    setIsPublishing(true);
    setBanner(null);
    try {
      const response = await workflowApi.unpublishWorkflow(communityId, activeWorkflowId);
      const draft = response.data?.workflow;
      if (draft) {
        setActiveWorkflow(draft);
        setWorkflows((wfs) => wfs.map((w) => (w.id === draft.id ? draft : w)));
        setBanner({ type: 'success', text: 'Workflow reverted to draft' });
      }
    } catch (err) {
      setBanner({ type: 'error', text: apiErrorMessage(err, 'Failed to unpublish workflow') });
    } finally {
      setIsPublishing(false);
    }
  }, [activeWorkflowId, communityId]);

  const handleValidate = useCallback(async () => {
    if (!communityId || !activeWorkflowId) {
      setBanner({ type: 'error', text: 'Create or select a workflow before validating' });
      return;
    }
    setBanner(null);
    try {
      const response = await workflowApi.validateWorkflow(communityId, activeWorkflowId, {
        definition: { nodes, edges },
      });
      const { isValid, errors = [], warnings = [] } = response.data || {};
      if (isValid) {
        const suffix = warnings.length > 0 ? ` (${warnings.length} warning(s): ${warnings.join('; ')})` : '';
        setBanner({ type: 'success', text: `Workflow is valid${suffix}` });
      } else {
        setBanner({ type: 'error', text: errors.join('; ') || 'Workflow validation failed' });
      }
    } catch (err) {
      setBanner({ type: 'error', text: apiErrorMessage(err, 'Failed to validate workflow') });
    }
  }, [activeWorkflowId, communityId, edges, nodes]);

  const handleClear = useCallback(() => {
    if (!window.confirm('Are you sure you want to clear the canvas?')) return;
    setNodes([]);
    setEdges([]);
    pushHistory([], []);
  }, [pushHistory, setEdges, setNodes]);

  const handleUndo = useCallback(() => {
    if (historyStep <= 0) return;
    const prevStep = historyStep - 1;
    const snapshot = history[prevStep];
    if (!snapshot) return;
    setNodes(snapshot.nodes);
    setEdges(snapshot.edges);
    setHistoryStep(prevStep);
  }, [history, historyStep, setEdges, setNodes]);

  const handleRedo = useCallback(() => {
    if (historyStep >= history.length - 1) return;
    const nextStep = historyStep + 1;
    const snapshot = history[nextStep];
    if (!snapshot) return;
    setNodes(snapshot.nodes);
    setEdges(snapshot.edges);
    setHistoryStep(nextStep);
  }, [history, historyStep, setEdges, setNodes]);

  const handleHighlightNode = useCallback(
    (nodeId) => {
      setNodes((nds) =>
        nds.map((node) => ({
          ...node,
          style: {
            ...node.style,
            boxShadow: node.id === nodeId ? '0 0 20px rgba(234, 179, 8, 0.8)' : undefined,
          },
        }))
      );
      if (highlightTimerRef.current) clearTimeout(highlightTimerRef.current);
      highlightTimerRef.current = setTimeout(() => {
        setNodes((nds) =>
          nds.map((node) => ({
            ...node,
            style: { ...node.style, boxShadow: undefined },
          }))
        );
      }, 1000);
    },
    [setNodes]
  );

  return (
    <div className="flex h-[calc(100vh-4rem)]">
      <WorkflowSidebar
        workflows={workflows}
        activeWorkflowId={activeWorkflowId}
        onSelectWorkflow={handleSelectWorkflow}
        onCreateWorkflow={handleCreateWorkflow}
        onDeleteWorkflow={handleDeleteWorkflow}
      />

      <div className="flex-1 flex flex-col">
        <WorkflowToolbar
          workflowName={activeWorkflow?.name || (loading ? 'Loading workflows...' : 'No workflow selected')}
          workflowStatus={activeWorkflow?.status || 'draft'}
          canUndo={historyStep > 0}
          canRedo={historyStep < history.length - 1}
          onUndo={handleUndo}
          onRedo={handleRedo}
          onClear={handleClear}
          onSave={handleSave}
          onTest={handleTest}
          onPublish={handlePublish}
          onUnpublish={handleUnpublish}
          onValidate={handleValidate}
          isSaving={isSaving}
          isTesting={isTesting}
          isPublishing={isPublishing}
        />

        {banner && (
          <div
            role="status"
            className={`px-4 py-2 text-sm flex items-center justify-between border-b ${
              banner.type === 'success'
                ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
                : 'bg-red-500/15 text-red-300 border-red-500/30'
            }`}
          >
            <span>{banner.text}</span>
            <button
              type="button"
              aria-label="Dismiss message"
              onClick={() => setBanner(null)}
              className="ml-4 opacity-80 hover:opacity-100"
            >
              ×
            </button>
          </div>
        )}

        <div className="flex-1 bg-navy-950" ref={reactFlowWrapper}>
          <ReactFlow
            nodes={nodes}
            edges={edges}
            onNodesChange={onNodesChange}
            onEdgesChange={onEdgesChange}
            onConnect={onConnect}
            onNodeClick={onNodeClick}
            onInit={setReactFlowInstance}
            onDrop={onDrop}
            onDragOver={onDragOver}
            nodeTypes={nodeTypes}
            defaultEdgeOptions={defaultEdgeOptions}
            fitView
            attributionPosition="bottom-left"
          >
            <Background color="#1e293b" gap={16} />
            <Controls className="bg-navy-800 border-navy-700" />
            <MiniMap
              className="bg-navy-800 border-navy-700"
              nodeColor={(node) => {
                switch (node.type) {
                  case 'trigger':
                    return '#a855f7';
                  case 'condition':
                    return '#eab308';
                  case 'action':
                    return '#3b82f6';
                  case 'data':
                    return '#06b6d4';
                  case 'loop':
                    return '#f97316';
                  case 'flow':
                    return '#ec4899';
                  default:
                    return '#64748b';
                }
              }}
            />
          </ReactFlow>
        </div>
      </div>

      <WorkflowNodePalette />

      {showPropertiesPanel && (
        <WorkflowPropertiesPanel
          selectedNode={selectedNode}
          onUpdateNode={onUpdateNode}
          onClose={() => setShowPropertiesPanel(false)}
        />
      )}

      {showTestPanel && (
        <WorkflowTestPanel
          communityId={communityId}
          workflowId={activeWorkflowId}
          onClose={() => {
            setShowTestPanel(false);
            setIsTesting(false);
          }}
          onHighlightNode={handleHighlightNode}
        />
      )}
    </div>
  );
}

function AdminWorkflows() {
  return (
    <ReactFlowProvider>
      <WorkflowCanvas />
    </ReactFlowProvider>
  );
}

export default AdminWorkflows;
