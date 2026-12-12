import { randomUUID } from 'node:crypto';
import { mkdirSync, readdirSync, readFileSync, renameSync, rmdirSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const errno = (error: unknown) => (error as NodeJS.ErrnoException).code;
const ownerPattern = /^owner-(\d+)-(\d+|unknown)-[0-9a-f-]{36}$/;
const waitCell = new Int32Array(new SharedArrayBuffer(4));

function linuxProcess(pid: number): { state: string; started: string } | undefined {
  if (process.platform !== 'linux') return undefined;
  try {
    const text = readFileSync(`/proc/${pid}/stat`, 'utf8');
    const fields = text.slice(text.lastIndexOf(')') + 2).trim().split(/\s+/);
    return { state: fields[0], started: fields[19] };
  } catch (error) {
    if (['ENOENT', 'ESRCH', 'EACCES', 'EPERM'].includes(errno(error) ?? '')) return undefined;
    throw error;
  }
}

function dead(owner: string): boolean {
  const match = ownerPattern.exec(owner);
  if (!match) return false;
  const pid = Number(match[1]);
  try { process.kill(pid, 0); }
  catch (error) {
    if (errno(error) === 'ESRCH') return true;
    if (errno(error) === 'EPERM') return false;
    throw error;
  }
  // On Linux, a zombie or a recycled PID does not keep a guard alive.
  // Otherwise conservatively trust a live PID rather than steal its guard.
  const identity = linuxProcess(pid);
  return identity !== undefined && (
    identity.state === 'Z' || identity.state === 'X' ||
    (match[2] !== 'unknown' && match[2] !== identity.started)
  );
}

function release(held: string, owner: string): void {
  try { unlinkSync(join(held, owner)); }
  catch (error) { if (errno(error) !== 'ENOENT') throw error; }
  // Never remove a new owner's marker. A replacement guard is nonempty.
  try { rmdirSync(held); }
  catch (error) {
    if (!['ENOENT', 'EEXIST', 'ENOTEMPTY'].includes(errno(error) ?? '')) throw error;
  }
}

function reap(held: string): void {
  let owners: string[];
  try { owners = readdirSync(held); }
  catch (error) {
    if (errno(error) === 'ENOENT') return;
    throw error;
  }
  for (const owner of owners) if (dead(owner)) release(held, owner);
}

export function withDocumentLock<T>(dir: string, run: () => T): T {
  try { mkdirSync(dir, { mode: 0o700 }); }
  catch (error) { if (errno(error) !== 'EEXIST') throw error; }
  for (const name of readdirSync(dir)) {
    if (dead(name)) rmSync(join(dir, name), { recursive: true, force: true });
  }
  const owner = `owner-${process.pid}-${linuxProcess(process.pid)?.started ?? 'unknown'}-${randomUUID()}`;
  const prepared = join(dir, owner);
  const held = join(dir, 'held');
  mkdirSync(prepared, { mode: 0o700 });
  try {
    writeFileSync(join(prepared, owner), '', { flag: 'wx', mode: 0o600 });
    // Install an already populated directory so a crash never leaves an
    // ownerless *held* guard. A nonempty held directory cannot be replaced.
    const deadline = performance.now() + 30_000;
    for (;;) {
      try { renameSync(prepared, held); break; }
      catch (error) {
        if (!['EEXIST', 'ENOTEMPTY'].includes(errno(error) ?? '')) throw error;
      }
      reap(held);
      if (performance.now() >= deadline) throw new Error('timed out waiting for the document');
      Atomics.wait(waitCell, 0, 0, 5);
    }
    try { return run(); }
    finally { release(held, owner); }
  } finally {
    rmSync(prepared, { recursive: true, force: true });
  }
}
