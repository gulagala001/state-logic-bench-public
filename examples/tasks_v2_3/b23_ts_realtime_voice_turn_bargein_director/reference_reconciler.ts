import type { Event, Input, Lookup, VoiceDirector, World } from "./contract.ts";

// Reconcile facts with physical resources. Input/PBX, media and tool facts
// have separate lifetimes. Only reconciliation calls a host port.
type Speech = { edges: Map<number, number>; ranges: Set<string>; touched: number; text?: string };
type Media = { packets: Map<number, string>; end?: number; progress: number; cursor: number };
type Lease = { id: string; input: Input; ticketTime: number; receipt?: string; media: Media;
               offers: Map<string, Lookup>; yes: Map<string, boolean> };
type Execution = { result?: string };

export class Director implements VoiceDirector {
  private now = 0;
  private transport = { serial: -1, online: false };
  private speech = new Map<number, Speech>();
  private floor = -1;
  private answered = -1;
  private wanted?: Input;
  private physical?: Lease;
  private executions = new Map<string, Execution>();
  private shared = new Map<string, string>();
  private subscriptions = new Map<string, string>();
  private delivered = new Set<string>();

  constructor(world: World) { this.world = world; }
  private readonly world: World;

  private observe(e: Event): void {
    const lease = this.physical;
    switch (e.kind) {
      case "clock": this.now = e.now; break;
      case "link":
        if (e.link <= this.transport.serial) break;
        this.transport = { serial: e.link, online: e.online };
        this.speech.clear();
        this.floor = this.answered = -1;
        this.wanted = undefined;
        break;
      case "asr": case "mic": {
        if (!this.transport.online || e.link !== this.transport.serial ||
            e.utterance <= this.answered || e.utterance < this.floor) break;
        if (e.kind === "mic" ? e.loopback || e.to < this.now - 1500 : !e.final) break;
        let evidence = this.speech.get(e.utterance);
        if (!evidence) {
          evidence = { edges: new Map(), ranges: new Set(), touched: e.kind === "mic" ? e.to : this.now };
          this.speech.set(e.utterance, evidence);
        }
        if (e.kind === "asr") evidence.text ??= e.text;
        else {
          const key = `${e.from}/${e.to}`;
          if (evidence.ranges.has(key)) break;
          evidence.ranges.add(key);
          evidence.touched = Math.max(evidence.touched, e.to);
          const edges = evidence.edges;
          edges.set(e.from, (edges.get(e.from) ?? 0) + 1);
          edges.set(e.to, (edges.get(e.to) ?? 0) - 1);
        }
        break;
      }
      case "audio":
        if (lease?.id === e.reply && e.seq >= lease.media.cursor && !lease.media.packets.has(e.seq)) {
          lease.media.packets.set(e.seq, e.pcm);
          lease.media.progress = this.now;
        }
        break;
      case "audio_end":
        if (lease?.id === e.reply && lease.media.end === undefined) {
          lease.media.end = e.frames;
          lease.media.progress = this.now;
        }
        break;
      case "played":
        if (lease && lease.receipt === e.ticket) {
          lease.receipt = undefined;
          lease.media.progress = this.now;
        }
        break;
      case "tool_done": {
        const record = this.executions.get(e.job);
        if (record) record.result ??= e.value;
        break;
      }
      case "offer":
        if (lease?.id === e.reply && !lease.offers.has(e.call)) lease.offers.set(e.call, e.lookup);
        break;
      case "decision":
        if (lease?.id === e.reply && !lease.yes.has(e.call)) lease.yes.set(e.call, e.allow);
        break;
    }
  }

  private voiced(e: Speech): number {
    let depth = 0, last = 0, total = 0;
    for (const edge of [...e.edges.keys()].sort((a, b) => a - b)) {
      if (depth !== 0) total += edge - last;
      depth += e.edges.get(edge)!;
      last = edge;
    }
    return total;
  }

  private reconcileListening(): void {
    for (const [id, evidence] of this.speech) {
      if (id < this.floor || this.now - evidence.touched >= 1500) {
        this.speech.delete(id);
        if (id === this.floor) this.answered = Math.max(this.answered, id);
      } else if (this.voiced(evidence) >= 105 && id > this.floor) {
        this.floor = id;
        this.wanted = undefined;
      }
    }
    const words = this.speech.get(this.floor)?.text;
    if (this.floor > this.answered && words?.trim()) {
      this.answered = this.floor;
      this.speech.delete(this.floor);
      this.wanted = { link: this.transport.serial, utterance: this.floor, text: words };
    }
  }

  private reconcileMedia(): void {
    let lease = this.physical;
    const stalled = lease && (lease.receipt !== undefined ? this.now - lease.ticketTime >= 440
      : lease.media.cursor !== lease.media.end && this.now - lease.media.progress >= 1050);
    if (lease && (stalled || this.wanted !== lease.input)) {
      if (stalled && this.wanted === lease.input) this.wanted = undefined;
      if (lease.receipt !== undefined) this.world.flush();
      this.world.stop(lease.id);
      for (const [call, job] of this.subscriptions) {
        if (!this.isShared(lease.offers.get(call))) {
          this.executions.delete(job);
        }
      }
      this.physical = lease = undefined;
      this.subscriptions.clear();
      this.delivered.clear();
    }
    if (!lease && this.wanted) {
      const id = this.world.reply(this.wanted);
      this.physical = lease = { id, input: this.wanted, ticketTime: 0, media: { packets: new Map(), cursor: 0, progress: this.now },
                               offers: new Map(), yes: new Map() };
    }
    if (!lease || lease.receipt !== undefined) return;
    const media = lease.media;
    const pcm = media.packets.get(media.cursor);
    if (pcm !== undefined && (media.end === undefined || media.cursor < media.end)) {
      media.packets.delete(media.cursor);
      lease.receipt = this.world.play(lease.id, media.cursor++, pcm);
      lease.ticketTime = this.now;
    }
  }

  private isShared(lookup?: Lookup): lookup is {kind: "read"; share: string} {
    return lookup?.kind === "read" && lookup.share !== undefined;
  }

  private reconcileTools(lease: Lease): void {
    for (const [call, lookup] of lease.offers) {
      if (this.delivered.has(call) || (lookup.kind === "write" && lease.yes.get(call) !== true)) continue;
      const share = this.isShared(lookup) ? lookup.share : undefined;
      let job = this.subscriptions.get(call) ?? (share === undefined ? undefined : this.shared.get(share));
      if (job === undefined) {
        job = this.world.run(lease.id, call);
        this.executions.set(job, {});
        if (share !== undefined) this.shared.set(share, job);
      }
      this.subscriptions.set(call, job);
      const result = this.executions.get(job)?.result;
      if (result !== undefined) {
        this.world.provide(lease.id, call, result);
        this.delivered.add(call);
      }
    }
  }

  step(event: Event): void {
    this.observe(event);
    this.reconcileListening();
    this.reconcileMedia();
    if (this.physical) this.reconcileTools(this.physical);
  }
}
