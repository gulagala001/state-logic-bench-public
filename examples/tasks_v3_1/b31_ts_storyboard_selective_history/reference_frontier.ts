// Delta-based replica. Send only frontier dependencies. Unlock waiters as
// parents arrive; update affected coordinates incrementally with signed deltas.
// Compute nesting separately by selecting maximal events, newest first.
import type { Gesture, Input, Scene, Tablet } from "./contract.ts";

type Change = { put: string; under: string | null }
            | { move: string[]; vector: [number, number] }
            | { target: string; on: boolean };
type Packet = { change: Change; after: string[] };
type RecordEntry = Packet & { id: string; owner: string; active: boolean };

export class Editor implements Tablet {
  private user: string;
  private scene: Scene;
  private frontier = new Set<string>();
  private ready = new Map<string, RecordEntry>();
  private parked = new Map<string, RecordEntry>();
  private ancestors = new Map<string, Set<string>>();

  constructor(artist: string, frames: string[]) {
    this.user = artist;
    this.scene = Object.fromEntries(frames.map(id => [id, { parent: null, x: 0, y: 0 }]));
  }

  private capture(g: Gesture): Change {
    if ("history" in g) return { target: g.history, on: g.enabled };
    if ("drop" in g) return { put: g.drop, under: g.into };
    const move = new Set(g.drag);
    for (const parent of move) {
      for (const [id, frame] of Object.entries(this.scene)) {
        if (frame.parent === parent) move.add(id);
      }
    }
    return { move: [...move], vector: [g.dx, g.dy] };
  }

  private switch(entry: RecordEntry, on: boolean) {
    if (entry.active === on) return;
    entry.active = on;
    const op = entry.change;
    if ("move" in op) {
      for (const node of op.move) {
        this.scene[node].x += (on ? 1 : -1) * op.vector[0];
        this.scene[node].y += (on ? 1 : -1) * op.vector[1];
      }
    }
  }

  private drain() {
    let progress = true;
    while (progress) {
      progress = false;
      for (const [id, entry] of this.parked) {
        if (entry.after.some(p => !this.ready.has(p))) continue;
        this.parked.delete(id);
        this.ready.set(id, entry);
        const predecessors = new Set(entry.after);
        for (const p of entry.after) {
          this.frontier.delete(p);
          for (const a of this.ancestors.get(p)!) predecessors.add(a);
        }
        this.ancestors.set(id, predecessors);
        this.frontier.add(id);
        const change = entry.change;
        if ("target" in change) {
          const target = this.ready.get(change.target)!;
          if (target.owner === entry.owner) this.switch(target, change.on);
        } else {
          this.switch(entry, true);
        }
        progress = true;
      }
    }
  }

  private layerPanel() {
    const pending = [...this.ready.values()].filter(e => e.active && "put" in e.change);
    const reverse: RecordEntry[] = [];
    while (pending.length) {
      // Among concurrent leaves use the smallest ID LAST, unlike the journal.
      const leaves = pending.filter(e => !pending.some(p => this.ancestors.get(p.id)!.has(e.id)));
      const last = leaves.reduce((a, b) => a.id < b.id ? a : b);
      reverse.push(last);
      pending.splice(pending.indexOf(last), 1);
    }
    for (const frame of Object.values(this.scene)) frame.parent = null;
    for (const { change: op } of reverse.reverse()) {
      if (!("put" in op)) continue;
      const previous = this.scene[op.put].parent;
      this.scene[op.put].parent = op.under;
      const chain = new Set<string>();
      for (let at: string | null = op.put; at !== null; at = this.scene[at].parent) {
        if (chain.has(at)) {
          this.scene[op.put].parent = previous;
          break;
        }
        chain.add(at);
      }
    }
  }

  step(input: Input) {
    const { id } = input;
    const local = "local" in input;
    const packet: Packet = local
      ? { after: [...this.frontier], change: this.capture(input.local) }
      : input.packet as Packet;
    if (!this.ready.has(id)) {
      this.parked.set(id, { ...packet, id, owner: local ? this.user : input.author, active: false });
      this.drain();
      this.layerPanel();
    }
    return { scene: this.scene, packet: local ? packet : undefined };
  }
}
