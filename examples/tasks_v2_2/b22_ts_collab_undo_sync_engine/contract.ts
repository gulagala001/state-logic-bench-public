export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type DocumentView = Readonly<Record<string, readonly { id: string; text: string }[]>>;

export type Event =
  | { kind: "edit"; id: string; block: string; text: string }
  | { kind: "undo" | "redo"; id: string }
  | { kind: "link"; online: boolean }
  | { kind: "packet"; from: string; data: Json }
  | { kind: "clock"; now: number }; // virtual seconds since opening the notebook

export interface World {
  readonly self: string;
  readonly peers: readonly string[]; // all other editor addresses
  send(to: string, data: Json): void;
  publish(view: DocumentView): void;
}

// solution.ts exports a class Replica with constructor(world: World).
export interface EditorReplica {
  step(event: Event): void;
}
