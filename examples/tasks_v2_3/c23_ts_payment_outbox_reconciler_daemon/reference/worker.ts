import { setTimeout as sleep } from "node:timers/promises";
import { Gateway } from "./gateway_client.ts";
import { Ledger } from "./ledger.ts";
import type { Claim } from "./ledger.ts";

const LEASE_MS = 650;
const PARALLELISM = 4;

export async function run(ledger: Ledger, gateway: Gateway): Promise<void> {
  let stopping = false;
  const stop = () => { stopping = true; };
  const active = new Set<Promise<void>>();
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
  try {
    while (!stopping) {
      while (active.size < PARALLELISM) {
        const claim = ledger.claim(Date.now(), LEASE_MS);
        if (!claim) break;
        const job = settle(ledger, gateway, claim).finally(() => active.delete(job));
        active.add(job);
      }
      await sleep(40);
    }
  } finally {
    await Promise.all(active);
    process.off("SIGTERM", stop);
    process.off("SIGINT", stop);
  }
}

async function settle(ledger: Ledger, gateway: Gateway, claim: Claim): Promise<void> {
  const operation = claim.status === "processing" ? "charge" : "refund";
  const heartbeat = setInterval(() => ledger.renew(claim, Date.now(), LEASE_MS), LEASE_MS / 4);
  try {
    let result;
    try {
      result = await gateway.lookup(claim.id, operation);
      if (!result && ledger.owns(claim, Date.now())) result = await gateway.send(operation, claim);
    } catch (error) {
      // Timeouts and non-success responses do not tell us whether money moved.
      const delay = Math.min(1500, 100 * 2 ** Math.min(claim.generation - 1, 5));
      ledger.retry(claim, Date.now() + delay);
      return;
    }
    if (result) ledger.finish(claim, result.transactionId);
  } finally {
    clearInterval(heartbeat);
  }
}
