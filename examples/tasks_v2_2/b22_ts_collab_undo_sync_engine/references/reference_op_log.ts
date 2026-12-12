import type { EditorReplica, Event, World } from "./contract.ts";

type Put = { kind: "put"; id: string; block: string; text: string; replaces: string[] };
type Switch = { kind: "switch"; id: string; target: string; enabled: boolean; order: number };
type Change = Put | Switch;
type View = Record<string, { id: string; text: string }[]>;

// An immutable set of gestures is the source of truth. A view is a projection
// of this set, not a mutable document exchanged with other editors.
export class Replica implements EditorReplica {
  private world: World;
  private online = true;
  private nextSync = 0;
  private log = new Map<string, Change>();
  private seen = new Set<string>();
  private done: string[] = [];
  private future: string[] = [];
  private order = 0;

  constructor(world: World) {
    this.world = world;
    world.publish({});
  }

  private broadcast(): void {
    if (this.online) {
      const data = [...this.log.values()];
      for (const peer of this.world.peers) this.world.send(peer, data);
    }
  }

  private project(): View {
    const writes = new Map<string, Put>();
    const latest = new Map<string, Switch>();
    for (const change of this.log.values()) {
      if (change.kind === "put") writes.set(change.id, change);
      else if (change.order > (latest.get(change.target)?.order ?? -1)) {
        latest.set(change.target, change);
      }
    }
    const active = [...writes.values()].filter(write => latest.get(write.id)?.enabled !== false);
    const todo = active.flatMap(write => write.replaces);
    const hidden = new Set<string>();
    while (todo.length) {
      const id = todo.pop()!;
      if (hidden.has(id)) continue;
      hidden.add(id);
      const write = writes.get(id);
      if (write) todo.push(...write.replaces);
    }
    const view: View = Object.create(null);
    for (const { id, block, text } of active) {
      if (!hidden.has(id)) (view[block] ??= []).push({ id, text });
    }
    return view;
  }

  step(event: Event): void {
    switch (event.kind) {
      case "clock":
        if (this.online && event.now >= this.nextSync) {
          this.nextSync = event.now + 4;
          this.broadcast();
        }
        return;
      case "link":
        this.online = event.online;
        this.broadcast();
        return;
      case "packet":
        for (const change of event.data as Change[]) this.log.set(change.id, change);
        break;
      default: {
        if (this.seen.has(event.id)) return;
        this.seen.add(event.id);
        if (event.kind === "edit") {
          const { id, block, text } = event;
          const replaces = (this.project()[block] ?? []).map(version => version.id);
          this.log.set(id, { kind: "put", id, block, text, replaces });
          this.done.push(id);
          this.future.length = 0;
        } else {
          const enabled = event.kind === "redo";
          const target = (enabled ? this.future : this.done).pop();
          if (target === undefined) return;
          (enabled ? this.done : this.future).push(target);
          this.log.set(event.id, { kind: "switch", id: event.id, target, enabled, order: ++this.order });
        }
        this.broadcast();
      }
    }
    this.world.publish(this.project());
  }
}
