import { createHash } from 'node:crypto';
import { closeSync, fsyncSync, mkdirSync, openSync, readFileSync, renameSync, rmSync, writeSync } from 'node:fs';
import { join } from 'node:path';
import { DraftError } from './draft.ts';
import type { Record } from './draft.ts';
import { withDocumentLock } from './lock.ts';

export function init(dir: string): void {
  mkdirSync(dir, { recursive: true, mode: 0o700 });
}

function documentPaths(dir: string, doc: string) {
  // Treat the user-facing name as an identifier, not as a relative path.
  const key = createHash('sha256').update(doc).digest('hex');
  return { state: join(dir, `${key}.json`), lock: join(dir, `${key}.lock`) };
}

function load(path: string): Record | undefined {
  try {
    return JSON.parse(readFileSync(path, 'utf8')) as Record;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return undefined;
    throw error;
  }
}

function missing(): DraftError {
  return new DraftError('not_found', 'open this document before using it');
}

export function inspect(dir: string, doc: string): Record {
  const record = load(documentPaths(dir, doc).state);
  if (!record) throw missing();
  return record;
}

function writeText(fd: number, text: string): void {
  const bytes = Buffer.from(text, 'utf8');
  for (let offset = 0; offset < bytes.length;) {
    const count = writeSync(fd, bytes, offset, Math.min(bytes.length - offset, 256 * 1024));
    if (count <= 0) throw new Error('write made no progress');
    offset += count;
  }
}

function publish(dir: string, path: string, record: Record): void {
  // The caller holds this document's guard. It can replace any scratch
  // file from a dead writer without touching the last published snapshot.
  const temp = `${path}.tmp`;
  const fd = openSync(temp, 'w', 0o600);
  try {
    try {
      // Emit one revision at a time rather than buffering the entire history.
      writeText(fd, `{"tabs":${JSON.stringify(record.tabs)},"revisions":[`);
      for (const [index, entry] of record.revisions.entries()) {
        if (index !== 0) writeText(fd, ',');
        writeText(fd, JSON.stringify(entry));
      }
      writeText(fd, ']}\n');
      fsyncSync(fd);
    } finally {
      closeSync(fd);
    }
    renameSync(temp, path);
    const parent = openSync(dir, 'r');
    try { fsyncSync(parent); }
    finally { closeSync(parent); }
  } finally {
    rmSync(temp, { force: true });
  }
}

export function update<T>(
  dir: string, doc: string, create: boolean,
  apply: (record: Record) => { result: T; changed: boolean },
): T {
  const paths = documentPaths(dir, doc);
  return withDocumentLock(paths.lock, () => {
    const existing = load(paths.state);
    if (!existing && !create) throw missing();
    const record = existing ?? { tabs: [], revisions: [] };
    const { result, changed } = apply(record);
    if (changed) publish(dir, paths.state, record);
    return result;
  });
}
