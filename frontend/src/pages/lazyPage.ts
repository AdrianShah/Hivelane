import { lazy, type ComponentType, type LazyExoticComponent } from 'react';
import { importPage } from '../pageLoad';
import PageUnavailable from './PageUnavailable';

/** A page whose code is downloaded when its route opens (see pageLoad.ts). */
export function lazyPage(
  page: string,
  load: () => Promise<{ default: ComponentType }>,
): LazyExoticComponent<ComponentType> {
  return lazy(async () => (await importPage(page, load)) ?? { default: PageUnavailable });
}
