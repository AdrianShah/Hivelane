/**
 * Getting the code of a page that is only downloaded when its route opens.
 *
 * Its file name carries a hash of its content, and a deploy replaces the files.
 * A tab opened before the deploy asks for the old name and gets a 404 (or, on a
 * host that answers every path with the app, HTML that is not a script).
 * Reloading fetches index.html anew, which names the files there are now, so
 * that is done once, without asking. Never twice in a row: when the page still
 * does not load after a reload, the build or the connection is broken, and a
 * tab that reloads for ever would only hide that.
 *
 * Plain TypeScript, unit-tested under node --test (tests/unit/page-load.test.ts).
 */
const RELOADED_PREFIX = 'hivelane:reloaded-for:';

/** What this needs of the browser tab; tests pass their own. */
export interface Tab {
  /** This tab's sessionStorage. Throws where storage is blocked. */
  storage: () => Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>;
  online: () => boolean;
  reload: () => void;
}

const thisTab: Tab = {
  storage: () => window.sessionStorage,
  online: () => navigator.onLine,
  reload: () => window.location.reload(),
};

/** Notes that the tab reloads for `page`; false if it just did, or cannot tell. */
function mayReload(page: string, tab: Tab): boolean {
  // Offline, a reload would replace a page that works by the browser's error.
  if (!tab.online()) return false;
  try {
    const storage = tab.storage();
    if (storage.getItem(RELOADED_PREFIX + page) != null) return false;
    storage.setItem(RELOADED_PREFIX + page, '1');
    return true;
  } catch {
    return false;
  }
}

/**
 * The module `load` imports, or null when it cannot be had. Does not settle
 * when the tab is about to reload, so what is on screen stays until then.
 */
export async function importPage<M>(page: string, load: () => Promise<M>, tab: Tab = thisTab): Promise<M | null> {
  let module: M;
  try {
    module = await load();
  } catch (err) {
    console.warn(`Could not load the ${page} page`, err);
    if (!mayReload(page, tab)) return null;
    tab.reload();
    return new Promise<never>(() => {});
  }
  try {
    // It loads: the next deploy gets its own reload.
    tab.storage().removeItem(RELOADED_PREFIX + page);
  } catch {
    // No storage: nothing was noted either.
  }
  return module;
}
