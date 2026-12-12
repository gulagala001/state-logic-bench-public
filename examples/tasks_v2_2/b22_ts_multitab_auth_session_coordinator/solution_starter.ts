import type { AuthCoordinator, Event, World } from "./contract.ts";

export class Coordinator implements AuthCoordinator {
  constructor(_world: World) {}

  step(_event: Event): void {
    // Design the browser session mechanism here.
  }
}
