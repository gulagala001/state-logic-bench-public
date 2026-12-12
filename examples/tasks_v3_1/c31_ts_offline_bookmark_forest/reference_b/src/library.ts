import { existsSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import type { Bookmark, Edit, Library } from './protocol.ts';

type Ranked = { op: Edit; depth: number };

// Join independent registers by causal depth. A concurrent tie favors the
// smaller ID. In particular, arrival order never determines a winner.
function project(log: Map<string, Edit>): Bookmark[] {
  const ranked: Ranked[] = [];
  const unresolved = new Set(log.values());
  const depth = new Map<string, number>();
  while (unresolved.size) {
    const before = unresolved.size;
    for (const op of unresolved) {
      if (!op.after.every(id => depth.has(id))) continue;
      const level = 1 + op.after.reduce((d, id) => Math.max(d, depth.get(id)!), 0);
      depth.set(op.id, level);
      unresolved.delete(op);
      ranked.push({ op, depth: level });
    }
    if (before === unresolved.size) break;
  }
  ranked.sort((a, b) => b.depth - a.depth || (a.op.id < b.op.id ? -1 : 1));

  const names = new Map<string, string>();
  const moves = new Map<string, string>();
  const trash = new Map<string, boolean>();
  const nodes = new Map<string, Bookmark>();
  for (const { op } of ranked) {
    const id = op.item;
    switch (op.kind) {
      case 'rename': if (!names.has(id)) names.set(id, op.title); break;
      case 'move': if (!moves.has(id)) moves.set(id, op.parent); break;
      case 'trash':
      case 'restore': if (!trash.has(id)) trash.set(id, op.kind === 'trash'); break;
      case 'add':
        nodes.set(id, { item: id, parent: op.parent, url: op.url, title: names.get(id) ?? op.title,
          trashed: trash.get(id) ?? false });
    }
  }

  // Initial attachments are already a tree. A proposed parent can be temporarily
  // blocked by a descendant that has itself moved away; retry until fixed.
  let changed: boolean;
  do {
    changed = false;
    for (const [item, dest] of moves) {
      let at = dest;
      while (at !== 'root' && at !== item) at = nodes.get(at)!.parent;
      if (at === item) continue;
      nodes.get(item)!.parent = dest;
      moves.delete(item);
      changed = true;
    }
  } while (changed);

  const children = new Map<string, Bookmark[]>();
  for (const node of nodes.values()) {
    if (!children.has(node.parent)) children.set(node.parent, []);
    children.get(node.parent)!.push(node);
  }
  const result: Bookmark[] = [];
  const stack = [['root', 'root']];
  while (stack.length) {
    const [owner, visible] = stack.pop()!;
    for (const node of children.get(owner) ?? []) {
      result.push({ ...node, parent: visible });
      stack.push([node.item, node.trashed ? visible : node.item]);
    }
  }
  return result;
}

export function openLibrary(dir: string): Library {
  const path = join(dir, 'library.json');
  const staging = join(dir, 'incoming');
  const saved: Edit[] = existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : [];
  let log = new Map(saved.map(e => [e.id, e]));
  let view = project(log);
  return {
    edits: () => [...log.values()],
    items: () => view,
    receive(packet) {
      const merged = new Map(log);
      for (const edit of packet) {
        if (merged.has(edit.id) && !isDeepStrictEqual(merged.get(edit.id), edit)) return false;
        merged.set(edit.id, edit);
      }
      if (merged.size === log.size) return true;
      const items = project(merged);
      writeFileSync(staging, JSON.stringify([...merged.values()]), { flush: true });
      renameSync(staging, path);
      log = merged;
      view = items;
      return true;
    },
  };
}
