import { setTimeout as delay } from "node:timers/promises";
import { publish } from "./audit_client.ts";
import type { Store } from "./store.ts";

async function flush(store: Store, url: string, doc: string): Promise<void> {
  const event = store.pending(doc);
  if (event && await publish(url, doc, event)) store.delivered(doc, event.version);
}

export async function run(store: Store, url: string): Promise<never> {
  for (;;) {
    for (const doc of store.docs()) await flush(store, url, doc);
    await delay(50);
  }
}

export async function waitForIndex(store: Store, url: string, doc: string, version: number): Promise<void> {
  while (store.cursor(doc) < version) {
    await flush(store, url, doc);
    await delay(50);
  }
}
