import type { Event, TurnArbiter, World } from "./contract.ts";

export class Arbiter implements TurnArbiter {
  constructor(_world: World) {}

  step(_event: Event): void {
    // Implement the conversation mechanism here.
  }
}
