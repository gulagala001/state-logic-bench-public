// Private stdio adapter; all physical effects are performed by the Python world.
import { readSync, writeSync } from "node:fs";
import type { VoiceDirector, Event, World } from "./contract.ts";

let unread = Buffer.alloc(0);
const chunk = Buffer.alloc(8192);
function read(): unknown | undefined {
  for (;;) {
    const end = unread.indexOf(10);
    if (end >= 0) {
      const line = unread.subarray(0, end).toString("utf8");
      unread = unread.subarray(end + 1);
      return JSON.parse(line);
    }
    const size = readSync(0, chunk);
    if (size === 0) return undefined;
    unread = Buffer.concat([unread, chunk.subarray(0, size)]);
  }
}
function send(message: object): void {
  const bytes = Buffer.from(JSON.stringify(message) + "\n");
  for (let offset = 0; offset < bytes.length;) offset += writeSync(1, bytes, offset);
}

let Director: new (world: World) => VoiceDirector;
let loadError: string | undefined;
try {
  ({ Director } = await import("./solution.ts"));
  if (typeof Director !== "function") throw new TypeError("solution.ts must export class Director");
} catch (error) {
  loadError = String(error);
}

let director: VoiceDirector | undefined;
let serving = false;
function effect<T>(method: keyof World, ...args: unknown[]): T {
  if (!serving) throw new Error("World effects must occur during step(event)");
  send({ effect: method, args });
  const receipt = read() as { value: T; error?: string } | undefined;
  if (!receipt || receipt.error !== undefined) throw new Error(receipt?.error ?? "host closed");
  return receipt.value;
}

type Input = { start: true } | { event: Event };
for (let raw = read(); raw !== undefined; raw = read()) {
  const input = raw as Input;
  if (loadError !== undefined) {
    send({ ok: false, error_kind: "INVALID_CANDIDATE", error: loadError });
    break;
  }
  try {
    if ("start" in input) {
      director = new Director(Object.freeze<World>({
        reply: (input) => effect<string>("reply", input),
        stop: (reply) => effect<void>("stop", reply),
        play: (reply, seq, pcm) => effect<string>("play", reply, seq, pcm),
        flush: () => effect<void>("flush"),
        run: (reply, call) => effect<string>("run", reply, call),
        provide: (reply, call, value) => effect<void>("provide", reply, call, value),
      }));
      if (typeof director.step !== "function") throw new TypeError("Director must implement step(event)");
    } else {
      if (!director) throw new Error("director has not been started");
      serving = true;
      const result: unknown = director.step(input.event);
      if (result !== undefined) throw new TypeError("step(event) must return void");
    }
    send({ ok: true });
  } catch (error) {
    send({ ok: false, error_kind: "start" in input ? "INVALID_CANDIDATE" : "CANDIDATE_ERROR", error: String(error) });
    break;
  } finally {
    serving = false;
  }
}
