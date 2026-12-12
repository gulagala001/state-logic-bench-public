import type { Mention } from "./http.ts";
import type { Journal } from "./journal.ts";

export class DeliveryPool {
  readonly #inFlight = new Set<string>();
  readonly #retry = new Map<string, number>();

  readonly journal: Journal;
  readonly url: string;

  constructor(journal: Journal, url: string) {
    this.journal = journal;
    this.url = url;
    setInterval(() => this.pump(), 40).unref();
  }

  pump() {
    const now = Date.now();
    for (const job of this.journal.pending()) {
      if (this.#inFlight.size >= 4) break;
      if (this.#inFlight.has(job.doc_id) || (this.#retry.get(job.key) ?? 0) > now) continue;
      this.#inFlight.add(job.doc_id);
      void this.#reconcile(job).finally(() => {
        this.#inFlight.delete(job.doc_id);
        this.pump();
      });
    }
  }

  async #reconcile(job: Mention) {
    let sent = false;
    try {
      const signal = AbortSignal.timeout(750);
      const receipt = await fetch(new URL(`/mentions/${encodeURIComponent(job.key)}`, this.url), { signal });
      await receipt.arrayBuffer();
      sent = receipt.ok;
      if (receipt.status === 404) {
        const result = await fetch(new URL("/mentions", this.url), {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(job), signal,
        });
        await result.arrayBuffer();
        sent = result.ok;
      }
    } catch { /* reschedule without holding a slot during the backoff */ }
    if (sent) {
      this.#retry.delete(job.key);
      this.journal.confirmed(job.key);
    } else this.#retry.set(job.key, Date.now() + 100);
  }
}
