export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type Tokens = { access: string; refresh: string; expiresAt: number };
export type Status = "signed_in" | "signed_out";
export type Event = { eid: string } & (
  | { kind: "login"; tokens: Tokens }
  | { kind: "logout" }
  | { kind: "request"; id: string }
  | { kind: "reply"; id: string; access: string; status: 200 | 401 }
  | { kind: "refreshed"; ticket: string; result: Tokens | "retry" | "revoked" }
  | { kind: "packet"; from: string; data: Json }
  | { kind: "link"; online: boolean }
  | { kind: "clock" }
);
export interface World {
  readonly self: string;
  readonly now: number;
  readonly timeoutMs: number;
  read(): Json;
  write(data: Json): void;
  broadcast(data: Json): void;
  refresh(ticket: string, operation: string, credential: string): void;
  api(id: string, access: string): void;
  finish(id: string, outcome: "ok" | "signed_out"): void;
  publish(status: Status): void;
}
// solution.ts exports Coordinator with constructor(world: World).
export interface AuthCoordinator { step(event: Event): void; }
