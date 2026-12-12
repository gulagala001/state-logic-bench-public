import { spawnSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { mkdirSync, readdirSync, readFileSync, renameSync, rmdirSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const waitCell = new Int32Array(new SharedArrayBuffer(4));
export function wait(ms: number): void { Atomics.wait(waitCell, 0, 0, ms); }
export const errno = (error: unknown) => (error as NodeJS.ErrnoException).code;

const ownerName = /^owner-(\d+)-([0-9a-f]{32}|unknown)-[0-9a-f-]{36}$/;
const occupied = (error: unknown) => ['ENOTEMPTY', 'EEXIST'].includes(errno(error) ?? '');

type Identity = { birth: string; zombie: boolean };
const birthKey = (stamp: string) => createHash('sha256').update(stamp).digest('hex').slice(0, 32);

function bootId(): string {
  try { return readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim(); }
  catch { return ''; }
}
const boot = process.platform === 'linux' ? bootId() : '';

function processIdentity(pid: number): Identity | undefined {
  if (process.platform === 'linux') {
    try {
      const stat = readFileSync(`/proc/${pid}/stat`, 'utf8');
      const fields = stat.slice(stat.lastIndexOf(')') + 2).trim().split(/\s+/);
      if (!/^\d+$/.test(fields[19] ?? '')) return undefined;
      return { birth: birthKey(`${boot}:${fields[19]}`), zombie: /^[ZX]$/.test(fields[0]) };
    } catch (error) {
      if (['ENOENT', 'ESRCH', 'EACCES', 'EPERM'].includes(errno(error) ?? '')) return undefined;
      throw error;
    }
  }
  if (process.platform === 'darwin') {
    const info = spawnSync('/bin/ps', ['-p', String(pid), '-o', 'lstart=', '-o', 'stat='], {
      encoding: 'utf8', env: { PATH: '/usr/bin:/bin', LC_ALL: 'C', TZ: 'UTC' }, timeout: 1000,
    });
    const fields = /^(\S+\s+\S+\s+\d+\s+\d\d:\d\d:\d\d\s+\d+)\s+(\S+)$/.exec(info.stdout?.trim() ?? '');
    if (info.status === 0 && fields) return { birth: birthKey(fields[1].replace(/\s+/g, ' ')), zombie: fields[2].startsWith('Z') };
  }
  // On other platforms, or with restricted process metadata, err on the
  // side of a PID that may still own the lock, not an elapsed-time guess.
  return undefined;
}

function ownerDead(name: string): boolean {
  const owner = ownerName.exec(name);
  if (!owner) return false;
  const pid = Number(owner[1]);
  if (!Number.isInteger(pid) || pid < 1 || pid > 0x7fff_ffff) return false;
  try { process.kill(pid, 0); }
  catch (error) {
    if (errno(error) === 'ESRCH') return true;
    if (errno(error) === 'EPERM') return false;
    throw error;
  }
  const identity = processIdentity(pid);
  return identity !== undefined && (identity.zombie || (owner[2] !== 'unknown' && identity.birth !== owner[2]));
}

function names(dir: string): string[] {
  try { return readdirSync(dir); }
  catch (error) {
    if (errno(error) === 'ENOENT') return [];
    throw error;
  }
}

function release(held: string, owner: string): void {
  // Only this exact token is removable, even if a new owner has replaced it
  // since the caller saw the old owner. rmdir can't remove a populated lock.
  try { unlinkSync(join(held, owner)); }
  catch (error) { if (errno(error) !== 'ENOENT') throw error; }
  try { rmdirSync(held); }
  catch (error) { if (errno(error) !== 'ENOENT' && !occupied(error)) throw error; }
}

export function withChannelLock<T>(dir: string, action: () => T): T {
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  for (const stale of names(dir)) {
    if (ownerDead(stale)) rmSync(join(dir, stale), { recursive: true, force: true });
  }
  const owner = `owner-${process.pid}-${processIdentity(process.pid)?.birth ?? 'unknown'}-${randomUUID()}`;
  const prepared = join(dir, owner);
  const held = join(dir, 'held');
  mkdirSync(prepared, { mode: 0o700 });
  try {
    writeFileSync(join(prepared, owner), '', { flag: 'wx', mode: 0o600 });
    let recheck = 0;
    for (;;) {
      // Publish a populated directory in one operation. A live owner never
      // has an empty held directory, so a competing rename cannot replace it.
      try { renameSync(prepared, held); break; }
      catch (error) { if (!occupied(error)) throw error; }
      if (performance.now() >= recheck) {
        for (const stale of names(held)) if (ownerDead(stale)) release(held, stale);
        recheck = performance.now() + 50;
      }
      wait(5 + Math.floor(Math.random() * 6));
    }
    try { return action(); }
    finally { release(held, owner); }
  } finally {
    rmSync(prepared, { recursive: true, force: true });
  }
}
