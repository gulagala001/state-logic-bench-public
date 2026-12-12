import type { Input, Scene, Tablet } from "./contract.ts";

export class Editor implements Tablet {
  private scene: Scene;
  constructor(artist: string, frames: string[]) {
    this.scene = Object.fromEntries(frames.map(id => [id, { parent: null, x: 0, y: 0 }]));
  }
  step(input: Input) {
    return { scene: this.scene, packet: null };
  }
}
