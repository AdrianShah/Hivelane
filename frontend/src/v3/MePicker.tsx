import { mainNames } from '../dashboard/identity';
import type { V3Model } from './model';

/**
 * "Which one is you?" People first; agent lanes are listed too, for someone
 * whose own name happens to look like a lane of another ("sam-lee" and "sam").
 */
export default function MePicker({ model, also = [] }: { model: V3Model; also?: string[] }) {
  const { me, log, lanes, actions } = model;
  const ids = [...new Set([...Object.keys(log.agents), ...lanes.map((lane) => lane.id), ...also, ...(me ? [me] : [])])];
  const people = mainNames(ids);
  const rest = ids.filter((id) => !people.includes(id)).sort();
  const option = (id: string) => (
    <option key={id} value={id}>
      {id}
    </option>
  );
  return (
    <select
      className="v3-me"
      aria-label="Your name in this room"
      value={me}
      onChange={(event) => actions.setMe(event.target.value)}
    >
      <option value="">{me ? 'Nobody (just watching)' : 'Choose your name'}</option>
      {people.map(option)}
      {rest.length > 0 ? <optgroup label="Agent lanes">{rest.map(option)}</optgroup> : null}
    </select>
  );
}
