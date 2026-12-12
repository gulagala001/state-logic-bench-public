// Private stdio adapter; all physical effects are performed by the Python world.
import { readSync, writeSync } from "node:fs";
import type { DocumentMerger, Event, World } from "./contract.ts";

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

let Merger: new (world: World) => DocumentMerger;
let loadError: string | undefined;
try {
  ({ Merger } = await import("./solution.ts"));
  if (typeof Merger !== "function") throw new TypeError("solution.ts must export class Merger");
} catch (error) {
  loadError = String(error);
}

let merger: DocumentMerger | undefined;
let sends: Array<{ to: string; packet: unknown }> | undefined;
type Input = { start: Omit<World, "send"> } | { event: Event };
for (let raw = read(); raw !== undefined; raw = read()) {
  const input = raw as Input;
  if (loadError !== undefined) {
    send({ ok: false, error_kind: "INVALID_CANDIDATE", error: loadError });
    break;
  }
  try {
    if ("start" in input) {
      const { members } = input.start;
      merger = new Merger(Object.freeze<World>({
        ...input.start,
        members: members && Object.freeze(members),
        send: (to, packet) => {
          if (!sends) throw new Error("send is only available during a delivery, pulse or user action");
          const wire = JSON.stringify(packet);
          if (wire === undefined) throw new TypeError("packet must be JSON");
          sends.push({ to, packet: JSON.parse(wire) });
        },
      }));
      if (typeof merger.step !== "function") throw new TypeError("Merger must implement step(event)");
      send({ ok: true });
    } else {
      if (!merger) throw new Error("merger has not been started");
      sends = input.event.kind === "inspect" ? undefined : [];
      const result: unknown = merger.step(input.event);
      if (input.event.kind !== "inspect" && result !== undefined) {
        throw new TypeError("only inspect may return a view");
      }
      send({ ok: true, sends: sends ?? [], view: result });
    }
  } catch (error) {
    send({ ok: false, error_kind: "start" in input ? "INVALID_CANDIDATE" : "CANDIDATE_ERROR", error: String(error) });
    break;
  } finally {
    sends = undefined;
  }
}
