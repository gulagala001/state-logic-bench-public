import type { AgentArbiter, Event, World } from "./contract.ts";

export class Arbiter implements AgentArbiter {
  constructor(_world: World) {}

  step(_event: Event): void {
    // Design the subagent orchestration mechanism here.
  }
}
