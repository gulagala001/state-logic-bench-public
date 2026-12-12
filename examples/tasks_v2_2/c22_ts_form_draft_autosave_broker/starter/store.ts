import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import type { Draft } from './draft.ts';

export type Store = Map<string, Draft>;

const storePath = (dir: string): string => join(dir, 'drafts.json');

export function initStore(dir: string): void {
  mkdirSync(dir, { recursive: true });
  if (!existsSync(storePath(dir))) saveStore(dir, new Map());
}

export function loadStore(dir: string): Store {
  const docs = JSON.parse(readFileSync(storePath(dir), 'utf8')) as Record<string, Draft>;
  return new Map(Object.entries(docs));
}

export function saveStore(dir: string, store: Store): void {
  writeFileSync(storePath(dir), JSON.stringify(Object.fromEntries(store)), 'utf8');
}
