import type { Event, VoiceDirector, World } from "./contract.ts";

export class Director implements VoiceDirector {
  constructor(_world: World) {}

  step(_event: Event): void {
    // Implement the conversation mechanism here.
  }
}
