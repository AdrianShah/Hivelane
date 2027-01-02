import { useEffect, useState } from 'react';
import { isCommandMenuKey } from './commands';

/** Whether the command menu is open; ⌘K / Ctrl+K toggles it from anywhere. */
export function useCommandMenu(): [boolean, (open: boolean) => void] {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!isCommandMenuKey(event)) return;
      event.preventDefault();
      setOpen((prev) => !prev);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);
  return [open, setOpen];
}
