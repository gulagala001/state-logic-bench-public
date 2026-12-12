import type { DocumentMerger, Event, Packet, Role, View, World } from "./contract.ts";

// The service materializes accepted changes. A position belongs to a character,
// not its current index; overlapping deletes hide only the characters observed.
type Atom = { id: string; key: number[]; text: string };
type Edit = { id: string; block: string; put: Atom[]; cut: string[] };
type Effect = { id: string; edit: Edit } | { id: string; target: string; active: boolean };
type RecordEdit = Edit & { active: boolean };
type Grant = { role: Role; seal: number };
type Snapshot = { records: RecordEdit[]; receipts: string[] };
type State = Map<string, RecordEdit>;
type Local = { effect: Effect; seal: number | null; quarantined: boolean };
type History = { id: string; seal: number | null };
type Wire = { kind: "sync"; seal: number | null; batch: Effect[] }
  | { kind: "snapshot"; serial: number; grant: Grant; snapshot?: Snapshot };

const writes = (role: Role | undefined) => role === "Owner" || role === "Editor";
const compare = (a: number[], b: number[]) => {
  for (let i = 0; i < Math.min(a.length, b.length); i++) if (a[i] !== b[i]) return a[i] - b[i];
  return a.length - b.length;
};
function position(left: number[], right: number[] | undefined, tag: string): number[] {
  const key: number[] = [];
  for (let i = 0; ; i++) {
    const low = left[i] ?? 0, high = right?.[i] ?? 65536;
    if (high - low > 1) {
      key.push(Math.floor((low + high) / 2), ...tag.split("").map(c => c.charCodeAt(0) + 1), 1);
      return key;
    }
    key.push(low);
    if (low < high) right = undefined;
  }
}
function materialize(records: State): Map<string, Atom[]> {
  const blocked = new Set<string>(), blocks = new Map<string, Atom[]>();
  for (const rec of records.values()) if (rec.active) for (const id of rec.cut) blocked.add(id);
  for (const rec of records.values()) {
    if (!rec.active) continue;
    const row = blocks.get(rec.block) ?? [];
    for (const atom of rec.put) if (!blocked.has(atom.id)) row.push(atom);
    blocks.set(rec.block, row);
  }
  for (const row of blocks.values()) row.sort((a, b) => compare(a.key, b.key));
  return blocks;
}
function text(blocks: Map<string, Atom[]>): Record<string, string> {
  return Object.fromEntries([...blocks].map(([name, atoms]) => [name, atoms.map(a => a.text).join("")]));
}
function apply(state: State, effect: Effect): boolean {
  if ("edit" in effect) {
    state.set(effect.id, { ...effect.edit, active: true });
    return true;
  }
  const target = state.get(effect.target);
  if (!target) return false;
  state.set(effect.target, { ...target, active: effect.active });
  return true;
}

export class Merger implements DocumentMerger {
  private acl = new Map<string, Grant>();
  private serial = 0;
  private committed: State = new Map();
  private receipts = new Map<string, Set<string>>();

  private latest = -1;
  private grant?: Grant;
  private base: State = new Map();
  private placements = new Map<string, Atom[]>();
  private mineAccepted = new Set<string>();
  private local: Local[] = [];
  private done: History[] = [];
  private undone: History[] = [];
  private counter = 0;

  private readonly world: World;
  constructor(world: World) {
    this.world = world;
    for (const [member, role] of Object.entries(world.members ?? {})) this.acl.set(member, { role, seal: 0 });
  }

  private send(to: string, message: Wire): void { this.world.send(to, message as unknown as Packet); }
  private advertise(member: string): void {
    const grant = this.acl.get(member) ?? { role: "Revoked", seal: 0 };
    const snapshot = grant.role === "Revoked" ? undefined : {
      records: [...this.committed.values()], receipts: [...(this.receipts.get(member) ?? [])],
    };
    this.send(member, { kind: "snapshot", serial: this.serial, grant, ...(snapshot ? { snapshot } : {}) });
  }
  private server(event: Event): void {
    if (event.kind === "pulse") {
      for (const member of this.acl.keys()) this.advertise(member);
    } else if (event.kind === "access" && this.acl.get(event.by)?.role === "Owner") {
      const previous = this.acl.get(event.member) ?? { role: "Revoked", seal: 0 };
      this.acl.set(event.member, { role: event.role, seal: previous.seal + Number(writes(previous.role) !== writes(event.role)) });
      this.serial++;
      this.advertise(event.member);
    } else if (event.kind === "receive") {
      const msg = event.packet as unknown as Wire;
      if (msg?.kind !== "sync") return;
      const grant = this.acl.get(event.from);
      const accepted = this.receipts.get(event.from) ?? new Set<string>();
      let changed = false;
      if (grant && writes(grant.role) && msg.seal === grant.seal) {
        for (const effect of msg.batch) {
          if (accepted.has(effect.id)) continue;
          if (!effect.id.startsWith(JSON.stringify(event.from) + ":")) continue;
          if (!("edit" in effect) && !accepted.has(effect.target)) continue;
          if (apply(this.committed, effect)) {
            accepted.add(effect.id);
            changed = true;
          }
        }
      }
      this.receipts.set(event.from, accepted);
      if (changed) this.serial++;
      this.advertise(event.from);
    }
  }
  private sync(): void {
    const seal = this.writableSeal();
    this.send(this.world.service, {
      kind: "sync", seal,
      batch: seal === null ? [] : this.local.filter(l => l.seal === seal && !l.quarantined).map(l => l.effect),
    });
  }
  private writableSeal(): number | null { return writes(this.grant?.role) ? this.grant!.seal : null; }
  private take(msg: Extract<Wire, { kind: "snapshot" }>): void {
    if (msg.serial < this.latest) return;
    this.latest = msg.serial;
    this.grant = msg.grant;
    if (msg.snapshot) {
      this.mineAccepted = new Set(msg.snapshot.receipts);
      this.base = new Map(msg.snapshot.records.map(rec => [rec.id, rec]));
    }
    const seal = this.writableSeal();
    this.local = this.local.filter(l => !this.mineAccepted.has(l.effect.id));
    for (const l of this.local) if (l.seal !== seal) l.quarantined = true;
  }
  private overlays(privateWork: boolean): State {
    const copy = new Map(this.base);
    for (const l of this.local) {
      if (privateWork || (l.seal !== null && !l.quarantined)) apply(copy, l.effect);
    }
    if (privateWork) for (const [id, put] of this.placements) {
      const rec = copy.get(id);
      if (rec) copy.set(id, { ...rec, put });
    }
    return copy;
  }
  private nextId(): string { return `${JSON.stringify(this.world.id)}:${++this.counter}`; }
  private enqueue(effect: Effect, seal: number | null): void {
    this.local.push({ effect, seal, quarantined: seal === null });
    if (seal !== null) this.sync();
  }
  private edit(event: Extract<Event, { kind: "edit" }>): void {
    const id = this.nextId(), seal = this.writableSeal();
    const row = materialize(this.overlays(true)).get(event.block) ?? [];
    const canUse = seal === null ? undefined : new Set(
      (materialize(this.overlays(false)).get(event.block) ?? []).map(a => a.id),
    );
    const publicRow = new Map((materialize(this.overlays(false)).get(event.block) ?? []).map(a => [a.id, a]));
    const leftAt = row.slice(0, event.from).findLast(a => !canUse || canUse.has(a.id));
    const rightAt = row.slice(event.to).find(a => !canUse || canUse.has(a.id));
    const left = leftAt && (canUse ? publicRow.get(leftAt.id) : leftAt);
    const right = rightAt && (canUse ? publicRow.get(rightAt.id) : rightAt);
    const cut = row.slice(event.from, event.to).filter(a => !canUse || canUse.has(a.id)).map(a => a.id);
    const allocate = (before: Atom | undefined, after: Atom | undefined): Atom[] => {
      const prefix = position(before?.key ?? [], after?.key, id);
      return Array.from(event.text, (text, i) => ({ id: `${id}/${i}`, key: [...prefix, i + 1], text }));
    };
    const localLeft = row[event.from - 1], localRight = row[event.to];
    const inPublicOrder = !left || !right || compare(left.key, right.key) < 0;
    const put = allocate(left, inPublicOrder ? right : undefined);
    if (left !== localLeft || right !== localRight || !inPublicOrder) {
      const localPut = allocate(localLeft, localRight);
      if (localPut.some((atom, i) => compare(atom.key, put[i].key) !== 0)) this.placements.set(id, localPut);
    }
    // If an authorized edit replaces private text, hide that text locally too;
    // private identities are never sent as deletion targets.
    const hidden = row.slice(event.from, event.to).filter(a => canUse && !canUse.has(a.id)).map(a => a.id);
    if (hidden.length) {
      const overlay = this.nextId();
      this.enqueue({ id: overlay, edit: { id: overlay, block: event.block, put: [], cut: hidden } }, null);
      this.privateCompanions.set(id, overlay);
    }
    this.done.push({ id, seal });
    this.undone = [];
    this.enqueue({ id, edit: { id, block: event.block, put, cut } }, seal);
  }
  private privateCompanions = new Map<string, string>();
  private toggle(active: boolean): void {
    const [source, destination] = active ? [this.undone, this.done] : [this.done, this.undone];
    const entry = source.pop();
    if (!entry) return;
    destination.push(entry);
    const seal = this.writableSeal();
    const eligible = seal !== null && entry.seal !== null &&
      (this.mineAccepted.has(entry.id) || this.local.some(l => l.effect.id === entry.id && !l.quarantined));
    const companion = this.privateCompanions.get(entry.id);
    if (companion) this.enqueue({ id: this.nextId(), target: companion, active }, null);
    this.enqueue({ id: this.nextId(), target: entry.id, active }, eligible ? seal : null);
    // A subsequent redo/undo of a private history action remains private.
    if (!eligible) entry.seal = null;
  }
  step(event: Event): View | void {
    if (this.world.id === this.world.service) { this.server(event); return; }
    switch (event.kind) {
      case "inspect": return { shared: text(materialize(this.base)), working: text(materialize(this.overlays(true))) };
      case "pulse": this.sync(); break;
      case "receive": {
        const msg = event.packet as unknown as Wire;
        if (event.from === this.world.service && msg?.kind === "snapshot") this.take(msg);
        break;
      }
      case "edit": this.edit(event); break;
      case "undo": this.toggle(false); break;
      case "redo": this.toggle(true); break;
    }
  }
}
