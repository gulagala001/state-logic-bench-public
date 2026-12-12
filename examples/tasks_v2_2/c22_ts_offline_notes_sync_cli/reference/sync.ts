import { withVaults } from './lock.ts';
import {
  compareDrafts, draftId, liveBlobs, loadVault, publishVault, serializeVault, transferBlob,
} from './store.ts';
import type { Draft, Vault } from './store.ts';

function mergeDrafts(local: Vault, peer: Vault, key: string): Draft[] {
  const left = local.notes.get(key) ?? [];
  const right = peer.notes.get(key) ?? [];
  const leftIds = new Set(left.map(draftId));
  const rightById = new Map(right.map(draft => [draftId(draft), draft]));
  // Presence on both sides retains a draft. Presence on only one side
  // retains it exactly when the other side has not observed its creation.
  // Otherwise it was observed then removed by a later edit or deletion.
  return [
    ...left.filter(d => rightById.has(draftId(d)) || d.seq > (peer.seen.get(d.device) ?? 0))
      .map(d => rightById.get(draftId(d))?.alternate && !d.alternate ? { ...d, alternate: true } : d),
    ...right.filter(d => !leftIds.has(draftId(d)) && d.seq > (local.seen.get(d.device) ?? 0)),
  ].sort(compareDrafts);
}

export function mergeVaults(local: Vault, peer: Vault): Vault {
  const seen = new Map(local.seen);
  for (const [device, seq] of peer.seen) seen.set(device, Math.max(seq, seen.get(device) ?? 0));
  const notes = new Map<string, Draft[]>();
  for (const key of new Set([...local.notes.keys(), ...peer.notes.keys()])) {
    notes.set(key, mergeDrafts(local, peer, key));
  }
  return { device: local.device, seen, notes };
}

export function syncVaults(dir: string, peerDir: string): void {
  withVaults([dir, peerDir], ([localDir, remoteDir]) => {
    const local = loadVault(localDir);
    if (localDir === remoteDir) return;
    const peer = loadVault(remoteDir);
    const merged = mergeVaults(local, peer);
    const forPeer = { ...merged, device: peer.device };

    // Prepare both sets of blobs before either manifest can retire old data.
    // Each new manifest is a causal join, so it can safely commit alone if
    // the process dies: joining it with the older side on retry is idempotent.
    for (const blob of liveBlobs(merged)) {
      transferBlob(remoteDir, localDir, blob);
      transferBlob(localDir, remoteDir, blob);
    }
    const localJson = serializeVault(merged);
    const peerJson = serializeVault(forPeer);
    if (localJson !== serializeVault(local)) publishVault(localDir, merged, localJson);
    if (peerJson !== serializeVault(peer)) publishVault(remoteDir, forPeer, peerJson);
  });
}
