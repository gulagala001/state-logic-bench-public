import type { Event, Input, Lookup, VoiceDirector, World } from "./contract.ts";

// Event-driven ownership: each reply owns its callbacks and audio cursor. A
// detached read is deliberately owned by the session, not by that reply.
const FLOOR_DWELL = 120;
const RECOGNITION_PATIENCE = 1250;
const PLAY_PATIENCE = 350;
const AUDIO_PATIENCE = 900;

type Interval = [number, number];
type Heard = { spans: Interval[]; first: number; final?: string };
type Job = { handle: string; value?: string; subscribers: Map<Call, () => void> };
type Call = { lookup?: Lookup; decision?: boolean; job?: Job };
type Reply = {
  handle: string; frames: Map<number, string>; next: number; end?: number;
  activity: number; ticket?: { id: string; at: number }; calls: Map<string, Call>;
};

export class Director implements VoiceDirector {
  private now = 0;
  private link = -1;
  private online = false;
  private floor = -1;
  private submitted = false;
  private heard = new Map<number, Heard>();
  private current?: Reply;
  private jobs = new Map<string, Job>();
  private reads = new Map<string, Job>();

  constructor(world: World) { this.world = world; }
  private readonly world: World;

  private retire(): void {
    const reply = this.current;
    if (!reply) return;
    this.current = undefined;
    for (const call of reply.calls.values()) {
      call.job?.subscribers.delete(call);
      if (call.lookup?.kind === "read" && call.lookup.share !== undefined) continue;
      if (call.job) this.jobs.delete(call.job.handle);
    }
    if (reply.ticket) this.world.flush();
    this.world.stop(reply.handle);
  }

  private capture(event: Extract<Event, {kind: "mic" | "asr"}>): void {
    const id = event.utterance;
    if (!this.online || event.link !== this.link || id < this.floor || (id === this.floor && this.submitted)) return;
    if ((event.kind === "mic" && event.loopback) || (event.kind === "asr" && !event.final)) return;
    let heard = this.heard.get(id);
    if (!heard) {
      heard = { spans: [], first: this.now };
      this.heard.set(id, heard);
    }
    if (event.kind === "mic") {
      if (event.to <= this.now - RECOGNITION_PATIENCE) return;
      const spans: Interval[] = [...heard.spans, [event.from, event.to]];
      spans.sort((a, b) => a[0] - b[0]);
      heard.spans = [];
      for (const span of spans) {
        const last = heard.spans.at(-1);
        if (last && span[0] <= last[1]) last[1] = Math.max(last[1], span[1]);
        else heard.spans.push([...span]);
      }
    } else {
      heard.final ??= event.text;
    }
    const voiced = heard.spans.reduce((ms, [from, to]) => ms + to - from, 0);
    if (voiced < FLOOR_DWELL) return;
    if (id > this.floor) {
      this.retire();
      this.floor = id;
      this.submitted = false;
      for (const old of this.heard.keys()) if (old < id) this.heard.delete(old);
    }
    if (!heard.final?.trim()) return;
    const input: Input = { link: this.link, utterance: id, text: heard.final };
    this.submitted = true;
    this.heard.delete(id);
    this.current = { handle: this.world.reply(input), frames: new Map(), next: 0,
                     activity: this.now, calls: new Map() };
  }

  private pump(reply: Reply): void {
    if (reply.ticket || (reply.end !== undefined && reply.next >= reply.end)) return;
    const pcm = reply.frames.get(reply.next);
    if (pcm === undefined) return;
    reply.frames.delete(reply.next);
    reply.ticket = { id: this.world.play(reply.handle, reply.next++, pcm), at: this.now };
  }

  private tool(reply: Reply, id: string, call: Call): void {
    if (!call.lookup || call.job) return;
    if (call.lookup.kind === "write" && call.decision !== true) return;
    const share = call.lookup.kind === "read" ? call.lookup.share : undefined;
    let job = call.job ?? (share === undefined ? undefined : this.reads.get(share));
    if (!job) {
      job = { handle: this.world.run(reply.handle, id), subscribers: new Map() };
      this.jobs.set(job.handle, job);
      if (share !== undefined) this.reads.set(share, job);
    }
    call.job = job;
    const forward = (value: string) => this.world.provide(reply.handle, id, value);
    if (job.value !== undefined) forward(job.value);
    else job.subscribers.set(call, () => forward(job.value!));
  }

  step(event: Event): void {
    const reply = this.current;
    switch (event.kind) {
      case "link":
        if (event.link <= this.link) return;
        this.retire();
        this.link = event.link;
        this.online = event.online;
        this.heard.clear();
        this.floor = -1;
        this.submitted = false;
        return;
      case "clock":
        this.now = event.now;
        for (const [id, heard] of this.heard) {
          if (this.now - (heard.spans.at(-1)?.[1] ?? heard.first) >= RECOGNITION_PATIENCE) {
            this.heard.delete(id);
            if (id === this.floor) this.submitted = true;
          }
        }
        if (reply && (reply.ticket ? this.now - reply.ticket.at >= PLAY_PATIENCE
          : (reply.end === undefined || reply.next < reply.end) && this.now - reply.activity >= AUDIO_PATIENCE)) {
          this.retire();
        }
        return;
      case "mic": case "asr":
        this.capture(event);
        return;
      case "played":
        if (!reply || reply.ticket?.id !== event.ticket) return;
        reply.ticket = undefined;
        reply.activity = this.now;
        this.pump(reply);
        return;
      case "tool_done": {
        const job = this.jobs.get(event.job);
        if (!job || job.value !== undefined) return;
        job.value = event.value;
        this.jobs.delete(event.job);
        for (const callback of job.subscribers.values()) callback();
        job.subscribers.clear();
        return;
      }
      case "audio":
        if (!reply || event.reply !== reply.handle || event.seq < reply.next || reply.frames.has(event.seq)) return;
        reply.frames.set(event.seq, event.pcm);
        reply.activity = this.now;
        this.pump(reply);
        return;
      case "audio_end":
        if (!reply || event.reply !== reply.handle || reply.end !== undefined) return;
        reply.end = event.frames;
        reply.activity = this.now;
        this.pump(reply);
        return;
      case "offer": case "decision": {
        if (!reply || event.reply !== reply.handle) return;
        let call = reply.calls.get(event.call);
        if (!call) reply.calls.set(event.call, call = {});
        if (event.kind === "offer") call.lookup ??= event.lookup;
        else call.decision ??= event.allow;
        this.tool(reply, event.call, call);
        return;
      }
    }
  }
}
