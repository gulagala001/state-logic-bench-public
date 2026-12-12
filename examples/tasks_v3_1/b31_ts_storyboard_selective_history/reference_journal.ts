// Full causal context and immutable author-local selection. Reproject from
// scratch, serializing concurrent drops by increasing context size then ID.
import type { Gesture, Input, Scene, Tablet } from "./contract.ts";

type Entry = { action: Gesture; seen: string[]; members: string[] };
type RecordEntry = Entry & { id: string; author: string };

export class Editor implements Tablet {
  private artist: string;
  private frames: string[];
  private log = new Map<string, RecordEntry>();
  private visible: string[] = [];
  private scene: Scene;

  constructor(artist: string, frames: string[]) {
    this.artist = artist;
    this.frames = frames;
    this.scene = this.project();
  }

  private project(): Scene {
    const scene: Scene = Object.fromEntries(this.frames.map(id => [id, { parent: null, x: 0, y: 0 }]));
    const complete = [...this.log.values()]
      .filter(e => e.seen.every(id => this.log.has(id)))
      .sort((a, b) => a.seen.length - b.seen.length || (a.id < b.id ? -1 : 1));
    this.visible = complete.map(e => e.id);
    const hidden = new Set<string>();
    for (const { author, action } of complete) {
      if (!("history" in action) || this.log.get(action.history)?.author !== author) continue;
      if (action.enabled) hidden.delete(action.history);
      else hidden.add(action.history);
    }

    for (const { id, action, members } of complete) {
      if (hidden.has(id)) continue;
      if ("drag" in action) {
        for (const frame of members) {
          scene[frame].x += action.dx;
          scene[frame].y += action.dy;
        }
      } else if ("drop" in action) {
        let ancestor = action.into;
        while (ancestor !== null && ancestor !== action.drop) ancestor = scene[ancestor].parent;
        if (ancestor === null) scene[action.drop].parent = action.into;
      }
    }
    return scene;
  }

  step(input: Input) {
    const { id } = input;
    let packet: Entry | undefined;
    if ("local" in input) {
      const action = input.local;
      const members = "drag" in action ? this.frames.filter(frame => {
        let node: string | null = frame;
        while (node !== null) {
          if (action.drag.includes(node)) return true;
          node = this.scene[node].parent;
        }
        return false;
      }) : [];
      packet = { action, members, seen: this.visible };
      this.log.set(id, { ...packet, id, author: this.artist });
    } else {
      this.log.set(id, { ...(input.packet as Entry), id, author: input.author });
    }
    this.scene = this.project();
    return { scene: this.scene, packet };
  }
}
