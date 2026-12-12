export type Tool = { id: string; name: string; approval: boolean };
export type Frame = { token: string } | { tool: Tool } | { done: true };
export type Event = { eid: string } & (
  | { kind: "submit"; turn: string; text: string; mode: "queue" | "interrupt" }
  | { kind: "cancel"; turn: string }
  | { kind: "frame"; turn: string; seq: number; frame: Frame }
  | { kind: "approval"; turn: string; tool: string; allow: boolean }
  | { kind: "result"; turn: string; tool: string; text: string }
  | { kind: "link"; online: boolean }
  | { kind: "clock"; now: number }
);
export type TurnView = {
  id: string; text: string; status: "running" | "complete" | "cancelled" | "timed_out";
  approvals: readonly Tool[]; results: Readonly<Record<string, string>>;
};
export type View = { queued: readonly string[]; turns: readonly TurnView[] };

export interface World {
  readonly idleMs: number;
  stream(turn: string, text: string, after: number): void;
  stopStream(turn: string): void;
  runTool(turn: string, tool: Tool): void;
  stopTool(turn: string, tool: string): void;
  publish(view: View): void;
}

// solution.ts exports a class Arbiter with constructor(world: World).
export interface TurnArbiter { step(event: Event): void; }
