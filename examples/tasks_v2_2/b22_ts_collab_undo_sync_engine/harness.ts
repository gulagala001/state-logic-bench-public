import { createInterface } from "node:readline";
import type { DocumentView, EditorReplica, Event, Json, World } from "./contract.ts";

type Request = { start: { self: string; peers: string[] } } | { event: Event };
const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const reply = (value: object) => process.stdout.write(JSON.stringify(value) + "\n");

let Replica: new (world: World) => EditorReplica;
let loadError: string | undefined;
try {
  ({ Replica } = await import("./solution.ts"));
  if (typeof Replica !== "function") throw new TypeError("solution.ts must export class Replica");
} catch (error) {
  loadError = String(error);
}

let replica: EditorReplica | undefined;
let outgoing: { to: string; data: Json }[] = [];
let view: DocumentView | undefined;
for await (const line of input) {
  const request: Request = JSON.parse(line);
  if (loadError !== undefined) {
    reply({ ok: false, error_kind: "INVALID_CANDIDATE", error: loadError });
    break;
  }
  outgoing = [];
  view = undefined;
  try {
    if ("start" in request) {
      replica = new Replica({
        ...request.start,
        send: (to, data) => { outgoing.push({ to, data: structuredClone(data) }); },
        publish: (document) => { view = structuredClone(document); },
      });
      if (typeof replica.step !== "function") throw new TypeError("Replica must implement step(event)");
    } else {
      if (!replica) throw new Error("replica has not been started");
      // The public port is synchronous. An async step is an interface error.
      const result: unknown = replica.step(request.event);
      if (result !== undefined) {
        reply({ ok: false, error_kind: "INVALID_CANDIDATE", error: "step(event) must return void" });
        break;
      }
    }
  } catch (error) {
    reply({
      ok: false,
      error_kind: "start" in request ? "INVALID_CANDIDATE" : "CANDIDATE_ERROR",
      error: String(error),
    });
    break;
  }
  try {
    reply({ ok: true, outgoing, view });
  } catch (error) {
    reply({ ok: false, error_kind: "INVALID_CANDIDATE", error: String(error) });
    break;
  }
}
