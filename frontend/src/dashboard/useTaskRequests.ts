import { useCallback, useEffect, useState } from 'react';
import type { NewTask } from '../components/TasksView';
import type { E2EDecoder } from '../e2e';
import { dashboardTag, dashboardTaskKey } from '../taskKey';
import type { Task, TaskReply, TaskRequest } from '../types';
import type { RelayPaths } from './relayPaths';
import { TaskReplies, addTaskRequest, cancelTaskRequest } from './taskRequests';
import { areasIgnored, taskRefusal } from './taskReducer';

interface Options {
  connected: boolean;
  /** The room is end-to-end encrypted: a task's text must go out sealed. */
  e2e: boolean;
  hasKey: boolean;
  tasks: Record<string, Task>;
  paths: RelayPaths;
  /** The room's socket while it is open. */
  openSocket: () => WebSocket | null;
  /** The live connection's decoder: it seals tasks in an e2e room. */
  decoder: () => E2EDecoder | undefined;
  showToast: (message: string) => void;
}

interface TaskRequests {
  /** This browser's tag: the tasks it added carry it and can be cancelled here. */
  myTag: string | null;
  /** Why the Add task form is off, if it is. */
  addBlocked: string | null;
  addTask: (task: NewTask) => Promise<boolean>;
  cancelTask: (taskId: string) => Promise<void>;
  /** Stable; takes every task_reply. */
  onReply: (reply: TaskReply) => void;
}

/** Adds and cancels room tasks from this dashboard, and says how it went. */
export function useTaskRequests({
  connected,
  e2e,
  hasKey,
  tasks,
  paths,
  openSocket,
  decoder,
  showToast,
}: Options): TaskRequests {
  const [replies] = useState(() => new TaskReplies());
  const onReply = useCallback((reply: TaskReply) => replies.answer(reply), [replies]);
  const [myTag, setMyTag] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    dashboardTag(dashboardTaskKey())
      .then((tag) => {
        if (live) setMyTag(tag);
      })
      .catch(() => {});
    return () => {
      live = false;
    };
  }, []);

  /** Send one task frame and wait for its task_reply (null: none came). */
  const sendTaskFrame = (frame: TaskRequest): Promise<TaskReply | null> => {
    const ws = openSocket();
    if (!ws) showToast('Not connected, try again');
    if (!ws || !connected) return Promise.resolve(null);
    const reply = replies.wait(frame.request_id);
    ws.send(JSON.stringify(frame));
    return reply;
  };

  const addTask = async (task: NewTask): Promise<boolean> => {
    const repoIds = [...paths.repoIds(), ...Object.values(tasks).map((t) => t.repo_id ?? '')];
    const frame = addTaskRequest(task, repoIds, dashboardTaskKey());
    if (e2e) {
      const sealer = decoder();
      if (!sealer?.hasKey) {
        showToast('Open the room with its key to add tasks');
        return false;
      }
      try {
        const sealed = await sealer.sealTask(task);
        Object.assign(frame, { title: '', body: '', files: sealed.files, e2e: sealed.e2e });
        if (sealed.areas.length) frame.areas = sealed.areas;
      } catch {
        showToast('Could not encrypt the task');
        return false;
      }
    }
    const reply = await sendTaskFrame(frame);
    if (!reply) {
      showToast('No answer from the relay, task not added');
      return false;
    }
    if (!reply.ok) {
      showToast(taskRefusal(reply.reason));
      return false;
    }
    if (reply.task?.dashboard_tag) setMyTag(reply.task.dashboard_tag);
    const added = `Added ${reply.task?.task_id ?? 'the task'}`;
    // Nobody should believe a directory is reserved when it is not.
    const ignored = areasIgnored(task.areas, reply.task);
    showToast(ignored ? `${added}, but this relay does not support areas, so none are reserved` : added);
    return true;
  };

  const cancelTask = async (taskId: string) => {
    const reply = await sendTaskFrame(cancelTaskRequest(taskId, dashboardTaskKey()));
    if (!reply) showToast('No answer from the relay');
    else showToast(reply.ok ? `Cancelled ${taskId}` : taskRefusal(reply.reason));
  };

  const addBlocked = !connected
    ? 'Connect to the room to add tasks.'
    : e2e && !hasKey
      ? 'This room is end-to-end encrypted: open it with the room key to add tasks.'
      : null;

  return { myTag, addBlocked, addTask, cancelTask, onReply };
}
