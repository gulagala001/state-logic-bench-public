import type { EditorReplica, Event, World } from "./contract.ts";

export class Replica implements EditorReplica {
  constructor(world: World) {
    world.publish({});
  }

  step(_event: Event): void {
    // Design the collaborative editing mechanism here.
  }
}
