/**
 * Shapes OpenAPI doesn't cover: SSE frames (docs/S1_SPEC.md §Events). Everything else
 * comes from schema.d.ts (`npm run gen:api`) via the `S` types in client.ts.
 */

/** One SSE frame from /api/projects/{pid}/events. */
export interface BusEvent {
  type: string; actor?: string; ts?: number; project_id?: string;
  [key: string]: unknown;
}
