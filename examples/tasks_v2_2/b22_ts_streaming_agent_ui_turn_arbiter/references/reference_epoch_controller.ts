import type { Event, Frame, Tool, TurnArbiter, TurnView, World } from "./contract.ts";

type Message = { turn: string; text: string };
type Work = { tool: Tool; phase: "approval" | "running"; deadline: number };
type Epoch = {
  input: Message;
  text: string;
  cursor: number;
  buffer: Map<number, Frame>;
  streamDeadline: number;
  done: boolean;
  outstanding: Map<string, Work>;
  offered: Set<string>;
  results: Map<string, string>;
};
type Terminal = Exclude<TurnView["status"], "running">;

// One mutable owner for live work; settled transcript entries are snapshots.
export class Arbiter implements TurnArbiter {
  private readonly world: World;
  private readonly seen = new Set<string>();
  private readonly waiting: Message[] = [];
  private readonly transcript: TurnView[] = [];
  private active: Epoch | undefined;
  private online = true;
  private now = 0;

  constructor(world: World) {
    this.world = world;
    this.render();
  }

  private deadline(): number { return this.now + this.world.idleMs; }

  private openNext(): void {
    if (this.active || !this.online) return;
    const input = this.waiting.shift();
    if (!input) return;
    this.active = {
      input, text: "", cursor: 0, buffer: new Map(), streamDeadline: this.deadline(),
      done: false, outstanding: new Map(), offered: new Set(), results: new Map(),
    };
    this.world.stream(input.turn, input.text, 0);
  }

  private snapshot(epoch: Epoch, status: TurnView["status"]): TurnView {
    return {
      id: epoch.input.turn, text: epoch.text, status,
      approvals: status === "running" ? [...epoch.outstanding.values()]
        .filter(work => work.phase === "approval").map(work => work.tool) : [],
      results: Object.fromEntries(epoch.results),
    };
  }

  private render(): void {
    const turns = this.transcript.slice();
    if (this.active) turns.push(this.snapshot(this.active, "running"));
    this.world.publish({ turns, queued: this.waiting.map(input => input.turn) });
  }

  private retire(status: Terminal): void {
    const epoch = this.active;
    if (!epoch) return;
    this.active = undefined;
    this.transcript.push(this.snapshot(epoch, status));
    if (!epoch.done) this.world.stopStream(epoch.input.turn);
    for (const [id, work] of epoch.outstanding) {
      if (work.phase === "running") this.world.stopTool(epoch.input.turn, id);
    }
  }

  private launch(epoch: Epoch, work: Work): void {
    work.phase = "running";
    work.deadline = this.deadline();
    this.world.runTool(epoch.input.turn, work.tool);
  }

  private applyFrame(epoch: Epoch, seq: number, frame: Frame): void {
    if (epoch.done || seq <= epoch.cursor || epoch.buffer.has(seq)) return;
    epoch.buffer.set(seq, frame);
    while (!epoch.done) {
      const next = epoch.buffer.get(epoch.cursor + 1);
      if (!next) break;
      epoch.buffer.delete(++epoch.cursor);
      epoch.streamDeadline = this.deadline();
      if ("token" in next) {
        epoch.text += next.token;
      } else if ("tool" in next) {
        const tool = next.tool;
        if (epoch.offered.has(tool.id)) continue;
        epoch.offered.add(tool.id);
        const work: Work = { tool, phase: "approval", deadline: this.deadline() };
        epoch.outstanding.set(tool.id, work);
        if (!tool.approval) this.launch(epoch, work);
      } else {
        epoch.done = true;
        epoch.buffer.clear();
      }
    }
  }

  private expire(epoch: Epoch): void {
    if (!epoch.done && this.now >= epoch.streamDeadline) {
      this.retire("timed_out");
      return;
    }
    for (const [id, work] of epoch.outstanding) {
      if (this.now >= work.deadline) {
        epoch.outstanding.delete(id);
        if (work.phase === "running") this.world.stopTool(epoch.input.turn, id);
      }
    }
  }

  step(event: Event): void {
    if (this.seen.has(event.eid)) return;
    this.seen.add(event.eid);
    const epoch = this.active;
    switch (event.kind) {
      case "submit": {
        const input = { turn: event.turn, text: event.text };
        if (event.mode === "interrupt") {
          this.retire("cancelled");
          this.waiting.unshift(input);
        } else this.waiting.push(input);
        break;
      }
      case "cancel":
        if (epoch?.input.turn === event.turn) this.retire("cancelled");
        break;
      case "link": {
        const resume = !this.online && event.online;
        this.online = event.online;
        if (resume && epoch && !epoch.done) {
          this.world.stream(epoch.input.turn, epoch.input.text, epoch.cursor);
        }
        break;
      }
      case "clock":
        this.now = event.now;
        if (epoch) this.expire(epoch);
        break;
      case "frame":
        if (epoch && epoch.input.turn === event.turn) this.applyFrame(epoch, event.seq, event.frame);
        break;
      case "approval": {
        if (!epoch || epoch.input.turn !== event.turn) break;
        const work = epoch.outstanding.get(event.tool);
        if (work?.phase !== "approval") break;
        if (event.allow) this.launch(epoch, work);
        else epoch.outstanding.delete(event.tool);
        break;
      }
      case "result":
        if (epoch && epoch.input.turn === event.turn && epoch.outstanding.get(event.tool)?.phase === "running") {
          epoch.outstanding.delete(event.tool);
          epoch.results.set(event.tool, event.text);
        }
        break;
    }
    if (this.active?.done && this.active.outstanding.size === 0) this.retire("complete");
    this.openNext();
    this.render();
  }
}
