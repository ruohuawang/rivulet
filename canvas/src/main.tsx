import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import {
  ReactFlow, ReactFlowProvider, Background, MiniMap, Controls,
  applyNodeChanges, applyEdgeChanges,
  type Node, type Edge, type NodeChange, type EdgeChange, type Connection,
  type OnNodesChange, type OnEdgesChange,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import './generated-design-tokens.css';
import './style.css';
import { DESIGN_TOKENS, FONT_TOKENS, STATE_TOKENS, type DesignTheme } from './generated-design-tokens';
import { GraphSnapshotSchema, GraphPatchSchema, type GraphSnapshotDTO } from './protocol';

const CSRF = '1';
const GRAPH_ID = 'main';
type CanvasPalette = {
  bg: string;
  header: string;
  surface: string;
  border: string;
  text: string;
  muted: string;
  accent: string;
  status: Record<string, string>;
};
const createCanvasPalette = (theme: DesignTheme): CanvasPalette => {
  const tokens = DESIGN_TOKENS[theme];
  const states = STATE_TOKENS[theme];
  return {
    bg: tokens.canvas,
    header: tokens.surface,
    surface: tokens.surface,
    border: tokens.border,
    text: tokens['text-primary'],
    muted: tokens['text-muted'],
    accent: tokens.accent,
    status: {
      idle: states.idle,
      queued: tokens.warning,
      running: states.act,
      waiting: tokens.warning,
      success: tokens.success,
      failed: tokens.danger,
      cancelled: tokens['text-muted'],
      unknown: tokens['text-muted'],
    },
  };
};
const CANVAS_TOKENS: Record<DesignTheme, CanvasPalette> = {
  dark: createCanvasPalette('dark'),
  light: createCanvasPalette('light'),
};
const DEFAULT_WORKFLOW = JSON.stringify({
  id: 'wf-canvas-business',
  name: '画布业务流程验证 · 长中文标签与端口校验',
  nodes: [
    { id: 't1', type: 'trigger.manual', params: {} },
    { id: 'a1', type: 'agent.run', params: { mode: 'stream' } },
    { id: 'o1', type: 'artifact.output', params: {} },
  ],
  edges: [
    { source: 't1', target: 'a1', source_type: 'control', target_type: 'control' },
    { source: 'a1', target: 'o1', source_type: 'artifact', target_type: 'artifact' },
  ],
  input_schema: {},
  budget: { max_calls: 8 },
}, null, 2);

function cmdId(prefix: string): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

async function exchangeTicket(): Promise<boolean> {
  const ticket = location.hash.replace(/^#/, '');
  if (ticket) {
    history.replaceState(null, '', location.pathname + location.search);
    try {
      const r = await fetch('/v3/browser/session', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ticket }),
      });
      return r.ok;
    } catch { return false; }
  }
  // HttpOnly session cookie 不可由 JS 读取：以真实鉴权 GET 探测会话是否有效（重连恢复）
  try {
    const r = await fetch('/v3/status', { credentials: 'same-origin' });
    return r.ok;
  } catch { return false; }
}

async function apiGet(path: string) {
  const r = await fetch(path, { credentials: 'same-origin' });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

async function apiPost(path: string, body: unknown): Promise<{ ok: boolean; status: number; body: any }> {
  const r = await fetch(path, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-Rivulet-CSRF': CSRF },
    body: JSON.stringify(body),
  });
  return { ok: r.ok, status: r.status, body: await r.json() };
}

function toFlow(snap: GraphSnapshotDTO, pal: CanvasPalette = CANVAS_TOKENS.dark): { nodes: Node[]; edges: Edge[] } {
  return {
    nodes: snap.nodes.map((n, i) => ({
      id: n.id,
      type: 'default',
      position: n.position.x === 0 && n.position.y === 0
        ? { x: (i % 4) * 256, y: Math.floor(i / 4) * 128 }
        : n.position,
      data: { label: <div className="canvas-node-content">
        <strong>{n.label}</strong>
        <span><i style={{ background: pal.status[n.status] || pal.muted }} />{n.status}</span>
      </div>, status: n.status, title: n.label },
      style: {
        background: pal.surface, border: '1px solid var(--rivulet-decorative-border)',
        borderRadius: 12, color: pal.text, fontSize: 14,
        minWidth: 156, maxWidth: 240, whiteSpace: 'normal', overflowWrap: 'anywhere',
        wordBreak: 'break-word', padding: '12px 16px',
      },
    })),
    edges: snap.edges.map(e => ({
      id: e.id, source: e.source, target: e.target,
      label: e.kind, animated: false,
      style: { stroke: pal.accent, strokeWidth: 1.5 },
    })),
  };
}

function CanvasInner() {
  const [nodes, setNodes] = useState<Node[]>([]);
  const [edges, setEdges] = useState<Edge[]>([]);
  const [revision, setRevision] = useState(1);
  const [status, setStatus] = useState('连接中…');
  const [mode, setMode] = useState<'observe' | 'edit'>('observe');
  const [theme, setTheme] = useState<'dark' | 'light'>('dark');
  const [selectedApproval, setSelectedApproval] = useState<string | null>(null);
  const [approvals, setApprovals] = useState<any[]>([]);
  const [flowOpen, setFlowOpen] = useState(false);
  const [workflowText, setWorkflowText] = useState(DEFAULT_WORKFLOW);
  const [wfStatus, setWfStatus] = useState('工作流：待编辑');
  const [liveSeq, setLiveSeq] = useState(0);
  const [surfaceDoc, setSurfaceDoc] = useState<any | null>(null);
  const [surfaceResult, setSurfaceResult] = useState('');
  const history = useRef<{ nodes: Node[]; edges: Edge[] }[]>([]);
  const future = useRef<{ nodes: Node[]; edges: Edge[] }[]>([]);
  const revisionRef = useRef(1);
  const watermarkRef = useRef(0);
  const [connected, setConnected] = useState(false);

  const loadSnapshot = useCallback(async () => {
    try {
      const raw = await apiGet(`/v3/graphs/${GRAPH_ID}`);
      const snap = GraphSnapshotSchema.parse(raw);
      revisionRef.current = snap.revision;
      setRevision(snap.revision);
      if (typeof snap.watermark === 'number') watermarkRef.current = snap.watermark;
      const flow = toFlow(snap, theme === 'dark' ? CANVAS_TOKENS.dark : CANVAS_TOKENS.light);
      setNodes(flow.nodes);
      setEdges(flow.edges);
      setConnected(true);
      setStatus(`观察图 · 节点 ${snap.nodes.length} · 边 ${snap.edges.length} · rev ${snap.revision}`);
    } catch (e) {
      setConnected(false);
      setStatus(`加载失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }, [theme]);

  const loadApprovals = useCallback(async () => {
    try {
      const r = await apiGet('/v3/approvals');
      const rows = Array.isArray(r) ? r : (r.items || []);
      setApprovals(rows);
    } catch { setApprovals([]); }
  }, []);

  const connect = useCallback(async () => {
    const ok = await exchangeTicket();
    setConnected(ok);
    if (!ok) { setStatus('会话鉴权失败'); return; }
    await loadSnapshot();
    await loadApprovals();
  }, [loadSnapshot, loadApprovals]);

  useEffect(() => { void connect(); }, [connect]);

  // H13：实时任务图更新（轮询权威 Journal 事件，不依赖静态 fixture）
  useEffect(() => {
    const timer = window.setInterval(async () => {
      try {
        const ev = await apiGet(`/v3/events?after_seq=${watermarkRef.current}&limit=200`);
        const items = Array.isArray(ev.items) ? ev.items : [];
        const maxSeq = Math.max(watermarkRef.current, Number(ev.watermark || 0));
        if (items.length) {
          watermarkRef.current = maxSeq;
          setLiveSeq(maxSeq);
          const interesting = items.some((i: any) =>
            String(i.type || '').startsWith('task.') || String(i.type || '').startsWith('run.'));
          if (interesting) {
            await loadSnapshot();
            await loadApprovals();
          }
        }
      } catch { /* 下一次轮询重试，重连恢复 */ }
    }, 600);
    return () => window.clearInterval(timer);
  }, [loadSnapshot, loadApprovals]);

  const pushHistory = () => {
    history.current.push({ nodes: nodes.map(n => ({ ...n, position: { ...n.position } })), edges: [...edges] });
    if (history.current.length > 50) history.current.shift();
    future.current = [];
  };

  const commitOps = async (ops: any[], nextNodes?: Node[]) => {
    const patch = GraphPatchSchema.parse({
      graph_id: GRAPH_ID, base_revision: revisionRef.current,
      revision: revisionRef.current + 1, ops,
    });
    const res = await apiPost(`/v3/graphs/${GRAPH_ID}/patch`, patch);
    if (res.status === 409) {
      setStatus('版本冲突：重新取快照');
      await loadSnapshot();
      return false;
    }
    if (!res.ok) {
      setStatus(`端口/布局校验失败：${res.body?.detail || res.body?.message || res.status}`);
      return false;
    }
    const snap = GraphSnapshotSchema.parse(res.body);
    revisionRef.current = snap.revision;
    setRevision(snap.revision);
    if (nextNodes) setNodes(nextNodes);
    return true;
  };

  const commitLayout = async (nextNodes: Node[]) => {
    const ops = nextNodes.map(n => ({
      op: 'upsert_node', id: n.id, position: { x: n.position.x, y: n.position.y },
    }));
    if (!ops.length) return;
    await commitOps(ops);
  };

  const onNodesChange: OnNodesChange = useCallback((changes: NodeChange<Node>[]) => {
    setNodes(nds => {
      const next = applyNodeChanges(changes, nds);
      if (changes.some(c => c.type === 'position' && !c.dragging)) {
        history.current.push({ nodes: nds, edges });
        if (history.current.length > 50) history.current.shift();
        future.current = [];
        void commitLayout(next);
      }
      return next;
    });
  }, [edges]);

  const onEdgesChange: OnEdgesChange = useCallback((changes: EdgeChange<Edge>[]) => {
    setEdges(eds => applyEdgeChanges(changes, eds));
  }, []);

  const onConnect = useCallback((conn: Connection) => {
    if (mode !== 'edit') { setStatus('观察图不能新增执行边'); return; }
    const ids = new Set(nodes.map(n => n.id));
    if (!conn.source || !conn.target || !ids.has(conn.source) || !ids.has(conn.target)) {
      setStatus('端口校验失败：未知源/目标节点');
      return;
    }
    if (conn.source === conn.target) {
      setStatus('端口校验失败：禁止自环');
      return;
    }
    const eid = `e:${conn.source}->${conn.target}`;
    if (edges.some(e => e.id === eid)) {
      setStatus('端口校验失败：边已存在');
      return;
    }
    pushHistory();
    const nextEdges: Edge[] = [...edges, {
      id: eid, source: conn.source, target: conn.target,
      label: 'dependency', style: { stroke: DESIGN_TOKENS[theme].accent, strokeWidth: 1.5 },
    }];
    setEdges(nextEdges);
    void commitOps([{ op: 'upsert_edge', id: eid,
      edge: { id: eid, source: conn.source, target: conn.target, kind: 'dependency' } }]);
  }, [mode, nodes, edges, theme]);

  const undo = useCallback(() => {
    const prev = history.current.pop();
    if (!prev) return;
    future.current.push({ nodes, edges });
    setNodes(prev.nodes);
    setEdges(prev.edges);
    void commitLayout(prev.nodes);
  }, [nodes, edges]);

  const redo = useCallback(() => {
    const nxt = future.current.pop();
    if (!nxt) return;
    history.current.push({ nodes, edges });
    setNodes(nxt.nodes);
    setEdges(nxt.edges);
    void commitLayout(nxt.nodes);
  }, [nodes, edges]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
        e.preventDefault();
        if (e.shiftKey) redo(); else undo();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'y') {
        e.preventDefault(); redo();
      } else if (e.key === 'Escape') {
        setSelectedApproval(null);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [undo, redo]);

  const resolveApproval = async (decision: 'allow_once' | 'deny') => {
    const aid = selectedApproval || approvals[0]?.id || approvals[0]?.request_id;
    if (!aid) return;
    const res = await apiPost('/v3/commands', {
      client_id: 'canvas', command_id: cmdId('ap'),
      type: 'approval.resolve', target_id: aid,
      payload: { decision },
    });
    setWfStatus(`审批 ${decision}：HTTP ${res.status}`);
    setSelectedApproval(null);
    await loadSnapshot();
    await loadApprovals();
  };

  const workflowAction = async (action: 'save_draft' | 'publish' | 'start') => {
    try {
      let wid = 'wf-canvas-business';
      let revision = 1;
      let definition: any = undefined;
      if (action === 'save_draft') {
        definition = JSON.parse(workflowText);
        wid = String(definition.id || wid);
        revision = Number(definition.revision || 1);
      } else {
        const parsed = JSON.parse(workflowText);
        wid = String(parsed.id || wid);
        revision = Number(parsed.revision || 1);
      }
      const body: any = {
        action, workflow_id: wid, revision,
        client_id: 'canvas', command_id: cmdId(action),
        expected_version: revision,
      };
      if (definition) {
        body.name = String(definition.name || '画布业务流程');
        body.definition = definition;
      }
      if (action === 'start') body.goal = '画布业务流程验证 · 真实执行';
      const res = await apiPost('/v3/workflows', body);
      if (!res.ok) {
        setWfStatus(`工作流 ${action} 拒绝：HTTP ${res.status} ${res.body?.detail || ''}`);
        return;
      }
      const out = res.body?.result || res.body || {};
      setWfStatus(`工作流 ${action} 完成：rev ${revision} · ${JSON.stringify(out).slice(0, 120)}`);
      await loadSnapshot();
    } catch (e) {
      setWfStatus(`工作流 ${action} 异常：${e instanceof Error ? e.message : String(e)}`);
    }
  };

  const submitSurface = async () => {
    const doc = {
      version: 'rivulet.surface.v1',
      root_id: 'root',
      components: [
        { id: 'root', type: 'Stack', props: { direction: 'vertical' }, children: ['txt', 'btn'] },
        { id: 'txt', type: 'Text', props: { text: 'Surface 交互回调 · 长中文说明与真实命令白名单' } },
        { id: 'btn', type: 'Button', props: {
          label: '创建任务', action_id: 'task.create',
          command: { type: 'task.create', payload: { goal: 'Surface 回调创建的真实任务' } },
        } },
      ],
    };
    const res = await apiPost('/v3/surfaces', doc);
    if (!res.ok || !res.body?.accepted) {
      setSurfaceResult(`Surface 拒绝：HTTP ${res.status}`);
      return;
    }
    const sid = res.body.surface_id;
    const fetched = await apiGet(`/v3/surfaces/${sid}`);
    setSurfaceDoc(fetched);
    setSurfaceResult(`Surface 已注册：${sid}`);
  };

  const invokeSurfaceButton = async () => {
    const btn = (surfaceDoc?.components || []).find((c: any) => c.type === 'Button');
    if (!btn) { setSurfaceResult('未注册 Surface 按钮'); return; }
    const cmd = btn.props?.command || { type: 'task.create', payload: { goal: 'Surface 回调创建的真实任务' } };
    const res = await apiPost('/v3/commands', {
      client_id: 'canvas-surface',
      command_id: cmdId('surface'),
      type: cmd.type,
      target_id: '',
      payload: cmd.payload || {},
    });
    setSurfaceResult(`Surface 回调 HTTP ${res.status}：${JSON.stringify(res.body).slice(0, 120)}`);
    await loadSnapshot();
  };

  const palette = theme === 'dark' ? CANVAS_TOKENS.dark : CANVAS_TOKENS.light;

  return (
    <div data-theme={theme} style={{ display: 'flex', flexDirection: 'column', height: '100vh',
                  background: palette.bg, color: palette.text,
                  fontFamily: FONT_TOKENS.ui }}>
      <header className="canvas-header" style={{ height: 52, display: 'flex', alignItems: 'center', gap: 8,
                       padding: '0 16px', background: palette.header, borderBottom: `1px solid ${palette.border}` }}>
        <strong style={{ color: palette.accent }}>Rivulet Canvas</strong>
        <button onClick={() => setMode(mode === 'observe' ? 'edit' : 'observe')}
                data-testid="mode-toggle">{mode === 'observe' ? '观察模式' : '编辑模式'}</button>
        <button onClick={undo} data-testid="undo">撤销</button>
        <button onClick={redo} data-testid="redo">重做</button>
        <button onClick={() => { void connect(); }} data-testid="refresh">刷新快照</button>
        <button onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
                data-testid="theme-toggle">{theme === 'dark' ? '浅色主题' : '深色主题'}</button>
        <span data-testid="live-status" style={{ marginLeft: 'auto', fontSize: 12, color: palette.muted,
                                                  overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {status}{liveSeq > 0 ? ` · 实时 seq=${liveSeq}` : ''}
        </span>
      </header>
      <div style={{ flex: 1, display: 'flex', minHeight: 0 }}>
        <aside style={{ width: 224, background: palette.header, borderRight: `1px solid ${palette.border}`,
                        padding: 12, fontSize: 12, overflowY: 'auto', overflowWrap: 'anywhere' }} data-testid="node-library">
          <div style={{ color: palette.accent, marginBottom: 8 }}>任务树 / 节点库</div>
          {nodes.map(n => <div key={n.id} style={{ padding: '4px 0', wordBreak: 'break-word' }}>{String(n.data.title || n.id)}</div>)}
          <div data-testid="task-results" style={{ marginTop: 12, color: palette.muted }}>
            实时节点 {nodes.length} · 连接 {connected ? '在线' : '离线'}
          </div>
        </aside>
        <main style={{ flex: 1, minWidth: 0 }} data-testid="canvas-main">
          <ReactFlow
            nodes={nodes} edges={edges}
            onNodesChange={onNodesChange} onEdgesChange={onEdgesChange}
            onConnect={onConnect}
            nodesDraggable={true} edgesReconnectable={mode === 'edit'}
            deleteKeyCode={mode === 'edit' ? ['Backspace', 'Delete'] : null}
            fitView minZoom={0.25} maxZoom={2.0}
          >
            <Background color={theme === 'dark' ? '#35483d' : '#cdded2'} gap={22} />
            <MiniMap nodeColor={n => palette.status[String(n.data?.status)] || palette.accent} />
            <Controls />
          </ReactFlow>
        </main>
        <aside style={{ width: 320, background: palette.header, borderLeft: `1px solid ${palette.border}`,
                        padding: 12, fontSize: 12, overflowY: 'auto', overflowWrap: 'anywhere' }} data-testid="inspector">
          <div style={{ color: palette.accent, marginBottom: 8 }}>Inspector</div>
          <div>revision: {revision}</div>
          <div style={{ marginTop: 8 }}>
            <button data-testid="flow-panel-toggle" onClick={() => setFlowOpen(!flowOpen)}>
              {flowOpen ? '收起业务流程' : '展开业务流程'}
            </button>
          </div>
          {flowOpen && (
            <div data-testid="flow-panel" style={{ marginTop: 10, borderTop: `1px solid ${palette.border}`, paddingTop: 10 }}>
              <div style={{ color: palette.accent }}>Workflow 编辑 → 保存 → 发布 → 执行</div>
              <textarea data-testid="workflow-editor" value={workflowText}
                onChange={e => setWorkflowText(e.target.value)}
                style={{ width: '100%', height: 150, marginTop: 6, background: palette.bg,
                         color: palette.text, border: `1px solid ${palette.border}`, fontSize: 11 }} />
              <div style={{ display: 'flex', gap: 4, marginTop: 6 }}>
                <button data-testid="wf-save" onClick={() => void workflowAction('save_draft')}>保存草稿</button>
                <button data-testid="wf-publish" onClick={() => void workflowAction('publish')}>发布</button>
                <button data-testid="wf-start" onClick={() => void workflowAction('start')}>执行</button>
              </div>
              <div data-testid="wf-status" style={{ marginTop: 6, color: palette.muted, wordBreak: 'break-word' }}>{wfStatus}</div>
              <div style={{ color: palette.accent, marginTop: 12 }}>Surface 交互回调</div>
              <div style={{ display: 'flex', gap: 4, marginTop: 6 }}>
                <button data-testid="surface-post" onClick={() => void submitSurface()}>注册 Surface</button>
                <button data-testid="surface-invoke" onClick={() => void invokeSurfaceButton()}>触发回调</button>
              </div>
              <div data-testid="surface-result" style={{ marginTop: 6, color: palette.muted, wordBreak: 'break-word' }}>{surfaceResult}</div>
            </div>
          )}
          <div style={{ marginTop: 12, color: palette.accent }}>待审批（{approvals.length}）</div>
          <div data-testid="approval-list">
            {approvals.map(a => <div key={a.id || a.request_id} style={{ padding: '4px 0', wordBreak: 'break-word' }}>
              {a.id || a.request_id} · {a.kind || 'permission'}
            </div>)}
          </div>
          {selectedApproval || approvals.length ? (
            <div style={{ marginTop: 8 }}>
              <button onClick={() => void resolveApproval('deny')} data-testid="approval-deny">拒绝</button>
              <button onClick={() => void resolveApproval('allow_once')} data-testid="approval-allow">允许一次</button>
            </div>
          ) : <div style={{ marginTop: 12, color: palette.muted }}>选择审批节点查看动作、目标、有效期</div>}
        </aside>
      </div>
      <footer style={{ height: 28, background: palette.header, borderTop: `1px solid ${palette.border}`,
                       padding: '0 12px', fontSize: 11, color: palette.muted,
                       display: 'flex', alignItems: 'center' }}>Rivulet V3 · loopback only</footer>
    </div>
  );
}

function App() {
  return <ReactFlowProvider><CanvasInner /></ReactFlowProvider>;
}

createRoot(document.getElementById('root')!).render(<App />);
