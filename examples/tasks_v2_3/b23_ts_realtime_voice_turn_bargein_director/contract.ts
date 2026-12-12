// Source coordinates survive retries. Time is virtual milliseconds from session start;
// only clock events advance it. Treat all media, text and tool payloads as opaque.
export type Input = { link: number; utterance: number; text: string };
export type Lookup = { kind: "read"; share?: string } | { kind: "write" };
// A share key describes an identical, session-safe read (including its arguments).
// Call IDs are reply-local; all handles returned by the host are fresh and opaque.
export type Event =
  // Link serials increase at every transport transition; initially disconnected.
  | { kind: "link"; link: number; online: boolean }
  // Voiced capture intervals [from,to); utterance numbers increase in capture order per link.
  // Loopback intervals are tagged by the audio device; near-end includes noise/backchannels.
  | { kind: "mic"; link: number; utterance: number; from: number; to: number; loopback: boolean }
  // Whole hypotheses, not deltas. One authoritative final per utterance; retries may
  // arrive before mic callbacks, and earlier interim hypotheses can arrive after it.
  | ({ kind: "asr"; revision: number; final: boolean } & Input)
  | { kind: "audio"; reply: string; seq: number; pcm: string }
  // Audio sequence numbers start at zero. The end marker gives the total frame count.
  | { kind: "audio_end"; reply: string; frames: number }
  // Receipt of a frame leaving the speaker slot; it can outlive a flush.
  | { kind: "played"; ticket: string }
  | { kind: "offer"; reply: string; call: string; lookup: Lookup }
  // One decision per prompt; it can arrive before the offer callback, and be retried.
  | { kind: "decision"; reply: string; call: string; allow: boolean }
  | { kind: "tool_done"; job: string; value: string }
  | { kind: "clock"; now: number };

export interface World {
  reply(input: Input): string; // ask the model to answer an accepted user utterance
  stop(reply: string): void; // cancel upstream; doesn't clear the speaker or prevent late callbacks
  play(reply: string, seq: number, pcm: string): string; // one physical speaker slot; returns its receipt ticket
  flush(): void; // synchronously drop pending speaker audio; an old receipt may still arrive
  run(reply: string, call: string): string; // begins the tool; a write takes effect here, not at completion
  provide(reply: string, call: string, value: string): void; // return a lookup result to the requesting model call
}

// solution.ts exports class Director with constructor(world: World). Effects take place in step.
export interface VoiceDirector { step(event: Event): void }
