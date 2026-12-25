import { useEffect, useRef } from 'react';
import Icon from '../components/Icon';
import {
  PLAN_OP_LABEL,
  planOp,
  planOwnerNote,
  planStripShown,
  planWords,
} from '../dashboard/planControl';
import type { PlanControl } from '../dashboard/usePlanControl';

const DOT = { draft: 'is-wait', live: 'is-live', paused: 'is-warn' } as const;

/**
 * The room-wide Pause, or an owner's Start / Resume, with what it does and why
 * it was refused. Renders nothing in a room without a brief, so any view can
 * place it. `compact` is for a page that already says which state the plan is in.
 */
export function PlanControls({ control, compact = false }: { control: PlanControl; compact?: boolean }) {
  const { brief, isOwner, connected, pending, refusal, run } = control;
  const text = useRef<HTMLDivElement>(null);
  const pressed = useRef(false);
  const state = brief?.state;

  // Someone who pauses without owning the room loses the button they pressed:
  // keep keyboard focus here rather than letting it fall back to the page.
  useEffect(() => {
    if (!pressed.current) return;
    pressed.current = false;
    if (document.activeElement === document.body) text.current?.focus();
  }, [state]);

  if (!state) return null;
  const words = planWords(state);
  const note = planOwnerNote(state, isOwner);
  const explained = [compact ? words.aside : words.detail, note].filter(Boolean).join(' ');
  const op = pending ?? planOp(state, isOwner);
  // aria-disabled, not disabled: a disabled button drops keyboard focus while
  // the request is on its way.
  const off = pending !== null || !connected;

  return (
    <div className={compact ? 'v3-plan is-compact' : 'v3-plan'}>
      <div className="v3-plan__text" ref={text} tabIndex={-1}>
        {compact ? null : (
          <p className="v3-plan__title">
            <span className={`v3-dot ${DOT[state]}`} aria-hidden="true" />
            {words.title}
          </p>
        )}
        {explained ? <p className="v3-label">{explained}</p> : null}
        {refusal ? (
          <p className="v3-plan__refusal" role="alert">
            <span className="v3-dot is-block" aria-hidden="true" /> {refusal}
          </p>
        ) : null}
      </div>
      {op ? (
        <button
          type="button"
          className={`v3-btn v3-btn--sm ${op === 'pause' ? 'v3-btn--secondary' : 'v3-btn--primary'}`}
          aria-disabled={off || undefined}
          aria-busy={pending !== null || undefined}
          title={connected ? undefined : 'Connect to the room first'}
          onClick={() => {
            if (off) return;
            pressed.current = true;
            void run(op);
          }}
        >
          <Icon name={op === 'pause' ? 'pause' : 'play'} size={14} />
          {pending ? PLAN_OP_LABEL[op].busy : PLAN_OP_LABEL[op].idle}
        </button>
      ) : null}
    </div>
  );
}

/**
 * The strip above the views: a draft or paused plan on every view but the Plan
 * view, a live one on the main view. The hidden line tells a screen reader
 * about a pause on views where the strip only now appears.
 */
export function PlanStrip({ control, view }: { control: PlanControl; view: string }) {
  if (!control.brief) return null;
  return (
    <>
      <span className="sr-only" aria-live="polite">
        {planWords(control.brief.state).title}
      </span>
      {planStripShown(control.brief, view) ? (
        <section className="v3-plan-strip" aria-label="Team plan">
          <PlanControls control={control} />
        </section>
      ) : null}
    </>
  );
}
