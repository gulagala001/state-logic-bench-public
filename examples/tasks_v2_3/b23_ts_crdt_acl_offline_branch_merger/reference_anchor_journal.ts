import type { DocumentMerger, Event, Packet, Role, View, World } from "./contract.ts";

// Replicate a service-authored journal, not a materialized document. Text is
// recovered by walking an insertion tree; a deletion is a claim on existing
// items, not a replacement of a block or a command against a moving index.
type Insert = { id: string; after: string; char: string; rank: number };
type Patch = { block: string; add: Insert[]; erase: string[] };
type Change = { id: string; edit: Patch } | { id: string; toggle: string; on: boolean };
type Permit = { role: Role; ticket: string };
type Submission = { permit: string | null; change: Change };
type Wire = { type: "upload"; since: number; outbox: Submission[] }
  | { type: "tail"; start: number; tail: Change[]; permit: Permit; issued: number };
type Draft = { public: Change; local: Change; ticket: string | null };
type Visible = Map<string, Insert[]>;
const writer = (r: Role) => r === "Owner" || r === "Editor";
const first = "";

function project(changes: Iterable<Change>): Visible {
  const patches = new Map<string, Patch>(), switchedOff = new Set<string>();
  for (const change of changes) {
    if ("edit" in change) patches.set(change.id, change.edit);
    else if (change.on) switchedOff.delete(change.toggle);
    else switchedOff.add(change.toggle);
  }
  const children = new Map<string, Map<string, Array<{ item: Insert; enabled: boolean }>>>();
  const erased = new Set<string>();
  for (const [id, patch] of patches) {
    const enabled = !switchedOff.has(id);
    if (enabled) for (const item of patch.erase) erased.add(item);
    const block = children.get(patch.block) ?? new Map();
    children.set(patch.block, block);
    for (const item of patch.add) {
      const siblings = block.get(item.after) ?? [];
      siblings.push({ item, enabled });
      block.set(item.after, siblings);
    }
  }
  const visible: Visible = new Map();
  for (const [name, edges] of children) {
    for (const siblings of edges.values()) {
      siblings.sort((a, b) => a.item.rank - b.item.rank || (a.item.id < b.item.id ? -1 : 1));
    }
    const row: Insert[] = [], stack = [...(edges.get(first) ?? [])];
    while (stack.length) {
      const { item, enabled } = stack.pop()!;
      if (enabled && !erased.has(item.id)) row.push(item);
      for (const next of edges.get(item.id) ?? []) stack.push(next);
    }
    visible.set(name, row);
  }
  return visible;
}
function render(view: Visible): Record<string, string> {
  return Object.fromEntries([...view].map(([name, row]) => [name, row.map(a => a.char).join("")]));
}

class Service {
  private permits = new Map<string, Permit>();
  private issued = 0;
  private journal: Change[] = [];
  private accepted = new Set<string>();
  private ownerOf = new Map<string, string>();
  private knownPrefix = new Map<string, number>();
  private readonly world: World;
  constructor(world: World) {
    this.world = world;
    for (const [name, role] of Object.entries(world.members ?? {})) this.permits.set(name, { role, ticket: `initial:${name}` });
  }
  private tail(to: string, start: number): void {
    const permit = this.permits.get(to) ?? { role: "Revoked", ticket: "" };
    const tail = permit.role === "Revoked" ? [] : this.journal.slice(start);
    this.world.send(to, { type: "tail", start, tail, permit, issued: this.issued } as unknown as Packet);
  }
  step(event: Event): void {
    if (event.kind === "pulse") {
      for (const member of this.permits.keys()) this.tail(member, this.knownPrefix.get(member) ?? 0);
    } else if (event.kind === "access") {
      if (this.permits.get(event.by)?.role !== "Owner") return;
      const current = this.permits.get(event.member);
      this.issued++;
      const firstGrant = current === undefined || writer(current.role) !== writer(event.role);
      this.permits.set(event.member, { role: event.role, ticket: firstGrant ? `grant:${this.issued}` : current.ticket });
      // A notification alone carries no journal entries; the browser pulls.
      this.tail(event.member, this.journal.length);
    } else if (event.kind === "receive") {
      const msg = event.packet as unknown as Wire;
      if (msg?.type !== "upload") return;
      const permit = this.permits.get(event.from);
      if (permit && writer(permit.role)) {
        for (const { permit: ticket, change } of msg.outbox) {
          if (ticket !== permit.ticket || this.accepted.has(change.id)) continue;
          if ("edit" in change) this.ownerOf.set(change.id, event.from);
          else if (this.ownerOf.get(change.toggle) !== event.from) continue;
          this.accepted.add(change.id);
          this.journal.push(change);
        }
      }
      this.knownPrefix.set(event.from, Math.max(this.knownPrefix.get(event.from) ?? 0, msg.since));
      this.tail(event.from, msg.since);
    }
  }
}

class Browser {
  private issued = -1;
  private permit: Permit = { role: "Revoked", ticket: "" };
  private journal: Change[] = [];
  private accepted = new Set<string>();
  private drafts: Draft[] = [];
  private localForm = new Map<string, Change>();
  private done: string[] = [];
  private undone: string[] = [];
  private serial = 0;
  private rank = 0;
  private readonly world: World;
  constructor(world: World) { this.world = world; }

  private id(): string { return `${JSON.stringify(this.world.id)}:${++this.serial}`; }
  private ticket(): string | null { return writer(this.permit.role) ? this.permit.ticket : null; }
  private sync(): void {
    const ticket = this.ticket(), outbox: Submission[] = [];
    if (ticket !== null) {
      for (const d of this.drafts) if (d.ticket === ticket) outbox.push({ permit: ticket, change: d.public });
    }
    this.world.send(this.world.service, { type: "upload", since: this.journal.length, outbox } as unknown as Packet);
  }
  private tail(msg: Extract<Wire, { type: "tail" }>): void {
    if (msg.issued < this.issued) return;
    this.issued = msg.issued;
    this.permit = msg.permit;
    if (msg.start <= this.journal.length && msg.permit.role !== "Revoked") {
      for (const change of msg.tail.slice(this.journal.length - msg.start)) {
        this.accepted.add(change.id);
        this.journal.push(change);
        if ("edit" in change) for (const item of change.edit.add) this.rank = Math.max(this.rank, item.rank);
      }
    }
    const ticket = this.ticket();
    this.drafts = this.drafts.filter(d => !this.accepted.has(d.public.id));
    for (const d of this.drafts) if (d.ticket !== ticket) d.ticket = null;
  }
  private changes(working: boolean): Change[] {
    const base = working ? this.journal.map(c => this.localForm.get(c.id) ?? c) : [...this.journal];
    for (const d of this.drafts) {
      if (working) base.push(d.local);
      else if (d.ticket !== null) base.push(d.public);
    }
    return base;
  }
  private add(publicChange: Change, localChange: Change, ticket: string | null): void {
    this.drafts.push({ public: publicChange, local: localChange, ticket });
    if (publicChange !== localChange) this.localForm.set(localChange.id, localChange);
    if (ticket !== null) this.sync();
  }
  private edit(event: Extract<Event, { kind: "edit" }>): void {
    const id = this.id(), ticket = this.ticket(), { block, from, to } = event;
    const row = project(this.changes(true)).get(block) ?? [];
    const visible = new Set((project(this.changes(false)).get(block) ?? []).map(item => item.id));
    const selected = row.slice(from, to).map(item => item.id);
    const predecessor = row.slice(0, from).findLast(i => ticket === null || visible.has(i.id))?.id ?? first;
    const add: Insert[] = [];
    for (const char of event.text) add.push({
      id: `${id}/${add.length}`, after: add.at(-1)?.id ?? predecessor, char, rank: ++this.rank,
    });
    const publicPatch = { block, add, erase: ticket === null ? selected : selected.filter(i => visible.has(i)) };
    const localAfter = row[from - 1]?.id ?? first;
    const different = localAfter !== predecessor || publicPatch.erase.length !== selected.length;
    const localPatch = different ? {
      block, erase: selected,
      add: add.map((i, j) => j === 0 ? { ...i, after: localAfter } : i),
    } : publicPatch;
    this.add({ id, edit: publicPatch }, different ? { id, edit: localPatch } : { id, edit: publicPatch }, ticket);
    this.done.push(id);
    this.undone = [];
  }
  private toggle(on: boolean): void {
    const [source, dest] = on ? [this.undone, this.done] : [this.done, this.undone];
    const target = source.pop();
    if (!target) return;
    dest.push(target);
    const ticket = this.ticket();
    const admitted = this.accepted.has(target) || this.drafts.some(d => d.ticket === ticket && d.public.id === target);
    const change = { id: this.id(), toggle: target, on };
    this.add(change, change, admitted ? ticket : null);
  }
  step(event: Event): View | void {
    switch (event.kind) {
      case "inspect": return { shared: render(project(this.journal)), working: render(project(this.changes(true))) };
      case "pulse": this.sync(); break;
      case "receive": {
        const msg = event.packet as unknown as Wire;
        if (event.from === this.world.service && msg?.type === "tail") this.tail(msg);
        break;
      }
      case "edit": this.edit(event); break;
      case "undo": this.toggle(false); break;
      case "redo": this.toggle(true); break;
    }
  }
}

export class Merger implements DocumentMerger {
  private peer: Service | Browser;
  constructor(world: World) { this.peer = world.id === world.service ? new Service(world) : new Browser(world); }
  step(event: Event): View | void { return this.peer.step(event); }
}
