export type Role = "Owner" | "Editor" | "Viewer" | "Revoked";
export type Packet = null | boolean | number | string | Packet[] | { [key: string]: Packet };

export type Event =
  // The host authenticates browser identity on delivery. Payloads are yours.
  | { kind: "receive"; from: string; packet: Packet }
  // Delivered only at the service, in the order requests reach it.
  | { kind: "access"; by: string; member: string; role: Role }
  // Replace the selected range in the browser's working copy (Unicode code points).
  | { kind: "edit"; block: string; from: number; to: number; text: string }
  | { kind: "undo" | "redo" }
  | { kind: "pulse"; now: number }
  | { kind: "inspect" };

export interface View {
  // Text by block name. An omitted block is empty; inspect is browser-only.
  shared: Record<string, string>; // last known shared document
  working: Record<string, string>; // what the editor sees, including private work
}

export interface World {
  readonly id: string;
  readonly service: string;
  // Present only at the service. Browsers and the service start with empty documents.
  readonly members?: Readonly<Record<string, Role>>;
  // During a non-inspect step only, browser ↔ service. Sending does not mean
  // delivery; bodies are copied as JSON.
  send(to: string, packet: Packet): void;
}

// solution.ts exports class Merger with constructor(world: World).
// Return a View for inspect, and nothing for other events. I/O is synchronous at this port.
export interface DocumentMerger {
  step(event: Event): View | void;
}
