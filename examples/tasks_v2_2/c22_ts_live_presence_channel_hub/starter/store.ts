import { closeSync, readFileSync, openSync, mkdirSync, writeSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import type { Room } from './presence.ts';

export type Phase = 'before_commit' | 'after_commit';
export type Debug = { ms: number; phase: Phase };
export type Store = Record<string, Room>;

export function load(dir: string): Store {
  try {
    return Object.assign(Object.create(null), JSON.parse(readFileSync(join(dir, 'hub.json'), 'utf8')));
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== 'ENOENT') throw err;
    return Object.create(null);
  }
}

async function pause({ phase, ms }: Debug) {
  writeSync(2, JSON.stringify({ event: 'commit_pause', phase }) + '\n');
  await delay(ms);
}

export async function save(dir: string, data: Store, debug?: Debug) {
  // Batch briefly so callers can paint while the room is being saved.
  await delay(20);
  mkdirSync(dir, { recursive: true });
  const path = join(dir, 'hub.json');
  const bytes = Buffer.from(JSON.stringify(data));
  if (debug?.phase === 'before_commit') {
    const fd = openSync(path, 'w');
    try {
      const end = Math.floor(bytes.length / 2);
      writeFileSync(fd, bytes.subarray(0, end));
      await pause(debug);
      writeFileSync(fd, bytes.subarray(end));
    } finally {
      closeSync(fd);
    }
  } else {
    writeFileSync(path, bytes);
    if (debug) await pause(debug);
  }
}
