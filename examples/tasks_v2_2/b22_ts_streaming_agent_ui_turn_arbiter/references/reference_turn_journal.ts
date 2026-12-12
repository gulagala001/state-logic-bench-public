import type { Event, Frame, Tool, TurnArbiter, TurnView, View, World } from "./contract.ts";

type Request = { id: string; text: string };
type FinalStatus = Exclude<TurnView["status"], "running">;
type Lease = { tool: Tool; phase: "pending" | "executing"; until: number };
type Resolution = { kind: "result"; text: string } | { kind: "denied" | "expired" };

type Fact =
  | { kind: "queued"; request: Request; front: boolean }
  | { kind: "started"; until: number }
  | { kind: "link"; online: boolean }
  | { kind: "clock"; now: number }
  | { kind: "buffered"; seq: number; frame: Frame }
  | { kind: "applied"; seq: number; until: number }
  | { kind: "offered"; tool: Tool; until: number }
  | { kind: "authorized"; tool: string; until: number }
  | { kind: "resolved"; tool: string; resolution: Resolution }
  | { kind: "retired"; status: FinalStatus };

type Effect =
  | { kind: "stream"; request: Request; after: number }
  | { kind: "stopStream"; turn: string }
  | { kind: "runTool"; turn: string; tool: Tool }
  | { kind: "stopTool"; turn: string; tool: string };

type Entry = {
  eid: string;
  facts: readonly Fact[];
  outbox: readonly Effect[];
  publish: boolean;
};

type TurnRow = {
  request: Request;
  status: TurnView["status"];
  text: string;
  cursor: number;
  streamUntil: number | null;
  buffered: Map<number, Frame>;
  offered: Set<string>;
  leases: Map<string, Lease>;
  results: Map<string, string>;
};

// Materialized indexes of the fact log. The only row that can accept facts
// about frames or tools is a running last row; finalized rows never fold again.
class Projection {
  online = true;
  now = 0;
  readonly known = new Set<string>();
  readonly queue: Request[] = [];
  readonly transcript: TurnRow[] = [];

  get active(): TurnRow | undefined {
    const last = this.transcript.at(-1);
    return last?.status === "running" ? last : undefined;
  }

  // Fold one fact and derive its effects without calling the outside world.
  // A true return value means that the public projection changed.
  fold(fact: Fact, outbox: Effect[]): boolean {
    switch (fact.kind) {
      case "queued":
        this.known.add(fact.request.id);
        if (fact.front) this.queue.unshift(fact.request);
        else this.queue.push(fact.request);
        return true;
      case "started": {
        const request = this.queue.shift()!;
        this.transcript.push({
          request, status: "running", text: "", cursor: 0, streamUntil: fact.until,
          buffered: new Map(), offered: new Set(), leases: new Map(), results: new Map(),
        });
        outbox.push({ kind: "stream", request, after: 0 });
        return true;
      }
      case "link": {
        this.online = fact.online;
        const turn = this.active;
        if (fact.online && turn && turn.streamUntil !== null) {
          outbox.push({ kind: "stream", request: turn.request, after: turn.cursor });
        }
        return false;
      }
      case "clock":
        this.now = fact.now;
        return false;
    }

    const turn = this.active!;
    const id = turn.request.id;
    switch (fact.kind) {
      case "buffered":
        turn.buffered.set(fact.seq, fact.frame);
        return false;
      case "applied": {
        const frame = turn.buffered.get(fact.seq)!;
        turn.buffered.delete(fact.seq);
        turn.cursor = fact.seq;
        turn.streamUntil = fact.until;
        if ("token" in frame) {
          turn.text += frame.token;
          return frame.token.length !== 0;
        }
        if ("done" in frame) {
          turn.streamUntil = null;
          turn.buffered.clear();
        }
        return false;
      }
      case "offered": {
        const tool = fact.tool;
        turn.offered.add(tool.id);
        turn.leases.set(tool.id, {
          tool, phase: tool.approval ? "pending" : "executing", until: fact.until,
        });
        if (!tool.approval) outbox.push({ kind: "runTool", turn: id, tool });
        return tool.approval;
      }
      case "authorized": {
        const { tool } = turn.leases.get(fact.tool)!;
        turn.leases.set(fact.tool, { tool, phase: "executing", until: fact.until });
        outbox.push({ kind: "runTool", turn: id, tool });
        return true;
      }
      case "resolved": {
        const { phase } = turn.leases.get(fact.tool)!;
        turn.leases.delete(fact.tool);
        if (fact.resolution.kind === "result") {
          turn.results.set(fact.tool, fact.resolution.text);
          return true;
        }
        if (fact.resolution.kind === "expired" && phase === "executing") {
          outbox.push({ kind: "stopTool", turn: id, tool: fact.tool });
        }
        return phase === "pending";
      }
      case "retired":
        if (turn.streamUntil !== null) outbox.push({ kind: "stopStream", turn: id });
        for (const [tool, lease] of turn.leases) {
          if (lease.phase === "executing") outbox.push({ kind: "stopTool", turn: id, tool });
        }
        turn.leases.clear();
        turn.buffered.clear();
        turn.offered.clear();
        turn.streamUntil = null;
        turn.status = fact.status;
        return true;
    }
  }

  view(): View {
    return {
      queued: this.queue.map(({ id }) => id),
      turns: this.transcript.map((turn) => ({
        id: turn.request.id,
        text: turn.text,
        status: turn.status,
        approvals: Array.from(turn.leases.values())
          .filter((lease) => lease.phase === "pending").map(({ tool }) => ({ ...tool })),
        results: Object.fromEntries(turn.results),
      })),
    };
  }
}

class Batch {
  private readonly projection: Projection;
  private readonly facts: Fact[] = [];
  private readonly outbox: Effect[] = [];
  private publish = false;

  constructor(projection: Projection) {
    this.projection = projection;
  }

  record(fact: Fact): void {
    this.facts.push(fact);
    if (this.projection.fold(fact, this.outbox)) this.publish = true;
  }

  seal(eid: string): Entry {
    return { eid, facts: this.facts, outbox: this.outbox, publish: this.publish };
  }
}

export class Arbiter implements TurnArbiter {
  private readonly world: World;
  private readonly journal: Entry[] = [];
  private readonly seen = new Set<string>();
  private readonly projection = new Projection();

  constructor(world: World) {
    this.world = world;
  }

  private deadline(): number {
    return this.projection.now + this.world.idleMs;
  }

  private plan(event: Event, batch: Batch): void {
    const projection = this.projection;
    const turn = projection.active;
    switch (event.kind) {
      case "submit": {
        if (projection.known.has(event.turn)) return;
        const front = event.mode === "interrupt";
        if (front && turn) batch.record({ kind: "retired", status: "cancelled" });
        batch.record({ kind: "queued", request: { id: event.turn, text: event.text }, front });
        return;
      }
      case "cancel":
        if (turn?.request.id === event.turn) batch.record({ kind: "retired", status: "cancelled" });
        return;
      case "frame": {
        if (!projection.online || !turn || turn.request.id !== event.turn || turn.streamUntil === null) return;
        if (!Number.isInteger(event.seq) || event.seq <= turn.cursor || turn.buffered.has(event.seq)) return;
        const frame = "tool" in event.frame ? { tool: { ...event.frame.tool } } : { ...event.frame };
        batch.record({ kind: "buffered", seq: event.seq, frame });
        // The age of unapplied frames has no effect on any deadline. Drain at
        // the instant the gap actually closes and stop at the closing frame.
        for (let seq = turn.cursor + 1; turn.streamUntil !== null; seq++) {
          const next = turn.buffered.get(seq);
          if (!next) break;
          const until = this.deadline();
          batch.record({ kind: "applied", seq, until });
          if ("tool" in next && !turn.offered.has(next.tool.id)) {
            batch.record({ kind: "offered", tool: next.tool, until });
          }
        }
        return;
      }
      case "approval":
        if (turn?.request.id !== event.turn || turn.leases.get(event.tool)?.phase !== "pending") return;
        if (event.allow) batch.record({ kind: "authorized", tool: event.tool, until: this.deadline() });
        else batch.record({ kind: "resolved", tool: event.tool, resolution: { kind: "denied" } });
        return;
      case "result":
        if (turn?.request.id !== event.turn || turn.leases.get(event.tool)?.phase !== "executing") return;
        batch.record({ kind: "resolved", tool: event.tool, resolution: { kind: "result", text: event.text } });
        return;
      case "link":
        if (event.online !== projection.online) batch.record({ kind: "link", online: event.online });
        return;
      case "clock":
        if (event.now < projection.now) return;
        batch.record({ kind: "clock", now: event.now });
        if (!turn) return;
        if (turn.streamUntil !== null && event.now >= turn.streamUntil) {
          batch.record({ kind: "retired", status: "timed_out" });
          return;
        }
        for (const [tool, lease] of turn.leases) {
          if (event.now >= lease.until) batch.record({ kind: "resolved", tool, resolution: { kind: "expired" } });
        }
        return;
    }
  }

  step(event: Event): void {
    if (this.seen.has(event.eid)) return;
    this.seen.add(event.eid);

    const batch = new Batch(this.projection);
    this.plan(event, batch);
    const turn = this.projection.active;
    if (turn && turn.streamUntil === null && turn.leases.size === 0) {
      batch.record({ kind: "retired", status: "complete" });
    }
    if (!this.projection.active && this.projection.online && this.projection.queue.length) {
      batch.record({ kind: "started", until: this.deadline() });
    }

    // Commit before I/O. Nothing consults or modifies the previously recorded
    // entries, and no effect for an already-seen event is delivered twice.
    const entry = batch.seal(event.eid);
    this.journal.push(entry);
    const view = entry.publish ? this.projection.view() : undefined;
    for (const effect of entry.outbox) {
      switch (effect.kind) {
        case "stream": this.world.stream(effect.request.id, effect.request.text, effect.after); break;
        case "stopStream": this.world.stopStream(effect.turn); break;
        case "runTool": this.world.runTool(effect.turn, { ...effect.tool }); break;
        case "stopTool": this.world.stopTool(effect.turn, effect.tool); break;
      }
    }
    if (view) this.world.publish(view);
  }
}
