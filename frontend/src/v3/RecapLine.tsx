import { useId, useState } from 'react';
import DiffLines from '../components/DiffLines';
import Icon from '../components/Icon';
import { clockTime, diffStat, relativeTime } from '../dashboard/people';
import { editsBehind } from '../dashboard/recap';
import type { RecapDetail } from '../dashboard/recapTypes';
import type { SessionLog } from '../dashboard/sessionLog';

export type RecapDot = 'is-block' | 'is-warn' | 'is-wait' | 'is-live' | 'is-idle';

/** Files opened up in one line's detail; a busy agent can have touched dozens. */
const MAX_FILES = 8;

function Detail({ id, log, detail }: { id: string; log: SessionLog; detail: RecapDetail }) {
  const files = detail.files.slice(0, MAX_FILES);
  const edits = editsBehind(log, { ...detail, files });
  const shown = new Set(edits.map((edit) => edit.file_path));
  const hidden = detail.files.length - files.length;
  return (
    <div id={id} className="v3-recap__detail">
      {detail.reason ? <p className="v3-recap__reason">{detail.reason}</p> : null}
      {edits.map((edit) => {
        const { added, removed } = diffStat(edit.diff);
        return (
          <details key={`${edit.user_id}|${edit.file_path}`} open={edits.length <= 2}>
            <summary>
              <code>{edit.file_path}</code>
              <span className="v3-faint">
                {edit.user_id} · {clockTime(edit.timestamp)}
              </span>
              <span className="v3-mono">
                <span className="diff-stat-add">+{added}</span> <span className="diff-stat-del">−{removed}</span>
              </span>
            </summary>
            <DiffLines diff={edit.diff} />
          </details>
        );
      })}
      {files
        .filter((file) => !shown.has(file))
        .map((file) => (
          <p key={file} className="v3-recap__file">
            <code>{file}</code> <span className="v3-faint">no edit to show</span>
          </p>
        ))}
      {hidden > 0 ? <p className="v3-faint v3-recap__file">and {hidden} more</p> : null}
    </div>
  );
}

/**
 * One line of the recap. It opens in place onto the edits behind it, because
 * after a reopen the other views hold only each member's latest state, while
 * the recap's own log has the room's history.
 */
export default function RecapLine({
  dot,
  text,
  still = '',
  note,
  timestamp = null,
  nowSeconds,
  log,
  detail,
}: {
  dot: RecapDot;
  text: string;
  /** How it stands now, like "still held". */
  still?: string;
  note?: string | null;
  timestamp?: number | null;
  nowSeconds: number;
  log: SessionLog;
  detail: RecapDetail;
}) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const body = (
    <>
      <span>{text}</span>
      {still ? <strong> · {still}</strong> : null}
      {note ? <span className="v3-recap__note">{note}</span> : null}
      {timestamp == null ? null : <time>{relativeTime(timestamp, nowSeconds)}</time>}
    </>
  );
  return (
    <li>
      <span className={`v3-dot ${dot}`} />
      {detail.files.length === 0 ? (
        <div>{body}</div>
      ) : (
        <div>
          <button
            type="button"
            className="v3-recap__line"
            aria-expanded={open}
            aria-controls={open ? id : undefined}
            onClick={() => setOpen(!open)}
          >
            <span>{body}</span>
            <Icon name="chevron" size={14} />
          </button>
          {open ? <Detail id={id} log={log} detail={detail} /> : null}
        </div>
      )}
    </li>
  );
}
