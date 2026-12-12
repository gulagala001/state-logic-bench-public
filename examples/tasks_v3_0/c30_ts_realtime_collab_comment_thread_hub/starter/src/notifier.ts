import { randomUUID } from "node:crypto";
import { mentions } from "./http.ts";

export class Notifier {
  #queue = Promise.resolve();
  readonly url: string;
  constructor(url: string) { this.url = url; }

  send(doc_id: string, thread_id: string, body: string, reply_id?: string) {
    for (const recipient of mentions(body)) {
      this.#queue = this.#queue.then(async () => {
        const response = await fetch(new URL("/mentions", this.url), {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key: randomUUID(), doc_id, thread_id, recipient, reply_id }),
          signal: AbortSignal.timeout(2_000),
        });
        await response.arrayBuffer();
      }).catch(() => {});
    }
  }
}
