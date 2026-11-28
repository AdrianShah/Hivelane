/**
 * Merge order advice on the dashboard: the relay's suggested landing order
 * for the room's unpushed work (server/merge_order.py), asked for with
 * merge_order_request and answered with one merge_order frame.
 *
 * Pure helpers: when to ask again, how a frame's hashes become names (the
 * E2EDecoder passes its own lookup), and which rows the panel shows. In an
 * e2e room the relay only sees h: hashes; a dashboard with the key shows the
 * names it learned from the members' pending blobs, one without shows the
 * decoder's short placeholders. The order itself is the same either way.
 */
import type { MergeOrder, MergeOrderRequest, MergePlan, MergeStep } from '../types';

/** Asked again this long after the last pending_update (a burst asks once). */
export const MERGE_ORDER_DEBOUNCE_MS = 2500;
/** A relay's per-socket interval is 2 s; a rate_limited answer is retried after this. */
export const MERGE_ORDER_RETRY_MS = 3000;

let counter = 0;

/** A request this tab minted (`dash-mo-…`). */
export function mergeOrderRequest(repoId = ''): MergeOrderRequest {
  counter += 1;
  return { type: 'merge_order_request', request_id: `dash-mo-${Date.now().toString(36)}-${counter}`, repo_id: repoId };
}

/** True for an answer to a request this tab sent. */
export function isOurAnswer(order: MergeOrder): boolean {
  return typeof order.request_id === 'string' && order.request_id.startsWith('dash-mo-');
}

/** The frame with every hash through name() and every sentence through text(). */
export function revealMergeOrder(
  order: MergeOrder,
  name: (value: string) => string,
  text: (value: string) => string,
): MergeOrder {
  const plans = (Array.isArray(order.plans) ? order.plans : []).map((plan) => ({
    ...plan,
    summary: text(String(plan.summary ?? '')),
    steps: (Array.isArray(plan.steps) ? plan.steps : []).map((step) => ({
      ...step,
      branch: name(String(step.branch ?? '')),
      reason: text(String(step.reason ?? '')),
      e2e: '',
    })),
    pairs: (Array.isArray(plan.pairs) ? plan.pairs : []).map((pair) => ({
      ...pair,
      summary: text(String(pair.summary ?? '')),
      files: (Array.isArray(pair.files) ? pair.files : []).map((file) => ({
        ...file,
        path: name(String(file.path ?? '')),
        symbols: (Array.isArray(file.symbols) ? file.symbols : []).map((s) => name(String(s))),
      })),
    })),
  }));
  return { ...order, plans };
}

/** Plans worth a panel: those where at least two people have something to order. */
export function orderedPlans(order: MergeOrder | null): MergePlan[] {
  if (!order || order.reason) return [];
  return (order.plans ?? []).filter((plan) => (plan.steps ?? []).some((step) => (step.group ?? -1) >= 0));
}

export interface MergeRow {
  /** 1-based place in the order, or null for "any time". */
  place: number | null;
  userId: string;
  branch: string;
  online: boolean;
  reason: string;
  rebaseOnto: string[];
}

/** The panel's rows for one plan: ordered steps numbered, the rest "any time". */
export function mergeRows(plan: MergePlan): MergeRow[] {
  let place = 0;
  return (plan.steps ?? []).map((step: MergeStep) => {
    const ordered = (step.group ?? -1) >= 0;
    if (ordered) place += 1;
    return {
      place: ordered ? place : null,
      userId: step.user_id,
      branch: step.branch ?? '',
      online: step.online !== false,
      reason: step.reason ?? '',
      rebaseOnto: step.rebase_onto ?? [],
    };
  });
}

/** What decodeMergeOrder needs of an E2EDecoder (kept structural for tests). */
export interface NameSource {
  learnFrom: (blobs: readonly unknown[]) => Promise<void>;
  name: (value: string) => string;
  text: (value: string) => string;
}

/** A merge_order answer readable: each step's pending blob opened, hashes named. */
export async function decodeMergeOrder(order: MergeOrder, names: NameSource): Promise<MergeOrder> {
  const blobs = (order.plans ?? []).flatMap((plan) => (plan.steps ?? []).map((step) => step.e2e));
  await names.learnFrom(blobs);
  return revealMergeOrder(order, (v) => names.name(v), (v) => names.text(v));
}
