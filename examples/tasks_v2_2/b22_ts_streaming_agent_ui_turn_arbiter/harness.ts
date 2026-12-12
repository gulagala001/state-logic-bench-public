import { createInterface } from "node:readline";
import type { Event, TurnArbiter, View, World } from "./contract.ts";

type Request = { start: { idleMs: number } } | { event: Event };
const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const reply = (value: object) => process.stdout.write(JSON.stringify(value) + "\n");
let Arbiter: new (world: World) => TurnArbiter;
let loadError: string | undefined;
try {
  ({ Arbiter } = await import("./solution.ts"));
  if (typeof Arbiter !== "function") throw new TypeError("solution.ts must export Arbiter");
} catch (error) {
  loadError = String(error);
}

let arbiter: TurnArbiter | undefined;
let calls: unknown[][];
let views: View[];
for await (const line of input) {
  const request: Request = JSON.parse(line);
  calls = [];
  views = [];
  try {
    if (loadError !== undefined) throw new TypeError(loadError);
    if ("start" in request) {
      arbiter = new Arbiter({
        idleMs: request.start.idleMs,
        stream: (...args) => { calls.push(["stream", ...structuredClone(args)]); },
        stopStream: (...args) => { calls.push(["stopStream", ...structuredClone(args)]); },
        runTool: (...args) => { calls.push(["runTool", ...structuredClone(args)]); },
        stopTool: (...args) => { calls.push(["stopTool", ...structuredClone(args)]); },
        publish: (view) => { views.push(structuredClone(view)); },
      });
      if (typeof arbiter.step !== "function") throw new TypeError("Arbiter must implement step(event)");
    } else {
      if (!arbiter) throw new Error("arbiter has not been started");
      if (arbiter.step(request.event) !== undefined) throw new TypeError("step(event) must return void");
    }
    reply({ ok: true, calls, views });
  } catch (error) {
    reply({
      ok: false, error_kind: "start" in request ? "INVALID_CANDIDATE" : "CANDIDATE_ERROR",
      error: String(error),
    });
    break;
  }
}
