// Virtual seconds from session start. Only clock_tick moves the session clock.
export type Owner = { goal: string } | { worker: string };

export interface Work {
  id: string; // application work identity; unique within its submitting parent or goal revision
  budget: number; // positive integer credit ceiling held while this worker is outstanding
}

// Goal IDs are session-unique; larger priority means more urgent. Steering
// submits replacement work for the same goal; its priority and deadline are unchanged.
// Worker timestamps are source times, not arrival order. A request ID is
// scoped to its issuing worker and retained across delivery retries.
export type Event =
  | { kind: "user_goal"; goal: string; work: Work; priority: number; deadline: number }
  | { kind: "user_steer"; goal: string; work: Work }
  | { kind: "user_cancel"; target: Owner }
  | { kind: "approval_decision"; worker: string; request: string; allow: boolean }
  | { kind: "worker_request_approval"; worker: string; request: string; at: number }
  | { kind: "worker_progress"; worker: string; at: number; child?: Work }
  // The host has released the slot when it delivers a completion. No result means failure.
  | { kind: "worker_finished"; worker: string; spent: number; result?: string }
  | { kind: "clock_tick"; now: number };

export interface Report {
  outcome: "completed" | "incomplete" | "cancelled";
  results: readonly string[]; // opaque outputs, no prescribed ordering; missing work is not success
}

export interface World {
  readonly slots: number;
  readonly credits: number; // total credits over the session, not a refillable balance
  spawn(owner: Owner, work: Work): string; // fresh physical handle; throws if quota cannot fit
  stop(worker: string): number; // synchronous physical stop including final spend of that worker
  respond_approval(worker: string, request: string, allow: boolean): void;
  reply_user(goal: string, report: Report): void; // terminal goal summary
}

// solution.ts exports class Arbiter with constructor(world: World).
export interface AgentArbiter {
  step(event: Event): void;
}
