import type { EditorReplica, Event, World } from "./contract.ts";

type Version = { block: string; id: string; text: string; covers: string[]; revision: number };
type Block = { versions: Map<string, Version>; covered: Map<string, number> };

// Merge mutable version records rather than replay gestures. Only an author
// increments the revision of its version. Materialized per-block cover counts
// are adjusted when a version enters/leaves effect, even if ancestors arrive later.
export class Replica implements EditorReplica {
  private world: World;
  private connected = true;
  private nextExchange = 0;
  private blocks = new Map<string, Block>();
  private past: Version[] = [];
  private undone: Version[] = [];
  private gestures = new Set<string>();

  constructor(world: World) {
    this.world = world;
    this.render();
  }

  private merge(version: Version): void {
    let block = this.blocks.get(version.block);
    if (!block) {
      block = { versions: new Map(), covered: new Map() };
      this.blocks.set(version.block, block);
    }
    const existing = block.versions.get(version.id);
    if (existing && existing.revision >= version.revision) return;
    block.versions.set(version.id, version);
    const wasActive = existing !== undefined && existing.revision % 2 === 0;
    const delta = Number(version.revision % 2 === 0) - Number(wasActive);
    if (delta !== 0) {
      for (const id of version.covers) {
        const count = (block.covered.get(id) ?? 0) + delta;
        if (count === 0) block.covered.delete(id);
        else block.covered.set(id, count);
      }
    }
  }

  private visible(block: Block): Version[] {
    return [...block.versions.values()].filter(v => v.revision % 2 === 0 && !block.covered.has(v.id));
  }

  private render(): void {
    const visible = [...this.blocks].flatMap(([name, block]) => {
      const drafts = this.visible(block).map(({ id, text }) => ({ id, text }));
      return drafts.length ? [[name, drafts] as const] : [];
    });
    this.world.publish(Object.fromEntries(visible));
  }

  private send(batch: Version[]): void {
    if (!this.connected || !batch.length) return;
    for (const peer of this.world.peers) this.world.send(peer, batch);
  }

  private exchange(): void {
    this.send([...this.blocks.values()].flatMap(block => [...block.versions.values()]));
  }

  step(event: Event): void {
    if (event.kind === "packet") {
      for (const version of event.data as Version[]) this.merge(version);
      this.render();
    } else if (event.kind === "clock") {
      if (this.connected && event.now >= this.nextExchange) {
        this.nextExchange = event.now + 3;
        this.exchange();
      }
    } else if (event.kind === "link") {
      this.connected = event.online;
      if (this.connected) this.exchange();
    } else {
      if (this.gestures.has(event.id)) return;
      this.gestures.add(event.id);
      let version: Version;
      if (event.kind === "edit") {
        const { block, id, text } = event;
        const book = this.blocks.get(block);
        const scope = book ? this.visible(book) : [];
        const covers = [...new Set(scope.flatMap(v => [v.id, ...v.covers]))];
        version = { block, id, text, covers, revision: 0 };
        this.past.push(version);
        this.undone = [];
      } else {
        const undoing = event.kind === "undo";
        const old = (undoing ? this.past : this.undone).pop();
        if (!old) return;
        version = { ...old, revision: old.revision + 1 };
        (undoing ? this.undone : this.past).push(version);
      }
      this.merge(version);
      this.render();
      this.send([version]);
    }
  }
}
