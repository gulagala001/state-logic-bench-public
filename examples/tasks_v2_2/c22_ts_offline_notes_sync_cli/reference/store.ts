import { createHash, randomUUID } from 'node:crypto';
import {
  closeSync, existsSync, fsyncSync, mkdirSync, openSync, readFileSync,
  readSync, readdirSync, renameSync, rmSync, writeSync,
} from 'node:fs';
import { join } from 'node:path';

type AuthoredDraft = { device: string; seq: number; blob: string };
// When the user changes the main note after a fork, the remaining drafts
// keep their copy paths. This flag is a monotone annotation on a draft ID.
export type Draft = AuthoredDraft & { alternate?: true };
export type Vault = {
  device: string;
  // Every sequence through seen[device] was observed, even if no longer live.
  seen: Map<string, number>;
  notes: Map<string, Draft[]>;
};

export type VisibleNote = { key: string; drafts: Draft[] };

export function compareDrafts(a: Draft, b: Draft): number {
  return a.device < b.device ? -1 : a.device > b.device ? 1 : a.seq - b.seq;
}

export const draftId = (draft: Draft): string => `${draft.device}:${draft.seq}`;

const manifest = (dir: string) => join(dir, '.notes-state.json');
const nextManifest = (dir: string) => join(dir, '.notes-state.pending');
const blobs = (dir: string) => join(dir, '.notes-blobs');
const nextBlob = (dir: string) => join(blobs(dir), '.pending');
const blobPath = (dir: string, hash: string) => join(blobs(dir), hash);
const isHash = (value: string) => /^[0-9a-f]{64}$/.test(value);
const chunkSize = 16 * 1024;

// The caller holds this vault's lock for all metadata and blob mutations.
export function initVault(dir: string): void {
  if (existsSync(manifest(dir))) {
    loadVault(dir);
    return;
  }
  mkdirSync(blobs(dir), { recursive: true });
  const vault: Vault = { device: randomUUID(), seen: new Map(), notes: new Map() };
  cleanUnreferenced(dir, vault);
  publishVault(dir, vault);
}

export function loadVault(dir: string): Vault {
  let json: string;
  try {
    json = readFileSync(manifest(dir), 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') {
      throw new Error(`vault not initialized: ${dir}`);
    }
    throw error;
  }
  const record = JSON.parse(json) as {
    format: number; device: string; seen: [string, number][]; notes: [string, Draft[]][];
  };
  if (record.format !== 1 || typeof record.device !== 'string') {
    throw new Error(`unrecognized vault format: ${dir}`);
  }
  const vault: Vault = { device: record.device, seen: new Map(record.seen), notes: new Map(record.notes) };
  cleanUnreferenced(dir, vault);
  return vault;
}

export function serializeVault(vault: Vault): string {
  return JSON.stringify({
    format: 1,
    device: vault.device,
    seen: [...vault.seen.keys()].sort().map(device => [device, vault.seen.get(device)!]),
    notes: [...vault.notes.keys()].sort().map(key => [key, [...vault.notes.get(key)!].sort(compareDrafts)]),
  });
}

export function liveBlobs(vault: Vault): Set<string> {
  const live = new Set<string>();
  for (const drafts of vault.notes.values()) {
    for (const { blob } of drafts) {
      if (!isHash(blob)) throw new Error('invalid note blob identifier');
      live.add(blob);
    }
  }
  return live;
}

function cleanUnreferenced(dir: string, vault: Vault): void {
  const live = liveBlobs(vault);
  rmSync(nextManifest(dir), { force: true });
  rmSync(nextBlob(dir), { force: true });
  for (const hash of readdirSync(blobs(dir))) {
    if (isHash(hash) && !live.has(hash)) rmSync(blobPath(dir, hash));
  }
}

function fsyncDirectory(path: string): void {
  const fd = openSync(path, 'r');
  try { fsyncSync(fd); }
  finally { closeSync(fd); }
}

function writeAll(fd: number, buffer: Buffer): void {
  for (let offset = 0; offset < buffer.length;) {
    const n = writeSync(fd, buffer, offset, Math.min(chunkSize, buffer.length - offset));
    if (n === 0) throw new Error('short write to vault');
    offset += n;
  }
}

export function publishVault(dir: string, vault: Vault, json = serializeVault(vault)): void {
  // All referenced immutable blobs are fully written before the manifest can
  // point at them. The rename is the one commit point for this vault.
  fsyncDirectory(blobs(dir));
  const fd = openSync(nextManifest(dir), 'wx', 0o600);
  try {
    writeAll(fd, Buffer.from(json));
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
  renameSync(nextManifest(dir), manifest(dir));
  fsyncDirectory(dir);
  cleanUnreferenced(dir, vault);
}

function stageBlob(dir: string, chunks: Iterable<Buffer>, expected?: string): string {
  const hash = createHash('sha256');
  const stage = nextBlob(dir);
  const fd = openSync(stage, 'wx', 0o600);
  try {
    try {
      for (const chunk of chunks) {
        hash.update(chunk);
        writeAll(fd, chunk);
      }
      fsyncSync(fd);
    } finally {
      closeSync(fd);
    }
    const id = hash.digest('hex');
    if (expected !== undefined && id !== expected) throw new Error(`invalid contents of blob ${expected}`);
    const target = blobPath(dir, id);
    if (!existsSync(target)) renameSync(stage, target);
    return id;
  } finally {
    rmSync(stage, { force: true });
  }
}

function* fileChunks(path: string): Generator<Buffer> {
  const fd = openSync(path, 'r');
  try {
    const chunk = Buffer.allocUnsafe(chunkSize);
    for (let n; (n = readSync(fd, chunk, 0, chunk.length, null)) !== 0;) {
      // The consumer handles each view synchronously before asking for more.
      yield chunk.subarray(0, n);
    }
  } finally {
    closeSync(fd);
  }
}

export function importFile(dir: string, path: string): string {
  return stageBlob(dir, fileChunks(path));
}

export function importText(dir: string, content: string): string {
  return stageBlob(dir, [Buffer.from(content, 'utf8')]);
}

export function transferBlob(from: string, to: string, id: string): void {
  if (!existsSync(blobPath(to, id))) stageBlob(to, fileChunks(blobPath(from, id)), id);
}

export function openBlob(dir: string, draft: Draft): number {
  return openSync(blobPath(dir, draft.blob), 'r');
}

export function visibleNotes(vault: Vault): Map<string, VisibleNote> {
  const view = new Map<string, VisibleNote>();
  // Reserve all ordinary paths (including removed ones) before naming
  // copies. Conflict paths project version identities, not parsed filenames.
  const reserved = new Set(vault.notes.keys());
  for (const key of [...reserved].sort()) {
    const byBlob = new Map<string, Draft[]>();
    for (const draft of [...vault.notes.get(key)!].sort(compareDrafts)) {
      // A user may intentionally rewrite the main with text identical to
      // a saved alternate. Once kept separate, those paths stay separate.
      const grouping = draft.alternate ? `alternate:${draft.blob}` : draft.blob;
      const matching = byBlob.get(grouping);
      if (matching) matching.push(draft);
      else byBlob.set(grouping, [draft]);
    }
    const main = [...byBlob.values()].find(group => group.some(draft => !draft.alternate));
    for (const drafts of byBlob.values()) {
      if (main === drafts) {
        view.set(key, { key, drafts });
        continue;
      }
      const { device, seq } = drafts[0];
      const base = `${key}.conflict-${device}-${seq}`;
      let alias = base;
      for (let n = 2; reserved.has(alias) || view.has(alias); n++) alias = `${base}-${n}`;
      view.set(alias, { key, drafts });
    }
  }
  return view;
}

export function mutateNote(vault: Vault, path: string, blob: string | null): boolean {
  const view = visibleNotes(vault).get(path);
  if (view) {
    // A visible copy addresses just its own draft(s), not all branches of
    // the original note. Writing at a copy path makes a new ordinary note.
    const removed = new Set(view.drafts.map(draftId));
    const remaining = vault.notes.get(view.key)!.filter(d => !removed.has(draftId(d)));
    if (view.key === path) {
      // The other drafts already have paths; don't promote or overwrite
      // them just because the user changes or removes the main draft.
      vault.notes.set(path, remaining.map(d => ({ ...d, alternate: true })));
    } else {
      vault.notes.set(view.key, remaining);
    }
  } else if (blob === null) {
    return false;
  }
  if (blob !== null) {
    const seq = (vault.seen.get(vault.device) ?? 0) + 1;
    if (!Number.isSafeInteger(seq)) throw new Error('vault sequence exhausted');
    vault.seen.set(vault.device, seq);
    vault.notes.set(path, [{ device: vault.device, seq, blob }, ...(vault.notes.get(path) ?? [])]);
  }
  return true;
}
