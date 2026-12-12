import { createHash } from 'node:crypto';
import { closeSync, fsyncSync, openSync, readFileSync, realpathSync, renameSync, rmSync, writeFileSync, writeSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { errno, wait, withChannelLock } from './lock.ts';
import type { ChannelState } from './presence.ts';

export type Phase = 'before_commit' | 'after_commit';
export type Debug = { ms: number; phase: Phase };

function paths(dir: string, channel: string) {
  const key = createHash('sha256').update(channel, 'utf8').digest('hex');
  return { state: join(dir, `${key}.json`), stage: join(dir, `${key}.stage`), lock: join(dir, `${key}.lock`) };
}

function load(path: string, channel: string): ChannelState | undefined {
  let text: string;
  try { text = readFileSync(path, 'utf8'); }
  catch (error) {
    if (errno(error) === 'ENOENT') return undefined;
    throw error;
  }
  const state = JSON.parse(text);
  if (!state || state.channel !== channel || !Array.isArray(state.members) || !Array.isArray(state.events)) {
    throw new Error('Invalid channel snapshot. Refusing to overwrite it.');
  }
  return state;
}

function empty(channel: string): ChannelState { return { channel, members: [], events: [] }; }

function syncDirectoryTree(dir: string): void {
  // Sync the leaf for the state rename and ancestors for any newly created
  // data-directory links (including links a crashed first writer created).
  let current = realpathSync(dir);
  for (;;) {
    const fd = openSync(current, 'r');
    try { fsyncSync(fd); }
    finally { closeSync(fd); }
    const parent = dirname(current);
    if (parent === current) return;
    current = parent;
  }
}

export function readChannel(dir: string, channel: string): ChannelState {
  // Opening the committed path once pins the old or new inode, never the
  // staging inode. Readers do not wait behind a paused writer.
  const state = load(paths(dir, channel).state, channel);
  if (!state) return empty(channel);
  // Also cover a read racing a writer between rename and directory fsync.
  syncDirectoryTree(dir);
  return state;
}

function pause(debug: Debug | undefined, phase: Phase): void {
  if (debug?.phase !== phase) return;
  writeSync(2, JSON.stringify({ event: 'commit_pause', phase }) + '\n');
  wait(debug.ms);
}

function commit(dir: string, state: string, stage: string, room: ChannelState, debug?: Debug): void {
  try {
    const fd = openSync(stage, 'wx', 0o600);
    try {
      writeFileSync(fd, JSON.stringify(room), 'utf8');
      fsyncSync(fd);
    } finally {
      closeSync(fd);
    }
    pause(debug, 'before_commit');
    renameSync(stage, state);
    syncDirectoryTree(dir);
    pause(debug, 'after_commit');
  } finally {
    rmSync(stage, { force: true });
  }
}

export function updateChannel<T>(dir: string, channel: string, action: (room: ChannelState) => T, debug?: Debug): T {
  const { state, stage, lock } = paths(dir, channel);
  return withChannelLock(lock, () => {
    // A leftover stage can only belong to a predecessor: its writer either
    // released the guard or was conclusively gone when we recovered it.
    rmSync(stage, { force: true });
    const room = load(state, channel) ?? empty(channel);
    const result = action(room);
    commit(dir, state, stage, room, debug);
    return result;
  });
}
