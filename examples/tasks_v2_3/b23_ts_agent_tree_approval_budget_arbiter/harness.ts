// Private stdio adapter; all physical effects are performed by the Python world.
import { readSync, writeSync } from "node:fs";
import type { AgentArbiter, Event, World } from "./contract.ts";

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

let Arbiter: new (world: World) => AgentArbiter;
let loadError: string | undefined;
try {
  ({ Arbiter } = await import("./solution.ts"));
  if (typeof Arbiter !== "function") throw new TypeError("solution.ts must export class Arbiter");
} catch (error) {
  loadError = String(error);
}

let arbiter: AgentArbiter | undefined;
let serving = false;
function effect<T>(method: keyof World, ...args: unknown[]): T {
  if (!serving) throw new Error("World effects must occur during step(event)");
  send({ effect: method, args });
  const receipt = read() as { value: T; error?: string } | undefined;
  if (!receipt || receipt.error !== undefined) throw new Error(receipt?.error ?? "host closed");
  return receipt.value;
}

type Input = { start: Pick<World, "slots" | "credits"> } | { event: Event };
for (let raw = read(); raw !== undefined; raw = read()) {
  const input = raw as Input;
  if (loadError !== undefined) {
    send({ ok: false, error_kind: "INVALID_CANDIDATE", error: loadError });
    break;
  }
  try {
    if ("start" in input) {
      arbiter = new Arbiter(Object.freeze<World>({
        ...input.start,
        spawn: (owner, work) => effect<string>("spawn", owner, work),
        stop: (worker) => effect<number>("stop", worker),
        respond_approval: (worker, request, allow) => effect<void>("respond_approval", worker, request, allow),
        reply_user: (goal, report) => effect<void>("reply_user", goal, report),
      }));
      if (typeof arbiter.step !== "function") throw new TypeError("Arbiter must implement step(event)");
    } else {
      if (!arbiter) throw new Error("arbiter has not been started");
      serving = true;
      const result: unknown = arbiter.step(input.event);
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
