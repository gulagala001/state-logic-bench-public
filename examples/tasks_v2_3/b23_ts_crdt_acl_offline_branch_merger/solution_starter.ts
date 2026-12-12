import type { DocumentMerger, Event, View, World } from "./contract.ts";

export class Merger implements DocumentMerger {
  constructor(_world: World) {}

  step(_event: Event): View | void {
    // Design the collaboration mechanism here.
  }
}
