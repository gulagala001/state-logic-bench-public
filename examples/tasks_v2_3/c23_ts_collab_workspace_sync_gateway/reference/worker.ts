import { setTimeout as delay } from "node:timers/promises";
import { publish } from "./audit_client.ts";
import type { Store } from "./store.ts";

async function flush(store: Store, url: string, doc: string): Promise<void> {
  const event = await store.pending(doc);
  if (event && await publish(url, doc, event)) await store.delivered(doc, event.version);
}

export async function run(store: Store, url: string): Promise<never> {
  const inFlight = new Set<string>();
  for (;;) {
    for (const doc of store.docs()) {
      if (inFlight.has(doc)) continue;
      inFlight.add(doc);
      void flush(store, url, doc).catch(err => {
        console.error(err);
        process.exit(2);
      }).finally(() => inFlight.delete(doc));
    }
    await delay(50);
  }
}

export async function waitForIndex(store: Store, url: string, doc: string, version: number): Promise<void> {
  while (store.cursor(doc) < version) {
    await flush(store, url, doc);
    await delay(50);
  }
}
