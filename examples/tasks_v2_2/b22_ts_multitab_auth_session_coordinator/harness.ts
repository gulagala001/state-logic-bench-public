import { createInterface } from "node:readline";
import type { AuthCoordinator, Event, Json, World } from "./contract.ts";

type Input = { open: string; now: number; timeoutMs: number } | { close: string }
  | { tab: string; now: number; event: Event };
const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const reply = (data: object) => process.stdout.write(JSON.stringify(data) + "\n");
const tabs = new Map<string, AuthCoordinator>();
let storage: Json = null;
let instance = 0, now = 0;
let calls: unknown[][] = [];
for await (const line of input) {
  const request: Input = JSON.parse(line);
  calls = [];
  try {
    if ("close" in request) tabs.delete(request.close);
    else {
      now = request.now;
      if ("open" in request) {
        // Distinct module instances, like separate browser tabs.
        const { Coordinator } = await import(`./solution.ts?tab=${++instance}`);
        const record = (kind: string, args: unknown[]) => { calls.push([kind, ...structuredClone(args)]); };
        const world: World = {
          self: request.open, timeoutMs: request.timeoutMs,
          get now() { return now; },
          read: () => structuredClone(storage),
          write: (data) => { storage = structuredClone(data); },
          broadcast: (...args) => record("broadcast", args),
          refresh: (...args) => record("refresh", args),
          api: (...args) => record("api", args),
          finish: (...args) => record("finish", args),
          publish: (...args) => record("publish", args),
        };
        const tab: AuthCoordinator = new Coordinator(world);
        if (typeof tab.step !== "function") throw new TypeError("Coordinator must implement step(event)");
        tabs.set(request.open, tab);
      } else if (tabs.get(request.tab)!.step(request.event) !== undefined) {
        throw new TypeError("step(event) must return void");
      }
    }
    reply({ ok: true, calls });
  } catch (error) {
    reply({ ok: false, error_kind: "open" in request ? "INVALID_CANDIDATE" : "CANDIDATE_ERROR", error: String(error) });
    break;
  }
}
