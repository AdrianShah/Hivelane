/**
 * The room's brief as the dashboard holds it: brief_update frames folded into
 * one record (null: the room has no plan). Pure, so it is unit-tested under
 * node --test.
 */
import type { Brief, BriefState, BriefUpdate } from '../types.ts';
import { BRIEF_TEXT_FIELDS } from '../e2e.ts';

/** Characters kept per field: well above what a brief may hold (about 8 KB in all). */
export const MAX_BRIEF_FIELD = 16_000;

const STATES: readonly BriefState[] = ['draft', 'live', 'paused'];

/** Characters that draw nothing but can reorder or hide the text around them. */
function isHidden(code: number): boolean {
  if (code < 0x20) return code !== 0x09 && code !== 0x0a;
  if (code >= 0x7f && code <= 0x9f) return true;
  return (
    code === 0x200e || code === 0x200f || (code >= 0x202a && code <= 0x202e) || (code >= 0x2066 && code <= 0x2069)
  );
}

/**
 * Teammate-written text as shown: bounded, without control characters or
 * bidirectional overrides. The relay cleans what it can read, but in an e2e
 * room it cannot read this, so the dashboard does it again.
 */
export function plainText(value: unknown, max: number): string {
  if (typeof value !== 'string') return '';
  let out = '';
  for (const char of value.slice(0, max * 2).replace(/\r\n?/g, '\n')) {
    if (out.length + char.length > max) break;
    if (!isHidden(char.codePointAt(0) ?? 0)) out += char;
  }
  return out.trim();
}

function finite(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

/**
 * Fold one brief_update. A snapshot older than the one held is ignored: feed
 * events queued before this dashboard joined can arrive after its catch-up.
 * Compared by time, not by revision, which starts over once a plan is cleared.
 */
export function applyBriefEvent(prev: Brief | null, event: BriefUpdate): Brief | null {
  const raw = event.brief;
  if (raw === null) return null;
  if (!raw || typeof raw !== 'object') return prev;
  const updatedAt = finite(raw.updated_at);
  if (prev && prev.updated_at > updatedAt) return prev;
  const next: Brief = {
    ...raw,
    rev: finite(raw.rev),
    // A state this build does not know promises nothing about who may claim.
    state: STATES.includes(raw.state) ? raw.state : 'draft',
    author: plainText(raw.author, 64),
    updated_at: updatedAt,
    started_at: finite(raw.started_at),
  };
  for (const field of BRIEF_TEXT_FIELDS) next[field] = plainText(raw[field], MAX_BRIEF_FIELD);
  return next;
}

/** Its text is still sealed: no room key here, or not the right one (e2e.ts). */
export function isLockedBrief(brief: Brief): boolean {
  return !!brief.e2e;
}
