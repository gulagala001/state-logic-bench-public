import { randomUUID } from 'node:crypto';
import { closeSync, existsSync, mkdirSync, openSync, readFileSync, writeSync } from 'node:fs';
import { join } from 'node:path';

type Version = { text: string | null; updatedAt: number; deviceId: string }; // null is a deletion
export type Note = Version & { conflict?: Version };
export type Vault = { deviceId: string; notes: Map<string, Note> };
type Snapshot = { deviceId: string; notes: Record<string, Note> };

const snapshotPath = (dir: string) => join(dir, 'notes.json');

export function initVault(dir: string): void {
  mkdirSync(dir, { recursive: true });
  if (!existsSync(snapshotPath(dir))) saveVault(dir, { deviceId: randomUUID(), notes: new Map() });
}

export function loadVault(dir: string): Vault {
  const snapshot = readFileSync(snapshotPath(dir), 'utf8');
  const { deviceId, notes } = JSON.parse(snapshot) as Snapshot;
  return { deviceId, notes: new Map(Object.entries(notes)) };
}

export function saveVault(dir: string, vault: Vault): void {
  const snapshot: Snapshot = { deviceId: vault.deviceId, notes: Object.fromEntries(vault.notes) };
  const bytes = Buffer.from(JSON.stringify(snapshot));
  const fd = openSync(snapshotPath(dir), 'w');
  try {
    const chunkSize = 32 * 1024;
    for (let offset = 0; offset < bytes.length;) {
      const count = writeSync(fd, bytes, offset, Math.min(chunkSize, bytes.length - offset));
      if (count === 0) throw new Error('could not finish writing vault');
      offset += count;
    }
  } finally {
    closeSync(fd);
  }
}
