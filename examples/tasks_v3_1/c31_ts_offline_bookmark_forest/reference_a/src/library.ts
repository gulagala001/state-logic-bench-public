import { DatabaseSync } from 'node:sqlite';
import { join } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import type { Bookmark, Edit, Library } from './protocol.ts';

function replay(edits: Edit[]): Bookmark[] {
  const waiting = new Map<string, Edit[]>();
  const counts = new Map<string, number>();
  const ready: Edit[] = [];
  for (const e of edits) {
    counts.set(e.id, e.after.length);
    if (!e.after.length) ready.push(e);
    for (const dependency of e.after) {
      if (!waiting.has(dependency)) waiting.set(dependency, []);
      waiting.get(dependency)!.push(e);
    }
  }
  // Among currently available operations, choose the smallest opaque ID.
  // A missing predecessor keeps the entire subsequent branch out of the view.
  const tree = new Map<string, Bookmark>();
  while (ready.length) {
    ready.sort((a, b) => a.id === b.id ? 0 : a.id < b.id ? 1 : -1);
    const e = ready.pop()!;
    const item = tree.get(e.item)!;
    if (e.kind === 'add') {
      tree.set(e.item, { item: e.item, title: e.title, url: e.url, parent: e.parent, trashed: false });
    } else if (e.kind === 'move') {
      let cursor = e.parent;
      while (cursor !== 'root' && cursor !== e.item) cursor = tree.get(cursor)!.parent;
      if (cursor === 'root') item.parent = e.parent;
    } else if (e.kind === 'rename') item.title = e.title;
    else item.trashed = e.kind === 'trash';
    for (const child of waiting.get(e.id) ?? []) {
      const remaining = counts.get(child.id)! - 1;
      counts.set(child.id, remaining);
      if (!remaining) ready.push(child);
    }
  }
  return [...tree.values()].map(item => {
    let parent = item.parent;
    while (parent !== 'root' && tree.get(parent)!.trashed) parent = tree.get(parent)!.parent;
    return { ...item, parent };
  });
}

export function openLibrary(dir: string): Library {
  const db = new DatabaseSync(join(dir, 'edits.sqlite'));
  db.exec('CREATE TABLE IF NOT EXISTS edits (id TEXT PRIMARY KEY, payload TEXT NOT NULL)');
  const lookup = db.prepare('SELECT payload FROM edits WHERE id=?');
  const insert = db.prepare('INSERT INTO edits VALUES (?,?)');
  const all = db.prepare('SELECT payload FROM edits');
  const edits = () => all.all().map(row => JSON.parse(row.payload as string) as Edit);
  return {
    edits,
    items: () => replay(edits()),
    receive(packet) {
      db.exec('BEGIN IMMEDIATE');
      try {
        for (const edit of packet) {
          const old = lookup.get(edit.id);
          if (old) {
            if (!isDeepStrictEqual(JSON.parse(old.payload as string), edit)) {
              db.exec('ROLLBACK');
              return false;
            }
          } else insert.run(edit.id, JSON.stringify(edit));
        }
        db.exec('COMMIT');
        return true;
      } catch (error) {
        db.exec('ROLLBACK');
        throw error;
      }
    },
  };
}
