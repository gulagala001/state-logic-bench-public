import { randomUUID } from 'node:crypto';
import {
  closeSync, mkdirSync, openSync, readdirSync, readFileSync, realpathSync, renameSync, rmdirSync, rmSync, statSync, unlinkSync,
} from 'node:fs';
import { join } from 'node:path';

const errno = (error: unknown) => (error as NodeJS.ErrnoException).code;
const waitCell = new Int32Array(new SharedArrayBuffer(4));
const ownerPattern = /^owner-(\d+)-(\d+|unknown)-[0-9a-f-]{36}$/;

function linuxProcess(pid: number): { state: string; start: string } | undefined {
  if (process.platform !== 'linux') return undefined;
  try {
    // The parenthesized command may itself contain spaces or closing parens.
    const stat = readFileSync(`/proc/${pid}/stat`, 'utf8');
    const fields = stat.slice(stat.lastIndexOf(')') + 2).trim().split(/\s+/);
    return { state: fields[0], start: fields[19] }; // fields 3 and 22
  } catch (error) {
    if (['ENOENT', 'ESRCH', 'EACCES', 'EPERM'].includes(errno(error) ?? '')) return undefined;
    throw error;
  }
}

function isDead(owner: string): boolean {
  const match = ownerPattern.exec(owner);
  if (!match) return false;
  const pid = Number(match[1]);
  try {
    process.kill(pid, 0);
  } catch (error) {
    if (errno(error) === 'ESRCH') return true;
    if (errno(error) === 'EPERM') return false;
    throw error;
  }
  const identity = linuxProcess(pid);
  return identity !== undefined && (
    identity.state === 'Z' || identity.state === 'X' ||
    (match[2] !== 'unknown' && identity.start !== match[2])
  );
}

function tryRemoveEmpty(path: string): void {
  try { rmdirSync(path); }
  catch (error) {
    if (!['ENOENT', 'ENOTEMPTY', 'EEXIST'].includes(errno(error) ?? '')) throw error;
  }
}

function release(guard: string, owner: string): void {
  try { unlinkSync(join(guard, owner)); }
  catch (error) { if (errno(error) !== 'ENOENT') throw error; }
  // A late reaper can remove only its exact owner marker, and can never
  // remove a replacement guard: a held guard is nonempty at all times.
  tryRemoveEmpty(guard);
}

function reap(guard: string): void {
  let owners: string[];
  try { owners = readdirSync(guard); }
  catch (error) {
    if (errno(error) === 'ENOENT') return;
    throw error;
  }
  for (const owner of owners) if (isDead(owner)) release(guard, owner);
}

function withLock<T>(dir: string, run: () => T): T {
  const parent = join(dir, '.notes-locks');
  const guard = join(parent, 'held');
  mkdirSync(parent, { recursive: true, mode: 0o700 });
  for (const candidate of readdirSync(parent)) {
    if (isDead(candidate)) rmSync(join(parent, candidate), { recursive: true, force: true });
  }
  const started = linuxProcess(process.pid)?.start ?? 'unknown';
  const owner = `owner-${process.pid}-${started}-${randomUUID()}`;
  const prepared = join(parent, owner);
  mkdirSync(prepared, { mode: 0o700 });
  try {
    const marker = join(prepared, owner);
    // Prepare a nonempty directory, then atomically rename it into place.
    // POSIX rename cannot replace another owner's nonempty directory. There
    // is no phase in which a lock is held but its owner is not yet recorded.
    const fd = openSync(marker, 'wx', 0o600);
    closeSync(fd);
    const deadline = performance.now() + 30_000;
    for (;;) {
      try { renameSync(prepared, guard); break; }
      catch (error) {
        if (!['ENOTEMPTY', 'EEXIST'].includes(errno(error) ?? '')) throw error;
      }
      reap(guard);
      if (performance.now() >= deadline) throw new Error(`timed out waiting for vault lock: ${dir}`);
      Atomics.wait(waitCell, 0, 0, 5);
    }
    try { return run(); }
    finally { release(guard, owner); }
  } finally {
    rmSync(prepared, { recursive: true, force: true });
  }
}

export function withVaults<T>(paths: string[], run: (dirs: string[]) => T): T {
  const unique = new Map<string, string>();
  const dirs = paths.map(path => {
    const dir = realpathSync.native(path);
    const { dev, ino } = statSync(dir, { bigint: true });
    const id = `${dev}:${ino}`;
    if (!unique.has(id)) unique.set(id, dir);
    return unique.get(id)!;
  });
  // Order by physical vault identity so aliases and reverse sync use the
  // same order. Path order still applies to the local/peer callback inputs.
  const ordered = [...unique.keys()].sort().map(id => unique.get(id)!);
  function acquire(index: number): T {
    return index === ordered.length ? run(dirs) : withLock(ordered[index], () => acquire(index + 1));
  }
  return acquire(0);
}
