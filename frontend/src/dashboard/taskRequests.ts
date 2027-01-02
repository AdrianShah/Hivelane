/**
 * The task frames a dashboard sends (add, cancel) and the relay's answers to
 * them, matched by request_id. Plain TypeScript, unit-tested under node --test
 * (tests/unit/task-requests.test.ts); useTaskRequests.ts sends them.
 */
import type { NewTask } from '../components/TasksView';
import type { TaskReply, TaskRequest } from '../types';

/** How long a task the dashboard sent waits for the relay's task_reply. */
export const TASK_REPLY_TIMEOUT_MS = 8_000;

/** An id this tab minted (`dash-…`). */
function requestId(): string {
  return `dash-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/**
 * `task` as a frame. It belongs to the room's repo, or to every repo when the
 * room has several (or none seen yet); `repoIds` are those of its files and tasks.
 */
export function addTaskRequest(task: NewTask, repoIds: readonly string[], dashboardKey: string): TaskRequest {
  const repos = new Set(repoIds.filter(Boolean));
  return {
    type: 'task',
    request_id: requestId(),
    op: 'create',
    title: task.title,
    body: task.body,
    files: task.files,
    ...(task.areas.length ? { areas: task.areas } : {}),
    depends_on: task.dependsOn,
    repo_id: repos.size === 1 ? [...repos][0] : '',
    suggested_for: task.suggestedFor,
    as_name: task.asName,
    dashboard_key: dashboardKey,
  };
}

export function cancelTaskRequest(taskId: string, dashboardKey: string): TaskRequest {
  return { type: 'task', request_id: requestId(), op: 'cancel', task_id: taskId, dashboard_key: dashboardKey };
}

/** task_reply waiters by request_id. */
export class TaskReplies {
  private readonly waiters = new Map<string, (reply: TaskReply | null) => void>();

  /** The answer to a frame about to be sent; null when none came in time. */
  wait(id: string, timeoutMs = TASK_REPLY_TIMEOUT_MS): Promise<TaskReply | null> {
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        this.waiters.delete(id);
        resolve(null);
      }, timeoutMs);
      this.waiters.set(id, (reply) => {
        clearTimeout(timer);
        resolve(reply);
      });
    });
  }

  /**
   * Take any task_reply. Only ids this tab minted (`dash-…`) are looked up,
   * and only a function the tab stored is called.
   */
  answer(reply: TaskReply): void {
    const id = typeof reply.request_id === 'string' ? reply.request_id : '';
    const waiter = id.startsWith('dash-') ? this.waiters.get(id) : undefined;
    if (typeof waiter !== 'function') return;
    this.waiters.delete(id);
    waiter(reply);
  }
}
