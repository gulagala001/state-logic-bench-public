// Private adapter. A tablet has its own Node process, isolated from its peers.
import { createInterface } from "node:readline";
import type { Input, Tablet } from "./contract.ts";

let instance: Tablet;
let Editor: new (artist: string, frames: string[]) => Tablet;
let loadError: string | undefined;
try {
  ({ Editor } = await import("./solution.ts"));
  if (typeof Editor !== "function") throw new Error("solution.ts must export Editor");
} catch (e) {
  loadError = String(e);
}

for await (const line of createInterface({ input: process.stdin })) {
  const request = JSON.parse(line) as { artist: string; frames: string[] } | { input: Input };
  try {
    if (loadError !== undefined) throw new Error(loadError);
    if ("artist" in request) {
      instance = new Editor(request.artist, request.frames);
      if (typeof instance.step !== "function") throw new Error("Editor must implement step");
      console.log('{"ok":true}');
    } else {
      const output = instance.step(request.input);
      console.log(JSON.stringify({ ok: true, scene: output.scene, packet: output.packet }));
    }
  } catch (error) {
    console.log(JSON.stringify({ ok: false, error_kind: "artist" in request ? "INVALID_CANDIDATE" : "CANDIDATE_ERROR", error: String(error) }));
  }
}
