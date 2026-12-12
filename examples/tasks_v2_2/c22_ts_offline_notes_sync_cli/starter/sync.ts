import { loadVault, saveVault } from './store.ts';

export function syncVaults(dir: string, peerDir: string): void {
  const vault = loadVault(dir);
  const peer = loadVault(peerDir);
  const merged = vault.notes;
  for (const [path, remote] of peer.notes) {
    const local = merged.get(path);
    if (!local || remote.updatedAt > local.updatedAt) {
      merged.set(path, remote);
    } else if (remote.updatedAt === local.updatedAt && remote.text !== local.text) {
      // On a clock tie, prefer deletion; otherwise remember the other draft.
      if (remote.text === null) {
        merged.set(path, remote);
      } else if (local.text !== null) {
        const { text, updatedAt, deviceId } = remote;
        merged.set(path, { ...local, conflict: { text, updatedAt, deviceId } });
      }
    }
  }
  for (const [path, note] of merged) {
    if (!note.conflict) continue;
    const base = `${path}.conflict-${note.conflict.deviceId.slice(0, 8)}`;
    let copy = base;
    for (let n = 2; merged.has(copy); n++) copy = `${base}-${n}`;
    merged.set(copy, note.conflict);
  }
  saveVault(dir, vault);
  saveVault(peerDir, { deviceId: peer.deviceId, notes: merged });
}
