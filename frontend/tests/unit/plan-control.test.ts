/**
 * The team plan's pause control: which brief frames count, who may press what,
 * what the words promise, matching replies to requests, and the lane marker.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  PlanRequests,
  applyBriefReply,
  heldPlanTask,
  heldPlanTaskLabel,
  planKey,
  planOp,
  planOwnerNote,
  planRefusal,
  planRequest,
  planStripShown,
  planWords,
  type PlanRequest,
} from '../../src/dashboard/planControl.ts';
import type { Brief, BriefState, Task } from '../../src/types.ts';

function brief(state: BriefState, extra: Partial<Brief> = {}): Brief {
  return {
    rev: 2,
    state,
    title: 'Todo app',
    goal: '',
    stack: '',
    constraints: '',
    out_of_scope: '',
    contracts: '',
    author: 'ada',
    updated_at: 100,
    ...extra,
  };
}

function task(id: string, extra: Partial<Task> = {}): Task {
  return {
    task_id: id,
    title: `Title ${id}`,
    files: [],
    depends_on: [],
    status: 'claimed',
    created_by: 'ada',
    created_at: 1,
    updated_at: 1,
    claimer: 'ada',
    notes: [],
    plan_rev: 1,
    ...extra,
  };
}

test('an accepted reply moves the state but never replaces decrypted text', () => {
  const live = brief('live', { title: 'decrypted' });
  const next = applyBriefReply(live, brief('paused', { title: '', e2e: '3.blob', updated_at: 101 }));
  assert.equal(next?.state, 'paused');
  assert.equal(next?.title, 'decrypted');
  assert.equal(next?.updated_at, 101);
  // Nothing to apply, another revision, or older than what arrived since.
  assert.equal(applyBriefReply(live, undefined), live);
  assert.equal(applyBriefReply(live, brief('paused', { rev: 3 })), live);
  assert.equal(applyBriefReply(live, brief('paused', { updated_at: 99 })), live);
  assert.equal(applyBriefReply(live, brief('archived' as BriefState, { updated_at: 101 })), live);
  assert.equal(applyBriefReply(null, live), null);
});

test('anyone may pause; only an owner may start or resume', () => {
  assert.equal(planOp('live', false), 'pause');
  assert.equal(planOp('live', true), 'pause');
  assert.equal(planOp('draft', false), null);
  assert.equal(planOp('paused', false), null);
  assert.equal(planOp('draft', true), 'start');
  assert.equal(planOp('paused', true), 'resume');
  for (const state of ['draft', 'live', 'paused'] as const) {
    assert.equal(planOwnerNote(state, true), null);
    assert.match(planOwnerNote(state, false) ?? '', /only the room owner/);
  }
});

test('the words say pausing leaves running agents alone', () => {
  assert.match(planWords('live').detail, /does not interrupt an agent/);
  assert.match(planWords('live').aside, /does not interrupt an agent/);
  assert.match(planWords('paused').detail, /already on a task carries on/);
  assert.match(planWords('paused').aside, /already on a task carries on/);
  assert.match(planWords('paused').detail, /claim tasks by hand/);
  assert.match(planWords('draft').detail, /Nobody can claim/);
});

test('the strip: draft and paused everywhere but the Plan view, live on the main view', () => {
  assert.equal(planStripShown(null, 'dashboard'), false);
  assert.equal(planStripShown(brief('live'), 'dashboard'), true);
  assert.equal(planStripShown(brief('live'), 'tasks'), false);
  for (const state of ['draft', 'paused'] as const) {
    assert.equal(planStripShown(brief(state), 'dashboard'), true);
    assert.equal(planStripShown(brief(state), 'timeline'), true);
    assert.equal(planStripShown(brief(state), 'plan'), false);
  }
});

test('a refusal belongs to the plan as it was', () => {
  assert.equal(planKey(null), '');
  assert.equal(planKey(brief('live')), planKey(brief('live', { title: 'other' })));
  assert.notEqual(planKey(brief('live')), planKey(brief('paused')));
  assert.notEqual(planKey(brief('live')), planKey(brief('live', { updated_at: 101 })));
});

test('refusals in words; an unknown reason is shown, cut short', () => {
  assert.match(planRefusal('resume', 'not_allowed'), /Only the room owner can resume/);
  assert.match(planRefusal('pause', 'not_allowed'), /did not let this dashboard pause/);
  assert.match(planRefusal('pause', 'none'), /no plan/);
  assert.match(planRefusal('pause', 'rate_limited'), /Too fast/);
  assert.equal(planRefusal('pause', ''), 'The relay refused.');
  assert.equal(planRefusal('pause', undefined), 'The relay refused.');
  assert.ok(planRefusal('pause', 'x'.repeat(5000)).length < 120);
});

test('a request is settled by its own reply only', async () => {
  const requests = new PlanRequests();
  const sent: PlanRequest[] = [];
  const answer = requests.ask('pause', 4, (frame) => {
    sent.push(frame);
    return true;
  });
  assert.equal(requests.busy, true);
  assert.deepEqual(Object.keys(sent[0]).sort(), ['op', 'request_id', 'type']);
  assert.equal(sent[0].type, 'brief');
  assert.equal(sent[0].op, 'pause');
  assert.equal(requests.answer({ type: 'brief_reply', request_id: 'someone-else', ok: true }), false);
  assert.equal(requests.busy, true);
  const reply = { type: 'brief_reply', request_id: sent[0].request_id, ok: false, reason: 'rate_limited' } as const;
  assert.equal(requests.answer(reply), true);
  assert.equal(await answer, reply);
  assert.equal(requests.busy, false);
  // The same reply again answers nothing.
  assert.equal(requests.answer(reply), false);
});

test('no socket, or no answer in time, frees the control again', async () => {
  const requests = new PlanRequests();
  assert.equal(await requests.ask('start', 4, () => false), 'unsent');
  assert.equal(requests.busy, false);
  let id = '';
  const lost = requests.ask(
    'start',
    4,
    (frame) => {
      id = frame.request_id;
      return true;
    },
    5,
  );
  assert.equal(await lost, null);
  assert.equal(requests.busy, false);
  assert.equal(requests.answer({ type: 'brief_reply', request_id: id, ok: true }), false);
});

test('the lane marker names the plan task claimed last, never a hand-added one', () => {
  assert.equal(heldPlanTask([]), null);
  assert.equal(heldPlanTask([task('T1', { plan_rev: 0 }), task('T2', { plan_rev: undefined })]), null);
  const one = heldPlanTask([task('T3'), task('T9', { plan_rev: 0 })]);
  assert.equal(one && heldPlanTaskLabel(one), 'Plan task T3 · Title T3');
  const two = heldPlanTask([task('T3'), task('T4', { title: '' })]);
  assert.equal(two && heldPlanTaskLabel(two), 'Plan task T4 · encrypted task · +1 more');
});

test('starting and resuming name the revision on screen; a pause never does', () => {
  assert.equal(planRequest('start', 4).base_rev, 4);
  assert.equal(planRequest('resume', 4).base_rev, 4);
  assert.equal('base_rev' in planRequest('pause', 4), false);
  assert.notEqual(planRequest('pause', 4).request_id, planRequest('pause', 4).request_id);
});
