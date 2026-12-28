import { z } from 'zod';

/** rivulet.graph.v1 —— 与 Python schema 双重验证（第09章）。 */
export const NodeSchema = z.object({
  id: z.string().min(1),
  type: z.enum(['trigger', 'task', 'run', 'tool', 'approval', 'artifact',
                'condition', 'timer', 'note']),
  label: z.string().max(200),
  status: z.enum(['idle', 'queued', 'running', 'waiting', 'success',
                  'failed', 'cancelled', 'unknown']),
  position: z.object({ x: z.number(), y: z.number() }),
  data: z.record(z.string(), z.unknown()).default({}),
  ref: z.object({ kind: z.string(), id: z.string() }).default({ kind: '', id: '' }),
});
export type GraphNodeDTO = z.infer<typeof NodeSchema>;

export const EdgeSchema = z.object({
  id: z.string().min(1),
  source: z.string().min(1),
  target: z.string().min(1),
  source_handle: z.string().default(''),
  target_handle: z.string().default(''),
  kind: z.enum(['dependency', 'causal', 'data', 'control']),
});
export type GraphEdgeDTO = z.infer<typeof EdgeSchema>;

export const GraphSnapshotSchema = z.object({
  version: z.literal('rivulet.graph.v1'),
  graph_id: z.string(),
  revision: z.number().int().nonnegative(),
  watermark: z.number().int().nonnegative(),
  nodes: z.array(NodeSchema).max(500),
  edges: z.array(EdgeSchema).max(1000),
  viewport: z.object({ x: z.number(), y: z.number(), zoom: z.number().min(0.25).max(2) }),
});
export type GraphSnapshotDTO = z.infer<typeof GraphSnapshotSchema>;

export const GraphPatchSchema = z.object({
  graph_id: z.string(),
  base_revision: z.number().int().nonnegative(),
  revision: z.number().int().nonnegative(),
  ops: z.array(z.object({
    op: z.enum(['upsert_node', 'remove_node', 'upsert_edge', 'remove_edge', 'set_viewport']),
    id: z.string().optional(),
    position: z.object({ x: z.number(), y: z.number() }).optional(),
    viewport: z.object({ x: z.number(), y: z.number(), zoom: z.number() }).optional(),
    edge: EdgeSchema.optional(),
  })).min(1).max(256),
});

/** rivulet.surface.v1 —— 组件白名单与深度限制（zod 4）。 */
export const SurfaceComponentSchema: z.ZodType<SurfaceComponentDTO> = z.lazy(() =>
  z.object({
    id: z.string().min(1),
    type: z.enum(['Text', 'Markdown', 'Stack', 'Grid', 'Card', 'Table', 'Metric',
                  'Progress', 'Input', 'Select', 'Checkbox', 'Button',
                  'ArtifactLink', 'Chart']),
    props: z.record(z.string(), z.unknown()).default({}),
    children: z.array(z.string()).default([]),
    bindings: z.record(z.string(), z.string().regex(/^(\/[^/]*)*$/)).default({}),
  })
);
export interface SurfaceComponentDTO {
  id: string;
  type: 'Text' | 'Markdown' | 'Stack' | 'Grid' | 'Card' | 'Table' | 'Metric' |
        'Progress' | 'Input' | 'Select' | 'Checkbox' | 'Button' | 'ArtifactLink' | 'Chart';
  props: Record<string, unknown>;
  children: string[];
  bindings: Record<string, string>;
}

export const SurfaceSchema = z.object({
  version: z.literal('rivulet.surface.v1'),
  surface_id: z.string(),
  revision: z.number().int().nonnegative(),
  root_id: z.string(),
  components: z.array(SurfaceComponentSchema).max(200),
  data: z.record(z.string(), z.unknown()).default({}),
});
export type SurfaceDTO = z.infer<typeof SurfaceSchema>;
