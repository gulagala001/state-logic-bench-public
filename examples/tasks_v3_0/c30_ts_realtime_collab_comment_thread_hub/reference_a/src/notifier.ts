import { setTimeout as delay } from "node:timers/promises";
import type { Store } from "./store.ts";

export class Dispatcher {
  readonly #active = new Set<string>();
  readonly store: Store;
  readonly url: string;
  constructor(store: Store, url: string) { this.store = store; this.url = url; }

  start(doc: string) {
    if (this.#active.has(doc)) return;
    this.#active.add(doc);
    void this.#drain(doc).finally(() => this.#active.delete(doc));
  }

  async #drain(doc: string) {
    // Remote I/O never owns a SQLite transaction or another document's slot.
    let backoff = 35;
    for (let job = this.store.nextMention(doc); job; job = this.store.nextMention(doc)) {
      let delivered = false;
      try {
        const response = await fetch(new URL("/mentions", this.url), {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(job), signal: AbortSignal.timeout(900),
        });
        await response.arrayBuffer();
        delivered = response.ok;
      } catch { /* a lost receipt is ambiguous; replay the same durable key */ }
      if (delivered) {
        this.store.delivered(job.key);
        backoff = 35;
      } else {
        await delay(backoff);
        backoff = Math.min(backoff * 2, 400);
      }
    }
  }
}
